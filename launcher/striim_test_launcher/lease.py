"""Exclusive per-working-copy lease held from before verification until child exit."""
from __future__ import annotations

import datetime
import fcntl
import json
import os
import time
from pathlib import Path

from striim_test_launcher.errors import LauncherError

DEFAULT_LEASE_TIMEOUT_S = 30.0
LEASE_TIMEOUT_ENV = "STRIIM_TEST_LEASE_TIMEOUT"
_POLL_INTERVAL_S = 0.05


def lease_timeout(env: dict[str, str] | None = None) -> float:
    e = os.environ if env is None else env
    raw = (e.get(LEASE_TIMEOUT_ENV) or "").strip()
    if not raw:
        return DEFAULT_LEASE_TIMEOUT_S
    try:
        value = float(raw)
    except ValueError as exc:
        raise LauncherError(
            f"{LEASE_TIMEOUT_ENV}={raw!r} must be a non-negative number of seconds"
        ) from exc
    if value < 0 or value != value or value == float("inf"):
        raise LauncherError(
            f"{LEASE_TIMEOUT_ENV}={raw!r} must be a finite non-negative number of seconds"
        )
    return value


def _utc_now() -> str:
    return datetime.datetime.now(datetime.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def _read_holder(fd: int) -> dict:
    try:
        raw = os.pread(fd, 4096, 0).decode("utf-8", errors="replace").strip()
        if not raw:
            return {}
        data = json.loads(raw)
        return data if isinstance(data, dict) else {}
    except (OSError, ValueError):
        return {}


class WorkingCopyLease:
    """Exclusive POSIX ``flock`` lease that can survive ``os.execve`` via an inheritable fd."""

    def __init__(self, lock_path: Path, fd: int, work_dir: Path):
        self.lock_path = lock_path
        self.fd: int | None = fd
        self.work_dir = work_dir

    @classmethod
    def acquire(
        cls,
        lock_path: Path,
        work_dir: Path,
        *,
        timeout: float = DEFAULT_LEASE_TIMEOUT_S,
        command: list[str] | None = None,
    ) -> "WorkingCopyLease":
        parent = lock_path.parent
        if parent.is_symlink():
            raise LauncherError(f"lease directory {parent} is a symlink; refusing to follow it")
        parent.mkdir(parents=True, exist_ok=True)
        if lock_path.is_symlink():
            raise LauncherError(f"lease file {lock_path} is a symlink; refusing to follow it")

        nofollow = getattr(os, "O_NOFOLLOW", 0)
        try:
            fd = os.open(lock_path, os.O_RDWR | os.O_CREAT | nofollow, 0o600)
        except OSError as exc:
            raise LauncherError(f"cannot open working-copy lease {lock_path}: {exc}") from exc

        deadline = time.monotonic() + timeout
        acquired = False
        try:
            while True:
                try:
                    fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
                    acquired = True
                    break
                except BlockingIOError:
                    remaining = deadline - time.monotonic()
                    if remaining <= 0:
                        holder = _read_holder(fd)
                        pid = holder.get("pid", "unknown")
                        started = holder.get("started", "unknown")
                        raise LauncherError(
                            f"working copy {work_dir} is busy: exclusive lease {lock_path} "
                            f"not acquired within {timeout:g}s (held by pid {pid}, started {started})"
                        ) from None
                    time.sleep(min(_POLL_INTERVAL_S, remaining))

            record = json.dumps(
                {
                    "command": list(command or []),
                    "pid": os.getpid(),
                    "started": _utc_now(),
                    "workDir": str(work_dir),
                },
                sort_keys=True,
            ).encode("utf-8") + b"\n"
            os.ftruncate(fd, 0)
            os.lseek(fd, 0, os.SEEK_SET)
            os.write(fd, record)
            os.fsync(fd)
            return cls(lock_path, fd, work_dir)
        except BaseException:
            if acquired:
                try:
                    fcntl.flock(fd, fcntl.LOCK_UN)
                except OSError:
                    pass
            try:
                os.close(fd)
            except OSError:
                pass
            raise

    def prepare_for_exec(self) -> int:
        """Mark the lease fd inheritable so ``os.execve`` keeps the flock alive."""
        if self.fd is None:
            raise LauncherError("working-copy lease is already released")
        os.set_inheritable(self.fd, True)
        return self.fd

    def release(self) -> None:
        """Release the lease (used on error paths before exec, or in tests)."""
        if self.fd is None:
            return
        fd, self.fd = self.fd, None
        try:
            fcntl.flock(fd, fcntl.LOCK_UN)
        except OSError:
            pass
        try:
            os.close(fd)
        except OSError:
            pass

    def __enter__(self) -> "WorkingCopyLease":
        return self

    def __exit__(self, exc_type, exc, tb) -> None:
        self.release()
