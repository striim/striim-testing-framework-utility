"""Phase 3 hermetic tests: side-by-side upgrades, repair, cleanup, macOS layout, CI, and docs.

macOS path layout logic is unit-tested on Linux here; the real macOS leg is not run (no test Mac).
"""
from __future__ import annotations

import gzip
import hashlib
import importlib.util
import io
import json
import os
import re
import shutil
import stat
import subprocess
import sys
import sysconfig
import tarfile
import time
import venv
from pathlib import Path

import pytest
import yaml

REPO = Path(__file__).resolve().parents[1]
LAUNCHER_DIR = REPO / "launcher"
if str(LAUNCHER_DIR) not in sys.path:
    sys.path.insert(0, str(LAUNCHER_DIR))

from striim_test_launcher import cli, errors, inventory, lease, platform_paths  # noqa: E402

_spec = importlib.util.spec_from_file_location("release", REPO / "tools" / "release.py")
release = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(release)


# --- helpers --------------------------------------------------------------------------------

def _minimal_framework_files(version: str = "0.3.2") -> dict[str, tuple[bytes, bool]]:
    return {
        "LICENSE": (b"Elastic-2.0\n", False),
        "scripts/cli/striim_test/__init__.py": (f'__version__ = "{version}"\n'.encode("utf-8"), False),
        "scripts/live/livetest/__init__.py": (f'__version__ = "{version}"\n'.encode("utf-8"), False),
        "scripts/live/livetest/plugin.py": (f"# marker {version}\n".encode("utf-8"), False),
        "scripts/live/services/striim/download-dependencies.sh": (b"#!/bin/sh\nexit 2\n", True),
        "scripts/live/services/striim/images/striim/deps/.gitignore": (b"*\n", False),
        "scripts/live/services/striim/images/striim/deps/extra-lib/README.md": (b"extra\n", False),
        "scripts/live/services/striim/images/striim/files/entrypoint.sh": (b"#!/bin/sh\n", True),
        "scripts/integration/inttest/__init__.py": (f'__version__ = "{version}"\n'.encode("utf-8"), False),
        "scripts/integration/java/pom.xml": (b"<project/>\n", False),
    }


def _make_bundle(
    data_dir: Path,
    files: dict[str, tuple[bytes, bool]] | None = None,
    *,
    version: str = "0.3.2",
    git_sha: str = "a" * 40,
) -> Path:
    data_dir.mkdir(parents=True, exist_ok=True)
    files = _minimal_framework_files(version) if files is None else files
    tar_buf = io.BytesIO()
    with gzip.GzipFile(filename="", mode="wb", fileobj=tar_buf, mtime=0) as gz:
        with tarfile.open(fileobj=gz, mode="w", format=tarfile.PAX_FORMAT) as tf:
            for rel in sorted(files):
                raw, exe = files[rel]
                info = tarfile.TarInfo(name=rel)
                info.size = len(raw)
                info.mode = 0o755 if exe else 0o644
                info.mtime = 0
                info.type = tarfile.REGTYPE
                tf.addfile(info, io.BytesIO(raw))
    payload_bytes = tar_buf.getvalue()
    payload_sha = hashlib.sha256(payload_bytes).hexdigest()

    entries = [
        {
            "executable": files[rel][1],
            "path": rel,
            "sha256": hashlib.sha256(files[rel][0]).hexdigest(),
            "type": "file",
        }
        for rel in sorted(files)
    ]
    inv_bytes = (
        json.dumps(
            {"entries": entries, "gitSha": git_sha, "schemaVersion": 1, "version": version},
            indent=2,
            sort_keys=True,
        )
        + "\n"
    ).encode("utf-8")
    inv_sha = hashlib.sha256(inv_bytes).hexdigest()
    rel_digest = inventory.compute_release_digest(version, git_sha, payload_sha, inv_sha)
    rel_bytes = (
        json.dumps(
            {
                "builtFrom": "release",
                "gitSha": git_sha,
                "inventorySha256": inv_sha,
                "payloadSha256": payload_sha,
                "releaseDigest": rel_digest,
                "schemaVersion": 1,
                "version": version,
            },
            indent=2,
            sort_keys=True,
        )
        + "\n"
    ).encode("utf-8")
    (data_dir / "payload.tar.gz").write_bytes(payload_bytes)
    (data_dir / "inventory.json").write_bytes(inv_bytes)
    (data_dir / "release.json").write_bytes(rel_bytes)
    return data_dir


def _make_project(proj_dir: Path, *, dotenv: str = "") -> Path:
    proj_dir.mkdir(parents=True, exist_ok=True)
    (proj_dir / "tests" / "live").mkdir(parents=True, exist_ok=True)
    manifest = proj_dir / "gold-targets.yaml"
    manifest.write_text(
        "schemaVersion: 1\ntargets: []\nsuites:\n  live: tests/live\nstateDir: .state\n",
        encoding="utf-8",
    )
    if dotenv:
        (proj_dir / ".env").write_text(dotenv, encoding="utf-8")
    return manifest


def _make_docker_stub(
    bin_dir: Path,
    *,
    containers: list[dict] | None = None,
    ps_rc: int = 0,
    ps_stderr: str = "",
    inspect_rc: int = 0,
    inspect_stderr: str = "",
    inspect_raw_stdout: str | None = None,
    sleep_seconds: float = 0.0,
) -> Path:
    """Create a real executable ``docker`` stub script in ``bin_dir``."""
    bin_dir.mkdir(parents=True, exist_ok=True)
    cfg = bin_dir / "docker_stub_config.json"
    cfg.write_text(
        json.dumps(
            {
                "containers": containers or [],
                "ps_rc": ps_rc,
                "ps_stderr": ps_stderr,
                "inspect_rc": inspect_rc,
                "inspect_stderr": inspect_stderr,
                "inspect_raw_stdout": inspect_raw_stdout,
                "sleep_seconds": sleep_seconds,
            }
        ),
        encoding="utf-8",
    )
    stub = bin_dir / "docker"
    stub.write_text(
        f"#!{sys.executable}\n"
        "import json, sys, time\n"
        f"cfg = json.loads(open({str(cfg)!r}, encoding='utf-8').read())\n"
        "if cfg['sleep_seconds'] > 0:\n"
        "    time.sleep(cfg['sleep_seconds'])\n"
        "args = sys.argv[1:]\n"
        "if args and args[0] == 'ps':\n"
        "    if cfg['ps_rc'] != 0:\n"
        "        sys.stderr.write(cfg['ps_stderr'] or 'cannot connect to daemon\\n')\n"
        "        sys.exit(cfg['ps_rc'])\n"
        "    include_all = any(\n"
        "        a == '--all' or (a.startswith('-') and not a.startswith('--') and 'a' in a[1:])\n"
        "        for a in args[1:]\n"
        "    )\n"
        "    for c in cfg['containers']:\n"
        "        running = bool((c.get('State') or {}).get('Running', True))\n"
        "        if include_all or running:\n"
        "            print(c['Id'])\n"
        "    sys.exit(0)\n"
        "if args and args[0] == 'inspect':\n"
        "    if cfg['inspect_rc'] != 0:\n"
        "        sys.stderr.write(cfg['inspect_stderr'] or 'inspect failed\\n')\n"
        "        sys.exit(cfg['inspect_rc'])\n"
        "    if cfg['inspect_raw_stdout'] is not None:\n"
        "        sys.stdout.write(cfg['inspect_raw_stdout'])\n"
        "        sys.exit(0)\n"
        "    by_id = {c['Id']: c for c in cfg['containers']}\n"
        "    req = [a for a in args[1:] if not a.startswith('-') and a != 'container']\n"
        "    out = [by_id[i] for i in req if i in by_id]\n"
        "    sys.stdout.write(json.dumps(out))\n"
        "    sys.exit(0)\n"
        "sys.stderr.write(f'unexpected docker args: {args!r}\\n')\n"
        "sys.exit(2)\n",
        encoding="utf-8",
    )
    stub.chmod(0o755)
    return stub


def _clean_sub_env(extra: dict[str, str] | None = None) -> dict[str, str]:
    env = {
        k: v
        for k, v in os.environ.items()
        if not k.startswith(("SLT_", "INT_", "STRIIM_", "GOLD_", "PYTEST_"))
        and k not in ("PYTHONPATH", "PYTHONHOME", "VIRTUAL_ENV")
    }
    env["PYTHONNOUSERSITE"] = "1"
    env["PYTHONDONTWRITEBYTECODE"] = "1"
    env["DOCKER_HOST"] = "unix:///nonexistent"
    if extra:
        env.update(extra)
    return env


def _install_wheel_offline_venv(wheel_path: Path, venv_dir: Path) -> Path:
    venv.create(venv_dir, with_pip=True, symlinks=True)
    py = venv_dir / "bin" / "python"
    site_dest = Path(
        subprocess.check_output(
            [str(py), "-c", "import sysconfig; print(sysconfig.get_path('purelib'))"],
            text=True,
            timeout=30,
        ).strip()
    )
    site_src = Path(sysconfig.get_path("purelib"))
    skip_prefixes = (
        "striim_testing_framework_utility",
        "__editable__",
        "_editable",
        "livetest",
        "inttest",
        "striim_test",
        "pip",
        "setuptools",
        "wheel",
        "_distutils_hack",
        "distutils-precedence.pth",
        "pkg_resources",
    )
    for entry in sorted(site_src.iterdir()):
        low = entry.name.lower()
        if any(low.startswith(p) for p in skip_prefixes):
            continue
        if low.endswith(".pth") and "striim" in low:
            continue
        target = site_dest / entry.name
        if not target.exists() and not target.is_symlink():
            target.symlink_to(entry)
    install = subprocess.run(
        [
            str(py),
            "-m",
            "pip",
            "install",
            "--no-deps",
            "--no-index",
            "--no-build-isolation",
            "--disable-pip-version-check",
            "-q",
            str(wheel_path),
        ],
        env=_clean_sub_env(),
        capture_output=True,
        text=True,
        timeout=60,
    )
    assert install.returncode == 0, install.stdout + install.stderr
    return venv_dir / "bin" / "striim-test"


def _hold_lease_in_child(lock_path: Path, work_dir: Path, tmp_path: Path):
    """Spawn a subprocess holding WorkingCopyLease until release_marker is created."""
    ready = tmp_path / f"ready-{lock_path.stem}-{time.time_ns()}"
    release_flag = tmp_path / f"release-{lock_path.stem}-{time.time_ns()}"
    script = (
        f"import sys, time\n"
        f"from pathlib import Path\n"
        f"sys.path.insert(0, {str(LAUNCHER_DIR)!r})\n"
        f"from striim_test_launcher.lease import WorkingCopyLease\n"
        f"l = WorkingCopyLease.acquire(Path({str(lock_path)!r}), Path({str(work_dir)!r}), timeout=2.0, command=['run'])\n"
        f"Path({str(ready)!r}).write_text('locked')\n"
        f"deadline = time.monotonic() + 15.0\n"
        f"while not Path({str(release_flag)!r}).exists() and time.monotonic() < deadline:\n"
        f"    time.sleep(0.03)\n"
        f"l.release()\n"
    )
    proc = subprocess.Popen(
        [sys.executable, "-c", script],
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
    )
    deadline = time.monotonic() + 5.0
    while not ready.exists() and time.monotonic() < deadline:
        assert proc.poll() is None, proc.stderr.read()
        time.sleep(0.02)
    assert ready.exists(), "lease holder child did not acquire lease in time"
    return proc, release_flag


def _stop_lease_child(proc, release_flag: Path) -> None:
    release_flag.write_text("go")
    try:
        proc.wait(timeout=5)
    except subprocess.TimeoutExpired:
        proc.kill()
        proc.wait(timeout=5)


# --- 1. Side-by-side versions & upgrade/uninstall -------------------------------------------

def test_side_by_side_versions_coexist_without_pruning_old_release(tmp_path):
    b1_dir = _make_bundle(tmp_path / "b1", version="0.3.2", git_sha="1" * 40)
    b2_dir = _make_bundle(tmp_path / "b2", version="0.3.3", git_sha="2" * 40)
    proj = tmp_path / "my-proj"
    manifest = _make_project(proj)
    xdg = tmp_path / "xdg"
    env = {"XDG_DATA_HOME": str(xdg), "HOME": str(tmp_path)}

    homes: list[Path] = []
    for bundle_dir in (b1_dir, b2_dir):
        rc = cli.launch(
            ["list", "--targets", str(manifest)],
            env=env,
            cwd=proj,
            data_dir=bundle_dir,
            exec_fn=lambda exe, argv, cenv: (homes.append(Path(cenv["SLT_FRAMEWORK_HOME"])), 0)[1],
            platform="linux",
        )
        assert rc == 0

    assert len(homes) == 2
    assert homes[0] != homes[1]
    assert homes[0].parent.parent.name.startswith("0.3.2+")
    assert homes[1].parent.parent.name.startswith("0.3.3+")
    # Both versions remain intact side by side; launching v2 never touches v1.
    assert (homes[0] / "scripts/live/livetest/plugin.py").read_text() == "# marker 0.3.2\n"
    assert (homes[1] / "scripts/live/livetest/plugin.py").read_text() == "# marker 0.3.3\n"
    inventory.verify_working_copy(homes[0], inventory.load_bundle(b1_dir))
    inventory.verify_working_copy(homes[1], inventory.load_bundle(b2_dir))


@pytest.mark.git_checkout
def test_pip_uninstall_never_removes_user_data_working_copies(tmp_path):
    out_dir = tmp_path / "dist"
    wheel = release.build_wheel(REPO, ref="HEAD", out_dir=out_dir, python=sys.executable)
    venv_dir = tmp_path / "venv"
    script = _install_wheel_offline_venv(wheel, venv_dir)
    consumer = tmp_path / "consumer"
    shutil.copytree(REPO / "templates" / "consumer-repo", consumer)
    xdg = tmp_path / "xdg"
    env = _clean_sub_env({"XDG_DATA_HOME": str(xdg), "SLT_LOCK_DIR": str(tmp_path / "locks")})

    r = subprocess.run(
        [str(script), "list", "--targets", "gold-targets.yaml"],
        cwd=consumer,
        env=env,
        capture_output=True,
        text=True,
        timeout=60,
    )
    assert r.returncode == 0, r.stderr
    work_dirs = list((xdg / "striim-test").glob("*/work/*"))
    assert len(work_dirs) == 1
    plugin_before = (work_dirs[0] / "scripts/live/livetest/plugin.py").read_bytes()

    uninst = subprocess.run(
        [str(venv_dir / "bin" / "python"), "-m", "pip", "uninstall", "-y", "striim-testing-framework-utility"],
        env=env,
        capture_output=True,
        text=True,
        timeout=60,
    )
    assert uninst.returncode == 0, uninst.stdout + uninst.stderr
    assert work_dirs[0].is_dir()
    assert (work_dirs[0] / "scripts/live/livetest/plugin.py").read_bytes() == plugin_before


# --- 2. striim-test repair ------------------------------------------------------------------

def test_repair_builds_fresh_generation_beside_altered_copy_and_leaves_project_state_alone(
    tmp_path, capsys
):
    b_dir = _make_bundle(tmp_path / "bundle")
    bundle = inventory.load_bundle(b_dir)
    proj = tmp_path / "proj"
    manifest = _make_project(proj, dotenv="STRIIM_URL=http://127.0.0.1:9080\n")
    state_file = proj / ".state" / "runs" / "keep.json"
    state_file.parent.mkdir(parents=True)
    state_file.write_text('{"keep": true}\n', encoding="utf-8")
    rec_file = proj / ".local-evidence" / "case-records" / "rec.json"
    rec_file.parent.mkdir(parents=True)
    rec_file.write_text('{"record": 1}\n', encoding="utf-8")
    xdg = tmp_path / "xdg"
    env = {"XDG_DATA_HOME": str(xdg), "HOME": str(tmp_path)}

    # First launch extracts generation 0 (work/<key>).
    homes: list[Path] = []
    rc = cli.launch(
        ["list", "--targets", str(manifest)],
        env=env,
        cwd=proj,
        data_dir=b_dir,
        exec_fn=lambda exe, argv, cenv: (homes.append(Path(cenv["SLT_FRAMEWORK_HOME"])), 0)[1],
        platform="linux",
    )
    assert rc == 0
    gen0 = homes[-1]
    assert gen0.is_dir()

    # Alter gen0: tamper file and drop stray .pyc.
    tampered = gen0 / "scripts/live/livetest/plugin.py"
    tampered.write_text("# tampered by user\n", encoding="utf-8")
    stray_pyc = gen0 / "scripts/live/livetest/stray.pyc"
    stray_pyc.write_bytes(b"pyc")

    with pytest.raises(errors.LauncherError, match="striim-test repair") as exc:
        cli.launch(
            ["list", "--targets", str(manifest)],
            env=env,
            cwd=proj,
            data_dir=b_dir,
            exec_fn=lambda exe, argv, cenv: 0,
            platform="linux",
        )
    assert exc.value.code == 2

    # Repair builds gen1 beside gen0 without editing gen0 in place or touching project state.
    rc_rep = cli.launch(
        ["repair", "--targets", str(manifest)],
        env=env,
        cwd=proj,
        data_dir=b_dir,
        platform="linux",
    )
    assert rc_rep == 0
    out = capsys.readouterr().out
    assert str(gen0) in out
    assert f"{gen0.name}.g1" in out

    gen1 = gen0.parent / f"{gen0.name}.g1"
    assert gen1.is_dir()
    # Old altered copy is untouched (never edited in place or deleted).
    assert tampered.read_text(encoding="utf-8") == "# tampered by user\n"
    assert stray_pyc.is_file()
    # New generation is clean and verifies with allow_generated=False.
    inventory.verify_working_copy(gen1, bundle, allow_generated=False)
    assert (gen1 / "scripts/live/livetest/plugin.py").read_text(encoding="utf-8") == "# marker 0.3.2\n"
    # Project state is completely untouched.
    assert state_file.read_text(encoding="utf-8") == '{"keep": true}\n'
    assert rec_file.read_text(encoding="utf-8") == '{"record": 1}\n'

    # Next launch automatically uses gen1 and passes.
    rc2 = cli.launch(
        ["list", "--targets", str(manifest)],
        env=env,
        cwd=proj,
        data_dir=b_dir,
        exec_fn=lambda exe, argv, cenv: (homes.append(Path(cenv["SLT_FRAMEWORK_HOME"])), 0)[1],
        platform="linux",
    )
    assert rc2 == 0
    assert homes[-1] == gen1.resolve()

    # Repair a second time -> builds gen2 beside gen0 and gen1.
    rc_rep2 = cli.launch(
        ["repair", "--targets", str(manifest)],
        env=env,
        cwd=proj,
        data_dir=b_dir,
        platform="linux",
    )
    assert rc_rep2 == 0
    gen2 = gen0.parent / f"{gen0.name}.g2"
    assert gen2.is_dir() and gen1.is_dir() and gen0.is_dir()
    inventory.verify_working_copy(gen2, bundle, allow_generated=False)

    # Next launch uses gen2.
    rc3 = cli.launch(
        ["list", "--targets", str(manifest)],
        env=env,
        cwd=proj,
        data_dir=b_dir,
        exec_fn=lambda exe, argv, cenv: (homes.append(Path(cenv["SLT_FRAMEWORK_HOME"])), 0)[1],
        platform="linux",
    )
    assert rc3 == 0
    assert homes[-1] == gen2.resolve()


def test_repair_handles_symlinked_old_work_dir_without_touching_target(tmp_path):
    b_dir = _make_bundle(tmp_path / "bundle")
    proj = tmp_path / "proj"
    manifest = _make_project(proj)
    xdg = tmp_path / "xdg"
    env = {"XDG_DATA_HOME": str(xdg), "HOME": str(tmp_path)}

    homes: list[Path] = []
    assert cli.launch(
        ["list", "--targets", str(manifest)],
        env=env,
        cwd=proj,
        data_dir=b_dir,
        exec_fn=lambda exe, argv, cenv: (homes.append(Path(cenv["SLT_FRAMEWORK_HOME"])), 0)[1],
        platform="linux",
    ) == 0
    gen0 = homes[0]
    victim = tmp_path / "outside-victim"
    victim.mkdir()
    (victim / "important.txt").write_text("do not touch\n", encoding="utf-8")
    shutil.rmtree(gen0)
    gen0.symlink_to(victim)

    # Launch refuses the symlinked working copy.
    with pytest.raises(errors.LauncherError, match="symlink"):
        cli.launch(
            ["list", "--targets", str(manifest)],
            env=env,
            cwd=proj,
            data_dir=b_dir,
            exec_fn=lambda exe, argv, cenv: 0,
            platform="linux",
        )

    # Repair creates gen1 beside the symlinked gen0 without touching victim.
    assert cli.launch(
        ["repair", "--targets", str(manifest)],
        env=env,
        cwd=proj,
        data_dir=b_dir,
        platform="linux",
    ) == 0
    assert (victim / "important.txt").read_text(encoding="utf-8") == "do not touch\n"
    assert gen0.is_symlink()
    gen1 = gen0.parent / f"{gen0.name}.g1"
    assert gen1.is_dir() and not gen1.is_symlink()

    # Next launch succeeds on gen1.
    assert cli.launch(
        ["list", "--targets", str(manifest)],
        env=env,
        cwd=proj,
        data_dir=b_dir,
        exec_fn=lambda exe, argv, cenv: (homes.append(Path(cenv["SLT_FRAMEWORK_HOME"])), 0)[1],
        platform="linux",
    ) == 0
    assert homes[-1] == gen1.resolve()


def test_repair_takes_exclusive_lease_and_refuses_when_busy(tmp_path):
    b_dir = _make_bundle(tmp_path / "bundle")
    proj = tmp_path / "proj"
    manifest = _make_project(proj)
    xdg = tmp_path / "xdg"
    env = {
        "XDG_DATA_HOME": str(xdg),
        "HOME": str(tmp_path),
        "STRIIM_TEST_LEASE_TIMEOUT": "0.25",
    }

    homes: list[Path] = []
    assert cli.launch(
        ["list", "--targets", str(manifest)],
        env=env,
        cwd=proj,
        data_dir=b_dir,
        exec_fn=lambda exe, argv, cenv: (homes.append(Path(cenv["SLT_FRAMEWORK_HOME"])), 0)[1],
        platform="linux",
    ) == 0
    gen0 = homes[0]
    rel_dir = gen0.parent.parent
    lock_path = rel_dir / "leases" / f"{gen0.name}.lock"

    proc, release_flag = _hold_lease_in_child(lock_path, gen0, tmp_path)
    try:
        with pytest.raises(errors.LauncherError, match="busy") as exc:
            cli.launch(
                ["repair", "--targets", str(manifest)],
                env=env,
                cwd=proj,
                data_dir=b_dir,
                platform="linux",
            )
        assert exc.value.code == 2
        assert str(proc.pid) in exc.value.message
        assert not (gen0.parent / f"{gen0.name}.g1").exists()
    finally:
        _stop_lease_child(proc, release_flag)

    # Once released, repair succeeds.
    assert cli.launch(
        ["repair", "--targets", str(manifest)],
        env=env,
        cwd=proj,
        data_dir=b_dir,
        platform="linux",
    ) == 0
    assert (gen0.parent / f"{gen0.name}.g1").is_dir()


def test_repair_refuses_missing_targets_unknown_flags_and_symlinked_ancestors(tmp_path):
    b_dir = _make_bundle(tmp_path / "bundle")
    proj = tmp_path / "proj"
    manifest = _make_project(proj)
    xdg = tmp_path / "xdg"
    env = {"XDG_DATA_HOME": str(xdg), "HOME": str(tmp_path)}

    with pytest.raises(errors.LauncherError, match="--targets"):
        cli.launch(["repair"], env=env, cwd=proj, data_dir=b_dir, platform="linux")

    with pytest.raises(errors.LauncherError):
        cli.launch(
            ["repair", "--targets", str(manifest), "--unknown"],
            env=env,
            cwd=proj,
            data_dir=b_dir,
            platform="linux",
        )

    # Symlinked striim-test root must be refused.
    outside = tmp_path / "outside"
    outside.mkdir()
    xdg.mkdir(parents=True)
    (xdg / "striim-test").symlink_to(outside)
    with pytest.raises(errors.LauncherError, match="symlink"):
        cli.launch(
            ["repair", "--targets", str(manifest)],
            env=env,
            cwd=proj,
            data_dir=b_dir,
            platform="linux",
        )


# --- 3. striim-test cleanup -----------------------------------------------------------------

def test_cleanup_handles_running_stopped_and_unreferenced_containers_and_dry_run(tmp_path, capsys):
    b_curr = _make_bundle(tmp_path / "b-curr", version="0.3.3", git_sha="3" * 40)
    b_old = _make_bundle(tmp_path / "b-old", version="0.3.2", git_sha="2" * 40)

    proj_a = tmp_path / "proj-a"
    man_a = _make_project(proj_a)
    state_a = proj_a / ".state" / "runs" / "r1.json"
    state_a.parent.mkdir(parents=True)
    state_a.write_text('{"run": 1}\n', encoding="utf-8")

    proj_b = tmp_path / "proj-b"
    man_b = _make_project(proj_b)

    xdg = tmp_path / "xdg"
    bin_dir = tmp_path / "fake-bin"
    base_env = {
        "XDG_DATA_HOME": str(xdg),
        "HOME": str(tmp_path),
        "PATH": f"{bin_dir}{os.pathsep}{os.environ.get('PATH', '')}",
    }

    # Build old release working copies for proj_a and proj_b.
    old_homes: list[Path] = []
    for m, p in ((man_a, proj_a), (man_b, proj_b)):
        assert cli.launch(
            ["list", "--targets", str(m)],
            env=base_env,
            cwd=p,
            data_dir=b_old,
            exec_fn=lambda exe, argv, cenv: (old_homes.append(Path(cenv["SLT_FRAMEWORK_HOME"])), 0)[1],
            platform="linux",
        ) == 0
    old_a, old_b = old_homes
    old_rel_dir = old_a.parent.parent
    # Also create a third old working copy for Compose label reference test.
    old_c = old_rel_dir / "work" / "proj-c-0123456789abcdef"
    old_c.mkdir(parents=True)
    (old_c / "marker.txt").write_text("old-c\n")

    # Build current release: proj_a has gen0 -> gen1 -> gen2 (active); proj_b has gen0 -> gen1 (active).
    curr_homes: list[Path] = []
    for m, p in ((man_a, proj_a), (man_b, proj_b)):
        assert cli.launch(
            ["list", "--targets", str(m)],
            env=base_env,
            cwd=p,
            data_dir=b_curr,
            exec_fn=lambda exe, argv, cenv: (curr_homes.append(Path(cenv["SLT_FRAMEWORK_HOME"])), 0)[1],
            platform="linux",
        ) == 0
    curr_a_gen0, curr_b_gen0 = curr_homes
    assert cli.launch(["repair", "--targets", str(man_a)], env=base_env, cwd=proj_a, data_dir=b_curr, platform="linux") == 0
    assert cli.launch(["repair", "--targets", str(man_a)], env=base_env, cwd=proj_a, data_dir=b_curr, platform="linux") == 0
    assert cli.launch(["repair", "--targets", str(man_b)], env=base_env, cwd=proj_b, data_dir=b_curr, platform="linux") == 0
    capsys.readouterr()

    curr_a_gen1 = curr_a_gen0.parent / f"{curr_a_gen0.name}.g1"
    curr_a_gen2 = curr_a_gen0.parent / f"{curr_a_gen0.name}.g2"
    curr_b_gen1 = curr_b_gen0.parent / f"{curr_b_gen0.name}.g1"

    # Create a leftover staging dir under current release and one under old release.
    staging_curr = curr_a_gen0.parent / f".staging-{curr_b_gen0.name}-99999-abcdef012345"
    staging_curr.mkdir()
    (staging_curr / "partial.txt").write_text("partial\n")
    staging_old = old_a.parent / ".staging-interrupted"
    staging_old.mkdir()

    # Stub docker with:
    # - running container mounting curr_a_gen0 via Mounts[].Source
    # - stopped container mounting curr_a_gen1 via HostConfig.Binds
    # - stopped container mounting old_a via Mounts[].Source
    # - running container referencing old_c via Compose working_dir label
    containers = [
        {
            "Id": "aaa111111111",
            "State": {"Running": True, "Status": "running"},
            "Mounts": [
                {
                    "Type": "bind",
                    "Source": str(curr_a_gen0 / "scripts/live/services/striim/files/entrypoint.sh"),
                    "Destination": "/entrypoint.sh",
                }
            ],
            "HostConfig": {"Binds": []},
            "Config": {"Labels": {}},
        },
        {
            "Id": "bbb222222222",
            "State": {"Running": False, "Status": "exited"},
            "Mounts": [],
            "HostConfig": {
                "Binds": [f"{curr_a_gen1 / 'scripts/live/services/postgres'}:/pg:ro"]
            },
            "Config": {"Labels": {}},
        },
        {
            "Id": "ccc333333333",
            "State": {"Running": False, "Status": "exited"},
            "Mounts": [
                {
                    "Type": "bind",
                    "Source": str(old_a / "scripts/live/services/striim/deps"),
                    "Destination": "/deps",
                }
            ],
            "HostConfig": {"Binds": []},
            "Config": {"Labels": {}},
        },
        {
            "Id": "ddd444444444",
            "State": {"Running": True, "Status": "running"},
            "Mounts": [],
            "HostConfig": {"Binds": []},
            "Config": {
                "Labels": {
                    "com.docker.compose.project.working_dir": str(old_c / "scripts/live/services/postgres")
                }
            },
        },
    ]
    _make_docker_stub(bin_dir, containers=containers)

    # 1. --dry-run lists what would go and deletes NOTHING.
    rc_dry = cli.launch(["cleanup", "--dry-run"], env=base_env, cwd=proj_a, data_dir=b_curr, platform="linux")
    assert rc_dry == 0
    dry_out = capsys.readouterr().out
    for expected_remove in (curr_b_gen0, staging_curr, old_b, staging_old):
        assert f"would remove: {expected_remove}" in dry_out, dry_out
    for expected_skip in (curr_a_gen0, curr_a_gen1, old_a, old_c):
        assert str(expected_skip) in dry_out and "skipped" in dry_out, dry_out
    # Nothing deleted in dry-run.
    for p in (curr_a_gen0, curr_a_gen1, curr_a_gen2, curr_b_gen0, curr_b_gen1, staging_curr, old_a, old_b, old_c, staging_old):
        assert p.exists(), f"dry-run must not delete {p}"

    # 2. Real cleanup removes only unreferenced old generations & staging dirs.
    rc_clean = cli.launch(["cleanup"], env=base_env, cwd=proj_a, data_dir=b_curr, platform="linux")
    assert rc_clean == 0
    clean_out = capsys.readouterr().out
    assert "removed:" in clean_out

    # Removed:
    assert not curr_b_gen0.exists()
    assert not staging_curr.exists()
    assert not old_b.exists()
    assert not staging_old.exists()
    # Kept (active):
    assert curr_a_gen2.is_dir()
    assert curr_b_gen1.is_dir()
    # Kept (container-referenced: running AND stopped):
    assert curr_a_gen0.is_dir()
    assert curr_a_gen1.is_dir()
    assert old_a.is_dir()
    assert old_c.is_dir()
    assert old_rel_dir.is_dir()
    # Project state untouched:
    assert state_a.read_text(encoding="utf-8") == '{"run": 1}\n'
    # Sentinel manifest untouched:
    sentinel = xdg / "striim-test" / "no-striim-source-configured.json"
    assert sentinel.is_file()

    # 3. Once all containers are gone, cleanup removes the remaining old trees and empty old release dir.
    _make_docker_stub(bin_dir, containers=[])
    rc_clean2 = cli.launch(["cleanup"], env=base_env, cwd=proj_a, data_dir=b_curr, platform="linux")
    assert rc_clean2 == 0
    assert not curr_a_gen0.exists()
    assert not curr_a_gen1.exists()
    assert not old_a.exists()
    assert not old_c.exists()
    assert not old_rel_dir.exists()
    # Active generations and project state still intact.
    assert curr_a_gen2.is_dir()
    assert curr_b_gen1.is_dir()
    assert state_a.read_text(encoding="utf-8") == '{"run": 1}\n'


@pytest.mark.parametrize(
    "mode",
    ["missing_cli", "ps_fails", "inspect_fails", "bad_json", "timeout", "dry_run_ps_fails"],
)
def test_cleanup_deletes_nothing_when_docker_unavailable_failing_or_times_out(tmp_path, mode):
    b_curr = _make_bundle(tmp_path / "b-curr", version="0.3.3", git_sha="3" * 40)
    proj = tmp_path / "proj"
    manifest = _make_project(proj)
    xdg = tmp_path / "xdg"
    bin_dir = tmp_path / "fake-bin"
    env = {
        "XDG_DATA_HOME": str(xdg),
        "HOME": str(tmp_path),
        "PATH": str(bin_dir),  # isolated PATH so missing_cli truly has no docker
    }

    homes: list[Path] = []
    assert cli.launch(
        ["list", "--targets", str(manifest)],
        env=env,
        cwd=proj,
        data_dir=b_curr,
        exec_fn=lambda exe, argv, cenv: (homes.append(Path(cenv["SLT_FRAMEWORK_HOME"])), 0)[1],
        platform="linux",
    ) == 0
    gen0 = homes[0]
    assert cli.launch(["repair", "--targets", str(manifest)], env=env, cwd=proj, data_dir=b_curr, platform="linux") == 0
    staging = gen0.parent / f".staging-{gen0.name}-12345-abcdef012345"
    staging.mkdir()

    if mode == "missing_cli":
        bin_dir.mkdir(parents=True, exist_ok=True)
    elif mode in ("ps_fails", "dry_run_ps_fails"):
        _make_docker_stub(bin_dir, ps_rc=1, ps_stderr="Cannot connect to the Docker daemon\n")
    elif mode == "inspect_fails":
        _make_docker_stub(
            bin_dir,
            containers=[{"Id": "abc123456789"}],
            inspect_rc=1,
            inspect_stderr="Error: No such object\n",
        )
    elif mode == "bad_json":
        _make_docker_stub(
            bin_dir,
            containers=[{"Id": "abc123456789"}],
            inspect_raw_stdout="not valid json {",
        )
    elif mode == "timeout":
        _make_docker_stub(bin_dir, containers=[], sleep_seconds=5.0)
        env["STRIIM_TEST_DOCKER_TIMEOUT"] = "0.25"

    argv = ["cleanup", "--dry-run"] if mode == "dry_run_ps_fails" else ["cleanup"]
    with pytest.raises(errors.LauncherError, match="deleting nothing") as exc:
        cli.launch(argv, env=env, cwd=proj, data_dir=b_curr, platform="linux")
    assert exc.value.code == 2
    # Nothing was deleted!
    assert gen0.is_dir()
    assert staging.is_dir()
    assert (gen0.parent / f"{gen0.name}.g1").is_dir()


def test_cleanup_skips_leased_trees_and_removes_once_released(tmp_path, capsys):
    b_curr = _make_bundle(tmp_path / "b-curr", version="0.3.3", git_sha="3" * 40)
    b_old = _make_bundle(tmp_path / "b-old", version="0.3.2", git_sha="2" * 40)
    proj_a = tmp_path / "proj-a"
    man_a = _make_project(proj_a)
    proj_b = tmp_path / "proj-b"
    man_b = _make_project(proj_b)
    xdg = tmp_path / "xdg"
    bin_dir = tmp_path / "fake-bin"
    _make_docker_stub(bin_dir, containers=[])
    env = {
        "XDG_DATA_HOME": str(xdg),
        "HOME": str(tmp_path),
        "PATH": f"{bin_dir}{os.pathsep}{os.environ.get('PATH', '')}",
    }

    homes: list[Path] = []
    for m, p in ((man_a, proj_a), (man_b, proj_b)):
        assert cli.launch(
            ["list", "--targets", str(m)],
            env=env,
            cwd=p,
            data_dir=b_curr,
            exec_fn=lambda exe, argv, cenv: (homes.append(Path(cenv["SLT_FRAMEWORK_HOME"])), 0)[1],
            platform="linux",
        ) == 0
    gen0_a, gen0_b = homes
    assert cli.launch(["repair", "--targets", str(man_a)], env=env, cwd=proj_a, data_dir=b_curr, platform="linux") == 0
    assert cli.launch(["repair", "--targets", str(man_b)], env=env, cwd=proj_b, data_dir=b_curr, platform="linux") == 0
    staging_a = gen0_a.parent / f".staging-{gen0_a.name}-4242-0123456789ab"
    staging_a.mkdir()

    # Also create an old-release working copy for proj_a and hold its lease.
    old_homes: list[Path] = []
    assert cli.launch(
        ["list", "--targets", str(man_a)],
        env=env,
        cwd=proj_a,
        data_dir=b_old,
        exec_fn=lambda exe, argv, cenv: (old_homes.append(Path(cenv["SLT_FRAMEWORK_HOME"])), 0)[1],
        platform="linux",
    ) == 0
    old_a = old_homes[0]

    lock_curr_a = gen0_a.parent.parent / "leases" / f"{gen0_a.name}.lock"
    lock_old_a = old_a.parent.parent / "leases" / f"{old_a.name}.lock"

    p1, f1 = _hold_lease_in_child(lock_curr_a, gen0_a, tmp_path)
    p2, f2 = _hold_lease_in_child(lock_old_a, old_a, tmp_path)
    try:
        capsys.readouterr()
        assert cli.launch(["cleanup"], env=env, cwd=proj_a, data_dir=b_curr, platform="linux") == 0
        out = capsys.readouterr().out
        assert "leased" in out
        # Leased trees (both current-release old gen + staging, and old-release copy) MUST survive.
        assert gen0_a.is_dir()
        assert staging_a.is_dir()
        assert old_a.is_dir()
        # Unleased proj_b old gen MUST be removed.
        assert not gen0_b.exists()
    finally:
        _stop_lease_child(p1, f1)
        _stop_lease_child(p2, f2)

    # Once leases are released, cleanup removes them cleanly.
    assert cli.launch(["cleanup"], env=env, cwd=proj_a, data_dir=b_curr, platform="linux") == 0
    assert not gen0_a.exists()
    assert not staging_a.exists()
    assert not old_a.exists()
    assert not old_a.parent.parent.exists()


def test_cleanup_never_leaves_data_dir_with_symlinks(tmp_path):
    b_curr = _make_bundle(tmp_path / "b-curr", version="0.3.3", git_sha="3" * 40)
    bin_dir = tmp_path / "fake-bin"
    _make_docker_stub(bin_dir, containers=[])
    base_path = f"{bin_dir}{os.pathsep}{os.environ.get('PATH', '')}"

    # Case 1: data_root itself is a symlink -> refused exit 2, target untouched.
    victim_root = tmp_path / "victim-root"
    victim_root.mkdir()
    (victim_root / "keep.txt").write_text("root-safe\n")
    xdg1 = tmp_path / "xdg1"
    xdg1.mkdir()
    (xdg1 / "striim-test").symlink_to(victim_root)
    with pytest.raises(errors.LauncherError, match="symlink"):
        cli.launch(
            ["cleanup"],
            env={"XDG_DATA_HOME": str(xdg1), "HOME": str(tmp_path), "PATH": base_path},
            cwd=tmp_path,
            data_dir=b_curr,
            platform="linux",
        )
    assert (victim_root / "keep.txt").read_text() == "root-safe\n"

    # Case 2: symlinks at release dir, work dir, candidate dir, and nested inside a removable old gen.
    xdg2 = tmp_path / "xdg2"
    data_root = xdg2 / "striim-test"
    data_root.mkdir(parents=True)

    victims = {}
    for name in ("rel", "work", "cand", "nested", "project_state"):
        v = tmp_path / f"victim-{name}"
        v.mkdir()
        (v / "keep.txt").write_text(f"keep-{name}\n")
        victims[name] = v

    # Symlinked release dir
    (data_root / "0.1.0+aaaaaaaaaaaa").symlink_to(victims["rel"])

    # Real old release dir whose work/ is a symlink
    rel_work_link = data_root / "0.1.1+bbbbbbbbbbbb"
    rel_work_link.mkdir()
    (rel_work_link / "work").symlink_to(victims["work"])

    # Real old release dir with a symlinked candidate AND a real removable candidate containing
    # nested symlinks + a read-only file.
    rel_real = data_root / "0.1.2+cccccccccccc"
    (rel_real / "work").mkdir(parents=True)
    (rel_real / "work" / "cand-symlink").symlink_to(victims["cand"])

    real_cand = rel_real / "work" / "proj-0123456789abcdef"
    real_cand.mkdir()
    (real_cand / "nested-link").symlink_to(victims["nested"])
    (real_cand / "state-link").symlink_to(victims["project_state"])
    ro_file = real_cand / "readonly.txt"
    ro_file.write_text("ro\n")
    ro_file.chmod(0o444)

    rc = cli.launch(
        ["cleanup"],
        env={"XDG_DATA_HOME": str(xdg2), "HOME": str(tmp_path), "PATH": base_path},
        cwd=tmp_path,
        data_dir=b_curr,
        platform="linux",
    )
    assert rc == 0
    # Real candidate inside data_root was removed (including its read-only file).
    assert not real_cand.exists()
    # Every single outside victim survived completely untouched!
    for name, v in victims.items():
        assert (v / "keep.txt").read_text() == f"keep-{name}\n", name


# --- 4. macOS layout (unit-tested on Linux) & native Windows refusal ------------------------

def test_macos_layout_paths_with_spaces_repair_and_cleanup_on_linux(tmp_path):
    """macOS path logic unit-tested on Linux (real macOS leg not run — no test Mac)."""
    b_dir = _make_bundle(tmp_path / "bundle", version="0.3.2", git_sha="a" * 40)
    fake_home = tmp_path / "Users" / "Jane Doe"
    proj = tmp_path / "My Project"
    manifest = _make_project(proj)
    bin_dir = tmp_path / "bin with spaces"
    env = {
        "HOME": str(fake_home),
        "XDG_DATA_HOME": str(tmp_path / "ignored-on-macos"),
        "PATH": f"{bin_dir}{os.pathsep}{os.environ.get('PATH', '')}",
    }

    assert (
        platform_paths.user_data_root(env, platform="darwin")
        == fake_home / "Library" / "Application Support" / "striim-test"
    )

    homes: list[Path] = []
    assert cli.launch(
        ["list", "--targets", str(manifest)],
        env=env,
        cwd=proj,
        data_dir=b_dir,
        exec_fn=lambda exe, argv, cenv: (homes.append(Path(cenv["SLT_FRAMEWORK_HOME"])), 0)[1],
        platform="darwin",
    ) == 0
    gen0 = homes[0]
    assert "Library/Application Support/striim-test/" in gen0.as_posix()

    # Repair on darwin layout creates gen1 beside gen0.
    assert cli.launch(
        ["repair", "--targets", str(manifest)],
        env=env,
        cwd=proj,
        data_dir=b_dir,
        platform="darwin",
    ) == 0
    gen1 = gen0.parent / f"{gen0.name}.g1"
    assert gen1.is_dir()

    # Cleanup respects a container bind mount inside "Library/Application Support/striim-test/...".
    _make_docker_stub(
        bin_dir,
        containers=[
            {
                "Id": "mac111111111",
                "State": {"Running": False, "Status": "exited"},
                "Mounts": [{"Type": "bind", "Source": str(gen0 / "scripts/live"), "Destination": "/live"}],
                "HostConfig": {"Binds": []},
                "Config": {"Labels": {}},
            }
        ],
    )
    assert cli.launch(["cleanup"], env=env, cwd=proj, data_dir=b_dir, platform="darwin") == 0
    assert gen0.is_dir()  # skipped because stopped container references it

    _make_docker_stub(bin_dir, containers=[])
    assert cli.launch(["cleanup"], env=env, cwd=proj, data_dir=b_dir, platform="darwin") == 0
    assert not gen0.exists()
    assert gen1.is_dir()


@pytest.mark.parametrize("argv", [["--version"], ["repair"], ["cleanup"], ["cleanup", "--dry-run"]])
def test_native_windows_refused_with_exit_2_for_all_phase3_commands(argv, tmp_path):
    with pytest.raises(errors.LauncherError, match="Windows") as exc:
        cli.launch(argv, env={}, cwd=tmp_path, platform="win32")
    assert exc.value.code == 2


# --- 5. CI workflows ------------------------------------------------------------------------

def test_ci_wheel_smoke_job_in_hermetic_workflow():
    wf_path = REPO / ".github" / "workflows" / "hermetic-tests.yml"
    text = wf_path.read_text(encoding="utf-8")
    wf = yaml.safe_load(text)
    assert "wheel-smoke" in wf["jobs"], "hermetic-tests.yml must define a wheel-smoke job"
    job = wf["jobs"]["wheel-smoke"]
    assert job["runs-on"].startswith("ubuntu-")
    assert isinstance(job["timeout-minutes"], int) and job["timeout-minutes"] <= 60
    assert job["env"]["DOCKER_HOST"] == "unix:///nonexistent"
    run = "\n".join(s.get("run", "") for s in job["steps"])
    assert "tools/release.py" in run and "--build-wheel" in run
    assert "templates/consumer-repo" in run
    assert "striim-test" in run and "list" in run and "doctor" in run
    # Installed into a venv outside GITHUB_WORKSPACE (e.g., RUNNER_TEMP).
    assert "RUNNER_TEMP" in run
    assert "secrets." not in text


def test_disabled_pypi_trusted_publishing_workflow():
    pub_path = REPO / ".github" / "workflows" / "publish-pypi.yml"
    assert pub_path.is_file(), "disabled PyPI Trusted Publishing workflow is missing"
    text = pub_path.read_text(encoding="utf-8")
    wf = yaml.safe_load(text)
    # Trigger: manual workflow_dispatch ONLY (YAML parses `on:` as True).
    triggers = wf[True]
    assert list(triggers.keys()) == ["workflow_dispatch"], triggers
    # Clearly disabled and wheel-only with OIDC Trusted Publishing, no secrets.
    assert "secrets." not in text
    assert "pull_request_target" not in text
    assert "sdist" not in text.lower() or "no sdist" in text.lower() or "wheel only" in text.lower()
    # Every action pinned to a full 40-hex commit SHA.
    uses = re.findall(r"^\s*-?\s*uses:\s*(\S+)", text, re.M)
    assert uses, "publish-pypi.yml must pin its actions"
    for ref in uses:
        assert re.fullmatch(r"[\w.-]+/[\w.-]+@[0-9a-f]{40}", ref), f"{ref} is not pinned to a commit SHA"
    # Every publish job must be disabled (if: false) and use id-token: write.
    jobs = wf["jobs"]
    assert jobs, "publish-pypi.yml must define jobs"
    has_oidc = False
    for jname, job in jobs.items():
        cond = job.get("if")
        assert cond is False or str(cond).strip() in ("false", "${{ false }}"), (
            f"job {jname!r} in publish-pypi.yml must be disabled with `if: false`"
        )
        if (job.get("permissions") or {}).get("id-token") == "write":
            has_oidc = True
    assert has_oidc, "publish-pypi.yml must declare id-token: write for Trusted Publishing"
    run = "\n".join(s.get("run", "") for j in jobs.values() for s in j.get("steps", []))
    assert "tools/release.py" in run and "--build-wheel" in run


# --- 6. Customer docs: pip route, limits, editable one-liner, no packages URL ---------------

def test_docs_cover_pip_route_without_packages_url_and_keep_editable_route():
    readme = (REPO / "README.md").read_text(encoding="utf-8")
    setup = (REPO / "docs" / "SET-UP-YOUR-OWN-REPO.md").read_text(encoding="utf-8")
    upgrading = (REPO / "docs" / "UPGRADING.md").read_text(encoding="utf-8")

    # Never promise the dropped SLT_STRIIM_PACKAGES_URL anywhere in customer docs.
    for name, text in (("README.md", readme), ("docs/SET-UP-YOUR-OWN-REPO.md", setup), ("docs/UPGRADING.md", upgrading)):
        assert "SLT_STRIIM_PACKAGES_URL" not in text, f"{name} must not promise dropped SLT_STRIIM_PACKAGES_URL"

    for name, text in (("README.md", readme), ("docs/SET-UP-YOUR-OWN-REPO.md", setup)):
        assert "pip install" in text, name
        assert "SLT_STRIIM_DEPS_MANIFEST" in text, name
        assert "STRIIM_URL" in text, name
        assert "striim-test repair" in text, name
        assert "striim-test cleanup" in text, name
        assert "--dry-run" in text, name
        assert "pip install -e \"git+https://" in text or "pip install -e 'git+https://" in text, (
            f"{name} must document the editable git one-liner"
        )
        assert "stateDir: .state" in text, name
        assert "Windows" in text, name


@pytest.mark.git_checkout
def test_installed_wheel_repair_and_cleanup_end_to_end(tmp_path):
    """End-to-end subprocess test through the real wheel-installed ``striim-test`` console script."""
    out_dir = tmp_path / "dist"
    wheel = release.build_wheel(REPO, ref="HEAD", out_dir=out_dir, python=sys.executable)
    venv_dir = tmp_path / "clean venv"
    script = _install_wheel_offline_venv(wheel, venv_dir)
    consumer = tmp_path / "consumer repo"
    shutil.copytree(REPO / "templates" / "consumer-repo", consumer)
    xdg = tmp_path / "xdg data"
    locks = tmp_path / "locks"
    bin_dir = tmp_path / "docker-bin"
    env = _clean_sub_env(
        {
            "XDG_DATA_HOME": str(xdg),
            "SLT_LOCK_DIR": str(locks),
            "PATH": f"{bin_dir}{os.pathsep}{os.environ.get('PATH', '')}",
        }
    )

    # 1. Initial list extracts gen0.
    r1 = subprocess.run(
        [str(script), "list", "--targets", "gold-targets.yaml"],
        cwd=consumer,
        env=env,
        capture_output=True,
        text=True,
        timeout=60,
    )
    assert r1.returncode == 0 and "orders-cdc" in r1.stdout, r1.stderr
    work_dirs = list((xdg / "striim-test").glob("*/work/*"))
    assert len(work_dirs) == 1
    gen0 = work_dirs[0]

    # 2. Tamper gen0 -> list exits 2 naming striim-test repair.
    plugin_py = gen0 / "scripts" / "live" / "livetest" / "plugin.py"
    plugin_py.write_bytes(plugin_py.read_bytes() + b"\n# tampered\n")
    r_bad = subprocess.run(
        [str(script), "list", "--targets", "gold-targets.yaml"],
        cwd=consumer,
        env=env,
        capture_output=True,
        text=True,
        timeout=60,
    )
    assert r_bad.returncode == 2 and "striim-test repair" in r_bad.stderr

    # 3. Repair builds gen1 beside gen0 -> list succeeds again.
    r_rep = subprocess.run(
        [str(script), "repair", "--targets", "gold-targets.yaml"],
        cwd=consumer,
        env=env,
        capture_output=True,
        text=True,
        timeout=60,
    )
    assert r_rep.returncode == 0, r_rep.stderr
    gen1 = gen0.parent / f"{gen0.name}.g1"
    assert gen0.is_dir() and gen1.is_dir()
    r2 = subprocess.run(
        [str(script), "list", "--targets", "gold-targets.yaml"],
        cwd=consumer,
        env=env,
        capture_output=True,
        text=True,
        timeout=60,
    )
    assert r2.returncode == 0 and "orders-cdc" in r2.stdout, r2.stderr

    # 4. Cleanup with unreachable docker -> exits 2, deletes nothing.
    _make_docker_stub(bin_dir, ps_rc=1, ps_stderr="daemon down\n")
    r_fail = subprocess.run(
        [str(script), "cleanup"],
        cwd=consumer,
        env=env,
        capture_output=True,
        text=True,
        timeout=60,
    )
    assert r_fail.returncode == 2 and "deleting nothing" in r_fail.stderr
    assert gen0.is_dir() and gen1.is_dir()

    # 5. Cleanup with healthy docker (no containers) -> dry-run preserves gen0, real removes gen0 only.
    _make_docker_stub(bin_dir, containers=[])
    r_dry = subprocess.run(
        [str(script), "cleanup", "--dry-run"],
        cwd=consumer,
        env=env,
        capture_output=True,
        text=True,
        timeout=60,
    )
    assert r_dry.returncode == 0 and f"would remove: {gen0}" in r_dry.stdout
    assert gen0.is_dir()

    r_clean = subprocess.run(
        [str(script), "cleanup"],
        cwd=consumer,
        env=env,
        capture_output=True,
        text=True,
        timeout=60,
    )
    assert r_clean.returncode == 0 and f"removed: {gen0}" in r_clean.stdout
    assert not gen0.exists() and gen1.is_dir()

    # 6. List still succeeds on gen1 after cleanup.
    r3 = subprocess.run(
        [str(script), "list", "--targets", "gold-targets.yaml"],
        cwd=consumer,
        env=env,
        capture_output=True,
        text=True,
        timeout=60,
    )
    assert r3.returncode == 0 and "orders-cdc" in r3.stdout, r3.stderr

