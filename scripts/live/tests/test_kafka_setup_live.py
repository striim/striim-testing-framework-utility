"""`setup: kafka:` in the live tier: the manifest rules, and the plugin's create/delete bookkeeping.

Hermetic: no Docker, no broker. The manifest is loaded through livetest.manifest.load_manifest; the
plugin's setup runs against an in-memory admin through the real ownership ledger.
"""
from types import SimpleNamespace

import pytest

from livetest import ownership, runident
from livetest.kafkaadmin import KafkaAdmin
from livetest.kafkaspec import KafkaTopicSetup
from livetest.manifest import ManifestError, load_manifest
from livetest.plugin import setup_kafka_topics

_BASE = "name: x\ntql: app.tql\nassert:\n  smoke: true\nrequires: [kafka]\n"


def _write(tmp_path, body):
    p = tmp_path / "test.yaml"
    p.write_text(body)
    return p


def test_setup_kafka_is_parsed_with_defaults(tmp_path):
    m = load_manifest(_write(tmp_path, _BASE + (
        "setup:\n  kafka:\n"
        "    - topic: ${TID}a\n"
        "    - topic: ${TID}b\n      partitions: 4\n      replication: 2\n"
        "      config: {retention.ms: '-1', cleanup.policy: delete}\n")))
    a, b = m.kafka_setup
    assert a == KafkaTopicSetup(topic="${TID}a", partitions=1, replication=1, config={})
    assert b == KafkaTopicSetup(topic="${TID}b", partitions=4, replication=2,
                                config={"retention.ms": "-1", "cleanup.policy": "delete"})
    assert m.bigtable_setup == []


def test_no_setup_key_is_an_empty_list(tmp_path):
    assert load_manifest(_write(tmp_path, _BASE)).kafka_setup == []


def test_setup_kafka_and_bigtable_load_together(tmp_path):
    body = _BASE.replace("requires: [kafka]", "requires: [kafka, bigtable]") + (
        "setup:\n  kafka:\n    - topic: ${TID}a\n"
        "  bigtable:\n    - table: ${TID}emp\n      families: {emp: null}\n")
    m = load_manifest(_write(tmp_path, body))
    assert [s.topic for s in m.kafka_setup] == ["${TID}a"]
    assert [s.table for s in m.bigtable_setup] == ["${TID}emp"]


@pytest.mark.parametrize("body,match", [
    ("    - topic: ${TID}a\n      extra: 1\n", "unknown key"),
    ("    - partitions: 2\n", "needs 'topic'"),
    ("    - topic: 'bad/topic${TID}'\n", "needs 'topic'"),
    ("    - topic: plain\n", "must contain"),
    ("    - topic: ${TID}a\n      partitions: 0\n", "partitions must be a whole number"),
    ("    - topic: ${TID}a\n      partitions: '2'\n", "partitions must be a whole number"),
    ("    - topic: ${TID}a\n      partitions: true\n", "partitions must be a whole number"),
    ("    - topic: ${TID}a\n      replication: 0\n", "replication must be a whole number"),
    ("    - topic: ${TID}a\n      config: [x]\n", "config must be a mapping"),
    ("    - topic: ${TID}a\n      config: {retention.ms: -1}\n", "are strings"),
    ("    - topic: ${TID}a\n    - topic: ${TID}a\n", "a second time"),
    ("    - just-a-string\n", "must be a mapping"),
])
def test_setup_kafka_refuses_a_bad_entry(tmp_path, body, match):
    with pytest.raises(ManifestError, match=match):
        load_manifest(_write(tmp_path, _BASE + "setup:\n  kafka:\n" + body))


def test_setup_kafka_refuses_an_empty_list(tmp_path):
    with pytest.raises(ManifestError, match="non-empty list"):
        load_manifest(_write(tmp_path, _BASE + "setup:\n  kafka: []\n"))


def test_setup_refuses_an_unknown_kind_naming_both_kinds(tmp_path):
    with pytest.raises(ManifestError, match=r"unknown key\(s\) \['postgres'\].*'bigtable', 'kafka'"):
        load_manifest(_write(tmp_path, _BASE + "setup:\n  postgres: []\n"))


def test_setup_must_be_a_mapping(tmp_path):
    with pytest.raises(ManifestError, match="'setup' must be a mapping"):
        load_manifest(_write(tmp_path, _BASE + "setup: [x]\n"))


def test_setup_kafka_needs_kafka_in_requires(tmp_path):
    body = _BASE.replace("requires: [kafka]", "requires: [postgres]") + "setup:\n  kafka:\n    - topic: ${TID}a\n"
    with pytest.raises(ManifestError, match=r"setup.kafka' needs 'requires: \[kafka\]'"):
        load_manifest(_write(tmp_path, body))


# --- the plugin's setup, through the ownership ledger ---------------------------------------------

class _Admin:
    """The KafkaAdmin calls setup and the ledger make, against an in-memory broker."""

    def __init__(self, topics=(), fail_create=False):
        self.topics, self.fail_create = set(topics), fail_create
        self.dsn = {"broker": "localhost:9092", "registry_url": "http://localhost:8081", "seed_topic": "s"}
        self.created, self.deleted = [], []

    def topic_exists(self, topic):
        return topic in self.topics

    def create_topic(self, topic, partitions=1, replication=1, *, config=None):
        if self.fail_create:
            raise RuntimeError("broker down")
        self.topics.add(topic)
        self.created.append((topic, partitions, replication, config))

    def delete_topic(self, topic):
        self.topics.discard(topic)
        self.deleted.append(topic)


def _ledger(tmp_path):
    ident = runident.derive("case", {"SLT_RUN_EPOCH": "run"}, attempt="abcd1234")
    return ownership.Ledger(tmp_path / "ledger.json", ident, {"entries": [], "bindings": {}})


_SPEC = KafkaTopicSetup(topic="${TID}orders", partitions=4, replication=1, config={"retention.ms": "-1"})


def _admins(admin):
    return {"kafka": {"admin": admin, "schema": None}}


def test_setup_creates_the_topic_and_confirms_it_in_the_ledger(tmp_path):
    admin, ledger = _Admin(), _ledger(tmp_path)
    assert setup_kafka_topics([_SPEC], _admins(admin), {"TID": "t1_"}, ledger, "case") == ["t1_orders"]
    assert admin.created == [("t1_orders", 4, 1, {"retention.ms": "-1"})]
    (entry,) = ledger.entries
    assert (entry["kind"], entry["name"], entry["db"], entry["state"]) == (
        "kafka-topic", "t1_orders", "kafka", "confirmed")


def test_setup_refuses_a_topic_that_already_exists_and_leaves_it(tmp_path):
    admin, ledger = _Admin(topics={"t1_orders"}), _ledger(tmp_path)
    with pytest.raises(pytest.fail.Exception, match="collision:kafka-topic:t1_orders"):
        setup_kafka_topics([_SPEC], _admins(admin), {"TID": "t1_"}, ledger, "case")
    assert admin.created == [] and admin.topics == {"t1_orders"} and ledger.entries == []


def test_a_failed_create_leaves_no_ledger_entry(tmp_path):
    admin, ledger = _Admin(fail_create=True), _ledger(tmp_path)
    with pytest.raises(pytest.fail.Exception, match="setup kafka topic 't1_orders'.*broker down"):
        setup_kafka_topics([_SPEC], _admins(admin), {"TID": "t1_"}, ledger, "case")
    assert ledger.entries == []


def test_setup_needs_the_kafka_admin(tmp_path):
    with pytest.raises(AssertionError, match="needs service 'kafka'"):
        setup_kafka_topics([_SPEC], {}, {"TID": "t1_"}, _ledger(tmp_path), "case")


@pytest.mark.parametrize("keep_reason,left", [(None, set()), ("SLT_KEEP_RESOURCES is set", {"t1_orders"})])
def test_ledger_cleanup_deletes_the_topic_unless_the_run_is_kept(tmp_path, keep_reason, left):
    admin, ledger = _Admin(), _ledger(tmp_path)
    setup_kafka_topics([_SPEC], _admins(admin), {"TID": "t1_"}, ledger, "case")
    result = ledger.cleanup(client=None, admins=_admins(admin), ctx=SimpleNamespace(mode="docker"),
                            tokens={}, keep_reason=keep_reason)
    assert admin.topics == left
    if keep_reason is None:
        assert result.owned[0]["state"] == "verified-absent"


# --- KafkaAdmin.create_topic against a fake AdminClient ---------------------------------------------

class _Future:
    def __init__(self, exc=None):
        self.exc = exc

    def result(self, timeout=None):
        if self.exc:
            raise self.exc


class _FakeAdminClient:
    """Creates topics; their metadata shows `lag` fewer partitions for the first `lag_reads` reads."""

    def __init__(self, exists=(), lag_reads=0):
        self.topics, self.lag_reads, self.requests = {t: 1 for t in exists}, lag_reads, []

    def create_topics(self, new_topics):
        out = {}
        for n in new_topics:
            self.requests.append(n)
            if n.topic in self.topics:
                out[n.topic] = _Future(RuntimeError(f"Topic '{n.topic}' already exists."))
            else:
                self.topics[n.topic] = n.num_partitions
                out[n.topic] = _Future()
        return out

    def list_topics(self, timeout=None):
        lagging = self.lag_reads > 0
        self.lag_reads -= 1
        return SimpleNamespace(topics={
            t: SimpleNamespace(error=None, partitions={i: None for i in range(1 if lagging else n)})
            for t, n in self.topics.items()})


def test_create_topic_sends_partitions_replication_and_config(monkeypatch):
    monkeypatch.setattr("livetest.kafkaadmin.time.sleep", lambda s: None)
    fake = _FakeAdminClient(lag_reads=2)
    KafkaAdmin({}, admin=fake).create_topic("t1_orders", 4, 1, config={"retention.ms": "-1"})
    (req,) = fake.requests
    assert (req.topic, req.num_partitions, req.replication_factor, req.config) == (
        "t1_orders", 4, 1, {"retention.ms": "-1"})
    assert fake.lag_reads < 0       # it waited past the reads that showed 1 partition


def test_create_topic_never_adopts_an_existing_topic():
    with pytest.raises(RuntimeError, match="already exists"):
        KafkaAdmin({}, admin=_FakeAdminClient(exists={"t1_orders"})).create_topic("t1_orders", 4)


def test_create_topic_fails_when_the_partitions_never_show(monkeypatch):
    monkeypatch.setattr("livetest.kafkaadmin.time.sleep", lambda s: None)
    with pytest.raises(RuntimeError, match="shows 1 partition"):
        KafkaAdmin({}, admin=_FakeAdminClient(lag_reads=10**9)).create_topic("t1_orders", 4, wait_s=0.01)
