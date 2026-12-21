"""Per-xdist-worker Spanner emulators for integration cases (``spanner_emulator: per_worker``).

The live engine's machinery (``livetest.spanner_worker``) on this engine's names. The emulator runs
one read-write transaction at a time, so a parallel run keeps ``requires: [spanner]`` cases in a
serial pass. A case whose operator reaches Spanner only through the JDBC URL tokens
(``${SPANNER_GSQL_URL}``/``${SPANNER_PG_URL}``: DatabaseJdbcWriter, say) can run against an emulator
of its own instead.

Active only when all hold: the case opts in, the process is an xdist worker (``PYTEST_XDIST_WORKER``
``gw<N>``) and ``SLT_PARALLEL`` is on (the switch this engine requires for ``-n`` at all). Anything
else uses the stack's emulator as before.

Each worker brings up ``services/spanner/compose.yaml`` with ``INT_SPANNER_WORKER_SUFFIX=gw<N>``:
project and container ``<INT_STACK_PREFIX->int-spanner-gw<N>``, gRPC on
``INT_SPANNER_WORKER_GRPC_BASE_PORT + N`` (19310) and REST on ``INT_SPANNER_WORKER_REST_BASE_PORT +
N`` (19410). Nothing is set in this process's environment.

Ownership: run-owned and throwaway, under ``SLT_INFRA_OWNERSHIP=shared`` too. It is not recorded in
the started-services registry (``.int-services-up.json``) and the controller's teardown never sees
it; a machine-wide lock on its gRPC port, shared with the live engine's, keeps any other run off it
until the worker's session ends, and the worker then removes it (``down -v`` of its own project),
whatever ``INT_KEEP_SERVICES`` says. A worker that dies leaves it; the next bring-up on that port,
under the lock, removes it first.
"""
from __future__ import annotations

import types

from livetest import spanner_worker as _sw
from livetest.spanner_worker import (  # noqa: F401 -- this engine's API, shared with live
    MARKER, MODES, WorkerEmulatorError, active, active_containers, base_for, port_lock_path, teardown,
)

SUFFIX_ENV = "INT_SPANNER_WORKER_SUFFIX"
GRPC_BASE_ENV = "INT_SPANNER_WORKER_GRPC_BASE_PORT"
REST_BASE_ENV = "INT_SPANNER_WORKER_REST_BASE_PORT"
GRPC_BASE_DEFAULT = 19310
REST_BASE_DEFAULT = 19410


def _prefixed(name: str, env) -> str:
    from inttest.services import stack_prefix
    p = stack_prefix(env)
    return f"{p}-{name}" if p else name


def _compose_env() -> dict:
    from inttest.services import _compose_up_env
    return _compose_up_env("spanner")


PROFILE = _sw.Profile(
    suffix_env=SUFFIX_ENV, grpc_base_env=GRPC_BASE_ENV, rest_base_env=REST_BASE_ENV,
    grpc_base_default=GRPC_BASE_DEFAULT, rest_base_default=REST_BASE_DEFAULT,
    grpc_port_env="INT_SPANNER_GRPC_HOST_PORT", rest_port_env="INT_SPANNER_REST_HOST_PORT",
    container="int-spanner", prefixed=_prefixed, compose_env=_compose_env)


def plan(env) -> _sw.Plan:
    return _sw.plan(env, PROFILE)


def service_def():
    """The stack emulator's directory and compose file, as ``livetest.spanner_worker.ensure`` reads them."""
    from inttest import resources
    from inttest.services import _service_spec
    return types.SimpleNamespace(name="spanner", dir=resources.service_dir("spanner"),
                                 compose=_service_spec("spanner").get("compose"))


def ensure(env, *, defn=None, run=None, progress=None, lock_factory=None) -> _sw.Plan:
    """Bring this worker's emulator up once per process; return its plan (see
    ``livetest.spanner_worker.ensure``)."""
    return _sw.ensure(defn if defn is not None else service_def(), env, run=run, progress=progress,
                      lock_factory=lock_factory, profile=PROFILE)
