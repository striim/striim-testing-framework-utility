"""``striim-test`` pip launcher CLI and maintenance entry points."""
from __future__ import annotations

import json
import os
import sys
import time
from pathlib import Path
from typing import Callable

from striim_test_launcher import data_dir as default_data_dir, package_root, release_version
from striim_test_launcher._child_bootstrap import BOOTSTRAP_ENV
from striim_test_launcher.errors import CONFIG, OK, LauncherError
from striim_test_launcher.inventory import (
    extract_working_copy,
    load_bundle,
    revalidate_generated_outputs,
    verify_working_copy,
)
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
    check_write_locations,
    effective_installer_digest,
    effective_teradata_opt_in,
    resolve_against,
    resolve_case_records,
    resolve_framework_dotenv,
    resolve_lock_dir,
)
from striim_test_launcher.striim_source import (
    DEFAULT_DOWNLOAD_TIMEOUT_S,
    DEFAULT_DOWNLOAD_TOTAL_TIMEOUT_S,
    DEFAULT_MAX_DEB_BYTES,
    DEFAULT_MAX_DRIVER_BYTES,
    DEPS_MANIFEST_ENV,
    INTERNAL_MISSING_SOURCE_HINT_ENV,
    INTERNAL_PACKAGES_URL_ENV,
    MISSING_SOURCE_MESSAGE,
    NATIVE_ONLY_ENV,
    PACKAGES_URL_ENV,
    check_shell_only_source_keys,
    command_requires_striim,
    effective_striim_url,
    ensure_packages_manifest,
    existing_packages_manifest,
    resolve_striim_version,
    validate_packages_url,
)

_ALL_COMMANDS = ("list", "run", "doctor", "fetch", "service", "ledger", "preflight")
_HELP_FLAGS = frozenset({"-h", "--help"})
_MAX_KEY_REACQUIRES = 4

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


def _resolve_plan(
    command: str,
    rest: list[str],
    base_env: dict[str, str],
    caller_cwd: Path,
    bundle,
    bundle_dir: Path,
    platform: str | None,
    *,
    allow_download: bool = False,
    driver_urls: dict[str, str] | None = None,
    download_timeout_s: float = DEFAULT_DOWNLOAD_TIMEOUT_S,
    download_total_timeout_s: float = DEFAULT_DOWNLOAD_TOTAL_TIMEOUT_S,
    max_deb_bytes: int = DEFAULT_MAX_DEB_BYTES,
    max_driver_bytes: int = DEFAULT_MAX_DRIVER_BYTES,
):
    """Resolve manifest, Striim source, working-copy key, target module/argv, and validate inputs."""
    if command in ("list", "run", "doctor"):
        raw_targets, _ = _extract_option(rest, "targets", remove=False)
        bound: BoundProject | None = bind_project(raw_targets, base_env, caller_cwd)
        _, forwarded = _extract_option(
            rest, "targets", remove=False, replace_with=str(bound.manifest)
        )
        key_dir: Path | str = bound.root
        teradata_opt_in = effective_teradata_opt_in(base_env, bound.root, caller_cwd)
    elif command in ("service", "ledger", "preflight"):
        raw_targets, rest_no_targets = _extract_option(rest, "targets", remove=True)
        bound = bind_project(raw_targets, base_env, caller_cwd)
        forwarded = rest_no_targets
        key_dir = bound.root
        teradata_opt_in = effective_teradata_opt_in(base_env, bound.root, caller_cwd)
    else:
        bound = None
        forwarded = list(rest)
        key_dir = "_fetch"
        teradata_opt_in = ""

    # Refuse SLT_STRIIM_DEPS_MANIFEST and SLT_STRIIM_PACKAGES_URL in dotenv files.
    check_shell_only_source_keys(
        base_env, bound.root if bound is not None else None, caller_cwd
    )

    # Parse maintenance / CLI target module early so Striim-requirement check knows exact target.
    if command in ("service", "ledger", "preflight"):
        # Protected root check for ledger runs again below once work_dir is known.
        if command == "service":
            if not forwarded or forwarded[0] not in ("live", "integration"):
                raise LauncherError(
                    "service requires a tier: `striim-test service live ...` or "
                    "`striim-test service integration ...`"
                )
            tier = forwarded[0]
            if not forwarded[1:]:
                raise LauncherError(
                    f"service {tier} requires an action (for example: `start ...` or `stop ...`)"
                )
            target_module = "livetest.cli" if tier == "live" else "inttest.cli"
            module_argv = forwarded[1:]
        elif command == "ledger":
            target_module = "livetest.ownership"
            module_argv = list(forwarded)
        else:
            target_module = "livetest.preflight"
            module_argv = list(forwarded)
    else:
        target_module = "striim_test"
        module_argv = [command, *forwarded]

    # Resolve Striim source: native (STRIIM_URL) vs Docker (manifest or packages URL) vs none.
    striim_url = effective_striim_url(
        base_env, bound.root if bound is not None else None, caller_cwd
    )
    manifest_raw = (base_env.get(DEPS_MANIFEST_ENV) or "").strip()
    packages_url_raw = (base_env.get(PACKAGES_URL_ENV) or "").strip()
    needs_striim = command_requires_striim(
        command, target_module, module_argv, bound, caller_cwd, env=base_env
    )

    resolved_manifest: Path | None = None
    normalized_packages_url: str | None = None
    striim_version: str | None = None
    source_mode = "none"

    if striim_url:
        source_mode = "native"
        if manifest_raw:
            resolved_manifest = resolve_against(manifest_raw, caller_cwd)
    elif manifest_raw and packages_url_raw:
        raise LauncherError(
            f"set either {DEPS_MANIFEST_ENV} or {PACKAGES_URL_ENV}, not both"
        )
    elif manifest_raw:
        source_mode = "manifest"
        resolved_manifest = resolve_against(manifest_raw, caller_cwd)
        if needs_striim and not resolved_manifest.is_file():
            raise LauncherError(
                f"{DEPS_MANIFEST_ENV}={manifest_raw!r} does not exist: {resolved_manifest}"
            )
    elif packages_url_raw:
        source_mode = "packages_url"
        normalized_packages_url = validate_packages_url(packages_url_raw)
        striim_version = resolve_striim_version(base_env)
        if allow_download and needs_striim:
            resolved_manifest = ensure_packages_manifest(
                normalized_packages_url,
                striim_version,
                base_env,
                bundle,
                teradata_opt_in=teradata_opt_in,
                platform=platform,
                driver_urls=driver_urls,
                timeout_s=download_timeout_s,
                total_timeout_s=download_total_timeout_s,
                max_deb_bytes=max_deb_bytes,
                max_driver_bytes=max_driver_bytes,
            )
        else:
            # list, run --dry-run, doctor, and non-Striim commands NEVER download.
            resolved_manifest = existing_packages_manifest(
                normalized_packages_url,
                striim_version,
                base_env,
                platform=platform,
            )
    else:
        source_mode = "none"
        if needs_striim:
            raise LauncherError(MISSING_SOURCE_MESSAGE)

    if command == "fetch":
        installer_digest = effective_installer_digest({}, caller_cwd, None)
    else:
        installer_digest = effective_installer_digest(
            base_env,
            caller_cwd,
            bound.root if bound is not None else None,
            teradata_opt_in=teradata_opt_in,
            resolved_manifest=resolved_manifest,
            striim_version=striim_version,
        )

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
        target_module, module_argv = _parse_maintenance(
            command, forwarded, caller_cwd, protected_roots
        )
    else:
        target_module = "striim_test"
        module_argv = [command, *forwarded]

    check_framework_home_conflict(
        base_env, caller_cwd, bound.root if bound is not None else None, work_dir
    )
    check_write_locations(
        base_env,
        caller_cwd,
        bound,
        protected_roots,
        check_state_children=(bound is not None),
    )

    child_env = dict(base_env)
    # Never forward SLT_STRIIM_PACKAGES_URL to the child (only the resolved absolute manifest).
    child_env.pop(PACKAGES_URL_ENV, None)
    child_env.pop(INTERNAL_PACKAGES_URL_ENV, None)
    child_env.pop(INTERNAL_MISSING_SOURCE_HINT_ENV, None)

    if source_mode == "native":
        child_env[NATIVE_ONLY_ENV] = "1"
        if resolved_manifest is not None:
            child_env[DEPS_MANIFEST_ENV] = str(resolved_manifest)
    elif resolved_manifest is not None:
        child_env[DEPS_MANIFEST_ENV] = str(resolved_manifest)
    elif source_mode == "packages_url" and command == "doctor" and normalized_packages_url is not None:
        child_env[INTERNAL_PACKAGES_URL_ENV] = normalized_packages_url
    elif source_mode == "none" and command == "doctor":
        child_env[INTERNAL_MISSING_SOURCE_HINT_ENV] = MISSING_SOURCE_MESSAGE

    child_env["PYTHONDONTWRITEBYTECODE"] = "1"
    child_env["PYTHONPATH"] = _build_pythonpath(work_dir, base_env.get("PYTHONPATH"))
    child_env["SLT_FRAMEWORK_HOME"] = str(work_dir.resolve())
    resolved_lock_dir = resolve_lock_dir(base_env, caller_cwd, protected_roots)
    if resolved_lock_dir is not None:
        child_env["SLT_LOCK_DIR"] = resolved_lock_dir
    resolved_fw_dotenv = resolve_framework_dotenv(base_env, caller_cwd)
    if resolved_fw_dotenv is not None:
        child_env["SLT_FRAMEWORK_DOTENV"] = str(resolved_fw_dotenv)
    if bound is not None:
        child_env["SLT_PROJECT_ROOT"] = str(bound.root)
        child_env["GOLD_TARGETS"] = str(bound.manifest)
        child_env["SLT_CASE_RECORDS"] = resolve_case_records(
            base_env, caller_cwd, bound.root, protected_roots
        )
        if command in ("run", "list", "service", "ledger", "preflight"):
            child_env["SLT_STATE_DIR"] = str(bound.state_dir)

    # Pass only fixed scalar fields via BOOTSTRAP_ENV; command arguments travel as normal argv.
    bootstrap_spec = {
        "command": command,
        "cwd": str(caller_cwd),
        "manifest": str(bound.manifest) if bound is not None else None,
        "module": target_module,
        "nativeMode": source_mode == "native",
        "needsStriim": needs_striim,
        "protectedRoots": [str(p.resolve()) for p in protected_roots],
        "sourceMode": source_mode,
        "teradataOptIn": teradata_opt_in,
    }
    child_env[BOOTSTRAP_ENV] = json.dumps(bootstrap_spec, sort_keys=True)

    return {
        "bound": bound,
        "child_env": child_env,
        "forwarded": forwarded,
        "key": key,
        "lease_file": lease_file,
        "module_argv": module_argv,
        "needs_striim": needs_striim,
        "source_mode": source_mode,
        "target_module": target_module,
        "work_dir": work_dir,
    }


def launch(
    argv: list[str],
    *,
    env: dict[str, str] | None = None,
    cwd: Path | None = None,
    data_dir: Path | None = None,
    exec_fn: Callable[[str, list[str], dict[str, str]], int | None] | None = None,
    platform: str | None = None,
    python_version=None,
    driver_urls: dict[str, str] | None = None,
    download_timeout_s: float = DEFAULT_DOWNLOAD_TIMEOUT_S,
    download_total_timeout_s: float = DEFAULT_DOWNLOAD_TOTAL_TIMEOUT_S,
    max_deb_bytes: int = DEFAULT_MAX_DEB_BYTES,
    max_driver_bytes: int = DEFAULT_MAX_DRIVER_BYTES,
) -> int:
    """Validate, download/verify Striim installers when needed, lease, recheck under lease,
    extract/verify/revalidate, and launch the target module."""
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

    # Deferred POSIX import so native Windows fails cleanly at check_supported_platform above.
    from striim_test_launcher.lease import LEASE_FD_ENV, WorkingCopyLease, lease_timeout

    base_env = dict(os.environ if env is None else env)
    caller_cwd = Path.cwd().resolve() if cwd is None else Path(cwd).resolve()
    bundle_dir = default_data_dir() if data_dir is None else Path(data_dir).resolve()
    bundle = load_bundle(bundle_dir)

    dl_kwargs = {
        "driver_urls": driver_urls,
        "download_timeout_s": download_timeout_s,
        "download_total_timeout_s": download_total_timeout_s,
        "max_deb_bytes": max_deb_bytes,
        "max_driver_bytes": max_driver_bytes,
    }

    # Fast early validation before downloading or potentially waiting on a busy lease.
    plan = _resolve_plan(
        command, rest, base_env, caller_cwd, bundle, bundle_dir, platform, allow_download=False
    )
    # If packages URL needs downloading, do so after fast config checks succeed so the
    # resolved manifest's SHA-256 participates in the working-copy key before lease acquisition.
    if plan["source_mode"] == "packages_url" and plan["needs_striim"]:
        plan = _resolve_plan(
            command,
            rest,
            base_env,
            caller_cwd,
            bundle,
            bundle_dir,
            platform,
            allow_download=True,
            **dl_kwargs,
        )
    deadline = time.monotonic() + lease_timeout(base_env)

    lease_obj = None
    for _attempt in range(_MAX_KEY_REACQUIRES):
        remaining = max(0.0, deadline - time.monotonic())
        lease_obj = WorkingCopyLease.acquire(
            plan["lease_file"],
            plan["work_dir"],
            timeout=remaining,
            command=[command, *plan["forwarded"]],
        )
        try:
            # Recheck ALL bound inputs under the lease before verification or dispatch.
            # allow_download=True only downloads when source_mode == "packages_url" and needs_striim.
            fresh = _resolve_plan(
                command,
                rest,
                base_env,
                caller_cwd,
                bundle,
                bundle_dir,
                platform,
                allow_download=True,
                **dl_kwargs,
            )
            if fresh["key"] != plan["key"]:
                lease_obj.release()
                lease_obj = None
                plan = fresh
                if time.monotonic() >= deadline:
                    raise LauncherError(
                        "working-copy inputs changed while waiting for the lease and the "
                        "lease timeout expired before the new working copy could be acquired"
                    )
                continue
            plan = fresh
            break
        except BaseException:
            if lease_obj is not None:
                lease_obj.release()
            raise
    else:
        raise LauncherError(
            "working-copy inputs changed repeatedly while acquiring the exclusive lease"
        )

    try:
        work_dir = plan["work_dir"]
        if not work_dir.exists() and not work_dir.is_symlink():
            extract_working_copy(bundle, work_dir)
        else:
            verify_working_copy(work_dir, bundle, allow_generated=True)
            revalidate_generated_outputs(work_dir, bundle)

        if exec_fn is not None:
            # Test seam: expose the direct clone module argv and prepared environment.
            bound = plan["bound"]
            if bound is not None and command in ("run", "list", "service", "ledger", "preflight"):
                bound.state_dir.mkdir(parents=True, exist_ok=True)
            direct_argv = [sys.executable, "-P", "-m", plan["target_module"], *plan["module_argv"]]
            res = exec_fn(sys.executable, direct_argv, plan["child_env"])
            lease_obj.release()
            return OK if res is None else int(res)

        fd = lease_obj.prepare_for_exec()
        plan["child_env"][LEASE_FD_ENV] = str(fd)
        bootstrap_argv = [
            sys.executable,
            "-P",
            "-m",
            "striim_test_launcher._child_bootstrap",
            "--",
            *plan["module_argv"],
        ]
        os.execve(sys.executable, bootstrap_argv, plan["child_env"])
    except BaseException:
        lease_obj.release()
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
