"""`wait_for:`, `recover.while_down`, `recover.restore_all`, `assert.running` and `action: run_script`
executed through the real ``livetest.plugin`` with the exec harness's fakes."""
from __future__ import annotations

from pathlib import Path

import pytest

from . import exec_harness
from .exec_harness import _agree, run_case  # noqa: F401 - run_case is a fixture

pytest_plugins = ["pytester"]

FIXTURES = Path(__file__).resolve().parents[4] / "tests" / "fixtures" / "multiapp"

# Two applications with a status each, a node kill that takes both down, and a table count.
EXTRA = r'''
APPS = {}


def _short(app):
    return "child" if app.endswith("_child") else "main"


def _status(self, app, timeout=None):
    return APPS.get(_short(app), "RUNNING") if STATE["running"] else "CREATED"


def _stop_app(self, app):
    log("stop_app", app=_short(app))
    APPS[_short(app)] = SC.get("stops_as", "DEPLOYED")


def _start_app(self, app):
    log("start_app", app=_short(app))
    if _short(app) not in SC.get("stays_down", []):
        APPS[_short(app)] = "RUNNING"


def _await_running(self, app, timeout, poll=2.0, progress=None):
    if self.current_status(app) != "RUNNING":
        raise RuntimeError("never RUNNING")


FakeClient.current_status, FakeClient.stop_app = _status, _stop_app
FakeClient.start_app, FakeClient.await_running = _start_app, _await_running


def _count_rows(self, table, where=None):
    if "." not in table:                       # as the real admin does
        raise ValueError(f"table must be schema.table: {table!r}")
    n = len(TABLES[table])
    log("count", table=table[-3:], where=where, rows=n, child=APPS.get("child", "RUNNING"))
    if SC.get("halt_on_count"):
        APPS["main"] = "HALT"
    if SC.get("child_restarts_itself"):
        APPS["child"] = "RUNNING"
    return n


FakePgAdmin.count_rows = _count_rows
P.stack.app_nodes = P.recovery.stack.app_nodes = lambda *a, **k: ["node1"]


def _sh(argv, run=None, **kw):
    log("docker", argv=argv)
    APPS.update(main="CRASH", child="CRASH")
    return SimpleNamespace(returncode=0, stdout="", stderr="")


P.recovery._sh = _sh
import livetest.striim_provision as _prov
_prov.restart_app_nodes = lambda *a, **k: log("restart_nodes")
APPS.update(SC.get("apps", {}))
'''


@pytest.fixture
def run(run_case, monkeypatch):
    def go(edit=None, **scenario):
        monkeypatch.setattr(exec_harness, "CONFTEST", exec_harness.CONFTEST + EXTRA)
        return run_case("multi-app", {"mirror": "live", **scenario}, fixtures=FIXTURES, edit=edit)
    return go


def _seed(entry):
    return lambda y: y.replace("when: post_start}\n", "when: post_start}\n  - {file: second.sql, db: postgres-source, "
                               + entry + "}\n")


def _wait(rows, table="tgt", extra=""):
    return "wait_for: {" + extra + "counts: [{db: postgres-target, table: '${PG_TARGET_SCHEMA}.${TID}" + table + "', rows: " + str(rows) + "}]}"


def _add(text):
    return lambda y: y + text


def _order(run, *wanted):
    names, at = run.names(), -1
    for w in wanted:
        assert w in names[at + 1:], (w, names)
        at = names.index(w, at + 1)


def _records(run, kind):
    return [a for a in run.sidecar()["assertions"] if a["type"] == kind]


def _inputs(run):
    return {(i["role"], i["name"]) for i in run.envelope()["inputs"]["renderedInputs"]}


SECOND = _seed("when: post_start, after: 1s")
KILL = "recover: {mode: kill, after: 0, settle: 0, restore_all: true}\n"
DOWN = "recover: {mode: stop, app: '${APP}_child', after: 0, settle: 0, while_down: "


def test_exec_a_seed_waits_for_its_counts(run):
    r = run(_seed("when: post_start, after: 1s, " + _wait(1)))
    _agree(r, "passed")
    _order(r, "insert", "count", "insert", "select")
    assert [a["status"] for a in _records(r, "wait_for")] == ["passed"]


def test_exec_a_seed_whose_counts_never_hold_fails_the_case_and_does_not_run(run):
    r = run(_seed("when: post_start, after: 1s, " + _wait(7, extra="timeout: 1s, ")))
    _agree(r, "failed")
    assert "wait_for before seed second.sql: the counts did not hold within 1s" in r.junit()[2]
    assert "1 (wanted 7)" in r.junit()[2]
    assert r.names().count("insert") == 1 and "select" not in r.names()


def test_exec_an_xfail_does_not_absorb_a_wait_that_fails(run):
    r = run(lambda y: _seed("when: post_start, after: 1s, " + _wait(7, extra="timeout: 1s, "))(y)
            + "xfail: {reason: r, tiers: [data]}\n")
    _agree(r, "failed")


def test_exec_a_wait_stops_when_an_application_halts(run):
    r = run(_seed("when: post_start, after: 1s, " + _wait(7, extra="timeout: 60s, ")),
            halt_on_count=True)
    _agree(r, "failed")
    assert "entered terminal status 'HALT' before seed second.sql" in r.junit()[2]


def test_exec_a_post_recover_seed_waits(run):
    r = run(lambda y: _seed("when: post_recover, " + _wait(1))(y) + "recover: {mode: stop, after: 0, settle: 0}\n")
    _agree(r, "passed")
    _order(r, "stop_app", "start_app", "count", "insert", "select")


def test_exec_while_down_seeds_and_waits_before_the_restart(run):
    r = run(_add(DOWN + "{seed: [{file: second.sql, db: postgres-source, after: 1s, " + _wait(1) + "}], "
                 + _wait(2) + "}}\n"))
    _agree(r, "passed")
    _order(r, "stop_app", "count", "insert", "count", "start_app", "select")
    assert {e["app"] for e in r.events() if e["event"] in ("stop_app", "start_app")} == {"child"}
    assert {e["child"] for e in r.events() if e["event"] == "count"} == {"DEPLOYED"}
    assert len(_records(r, "wait_for")) == 2
    assert ("seed", "second.sql") in _inputs(r)


def test_exec_while_down_counts_that_never_hold_leave_the_application_stopped(run):
    r = run(_add(DOWN + "{" + _wait(9, extra="timeout: 1s, ") + "}}\n"))
    _agree(r, "failed")
    assert "wait_for before the restart" in r.junit()[2]
    assert "start_app" not in r.names()


def test_exec_while_down_fails_when_the_application_comes_back_by_itself(run):
    r = run(_add(DOWN + "{" + _wait(1) + "}}\n"), child_restarts_itself=True)
    _agree(r, "failed")
    assert "is RUNNING before the restart: recover.while_down needs it to stay stopped" in r.junit()[2]


def test_exec_while_down_fails_when_the_other_application_halts(run):
    r = run(_add(DOWN + "{" + _wait(7, extra="timeout: 60s, ") + "}}\n"), halt_on_count=True)
    _agree(r, "failed")
    assert "entered terminal status 'HALT' before the restart" in r.junit()[2]
    assert r.names().count("count") == 1 and "start_app" not in r.names()


def test_exec_restore_all_starts_every_application_and_running_checks_them(run):
    r = run(lambda y: SECOND(y).replace("  smoke:", "  running: true\n  smoke:") + KILL)
    _agree(r, "passed")
    _order(r, "docker", "restart_nodes", "start_app", "start_app", "select")
    assert [e["app"] for e in r.events() if e["event"] == "start_app"] == ["main", "child"]
    [rec] = _records(r, "running")
    assert [row["status"] for row in rec["actual"]["rows"]] == ["RUNNING", "RUNNING"]


def test_exec_restore_all_fails_when_one_application_stays_down(run):
    r = run(lambda y: SECOND(y).replace("timeout: 2\n", "timeout: 1\n") + KILL, stays_down=["child"])
    _agree(r, "failed")
    assert "_child did not come back after the restore" in r.junit()[2]
    assert [e["app"] for e in r.events() if e["event"] == "start_app"] == ["main", "child"]
    assert "Child is CRASH; START APPLICATION".lower() in r.text.lower() and "select" not in r.names()


def test_exec_restore_all_needs_every_application_running_before_the_kill(run):
    r = run(lambda y: SECOND(y).replace('["", "_child"]', "true") + KILL, apps={"child": "STOPPED"})
    _agree(r, "failed")
    assert "_child was STOPPED before the interruption" in r.junit()[2]
    assert "docker" not in r.names()


def test_exec_a_kill_without_restore_all_starts_the_main_application_only_and_running_reports_the_other(run):
    r = run(lambda y: SECOND(y).replace("  smoke:", "  running: true\n  smoke:").replace('["", "_child"]', "true")
            + KILL.replace(", restore_all: true", ""))
    _agree(r, "failed")
    assert [e["app"] for e in r.events() if e["event"] == "start_app"] == ["main"]
    assert "assert.running: not RUNNING:" in r.junit()[2] and "_child is CRASH" in r.junit()[2]


def test_exec_running_alone_is_an_assertion(run):
    r = run(lambda y: y[:y.index("assert:")] + "assert: {running: true}\n")
    _agree(r, "passed")
    assert [a["type"] for a in r.sidecar()["assertions"]] == ["running"]


SCRIPT = ("action:\n  - {type: run_script, file: step.sh, args: ['${TID}x'], env: {TABLE: '${TID}tgt', "
          "DB_PASSWORD: '${SECRET_VALUE}'%s}, " + _wait(2) + "}\ntokens: {SECRET_VALUE: hunter2-hunter2}\n")


def test_exec_run_script_runs_between_the_wait_and_the_assertions(run):
    r = run(lambda y: SECOND(y) + SCRIPT % "")
    _agree(r, "passed")
    _order(r, "insert", "insert", "count", "select")
    [rec] = _records(r, "run_script")
    tid = r.dump()["tid"]
    assert rec["actual"]["rows"][0]["output"][0] == f"arg={tid}x table={tid}tgt leaked=none cwd=multi-app"
    assert ("script", "step.sh") in _inputs(r)
    assert "hunter2" not in r.text and "hunter2" not in str(r.sidecar())


def test_exec_run_script_that_fails_fails_the_case_before_the_assertions(run):
    r = run(lambda y: SECOND(y) + SCRIPT % ", CODE: 4" + "xfail: {reason: r, tiers: [data]}\n")
    _agree(r, "failed")
    assert "run_script step.sh: exit status 4" in r.junit()[2] and "hunter2" not in r.junit()[2]
    assert "select" not in r.names()
