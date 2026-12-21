"""Per-xdist-worker Spanner emulators for integration cases (`spanner_emulator: per_worker`,
inttest/spanner_worker.py on livetest/spanner_worker.py's machinery).

Hermetic: Docker is a recorded stub, the port lock a fake, and the plugin's runs fake the edges
(harness, op build, admin clients). What is pinned: the gate, the integration names and ports per
worker, the tokens and admin endpoint that follow them, that a bring-up and teardown touch only the
worker's own compose project, and that the default (no opt-in) is unchanged.
"""
from __future__ import annotations

import json
import os
import sys
import types
import xml.etree.ElementTree as ET
from pathlib import Path

import pytest
from filelock import Timeout

from inttest import manifest as M, perfmanifest as PM
from inttest import spanner_worker as sw
from inttest import tokens as T
from inttest.dbroutes import connection_params
from inttest.services import declared_containers

from .test_variant_concurrency import CONFTEST

INT_ROOT = Path(__file__).resolve().parents[1]
WORKER_ON = {"PYTEST_XDIST_WORKER": "gw2", "SLT_PARALLEL": "1"}


@pytest.fixture(autouse=True)
def _clean(monkeypatch):
    for name in ("INT_STACK_PREFIX", sw.GRPC_BASE_ENV, sw.REST_BASE_ENV, sw.SUFFIX_ENV,
                 "INT_SPANNER_GRPC_HOST_PORT", "INT_SPANNER_REST_HOST_PORT", "INT_SPANNER_HOST",
                 "INT_SPANNER_PORT", "INT_SPANNER_CREDENTIALS", "SPANNER_EMULATOR_HOST"):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setenv("SLT_BIND_ADDRESS", "127.0.0.1")     # no gateway query
    sw._sw._ACTIVE.clear()
    yield
    sw._sw._ACTIVE.clear()


# ---- the gate (the live engine's) ---------------------------------------------------------------

@pytest.mark.parametrize("mode,env,expected", [
    ("per_worker", WORKER_ON, True),
    ("shared", WORKER_ON, False),
    ("per_worker", {"SLT_PARALLEL": "1"}, False),
    ("per_worker", {"PYTEST_XDIST_WORKER": "gw0"}, False),
    ("per_worker", {}, False),
])
def test_active_only_for_an_opted_in_case_in_an_xdist_worker_under_slt_parallel(mode, env, expected):
    assert sw.active(mode, env) is expected


# ---- names and ports ----------------------------------------------------------------------------

def test_plan_uses_the_integration_names_and_ports():
    p0 = sw.plan({"PYTEST_XDIST_WORKER": "gw0"})
    p3 = sw.plan({"PYTEST_XDIST_WORKER": "gw3"})
    assert (p0.container, p0.grpc_port, p0.rest_port) == ("int-spanner-gw0", 19310, 19410)
    assert (p3.container, p3.grpc_port, p3.rest_port) == ("int-spanner-gw3", 19313, 19413)


def test_plan_follows_int_stack_prefix_and_the_base_port_settings():
    p = sw.plan({"PYTEST_XDIST_WORKER": "gw1", "INT_STACK_PREFIX": "alt", "SLT_STACK_PREFIX": "other",
                 sw.GRPC_BASE_ENV: "20000", sw.REST_BASE_ENV: "21000"})
    assert (p.container, p.grpc_port, p.rest_port) == ("alt-int-spanner-gw1", 20001, 21001)
    assert p.compose_overrides() == {sw.SUFFIX_ENV: "gw1", "INT_SPANNER_GRPC_HOST_PORT": "20001",
                                     "INT_SPANNER_REST_HOST_PORT": "21001"}


def test_the_live_engine_keeps_its_own_names():
    from livetest import spanner_worker as live
    p = live.plan({"PYTEST_XDIST_WORKER": "gw1", "INT_STACK_PREFIX": "alt"})
    assert (p.container, p.grpc_port, p.rest_port) == ("slt-spanner-gw1", 9311, 9411)
    assert "SLT_SPANNER_WORKER_SUFFIX" in p.compose_overrides()


@pytest.mark.parametrize("env,needle", [
    ({"PYTEST_XDIST_WORKER": "master"}, "not an xdist worker id"),
    ({"PYTEST_XDIST_WORKER": "gw0", sw.GRPC_BASE_ENV: "80"}, sw.GRPC_BASE_ENV),
    ({"PYTEST_XDIST_WORKER": "gw9", sw.GRPC_BASE_ENV: "65530"}, "past 65535"),
    ({"PYTEST_XDIST_WORKER": "gw0", sw.GRPC_BASE_ENV: "19500", sw.REST_BASE_ENV: "19500"}, sw.REST_BASE_ENV),
])
def test_plan_refuses_what_it_cannot_place_naming_the_integration_settings(env, needle):
    with pytest.raises(sw.WorkerEmulatorError, match=needle):
        sw.plan(env)


def test_the_compose_file_names_the_worker_project_and_keeps_the_stack_name_by_default():
    compose = INT_ROOT / "services" / "spanner" / "compose.yaml"
    text = compose.read_text()
    suffix = "int-spanner${INT_SPANNER_WORKER_SUFFIX:+-${INT_SPANNER_WORKER_SUFFIX}}"
    assert f"name: ${{INT_STACK_PREFIX:+${{INT_STACK_PREFIX}}-}}{suffix}" in text
    assert f"container_name: ${{INT_STACK_PREFIX:+${{INT_STACK_PREFIX}}-}}{suffix}" in text
    assert declared_containers([compose], env={}) == ["int-spanner"]


# ---- tokens and the admin endpoint follow the worker's ports ----------------------------------

def test_rebased_tokens_and_admin_endpoint_dial_the_worker_emulator(tmp_path):
    p = sw.plan({"PYTEST_XDIST_WORKER": "gw1"})
    tok = T.build_tokens(tmp_path, ["spanner"], env={}, rebase={"spanner": lambda b: sw.base_for(b, p)})
    assert tok["SPANNER_GSQL_URL"] == ("jdbc:cloudspanner://localhost:19311/projects/test-project"
                                       "/instances/test-inst/databases/gsql?autoConfigEmulator=true")
    assert tok["SPANNER_PG_URL"].startswith("jdbc:cloudspanner://localhost:19311/")
    assert connection_params("spanner-google", tok)["emulator_host"] == "localhost:19311"


def test_default_tokens_are_unchanged(tmp_path):
    tok = T.build_tokens(tmp_path, ["spanner"], env={})
    assert tok["SPANNER_GRPC_PORT"] == "19010"
    assert ":19010/" in tok["SPANNER_GSQL_URL"]


# ---- bring-up and teardown touch only the worker's own project --------------------------------

class _Lock:
    def __init__(self, held=False):
        self.held, self.acquired, self.released = held, 0, 0

    def acquire(self, timeout=None):
        if self.held:
            raise Timeout("x")
        self.acquired += 1

    def release(self):
        self.released += 1


def _recorder(up_rc=0):
    calls = []

    def run(argv, **kw):
        calls.append((argv, dict(kw.get("env") or {})))
        rc = up_rc if "up" in argv else 0
        return types.SimpleNamespace(returncode=rc, stdout="", stderr="port is already allocated" if rc else "")
    return calls, run


def test_ensure_brings_up_the_integration_compose_as_the_worker_project_and_teardown_removes_it():
    calls, run = _recorder()
    lock = _Lock()
    p = sw.ensure(dict(WORKER_ON), run=run, lock_factory=lambda path: lock)
    assert p.container == "int-spanner-gw2"
    assert [c[0][4:] for c in calls] == [["down", "-v"], ["up", "-d", "--wait"]]
    from inttest import resources
    compose = str(resources.service_dir("spanner") / "compose.yaml")
    for argv, cenv in calls:
        assert argv[:4] == ["docker", "compose", "-f", compose]
        assert cenv[sw.SUFFIX_ENV] == "gw2"
        assert (cenv["INT_SPANNER_GRPC_HOST_PORT"], cenv["INT_SPANNER_REST_HOST_PORT"]) == ("19312", "19412")
    assert sw.SUFFIX_ENV not in os.environ and "INT_SPANNER_GRPC_HOST_PORT" not in os.environ
    assert sw.ensure(dict(WORKER_ON), run=run, lock_factory=lambda path: lock) == p   # once per process
    assert len(calls) == 2 and lock.acquired == 1 and lock.released == 0

    calls.clear()
    assert sw.teardown(run=run) == []
    assert [c[0][4:] for c in calls] == [["down", "-v"]] and calls[0][1][sw.SUFFIX_ENV] == "gw2"
    assert lock.released == 1 and sw.active_containers() == []


def test_a_held_port_fails_naming_the_integration_base_port_settings():
    calls, run = _recorder()
    with pytest.raises(sw.WorkerEmulatorError, match=sw.GRPC_BASE_ENV):
        sw.ensure(dict(WORKER_ON), run=run, lock_factory=lambda path: _Lock(held=True))
    assert calls == []


def test_a_failed_bring_up_cleans_up_and_releases_the_port():
    calls, run = _recorder(up_rc=1)
    lock = _Lock()
    with pytest.raises(sw.WorkerEmulatorError, match="port is already allocated"):
        sw.ensure(dict(WORKER_ON), run=run, lock_factory=lambda path: lock)
    assert [c[0][4:] for c in calls] == [["down", "-v"], ["up", "-d", "--wait"], ["down", "-v"]]
    assert lock.released == 1 and sw.active_containers() == []


def test_the_port_lock_is_the_live_engines_machine_wide_one(monkeypatch):
    monkeypatch.setenv("INT_STACK_PREFIX", "alt")
    assert sw.port_lock_path(19312).name == ".slt-spanner-worker-port-19312.lock"


# ---- the plugin's helpers -----------------------------------------------------------------------

@pytest.mark.parametrize("setting", ["INT_SPANNER_HOST", "INT_SPANNER_CREDENTIALS"])
def test_plugin_refuses_a_per_worker_case_against_another_spanner(monkeypatch, setting):
    from inttest import plugin
    monkeypatch.setenv("INT_EMULATORS", "1")
    monkeypatch.setenv(setting, "x")
    monkeypatch.setattr(sw, "ensure", lambda *a, **k: pytest.fail("must not bring anything up"))
    with pytest.raises(pytest.fail.Exception, match=setting):
        plugin._ensure_worker_spanner("c")


def test_plugin_fails_the_case_when_the_worker_emulator_cannot_start(monkeypatch):
    from inttest import plugin
    monkeypatch.setenv("INT_EMULATORS", "1")
    monkeypatch.setattr(plugin._docker_mod, "unavailable", lambda svc: None)

    def refuse(env, **kw):
        raise sw.WorkerEmulatorError("port 19312 is held")
    monkeypatch.setattr(sw, "ensure", refuse)
    with pytest.raises(pytest.fail.Exception, match="per-worker emulator.*19312"):
        plugin._ensure_worker_spanner("c")


def test_plugin_session_teardown_fails_the_session_on_a_failed_removal(monkeypatch):
    from inttest import plugin
    monkeypatch.setattr(sw, "teardown", lambda: [("int-spanner-gw0", "daemon gone")])
    session = types.SimpleNamespace(exitstatus=0)
    plugin._teardown_worker_spanner(session)
    assert session.exitstatus == 1


# ---- the admin clients dial the emulator their dsn names, and leave the environment ----------

def test_admin_and_fixture_clients_set_the_emulator_only_while_building(monkeypatch):
    from inttest import spanneradmin
    seen = []
    fake = types.ModuleType("google.cloud.spanner")
    fake.Client = lambda project, **kw: seen.append(os.environ.get("SPANNER_EMULATOR_HOST")) or "client"
    monkeypatch.setitem(sys.modules, "google.cloud.spanner", fake)
    import google.cloud
    monkeypatch.setattr(google.cloud, "spanner", fake, raising=False)

    admin = spanneradmin.SpannerAdmin({"project": "p", "instance": "i", "database": "d",
                                       "dialect": "google_standard_sql", "emulator_host": "localhost:19312"})
    assert admin._spanner_client() == "client"
    assert seen == ["localhost:19312"] and "SPANNER_EMULATOR_HOST" not in os.environ
    monkeypatch.setenv("SPANNER_EMULATOR_HOST", "localhost:19010")
    admin._spanner_client()
    assert seen[-1] == "localhost:19312" and os.environ["SPANNER_EMULATOR_HOST"] == "localhost:19010"


def test_no_spanner_emulator_host_setdefault_is_left_in_the_engine():
    for name in ("spanneradmin.py", "plugin.py"):
        assert 'setdefault("SPANNER_EMULATOR_HOST"' not in (INT_ROOT / "inttest" / name).read_text()
        assert "setdefault(\n        \"SPANNER_EMULATOR_HOST\"" not in (INT_ROOT / "inttest" / name).read_text()


# ---- the manifest key ---------------------------------------------------------------------------

def _case(tmp_path, extra, jar="java/OpenProcessors/DatabaseJdbcWriter"):
    d = tmp_path / "case"
    d.mkdir(exist_ok=True)
    (d / "in.json").write_text("[]")
    (d / "test.yaml").write_text(f"name: c\nop: {{jar: {jar}}}\n{extra}"
                                 "target: {input: in.json}\nassert:\n  acked: 0\n")
    return d / "test.yaml"


def test_manifest_defaults_to_the_shared_emulator(tmp_path):
    assert M.load_manifest(_case(tmp_path, "requires: [spanner]\n")).spanner_emulator == "shared"


def test_manifest_accepts_per_worker_for_a_jdbc_operator(tmp_path):
    m = M.load_manifest(_case(tmp_path, "requires: [spanner]\nspanner_emulator: per_worker\n"))
    assert m.spanner_emulator == "per_worker"


@pytest.mark.parametrize("extra,jar,needle", [
    ("requires: [postgres]\nspanner_emulator: per_worker\n", None, "needs 'spanner' in 'requires'"),
    ("requires: [spanner]\nspanner_emulator: worker\n", None, "must be one of"),
    ("requires: [spanner]\nspanner_emulator: per_worker\n", "java/OpenProcessors/SpannerCdcReader",
     "cannot serve SpannerCdcReader"),
    ("requires: [spanner]\nspanner_emulator: per_worker\n", "java/OpenProcessors/SpannerWriterOp/pom.xml",
     "cannot serve SpannerWriterOp"),
])
def test_manifest_refuses_a_per_worker_case_it_cannot_serve(tmp_path, extra, jar, needle):
    with pytest.raises(M.ManifestError, match=needle):
        M.load_manifest(_case(tmp_path, extra, jar or "java/OpenProcessors/DatabaseJdbcWriter"))


def test_a_perf_case_refuses_per_worker(tmp_path):
    d = tmp_path / "p"
    d.mkdir()
    (d / "in.json").write_text("[]")
    (d / "test.yaml").write_text(
        "name: p\nop: {jar: java/OpenProcessors/X}\nrequires: [spanner]\nspanner_emulator: per_worker\n"
        "performance: {input: in.json, run_sizes: [1], correctness: {mode: disabled}}\n")
    with pytest.raises(PM.PerfManifestError, match="perf runs serially"):
        PM.load_perf_manifest(d / "test.yaml")


# ---- the real runtest, with fakes at the edges ---------------------------------------------------

WORKER_CONFTEST = CONFTEST + r'''
from inttest import spanneradmin as SA, spanner_worker as SW, tokens as T

P._build_tokens = T.build_tokens            # the real token table
P._provision_requires = lambda name, requires, lock: log("provision", requires=sorted(requires))
P._docker_mod.unavailable = lambda svc: None
SA.admins_for = lambda tok: (log("admins", emulator=f"{tok['SPANNER_HOST']}:{tok['SPANNER_GRPC_PORT']}"), [])[1]
P._ensure_spanner_databases = lambda tok: SA.admins_for(tok)


def _ensure(env, **kw):
    log("worker-up", worker=env.get("PYTEST_XDIST_WORKER"))
    return SW.plan(env)


SW.ensure = _ensure
SW.teardown = lambda **kw: (log("worker-down"), [])[1]
'''


def _run(pytester, monkeypatch, tmp_path, mode, env, *args):
    d = pytester.mkdir("case")
    (d / "test.yaml").write_text(
        "name: jdbc\npurpose: p\nop: {jar: java/OpenProcessors/X}\nrequires: [spanner]\n"
        f"spanner_emulator: {mode}\nproperties: {{Run: '${{SPANNER_GSQL_URL}}'}}\n"
        "target: {input: in.json}\nassert:\n  acked: 1\n")
    (d / "in.json").write_text(json.dumps([{"metadata": {"TableName": "T"},
                                            "data": {"values": [1], "present": [True]}}]))
    pytester.makeconftest(WORKER_CONFTEST)
    log = tmp_path / "log.jsonl"
    log.write_text("")
    monkeypatch.setenv("XINT_SCENARIO", json.dumps({"sleep": 0}))
    monkeypatch.setenv("XINT_LOG", str(log))
    (tmp_path / "state").mkdir()
    monkeypatch.setenv("SLT_STATE_DIR", str(tmp_path / "state"))
    monkeypatch.setenv("INT_EMULATORS", "1")
    for k in ("PYTEST_XDIST_WORKER", "SLT_PARALLEL"):
        monkeypatch.delenv(k, raising=False)
    for k, v in env.items():
        monkeypatch.setenv(k, v)
    junit = tmp_path / "junit.xml"
    result = pytester.runpytest_subprocess("-p", "inttest.plugin", "-p", "no:cacheprovider",
                                           f"--junitxml={junit}", *args, "case")
    events = [json.loads(line) for line in log.read_text().splitlines()]
    outcome = {}
    if junit.exists():
        for el in ET.parse(junit).iter("testcase"):
            outcome[el.get("name")] = "failed" if el.find("failure") is not None or el.find(
                "error") is not None else ("skipped" if el.find("skipped") is not None else "passed")
    return result, outcome, events


def _kinds(events):
    return [e for e in events if e["event"] in ("provision", "worker-up", "start", "admins", "worker-down")]


def test_a_per_worker_case_in_a_worker_runs_on_its_own_emulator(pytester, monkeypatch, tmp_path):
    result, outcome, events = _run(pytester, monkeypatch, tmp_path, "per_worker", WORKER_ON)
    assert outcome == {"jdbc": "passed"}, result.stdout.str()[-2000:]
    assert [e["event"] for e in _kinds(events)][:3] == ["provision", "worker-up", "admins"]
    assert next(e for e in events if e["event"] == "provision")["requires"] == []   # not the stack's
    assert {e["emulator"] for e in events if e["event"] == "admins"} == {"localhost:19312"}
    assert next(e for e in events if e["event"] == "start")["run"].startswith("jdbc:cloudspanner://localhost:19312/")
    assert events[-1]["event"] == "worker-down"


@pytest.mark.parametrize("mode,env", [
    ("per_worker", {"PYTEST_XDIST_WORKER": "gw2"}),          # no SLT_PARALLEL
    ("per_worker", {}),                                      # serial
    ("shared", WORKER_ON),                                   # not opted in
])
def test_anything_else_uses_the_stacks_emulator(pytester, monkeypatch, tmp_path, mode, env):
    result, outcome, events = _run(pytester, monkeypatch, tmp_path, mode, env)
    assert outcome == {"jdbc": "passed"}, result.stdout.str()[-2000:]
    assert next(e for e in events if e["event"] == "provision")["requires"] == ["spanner"]
    assert not [e for e in events if e["event"] == "worker-up"]
    assert {e["emulator"] for e in events if e["event"] == "admins"} == {"localhost:19010"}


@pytest.mark.parametrize("mode,expr,selected", [
    ("per_worker", "integration and (not spanner or spanner_per_worker)", True),
    ("per_worker", "integration and spanner and not spanner_per_worker", False),
    ("shared", "integration and (not spanner or spanner_per_worker)", False),
    ("shared", "integration and spanner and not spanner_per_worker", True),
])
def test_per_worker_cases_select_into_the_parallel_pass(pytester, monkeypatch, tmp_path, mode, expr, selected):
    result, _, _ = _run(pytester, monkeypatch, tmp_path, mode, {}, "--collect-only", "-q",
                        "--strict-markers", "-m", expr)
    assert ("jdbc" in result.stdout.str()) is selected, result.stdout.str()[-1500:]
