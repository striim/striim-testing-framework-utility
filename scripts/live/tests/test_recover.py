"""Hermetic tests for the `recover:` phase -- manifest parsing and the interrupt/restore
dispatch. No server, no Docker: `interrupt`/`restore` take an injectable `run` for the docker
calls and a stub client for the API ones, which is the whole reason those seams exist.

What these CANNOT catch: whether a real STOP actually loses data. That is the live test's job
(a recovery case that sets `after` low). These pin the harness so that when
the live test reports loss, the loss is the product's and not the harness failing to interrupt.
"""
from pathlib import Path
import textwrap
import pytest

from livetest.manifest import load_manifest, ManifestError
from livetest import recovery
from livetest.recovery import RecoveryError


def _write(tmp_path: Path, body: str) -> Path:
    d = tmp_path / "rec"
    d.mkdir()
    (d / "test.yaml").write_text(textwrap.dedent(body))
    return d / "test.yaml"


# Flat, already-dedented YAML. Tests append `recover:` blocks to it, and an indented base
# would skew textwrap.dedent's common-prefix calculation once a differently-indented block
# is concatenated on -- yielding valid-looking YAML with the wrong nesting.
_BASE = """\
name: rec
tql: app.tql
assert:
  smoke: true
  data:
    - target: t
      min_rows: 1
"""
_RECOVER = "recover:\n  mode: {mode}\n"


# --- manifest parsing -----------------------------------------------------------------

def test_recover_absent_is_none(tmp_path):
    m = load_manifest(_write(tmp_path, _BASE))
    assert m.recover is None


def test_recover_defaults(tmp_path):
    m = load_manifest(_write(tmp_path, _BASE + "recover:\n  mode: stop\n"))
    assert m.recover == {"mode": "stop", "after": 0.0, "settle": 20.0,
                         "expect_running": True, "times": 1, "every": 0.0}


def test_recover_all_fields(tmp_path):
    m = load_manifest(_write(tmp_path, _BASE + (
        "recover:\n"
        "  mode: kill\n"
        "  after: 5\n"
        "  settle: 45\n"
        "  expect_running: true\n")))
    assert m.recover == {"mode": "kill", "after": 5.0, "settle": 45.0,
                         "expect_running": True, "times": 1, "every": 5.0}


def test_recover_expect_running_false_without_settle(tmp_path):
    # Legal: leave the app stopped and assert whatever the target holds. `settle` alongside it
    # is rejected -- see test_recover_rejects_settle_without_expect_running.
    m = load_manifest(_write(tmp_path, _BASE + (
        "recover:\n  mode: stop\n  expect_running: false\n")))
    assert m.recover["expect_running"] is False


@pytest.mark.parametrize("mode", ["kill", "stop", "quiesce"])
def test_recover_accepts_each_mode(tmp_path, mode):
    m = load_manifest(_write(tmp_path, _BASE + _RECOVER.format(mode=mode)))
    assert m.recover["mode"] == mode


def test_recover_rejects_unknown_mode(tmp_path):
    with pytest.raises(ManifestError, match="recover.mode"):
        load_manifest(_write(tmp_path, _BASE + "recover:\n  mode: sigterm\n"))


def test_recover_rejects_missing_mode(tmp_path):
    with pytest.raises(ManifestError, match="recover.mode"):
        load_manifest(_write(tmp_path, _BASE + "recover:\n  after: 5\n"))


def test_recover_rejects_unknown_key(tmp_path):
    with pytest.raises(ManifestError, match="unknown key"):
        load_manifest(_write(tmp_path, _BASE + "recover:\n  mode: stop\n  kilL: true\n"))


def test_recover_rejects_non_mapping(tmp_path):
    with pytest.raises(ManifestError, match="must be a mapping"):
        load_manifest(_write(tmp_path, _BASE + "recover: stop\n"))


def test_recover_rejects_non_bool_expect_running(tmp_path):
    with pytest.raises(ManifestError, match="expect_running"):
        load_manifest(_write(tmp_path, _BASE + (
            "recover:\n  mode: stop\n  expect_running: sure\n")))


def test_recover_rejects_settle_without_expect_running(tmp_path):
    with pytest.raises(ManifestError, match="recover.settle"):
        load_manifest(_write(tmp_path, _BASE + (
            "recover:\n  mode: stop\n  settle: 10\n  expect_running: false\n")))


_HALT = ("name: rec\ntql: app.tql\nexpect_halt: true\n"
         "expect_halt_contains: retention\n")


def test_recover_with_expect_halt_marks_the_recover_block(tmp_path):
    # The halt is the assertion: no `assert:` is needed, and the restore will not await RUNNING.
    m = load_manifest(_write(tmp_path, _HALT + "recover:\n  mode: kill\n"))
    assert m.expect_halt and m.expect_halt_contains == ("retention",)
    assert m.recover["expect_halt"] is True and m.recover["times"] == 1


def test_recover_without_expect_halt_has_no_expect_halt_key(tmp_path):
    m = load_manifest(_write(tmp_path, _BASE + "recover:\n  mode: kill\n"))
    assert "expect_halt" not in m.recover


def test_recover_with_expect_halt_requires_expect_halt_contains(tmp_path):
    with pytest.raises(ManifestError, match="requires 'expect_halt_contains'"):
        load_manifest(_write(tmp_path,
            "name: rec\ntql: app.tql\nexpect_halt: true\n"
            "recover:\n  mode: stop\n"
            "assert:\n  data:\n    - target: t\n      min_rows: 1\n"))


def test_recover_with_expect_halt_refuses_times_above_one(tmp_path):
    with pytest.raises(ManifestError, match="'recover.times: 2' cannot be combined with 'expect_halt"):
        load_manifest(_write(tmp_path, _HALT + "recover:\n  mode: kill\n  times: 2\n"))


@pytest.mark.parametrize("extra, named", [
    ("  expect_running: true\n", "recover.expect_running"),
    ("  expect_running: false\n", "recover.expect_running"),
    ("  settle: 10\n", "recover.settle"),
    ("  sentinel: true\n", "recover.sentinel"),
    ("  node: primary\n", "recover.node"),
])
def test_recover_with_expect_halt_refuses_keys_that_assume_running(tmp_path, extra, named):
    with pytest.raises(ManifestError, match=f"cannot be combined with {named}"):
        load_manifest(_write(tmp_path, _HALT + "recover:\n  mode: stop\n" + extra))


def test_recover_with_expect_halt_refuses_a_post_recover_seed(tmp_path):
    with pytest.raises(ManifestError, match="'when: post_recover' seed"):
        load_manifest(_write(tmp_path, _HALT + "recover:\n  mode: stop\n"
                             "seed:\n  - db: pg\n    file: s.sql\n    when: post_recover\n"))


def test_recover_with_expect_halt_refuses_an_action(tmp_path):
    with pytest.raises(ManifestError, match="cannot be combined with 'action'"):
        load_manifest(_write(tmp_path, _HALT + "recover:\n  mode: stop\n"
                             "action:\n  - type: stop_start_cycle\n    cycles: 1\n"))


def test_recover_with_expect_halt_refuses_checkpoint_history_predates():
    # `predates` reads the history the moment the app is RUNNING again, which never comes.
    from livetest.assertions.checkpoint_history import (CheckpointHistorySpecError,
                                                        check_predates_manifest)
    with pytest.raises(CheckpointHistorySpecError, match="no expect_halt"):
        check_predates_manifest({"predates": "seed.sql"},
                                {"mode": "stop", "times": 1, "expect_running": True,
                                 "expect_halt": True},
                                [("postgres-source", "seed.sql", "post_start", 0)])


def test_recover_requires_an_assertion_beyond_smoke(tmp_path):
    # smoke only re-asserts RUNNING, which the phase already waits for -- so a manifest with
    # nothing else declared would interrupt the app and then check nothing about the data.
    with pytest.raises(ManifestError, match="beyond 'smoke'"):
        load_manifest(_write(tmp_path,
            "name: rec\ntql: app.tql\n"
            "recover:\n  mode: stop\n"
            "assert:\n  smoke: true\n"))


@pytest.mark.parametrize("mode", ["stop", "quiesce"])
def test_recover_app_names_the_application_to_interrupt(tmp_path, mode):
    # Kept as written: the plugin renders it with the run's tokens, as drop_recreate_app does.
    m = load_manifest(_write(tmp_path, _BASE + (
        f"recover:\n  mode: {mode}\n  app: '${{APP}}_line '\n")))
    assert m.recover["app"] == "${APP}_line"


def test_recover_without_app_has_no_app_key(tmp_path):
    m = load_manifest(_write(tmp_path, _BASE + "recover:\n  mode: stop\n"))
    assert "app" not in m.recover


@pytest.mark.parametrize("mode", ["kill", "restart"])
def test_recover_app_refused_for_node_modes(tmp_path, mode):
    node = "  node: primary\n" if mode == "restart" else ""
    with pytest.raises(ManifestError, match="recover.app.*stop and quiesce"):
        load_manifest(_write(tmp_path, _BASE + (
            f"recover:\n  mode: {mode}\n{node}  app: '${{APP}}_line'\n")))


@pytest.mark.parametrize("value", ["''", "'  '", "7", "[a]"])
def test_recover_app_must_be_a_non_empty_string(tmp_path, value):
    with pytest.raises(ManifestError, match="recover.app"):
        load_manifest(_write(tmp_path, _BASE + f"recover:\n  mode: stop\n  app: {value}\n"))


def test_recover_app_refused_with_node(tmp_path):
    with pytest.raises(ManifestError, match="cannot be combined with node"):
        load_manifest(_write(tmp_path, _BASE + (
            "recover:\n  mode: stop\n  node: primary\n  app: '${APP}_line'\n")))


def test_recover_app_refused_with_checkpoint_history_predates(tmp_path):
    from livetest.assertions.checkpoint_history import (CheckpointHistorySpecError,
                                                        check_predates_manifest)
    with pytest.raises(CheckpointHistorySpecError, match="recover.app"):
        check_predates_manifest({"predates": "seed.sql"},
                                {"mode": "stop", "app": "${APP}_line"},
                                [("postgres-source", "seed.sql", "post_start", 0)])


def test_recover_app_refused_with_sentinel(tmp_path):
    with pytest.raises(ManifestError, match="cannot be combined"):
        load_manifest(_write(tmp_path, _BASE + (
            "recover:\n  mode: stop\n  app: '${APP}_line'\n  sentinel: true\n")))


# --- supported() ----------------------------------------------------------------------

class Ctx:
    def __init__(self, mode):
        self.mode = mode


@pytest.mark.parametrize("mode", ["stop", "quiesce"])
def test_api_modes_supported_natively(mode):
    ok, why = recovery.supported(mode, Ctx("native"))
    assert ok and why == ""


def test_kill_unsupported_natively():
    ok, why = recovery.supported("kill", Ctx("native"))
    assert not ok
    assert "Docker" in why and "native" in why


def test_kill_supported_in_docker():
    ok, _ = recovery.supported("kill", Ctx("docker"))
    assert ok


# --- interrupt() ----------------------------------------------------------------------

class FakeRun:
    """Records argv lists; returns a configurable returncode/stderr."""
    def __init__(self, returncode=0, stderr=""):
        self.calls = []
        self._rc = returncode
        self._err = stderr

    def __call__(self, argv):
        self.calls.append(list(argv))
        class R:
            returncode = self._rc
            stderr = self._err
            stdout = ""
        return R()


class StubClient:
    def __init__(self, statuses=None):
        self.stopped = []
        self.started = []
        self.quiesced = []
        self.awaited = []
        self._statuses = list(statuses) if statuses else ["RUNNING"]

    def stop_app(self, app):
        self.stopped.append(app)

    def start_app(self, app):
        self.started.append(app)

    def quiesce_app(self, app):
        self.quiesced.append(app)

    def current_status(self, app):
        return self._statuses.pop(0) if len(self._statuses) > 1 else self._statuses[0]

    def await_running(self, app, timeout, progress=None):
        self.awaited.append(app)
        # Optional strict mode. The real client raises on a TERMINAL status
        # (striim.TERMINAL_STATUSES); this stub's silent no-op is exactly what let the
        # START-race defect pass 48 tests, so the tests that care opt into the real behaviour.
        if getattr(self, "strict_await", False):
            st = self.current_status(app)
            if st in ("CRASH", "HALT", "TERMINATED", "DEPLOY_FAILED"):
                raise AssertionError(f"reached terminal status {st}")


def test_interrupt_stop_calls_stop_app():
    c = StubClient(statuses=["STOPPED"])
    recovery.interrupt(c, Ctx("native"), "NS.App", "stop", verify_timeout=5)
    assert c.stopped == ["NS.App"] and c.quiesced == []


def test_interrupt_quiesce_calls_quiesce_app():
    c = StubClient(statuses=["QUIESCED"])
    recovery.interrupt(c, Ctx("native"), "NS.App", "quiesce", verify_timeout=5)
    assert c.quiesced == ["NS.App"] and c.stopped == []


def test_interrupt_kill_sends_sigkill_not_sigterm():
    run = FakeRun()
    recovery.interrupt(StubClient(), Ctx("docker"), "NS.App", "kill", run=run)
    assert len(run.calls) == 1
    argv = run.calls[0]
    # `docker stop` would send SIGTERM first and let shutdown hooks run, which is the
    # graceful path this mode exists to avoid.
    assert argv[:4] == ["docker", "kill", "-s", "KILL"]
    assert "stop" not in argv


def test_interrupt_kill_raises_when_docker_fails():
    run = FakeRun(returncode=1, stderr="No such container")
    with pytest.raises(RecoveryError, match="docker kill failed"):
        recovery.interrupt(StubClient(), Ctx("docker"), "NS.App", "kill", run=run)


def test_interrupt_rejects_unknown_mode():
    with pytest.raises(RecoveryError, match="unknown recover.mode"):
        recovery.interrupt(StubClient(), Ctx("native"), "NS.App", "sigterm")


def test_interrupt_never_silently_succeeds_on_a_bad_mode():
    # The one failure a recovery test must not have: the interruption did not happen and the
    # run degrades into an ordinary passing test.
    c = StubClient()
    with pytest.raises(RecoveryError):
        recovery.interrupt(c, Ctx("native"), "NS.App", "")
    assert c.stopped == [] and c.quiesced == []


# --- restore() ------------------------------------------------------------------------

def test_restore_starts_a_stopped_app():
    c = StubClient(statuses=["STOPPED", "RUNNING"])
    status = recovery.restore(c, Ctx("native"), "NS.App", "stop", timeout=30, settle=0)
    assert c.started == ["NS.App"]
    assert c.awaited == ["NS.App"]
    assert status == "RUNNING"


def test_restore_does_not_start_an_already_running_app():
    # An app under RECOVERY can restart itself; a START would race the platform.
    c = StubClient(statuses=["RUNNING"])
    recovery.restore(c, Ctx("native"), "NS.App", "stop", timeout=30, settle=0)
    assert c.started == []


def test_interrupt_stop_waits_out_a_transitional_status():
    # STOP is asynchronous, so the first read commonly says RUNNING or STOPPING. Previously
    # restore() acted on that first read: RUNNING skipped the START and then tripped the settle
    # guard, and STOPPING is not restartable so it waited for a state the platform never leaves.
    c = StubClient(statuses=["RUNNING", "STOPPING", "STOPPED"])
    recovery.interrupt(c, Ctx("native"), "NS.App", "stop", verify_timeout=5, poll=0)
    assert c.stopped == ["NS.App"]


def test_interrupt_raises_when_the_app_never_leaves_running():
    # The one failure a recovery test must never absorb: the command was rejected (striim_api
    # does not raise on a 4xx) and the run would otherwise continue undisturbed and pass.
    c = StubClient(statuses=["RUNNING"])
    with pytest.raises(RecoveryError, match="still RUNNING"):
        recovery.interrupt(c, Ctx("native"), "NS.App", "stop", verify_timeout=0)


def test_await_left_running_returns_the_settled_status():
    c = StubClient(statuses=["STOPPING", "QUIESCED"])
    assert recovery.await_left_running(c, "NS.App", timeout=5, poll=0) == "QUIESCED"


@pytest.mark.parametrize("terminal", ["CRASH", "HALT"])
def test_restore_starts_an_app_that_came_back_terminal(terminal):
    # What a SIGKILL actually leaves behind. These were missing from _RESTARTABLE, so restore()
    # fell through to await_running, which raises on a terminal status instead of recovering.
    c = StubClient(statuses=[terminal, "RUNNING"])
    recovery.restore(c, Ctx("native"), "NS.App", "stop", timeout=30, settle=0)
    assert c.started == ["NS.App"]


def test_restore_names_the_stuck_state_when_running_never_comes(monkeypatch):
    """A restore that cannot succeed must fail within its OWN budget and say what the app is
    doing, not sit for the manifest's replay-sized timeout. Measured: three hours of silence
    after a SIGKILL whose app never restarted."""
    class _Stuck(StubClient):
        def await_running(self, app, timeout, progress=None):
            self.awaited.append(timeout)
            raise TimeoutError("did not reach RUNNING")

    monkeypatch.setenv("SLT_RECOVER_RESTORE_TIMEOUT", "7")
    c = _Stuck(statuses=["DEPLOYED"])
    with pytest.raises(recovery.RecoveryError, match="status now DEPLOYED"):
        recovery.restore(c, Ctx("native"), "NS.App", "stop", timeout=5400, settle=0)
    assert c.awaited == [7.0], "the restore's budget, not the manifest's 5400s"

    # A budget that is not a positive number keeps the default instead of an instant timeout.
    monkeypatch.setenv("SLT_RECOVER_RESTORE_TIMEOUT", "nonsense")
    assert recovery._restore_budget() == 600.0
    monkeypatch.setenv("SLT_RECOVER_RESTORE_TIMEOUT", "0")
    assert recovery._restore_budget() == 600.0

    # A node that never came back raises on the status read too; the explaining error survives.
    class _Gone(_Stuck):
        def current_status(self, app):
            # The first read (before the START decision) answers; the node is gone by the time
            # the failure handler asks again.
            if not self.awaited:
                return "RUNNING"
            raise ConnectionError("node down")

    monkeypatch.setenv("SLT_RECOVER_RESTORE_TIMEOUT", "7")
    with pytest.raises(recovery.RecoveryError, match="unreadable"):
        recovery.restore(_Gone(statuses=["RUNNING"]), Ctx("native"), "NS.App", "stop",
                         timeout=5400, settle=0)


def test_restore_honours_expect_running_false():
    c = StubClient(statuses=["STOPPED"])
    status = recovery.restore(c, Ctx("native"), "NS.App", "stop", timeout=30, settle=0,
                              expect_running=False)
    assert status == "STOPPED"
    assert c.started == [] and c.awaited == []


def test_restore_calls_at_running_once_running_and_before_the_settle(monkeypatch):
    # checkpoint_history `predates` reads the history here, before the restored app's first
    # checkpoint interval can elapse; a read after the settle would see that checkpoint.
    events = []
    c = StubClient(statuses=["STOPPED", "RUNNING"])
    c.await_running = lambda app, timeout, progress=None: events.append("running")
    monkeypatch.setattr(recovery.time, "sleep", lambda s: events.append("settle"))
    recovery.restore(c, Ctx("native"), "NS.App", "stop", timeout=30, settle=0.01,
                     at_running=lambda: events.append("at_running"))
    assert events[:2] == ["running", "at_running"] and events.count("at_running") == 1


def test_restore_raises_if_app_leaves_running_during_settle():
    # Recovering into a HALT must be reported as that, not discovered later as "no data".
    c = StubClient(statuses=["RUNNING", "HALT"])
    with pytest.raises(RecoveryError, match="left RUNNING during the post-recovery settle"):
        recovery.restore(c, Ctx("native"), "NS.App", "stop", timeout=30, settle=1)


# --- restore() under `recover:` + `expect_halt` ------------------------------------------

@pytest.mark.parametrize("left_in", ["STOPPED", "DEPLOYED", "CRASH", "HALT"])
def test_restore_expecting_halt_starts_the_app_and_does_not_await_running(left_in):
    # A kill very likely leaves CRASH or HALT; the restart must replace it, so it is STARTed.
    c = StubClient(statuses=[left_in, "HALT"])
    c.strict_await = True
    status = recovery.restore(c, Ctx("native"), "NS.App", "stop", timeout=30, settle=20,
                              expect_halt=True)
    assert c.started == ["NS.App"] and c.awaited == []
    assert status == "HALT"


def test_restore_expecting_halt_does_not_start_a_running_or_healing_app():
    for st in ("RUNNING", "RECOVERING_SOURCES"):
        c = StubClient(statuses=[st])
        assert recovery.restore(c, Ctx("native"), "NS.App", "stop", timeout=30,
                                expect_halt=True) == st
        assert c.started == [] and c.awaited == []


def test_restore_expecting_halt_reports_a_refused_start_instead_of_raising():
    # The refusal may be the expected halt; the expect_halt step checks status and reason.
    class _Refuses(StubClient):
        def start_app(self, app):
            raise RuntimeError("START APPLICATION NS.App failed: checkpoint too old")
    said = []
    c = _Refuses(statuses=["STOPPED"])
    assert recovery.restore(c, Ctx("native"), "NS.App", "stop", timeout=30, expect_halt=True,
                            report=said.append) == "STOPPED"
    assert any("START was refused" in s and "checkpoint too old" in s for s in said)


def test_restore_expecting_halt_kill_restarts_the_nodes_first(monkeypatch):
    from livetest import striim_provision
    calls = []
    monkeypatch.setattr(recovery.stack, "app_nodes", lambda: ["n1"])
    monkeypatch.setattr(striim_provision, "restart_app_nodes",
                        lambda client, run=None, timeout=0: calls.append("restart"))
    c = StubClient(statuses=["CRASH", "HALT"])
    recovery.restore(c, Ctx("docker"), "NS.App", "kill", timeout=30, expect_halt=True)
    assert calls == ["restart"] and c.started == ["NS.App"]


def test_require_running_before_interrupt_passes_running_apps():
    recovery.require_running_before_interrupt(StubClient(statuses=["RUNNING"]), ["NS.A", "NS.B"])


@pytest.mark.parametrize("status", ["HALT", "CRASH", "STOPPED"])
def test_require_running_before_interrupt_fails_a_halt_before_the_interruption(status):
    with pytest.raises(RecoveryError, match=f"NS.App was {status} before the interruption"):
        recovery.require_running_before_interrupt(StubClient(statuses=[status]), ["NS.App"])


# --- server_files `load:` -------------------------------------------------------------
# An OP jar needs LOAD OPEN PROCESSOR, not the UDF form -- registering it the wrong way
# leaves `USING Global.<Name>` unresolvable at deploy, which reads as a bad-TQL failure.

def test_server_files_load_true_is_udf(tmp_path):
    m = load_manifest(_write(tmp_path, _BASE + (
        "server_files:\n  - file: a.jar\n    dest: ${TID}a.jar\n    load: true\n")))
    assert m.server_files[0][3] == "udf"


@pytest.mark.parametrize("spelling", ["open_processor", "op", "OPEN_PROCESSOR"])
def test_server_files_load_open_processor(tmp_path, spelling):
    m = load_manifest(_write(tmp_path, _BASE + (
        f"server_files:\n  - file: a.jar\n    dest: ${{TID}}a.jar\n    load: {spelling}\n")))
    assert m.server_files[0][3] == "open_processor"


def test_server_files_load_absent_is_false(tmp_path):
    m = load_manifest(_write(tmp_path, _BASE + (
        "server_files:\n  - file: a.txt\n    dest: /tmp/${NS}/a.txt\n")))
    assert m.server_files[0][3] is False


def test_server_files_load_rejects_unknown(tmp_path):
    with pytest.raises(ManifestError, match="load must be"):
        load_manifest(_write(tmp_path, _BASE + (
            "server_files:\n  - file: a.jar\n    dest: ${TID}a.jar\n    load: formatter\n")))


# --- recover.times / recover.every ----------------------------------------------------
# One interruption can measure zero and prove nothing: the recovery regression report says the first stop
# is usually clean and the divergence shows on the second or third.

def test_recover_times_defaults_to_one(tmp_path):
    m = load_manifest(_write(tmp_path, _BASE + "recover:\n  mode: stop\n"))
    assert m.recover["times"] == 1


def test_recover_times_and_every(tmp_path):
    m = load_manifest(_write(tmp_path, _BASE + (
        "recover:\n  mode: stop\n  after: 30\n  times: 3\n  every: 10\n")))
    assert m.recover["times"] == 3
    assert m.recover["after"] == 30.0
    assert m.recover["every"] == 10.0


def test_recover_every_defaults_to_after(tmp_path):
    m = load_manifest(_write(tmp_path, _BASE + (
        "recover:\n  mode: stop\n  after: 30\n  times: 2\n")))
    assert m.recover["every"] == 30.0


@pytest.mark.parametrize("bad", ["0", "-1", "true", "2.5"])
def test_recover_times_rejects_non_positive_int(tmp_path, bad):
    with pytest.raises(ManifestError, match="recover.times"):
        load_manifest(_write(tmp_path, _BASE + f"recover:\n  mode: stop\n  times: {bad}\n"))


def test_recover_every_without_times_is_rejected(tmp_path):
    # A silent no-op is how assertions rot -- same rule the rest of this loader follows.
    with pytest.raises(ManifestError, match="recover.every"):
        load_manifest(_write(tmp_path, _BASE + (
            "recover:\n  mode: stop\n  every: 10\n")))

# --- gaps the independent review found: mutants that survived the original 48 -------------

def test_interrupt_quiesce_verifies_the_app_actually_left_running():
    """The quiesce branch must VERIFY, not just request.

    Deleting await_left_running from the quiesce branch survived the whole original suite,
    because the only quiesce test asserted quiesce_app had been called. That is the exact
    "green having never interrupted anything" failure this module exists to prevent.
    """
    c = StubClient(statuses=["RUNNING"])          # never leaves RUNNING
    with pytest.raises(recovery.RecoveryError) as e:
        recovery.interrupt(c, Ctx("native"), "NS.App", "quiesce", verify_timeout=0.2, poll=0.01)
    assert "not interrupted" in str(e.value)


@pytest.mark.parametrize("intermediate", ["APPROVING_QUIESCE", "QUIESCING", "STOPPING",
                                          "RUNNING_UNTIL_QUIESCE", "FLUSHING"])
def test_quiesce_intermediate_states_are_not_mistaken_for_a_finished_quiesce(intermediate):
    """Every intermediate state of the real quiesce path must count as transitional.

    A plain QUIESCE moves RUNNING -> APPROVING_QUIESCE -> QUIESCING -> STOPPING -> QUIESCED
    (design §4.2, from the platform's handlers); RUNNING_UNTIL_QUIESCE is what the QUIESCE action
    answers in place of APPROVING_QUIESCE under QUIESCE_ON_IN_QUIESCE, and FLUSHING is an enum
    member no handler assigns.
    Treating any of them as settled reports a verified interruption while the app may still be
    processing.
    """
    assert intermediate in recovery._TRANSITIONAL
    # await_left_running is the unit that decides "has it really left RUNNING": it must keep
    # waiting through the intermediate state and settle on QUIESCED.
    c = StubClient(statuses=[intermediate, intermediate, "QUIESCED"])
    got = recovery.await_left_running(c, "NS.App", timeout=5, poll=0.01)
    assert got == "QUIESCED"


def test_state_sets_contain_only_real_platform_statuses():
    """Guards against writing these sets from memory, which is how TERMINATED and UNDEPLOYING
    got in -- neither is a member of MetaInfo$StatusInfo$Status, so they could never match."""
    real = {
        "APPROVING_QUIESCE", "COMPLETED", "CRASH", "CREATED", "DEPLOY_FAILED", "DEPLOYED",
        "DEPLOYING", "FLUSHING", "HALT", "LOAD_BALANCE_DEPLOYED", "LOAD_BALANCE_STOPPED",
        "NOT_ENOUGH_SERVERS", "QUIESCED", "QUIESCING", "RECOVERING_SOURCES", "RUNNING",
        "RUNNING_UNTIL_END", "RUNNING_UNTIL_QUIESCE", "STARTING", "STARTING_SOURCES",
        "STOPPED", "STOPPING", "UNKNOWN", "VERIFYING_STARTING",
    }
    for name, s in (("_RESTARTABLE", recovery._RESTARTABLE),
                    ("_TRANSITIONAL", recovery._TRANSITIONAL),
                    ("_SELF_HEALING", recovery._SELF_HEALING)):
        assert s <= real, f"{name} names statuses the platform does not define: {s - real}"


def test_restore_after_a_start_tolerates_a_status_that_has_not_changed_yet():
    """START is asynchronous, so the first read can still be the terminal status we started
    FROM. Handing that straight to await_running raised 'reached terminal status CRASH' on the
    very state the START was meant to leave -- the kill path's normal case."""
    c = StubClient(statuses=["CRASH", "CRASH", "STARTING", "RUNNING"])
    c.strict_await = True
    recovery.restore(c, Ctx("docker"), "NS.App", "stop", timeout=5, poll=0.01)
    assert c.started == ["NS.App"], "a restartable status must still get its START"


def test_restore_kill_restarts_the_nodes_then_starts_the_app(monkeypatch):
    """restore(mode='kill') had NO test at all -- deleting its whole branch was invisible,
    and no live manifest uses kill either, so the headline mode was unexercised end to end."""
    calls = []
    monkeypatch.setattr(recovery.stack, "app_nodes", lambda: ["slt-node"])
    import livetest.striim_provision as sp
    monkeypatch.setattr(sp, "restart_app_nodes",
                        lambda client, run=None, timeout=None: calls.append("restart_nodes"))
    c = StubClient(statuses=["STOPPED", "STARTING", "RUNNING"])
    recovery.restore(c, Ctx("docker"), "NS.App", "kill", timeout=5, poll=0.01)
    assert calls == ["restart_nodes"], "kill must bring the killed nodes back first"
    assert c.started == ["NS.App"]


def test_restore_waits_rather_than_starting_a_self_healing_status():
    """NOT_ENOUGH_SERVERS resolves once the node rejoins; a START would race the platform."""
    c = StubClient(statuses=["NOT_ENOUGH_SERVERS", "NOT_ENOUGH_SERVERS", "RUNNING"])
    recovery.restore(c, Ctx("docker"), "NS.App", "kill", timeout=5, poll=0.01,
                     expect_running=True) if False else None
    # The stub's await_running returns at once; the real one returns only on RUNNING, which the
    # read after it (the settle's checked read) now has to show.
    c2 = StubClient(statuses=["NOT_ENOUGH_SERVERS", "RUNNING"])
    recovery.restore(c2, Ctx("native"), "NS.App", "stop", timeout=5, poll=0.01)
    assert c2.started == [], "a self-healing status must not be STARTed"


def test_settle_accepts_completed_as_success():
    """COMPLETED is a bounded source finishing, not a death. Raising on it made the phase
    unusable for any initial-load reader."""
    c = StubClient(statuses=["RUNNING", "COMPLETED"])
    got = recovery.restore(c, Ctx("native"), "NS.App", "stop", timeout=5, settle=0.05, poll=0.01)
    assert got in ("COMPLETED", "RUNNING")

@pytest.mark.parametrize("left_in", ["STOPPED", "QUIESCED", "CREATED", "DEPLOYED", "CRASH", "HALT"])
def test_restore_starts_the_app_from_every_restartable_status(left_in):
    """Each mode leaves the app in a different status, and each must still get its START.

    QUIESCED is the one that mattered: dropping it from _RESTARTABLE survived the suite while
    breaking `quiesce` restore outright -- the app would sit QUIESCED, never be started, and
    await_running would poll to timeout.
    """
    assert left_in in recovery._RESTARTABLE
    c = StubClient(statuses=[left_in, "STARTING", "RUNNING"])
    recovery.restore(c, Ctx("native"), "NS.App", "stop", timeout=5, poll=0.01)
    assert c.started == ["NS.App"], f"{left_in} is restartable, so it must be STARTed"



# --- a STOP or QUIESCE must settle on its own stopped status ------------------------------
# CRASH and HALT are restartable because a SIGKILLed app returns as one of them. Under `stop` or
# `quiesce` they mean the command broke the app instead of interrupting it, and a QUIESCE whose
# flush crashed is no longer the drain arm of the stop/quiesce pair.

@pytest.mark.parametrize("mode,settled", [
    ("stop", "DEPLOYED"), ("stop", "STOPPED"), ("stop", "CREATED"), ("quiesce", "QUIESCED")])
def test_interrupt_returns_the_status_it_settled_on(mode, settled):
    c = StubClient(statuses=["RUNNING", "STOPPING", settled])
    assert recovery.interrupt(c, Ctx("native"), "NS.App", mode, verify_timeout=5, poll=0) == settled


@pytest.mark.parametrize("mode", ["stop", "quiesce"])
@pytest.mark.parametrize("left_in", ["CRASH", "HALT", "TERMINATED"])
def test_a_stop_or_quiesce_that_leaves_the_app_terminal_is_not_an_interruption(mode, left_in):
    said = []
    c = StubClient(statuses=["STOPPING", left_in])
    with pytest.raises(RecoveryError, match=left_in) as e:
        recovery.interrupt(c, Ctx("native"), "NS.App", mode, report=said.append, verify_timeout=5, poll=0)
    assert e.value.status == left_in
    assert c.started == [] and c.awaited == []                 # nothing restarted it
    assert not any(f"app is {left_in}" in s for s in said)    # not reported as an interruption


@pytest.mark.parametrize("mode,left_in", [("quiesce", "DEPLOYED"), ("quiesce", "STOPPED"),
                                          ("stop", "QUIESCED"), ("stop", "COMPLETED")])
def test_each_mode_accepts_only_its_own_stopped_statuses(mode, left_in):
    c = StubClient(statuses=[left_in])
    with pytest.raises(RecoveryError, match=left_in):
        recovery.interrupt(c, Ctx("native"), "NS.App", mode, verify_timeout=5, poll=0)


def test_still_running_after_the_verify_timeout_carries_the_status():
    c = StubClient(statuses=["RUNNING"])
    with pytest.raises(RecoveryError, match="not interrupted") as e:
        recovery.interrupt(c, Ctx("native"), "NS.App", "stop", verify_timeout=0, poll=0)
    assert e.value.status == "RUNNING"


def test_the_fault_record_carries_the_settled_status():
    from livetest import progress
    recs = []
    progress.at_fault(None, lambda left: "RUNNING", lambda: "DEPLOYED", record=recs.append, cycle=1)
    assert recs[0]["status"] == "passed" and recs[0]["actual"]["rows"][0]["settledStatus"] == "DEPLOYED"

    def crashed():
        raise recovery.InterruptionNotSettled("NS.App is CRASH after STOP", "CRASH")
    recs.clear()
    with pytest.raises(RecoveryError):
        progress.at_fault(None, lambda left: "RUNNING", crashed, record=recs.append, cycle=1)
    assert recs[0]["status"] == "failed" and recs[0]["actual"]["rows"][0]["settledStatus"] == "CRASH"


# --- stop_start_cycle: one STOP per cycle, verified and recorded ---------------------------

def test_stop_cycle_waits_for_the_stop_and_records_the_settled_status():
    recs = []
    c = StubClient(statuses=["RUNNING", "STOPPING", "DEPLOYED"])
    assert recovery.stop_cycle(c, "NS.App", cycle=3, timeout=5, record=recs.append, poll=0) == "DEPLOYED"
    assert c.stopped == ["NS.App"] and c.started == []
    [r] = recs
    assert r["type"] == "recovery" and r["status"] == "passed"
    assert r["spec"] == {"action": "stop_start_cycle", "cycle": 3}
    assert r["actual"]["rows"][0]["status"] == "DEPLOYED"


@pytest.mark.parametrize("left_in,match", [("RUNNING", "not interrupted"), ("CRASH", "CRASH")])
def test_stop_cycle_fails_and_records_a_stop_that_did_not_stop_the_app(left_in, match):
    recs = []
    c = StubClient(statuses=[left_in])
    with pytest.raises(RecoveryError, match=match):
        recovery.stop_cycle(c, "NS.App", cycle=1, timeout=0, record=recs.append, poll=0)
    [r] = recs
    assert r["status"] == "failed" and r["actual"]["rows"][0]["status"] == left_in


def _utc(value):
    from datetime import datetime, timezone
    parsed = datetime.fromisoformat(value)
    assert parsed.utcoffset() is not None and parsed.utcoffset().total_seconds() == 0
    assert abs((datetime.now(timezone.utc) - parsed).total_seconds()) < 60
    return parsed


def test_stop_cycle_records_utc_twins_of_its_monotonic_times():
    # The monotonic issuedAt/settledAt mean nothing outside this process; the UTC twins are what
    # lines the cycle up with server logs and other evidence.
    recs = []
    c = StubClient(statuses=["RUNNING", "STOPPING", "DEPLOYED"])
    recovery.stop_cycle(c, "NS.App", cycle=1, timeout=5, record=recs.append, poll=0)
    row = recs[0]["actual"]["rows"][0]
    assert isinstance(row["issuedAt"], float) and isinstance(row["settledAt"], float)
    assert _utc(row["issuedUtc"]) <= _utc(row["settledUtc"])


def test_a_failed_stop_cycle_records_when_it_issued_and_no_settled_time():
    recs = []
    c = StubClient(statuses=["CRASH"])
    with pytest.raises(RecoveryError):
        recovery.stop_cycle(c, "NS.App", cycle=1, timeout=0, record=recs.append, poll=0)
    row = recs[0]["actual"]["rows"][0]
    _utc(row["issuedUtc"])
    assert row["settledAt"] is None and row["settledUtc"] is None


def test_verify_timeout_is_half_the_manifest_timeout_floored_at_two_minutes():
    assert recovery.verify_timeout(60) == 120.0
    assert recovery.verify_timeout(600) == 300.0


def test_the_stop_start_cycle_action_verifies_its_stop():
    # Inverted pin: the branch used to call stop_app and start_app with no status read between.
    import livetest
    src = (Path(livetest.__file__).parent / "plugin.py").read_text()
    block = src[src.index('action_spec["type"] == "stop_start_cycle"'):
                src.index('action_spec["type"] == "drop_recreate_app"')]
    assert "client.stop_app(app)" not in block
    assert block.index("recovery.stop_cycle(") < block.index("client.start_app(app)")


# --- expect_running: false verifies the app stayed stopped (it used to verify nothing) -------

@pytest.mark.parametrize("status", ["RUNNING", "CRASH", "HALT", "TERMINATED", "NOT_ENOUGH_SERVERS"])
def test_restore_expect_running_false_refuses_running_terminal_and_unsettled(status):
    records = []
    c = StubClient(statuses=[status])
    with pytest.raises(RecoveryError, match=status):
        recovery.restore(c, Ctx("native"), "NS.App", "stop", timeout=0.05, settle=0,
                         expect_running=False, poll=0.01, record=records.append)
    assert c.started == [] and c.awaited == []
    assert [r["status"] for r in records] == ["failed"]
    assert records[0]["type"] == "recovery"
    assert records[0]["actual"]["rows"][0]["status"] == status


def test_restore_expect_running_false_waits_out_a_transition_and_records_the_status():
    records = []
    c = StubClient(statuses=["STOPPING", "DEPLOYED"])
    status = recovery.restore(c, Ctx("native"), "NS.App", "stop", timeout=30, settle=0,
                              expect_running=False, poll=0, record=records.append)
    assert status == "DEPLOYED" and c.started == []
    assert [r["status"] for r in records] == ["passed"]
    row = records[0]["actual"]["rows"][0]
    assert row["status"] == "DEPLOYED" and row["expectRunning"] is False
    from datetime import datetime
    assert datetime.fromisoformat(row["observedUtc"]).tzinfo is not None


# --- the settle checks its last read, not only the reads before each sleep --------------------

def test_restore_checks_the_status_it_returns_when_settle_is_zero():
    # STOPPED -> START -> RUNNING; the read restore() returns is HALT. It used to be returned
    # unchecked, so a non-last cycle (settle 0) handed a HALTed app to the next interruption.
    c = StubClient(statuses=["STOPPED", "RUNNING", "HALT"])
    with pytest.raises(RecoveryError, match="HALT"):
        recovery.restore(c, Ctx("native"), "NS.App", "stop", timeout=30, settle=0, poll=0)


def test_watched_settle_checks_a_read_taken_at_the_deadline():
    clock = {"t": 0.0}
    reads = iter(["RUNNING", "RUNNING", "CRASH"])

    def sleep(s):
        clock["t"] += s
    with pytest.raises(RecoveryError, match="CRASH"):
        recovery.watched_settle(lambda: next(reads), 4.0, app="NS.App", poll=2.0,
                                now=lambda: clock["t"], sleep=sleep)
    assert clock["t"] == 4.0


def test_watched_settle_accepts_completed_and_stops_waiting():
    slept = []
    assert recovery.watched_settle(lambda: "COMPLETED", 10.0, app="NS.App",
                                   sleep=slept.append) == "COMPLETED"
    assert slept == []


# --- an action's own STOP/QUIESCE that crashes a RUNNING app is not an interruption ----------

@pytest.mark.parametrize("mode,after", [("stop", "CRASH"), ("stop", "HALT"), ("quiesce", "CRASH"),
                                        ("quiesce", "DEPLOYED")])
def test_action_interrupt_of_a_running_app_requires_the_settled_status(mode, after):
    c = StubClient(statuses=["STOPPING", after])
    with pytest.raises(recovery.InterruptionNotSettled) as e:
        recovery.await_action_interrupted(c, "NS.App", mode, "RUNNING", timeout=5, poll=0)
    assert e.value.status == after


@pytest.mark.parametrize("mode,after", [("stop", "DEPLOYED"), ("stop", "STOPPED"),
                                        ("stop", "CREATED"), ("quiesce", "QUIESCED")])
def test_action_interrupt_of_a_running_app_returns_the_settled_status(mode, after):
    c = StubClient(statuses=["STOPPING", after])
    assert recovery.await_action_interrupted(c, "NS.App", mode, "RUNNING", timeout=5, poll=0) == after


@pytest.mark.parametrize("before", ["HALT", "CRASH", "QUIESCED", "DEPLOYED"])
def test_action_interrupt_of_an_app_not_running_before_keeps_its_status(before):
    # The STOP did not take the app out of RUNNING, so its status is not the STOP's doing: an
    # in-place upgrade of a HALTed app, or a drop of a QUIESCED one, proceeds as before.
    c = StubClient(statuses=[before])
    assert recovery.await_action_interrupted(c, "NS.App", "stop", before, timeout=5, poll=0) == before
