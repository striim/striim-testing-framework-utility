"""`assert: kafka_equal:` -- spec parsing, the comparison, the poll, and KafkaAdmin.read_partitions.

Hermetic: the topics are in-memory partition maps (the read_partitions shape) or a fake consumer.
"""
from types import SimpleNamespace

import pytest
from confluent_kafka import KafkaError

from livetest.assertions import AssertionFailed, NotYetReadable, PartialRead
from livetest.assertions.kafka_equal import (
    KafkaSpecError,
    assert_kafka_equal,
    compare_topics,
    parse_kafka_equal_specs,
)
from livetest.kafkaadmin import KafkaAdmin
from livetest.manifest import ManifestError, VALID_ASSERT_TIERS, load_manifest
from livetest.resultschema import validate


def rec(offset, value, key=b"k", headers=()):
    return {"offset": offset, "key": key, "value": value, "headers": list(headers)}


def spec(**kw):
    (s,) = parse_kafka_equal_specs([{"left": "l", "right": "r", **kw}])
    return s


TWO = {0: [rec(0, b"a"), rec(1, b"b")], 1: [rec(0, b"c")]}


# ---- parse -----------------------------------------------------------------------------------------

def test_parse_fills_the_defaults():
    s = spec()
    assert (s["compare"], s["headers"], s["min_records"], s["timeout"]) == (
        ["partition", "key", "value", "headers"], "ordered", 1, None)


def test_parse_keeps_compare_in_canonical_order():
    assert spec(compare=["value", "key"])["compare"] == ["key", "value"]


@pytest.mark.parametrize("raw,match", [
    ([], "non-empty list"),
    ({"left": "l"}, "non-empty list"),
    ([{"left": "l"}], "needs 'right'"),
    ([{"left": "l", "right": "r", "extra": 1}], "unknown key"),
    ([{"left": "bad/t", "right": "r"}], "needs 'left'"),
    ([{"left": "l", "right": "l"}], "same topic"),
    ([{"left": "l", "right": "r", "compare": []}], "compare must be"),
    ([{"left": "l", "right": "r", "compare": ["offset"]}], "compare must be"),
    ([{"left": "l", "right": "r", "compare": ["key", "key"]}], "compare must be"),
    ([{"left": "l", "right": "r", "compare": ["partition"]}], "at least one of"),
    ([{"left": "l", "right": "r", "headers": "sorted"}], "headers must be one of"),
    ([{"left": "l", "right": "r", "compare": ["value"], "headers": "unordered"}], "leaves headers out"),
    ([{"left": "l", "right": "r", "min_records": 0}], "min_records"),
    ([{"left": "l", "right": "r", "min_records": True}], "min_records"),
    ([{"left": "l", "right": "r", "timeout": 0}], "timeout"),
    ([{"left": "l", "right": "r", "timeout": "30"}], "timeout"),
])
def test_parse_refuses(raw, match):
    with pytest.raises(KafkaSpecError, match=match):
        parse_kafka_equal_specs(raw)


# ---- the manifest ----------------------------------------------------------------------------------

_BASE = "name: x\ntql: app.tql\nrequires: [kafka]\nassert:\n"


def _load(tmp_path, body):
    p = tmp_path / "test.yaml"
    p.write_text(body)
    return load_manifest(p)


def test_kafka_equal_is_a_valid_tier_and_loads(tmp_path):
    assert "kafka_equal" in VALID_ASSERT_TIERS
    m = _load(tmp_path, _BASE + "  kafka_equal:\n    - {left: '${TID}a', right: '${TID}b', min_records: 3}\n")
    assert m.assert_["kafka_equal"][0]["min_records"] == 3


def test_a_bad_kafka_equal_spec_is_refused_at_load(tmp_path):
    with pytest.raises(ManifestError, match="unknown key"):
        _load(tmp_path, _BASE + "  kafka_equal:\n    - {left: a, right: b, headrs: ordered}\n")


def test_kafka_equal_needs_kafka_in_requires(tmp_path):
    body = (_BASE + "  kafka_equal:\n    - {left: a, right: b}\n").replace("[kafka]", "[postgres]")
    with pytest.raises(ManifestError, match=r"assert.kafka_equal' needs 'requires: \[kafka\]'"):
        _load(tmp_path, body)


def test_the_kafka_equal_tier_can_be_xfailed(tmp_path):
    m = _load(tmp_path, _BASE + "  smoke: true\nxfail:\n  reason: r\n  tiers: [kafka_equal]\n")
    assert m.xfail["tiers"] == ["kafka_equal"]


# ---- the comparison ----------------------------------------------------------------------------------

def test_equal_topics_pass_with_counts_per_partition():
    ok, detail, report = compare_topics(TWO, {p: list(r) for p, r in TWO.items()}, spec())
    assert ok and detail == "ok"
    assert report["counts"] == {"left": {0: 2, 1: 1}, "right": {0: 2, 1: 1}}
    assert report["differences"] == [] and report["difference_count"] == 0


def test_a_differing_value_fails_naming_partition_offset_and_both_sides():
    right = {0: [rec(0, b"a"), rec(1, b"B\x00")], 1: [rec(0, b"c")]}
    ok, detail, report = compare_topics(TWO, right, spec())
    assert not ok
    assert "1 differing record(s); first at partition 0, left offset 1, right offset 1: value" in detail
    (d,) = report["differences"]
    assert d["fields"] == ["value"] and d["partition"] == 0
    assert d["left"]["value"] == "b'b'" and d["right"]["value"] == "b'B\\x00'"


def test_a_differing_key_is_a_difference_only_when_key_is_compared():
    right = {0: [rec(0, b"a", key=b"x"), rec(1, b"b")], 1: [rec(0, b"c")]}
    assert not compare_topics(TWO, right, spec())[0]
    assert compare_topics(TWO, right, spec(compare=["partition", "value", "headers"]))[0]


def test_header_order_matters_only_when_ordered():
    left = {0: [rec(0, b"v", headers=[("a", b"1"), ("b", b"2")])]}
    right = {0: [rec(0, b"v", headers=[("b", b"2"), ("a", b"1")])]}
    ok, detail, _ = compare_topics(left, right, spec())
    assert not ok and detail.endswith(": headers")
    assert compare_topics(left, right, spec(headers="unordered"))[0]


def test_unordered_headers_are_a_multiset_not_a_set():
    left = {0: [rec(0, b"v", headers=[("a", b"1"), ("a", b"1")])]}
    right = {0: [rec(0, b"v", headers=[("a", b"1")])]}
    assert not compare_topics(left, right, spec(headers="unordered"))[0]


def test_a_header_value_null_differs_from_empty():
    left = {0: [rec(0, b"v", headers=[("a", None)])]}
    right = {0: [rec(0, b"v", headers=[("a", b"")])]}
    assert not compare_topics(left, right, spec(headers="unordered"))[0]


def test_a_different_partition_count_fails():
    right = {0: TWO[0] + TWO[1]}
    ok, detail, report = compare_topics(TWO, right, spec())
    assert not ok and "left has 2 partition(s), right has 1" in detail
    assert report["counts"]["right"] == {0: 3}


def test_a_different_record_count_in_a_partition_fails_and_names_the_missing_record():
    right = {0: [rec(0, b"a")], 1: [rec(0, b"c")]}
    ok, detail, report = compare_topics(TWO, right, spec())
    assert not ok and "partition 0: left has 2 record(s), right has 1" in detail
    (d,) = report["differences"]
    assert d["fields"] == ["missing"] and d["left_offset"] == 1 and d["right"] is None


def test_same_records_placed_on_other_partitions_fail_with_partition_compared():
    swapped = {0: [rec(0, b"c")], 1: [rec(0, b"a"), rec(1, b"b")]}
    assert not compare_topics(TWO, swapped, spec())[0]
    # without partition, the records are a multiset over the whole topic
    assert compare_topics(TWO, swapped, spec(compare=["key", "value", "headers"]))[0]


def test_without_partition_an_unmatched_record_is_reported_from_its_side():
    right = {0: [rec(0, b"a"), rec(1, b"z")], 1: [rec(0, b"c")]}
    ok, detail, report = compare_topics(TWO, right, spec(compare=["value"]))
    assert not ok
    assert [(d["left_partition"], d["left_offset"], d["right_partition"], d["right_offset"])
            for d in report["differences"]] == [(0, 1, None, None), (None, None, 0, 1)]


def test_zero_records_never_pass():
    ok, detail, _ = compare_topics({0: []}, {0: []}, spec())
    assert not ok and "fewer than min_records 1: left has 0 record(s), right has 0" in detail


def test_min_records_counts_each_side():
    assert compare_topics(TWO, dict(TWO), spec(min_records=3))[0]
    ok, detail, _ = compare_topics(TWO, dict(TWO), spec(min_records=4))
    assert not ok and "fewer than min_records 4" in detail


def test_differences_kept_are_capped_at_20_and_long_values_cut():
    left = {0: [rec(i, b"x" * 1000) for i in range(30)]}
    right = {0: [rec(i, b"y" * 1000) for i in range(30)]}
    ok, detail, report = compare_topics(left, right, spec())
    assert not ok and "30 differing record(s)" in detail
    assert len(report["differences"]) == 20 and report["difference_count"] == 30
    shown = report["differences"][0]["left"]["value"]
    assert shown.endswith("...[1000 bytes]") and len(shown) < 260


# ---- the poll ----------------------------------------------------------------------------------------

class _Admin:
    """read_partitions returns the next snapshot of each topic, then repeats the last."""

    def __init__(self, **snapshots):
        self.snapshots = {t: list(s) for t, s in snapshots.items()}
        self.reads = []

    def read_partitions(self, topic, poll_budget=8.0):
        self.reads.append(topic)
        snaps = self.snapshots[topic]
        snap = snaps.pop(0) if len(snaps) > 1 else snaps[0]
        if isinstance(snap, Exception):
            raise snap
        return snap


def test_the_pair_is_read_again_until_equal(monkeypatch):
    monkeypatch.setattr("livetest.assertions.kafka_equal.time.sleep", lambda s: None)
    admin = _Admin(l=[NotYetReadable("topic l does not exist"), {0: []}, TWO], r=[{0: []}, TWO])
    (record,) = assert_kafka_equal(admin, [spec()], timeout=30)
    assert record["status"] == "passed" and record["type"] == "kafka_equal"
    assert record["target"] == "l == r" and record["db"] == "kafka"
    rows = record["actual"]["rows"]
    assert rows == [{"partition": 0, "left_records": 2, "right_records": 2},
                    {"partition": 1, "left_records": 1, "right_records": 1}]
    validate({"schema_version": 1, "tests": [{
        "name": "x", "nodeid": "x", "status": "passed", "topology": "single", "services": [],
        "duration": 1.0, "skip_reason": None, "assertions": [record]}]})


def test_a_timeout_fails_with_the_differences_in_the_record():
    right = {0: [rec(0, b"a"), rec(1, b"X")], 1: [rec(0, b"c")]}
    second = {"left": "l2", "right": "r2"}
    admin = _Admin(l=[TWO], r=[right])
    with pytest.raises(AssertionFailed, match="kafka_equal l == r not satisfied within 0.2s") as e:
        assert_kafka_equal(admin, parse_kafka_equal_specs([{"left": "l", "right": "r"}, second]),
                           timeout=0.2, poll=0.05)
    first, rest = e.value.records
    assert first["status"] == "failed" and ": value" in first["detail"]
    diff_rows = [r for r in first["actual"]["rows"] if "difference" in r]
    assert diff_rows[0]["left_offset"] == 1 and diff_rows[0]["right"]["value"] == "b'X'"
    assert rest["status"] == "failed" and rest["detail"] == "not compared: an earlier pair failed"


def test_a_topic_that_never_appears_fails_with_the_read_error():
    admin = _Admin(l=[NotYetReadable("topic l does not exist")], r=[TWO])
    with pytest.raises(AssertionFailed, match="not readable yet: topic l does not exist"):
        assert_kafka_equal(admin, [spec()], timeout=0.1, poll=0.05)


def test_two_empty_topics_fail_at_the_timeout():
    admin = _Admin(l=[{0: []}], r=[{0: []}])
    with pytest.raises(AssertionFailed, match="fewer than min_records"):
        assert_kafka_equal(admin, [spec()], timeout=0.1, poll=0.05)


def test_a_spec_timeout_overrides_the_case_timeout():
    admin = _Admin(l=[{0: []}], r=[{0: []}])
    with pytest.raises(AssertionFailed, match="within 0.1s"):
        assert_kafka_equal(admin, [spec(timeout=0.1)], timeout=3600, poll=0.05)


# ---- KafkaAdmin.read_partitions --------------------------------------------------------------------

class _Msg:
    def __init__(self, partition, offset, value=b"v", key=b"k", headers=None, eof=False):
        self._p, self._o, self._v, self._k, self._h, self._eof = partition, offset, value, key, headers, eof

    def partition(self): return self._p
    def offset(self): return self._o
    def key(self): return self._k
    def value(self): return self._v
    def headers(self): return self._h

    def error(self):
        return SimpleNamespace(code=lambda: KafkaError._PARTITION_EOF) if self._eof else None


class _Consumer:
    def __init__(self, watermarks, messages, exists=True):
        self.watermarks, self.messages, self.exists = watermarks, list(messages), exists
        self.assigned, self.closed = None, False

    def list_topics(self, topic, timeout=None):
        found = SimpleNamespace(error=None, partitions={p: None for p in self.watermarks})
        return SimpleNamespace(topics={topic: found} if self.exists else {})

    def get_watermark_offsets(self, tp, timeout=None, cached=False):
        return self.watermarks[tp.partition]

    def assign(self, tps):
        self.assigned = [(tp.partition, tp.offset) for tp in tps]

    def poll(self, timeout):
        return self.messages.pop(0) if self.messages else None

    def close(self):
        self.closed = True


def _reader(consumer):
    return KafkaAdmin({}, consumer_factory=lambda group: consumer)


def test_read_partitions_reads_every_partition_to_its_captured_high_watermark():
    c = _Consumer({0: (0, 2), 1: (5, 6), 2: (3, 3)}, [
        _Msg(1, 5, b"p1", headers=[("h", b"1")]), _Msg(0, 0, b"a", key=None), _Msg(0, 1, b"b"),
        _Msg(0, 2, b"late")])           # past the captured high watermark: not read
    out = _reader(c).read_partitions("t")
    assert c.assigned == [(0, 0), (1, 5)] and c.closed
    assert out == {0: [{"offset": 0, "key": None, "value": b"a", "headers": []},
                       {"offset": 1, "key": b"k", "value": b"b", "headers": []}],
                   1: [{"offset": 5, "key": b"k", "value": b"p1", "headers": [("h", b"1")]}],
                   2: []}


def test_read_partitions_finishes_a_partition_at_its_end_past_a_transaction_marker():
    # offset 1 is a commit marker: no record, the end of partition says it was passed
    c = _Consumer({0: (0, 2)}, [_Msg(0, 0), _Msg(0, 2, eof=True)])
    assert [r["offset"] for r in _reader(c).read_partitions("t")[0]] == [0]


def test_read_partitions_short_of_the_high_watermark_is_a_partial_read():
    c = _Consumer({0: (0, 3)}, [_Msg(0, 0), _Msg(0, 1, eof=True)])   # an open transaction holds offset 1+
    with pytest.raises(PartialRead, match="2 offset"):
        _reader(c).read_partitions("t", poll_budget=0.05)


def test_read_partitions_of_a_missing_topic_is_not_yet_readable():
    with pytest.raises(NotYetReadable, match="does not exist"):
        _reader(_Consumer({0: (0, 0)}, [], exists=False)).read_partitions("t")
