"""Progress faults must land inside a declared window, without live transports."""
import pytest
from livetest.manifest import _normalize_recover, ManifestError


def spec(**extra):
    return dict(kind="target-count", db="postgres-target", table="qatarget.rows",
                above=2, below=10, timeout="1s", poll="100ms", **extra)


def test_manifest_accepts_trigger_and_keeps_delay_defaults():
    got = _normalize_recover({"mode": "stop", "trigger": spec()}, "test.yaml")
    assert got["trigger"]["timeout"] == 1
    assert got["after"] == 0


@pytest.mark.parametrize("update", [{"bogus": 1}, {"above": True}, {"below": 2},
    {"timeout": 0}, {"poll": 0}, {"db": "oracle"}, {"kind": "guess"}])
def test_invalid_trigger_refused(update):
    with pytest.raises(ManifestError, match="invalid-progress-trigger"):
        _normalize_recover({"mode": "stop", "trigger": {**spec(), **update}}, "test.yaml")


def test_trigger_and_after_refused():
    with pytest.raises(ManifestError, match="invalid-progress-trigger"):
        _normalize_recover({"mode": "stop", "after": 1, "trigger": spec()}, "test.yaml")


class Clock:
    def __init__(self): self.t = 0
    def now(self): return self.t
    def sleep(self, seconds): self.t += seconds


def test_wait_uses_open_count_window():
    from livetest.progress import normalize, wait
    clock = Clock(); values = iter([0, 2, 3])
    found = wait(normalize(spec()), lambda left: next(values), now=clock.now, sleep=clock.sleep)
    assert found["value"] == 3 and found["held"] is True
    assert found["observedAt"] == pytest.approx(.2)


@pytest.mark.parametrize("values", [[10], [11], [0]*20])
def test_finished_or_never_started_does_not_fault(values):
    from livetest.progress import normalize, wait, ProgressError
    clock = Clock(); values = iter(values)
    with pytest.raises(ProgressError):
        wait(normalize(spec()), lambda left: next(values), now=clock.now, sleep=clock.sleep)


def test_late_read_cannot_satisfy():
    from livetest.progress import normalize, wait, ProgressError
    clock = Clock()
    def read(left): clock.t += 2; return 3
    with pytest.raises(ProgressError):
        wait(normalize(spec()), read, now=clock.now, sleep=clock.sleep)


def test_a_timed_out_read_is_retried_until_the_window_opens():
    # A Striim status read or a count that times out under load is not a failure until the deadline.
    from livetest.progress import normalize, wait
    class ReadTimeout(Exception):   # as requests names it; the client raises its own error from it
        pass
    def striim_error():
        try:
            raise ReadTimeout("HTTPConnectionPool(host='localhost', port=9080)")
        except ReadTimeout as cause:
            try:
                raise RuntimeError("could not read status for app") from cause
            except RuntimeError as e:
                return e
    clock = Clock(); results = iter([TimeoutError("Read timed out"), striim_error(), 3])
    def read(left):
        r = next(results)
        if isinstance(r, Exception): raise r
        return r
    found = wait(normalize(spec()), read, now=clock.now, sleep=clock.sleep)
    assert found["value"] == 3 and found["held"] is True


def test_timed_out_reads_to_the_deadline_name_the_last_one():
    from livetest.progress import normalize, wait, ProgressError
    clock = Clock()
    def read(left): raise TimeoutError("Read timed out")
    with pytest.raises(ProgressError, match="progress-deadline: last observed None; last read timed out: Read timed out"):
        wait(normalize(spec()), read, now=clock.now, sleep=clock.sleep)


def test_a_read_that_fails_otherwise_still_fails_at_once():
    from livetest.progress import normalize, wait, ProgressError
    clock = Clock(); calls = []
    def read(left): calls.append(left); raise ValueError("relation does not exist")
    with pytest.raises(ProgressError, match="progress-read-error: relation does not exist"):
        wait(normalize(spec()), read, now=clock.now, sleep=clock.sleep)
    assert len(calls) == 1


def test_a_progress_error_from_the_read_is_not_retried():
    from livetest.progress import normalize, wait, ProgressError
    clock = Clock(); calls = []
    def read(left): calls.append(left); raise ProgressError("progress-app-not-running")
    with pytest.raises(ProgressError, match="progress-app-not-running"):
        wait(normalize(spec()), read, now=clock.now, sleep=clock.sleep)
    assert len(calls) == 1


def test_checkpoint_advance_uses_selected_numeric_field():
    from livetest.progress import normalize, checkpoint_position
    s = normalize({"kind": "checkpoint", "timeout": "2s"})
    assert s["field"] == "serialNo"
    assert checkpoint_position([{"serialNo": 1}, {"serialNo": 3}], s["field"]) == 3
    with pytest.raises(ValueError): checkpoint_position([{"different": 3}], "serialNo")


def test_lsn_keeps_full_64_bit_position():
    from livetest.progress import lsn
    assert lsn("1/FFFFFFFF") == 8589934591
    with pytest.raises(ValueError): lsn("1/100000000")


def test_reader_checks_ownership_before_database_read():
    from livetest.progress import normalize, reader, ProgressError
    with pytest.raises(ProgressError, match="progress-target-not-owned"):
        reader(normalize(spec()), admins={}, tokens={}, client=None, app="N.A",
               owned=lambda *args: False)


def test_kafka_offset_reads_and_closes_consumer(monkeypatch):
    from livetest.progress import kafka_position
    from types import SimpleNamespace
    calls = []
    class Consumer:
        def get_watermark_offsets(self, tp, timeout, cached):
            calls.append((tp.topic, tp.partition, timeout, cached)); return 0, 12
        def committed(self, tps, timeout):
            return [SimpleNamespace(offset=7, error=None)]
        def close(self): calls.append("closed")
    admin = SimpleNamespace(_consumer=lambda group: Consumer())
    s = {"topic": "events", "partition": 1, "kind": "kafka-end"}
    assert kafka_position(admin, s, 1) == 12
    assert calls[-1] == "closed"
    assert kafka_position(admin, {**s, "kind": "kafka-consumer", "group": "reader"}, 1) == 7


def test_postgres_count_and_slot_use_bounded_parameterized_reads(monkeypatch, tmp_path):
    from livetest.progress import normalize, reader
    import livetest.lifecycle as lc
    calls = []
    class Probe:
        def __init__(self, admin): pass
        def query(self, sql, params=None, remaining=10):
            calls.append((sql, params, remaining))
            return [("1/FFFFFFFF",)] if "pg_replication_slots" in sql else [(4,)]
    monkeypatch.setattr(lc, "PgProbe", Probe)
    from types import SimpleNamespace
    from livetest.ownership import Ledger
    ledger = Ledger(tmp_path / "ledger.json", SimpleNamespace(attempt="current"), {"entries": []}, env={})
    ledger.add("pg-table", "qatarget.rows", "postgres-target", "confirmed")
    ledger.add("pg-slot", "owned_slot", "postgres-target", "confirmed")
    kw = dict(admins={"postgres-target": {"admin": object()}}, tokens={}, client=None,
              app="N.A", owned=ledger.owns)
    assert reader(normalize(spec()), **kw)(.5) == 4
    assert calls[-1] == ('SELECT count(*) FROM "qatarget"."rows"', None, .5)
    s = normalize(dict(kind="postgres-slot", db="postgres-target", slot="owned_slot", above="0/10"))
    assert reader(s, **kw)(.2) == 8589934591
    assert calls[-1][1:] == (("owned_slot",), .2)


@pytest.mark.parametrize("route", ["spanner-google", "spanner-postgres"])
def test_spanner_count_snapshot_closes_and_has_rpc_deadline(route, tmp_path):
    from livetest.progress import normalize, reader
    from types import SimpleNamespace
    calls = []
    class Snapshot:
        def __enter__(self): return self
        def __exit__(self, *args): calls.append("closed")
        def execute_sql(self, sql, timeout): calls.append((sql, timeout)); return [(4,)]
    admin = SimpleNamespace(_db=lambda: SimpleNamespace(snapshot=Snapshot))
    s = normalize({**spec(), "db": route, "table": "rows"})
    from livetest.ownership import Ledger
    ledger = Ledger(tmp_path / "ledger.json", SimpleNamespace(attempt="current"), {"entries": []}, env={})
    ledger.add("spanner-table", "rows", route, "confirmed")
    read = reader(s, admins={route: {"admin": admin}}, tokens={}, client=None,
                  app="N.A", owned=ledger.owns)
    assert read(.3) == 4 and calls[-1] == "closed"
    assert calls[0][1] == .3


def test_status_cannot_use_up_deadline_then_send_read():
    from livetest.progress import normalize, wait, ProgressError
    clock = Clock()
    def status(): clock.t += 2; return "RUNNING"
    with pytest.raises(ProgressError):
        wait(normalize(spec()), lambda left: pytest.fail("read after deadline"),
             now=clock.now, sleep=clock.sleep, status=status)


@pytest.mark.parametrize("kind", ["postgres-slot", "kafka-end", "kafka-consumer"])
def test_progress_reader_uses_real_confirmed_ledger(kind, tmp_path, monkeypatch):
    from types import SimpleNamespace
    from livetest import progress, ownership, lifecycle
    ledger = ownership.Ledger(tmp_path / "ledger.json", SimpleNamespace(attempt="current"),
                              {"entries": []}, env={})
    calls = []
    class Probe:
        def __init__(self, admin): pass
        def query(self, sql, params=None, remaining=10):
            calls.append((sql, params, remaining)); return [("0/20",)]
    class Consumer:
        def get_watermark_offsets(self, tp, timeout, cached):
            calls.append((tp.topic, tp.partition, timeout)); return (0, 32)
        def committed(self, tps, timeout):
            calls.append((tps[0].topic, tps[0].partition, timeout))
            return [SimpleNamespace(offset=32, error=None)]
        def close(self): pass
    monkeypatch.setattr(lifecycle, "PgProbe", Probe)
    if kind == "postgres-slot":
        db, resource, name = "postgres-source", "pg-slot", "case_slot"
        spec = {"kind": kind, "db": db, "slot": "${PG_SLOT}", "above": "0/10"}
    else:
        db, resource, name = "kafka", "kafka-topic", "case_events"
        spec = {"kind": kind, "topic": "${TID}events", "partition": 0, "above": 16}
        if kind == "kafka-consumer": spec["group"] = "${TID}reader"
    entry = ledger.add(resource, name, db, "confirmed")
    admin = SimpleNamespace(_consumer=lambda group: Consumer())
    kwargs = dict(admins={db: {"admin": admin}}, tokens={"PG_SLOT": "case_slot", "TID": "case_"},
                  client=None, app="N.A", owned=ledger.owns)
    normalized = progress.normalize(spec)
    assert progress.reader(normalized, **kwargs)(.5) == 32
    assert len(calls) == 1
    for field, value in [("state", "intended"), ("attempt", "prior"), ("db", "other-route")]:
        original = entry[field]; entry[field] = value
        with pytest.raises(progress.ProgressError, match="progress-target-not-owned"):
            progress.reader(normalized, **kwargs)
        assert len(calls) == 1
        entry[field] = original


@pytest.mark.parametrize('value', [10, 11])
def test_post_interrupt_read_refuses_work_finished_during_stop(value):
    from livetest import progress
    clock = Clock()
    with pytest.raises(progress.ProgressError, match='fault-missed') as err:
        progress.after_interrupt(progress.normalize(spec()), lambda left: value, now=clock.now)
    assert err.value.after_interrupt['value'] == value


def test_post_interrupt_read_has_its_own_bounded_deadline():
    from livetest import progress
    clock = Clock(); budgets = []
    clock.t = 120  # an asynchronous STOP took longer than the trigger window
    got = progress.after_interrupt(progress.normalize(spec()), lambda left: budgets.append(left) or 4, now=clock.now)
    assert got['value'] == 4 and got['observedAt'] == 120 and budgets == [1]
    def late(left): clock.t += left + 0.1; return 4
    with pytest.raises(progress.ProgressError, match='fault-missed'):
        progress.after_interrupt(progress.normalize(spec()), late, now=clock.now)


def test_repeated_absolute_trigger_is_refused():
    with pytest.raises(ManifestError, match='invalid-progress-trigger'):
        _normalize_recover({'mode':'stop','times':2,'trigger':spec()}, 'test.yaml')


def test_checkpoint_after_legacy_kill_records_dead_api_without_missing_the_fault():
    from types import SimpleNamespace
    from livetest import progress
    s = progress.normalize({'kind': 'checkpoint', 'above': 0, 'timeout': '1s'})
    def unavailable(*args, **kwargs):
        raise ConnectionError('checkpoint API unavailable after all app nodes were killed')
    read = progress.reader(s, admins={}, tokens={}, client=SimpleNamespace(checkpoint_history=unavailable),
                           app='N.app', owned=lambda *args: False)
    observation = progress.after_interrupt(s, read)
    assert observation['value'] is None
    assert 'checkpoint API unavailable' in observation['error']
    assert observation['observedAt'] is not None and observation['observedUtc']


def test_unreadable_target_count_still_refuses_an_unproven_fault_boundary():
    from livetest import progress
    def unavailable(left): raise ConnectionError('target count unavailable')
    with pytest.raises(progress.ProgressError, match='fault-missed'):
        progress.after_interrupt(progress.normalize(spec()), unavailable)


def _utc(value):
    from datetime import datetime
    stamp = datetime.fromisoformat(value)
    assert stamp.tzinfo is not None
    return stamp


def test_fault_record_carries_utc_beside_issued_and_deadline():
    from livetest.progress import normalize, at_fault
    clock = Clock(); values = iter([3, 3, 4]); records = []
    at_fault(normalize(spec()), lambda left: next(values), lambda: None, record=records.append,
             cycle=1, now=clock.now, sleep=clock.sleep)
    row = records[-1]["actual"]["rows"][0]
    issued, deadline = _utc(row["issuedUtc"]), _utc(row["deadlineUtc"])
    # the deadline is one trigger timeout (1s) after the wait began, at t=0; issued at t=0
    assert (deadline - issued).total_seconds() == pytest.approx(1.0, abs=0.05)


def test_timed_fault_record_has_issued_utc_and_no_deadline():
    from livetest.progress import at_fault
    records = []
    at_fault(None, lambda left: "RUNNING", lambda: None, record=records.append, cycle=1)
    row = records[-1]["actual"]["rows"][0]
    _utc(row["issuedUtc"])
    assert row["deadline"] is None and row["deadlineUtc"] is None


def test_refused_fault_record_carries_deadline_utc():
    from livetest.progress import normalize, at_fault, ProgressError
    clock = Clock(); records = []
    with pytest.raises(ProgressError):
        at_fault(normalize(spec()), lambda left: 0, lambda: pytest.fail("issued"),
                 record=records.append, cycle=1, now=clock.now, sleep=clock.sleep)
    row = records[-1]["actual"]["rows"][0]
    _utc(row["deadlineUtc"])
    assert row["issuedAt"] is None and row["issuedUtc"] is None


@pytest.mark.parametrize("route", ["vertica-target", "vertica-eon-target", "vertica-source", "vertica-eon-source"])
def test_vertica_count_reads_an_owned_table_within_the_deadline(route, tmp_path):
    from types import SimpleNamespace
    from livetest import progress
    from livetest.ownership import Ledger
    from livetest.verticaadmin import VerticaAdmin
    schema = "qatarget" if route.endswith("target") else "qasource"
    calls = []
    def connect(**kw):
        calls.append(kw)
        def execute(sql): calls.append(sql)
        return SimpleNamespace(cursor=lambda: SimpleNamespace(execute=execute, fetchall=lambda: [(4,)]),
                               close=lambda: calls.append("closed"))
    admin = VerticaAdmin({"host": "h", "port": 5433, f"{schema[2:]}_schema": schema, f"{schema[2:]}_user": schema},
                         connect=connect, role=schema[2:])
    ledger = Ledger(tmp_path / "ledger.json", SimpleNamespace(attempt="current"), {"entries": []}, env={})
    ledger.add("vertica-table", f"{schema}.case_rows", route, "confirmed")
    kw = dict(admins={route: {"admin": admin}}, tokens={"TID": "case_", "S": schema.upper()}, client=None,
              app="N.A", owned=ledger.owns)
    for table in ("${TID}rows", "${S}.${TID}ROWS", '"${TID}rows"'):
        read = progress.reader(progress.normalize({**spec(), "db": route, "table": table}), **kw)
        assert read(.3) == 4
        assert calls[-2] == f"SELECT COUNT(*) FROM {schema}.case_rows" and calls[-1] == "closed"
        assert calls[-3]["connection_timeout"] == .3
    for table in ("${TID}other", "public.${TID}rows"):
        with pytest.raises(progress.ProgressError, match="not-owned|invalid-progress-target"):
            progress.reader(progress.normalize({**spec(), "db": route, "table": table}), **kw)
    with pytest.raises(progress.ProgressError, match="progress-target-not-owned"):
        progress.reader(progress.normalize({**spec(), "db": route, "table": "rows"}), **{**kw, "admins": {}})


def test_vertica_admin_route_is_not_a_trigger_target():
    with pytest.raises(ManifestError, match="unsupported database route"):
        _normalize_recover({"mode": "stop", "trigger": {**spec(), "db": "vertica-admin"}}, "test.yaml")
