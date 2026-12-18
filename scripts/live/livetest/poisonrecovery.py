"""The OP-loader poison recovery as a run-level event, and how later cases relate to it.

A serial `exclusive` run that finds the OP class loader poisoned restarts the app nodes
(plugin's deploy path, `striim_provision.restart_app_nodes`). Before this module, every case
after a restart that left the cluster unreachable failed on its own with `ConnectionResetError`,
so the summary read as N independent failures when there was one event.

Now:
- the restart is recorded on the config (which case, when, whether it raised);
- the first case after it confirms, with a fresh client and a bounded wait, that the cluster
  accepts connections before it runs (`before_case`);
- if that wait fails, the event is marked unreachable and every remaining case fails at once
  with `[slt-downstream]` naming the event, rather than each waiting out its own timeouts;
- a later case that still fails on a connection error has the event appended to its failure
  text (`downstream_note`), and the terminal summary lists those cases under the event.
"""
from __future__ import annotations

import time
from dataclasses import dataclass
from datetime import datetime, timezone

# The same bound restart_app_nodes gives its own readiness wait.
READY_TIMEOUT_S = 300.0
POLL_S = 5.0

# Connection failures that a wrapped client error may carry only as text.
_CONNECTION_TEXT = ("ConnectionResetError", "Connection reset by peer", "ConnectionRefusedError",
                    "Connection refused", "Connection aborted", "RemoteDisconnected")

PREFIX = "[slt-downstream]"


class DownstreamOfRecovery(RuntimeError):
    """A case not run because the cluster did not come back after the recovery restart."""


@dataclass
class RecoveryEvent:
    case: str
    at: str
    # restarting -> restarted | restart-failed; the next case moves it to ready | unreachable.
    state: str = "restarting"
    error: str | None = None

    def describe(self) -> str:
        text = (f"case {self.case!r} restarted the app nodes at {self.at} to clear a poisoned "
                f"OP class loader")
        if self.state == "restart-failed":
            text += f"; the restart failed: {self.error}"
        elif self.state == "unreachable":
            text += f"; the cluster did not accept connections afterwards: {self.error}"
        return text


def _one_line(exc: BaseException) -> str:
    first = (str(exc).strip().splitlines() or [""])[0]
    return f"{type(exc).__name__}: {first}"[:300]


def event(config) -> RecoveryEvent | None:
    return getattr(config, "_slt_recovery_event", None)


def restart(config, case: str, client, restart_fn) -> RecoveryEvent:
    """Run `restart_fn(client)` (restart_app_nodes, which waits for the cluster itself) and
    record it as this run's recovery event. A failure is recorded and re-raised."""
    ev = RecoveryEvent(case=case, at=datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"))
    config._slt_recovery_event = ev
    try:
        restart_fn(client)
    except BaseException as e:
        ev.state, ev.error = "restart-failed", _one_line(e)
        raise
    ev.state = "restarted"
    return ev


def before_case(config, case: str, make_client, wait_ready, *, timeout: float = READY_TIMEOUT_S,
                sleep=time.sleep, clock=time.monotonic):
    """Called where a case would create its Striim client. Returns that client, or None when
    there is nothing to confirm (the caller then creates its own).

    After a recovery restart the first later case waits up to `timeout` for a fresh client to
    connect and for `wait_ready` (wait_cluster_ready) to see the cluster. Success marks the
    event ready and later cases skip this. Failure marks it unreachable and raises; so does
    every later case, at once."""
    ev = event(config)
    if ev is None or ev.state == "ready" or ev.case == case:
        return None
    if ev.state == "unreachable":
        raise DownstreamOfRecovery(f"{PREFIX} {case}: not run: {ev.describe()}")
    deadline = clock() + timeout
    last: Exception | None = None
    while True:
        try:
            client = make_client()
        except Exception as e:          # mid-restart: refused / reset while the JVM comes up
            last = e
            if clock() >= deadline:
                break
            sleep(min(POLL_S, max(0.0, deadline - clock())))
            continue
        try:
            wait_ready(client, timeout=max(1, int(deadline - clock())))
        except Exception as e:
            last = e
            break
        ev.state = "ready"
        return client
    ev.state, ev.error = "unreachable", _one_line(last) if last else "no reply"
    raise DownstreamOfRecovery(f"{PREFIX} {case}: not run: {ev.describe()}")


def is_connection_error(exc: BaseException | None) -> bool:
    seen = set()
    while exc is not None and id(exc) not in seen and len(seen) < 16:
        seen.add(id(exc))
        if isinstance(exc, ConnectionError):
            return True
        try:
            import requests
            if isinstance(exc, requests.exceptions.ConnectionError):
                return True
        except ImportError:
            pass
        if any(t in str(exc) for t in _CONNECTION_TEXT):
            return True
        exc = exc.__cause__ or exc.__context__
    return False


def downstream_note(config, case: str, exc: BaseException) -> str | None:
    """The text to append to a later case's connection-error failure, or None."""
    ev = event(config)
    if ev is None or ev.case == case or isinstance(exc, DownstreamOfRecovery):
        return None
    if not is_connection_error(exc):
        return None
    return f"{PREFIX} connection error after the OP-loader recovery: {ev.describe()}"


def note_downstream(config, nodeid: str) -> None:
    config.__dict__.setdefault("_slt_downstream", {})[nodeid] = None


def summary_lines(config) -> list[str]:
    ev = event(config)
    if ev is None:
        return []
    lines = [f"OP-loader recovery: {ev.describe()}."]
    down = list(getattr(config, "_slt_downstream", {}) or {})
    if down:
        lines.append(f"{len(down)} later failure(s) are downstream of it, not independent:")
        lines += [f"  {n}" for n in down]
    return lines
