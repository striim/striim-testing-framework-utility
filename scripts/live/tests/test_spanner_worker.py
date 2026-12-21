"""Per-xdist-worker Spanner emulators (`spanner_emulator: per_worker`, livetest/spanner_worker.py).

Hermetic: Docker is a recorded stub, the port lock a fake. What is pinned: the opt-in gate, names
and ports per worker, the tokens and admin endpoint that follow them, that a bring-up and teardown
touch only the worker's own compose project, and that the default (no opt-in) is unchanged.
"""
from __future__ import annotations

import os
import subprocess
import sys
import types
from pathlib import Path

import pytest
from filelock import Timeout

from livetest import manifest as manifest_mod
from livetest import spanner_worker as sw
from livetest.registry import load_service
from livetest.services import declared_containers, docker_base, resolve

LIVE_ROOT = Path(__file__).resolve().parents[1]
WORKER_ON = {"PYTEST_XDIST_WORKER": "gw2", "SLT_PARALLEL": "1"}


@pytest.fixture(autouse=True)
def _clean(monkeypatch):
    for name in ("SLT_STACK_PREFIX", sw.GRPC_BASE_ENV, sw.REST_BASE_ENV, sw.SUFFIX_ENV,
                 "SLT_SPANNER_GRPC_HOST_PORT", "SLT_SPANNER_REST_HOST_PORT", "SLT_STRIIM_VIEW_HOST"):
        monkeypatch.delenv(name, raising=False)
    # No gateway query: compose_env answers from the explicit bind address.
    monkeypatch.setenv("SLT_BIND_ADDRESS", "127.0.0.1")
    sw._ACTIVE.clear()
    yield
    sw._ACTIVE.clear()


# ---- the gate ---------------------------------------------------------------------------------

@pytest.mark.parametrize("mode,env,expected", [
    ("per_worker", WORKER_ON, True),
    ("shared", WORKER_ON, False),                                     # not opted in
    ("per_worker", {"SLT_PARALLEL": "1"}, False),                     # console subprocesses: no worker id
    ("per_worker", {"PYTEST_XDIST_WORKER": "gw0"}, False),            # xdist without SLT_PARALLEL
    ("per_worker", {"PYTEST_XDIST_WORKER": "gw0", "SLT_PARALLEL": "0"}, False),
    ("per_worker", {}, False),                                        # serial
])
def test_active_only_for_an_opted_in_case_in_an_xdist_worker_under_slt_parallel(mode, env, expected):
    assert sw.active(mode, env) is expected


# ---- names and ports --------------------------------------------------------------------------

def test_plan_offsets_the_ports_by_worker_number():
    p0 = sw.plan({"PYTEST_XDIST_WORKER": "gw0"})
    p3 = sw.plan({"PYTEST_XDIST_WORKER": "gw3"})
    assert (p0.container, p0.grpc_port, p0.rest_port) == ("slt-spanner-gw0", 9310, 9410)
    assert (p3.container, p3.grpc_port, p3.rest_port) == ("slt-spanner-gw3", 9313, 9413)


def test_plan_follows_the_stack_prefix_and_the_base_port_settings():
    p = sw.plan({"PYTEST_XDIST_WORKER": "gw1", "SLT_STACK_PREFIX": "alt",
                 sw.GRPC_BASE_ENV: "20000", sw.REST_BASE_ENV: "21000"})
    assert (p.container, p.grpc_port, p.rest_port) == ("alt-slt-spanner-gw1", 20001, 21001)
    assert p.compose_overrides() == {sw.SUFFIX_ENV: "gw1", "SLT_SPANNER_GRPC_HOST_PORT": "20001",
                                     "SLT_SPANNER_REST_HOST_PORT": "21001"}


@pytest.mark.parametrize("env,needle", [
    ({"PYTEST_XDIST_WORKER": "master"}, "not an xdist worker id"),
    ({"PYTEST_XDIST_WORKER": "gw0", sw.GRPC_BASE_ENV: "abc"}, "is not a port number"),
    ({"PYTEST_XDIST_WORKER": "gw0", sw.GRPC_BASE_ENV: "80"}, "is not a port number"),
    ({"PYTEST_XDIST_WORKER": "gw9", sw.GRPC_BASE_ENV: "65530"}, "past 65535"),
    ({"PYTEST_XDIST_WORKER": "gw0", sw.GRPC_BASE_ENV: "9500", sw.REST_BASE_ENV: "9500"}, "both 9500"),
])
def test_plan_refuses_what_it_cannot_place(env, needle):
    with pytest.raises(sw.WorkerEmulatorError, match=needle):
        sw.plan(env)


def test_the_compose_file_names_the_worker_project_and_keeps_the_stack_name_by_default():
    compose = LIVE_ROOT / "services" / "spanner" / "compose.yaml"
    text = compose.read_text()
    suffix = "slt-spanner${SLT_SPANNER_WORKER_SUFFIX:+-${SLT_SPANNER_WORKER_SUFFIX}}"
    assert f"name: ${{SLT_STACK_PREFIX:+${{SLT_STACK_PREFIX}}-}}{suffix}" in text
    assert f"container_name: ${{SLT_STACK_PREFIX:+${{SLT_STACK_PREFIX}}-}}{suffix}" in text
    # What `stop`/orphan checks read: the stack's own name, never a worker's.
    assert declared_containers([compose], env={}) == ["slt-spanner"]


# ---- tokens and the admin endpoint follow the worker's ports ---------------------------------

def test_worker_base_moves_the_tokens_and_the_admin_endpoint(monkeypatch):
    from livetest.plugin import build_service_tokens, _spanner_admins
    defn = load_service("spanner")
    env = {"SLT_STRIIM_VIEW_HOST": "host.docker.internal"}
    base = sw.base_for(docker_base(defn, env), sw.plan({"PYTEST_XDIST_WORKER": "gw1"}))
    tokens = build_service_tokens(defn, types.SimpleNamespace(name="spanner", mode="docker", base=base), schema="")
    assert tokens["SPANNER_GSQL_URL"] == ("jdbc:cloudspanner://host.docker.internal:9311/projects/test-project"
                                          "/instances/test-inst/databases/gsql?autoConfigEmulator=true")
    assert tokens["SPANNER_PG_URL"].startswith("jdbc:cloudspanner://host.docker.internal:9311/")
    monkeypatch.setattr("livetest.plugin._spanner_ensure", lambda admin, **kw: None)
    admins = _spanner_admins(base)
    assert {a.dsn["emulator_host"] for a, _ in admins} == {"localhost:9311"}


def test_default_resolution_is_unchanged():
    r = resolve("spanner", env={}, started=set(), compose_up=lambda d: None)
    assert (r.base["port"], r.base["admin_port"]) == (9010, 9020)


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


def test_ensure_brings_up_the_worker_project_once_and_teardown_removes_it(monkeypatch):
    defn = load_service("spanner")
    calls, run = _recorder()
    lock = _Lock()
    env = {"PYTEST_XDIST_WORKER": "gw2", "SLT_PARALLEL": "1"}
    p = sw.ensure(defn, env, run=run, lock_factory=lambda path: lock)
    assert p.container == "slt-spanner-gw2"
    verbs = [c[0][4:] for c in calls]
    assert verbs == [["down", "-v"], ["up", "-d", "--wait"]]   # a dead worker's leftover first
    for argv, cenv in calls:
        assert argv[:4] == ["docker", "compose", "-f", str(defn.dir / defn.compose)]
        assert cenv[sw.SUFFIX_ENV] == "gw2"
        assert (cenv["SLT_SPANNER_GRPC_HOST_PORT"], cenv["SLT_SPANNER_REST_HOST_PORT"]) == ("9312", "9412")
    # Nothing leaks into this process: the shared emulator's compose run never sees the suffix.
    assert sw.SUFFIX_ENV not in os.environ and "SLT_SPANNER_GRPC_HOST_PORT" not in os.environ
    assert lock.acquired == 1 and lock.released == 0

    assert sw.ensure(defn, env, run=run, lock_factory=lambda path: lock) == p   # once per process
    assert len(calls) == 2
    assert sw.active_containers() == ["slt-spanner-gw2"]

    calls.clear()
    assert sw.teardown(run=run) == []
    assert [c[0][4:] for c in calls] == [["down", "-v"]]
    assert calls[0][1][sw.SUFFIX_ENV] == "gw2"
    assert lock.released == 1 and sw.active_containers() == []
    calls.clear()
    assert sw.teardown(run=run) == [] and calls == []       # nothing started, nothing removed


def test_a_port_another_process_holds_fails_naming_the_base_port_settings():
    calls, run = _recorder()
    with pytest.raises(sw.WorkerEmulatorError, match=sw.GRPC_BASE_ENV):
        sw.ensure(load_service("spanner"), WORKER_ON, run=run, lock_factory=lambda path: _Lock(held=True))
    assert calls == [] and sw.active_containers() == []


def test_a_failed_bring_up_cleans_up_and_releases_the_port():
    calls, run = _recorder(up_rc=1)
    lock = _Lock()
    with pytest.raises(sw.WorkerEmulatorError, match="port is already allocated"):
        sw.ensure(load_service("spanner"), WORKER_ON, run=run, lock_factory=lambda path: lock)
    assert [c[0][4:] for c in calls] == [["down", "-v"], ["up", "-d", "--wait"], ["down", "-v"]]
    assert lock.released == 1 and sw.active_containers() == []


def test_a_failed_removal_is_reported_and_the_lock_released():
    _, run = _recorder()
    lock = _Lock()
    sw.ensure(load_service("spanner"), WORKER_ON, run=run, lock_factory=lambda path: lock)

    def failing(argv, **kw):
        return types.SimpleNamespace(returncode=1, stdout="", stderr="daemon gone")
    assert sw.teardown(run=failing) == [("slt-spanner-gw2", "daemon gone")]
    assert lock.released == 1


def test_the_port_lock_is_machine_wide_not_stack_scoped(monkeypatch, tmp_path):
    monkeypatch.setenv("SLT_STACK_PREFIX", "alt")
    assert sw.port_lock_path(9312).name == ".slt-spanner-worker-port-9312.lock"


# ---- the plugin's side -----------------------------------------------------------------------

def test_plugin_resolves_the_worker_emulator_and_records_it_run_owned(monkeypatch):
    from livetest import plugin
    defn = load_service("spanner")
    monkeypatch.setattr(sw, "ensure", lambda d, env, progress=None: sw.plan(env))
    infra = types.SimpleNamespace(services=[])
    monkeypatch.setattr(plugin._slt_infra, "of", lambda config: infra)
    r = plugin._resolve_worker_spanner(object(), defn, dict(WORKER_ON))
    assert (r.mode, r.base["port"], r.base["admin_port"]) == ("docker", 9312, 9412)
    plugin._resolve_worker_spanner(object(), defn, dict(WORKER_ON))
    assert infra.services == [{"name": "spanner", "container": "slt-spanner-gw2", "status": "run-owned"}]


def test_plugin_refuses_a_per_worker_case_against_an_existing_emulator(monkeypatch):
    from livetest import plugin
    monkeypatch.setattr(sw, "ensure", lambda *a, **k: pytest.fail("must not bring anything up"))
    with pytest.raises(pytest.fail.Exception, match="SLT_SPANNER_HOST"):
        plugin._resolve_worker_spanner(object(), load_service("spanner"), {**WORKER_ON, "SLT_SPANNER_HOST": "x"})


def test_plugin_session_teardown_records_a_failed_removal(monkeypatch):
    from livetest import plugin
    monkeypatch.setattr(sw, "teardown", lambda: [("slt-spanner-gw0", "daemon gone")])
    config = types.SimpleNamespace()
    monkeypatch.setattr(plugin._slt_infra, "of", lambda c: None)
    plugin._slt_teardown_worker_spanner(config)
    assert config._slt_teardown_failures == [
        {"resource": "service slt-spanner-gw0", "error": "RuntimeError: daemon gone"}]


# ---- the admin client dials the emulator its dsn names ---------------------------------------

def test_admin_client_is_built_for_its_own_emulator_and_leaves_the_environment(monkeypatch):
    from livetest import spanneradmin
    seen = []
    monkeypatch.setenv("SPANNER_EMULATOR_HOST", "localhost:9010")   # a stack client was built first
    assert spanneradmin._with_emulator_env("localhost:9312",
                                           lambda: seen.append(os.environ["SPANNER_EMULATOR_HOST"])) is None
    assert seen == ["localhost:9312"]
    assert os.environ["SPANNER_EMULATOR_HOST"] == "localhost:9010"
    monkeypatch.delenv("SPANNER_EMULATOR_HOST")
    spanneradmin._with_emulator_env("localhost:9312", lambda: None)
    assert "SPANNER_EMULATOR_HOST" not in os.environ


# ---- the manifest key ------------------------------------------------------------------------

def _case(tmp_path, extra, tql="CREATE APPLICATION ${APP};\nEND APPLICATION ${APP};\n", name="c"):
    d = tmp_path / name
    d.mkdir(parents=True)
    (d / "test.yaml").write_text(f"name: {name}\ntql: app.tql\n{extra}assert:\n  smoke: true\n")
    (d / "app.tql").write_text(tql)
    return d / "test.yaml"


def test_manifest_defaults_to_the_shared_emulator(tmp_path):
    assert manifest_mod.load_manifest(_case(tmp_path, "requires: [spanner]\n")).spanner_emulator == "shared"


def test_manifest_accepts_per_worker_for_a_jdbc_only_case(tmp_path):
    tql = ("-- not SpannerWriter: a JDBC target\nCREATE APPLICATION ${APP};\n"
           "CREATE TARGET t USING Global.DatabaseWriter (ConnectionURL: '${SPANNER_GSQL_URL}') INPUT FROM s;\n"
           "END APPLICATION ${APP};\n")
    m = manifest_mod.load_manifest(_case(tmp_path, "requires: [spanner]\nspanner_emulator: per_worker\n", tql))
    assert m.spanner_emulator == "per_worker"


@pytest.mark.parametrize("extra,tql,needle", [
    ("requires: [postgres]\nspanner_emulator: per_worker\n", None, "needs 'spanner' in 'requires'"),
    ("requires: [spanner]\nspanner_emulator: worker\n", None, "must be one of"),
    ("requires: [spanner]\nspanner_emulator: per_worker\n",
     "CREATE TARGET t USING Global.SpannerWriter () INPUT FROM s;\n", "cannot serve SpannerWriter"),
    ("requires: [spanner]\nspanner_emulator: per_worker\n",
     "CREATE SOURCE s USING Global.SpannerCDCReader ();\n", "cannot serve SpannerCDCReader"),
])
def test_manifest_refuses_a_per_worker_case_it_cannot_serve(tmp_path, extra, tql, needle):
    args = (tmp_path, extra) if tql is None else (tmp_path, extra, tql)
    with pytest.raises(manifest_mod.ManifestError, match=needle):
        manifest_mod.load_manifest(_case(*args))


def test_per_worker_cases_select_into_the_parallel_pass(tmp_path):
    """A per_worker case keeps `spanner` and adds `spanner_per_worker`, registered by the plugin
    (a consumer's own --strict-markers configuration need not list it)."""
    cases = tmp_path / "cases"
    _case(cases, "requires: [spanner]\nspanner_emulator: per_worker\n", name="perworker")
    _case(cases, "requires: [spanner]\n", name="sharedcase")
    _case(cases, "", name="nospanner")
    (tmp_path / "pytest.ini").write_text("[pytest]\nmarkers =\n    live: live case\n    spanner: spanner\n")
    env = {k: v for k, v in os.environ.items() if not k.startswith(("SLT_", "INT_", "PYTEST_", "COVERAGE_", "STRIIM"))}
    env.update(SLT_LOCK_DIR=str(tmp_path / "locks"), SLT_CASE_RECORDS="off", SLT_PRE_UP="0")

    def collected(marker):
        r = subprocess.run([sys.executable, "-m", "pytest", "-p", "livetest.plugin", "-p", "no:cacheprovider",
                            "--import-mode=importlib", "--collect-only", "-q", "--strict-markers",
                            "-W", "error::pytest.PytestUnknownMarkWarning", "-m", marker, str(cases)],
                           cwd=tmp_path, env=env, capture_output=True, text=True, timeout=300)
        out = r.stdout + r.stderr
        assert r.returncode in (0, 5), out[-800:]
        return sorted(ln.split("::")[-1] for ln in r.stdout.splitlines() if "::" in ln)

    assert collected("live and (not spanner or spanner_per_worker)") == ["nospanner", "perworker"]
    assert collected("live and spanner and not spanner_per_worker") == ["sharedcase"]
    assert collected("live and spanner") == ["perworker", "sharedcase"]       # unchanged meaning
