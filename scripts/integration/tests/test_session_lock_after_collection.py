"""The session lock is taken only when a selected item reaches a service.

It used to be taken in pytest_configure whenever the plugin loaded, so a project's unit gate that
loads the plugin (and selects no integration item) held the machine-wide lock for its whole run and
refused a real session started beside it. It is now taken in pytest_collection_finish, after `-m`,
`-k` and the plugin's own filters, unless this process is an xdist controller (which collects
nothing). A session that took no lock tears nothing down.
"""
from __future__ import annotations

import json

import pytest
from filelock import FileLock

TESTS = """
import pytest
from inttest import plugin as P

def held():
    return P._session_lock is not None

def test_unit():
    print("UNIT-HELD", held())

@pytest.mark.integration
def test_service():
    print("SERVICE-HELD", held())
"""


@pytest.fixture
def run(pytester, monkeypatch, tmp_path):
    """A pytester session through the real plugin, with its own lock and state directories."""
    locks, state = tmp_path / "locks", tmp_path / "state"
    locks.mkdir(), state.mkdir()
    for var in ("INT_STACK_PREFIX", "INT_ALLOW_CONCURRENT_SESSIONS", "PYTEST_XDIST_WORKER",
                "SLT_PARALLEL", "SLT_INFRA_OWNERSHIP", "INT_KEEP_SERVICES", "SLT_KEEP_SERVICES"):
        monkeypatch.delenv(var, raising=False)
    # An empty project root: the inner session must not read a real checkout's .env, whose
    # INT_STACK_PREFIX would scope the lock name away from `go.lock` below.
    root = tmp_path / "project"
    root.mkdir()
    monkeypatch.setenv("SLT_PROJECT_ROOT", str(root))
    monkeypatch.setenv("SLT_LOCK_DIR", str(locks))
    monkeypatch.setenv("SLT_STATE_DIR", str(state))
    monkeypatch.setenv("INT_EMPTY_SELECTION_OK", "1")
    pytester.makepyfile(test_cases=TESTS)

    def go(*args):
        return pytester.runpytest_subprocess("-p", "inttest.plugin", "-p", "no:cacheprovider",
                                             "-s", *args)
    go.lock = locks / ".int-session.lock"
    go.registry = state / ".int-services-up.json"
    return go


def _out(result) -> str:
    return result.stdout.str() + result.stderr.str()


def test_a_run_of_unmarked_items_only_takes_no_lock(run):
    result = run("-k", "test_unit")
    assert result.ret == 0, _out(result)
    assert "UNIT-HELD False" in _out(result)


def test_a_selected_integration_item_takes_the_lock(run):
    result = run()
    assert result.ret == 0, _out(result)
    assert "UNIT-HELD True" in _out(result) and "SERVICE-HELD True" in _out(result)


def test_deselecting_integration_items_with_m_takes_no_lock(run):
    result = run("-m", "not integration")
    assert result.ret == 0, _out(result)
    assert "UNIT-HELD False" in _out(result)
    assert "SERVICE-HELD" not in _out(result)


def test_a_held_lock_does_not_refuse_a_run_that_needs_no_service(run):
    with FileLock(str(run.lock), timeout=0):
        result = run("-m", "not integration")
    assert result.ret == 0, _out(result)
    assert "another integration-test session" not in _out(result)


def test_a_held_lock_still_refuses_a_run_with_an_integration_item_with_exit_4(run):
    with FileLock(str(run.lock), timeout=0):
        result = run()
    assert result.ret == pytest.ExitCode.USAGE_ERROR, _out(result)
    assert "another integration-test session is already running" in _out(result)
    assert "UNIT-HELD" not in _out(result), "refused before any item runs"


@pytest.mark.parametrize("args", [("-m", "not integration"), ()])
def test_a_session_without_the_lock_tears_down_nothing(run, args):
    """Another session's started-services record, in a shared state directory: a run that needs no
    service, or is refused, must leave it (today's teardown would `compose down -v` its services)."""
    run.registry.write_text(json.dumps(["postgres"]))
    with FileLock(str(run.lock), timeout=0):
        result = run(*args)
    assert result.ret in (0, pytest.ExitCode.USAGE_ERROR), _out(result)
    assert json.loads(run.registry.read_text()) == ["postgres"]
    assert "tear down" not in _out(result)
