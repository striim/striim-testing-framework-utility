"""Child-side bootstrap executed inside the verified working copy under the lease.

Uses the clone's own ``livetest.paths`` and ``livetest.project`` loaders to bind
project case roots (primary and extra live roots), state dir, and effective settings
BEFORE importing engine modules that freeze paths at import time (such as
``livetest.plugin`` or ``livetest.preflight``), then hands off via ``runpy.run_module``.
"""
from __future__ import annotations

import hashlib
import json
import os
import runpy
import sys
from pathlib import Path

from striim_test_launcher.errors import CONFIG, LauncherError
from striim_test_launcher.project_binding import BoundProject, check_write_locations
from striim_test_launcher.striim_source import (
    DEPS_MANIFEST_ENV,
    NATIVE_ONLY_ENV,
    NO_SOURCE_SENTINEL_URL,
    PACKAGES_URL_ENV,
)

BOOTSTRAP_ENV = "_STRIIM_TEST_LAUNCHER_BOOTSTRAP"


def _err(message: str) -> None:
    print(f"striim-test: error: {message}", file=sys.stderr)


def _norm_teradata(value: str | None) -> str:
    raw = (value or "").strip()
    return "0" if raw in ("", "0") else raw


def _ensure_empty_fallback_dir(path: Path) -> Path:
    """Ensure ``path`` is a real, empty directory without ever deleting existing contents."""
    if path.is_symlink():
        raise LauncherError(f"fallback case directory {path} is a symlink; refusing to use it")
    if path.exists():
        if not path.is_dir():
            raise LauncherError(f"fallback case directory {path} is not a directory")
        try:
            with os.scandir(path) as it:
                has_entries = next(it, None) is not None
        except OSError as exc:
            raise LauncherError(f"cannot inspect fallback case directory {path}: {exc}") from exc
        if has_entries:
            raise LauncherError(
                f"fallback case directory {path} is not empty; remove its contents or declare "
                "the suite in the project manifest"
            )
        return path
    try:
        path.mkdir(parents=True, exist_ok=False)
    except OSError as exc:
        raise LauncherError(f"cannot create fallback case directory {path}: {exc}") from exc
    return path


def main() -> int:
    raw = os.environ.pop(BOOTSTRAP_ENV, "")
    if not raw:
        _err(f"{BOOTSTRAP_ENV} is not set")
        return CONFIG
    try:
        spec = json.loads(raw)
    except ValueError as exc:
        _err(f"invalid launcher bootstrap spec: {exc}")
        return CONFIG

    command = spec["command"]
    target_module = spec["module"]
    # Command arguments travel via normal argv after "--", never serialized into BOOTSTRAP_ENV.
    if len(sys.argv) >= 2 and sys.argv[1] == "--":
        module_argv = list(sys.argv[2:])
    else:
        module_argv = list(sys.argv[1:])
    caller_cwd = Path(spec["cwd"]).resolve()
    protected_roots = [Path(p).resolve() for p in spec["protectedRoots"]]
    manifest_raw = spec.get("manifest")
    expected_teradata = spec.get("teradataOptIn")
    expected_striim_url = spec.get("expectedStriimUrl")
    expected_striim_url_origin = spec.get("expectedStriimUrlOrigin")
    expected_manifest_path = spec.get("expectedManifestPath")
    expected_manifest_sha256 = spec.get("expectedManifestSha256")
    source_mode = spec.get("sourceMode")

    # Never allow SLT_STRIIM_PACKAGES_URL to reach any child module.
    os.environ.pop(PACKAGES_URL_ENV, None)

    try:
        if manifest_raw:
            manifest_path = Path(manifest_raw).resolve()
            project_root = manifest_path.parent.resolve()
            os.environ["SLT_PROJECT_ROOT"] = str(project_root)
            os.environ["GOLD_TARGETS"] = str(manifest_path)

            # Use the clone's own loader (livetest.project does not import livetest.plugin).
            from livetest import paths as live_paths
            from livetest import project as live_project

            try:
                proj = live_project.load_project(manifest_path)
            except (live_paths.PathConfigError, live_project.ProjectError, live_project.LayoutError) as exc:
                raise LauncherError(str(exc)) from exc
            if proj is None or proj.state_dir is None:
                raise LauncherError(
                    f"project manifest {manifest_path} must declare `stateDir: .state`"
                )
            expected_state = (project_root / ".state").resolve()
            if proj.state_dir.resolve() != expected_state:
                raise LauncherError(
                    f"project manifest {manifest_path} resolved stateDir to {proj.state_dir}, "
                    f"expected {expected_state}"
                )

            bound = BoundProject(manifest=manifest_path, root=project_root, state_dir=expected_state)
            check_write_locations(
                os.environ,
                caller_cwd,
                bound,
                protected_roots,
                check_state_children=True,
            )

            # Verify effective Teradata opt-in computed by clone matches what the launcher keyed on,
            # then pin the agreed value in os.environ (disabled as "0") so handoff cannot cross keys.
            try:
                clone_td = (live_paths.setting("SLT_TERADATA_JDBC", os.environ) or "").strip()
            except (live_paths.PathConfigError, live_project.ProjectError, live_project.LayoutError) as exc:
                raise LauncherError(str(exc)) from exc
            norm_clone_td = _norm_teradata(clone_td)
            if expected_teradata is not None and norm_clone_td != _norm_teradata(expected_teradata):
                raise LauncherError(
                    f"SLT_TERADATA_JDBC mismatch between launcher ({expected_teradata!r}) and "
                    f"clone ({clone_td!r}); retry"
                )
            os.environ["SLT_TERADATA_JDBC"] = norm_clone_td

            # Verify exact Striim source binding against project/clone dotenv before handoff.
            # Probe dotenv without the launcher's injected STRIIM_URL so edits made between
            # launch planning and exec are caught cleanly with exit 2.
            probe_env = dict(os.environ)
            if source_mode == "none" or (source_mode == "native" and expected_striim_url_origin == "dotenv"):
                probe_env.pop("STRIIM_URL", None)
            try:
                dotenv_url = (live_paths._lookup("STRIIM_URL", probe_env)[0] or "").strip()
            except (live_paths.PathConfigError, live_project.ProjectError, live_project.LayoutError) as exc:
                raise LauncherError(str(exc)) from exc

            if source_mode == "native":
                if expected_striim_url_origin == "dotenv" and dotenv_url != (expected_striim_url or ""):
                    raise LauncherError(
                        "STRIIM_URL changed between launcher and clone handoff; retry"
                    )
                os.environ["STRIIM_URL"] = expected_striim_url or dotenv_url
                os.environ[NATIVE_ONLY_ENV] = "1"
                os.environ.pop(DEPS_MANIFEST_ENV, None)
            elif source_mode == "docker":
                if dotenv_url:
                    raise LauncherError(
                        "STRIIM_URL appeared after Docker mode was bound; retry"
                    )
                if not expected_manifest_path or not expected_manifest_sha256:
                    raise LauncherError("Docker mode missing bound manifest digest")
                mpath = Path(expected_manifest_path)
                try:
                    actual_sha = hashlib.sha256(mpath.read_bytes()).hexdigest()
                except OSError as exc:
                    raise LauncherError(
                        f"bound {DEPS_MANIFEST_ENV} {mpath} is no longer readable: {exc}; retry"
                    ) from exc
                if actual_sha != expected_manifest_sha256:
                    raise LauncherError(
                        f"{DEPS_MANIFEST_ENV} {mpath} bytes changed after launch binding; retry"
                    )
                os.environ[DEPS_MANIFEST_ENV] = str(mpath)
                os.environ[NATIVE_ONLY_ENV] = "0"
                os.environ.pop("STRIIM_URL", None)
            elif source_mode == "none":
                if dotenv_url:
                    raise LauncherError(
                        "STRIIM_URL appeared after no-source mode was bound; retry"
                    )
                os.environ["STRIIM_URL"] = NO_SOURCE_SENTINEL_URL
                os.environ[NATIVE_ONLY_ENV] = "1"

            # Maintenance commands import livetest.plugin / preflight which freeze SLT_LIVE_CASES
            # at import time. Export the manifest's case roots (including extra live roots) BEFORE
            # those modules are imported. For projects declaring no suite and no effective shell or
            # .env root, point at a verified real empty dir under .state so livetest.plugin never
            # falls back to bundled regressions while service-only actions still work.
            if command in ("service", "ledger", "preflight"):
                expected_state.mkdir(parents=True, exist_ok=True)
                os.environ["SLT_STATE_DIR"] = str(expected_state)
                if "live" in proj.suites:
                    live_roots = [proj.suites["live"], *proj.extra_suites.get("live", ())]
                    os.environ["SLT_LIVE_CASES"] = os.pathsep.join(str(p) for p in live_roots)
                else:
                    try:
                        eff_live = live_paths._lookup("SLT_LIVE_CASES", os.environ)[0]
                    except (live_paths.PathConfigError, live_project.ProjectError, live_project.LayoutError) as exc:
                        raise LauncherError(str(exc)) from exc
                    if not eff_live:
                        os.environ["SLT_LIVE_CASES"] = str(
                            _ensure_empty_fallback_dir(expected_state / ".empty-live-cases")
                        )
                if "integration" in proj.suites:
                    os.environ["SLT_INT_CASES"] = str(proj.suites["integration"])
                else:
                    try:
                        eff_int = live_paths._lookup("SLT_INT_CASES", os.environ)[0]
                    except (live_paths.PathConfigError, live_project.ProjectError, live_project.LayoutError) as exc:
                        raise LauncherError(str(exc)) from exc
                    if not eff_int:
                        os.environ["SLT_INT_CASES"] = str(
                            _ensure_empty_fallback_dir(expected_state / ".empty-int-cases")
                        )
            elif command in ("run", "list"):
                # Bind state for run and list so C2 project runners inherit target's .state
                # (not a caller's stale SLT_STATE_DIR), while keeping doctor read-only on first run.
                expected_state.mkdir(parents=True, exist_ok=True)
                os.environ["SLT_STATE_DIR"] = str(expected_state)
        else:
            # Non-project command (fetch): still check SLT_LOCK_DIR against protected roots.
            check_write_locations(
                os.environ,
                caller_cwd,
                None,
                protected_roots,
                check_state_children=False,
            )
    except LauncherError as exc:
        _err(exc.message)
        return exc.code

    # Hand off to the clone's own module as `python -m <target_module> ...`.
    sys.argv = [target_module, *module_argv]
    try:
        runpy.run_module(target_module, run_name="__main__", alter_sys=True)
        return 0
    except SystemExit as exc:
        code = exc.code
        if code is None:
            return 0
        if isinstance(code, int):
            return code
        print(code, file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
