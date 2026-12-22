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
    check_no_symlink_layout,
    extract_working_copy,
    load_bundle,
    revalidate_generated_outputs,
    verify_working_copy,
)
from striim_test_launcher.maintenance import (
    check_no_symlink_ancestors,
    format_size,
    generation_file,
    inspect_cleanup_report,
    read_active_generation,
    repair_working_copy,
)
from striim_test_launcher.platform_paths import (
    check_python_version,
    check_supported_platform,
    project_key,
    user_data_root,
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
    DEPS_MANIFEST_ENV,
    MISSING_SOURCE_MESSAGE,
    NATIVE_ONLY_ENV,
    NO_SOURCE_SENTINEL_URL,
    PACKAGES_URL_ENV,
    check_shell_only_source_keys,
    effective_native_only,
    effective_striim_url,
    ensure_no_source_manifest,
    parse_native_only_flag,
    read_and_validate_manifest,
    resolve_striim_home,
)

_ALL_COMMANDS = (
    "list",
    "run",
    "doctor",
    "fetch",
    "service",
    "ledger",
    "preflight",
    "repair",
    "cleanup",
)
_HELP_FLAGS = frozenset({"-h", "--help"})
_MAX_KEY_REACQUIRES = 4

_TOP_HELP = """usage: striim-test [-h] [--version] {list,run,doctor,fetch,service,ledger,preflight,repair,cleanup} ...

Run the Striim testing framework from a verified per-project working copy.

commands:
  list                  offline: collect and print selected case IDs
  run                   run selected tiers and runners
  doctor                check .env, Striim and the services the selected cases require
  fetch                 download and verify a runnable example bundle
  service               start or stop live or integration services
  ledger                replay an unfinished ownership ledger
  preflight             run the live preflight / teardown driver
  repair                build a fresh working copy generation beside an altered one
  cleanup               inventory launcher data directory (report-only; deletes nothing)

options:
  -h, --help            show this help message and exit
  --version             show the installed framework version and exit

Start in your test repo, with its project manifest:
  striim-test doctor --targets gold-targets.yaml
  striim-test run --targets gold-targets.yaml

Every command but fetch, cleanup and repair --fetch needs --targets PATH, or GOLD_TARGETS set to it.
`striim-test COMMAND --help` explains one command.
"""

_TARGETS_HELP = "  --targets PATH        your project manifest (default: $GOLD_TARGETS)\n"
_TIER_SUITE_HELP = (
    "  --tier TIER           only this tier: live, integration, perf, or a tier a project runner\n"
    "                        declares (default: live and integration)\n"
    "  --suite SUITE         only the cases under this folder, relative to the project root, or the\n"
    "                        project runner of this name\n"
)

_SUB_HELP = {
    "service": (
        "usage: striim-test service {live,integration} [--targets PATH] {start,stop} NAME [NAME ...]\n\n"
        "Start or stop the services of one tier inside the verified working copy (the framework's\n"
        "`python -m livetest.cli` or `python -m inttest.cli`).\n\n"
        "live needs the Striim setting your runs use (STRIIM_URL, or SLT_STRIIM_DEPS_MANIFEST in the shell), to\n"
        "see whether another run is using the shared containers; integration does not.\n\n"
        "arguments:\n"
        "  NAME                  a service name such as postgres, or all; live also takes striim\n\n"
        "options:\n" + _TARGETS_HELP +
        "  --force               live stop only: stop even while other live runs use the stack\n"
    ),
    "ledger": (
        "usage: striim-test ledger replay [--targets PATH] LEDGER_FILE\n\n"
        "Repeat the clean-up recorded in an ownership ledger, inside the verified working copy (the\n"
        "framework's `python -m livetest.ownership replay`). `striim-test doctor --targets PATH`\n"
        "names leftover ledgers.\n\n"
        "options:\n" + _TARGETS_HELP
    ),
    "preflight": (
        "usage: striim-test preflight [--targets PATH] [--tests NAME ...] [--teardown] [--restart-app-nodes]\n\n"
        "Bring up what live tests need, or take it down, inside the verified working copy (the\n"
        "framework's `python -m livetest.preflight`).\n\n"
        "Needs the Striim setting your runs use (STRIIM_URL, or SLT_STRIIM_DEPS_MANIFEST in the shell), to\n"
        "see whether another run is using the shared containers.\n\n"
        "options:\n" + _TARGETS_HELP +
        "  --tests NAME ...      the live tests whose services to bring up or take down, by the `name:` in\n"
        "                        their test.yaml, not the id `striim-test list` prints; with no known name\n"
        "                        it does nothing and exits 0\n"
        "  --teardown            take them down instead; does nothing while SLT_KEEP_SERVICES=1 or\n"
        "                        SLT_KEEP_RESOURCES_ON_ERROR=1 (use `striim-test service live stop NAME`)\n"
        "  --restart-app-nodes   restart the shared Striim app nodes once; ignores --tests\n"
    ),
    "list": (
        "usage: striim-test list --targets PATH [--tier TIER] [--suite SUITE]\n\n"
        "Offline: collect and print selected case IDs.\n\n"
        "options:\n" + _TARGETS_HELP + _TIER_SUITE_HELP
    ),
    "run": (
        "usage: striim-test run [PATH] --targets PATH [--tier TIER] [--suite SUITE]\n"
        "                       [--case ID ...] [--parallel] [--keep-resources] [--dry-run]\n\n"
        "Run selected tiers and runners.\n\n"
        "arguments:\n"
        "  PATH                  only the cases under this case dir, test.yaml or folder of cases\n\n"
        "options:\n" + _TARGETS_HELP + _TIER_SUITE_HELP +
        "  --case ID ...         only these cases, by the id `striim-test list` prints\n"
        "  --parallel            run three tests at a time; not with the perf tier\n"
        "  --keep-resources      keep each test's app, tables and slots whatever the result\n"
        "  --dry-run             print what would run and deploy nothing\n"
    ),
    "doctor": (
        "usage: striim-test doctor --targets PATH [--case PATH ...] [--strict]\n\n"
        "Check .env, Striim and the services the selected cases require; one line per check.\n\n"
        "options:\n" + _TARGETS_HELP +
        "  --case PATH ...       a case dir, its test.yaml, or a folder of cases\n"
        "  --strict              fail, rather than warn, on anything that would skip a selected case\n"
    ),
    "fetch": (
        "usage: striim-test fetch --gcs-prefix gs://BUCKET/TOOL/RELEASE --destination DIR [--endpoint URL]\n\n"
        "Download and verify a runnable example bundle.\n\n"
        "options:\n"
        "  --gcs-prefix PREFIX   where the bundle is published; its publisher gives it\n"
        "  --destination DIR     an empty or missing folder to unpack the bundle into\n"
        "  --endpoint URL        a local storage emulator (anonymous credentials)\n"
    ),
    "repair": (
        "usage: striim-test repair [--targets PATH | --fetch]\n\n"
        "Build a fresh verified working copy generation beside the existing one without editing\n"
        "in place or touching project state.\n\n"
        "options:\n" + _TARGETS_HELP +
        "  --fetch               repair the working copy `striim-test fetch` uses\n"
    ),
    "cleanup": (
        "usage: striim-test cleanup [--dry-run]\n\n"
        "Report-only inventory of the launcher data directory: separates proven retired\n"
        "generations of the invoking release from entries to preserve or verify before removing\n"
        "(other releases, unrecognized directories, uncertain metadata, leased trees, and\n"
        "container-referenced or unknown Docker state). The copies the invoking release uses now are\n"
        "not listed, so an empty report does not mean the directory can be deleted. Never deletes or\n"
        "modifies files (--dry-run is accepted as a no-op alias).\n"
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


def _should_warn_no_source(command: str, forwarded: list[str]) -> bool:
    """True for commands that may reach Striim, so stderr prints guidance alongside the
    clone's own refusal. Purely advisory; enforcement comes from the bound clone settings."""
    if command == "doctor":
        return True
    if command == "run":
        if "--dry-run" in forwarded:
            return False
        tier, _ = _extract_option(forwarded, "tier", remove=False)
        if tier in ("integration", "perf"):
            return False
        return True
    return False


def _resolve_plan(
    command: str,
    rest: list[str],
    base_env: dict[str, str],
    caller_cwd: Path,
    bundle,
    bundle_dir: Path,
    platform: str | None,
):
    """Resolve manifest, Striim source (single read of each input), working-copy key, target
    module/argv, and validate inputs. Hands the clone only plain settings it already honours."""
    repair_fetch = False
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
    elif command == "repair":
        raw_targets, extra_args = _extract_option(rest, "targets", remove=True)
        if "--fetch" in extra_args:
            repair_fetch = True
            extra_args = [a for a in extra_args if a != "--fetch"]
        if extra_args:
            raise LauncherError(
                f"repair accepts only --targets PATH or --fetch; unexpected argument(s): {' '.join(extra_args)}"
            )
        if repair_fetch and raw_targets is not None:
            raise LauncherError("repair cannot combine --fetch with --targets")
        if repair_fetch:
            bound = None
            forwarded = ["--fetch"]
            key_dir = "_fetch"
            teradata_opt_in = ""
        else:
            bound = bind_project(raw_targets, base_env, caller_cwd)
            forwarded = []
            key_dir = bound.root
            teradata_opt_in = effective_teradata_opt_in(base_env, bound.root, caller_cwd)
    else:
        bound = None
        forwarded = list(rest)
        key_dir = "_fetch"
        teradata_opt_in = ""

    resolved_striim_home = resolve_striim_home(base_env, caller_cwd)

    striim_url = ""
    striim_url_origin = ""
    validated_manifest = None
    is_fetch_key = command == "fetch" or repair_fetch
    source_mode = "fetch" if is_fetch_key else "none"

    if not is_fetch_key:
        # Refuse SLT_STRIIM_DEPS_MANIFEST in dotenv files and unsupported SLT_STRIIM_PACKAGES_URL.
        check_shell_only_source_keys(
            base_env, bound.root if bound is not None else None, caller_cwd
        )
        striim_url, striim_url_origin = effective_striim_url(
            base_env, bound.root if bound is not None else None, caller_cwd
        )
        native_only_on = parse_native_only_flag(
            effective_native_only(
                base_env, bound.root if bound is not None else None, caller_cwd
            )
        )
        manifest_raw = (base_env.get(DEPS_MANIFEST_ENV) or "").strip()

        if striim_url and manifest_raw:
            raise LauncherError(
                f"contradictory Striim settings: set either STRIIM_URL (native mode) or "
                f"{DEPS_MANIFEST_ENV} (Docker mode), not both"
            )
        if manifest_raw and native_only_on:
            raise LauncherError(
                f"contradictory Striim settings: {NATIVE_ONLY_ENV}=1 requires STRIIM_URL, "
                f"but Docker mode was selected via {DEPS_MANIFEST_ENV}; unset {NATIVE_ONLY_ENV} "
                f"or set STRIIM_URL"
            )
        if striim_url:
            source_mode = "native"
        elif manifest_raw:
            source_mode = "docker"
            validated_manifest = read_and_validate_manifest(
                resolve_against(manifest_raw, caller_cwd),
                bundle,
                teradata_opt_in=teradata_opt_in,
            )
        else:
            source_mode = "none"

    if is_fetch_key:
        installer_digest = effective_installer_digest({}, caller_cwd, None)
    elif validated_manifest is not None:
        installer_digest = effective_installer_digest(
            base_env,
            caller_cwd,
            bound.root if bound is not None else None,
            teradata_opt_in=teradata_opt_in,
            resolved_manifest=validated_manifest.path,
            manifest_sha256=validated_manifest.sha256,
        )
    else:
        installer_digest = effective_installer_digest(
            {k: v for k, v in base_env.items() if k != DEPS_MANIFEST_ENV},
            caller_cwd,
            bound.root if bound is not None else None,
            teradata_opt_in=teradata_opt_in,
        )

    key = project_key(key_dir, bundle.release_digest, installer_digest)
    rel_dir, _base_work_dir, lease_file = working_copy_paths(
        bundle.version,
        bundle.release_digest,
        key,
        base_env,
        platform=platform,
    )
    if command == "repair":
        check_no_symlink_ancestors(rel_dir)
        gen_path = generation_file(rel_dir, key)
        if gen_path.is_symlink():
            raise LauncherError(
                f"generation pointer {gen_path} must not be a symlink; remove the symlink"
            )
        try:
            _, work_dir = read_active_generation(rel_dir, key)
        except LauncherError:
            work_dir = _base_work_dir
        return {
            "bound": bound,
            "forwarded": forwarded,
            "key": key,
            "lease_file": lease_file,
            "rel_dir": rel_dir,
            "repair_label": "_fetch" if repair_fetch else str(bound.root),
            "work_dir": work_dir,
        }

    check_no_symlink_ancestors(rel_dir)
    _, work_dir = read_active_generation(rel_dir, key)
    check_no_symlink_layout(work_dir)
    data_root = user_data_root(base_env, platform=platform)
    protected_roots = [data_root, work_dir, rel_dir, package_root(), bundle_dir]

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

    if source_mode == "none" and target_module in ("livetest.cli", "livetest.preflight"):
        # These start and remove the shared containers. The framework looks up who is using them by
        # the Striim address, and without a source there is only a placeholder address: it would find
        # nobody and could remove what a running test uses.
        if module_argv[:1] != ["ggtrail"]:
            raise LauncherError(
                f"{command} needs the Striim setting your runs use, to see whether another run is "
                f"using the shared containers: set STRIIM_URL (native mode) or export "
                f"{DEPS_MANIFEST_ENV} in the shell (Docker mode)"
            )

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
    child_env.pop(PACKAGES_URL_ENV, None)

    if resolved_striim_home is not None:
        child_env["STRIIM_HOME"] = resolved_striim_home

    if source_mode == "native":
        child_env["STRIIM_URL"] = striim_url
        child_env[NATIVE_ONLY_ENV] = "1"
        child_env.pop(DEPS_MANIFEST_ENV, None)
    elif source_mode == "docker" and validated_manifest is not None:
        child_env.pop("STRIIM_URL", None)
        child_env[NATIVE_ONLY_ENV] = "0"
        child_env[DEPS_MANIFEST_ENV] = str(validated_manifest.path)
    elif source_mode == "none":
        no_source_manifest = ensure_no_source_manifest(rel_dir.parent)
        child_env["STRIIM_URL"] = NO_SOURCE_SENTINEL_URL
        child_env[NATIVE_ONLY_ENV] = "1"
        child_env[DEPS_MANIFEST_ENV] = str(no_source_manifest)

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
        "expectedManifestPath": str(validated_manifest.path) if validated_manifest is not None else None,
        "expectedManifestSha256": validated_manifest.sha256 if validated_manifest is not None else None,
        "expectedStriimUrl": striim_url,
        "expectedStriimUrlOrigin": striim_url_origin,
        "manifest": str(bound.manifest) if bound is not None else None,
        "module": target_module,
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
        "source_mode": source_mode,
        "target_module": target_module,
        "teradata_opt_in": teradata_opt_in,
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
) -> int:
    """Validate inputs, bind Striim source into plain clone settings, acquire working-copy lease,
    recheck under lease, extract/verify/revalidate, and launch the target module."""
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

    if command == "cleanup":
        for tok in rest:
            if tok != "--dry-run":
                raise LauncherError(
                    f"cleanup accepts only --dry-run (report-only alias); unexpected argument: {tok!r}"
                )
        report = inspect_cleanup_report(bundle, base_env, platform=platform)
        retired = [e for e in report.entries if e.category == "retired"]
        preserve = [e for e in report.entries if e.category != "retired"]
        print(f"Launcher data directory: {report.data_root}")
        print(f"Invoking release: {report.current_release}")
        print("Inventory of launcher data directory (report-only; nothing deleted or modified):")
        if not report.entries:
            print("  (nothing to list)")
        print(
            "Not listed: the working copies this release uses now, and anything in the data directory "
            "that is not a release. An empty list does not mean the data directory can be deleted."
        )
        if retired:
            print()
            print(
                "Proven retired generations of invoking release "
                "(free lease, no Docker reference; eligible for manual removal after rechecking):"
            )
            for item in retired:
                sz = format_size(item.size_bytes, partial=item.size_partial)
                print(
                    f"  {item.path} | {item.kind} | size: {sz} | "
                    f"lease: {item.lease_status} | docker: {item.docker_status}"
                )
        if preserve:
            print()
            print(
                "Preserve / verify before removing "
                "(other releases, unrecognized paths, staging dirs, uncertain metadata, "
                "held leases, or referenced/unknown Docker state):"
            )
            for item in preserve:
                sz = format_size(item.size_bytes, partial=item.size_partial)
                print(
                    f"  {item.path} | {item.kind} | size: {sz} | "
                    f"lease: {item.lease_status} | docker: {item.docker_status}"
                )
        print()
        print("cleanup is report-only in this release; nothing was deleted or modified.")
        if report.docker_error is not None:
            print(
                f"Docker container references could not be determined ({report.docker_error}); "
                "check `docker ps -a` and `docker inspect` before removing any directory by hand."
            )
        print(
            "Before removing any directory by hand, check that no striim-test command runs from it, "
            "no virtual environment still has that framework version, nothing in it is yours, and no "
            "container, running or stopped, refers to it. Do not remove a container to get there "
            "unless you know nobody uses it: services are shared, and one that an older version "
            "started may serve runs of a newer one. When in doubt, keep the directory."
        )
        if retired:
            print(
                "After rechecking, a proven retired generation from the first section above can "
                "be removed with:"
            )
            print("  rm -rf '<path>'")
        return OK

    # Fast early validation before potentially waiting on a busy lease.
    plan = _resolve_plan(command, rest, base_env, caller_cwd, bundle, bundle_dir, platform)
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
            fresh = _resolve_plan(
                command,
                rest,
                base_env,
                caller_cwd,
                bundle,
                bundle_dir,
                platform,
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

    if command == "repair":
        try:
            res = repair_working_copy(
                plan["rel_dir"],
                plan["key"],
                bundle,
                plan["repair_label"],
            )
            print(f"repaired working copy for {res.target_label}")
            print(f"  previous: {res.previous_path} ({res.previous_status})")
            print(f"  active:   {res.active_path} (generation {res.generation})")
            if res.previous_path != res.active_path and (
                res.previous_path.exists() or res.previous_path.is_symlink()
            ):
                print(
                    "  note:     previous copy kept intact; run `striim-test cleanup` "
                    "to inspect old generations"
                )
            return OK
        finally:
            lease_obj.release()

    try:
        work_dir = plan["work_dir"]
        if not work_dir.exists() and not work_dir.is_symlink():
            extract_working_copy(bundle, work_dir)
        else:
            try:
                verify_working_copy(work_dir, bundle, allow_generated=True)
            except LauncherError as exc:
                if command == "fetch" and "striim-test repair" in exc.message:
                    raise LauncherError(
                        exc.message.replace("striim-test repair", "striim-test repair --fetch"),
                        code=exc.code,
                    ) from exc
                raise
            revalidate_generated_outputs(
                work_dir, bundle, teradata_opt_in=plan["teradata_opt_in"]
            )

        if plan["source_mode"] == "none" and _should_warn_no_source(command, plan["forwarded"]):
            print(f"striim-test: {MISSING_SOURCE_MESSAGE}", file=sys.stderr, flush=True)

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
