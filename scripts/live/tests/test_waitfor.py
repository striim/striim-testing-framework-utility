"""`wait_for:` (livetest/waitfor.py), `recover.while_down` / `restore_all`, `assert.running` and
`action: run_script`: what the loader accepts and refuses, and each engine function on its own.
Their dispatch by the plugin is tests/lifecycle/test_multi_app_exec.py."""
from __future__ import annotations

import time
from types import SimpleNamespace

import pytest

from livetest import appactions, evidence, recovery, waitfor
from livetest.assertions import AssertionFailed, NotYetReadable
from livetest.assertions.running import assert_running
from livetest.manifest import ManifestError, load_manifest

COUNT = "{db: postgres-target, table: t, rows: 1}"
WAIT = "wait_for: {counts: [" + COUNT + "]}"
BASE = """\
name: x
tql: app.tql
requires: [postgres]
"""
ASSERT = "assert:\n  smoke: true\n  data: [{target: t, rows: 1}]\n"
RECOVER = BASE + ASSERT + "recover: {mode: stop, "


def _load(tmp_path, body, tql="CREATE APPLICATION ${APP};\n"):
    d = tmp_path / "case"
    d.mkdir(exist_ok=True)
    (d / "app.tql").write_text(tql)
    (d / "s.sql").write_text("SELECT 1")
    (d / "step.sh").write_text("true\n")
    (tmp_path / "outside.sh").write_text("true\n")
    (d / "test.yaml").write_text(body)
    return load_manifest(d / "test.yaml")


def _seed(entry):
    return BASE + ASSERT + "seed: [{file: s.sql, " + entry + "}]\n"


def _script(keys):
    return BASE + ASSERT + "action: [{type: run_script, " + keys + "}]\n"


# --- the loader ------------------------------------------------------------------------------

def test_a_seed_with_wait_for_is_still_a_seed_tuple(tmp_path):
    m = _load(tmp_path, _seed("when: post_start, after: 5s, wait_for: {timeout: 60s, counts: "
                              "[{db: postgres-target, table: t, where: \"k = 'x'\", min_rows: 2}]}"))
    assert m.seed_files == [("postgres-source", "s.sql", "post_start", 5.0)]
    assert m.seed_files[0].wait_for == {
        "counts": [{"db": "postgres-target", "table": "t", "where": "k = 'x'", "min_rows": 2}],
        "timeout": 60.0, "poll": 1.0}


def test_while_down_and_run_script_are_normalized(tmp_path):
    m = _load(tmp_path, RECOVER + "while_down: {seed: [{file: s.sql, after: 2s, " + WAIT + "}], " + WAIT + "}}\n")
    down = m.recover["while_down"]
    assert down["seed"] == [("postgres-source", "s.sql", 2.0, down["wait_for"])]
    assert down["wait_for"]["timeout"] is None          # the case's own timeout
    m = _load(tmp_path, _script("file: step.sh, args: [--all, 3], env: {A: '${PG_PASSWORD}', B: 2}, timeout: 5m"))
    assert m.action_specs == [{"type": "run_script", "file": "step.sh", "args": ["--all", "3"],
                               "env": {"A": "${PG_PASSWORD}", "B": "2"}, "timeout": 300.0, "wait_for": None}]


@pytest.mark.parametrize("wait, message", [
    ("[]", "must be a mapping with 'counts'"),
    ("{}", "needs 'counts'"),
    ("{counts: []}", "needs 'counts'"),
    ("{counts: [t]}", r"counts\[0\] must be a mapping"),
    ("{counts: [" + COUNT + "], tiemout: 5}", "unknown key.*tiemout"),
    ("{counts: [" + COUNT + "], timeout: 0}", "wait_for.timeout.*greater than 0"),
    ("{counts: [" + COUNT + "], poll: soon}", "wait_for.poll"),
    ("{counts: [{db: postgres-target, table: t, row: 1}]}", "unknown key.*row"),
    ("{counts: [{table: t, rows: 1}]}", "non-empty 'db'"),
    ("{counts: [{db: postgres-target, table: '', rows: 1}]}", "non-empty 'table'"),
    ("{counts: [{db: postgres-target, table: t}]}", "exactly one of 'rows' and 'min_rows'"),
    ("{counts: [{db: postgres-target, table: t, rows: 1, min_rows: 1}]}", "exactly one of 'rows' and 'min_rows'"),
    ("{counts: [{db: postgres-target, table: t, rows: -1}]}", "integer >= 0"),
    ("{counts: [{db: postgres-target, table: t, rows: true}]}", "integer >= 0"),
    ("{counts: [{db: postgres-target, table: t, min_rows: 0}]}", "integer >= 1"),
    ("{counts: [{db: postgres-target, table: t, rows: 1, where: 'a = 1; DROP TABLE t'}]}", "without ';'"),
    ("{counts: [{db: kafka, table: t, rows: 1}]}", "no SQL tables"),
    ("{counts: [{db: spanner-google, table: t, rows: 1}]}", "not a route of a service in 'requires'"),
])
def test_an_unclear_wait_for_is_refused(tmp_path, wait, message):
    with pytest.raises(ManifestError, match=message):
        _load(tmp_path, _seed("when: post_start, wait_for: " + wait))


@pytest.mark.parametrize("body, message", [
    (_seed(WAIT), "'wait_for' with 'when: pre_deploy'"),
    (BASE + ASSERT + "ddl: [{file: s.sql, " + WAIT + "}]\n", "unknown key.*wait_for"),
    (BASE + ASSERT + "action: [{type: drop_recreate_app, app: a, seed: [{file: s.sql, " + WAIT + "}]}]\n",
     "unknown key.*wait_for"),
    (RECOVER + "while_down: {}}\n", "'seed' and/or 'wait_for'"),
    (RECOVER + "while_down: {seeds: [s.sql]}}\n", "unknown key.*seeds"),
    (RECOVER + "while_down: {seed: []}}\n", "at least one file"),
    (RECOVER + "while_down: {seed: [{file: s.sql, when: post_start}]}}\n", "runs while the app is stopped"),
    (RECOVER + "while_down: {seed: [{file: s.sql, afetr: 1}]}}\n", "unknown key.*afetr"),
    (RECOVER + "while_down: {seed: [s.sql]}, times: 2}\n", "'times: 1'"),
    (RECOVER + "while_down: {seed: [s.sql]}, expect_running: false}\n", "'expect_running: true'"),
    (RECOVER.replace("stop", "kill") + "while_down: {seed: [s.sql]}}\n", "mode stop or quiesce"),
    (RECOVER + "while_down: {wait_for: {counts: [{db: oracle, table: t, rows: 1}]}}}\n", "not a route"),
    (RECOVER + "while_down: {seed: [{file: s.sql, wait_for: {counts: [{db: oracle, table: t, rows: 1}]}}]}}\n",
     "not a route"),
    (RECOVER + "restore_all: true}\n", "needs 'mode: kill'"),
    (RECOVER.replace("stop", "kill") + "restore_all: false}\n", "must be true"),
    (RECOVER.replace("stop", "kill") + "restore_all: true, expect_running: false}\n", "cannot be combined"),
    (RECOVER.replace("stop", "kill") + "restore_all: true}\nexpect_halt: true\nexpect_halt_contains: [x]\n",
     "restore_all"),
    (BASE + "expect_halt: true\nexpect_halt_contains: [x]\nassert: {smoke: true}\n"
     "recover: {mode: stop, while_down: {seed: [s.sql]}}\n", "recover.while_down"),
    (RECOVER + "while_down: {seed: [{file: s.sql, db: oracle}]}}\n", "not a route"),
    (RECOVER + "while_down: {seed: [missing.sql]}}\n", "missing.sql"),
    (BASE + "assert: {smoke: true, running: true}\nxfail: {reason: r, tiers: [running]}\n", "running"),
    (BASE + ASSERT + "xfail: {reason: r, tiers: [wait_for]}\n", "wait_for"),
    (BASE + ASSERT + "xfail: {reason: r, tiers: [run_script]}\n", "run_script"),
    (BASE + "assert: {smoke: true, running: yes please}\n", "'assert.running' must be true"),
    (BASE + "assert: {running: true}\nexpect_halt: true\nexpect_halt_contains: [x]\n", "cannot be combined"),
    (BASE + ASSERT + "  running: true\nrecover: {mode: stop, expect_running: false}\n", "cannot be combined"),
    (BASE + "assert: {smoke: true, running: true}\nrecover: {mode: stop}\n", "beyond 'smoke' and 'running'"),
    (_script("file: step.py"), "ending in .sh"),
    (_script("file: missing.sh"), "missing.sh"),
    (_script("file: ../outside.sh"), "outside.sh"),
    (_script("file: step.sh, local: true"), "local"),
    (_script("file: step.sh, shell: zsh"), "unknown key.*shell"),
    (_script("file: step.sh, args: --all"), "'args' must be a list"),
    (_script("file: step.sh, args: ['pw=${PG_SOURCE_PASSWORD}']"), "carries the credential"),
    (_script("file: step.sh, env: [A]"), "'env' must map"),
    (_script("file: step.sh, env: {A-B: 1}"), "'env' must map"),
    (_script("file: step.sh, timeout: 0"), "run_script timeout.*greater than 0"),
    (_script("file: step.sh, wait_for: {counts: [{db: oracle, table: t, rows: 1}]}"), "not a route"),
])
def test_an_unclear_setting_is_refused(tmp_path, body, message):
    with pytest.raises(ManifestError, match=message):
        _load(tmp_path, body)


@pytest.mark.parametrize("keys", ["assert: {running: true}\n",
                                  ASSERT + "recover: {mode: kill, restore_all: true}\n"])
def test_a_tql_file_that_creates_no_application_is_refused(tmp_path, keys):
    with pytest.raises(ManifestError, match="creates (none|0)"):
        _load(tmp_path, BASE + keys, tql="-- CREATE APPLICATION ${APP};\n")
    _load(tmp_path, BASE + keys, tql="CREATE APPLICATION ${APP};\nCREATE APPLICATION b;\n")


def test_restore_all_with_one_application_is_refused(tmp_path):
    with pytest.raises(ManifestError, match="creates 1; without it 'mode: kill' already"):
        _load(tmp_path, BASE + ASSERT + "recover: {mode: kill, restore_all: true}\n")


# --- waitfor.wait ----------------------------------------------------------------------------

class Admin:
    def __init__(self, *reads):
        self.reads, self.calls = list(reads), []

    def count_rows(self, *args):
        self.calls.append(args)
        out = self.reads.pop(0) if len(self.reads) > 1 else self.reads[0]
        if isinstance(out, Exception):
            raise out
        return out() if callable(out) else out


def _wait(admins, counts, timeout=5.0, **kw):
    clock, records = [0.0], []
    kw.setdefault("now", lambda: clock[0])
    kw.setdefault("sleep", lambda s: clock.__setitem__(0, clock[0] + max(s, 0.001)))
    spec = {"counts": counts, "timeout": timeout, "poll": 1.0}
    try:
        waitfor.wait(spec, what="seed b.sql", admins={k: {"admin": v} for k, v in admins.items()},
                     tokens={"TID": "t9_"}, default_timeout=9.0, record=records.append, **kw)
    finally:
        _wait.records = records
    return clock[0]


P = {"db": "p", "table": "${TID}held", "where": "kind = '${TID}'", "rows": 2}
Q = {"db": "q", "table": "parent", "min_rows": 1}


def test_wait_needs_every_count_in_the_same_poll():
    p, q = Admin(2, 3, 2), Admin(0, 1, 5)       # poll 1: p holds; poll 2: q holds; poll 3: both
    assert _wait({"p": p, "q": q}, [P, Q]) == 2.0
    assert p.calls == [("t9_held", "kind = 't9_'")] * 3 and q.calls == [("parent",)] * 3
    [rec] = _wait.records
    assert (rec["type"], rec["status"]) == ("wait_for", "passed")


def test_wait_fails_at_its_time_limit_with_the_counts_it_saw():
    with pytest.raises(waitfor.WaitError) as e:
        _wait({"p": Admin(1), "q": Admin(4)}, [P, Q])
    assert str(e.value) == ("wait_for before seed b.sql: the counts did not hold within 5s; last complete poll: "
                            "p t9_held where kind = 't9_': 1 (wanted 2); q parent: 4 (wanted at least 1)")
    [rec] = _wait.records
    assert rec["status"] == "failed" and rec["actual"]["rows"][0]["rows"] == 1


def test_min_rows_needs_at_least_that_many():
    q = Admin(1, 2, 3)
    assert _wait({"q": q}, [{**Q, "min_rows": 3}]) == 2.0 and len(q.calls) == 3
    assert _wait({"q": Admin(4)}, [{**Q, "min_rows": 3}]) == 0.0


def test_wait_uses_the_case_timeout_when_it_states_none():
    with pytest.raises(waitfor.WaitError, match="within 9s"):
        _wait({"q": Admin(0)}, [Q], timeout=None)


def test_a_poll_that_ends_after_the_deadline_does_not_count():
    clock = [0.0]

    def slow():
        clock[0] += 6
        return 1
    with pytest.raises(waitfor.WaitError, match="within 5s; last complete poll: q parent: 1"):
        _wait({"q": Admin(slow)}, [Q], now=lambda: clock[0], sleep=lambda s: None)


def test_an_unreadable_table_is_polled_again_and_any_other_error_is_not():
    assert _wait({"q": Admin(NotYetReadable("locked"), 1)}, [Q]) == 1.0
    q = Admin(RuntimeError("no such table"), 1)
    with pytest.raises(waitfor.WaitError, match="cannot count q parent: no such table"):
        _wait({"q": q}, [Q])
    assert len(q.calls) == 1


def test_a_read_that_hangs_is_cut_at_the_time_limit():
    started = time.monotonic()
    with pytest.raises(waitfor.WaitError, match="q parent: not read"):
        _wait({"q": Admin(lambda: time.sleep(5) or 1)}, [Q], timeout=0.3, now=time.monotonic, sleep=time.sleep)
    assert time.monotonic() - started < 3


def test_wait_stops_when_the_status_probe_raises():
    def probe():
        raise AssertionError("app entered terminal status 'HALT'")
    q = Admin(0)
    with pytest.raises(waitfor.WaitError, match="HALT"):
        _wait({"q": q}, [Q], status_probe=probe)
    assert not q.calls


def test_wait_reads_committed_rows_where_the_plain_count_is_dirty():
    q = Admin(1)
    q.count_rows_committed = lambda table: 0
    with pytest.raises(waitfor.WaitError, match="parent: 0"):
        _wait({"q": q}, [Q])


def test_wait_names_a_route_it_cannot_count():
    with pytest.raises(waitfor.WaitError, match="cannot count table rows"):
        _wait({"q": object()}, [Q])


@pytest.mark.parametrize("module, cls, method", [
    ("pgclient", "PgAdmin", "count_rows"), ("oraadmin", "OraAdmin", "count_rows"),
    ("mssqladmin", "MssqlAdmin", "count_rows_committed"), ("mysqlclient", "MySQLAdmin", "count_rows"),
    ("teradataadmin", "TeradataAdmin", "count_rows_committed"), ("verticaadmin", "VerticaAdmin", "count_rows"),
    ("spanneradmin", "SpannerAdmin", "count_rows")])
def test_each_sql_admin_counts_with_a_condition(module, cls, method):
    import importlib
    from unittest.mock import MagicMock
    klass = getattr(importlib.import_module(f"livetest.{module}"), cls)
    admin = MagicMock()
    admin._qualified = lambda t: t
    admin._query.return_value = ([], [(1,)])
    getattr(klass, method)(admin, "tbl", "a = 1")
    sent = [str(a) for c in admin.mock_calls for a in c.args]
    assert any("tbl" in c and c.endswith(" WHERE a = 1") for c in sent), sent


# --- the applications of a TQL file ------------------------------------------------------------

def test_tql_applications():
    tql = ("CREATE NAMESPACE N;\ncreate application N.a RECOVERY 5 SECOND INTERVAL;\n-- CREATE APPLICATION c;\n"
           "CREATE OR REPLACE\n APPLICATION b;\nEND APPLICATION b;\nSTART APPLICATION N.a;")
    assert recovery.tql_applications(tql, "N") == ["N.a", "N.b"]
    tql = ("/* CREATE APPLICATION c; */ CREATE APPLICATION a USE EXCEPTIONSTORE TTL : '7d';\n-- it's\n"
           "CREATE SOURCE s USING X (q: '; CREATE APPLICATION d;') OUTPUT TO o;\nUSE Other;\nCREATE APPLICATION b;")
    assert recovery.tql_applications(tql, "N") == ["N.a", "Other.b"]
    tql = "CREATE APPLICATION a;\nCREATE SOURCE s USING X (d: 'C:\\');\nCREATE APPLICATION b;\nCREATE SOURCE t USING X (d: 'z');"
    assert recovery.tql_applications(tql, "N") == ["N.a", "N.b"]        # a string that ends in a backslash


class Client:
    def __init__(self, **statuses):
        self.statuses, self.started = {f"N.{k}": list(v) for k, v in statuses.items()}, []

    def current_status(self, app):
        s = self.statuses[app]
        return s.pop(0) if len(s) > 1 else s[0]

    def start_app(self, app):
        self.started.append(app)
        self.statuses[app] = ["RUNNING"]

    def await_running(self, app, timeout, progress=None):
        if self.current_status(app) != "RUNNING":
            raise RuntimeError("never RUNNING")


def test_running_waits_until_all_are_running_together():
    [rec] = assert_running(Client(a=["RUNNING"], b=["STARTING", "RUNNING"]), ["N.a", "N.b"], timeout=5, poll=0.01)
    assert (rec["type"], rec["status"]) == ("running", "passed")


def test_running_names_each_application_that_is_not_running():
    with pytest.raises(AssertionFailed, match=r"not RUNNING: N.b is STOPPED \(waited 0.05s\)") as e:
        assert_running(Client(a=["RUNNING"], b=["STOPPED"]), ["N.a", "N.b"], timeout=0.05, poll=0.01)
    assert e.value.records[0]["status"] == "failed"


def test_running_fails_at_once_on_a_terminal_status():
    started = time.monotonic()
    with pytest.raises(AssertionFailed, match="N.b is HALT$"):
        assert_running(Client(a=["STARTING"], b=["HALT"]), ["N.a", "N.b"], timeout=30)
    assert time.monotonic() - started < 5


def test_running_fails_when_a_status_cannot_be_read_or_there_is_none_to_read():
    class Broken:
        def current_status(self, app):
            raise RuntimeError("no connection")
    with pytest.raises(AssertionFailed, match="cannot read the application statuses: no connection"):
        assert_running(Broken(), ["N.a"], timeout=0.05, poll=0.01)
    with pytest.raises(AssertionFailed, match="no application to check"):
        assert_running(Client(), [], timeout=0.05, poll=0.01)


def test_restore_starts_and_awaits_the_other_applications_and_names_each():
    c, said = Client(a=["CRASH"], b=["DEPLOYED"], c=["RUNNING"]), []
    assert recovery.restore(c, None, "N.a", "stop", timeout=5, poll=0.01, others=["N.b", "N.c"],
                            report=said.append) == "RUNNING"
    assert c.started == ["N.a", "N.b"]
    assert said == ["recover: N.a is CRASH; START APPLICATION", "recover: START accepted; N.a is now RUNNING",
                    "recover: N.b is DEPLOYED; START APPLICATION", "recover: START accepted; N.b is now RUNNING",
                    "recover: N.c is RUNNING; no START"]


def test_the_applications_share_one_restore_time_limit():
    c, budgets = Client(a=["RUNNING"], b=["RUNNING"]), []

    def await_running(app, timeout, progress=None):
        budgets.append(timeout)
        time.sleep(0.5)
    c.await_running = await_running
    recovery.restore(c, None, "N.a", "stop", timeout=5, poll=0.01, others=["N.b"])
    assert budgets[0] == 5 and budgets[1] <= 4.6


def test_restore_fails_naming_the_other_application_that_stays_down():
    c = Client(a=["RUNNING"], b=["STARTING"])
    with pytest.raises(recovery.RecoveryError, match="N.b did not come back"):
        recovery.restore(c, None, "N.a", "stop", timeout=1, poll=0.01, others=["N.b"])


def test_the_restore_settle_watches_the_other_applications():
    c = Client(a=["RUNNING"], b=["RUNNING", "RUNNING", "HALT"])
    with pytest.raises(recovery.RecoveryError, match="now HALT: N.b"):
        recovery.restore(c, None, "N.a", "stop", timeout=1, settle=0.2, poll=0.01, others=["N.b"])


# --- run_script ----------------------------------------------------------------------------------

@pytest.fixture
def script(tmp_path):
    def run(text, args=(), env=None, timeout=20.0, tokens=None):
        path = tmp_path / "step.sh"
        path.write_text(text)
        run.lines, run.records = [], []
        appactions.run_script({"file": "step.sh", "args": list(args), "env": env or {}, "timeout": timeout},
                              path, tmp_path, tokens or {}, 9.0, record=run.records.append, report=run.lines.append)
    return run


def test_run_script_passes_arguments_and_only_the_environment_it_names(script, monkeypatch, tmp_path):
    monkeypatch.setenv("SLT_SOMETHING", "host")
    script('echo "$1|$TABLE|${SLT_SOMETHING:-unset}|$(pwd -P)"; cat; exit 0', args=["${TID}x"],
           env={"TABLE": "${TID}t"}, tokens={"TID": "t9_"})
    assert script.lines == [f"step.sh: t9_x|t9_t|unset|{tmp_path.resolve()}"]
    [rec] = script.records
    assert (rec["type"], rec["status"], rec["spec"]["env"]) == ("run_script", "passed", ["TABLE"])


def test_run_script_fails_on_a_non_zero_exit_with_the_end_of_its_output(script):
    with pytest.raises(appactions.ScriptError, match=r"(?s)step.sh: exit status 3 after .*boom 60$") as e:
        script('for i in $(seq 60); do echo "boom $i" >&2; done; exit 3')
    assert "boom 20\n" not in str(e.value) and "boom 21\n" in str(e.value)
    assert script.records[0]["status"] == "failed"


def test_run_script_is_stopped_at_its_time_limit_with_its_children(script, tmp_path):
    started = time.monotonic()
    with pytest.raises(appactions.ScriptError, match="did not finish within 1s and was stopped"):
        script(f'echo waiting; (sleep 3; touch "{tmp_path}/late") & wait', timeout=1.0)
    assert time.monotonic() - started < 10
    time.sleep(3)
    assert not (tmp_path / "late").exists()


def test_run_script_masks_secrets_in_its_output_message_and_record(script):
    key = "-----BEGIN-----\nabcdefghij0123456789\n-----END-----"
    with pytest.raises(appactions.ScriptError) as e:
        script('echo "pw=$DB_PASSWORD"; echo "$API_SECRET"; exit 1', env={"DB_PASSWORD": "${PW}", "API_SECRET": key},
               tokens={"PW": "hunter2-hunter2"})
    seen = str(e.value) + str(script.lines) + str(script.records)
    assert "hunter2" not in seen and "abcdefghij" not in seen and "pw=" in seen


def test_run_script_masks_an_argument_that_holds_a_secret(script):
    script("true", args=["user=u&pw=${PW}"], env={"DB_PASSWORD": "${PW}"}, tokens={"PW": "hunter2-hunter2"})
    assert "hunter2" not in str(script.records) and "[redacted]" in str(script.records[0]["spec"]["args"])


def test_run_script_leaves_no_secret_behind_for_the_next_case(script):
    script("true", env={"KEY_COLUMNS": "order_id_col"})
    assert evidence.redact_text("select order_id_col", evidence.known_secrets()) == "select order_id_col"


def test_run_script_shows_a_limited_number_of_lines(script):
    script("seq 500")
    assert len(script.lines) == 201 and script.lines[-1].endswith("only its end is kept")
    assert script.records[0]["actual"]["rows"][0]["output"][-1] == "500"


def test_the_input_snapshot_reads_a_script_and_a_held_seed_where_the_case_keeps_them(tmp_path):
    from livetest import inputs
    m = SimpleNamespace(dir=tmp_path, source_dir=tmp_path / "example", tql="app.tql", local_files={"step.sh", "s.sql"},
                        file_path=lambda name: tmp_path / name, action_specs=[{"type": "run_script", "file": "step.sh"}],
                        recover={"while_down": {"seed": [("postgres-source", "s.sql", 0.0, None)], "wait_for": None}})
    found = inputs.referenced(m, tmp_path / "test.yaml")
    assert ("script", tmp_path / "step.sh") in found and ("seed", tmp_path / "s.sql") in found
