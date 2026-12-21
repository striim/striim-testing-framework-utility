"""Exclusive per-working-copy lease held from before verification until the last child exits."""
from __future__ import annotations

import datetime
import errno
import json
import os
import signal
import subprocess
import sys
import time
from pathlib import Path

from striim_test_launcher.errors import LauncherError

DEFAULT_LEASE_TIMEOUT_S = 30.0
LEASE_TIMEOUT_ENV = "STRIIM_TEST_LEASE_TIMEOUT"
_POLL_INTERVAL_S = 0.05
# Covers dispatch.py's 200s cancel wait plus 10s stop grace for reparented children.
_REAP_GRACE_S = 210.0
_PR_SET_PDEATHSIG = 1
_PR_SET_CHILD_SUBREAPER = 36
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


def _pgid_alive(pgid: int) -> bool:
    if not isinstance(pgid, int) or pgid <= 1:
        return False
    try:
        if pgid == os.getpgrp():
            return False
    except OSError:
        pass
    try:
        os.killpg(pgid, 0)
        return True
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    except OSError:
        return False


def _set_linux_subreaper() -> bool:
    """Make this launcher process a subreaper on Linux so orphaned descendants reparent here."""
    if not sys.platform.startswith("linux"):
        return False
    try:
        import ctypes

        libc = ctypes.CDLL(None, use_errno=True)
        return libc.prctl(_PR_SET_CHILD_SUBREAPER, 1, 0, 0, 0) == 0
    except (OSError, AttributeError):
        return False


def _child_pdeathsig_setup(parent_pid: int, orig_mask):
    """Run in the child after fork: restore signal mask and request SIGTERM if launcher dies."""
    prctl = None
    if sys.platform.startswith("linux"):
        try:
            import ctypes

            prctl = ctypes.CDLL(None, use_errno=True).prctl
        except (OSError, AttributeError):
            prctl = None

    def _setup():
        try:
            signal.pthread_sigmask(signal.SIG_SETMASK, orig_mask)
        except (OSError, AttributeError):
            pass
        if prctl is not None:
            prctl(_PR_SET_PDEATHSIG, int(signal.SIGTERM), 0, 0, 0)
            if os.getppid() != parent_pid:
                os.kill(os.getpid(), signal.SIGTERM)

    return _setup


class WorkingCopyLease:
    """Exclusive POSIX ``flock`` lease held across verification, child launch, and descendant exit."""

    def __init__(self, lock_path: Path, fd: int, work_dir: Path, started: str, command_summary: str):
        self.lock_path = lock_path
        self.fd: int | None = fd
        self.work_dir = work_dir
        self.started = started
        self.command_summary = command_summary
        self.child_pid: int | None = None
        self.child_pgid: int | None = None

    def _write_record(self, *, active: bool = True) -> None:
        if self.fd is None:
            return
        record = {
            "active": active,
            "childPgid": self.child_pgid if active else None,
            "childPid": self.child_pid if active else None,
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

    def set_child(self, child_pid: int, child_pgid: int) -> None:
        self.child_pid = child_pid
        self.child_pgid = child_pgid
        self._write_record(active=True)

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

        deadline = time.monotonic() + timeout
        acquired = False
        try:
            while True:
                try:
                    fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
                    acquired = True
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
                    continue

                # Even if the previous supervisor died abnormally, treat a still-populated
                # child process group as busy so a cleaning-up descendant is never overlapped.
                prev = _read_holder(fd)
                prev_pgid = prev.get("childPgid")
                if prev.get("active") and _pgid_alive(prev_pgid):
                    fcntl.flock(fd, fcntl.LOCK_UN)
                    acquired = False
                    remaining = deadline - time.monotonic()
                    if remaining <= 0:
                        pid = prev.get("childPid") or prev.get("pid", "unknown")
                        started = prev.get("started", "unknown")
                        raise LauncherError(
                            f"working copy {work_dir} is busy: exclusive lease {lock_path} "
                            f"not acquired within {timeout:g}s (held by child group {prev_pgid}, "
                            f"pid {pid}, started {started})"
                        ) from None
                    time.sleep(min(_POLL_INTERVAL_S, remaining))
                    continue
                break

            started = _utc_now()
            summary = _summarize_command(command)
            lease_obj = cls(lock_path, fd, work_dir, started, summary)
            lease_obj._write_record(active=True)
            return lease_obj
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
        """Mark lease inactive and release the flock."""
        if self.fd is None:
            return
        try:
            self._write_record(active=False)
        except OSError:
            pass
        fd, self.fd = self.fd, None
        try:
            import fcntl

            fcntl.flock(fd, fcntl.LOCK_UN)
        except (ImportError, OSError):
            pass
        try:
            os.close(fd)
        except OSError:
            pass

    def __enter__(self) -> "WorkingCopyLease":
        return self

    def __exit__(self, exc_type, exc, tb) -> None:
        self.release()


_FORWARDED_SIGNALS = (signal.SIGINT, signal.SIGTERM, signal.SIGHUP, signal.SIGQUIT)


def _reap_all_descendants(child_pgid: int, grace: float = _REAP_GRACE_S) -> None:
    """Wait until no direct or subreaped descendant remains alive."""
    deadline = time.monotonic() + grace
    while True:
        try:
            pid, _ = os.waitpid(-1, os.WNOHANG)
        except ChildProcessError:
            return
        except OSError as exc:
            if exc.errno == errno.ECHILD:
                return
            return
        if pid != 0:
            continue
        # At least one reparented descendant is still running (e.g. cleaning up).
        if time.monotonic() >= deadline:
            try:
                os.killpg(child_pgid, signal.SIGKILL)
            except OSError:
                pass
            return
        time.sleep(_POLL_INTERVAL_S)


def supervise_child(
    argv: list[str],
    env: dict[str, str],
    lease_obj: WorkingCopyLease,
) -> int:
    """Run ``argv`` in its own session while holding ``lease_obj`` until the last child exits.

    - Passes ``lease_obj.fd`` to the CLI child so even if the launcher itself is SIGKILLed,
      the CLI child receives SIGTERM (via Linux ``PR_SET_PDEATHSIG``) and holds the flock
      until its tier/runner children finish cleanup and exit.
    - Sets Linux ``PR_SET_CHILD_SUBREAPER`` on the launcher so if the CLI child dies
      abnormally, any surviving tier/runner descendants reparent to this launcher, which
      keeps holding ``lease_obj`` until every descendant exits.
    - Records ``childPid``/``childPgid`` in the lease file for fallback busy detection.
    """
    if lease_obj.fd is None:
        raise LauncherError("cannot supervise child without an active lease")

    _set_linux_subreaper()
    os.set_inheritable(lease_obj.fd, True)

    caught: list[int] = []
    proc_holder: list[subprocess.Popen | None] = [None]

    def _on_signal(sig, _frame):
        caught.append(sig)
        p = proc_holder[0]
        if p is not None and p.poll() is None:
            fwd = signal.SIGKILL if len(caught) >= 2 else sig
            try:
                os.killpg(p.pid, fwd)
            except OSError:
                pass

    previous: dict[int, object] = {}
    orig_mask = signal.pthread_sigmask(signal.SIG_BLOCK, set())
    try:
        try:
            for sig in _FORWARDED_SIGNALS:
                previous[sig] = signal.signal(sig, _on_signal)
        except ValueError:
            pass  # Not on main thread.

        signal.pthread_sigmask(signal.SIG_BLOCK, set(_FORWARDED_SIGNALS))
        try:
            proc = subprocess.Popen(
                argv,
                env=env,
                start_new_session=True,
                pass_fds=(lease_obj.fd,),
                preexec_fn=_child_pdeathsig_setup(os.getpid(), orig_mask),
            )
            proc_holder[0] = proc
            lease_obj.set_child(proc.pid, proc.pid)
        finally:
            signal.pthread_sigmask(signal.SIG_SETMASK, orig_mask)

        while True:
            rc = proc.poll()
            if rc is not None:
                break
            try:
                rc = proc.wait(timeout=0.2)
                break
            except subprocess.TimeoutExpired:
                continue

        # Wait for any reparented descendants (e.g. pytest cleaning up after CLI died).
        _reap_all_descendants(proc.pid)

        if rc < 0:
            return 128 + (-rc)
        return int(rc)
    finally:
        for sig, handler in previous.items():
            try:
                signal.signal(sig, handler if handler is not None else signal.SIG_DFL)
            except ValueError:
                pass
        try:
            signal.pthread_sigmask(signal.SIG_SETMASK, orig_mask)
        except OSError:
            pass
        lease_obj.release()
