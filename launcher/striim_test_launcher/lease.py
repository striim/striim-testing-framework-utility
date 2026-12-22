"""Exclusive per-working-copy kernel ``flock`` lease preserved across ``os.execve``."""
from __future__ import annotations

import datetime
import json
import os
import time
from pathlib import Path

from striim_test_launcher.errors import LauncherError

DEFAULT_LEASE_TIMEOUT_S = 30.0
LEASE_TIMEOUT_ENV = "STRIIM_TEST_LEASE_TIMEOUT"
LEASE_FD_ENV = "_STRIIM_TEST_LEASE_FD"
_POLL_INTERVAL_S = 0.05
_COMMAND_SUMMARY_MAX = 200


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


def _summarize_command(command: list[str] | None) -> str:
    """Bounded command summary so long --case lists never truncate holder pid/started metadata."""
    if not command:
        return ""
    joined = " ".join(command[:6])
    if len(command) > 6:
        joined += f" ... (+{len(command) - 6} args)"
    if len(joined) > _COMMAND_SUMMARY_MAX:
        joined = joined[: _COMMAND_SUMMARY_MAX - 3] + "..."
    return joined


def _read_holder(fd: int) -> dict:
    try:
        raw = os.pread(fd, 8192, 0).decode("utf-8", errors="replace").strip()
        if not raw:
            return {}
        data = json.loads(raw)
        return data if isinstance(data, dict) else {}
    except (OSError, ValueError):
        return {}


class WorkingCopyLease:
    """Exclusive POSIX ``flock`` lease held from before verification across ``os.execve``
    and inherited by spawned tier/runner children via ``_STRIIM_TEST_LEASE_FD``.

    Closing the descriptor releases the kernel lock only when the last process sharing the
    open file description exits; ``LOCK_UN`` is never called on a shared description.
    """

    def __init__(self, lock_path: Path, fd: int, work_dir: Path, started: str, command_summary: str):
        self.lock_path = lock_path
        self.fd: int | None = fd
        self.work_dir = work_dir
        self.started = started
        self.command_summary = command_summary

    def _write_record(self) -> None:
        if self.fd is None:
            return
        record = {
            "command": self.command_summary,
            "pid": os.getpid(),
            "started": self.started,
            "workDir": str(self.work_dir),
        }
        data = (json.dumps(record, sort_keys=True) + "\n").encode("utf-8")
        os.ftruncate(self.fd, 0)
        os.lseek(self.fd, 0, os.SEEK_SET)
        os.write(self.fd, data)
        os.fsync(self.fd)

    @classmethod
    def acquire(
        cls,
        lock_path: Path,
        work_dir: Path,
        *,
        timeout: float = DEFAULT_LEASE_TIMEOUT_S,
        command: list[str] | None = None,
    ) -> "WorkingCopyLease":
        import fcntl  # Deferred so importing CLI on native Windows hits platform guard first.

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

        if fd < 3:
            dup_cmd = getattr(fcntl, "F_DUPFD_CLOEXEC", fcntl.F_DUPFD)
            try:
                high_fd = fcntl.fcntl(fd, dup_cmd, 3)
                if dup_cmd == fcntl.F_DUPFD:
                    os.set_inheritable(high_fd, False)
            except OSError as exc:
                try:
                    os.close(fd)
                except OSError:
                    pass
                raise LauncherError(
                    f"cannot duplicate working-copy lease {lock_path}: {exc}"
                ) from exc
            try:
                os.close(fd)
            except OSError:
                pass
            fd = high_fd

        deadline = time.monotonic() + timeout
        try:
            while True:
                try:
                    fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
                    break
                except BlockingIOError:
                    holder = _read_holder(fd)
                    remaining = deadline - time.monotonic()
                    if remaining <= 0:
                        pid = holder.get("pid", "unknown")
                        started = holder.get("started", "unknown")
                        raise LauncherError(
                            f"working copy {work_dir} is busy: exclusive lease {lock_path} "
                            f"not acquired within {timeout:g}s (held by pid {pid}, started {started})"
                        ) from None
                    time.sleep(min(_POLL_INTERVAL_S, remaining))

            lease_obj = cls(lock_path, fd, work_dir, _utc_now(), _summarize_command(command))
            try:
                lease_obj._write_record()
            except OSError as exc:
                raise LauncherError(
                    f"cannot write working-copy lease record {lock_path}: {exc}"
                ) from exc
            return lease_obj
        except BaseException:
            try:
                os.close(fd)
            except OSError:
                pass
            raise

    def prepare_for_exec(self) -> int:
        """Mark the lease fd inheritable so ``os.execve`` and spawned children hold the flock."""
        if self.fd is None:
            raise LauncherError("working-copy lease is already released")
        os.set_inheritable(self.fd, True)
        return self.fd

    def release(self) -> None:
        """Close this process's lease descriptor without unlocking other holders of the OFD."""
        fd, self.fd = self.fd, None
        if fd is None:
            return
        try:
            os.close(fd)
        except OSError:
            pass

    def __enter__(self) -> "WorkingCopyLease":
        return self

    def __exit__(self, exc_type, exc, tb) -> None:
        self.release()
