"""Child-side bootstrap executed inside the verified working copy under the lease.

Uses the clone's own ``livetest.paths`` and ``livetest.project`` loaders to bind
project case roots (primary and extra live roots), state dir, and effective settings
BEFORE importing engine modules that freeze paths at import time (such as
``livetest.plugin`` or ``livetest.preflight``), then hands off via ``runpy.run_module``.
"""
from __future__ import annotations

import json
import os
import runpy
import sys
from pathlib import Path

from striim_test_launcher.errors import CONFIG, LauncherError
from striim_test_launcher.project_binding import (
    BoundProject,
    check_write_locations,
    effective_teradata_opt_in,
)

BOOTSTRAP_ENV = "_STRIIM_TEST_LAUNCHER_BOOTSTRAP"


def _err(message: str) -> None:
    print(f"striim-test: error: {message}", file=sys.stderr)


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
    module_argv = list(spec["moduleArgv"])
    caller_cwd = Path(spec["cwd"]).resolve()
    protected_roots = [Path(p).resolve() for p in spec["protectedRoots"]]
    manifest_raw = spec.get("manifest")
    expected_teradata = spec.get("teradataOptIn")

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
            except Exception as exc:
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

            # Verify effective Teradata opt-in computed by clone matches what the launcher keyed on.
            clone_td = (live_paths.setting("SLT_TERADATA_JDBC", os.environ) or "").strip()
            launcher_td = effective_teradata_opt_in(os.environ, project_root)
            if expected_teradata is not None and clone_td != expected_teradata and launcher_td != expected_teradata:
                raise LauncherError(
                    f"SLT_TERADATA_JDBC changed during launch ({expected_teradata!r} -> {clone_td!r}); retry"
                )

            # Maintenance commands import livetest.plugin / preflight which freeze SLT_LIVE_CASES
            # at import time. Export the manifest's case roots (including extra live roots) BEFORE
            # those modules are imported.
            if command in ("service", "ledger", "preflight"):
                if "live" in proj.suites:
                    live_roots = [proj.suites["live"], *proj.extra_suites.get("live", ())]
                    os.environ["SLT_LIVE_CASES"] = os.pathsep.join(str(p) for p in live_roots)
                if "integration" in proj.suites:
                    os.environ["SLT_INT_CASES"] = str(proj.suites["integration"])
                expected_state.mkdir(parents=True, exist_ok=True)
                os.environ["SLT_STATE_DIR"] = str(expected_state)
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
