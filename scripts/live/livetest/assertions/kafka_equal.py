"""`assert: kafka_equal:` -- two Kafka topics hold byte-identical records.

Each spec names a `left` and a `right` topic. Both are read whole (every partition, from its low
watermark to the high watermark captured at read time, `KafkaAdmin.read_partitions`) and compared:
with `partition` compared, partition p of one topic against partition p of the other, record i
against record i in offset order; without it, the records of each topic as a multiset. Per record
the compared fields are the key bytes, the value bytes and the headers (name and value bytes, in
order or as a multiset). Timestamps are never compared.

It polls like the other service asserts until the pair is equal or the timeout passes; a pair with
fewer than `min_records` records on either side never passes, so two empty topics are not equal.
"""
from __future__ import annotations

import time
from collections import Counter

from livetest.assertions import AssertionFailed, NotYetReadable, refuse_unknown_keys
from livetest.kafkaspec import TOPIC_RULE, KafkaSpecError, is_topic_name
from livetest.resultschema import build_assertion_result

FIELDS = ("partition", "key", "value", "headers")
HEADER_MODES = ("ordered", "unordered")
SPEC_KEYS = frozenset({"left", "right", "compare", "headers", "min_records", "timeout"})
MAX_DIFFERENCES = 20     # differing records kept in the evidence, per pair
SHOW_CHARS = 200         # escaped text kept per key, value or header value


def parse_kafka_equal_specs(raw) -> list[dict]:
    """A `kafka_equal` assert is a list of `{left, right, compare, headers, min_records, timeout}`.
    Returns copies with the defaults filled in; the manifest's own specs are not changed."""
    if not isinstance(raw, list) or not raw:
        raise KafkaSpecError("'assert.kafka_equal' must be a non-empty list of specs")
    out = []
    for i, spec in enumerate(raw):
        where = f"assert.kafka_equal[{i}]"
        if not isinstance(spec, dict):
            raise KafkaSpecError(f"{where} must be a mapping with 'left' and 'right', got {spec!r}")
        refuse_unknown_keys(spec, SPEC_KEYS, where, KafkaSpecError)
        for side in ("left", "right"):
            if not is_topic_name(spec.get(side)):
                raise KafkaSpecError(f"{where} needs '{side}' ({TOPIC_RULE}), got {spec.get(side)!r}")
        if spec["left"] == spec["right"]:
            raise KafkaSpecError(f"{where}: 'left' and 'right' name the same topic {spec['left']!r}")
        compare = spec.get("compare", list(FIELDS))
        if (not isinstance(compare, list) or not compare or len(set(compare)) != len(compare)
                or not all(isinstance(f, str) for f in compare) or not set(compare) <= set(FIELDS)):
            raise KafkaSpecError(f"{where}.compare must be a non-empty list of distinct {list(FIELDS)}, "
                                 f"got {compare!r}")
        if set(compare) == {"partition"}:
            raise KafkaSpecError(f"{where}.compare needs at least one of key, value, headers beside partition")
        headers = spec.get("headers", "ordered")
        if headers not in HEADER_MODES:
            raise KafkaSpecError(f"{where}.headers must be one of {list(HEADER_MODES)}, got {headers!r}")
        if "headers" in spec and "headers" not in compare:
            raise KafkaSpecError(f"{where}.headers is set, but 'compare' leaves headers out")
        min_records = spec.get("min_records", 1)
        if isinstance(min_records, bool) or not isinstance(min_records, int) or min_records < 1:
            raise KafkaSpecError(f"{where}.min_records must be a whole number of at least 1, got {min_records!r}")
        timeout = spec.get("timeout")
        if timeout is not None and (isinstance(timeout, bool) or not isinstance(timeout, (int, float))
                                    or timeout <= 0):
            raise KafkaSpecError(f"{where}.timeout must be a number of seconds above 0, got {timeout!r}")
        out.append({**spec, "compare": [f for f in FIELDS if f in compare], "headers": headers,
                    "min_records": min_records, "timeout": timeout})
    return out


# ---- comparison ------------------------------------------------------------------------------

def _show(raw):
    """Bytes as escaped text (repr-style), cut to SHOW_CHARS."""
    if raw is None:
        return None
    text = repr(bytes(raw))
    if len(text) > SHOW_CHARS:
        text = text[:SHOW_CHARS] + f"...[{len(raw)} bytes]"
    return text


def _shown(rec) -> dict | None:
    if rec is None:
        return None
    return {"key": _show(rec["key"]), "value": _show(rec["value"]),
            "headers": [[str(name), _show(value)] for name, value in rec["headers"]]}


def _headers_key(headers, mode: str):
    pairs = [(str(name), None if value is None else bytes(value)) for name, value in headers]
    if mode == "unordered":
        return tuple(sorted(pairs, key=lambda h: (h[0], h[1] is not None, h[1] or b"")))
    return tuple(pairs)


def _view(rec, compare, header_mode) -> tuple:
    """The compared fields of one record, as a hashable tuple."""
    out = []
    if "key" in compare:
        out.append(None if rec["key"] is None else bytes(rec["key"]))
    if "value" in compare:
        out.append(None if rec["value"] is None else bytes(rec["value"]))
    if "headers" in compare:
        out.append(_headers_key(rec["headers"], header_mode))
    return tuple(out)


def _differing_fields(left, right, compare, header_mode) -> list[str]:
    fields = [f for f in ("key", "value", "headers") if f in compare]
    lv, rv = _view(left, compare, header_mode), _view(right, compare, header_mode)
    return [f for f, a, b in zip(fields, lv, rv) if a != b]


def _difference(partition, left, right, fields, left_partition=None, right_partition=None) -> dict:
    return {"partition": partition,
            "left_partition": left_partition if left_partition is not None else (partition if left else None),
            "right_partition": right_partition if right_partition is not None else (partition if right else None),
            "left_offset": left["offset"] if left else None,
            "right_offset": right["offset"] if right else None,
            "fields": fields, "left": _shown(left), "right": _shown(right)}


def compare_topics(left: dict, right: dict, spec: dict) -> tuple[bool, str, dict]:
    """Compare two `read_partitions` results. Returns (equal, detail, report), the report holding
    the record counts per partition and up to MAX_DIFFERENCES differing records."""
    compare, mode = spec["compare"], spec["headers"]
    counts = {"left": {p: len(r) for p, r in sorted(left.items())},
              "right": {p: len(r) for p, r in sorted(right.items())}}
    totals = (sum(counts["left"].values()), sum(counts["right"].values()))
    problems, diffs, ndiff = [], [], 0

    def note(d):
        nonlocal ndiff
        ndiff += 1
        if len(diffs) < MAX_DIFFERENCES:
            diffs.append(d)

    if "partition" in compare:
        if len(left) != len(right):
            problems.append(f"left has {len(left)} partition(s), right has {len(right)}")
        for p in sorted(set(left) | set(right)):
            lrecs, rrecs = left.get(p, []), right.get(p, [])
            if p in left and p in right and len(lrecs) != len(rrecs):
                problems.append(f"partition {p}: left has {len(lrecs)} record(s), right has {len(rrecs)}")
            if p not in left or p not in right:
                continue
            for i in range(max(len(lrecs), len(rrecs))):
                lr = lrecs[i] if i < len(lrecs) else None
                rr = rrecs[i] if i < len(rrecs) else None
                if lr is None or rr is None:
                    note(_difference(p, lr, rr, ["missing"]))
                    continue
                fields = _differing_fields(lr, rr, compare, mode)
                if fields:
                    note(_difference(p, lr, rr, fields))
    else:
        if totals[0] != totals[1]:
            problems.append(f"left has {totals[0]} record(s), right has {totals[1]}")
        lflat = [(p, r) for p in sorted(left) for r in left[p]]
        rflat = [(p, r) for p in sorted(right) for r in right[p]]
        remaining = Counter(_view(r, compare, mode) for _p, r in rflat)
        unmatched_left = []
        for p, r in lflat:
            v = _view(r, compare, mode)
            if remaining[v]:
                remaining[v] -= 1
            else:
                unmatched_left.append((p, r))
        left_views = Counter(_view(r, compare, mode) for _p, r in lflat)
        unmatched_right = []
        for p, r in rflat:      # the right records the left side has fewer of, in read order
            v = _view(r, compare, mode)
            if left_views[v]:
                left_views[v] -= 1
            else:
                unmatched_right.append((p, r))
        for p, r in unmatched_left:
            note(_difference(None, r, None, ["unmatched"], left_partition=p))
        for p, r in unmatched_right:
            note(_difference(None, None, r, ["unmatched"], right_partition=p))
    if ndiff:
        first = diffs[0]
        where = (f"partition {first['partition']}" if first["partition"] is not None
                 else f"left partition {first['left_partition']}" if first["left"] is not None
                 else f"right partition {first['right_partition']}")
        problems.append(f"{ndiff} differing record(s); first at {where}, left offset {first['left_offset']}, "
                        f"right offset {first['right_offset']}: {', '.join(first['fields'])}")
    least = spec["min_records"]
    if totals[0] < least or totals[1] < least:
        problems.append(f"fewer than min_records {least}: left has {totals[0]} record(s), right has {totals[1]}")
    report = {"counts": counts, "differences": diffs, "difference_count": ndiff}
    return (not problems, "; ".join(problems) or "ok", report)


def _rows(report: dict | None) -> list[dict]:
    """The evidence rows: one per partition with both sides' counts, then each kept difference."""
    if report is None:
        return []
    lc, rc = report["counts"]["left"], report["counts"]["right"]
    rows = [{"partition": p, "left_records": lc.get(p), "right_records": rc.get(p)}
            for p in sorted(set(lc) | set(rc))]
    rows += [{"difference": i, **d} for i, d in enumerate(report["differences"])]
    return rows


def _record(spec, status, detail, report) -> dict:
    actual = None
    if report is not None:
        actual = {"kind": "rows", "rows": _rows(report)}
    return build_assertion_result(type="kafka_equal", status=status, spec=spec,
                                  target=f"{spec['left']} == {spec['right']}", db="kafka",
                                  detail=detail, expected=None, actual=actual)


def _evaluate(admin, spec, timeout, poll, status_probe, progress) -> tuple[bool, str, dict | None]:
    deadline = time.monotonic() + timeout
    detail, report = "never read", None
    while True:
        if status_probe:
            status_probe()
        budget = max(0.5, min(8.0, deadline - time.monotonic()))
        try:
            left = admin.read_partitions(spec["left"], poll_budget=budget)
            right = admin.read_partitions(spec["right"], poll_budget=budget)
        except NotYetReadable as exc:
            detail = f"not readable yet: {exc}"
        else:
            equal, detail, report = compare_topics(left, right, spec)
            if equal:
                if time.monotonic() > deadline:
                    return False, f"the topics matched only after the {timeout}s deadline", report
                return True, "ok", report
        if time.monotonic() >= deadline:
            return False, detail, report
        if progress:
            try:
                progress(timeout - (deadline - time.monotonic()), float(timeout))
            except Exception:
                pass
        time.sleep(max(0.0, min(poll, deadline - time.monotonic())))


def assert_kafka_equal(admin, specs: list[dict], *, timeout, poll: float = 1.0, status_probe=None,
                       progress=None) -> list[dict]:
    """Assert each pair in `specs` (parse_kafka_equal_specs, topics rendered) through `admin`, one
    after another, each until it is equal or its own `timeout` (else the case's) passes. Returns
    one passed record per pair; on a failure raises AssertionFailed carrying every pair's record."""
    records = []
    for i, spec in enumerate(specs):
        ok, detail, report = _evaluate(admin, spec, spec.get("timeout") or timeout, poll, status_probe, progress)
        records.append(_record(spec, "passed" if ok else "failed", detail, report))
        if not ok:
            for rest in specs[i + 1:]:
                records.append(_record(rest, "failed", "not compared: an earlier pair failed", None))
            raise AssertionFailed(
                f"kafka_equal {spec['left']} == {spec['right']} not satisfied within "
                f"{spec.get('timeout') or timeout}s: {detail}", records)
    return records
