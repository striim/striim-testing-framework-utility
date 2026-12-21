"""Per-xdist-worker Spanner emulators, for cases that opt in with ``spanner_emulator: per_worker``.

The emulator runs one read-write transaction at a time, so a parallel run keeps ``requires:
[spanner]`` cases in a serial pass. A case whose app reaches Spanner only through JDBC
(``jdbc:cloudspanner://<host>:<port>/...?autoConfigEmulator=true``: DatabaseJdbcWriter, say) names
its emulator in the URL, so it can run against an emulator of its own. Google's client in the
Striim JVM (SpannerWriter, SpannerCDCReader) reads the JVM-wide ``SPANNER_EMULATOR_HOST`` instead,
which names the stack's one emulator; those cases stay on it.

Active only when all hold: the case opts in, the process is an xdist worker (``PYTEST_XDIST_WORKER``
``gw<N>``) and ``SLT_PARALLEL`` is on. Anything else resolves the stack's emulator as before.

Each worker brings up the stack's own ``services/spanner/compose.yaml`` with
``SLT_SPANNER_WORKER_SUFFIX=gw<N>``: project and container ``<prefix->slt-spanner-gw<N>``, gRPC on
``SLT_SPANNER_WORKER_GRPC_BASE_PORT + N`` (9310) and REST on ``SLT_SPANNER_WORKER_REST_BASE_PORT +
N`` (9410). Nothing is set in this process's environment: the shared emulator's compose run and the
Striim cluster's override never see these values.

Ownership: the container is run-owned and throwaway, also under ``SLT_INFRA_OWNERSHIP=shared``.
No other run can use it (it is named for one worker and its port is held by this process's lock),
it carries no state another run needs, and the stack's shared ``slt-spanner`` is never started,
stopped or recreated for it. A machine-wide lock on its gRPC port, held from bring-up until the
worker's session ends, keeps a second run from claiming the same port; that run fails the case
and names the base-port settings. The worker removes the container (``down -v``) when its
session finishes. A worker that dies leaves it; the next bring-up on that port, under the lock,
removes it first.

The integration engine runs the same machinery on its own names (``inttest.spanner_worker``): a
``Profile`` carries the setting names, defaults, container name and compose environment of one
engine. ``LIVE`` is the default everywhere here.
"""
from __future__ import annotations

import re
from dataclasses import dataclass, field
from typing import Callable

from filelock import FileLock, Timeout

from livetest import bindaddr, dockercmd, lockdir, paths, stack

MODES = ("shared", "per_worker")
SUFFIX_ENV = "SLT_SPANNER_WORKER_SUFFIX"
GRPC_BASE_ENV = "SLT_SPANNER_WORKER_GRPC_BASE_PORT"
REST_BASE_ENV = "SLT_SPANNER_WORKER_REST_BASE_PORT"
GRPC_BASE_DEFAULT = 9310
REST_BASE_DEFAULT = 9410
# The pytest marker a per_worker case carries beside `spanner`, so a runner can put it in the
# parallel pass: -m "live and (not spanner or spanner_per_worker)".
MARKER = "spanner_per_worker"

_WORKER = re.compile(r"gw(\d+)")


class WorkerEmulatorError(Exception):
    pass


def _live_compose_env() -> dict:
    from livetest.services import _compose_env as services_compose_env
    return services_compose_env()


@dataclass(frozen=True)
class Profile:
    """One engine's names for its per-worker emulators."""
    suffix_env: str             # the compose file's project/container suffix variable
    grpc_base_env: str
    rest_base_env: str
    grpc_base_default: int
    rest_base_default: int
    grpc_port_env: str          # the variables the compose file publishes its ports from
    rest_port_env: str
    container: str              # the stack emulator's unprefixed container name
    prefixed: Callable          # (name, env) -> the name under the engine's stack prefix
    compose_env: Callable       # () -> the environment the engine's compose runs get


LIVE = Profile(suffix_env=SUFFIX_ENV, grpc_base_env=GRPC_BASE_ENV, rest_base_env=REST_BASE_ENV,
               grpc_base_default=GRPC_BASE_DEFAULT, rest_base_default=REST_BASE_DEFAULT,
               grpc_port_env="SLT_SPANNER_GRPC_HOST_PORT", rest_port_env="SLT_SPANNER_REST_HOST_PORT",
               container="slt-spanner", prefixed=stack.prefixed, compose_env=_live_compose_env)


def active(mode, env) -> bool:
    """True when a case with ``spanner_emulator: <mode>`` gets its worker's own emulator here."""
    return (mode == "per_worker" and bool(env.get("PYTEST_XDIST_WORKER"))
            and paths.flag("SLT_PARALLEL", env))


def _base_port(env, name, default) -> int:
    raw = (env.get(name) or "").strip()
    if not raw:
        return default
    if not raw.isdigit() or not 1024 <= int(raw) <= 65535:
        raise WorkerEmulatorError(f"{name}={raw!r} is not a port number (1024-65535)")
    return int(raw)


@dataclass(frozen=True)
class Plan:
    worker: str
    container: str
    grpc_port: int
    rest_port: int
    profile: Profile = field(default=LIVE, compare=False, repr=False)

    def compose_overrides(self) -> dict:
        """The settings the compose run gets on top of the usual compose environment."""
        return {self.profile.suffix_env: self.worker,
                self.profile.grpc_port_env: str(self.grpc_port),
                self.profile.rest_port_env: str(self.rest_port)}


def plan(env, profile: Profile = LIVE) -> Plan:
    """Name and ports of this worker's emulator."""
    worker = env.get("PYTEST_XDIST_WORKER") or ""
    m = _WORKER.fullmatch(worker)
    if not m:
        raise WorkerEmulatorError(f"PYTEST_XDIST_WORKER={worker!r} is not an xdist worker id (gw<N>)")
    n = int(m.group(1))
    gname, rname = profile.grpc_base_env, profile.rest_base_env
    grpc = _base_port(env, gname, profile.grpc_base_default) + n
    rest = _base_port(env, rname, profile.rest_base_default) + n
    if grpc > 65535 or rest > 65535:
        raise WorkerEmulatorError(f"worker {worker}: port {max(grpc, rest)} is past 65535; lower "
                                  f"{gname}/{rname}")
    if grpc == rest:
        raise WorkerEmulatorError(f"worker {worker}: gRPC and REST ports are both {grpc}; set "
                                  f"{gname} and {rname} further apart")
    return Plan(worker=worker, container=profile.prefixed(f"{profile.container}-{worker}", env),
                grpc_port=grpc, rest_port=rest, profile=profile)


def base_for(shared_base: dict, p: Plan) -> dict:
    """The stack emulator's connection settings, moved to this worker's ports. The tokens
    (``SPANNER_*_URL``) and the admin clients are built from it as from the shared one."""
    out = dict(shared_base)
    out["port"] = p.grpc_port
    out["admin_port"] = p.rest_port
    return out


def port_lock_path(port: int):
    """Machine-wide, not stack-scoped: two stacks with the same base ports collide on the port. Shared by
    both engines, so a live and an integration worker that pick the same port collide on the lock too."""
    return stack.host_lock_path(f".slt-spanner-worker-port-{port}.lock")


@dataclass
class _Up:
    plan: Plan
    compose: object
    lock: object


# This process's emulator. One per worker process; the session's finish removes it.
_ACTIVE: dict = {}


def _compose_env(p: Plan, run):
    cenv = p.profile.compose_env()
    cenv.update(bindaddr.compose_env(cenv, run=run))
    cenv.update(p.compose_overrides())
    return cenv


def _down(compose, cenv, run):
    return run(["docker", "compose", "-f", str(compose), "down", "-v"],
               timeout=dockercmd.COMPOSE_DOWN_TIMEOUT_S, env=cenv)


def ensure(defn, env, *, run=None, progress=None, lock_factory=None, profile: Profile = LIVE) -> Plan:
    """Bring this worker's emulator up once per process; return its plan. ``defn`` names the
    service's directory and compose file (``.name``, ``.dir``, ``.compose``). Raises
    WorkerEmulatorError when the port lock is held by another process or `compose up` fails."""
    p = plan(env, profile)
    up = _ACTIVE.get(p.worker)
    if up is not None:
        return up.plan
    run = run or dockercmd.run
    if not defn.compose:
        raise WorkerEmulatorError(f"service {defn.name} names no compose file")
    compose = defn.dir / defn.compose
    lock_path = port_lock_path(p.grpc_port)
    lock = (lock_factory or (lambda path: FileLock(str(path), mode=lockdir.file_mode())))(lock_path)
    try:
        lock.acquire(timeout=0)
    except Timeout:
        raise WorkerEmulatorError(
            f"port {p.grpc_port} for {p.container} is held by another process ({lock_path}): another "
            f"run uses per-worker Spanner emulators on these ports; give this run its own "
            f"{profile.grpc_base_env}/{profile.rest_base_env}") from None
    try:
        cenv = _compose_env(p, run)
        if progress:
            progress("spanner", f"per-worker emulator {p.container} (ports {p.grpc_port}/{p.rest_port})")
        # A container a dead worker left on this port: we hold the port's lock, so it is ours to remove.
        _down(compose, cenv, run)
        r = run(["docker", "compose", "-f", str(compose), "up", "-d", "--wait"],
                timeout=dockercmd.COMPOSE_UP_TIMEOUT_S, env=cenv)
        if getattr(r, "returncode", 0):
            _down(compose, cenv, run)
            why = ((getattr(r, "stderr", "") or getattr(r, "stdout", "") or "").strip())[-500:]
            raise WorkerEmulatorError(
                f"docker compose up failed for {p.container}: {why} (a port in use: set "
                f"{profile.grpc_base_env}/{profile.rest_base_env})")
    except BaseException:
        lock.release()
        raise
    _ACTIVE[p.worker] = _Up(plan=p, compose=compose, lock=lock)
    return p


def teardown(*, run=None) -> list:
    """Remove the emulators this process brought up and release their port locks. Returns
    ``[(container, error)]`` for each that could not be removed (its lock is released anyway: the
    next bring-up on the port removes it first)."""
    run = run or dockercmd.run
    failures = []
    for worker, up in list(_ACTIVE.items()):
        try:
            cenv = _compose_env(up.plan, run)
            r = _down(up.compose, cenv, run)
            if getattr(r, "returncode", 0):
                failures.append((up.plan.container,
                                 ((getattr(r, "stderr", "") or "").strip())[-500:] or "docker compose down failed"))
        except Exception as e:      # noqa: BLE001 -- reported to the caller
            failures.append((up.plan.container, f"{type(e).__name__}: {e}"))
        finally:
            _ACTIVE.pop(worker, None)
            try:
                up.lock.release()
            except Exception:       # noqa: BLE001 -- the process exit releases it too
                pass
    return failures


def active_containers() -> list:
    return [up.plan.container for up in _ACTIVE.values()]
