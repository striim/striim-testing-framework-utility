"""``striim-test`` pip launcher CLI and maintenance entry points."""
from __future__ import annotations

import os
import sys
from pathlib import Path
from typing import Callable

from striim_test_launcher import data_dir as default_data_dir, package_root, release_version
from striim_test_launcher.errors import CONFIG, OK, LauncherError
from striim_test_launcher.inventory import extract_working_copy, load_bundle, verify_working_copy
from striim_test_launcher.lease import WorkingCopyLease, lease_timeout
from striim_test_launcher.platform_paths import (
    check_python_version,
    check_supported_platform,
    project_key,
    working_copy_paths,
)
from striim_test_launcher.project_binding import (
    BoundProject,
    bind_project,
    check_framework_home_conflict,
    check_not_protected,
    check_state_dir_overrides,
    effective_installer_digest,
    resolve_against,
    resolve_case_records,
)

_FRAMEWORK_COMMANDS = ("list", "run", "doctor", "fetch")
_ALL_COMMANDS = ("list", "run", "doctor", "fetch", "service", "ledger", "preflight")
_HELP_FLAGS = frozenset({"-h", "--help"})

_TOP_HELP = """usage: striim-test [-h] [--version] {list,run,doctor,fetch,service,ledger,preflight} ...

Run the Striim testing framework from a verified per-project working copy.

commands:
  list                  offline: collect and print selected case IDs
  run                   run selected tiers and runners
  doctor                check .env, Striim and the services the selected cases require
  fetch                 download and verify a runnable example bundle
  service               start or stop live or integration services
  ledger                replay an unfinished ownership ledger
  preflight             run the live preflight / teardown driver

options:
  -h, --help            show this help message and exit
  --version             show the installed framework version and exit
"""

_SUB_HELP = {
    "service": (
        "usage: striim-test service {live,integration} [--targets PATH] <start|stop> [ARGS ...]\n\n"
        "Start or stop live (livetest.cli) or integration (inttest.cli) services inside the\n"
        "verified working copy. Requires --targets PATH or GOLD_TARGETS.\n"
    ),
    "ledger": (
        "usage: striim-test ledger replay [--targets PATH] <LEDGER_FILE>\n\n"
        "Replay an unfinished ownership ledger (livetest.ownership replay) inside the\n"
        "verified working copy. Requires --targets PATH or GOLD_TARGETS.\n"
    ),
    "preflight": (
        "usage: striim-test preflight [--targets PATH] [ARGS ...]\n\n"
        "Run livetest.preflight inside the verified working copy.\n"
        "Requires --targets PATH or GOLD_TARGETS.\n"
    ),
    "list": (
        "usage: striim-test list --targets PATH [--tier TIER] [--suite SUITE]\n\n"
        "Offline: collect and print selected case IDs. Requires --targets PATH or GOLD_TARGETS.\n"
    ),
    "run": (
        "usage: striim-test run [PATH] --targets PATH [--tier TIER] [--suite SUITE]\n"
        "                       [--case ID ...] [--parallel] [--keep-resources] [--dry-run]\n\n"
        "Run selected tiers and runners. Requires --targets PATH or GOLD_TARGETS.\n"
    ),
    "doctor": (
        "usage: striim-test doctor --targets PATH [--case PATH ...] [--strict]\n\n"
        "Check .env, Striim and required services. Requires --targets PATH or GOLD_TARGETS.\n"
    ),
    "fetch": (
        "usage: striim-test fetch --gcs-prefix gs://BUCKET/TOOL/RELEASE --destination DIR [--endpoint URL]\n\n"
        "Download and verify a runnable example bundle.\n"
    ),
}


def _err(message: str) -> None:
    print(f"striim-test: error: {message}", file=sys.stderr)


def _wants_help(args: list[str]) -> bool:
    for tok in args:
        if tok == "--":
            return False
        if tok in _HELP_FLAGS:
            return True
    return False


def _extract_option(
    args: list[str],
    name: str,
    *,
    remove: bool,
    replace_with: str | None = None,
) -> tuple[str | None, list[str]]:
    """Scan ``args`` (stopping at ``--``) for ``--<name> VALUE`` or ``--<name>=VALUE``.

    Returns ``(last_value, new_args)``. Raises ``LauncherError`` if the flag is missing its value.
    """
    flag = f"--{name}"
    prefix = f"{flag}="
    found: str | None = None
    out: list[str] = []
    i = 0
    end_opts = False
    while i < len(args):
        tok = args[i]
        if not end_opts and tok == "--":
            end_opts = True
            out.append(tok)
            i += 1
            continue
        if not end_opts and tok == flag:
            if i + 1 >= len(args):
                raise LauncherError(f"{flag} requires a value")
            found = args[i + 1]
            if not remove:
                out.append(flag)
                out.append(replace_with if replace_with is not None else found)
            i += 2
            continue
        if not end_opts and tok.startswith(prefix):
            found = tok[len(prefix) :]
            if not found:
                raise LauncherError(f"{flag} requires a non-empty value")
            if not remove:
                out.append(f"{prefix}{replace_with}" if replace_with is not None else tok)
            i += 1
            continue
        out.append(tok)
        i += 1
    return found, out


def _build_pythonpath(work_dir: Path, existing: str | None) -> str:
    roots = [
        str((work_dir / "scripts" / "cli").resolve()),
        str((work_dir / "scripts" / "live").resolve()),
        str((work_dir / "scripts" / "integration").resolve()),
    ]
    parts = list(roots)
    if existing:
        for entry in existing.split(os.pathsep):
            if entry and entry not in parts:
                parts.append(entry)
    return os.pathsep.join(parts)


def _prepare_child_env(
    base_env: dict[str, str],
    work_dir: Path,
    bound: BoundProject | None,
    *,
    cwd: Path,
    protected_roots: list[Path],
    bind_state_dir: bool,
) -> dict[str, str]:
    check_framework_home_conflict(
        base_env, cwd, bound.root if bound is not None else None, work_dir
    )
    child = dict(base_env)
    child["PYTHONDONTWRITEBYTECODE"] = "1"
    child["PYTHONPATH"] = _build_pythonpath(work_dir, base_env.get("PYTHONPATH"))
    child["SLT_FRAMEWORK_HOME"] = str(work_dir.resolve())

    if bound is not None:
        check_not_protected(bound.root, "project root", protected_roots)
        check_not_protected(bound.state_dir, "stateDir", protected_roots)
        check_state_dir_overrides(base_env, cwd, bound.root, protected_roots)
        child["SLT_PROJECT_ROOT"] = str(bound.root)
        child["GOLD_TARGETS"] = str(bound.manifest)
        child["SLT_CASE_RECORDS"] = resolve_case_records(
            base_env, cwd, bound.root, protected_roots
        )
        if bind_state_dir:
            bound.state_dir.mkdir(parents=True, exist_ok=True)
            child["SLT_STATE_DIR"] = str(bound.state_dir)
    return child


def _parse_maintenance(
    command: str,
    rest: list[str],
    cwd: Path,
    protected_roots: list[Path],
) -> tuple[str, list[str]]:
    """Return ``(module_name, module_argv)`` for ``service``, ``ledger``, or ``preflight``."""
    if command == "service":
        if not rest or rest[0] not in ("live", "integration"):
            raise LauncherError(
                "service requires a tier: `striim-test service live ...` or "
                "`striim-test service integration ...`"
            )
        tier = rest[0]
        mod_args = rest[1:]
        if not mod_args:
            raise LauncherError(
                f"service {tier} requires an action (for example: `start ...` or `stop ...`)"
            )
        module = "livetest.cli" if tier == "live" else "inttest.cli"
        return module, mod_args

    if command == "ledger":
        if not rest or rest[0] != "replay":
            raise LauncherError("ledger supports `striim-test ledger replay <file>`")
        if len(rest) != 2 or not rest[1].strip():
            raise LauncherError("ledger replay requires exactly one ledger file path")
        ledger_path = resolve_against(rest[1], cwd)
        check_not_protected(ledger_path, "ledger path", protected_roots)
        return "livetest.ownership", ["replay", str(ledger_path)]

    if command == "preflight":
        return "livetest.preflight", list(rest)

    raise LauncherError(f"unknown command: {command!r}")


def launch(
    argv: list[str],
    *,
    env: dict[str, str] | None = None,
    cwd: Path | None = None,
    data_dir: Path | None = None,
    exec_fn: Callable[[str, list[str], dict[str, str]], int | None] | None = None,
    platform: str | None = None,
    python_version=None,
) -> int:
    """Validate, lease, extract/verify, bind project, and launch the target module."""
    check_supported_platform(
        platform=platform,
        os_name="nt" if (platform or "").startswith("win") else os.name,
    )
    check_python_version(python_version)

    if not argv or argv[0] in _HELP_FLAGS:
        print(_TOP_HELP, end="")
        return OK
    if argv[0] == "--version":
        print(f"striim-test {release_version()}")
        return OK

    command = argv[0]
    rest = list(argv[1:])

    if command not in _ALL_COMMANDS:
        raise LauncherError(
            f"unknown command {command!r}; expected one of: {', '.join(_ALL_COMMANDS)}"
        )

    if _wants_help(rest):
        print(_SUB_HELP[command], end="")
        return OK

    base_env = dict(os.environ if env is None else env)
    caller_cwd = Path.cwd().resolve() if cwd is None else Path(cwd).resolve()
    bundle_dir = default_data_dir() if data_dir is None else Path(data_dir).resolve()
    bundle = load_bundle(bundle_dir)

    requires_project = command != "fetch"
    if command in ("list", "run", "doctor"):
        raw_targets, _ = _extract_option(rest, "targets", remove=False)
        bound: BoundProject | None = bind_project(raw_targets, base_env, caller_cwd)
        _, forwarded = _extract_option(
            rest, "targets", remove=False, replace_with=str(bound.manifest)
        )
        key_dir: Path | str = bound.root
        installer_digest = effective_installer_digest(base_env, caller_cwd)
    elif command in ("service", "ledger", "preflight"):
        raw_targets, rest_no_targets = _extract_option(rest, "targets", remove=True)
        bound = bind_project(raw_targets, base_env, caller_cwd)
        forwarded = rest_no_targets
        key_dir = bound.root
        installer_digest = effective_installer_digest(base_env, caller_cwd)
    else:
        # fetch: no project manifest required (creates a new example project directory).
        bound = None
        forwarded = list(rest)
        key_dir = "_fetch"
        installer_digest = effective_installer_digest({}, caller_cwd)

    key = project_key(key_dir, bundle.release_digest, installer_digest)
    rel_dir, work_dir, lease_file = working_copy_paths(
        bundle.version,
        bundle.release_digest,
        key,
        base_env,
        platform=platform,
    )
    protected_roots = [work_dir, rel_dir, package_root(), bundle_dir]

    if command == "fetch":
        raw_dest, _ = _extract_option(forwarded, "destination", remove=False)
        if raw_dest:
            check_not_protected(
                resolve_against(raw_dest, caller_cwd), "--destination", protected_roots
            )

    if command in ("service", "ledger", "preflight"):
        module, module_args = _parse_maintenance(command, forwarded, caller_cwd, protected_roots)
        child_argv = [sys.executable, "-P", "-m", module, *module_args]
        bind_state_dir = True
    else:
        child_argv = [sys.executable, "-P", "-m", "striim_test", command, *forwarded]
        bind_state_dir = False

    # Validate environment conflicts and path containment before acquiring the lease or extracting.
    child_env = _prepare_child_env(
        base_env,
        work_dir,
        bound,
        cwd=caller_cwd,
        protected_roots=protected_roots,
        bind_state_dir=False,
    )

    timeout = lease_timeout(base_env)
    lease = WorkingCopyLease.acquire(
        lease_file, work_dir, timeout=timeout, command=[command, *forwarded]
    )
    try:
        if not work_dir.exists() and not work_dir.is_symlink():
            extract_working_copy(bundle, work_dir)
        else:
            verify_working_copy(work_dir, bundle, allow_generated=True)

        if bind_state_dir and bound is not None:
            bound.state_dir.mkdir(parents=True, exist_ok=True)
            child_env["SLT_STATE_DIR"] = str(bound.state_dir)

        lease.prepare_for_exec()
        if exec_fn is None:
            os.execve(sys.executable, child_argv, child_env)
            return OK  # unreachable
        res = exec_fn(sys.executable, child_argv, child_env)
        lease.release()
        return OK if res is None else int(res)
    except BaseException:
        lease.release()
        raise


def main(argv: list[str] | None = None) -> int:
    args = list(sys.argv[1:] if argv is None else argv)
    try:
        return launch(args)
    except LauncherError as exc:
        _err(exc.message)
        return exc.code
    except KeyboardInterrupt:
        _err("interrupted")
        return 4
