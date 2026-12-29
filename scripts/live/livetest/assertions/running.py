from __future__ import annotations

import time

from livetest.assertions import AssertionFailed
from livetest.resultschema import build_assertion_result
from livetest.striim import TERMINAL_STATUSES


def assert_running(client, apps: list[str], timeout: float, poll: float = 2.0, progress=None) -> list[dict]:
    """Every application RUNNING in one poll. A terminal status fails at once."""
    if not apps:
        raise AssertionFailed("assert.running: no application to check", [])
    started = time.monotonic()
    deadline = started + timeout
    while True:
        try:
            seen = {a: client.current_status(a) for a in apps}
        except Exception as e:      # noqa: BLE001 - an unread status is not RUNNING
            raise AssertionFailed(f"assert.running: cannot read the application statuses: {e}", []) from e
        down = {a: seen.get(a, "not read") for a in apps if seen.get(a) != "RUNNING"}
        expired = time.monotonic() >= deadline
        if not down or expired or TERMINAL_STATUSES & set(down.values()):
            break
        if progress:
            progress(time.monotonic() - started, float(timeout))
        time.sleep(min(poll, max(0.0, deadline - time.monotonic())))
    detail = f"RUNNING: {', '.join(apps)}" if not down else (
        "assert.running: not RUNNING: " + ", ".join(f"{a} is {s}" for a, s in down.items())
        + (f" (waited {timeout:g}s)" if expired else ""))
    record = build_assertion_result(
        type="running", status="failed" if down else "passed", spec={}, detail=detail,
        expected={"kind": "rows", "rows": [{"app": a, "status": "RUNNING"} for a in apps]},
        actual={"kind": "rows", "rows": [{"app": a, "status": s} for a, s in seen.items()]})
    if down:
        raise AssertionFailed(detail, [record])
    return [record]
