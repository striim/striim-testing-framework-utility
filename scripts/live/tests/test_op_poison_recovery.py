"""OP-loader poison recovery: decided from this case's log slice; restarts app nodes only on an owned stack."""

from types import SimpleNamespace

from livetest import plugin


def _cfg(ownership):
    infra = None if ownership is None else SimpleNamespace(ownership=ownership)
    return SimpleNamespace(_slt_infra=infra)


def test_exclusive_run_may_restart_app_nodes():
    assert plugin._op_poison_restart_refusal(_cfg("exclusive")) is None


def test_shared_and_undeclared_runs_refuse_the_restart():
    for mode in ("shared", None):
        why = plugin._op_poison_restart_refusal(_cfg(mode))
        assert why and "not restarted" in why and "--restart-app-nodes" in why
        assert f"SLT_INFRA_OWNERSHIP={mode or 'undeclared'}" in why



# --- the recovery restart as a run-level event: readiness gate and downstream reporting ---

import pytest

from livetest import poisonrecovery as poison


class _Cluster:
    """A fake Striim behind a fake client: down after the simulated restart until `up` is set."""

    def __init__(self):
        self.up = True
        self.connects = 0

    def restart(self, client):          # stands in for striim_provision.restart_app_nodes
        self.up = False

    def connect(self):                  # stands in for StriimClient.from_url
        self.connects += 1
        if not self.up:
            raise ConnectionResetError(54, "Connection reset by peer")
        return SimpleNamespace(cluster=self)

    def wait_ready(self, client, timeout):
        if not self.up:
            raise TimeoutError("CLUSTER-READY deadline expired")


class _Clock:
    def __init__(self):
        self.t = 0.0

    def __call__(self):
        return self.t

    def sleep(self, s):
        self.t += max(s, 0.01)


def _gate(config, case, cluster, clock, timeout=30):
    return poison.before_case(config, case, cluster.connect, cluster.wait_ready, timeout=timeout,
                              sleep=clock.sleep, clock=clock)


def _repr(config, name, exc):
    item = SimpleNamespace(name=name, nodeid=f"cases/{name}/test.yaml::{name}", config=config)
    return plugin.LiveItem.repr_failure(item, SimpleNamespace(value=exc))


def test_no_recovery_event_leaves_cases_alone():
    config = SimpleNamespace()
    assert _gate(config, "b", _Cluster(), _Clock()) is None
    assert poison.downstream_note(config, "b", ConnectionResetError(54, "reset")) is None
    assert poison.summary_lines(config) == []


def test_next_case_waits_for_the_restarted_cluster_then_runs():
    config, cluster, clock = SimpleNamespace(), _Cluster(), _Clock()
    poison.restart(config, "a", None, cluster.restart)
    assert poison.event(config).state == "restarted"

    def _sleep(s):                      # the cluster accepts connections after ~12s
        clock.t += s
        cluster.up = clock.t >= 12
    client = poison.before_case(config, "b", cluster.connect, cluster.wait_ready, timeout=30,
                                sleep=_sleep, clock=clock)
    assert client is not None and client.cluster is cluster
    assert poison.event(config).state == "ready" and cluster.connects > 1
    # Confirmed once: later cases create their own client without waiting.
    assert _gate(config, "c", cluster, clock) is None


def test_cluster_that_never_returns_fails_remaining_cases_fast_as_downstream():
    config, cluster, clock = SimpleNamespace(), _Cluster(), _Clock()
    poison.restart(config, "a", None, cluster.restart)
    with pytest.raises(poison.DownstreamOfRecovery) as first:
        _gate(config, "b", cluster, clock, timeout=30)
    assert clock.t >= 30                # one bounded wait
    ev = poison.event(config)
    assert ev.state == "unreachable" and "ConnectionResetError" in ev.error
    connects, waited = cluster.connects, clock.t
    with pytest.raises(poison.DownstreamOfRecovery) as second:
        _gate(config, "c", cluster, clock)
    assert cluster.connects == connects and clock.t == waited   # no second wait
    for exc, case in ((first.value, "b"), (second.value, "c")):
        text = _repr(config, case, exc)
        assert text.startswith(f"[{case}] [slt-downstream] {case}: not run: case 'a' restarted the app nodes")
        assert "did not accept connections afterwards" in text
        assert text.count("[slt-downstream]") == 1
    lines = poison.summary_lines(config)
    assert "2 later failure(s) are downstream of it" in lines[1]
    assert lines[2:] == ["  cases/b/test.yaml::b", "  cases/c/test.yaml::c"]


def test_a_failed_restart_is_recorded_and_reraised():
    config = SimpleNamespace()

    def _boom(client):
        raise TimeoutError("CLUSTER-READY deadline (300s) expired")
    with pytest.raises(TimeoutError):
        poison.restart(config, "a", None, _boom)
    ev = poison.event(config)
    assert ev.state == "restart-failed" and "TimeoutError: CLUSTER-READY" in ev.error
    # The poisoning case's own failure is not downstream of itself.
    assert "[slt-downstream]" not in _repr(config, "a", ConnectionResetError(54, "reset"))


def test_a_failed_restart_still_lets_a_recovered_cluster_run():
    config, cluster, clock = SimpleNamespace(), _Cluster(), _Clock()
    with pytest.raises(RuntimeError):
        poison.restart(config, "a", None, lambda client: (_ for _ in ()).throw(RuntimeError("docker restart failed")))
    assert _gate(config, "b", cluster, clock) is not None
    assert poison.event(config).state == "ready"


def test_later_connection_failure_names_the_recovery_event():
    config, cluster, clock = SimpleNamespace(), _Cluster(), _Clock()
    poison.restart(config, "a", None, lambda client: None)
    _gate(config, "b", cluster, clock)
    # Wrapped the way requests wraps it: the reset is only in the chain.
    try:
        try:
            raise ConnectionResetError(54, "Connection reset by peer")
        except ConnectionResetError as e:
            raise RuntimeError("deploy failed") from e
    except RuntimeError as wrapped:
        exc = wrapped
    text = _repr(config, "c", exc)
    last = text.splitlines()[-1]
    assert last.startswith("[c] deploy failed [slt-downstream] connection error after the OP-loader "
                           "recovery: case 'a' restarted the app nodes at ")
    # Text-only (a client error that quotes the reset) counts too; an assertion failure does not.
    assert "[slt-downstream]" in _repr(config, "d", RuntimeError("('Connection aborted.', ConnectionResetError(54))"))
    assert "[slt-downstream]" not in _repr(config, "e", AssertionError("row count 3 != 4"))
    assert poison.summary_lines(config)[1:] == ["2 later failure(s) are downstream of it, not independent:",
                                                "  cases/c/test.yaml::c", "  cases/d/test.yaml::d"]
