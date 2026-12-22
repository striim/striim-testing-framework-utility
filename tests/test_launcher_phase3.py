"""Phase 3 hermetic tests: side-by-side upgrades, repair, report-only cleanup, macOS layout,
project-binding cross-release protection, CI, and docs.

macOS path layout logic is unit-tested on every platform here; CI runs on Linux only.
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

from striim_test_launcher import cli, errors, inventory, platform_paths  # noqa: E402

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
    ps_raw_bytes_hex: str | None = None,
    inspect_rc: int = 0,
    inspect_stderr: str = "",
    inspect_raw_stdout: str | None = None,
    ps_sleep_seconds: float = 0.0,
    inspect_sleep_seconds: float = 0.0,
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
                "ps_raw_bytes_hex": ps_raw_bytes_hex,
                "inspect_rc": inspect_rc,
                "inspect_stderr": inspect_stderr,
                "inspect_raw_stdout": inspect_raw_stdout,
                "ps_sleep_seconds": ps_sleep_seconds,
                "inspect_sleep_seconds": inspect_sleep_seconds,
            }
        ),
        encoding="utf-8",
    )
    stub = bin_dir / "docker"
    stub.write_text(
        f"#!{sys.executable}\n"
        "import json, sys, time\n"
        f"cfg = json.loads(open({str(cfg)!r}, encoding='utf-8').read())\n"
        "args = sys.argv[1:]\n"
        "if args and args[0] == 'ps':\n"
        "    if cfg['ps_sleep_seconds'] > 0:\n"
        "        time.sleep(cfg['ps_sleep_seconds'])\n"
        "    if cfg['ps_raw_bytes_hex'] is not None:\n"
        "        sys.stdout.buffer.write(bytes.fromhex(cfg['ps_raw_bytes_hex']))\n"
        "        sys.exit(cfg['ps_rc'])\n"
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
        "    if cfg['inspect_sleep_seconds'] > 0:\n"
        "        time.sleep(cfg['inspect_sleep_seconds'])\n"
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


def _lstat_snapshot(root: Path) -> dict[str, tuple[int, int, int, int, str]]:
    """Capture ``{rel_path: (st_mode, st_ino, st_nlink, st_size, link_target)}`` without
    following symlinks or opening any file (safe on FIFOs, sockets, and mode-000 dirs)."""
    snap: dict[str, tuple[int, int, int, int, str]] = {}

    def _walk(cur: Path, prefix: str) -> None:
        st = os.lstat(cur)
        target = os.readlink(cur) if stat.S_ISLNK(st.st_mode) else ""
        snap[prefix or "."] = (st.st_mode, st.st_ino, st.st_nlink, st.st_size, target)
        if stat.S_ISDIR(st.st_mode):
            try:
                entries = sorted(os.scandir(cur), key=lambda e: e.name)
            except PermissionError:
                return
            for entry in entries:
                rel = f"{prefix}/{entry.name}" if prefix else entry.name
                _walk(Path(entry.path), rel)

    if root.exists() or root.is_symlink():
        _walk(root, "")
    return snap


def _parse_cleanup_report(stdout: str) -> dict[str, str]:
    """Map each reported entry path to its full report line for per-path assertions."""
    entries: dict[str, str] = {}
    for line in stdout.splitlines():
        if line.startswith("  ") and " | " in line:
            path_part = line.strip().split(" | ", 1)[0].strip()
            entries[path_part] = line
    return entries


def _parse_cleanup_sections(stdout: str) -> tuple[dict[str, str], dict[str, str]]:
    """Return ``(retired_by_path, preserve_by_path)`` parsed from the two report sections."""
    retired: dict[str, str] = {}
    preserve: dict[str, str] = {}
    section: str | None = None
    for line in stdout.splitlines():
        low = line.lower()
        if low.startswith("proven retired generations"):
            section = "retired"
            continue
        if low.startswith("preserve / verify"):
            section = "preserve"
            continue
        if not line.startswith("  "):
            if line.strip():
                section = None
            continue
        if " | " in line and section is not None:
            path_part = line.strip().split(" | ", 1)[0].strip()
            if section == "retired":
                retired[path_part] = line
            else:
                preserve[path_part] = line
    return retired, preserve


def _regular_bytes_snapshot(paths: list[Path]) -> dict[str, bytes]:
    """Read exact bytes of known regular fixture files (never special files) to catch
    same-length in-place overwrites."""
    out: dict[str, bytes] = {}
    for p in paths:
        st = os.lstat(p)
        assert stat.S_ISREG(st.st_mode), f"expected regular file: {p}"
        out[str(p)] = p.read_bytes()
    return out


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


# --- 2. striim-test repair ---------------------------------------------------------------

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
    assert tampered.read_text(encoding="utf-8") == "# tampered by user\n"
    assert stray_pyc.is_file()
    inventory.verify_working_copy(gen1, bundle, allow_generated=False)
    assert (gen1 / "scripts/live/livetest/plugin.py").read_text(encoding="utf-8") == "# marker 0.3.2\n"
    assert state_file.read_text(encoding="utf-8") == '{"keep": true}\n'
    assert rec_file.read_text(encoding="utf-8") == '{"record": 1}\n'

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


def test_repair_advances_from_recorded_generation_when_work_dirs_are_gone(
    tmp_path, capsys, monkeypatch
):
    """When all work dirs for a key are removed while the
    generation pointer stays at gen 1, repair must advance to gen 2 so the reported path,
    pointer, and next launch agree without a second extraction."""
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
    rel_dir = gen0.parent.parent
    key = gen0.name

    assert cli.launch(
        ["repair", "--targets", str(manifest)],
        env=env,
        cwd=proj,
        data_dir=b_dir,
        platform="linux",
    ) == 0
    gen1 = gen0.parent / f"{key}.g1"
    assert gen1.is_dir()

    # Remove every work directory for this key while preserving generations/<key>.json (gen 1).
    shutil.rmtree(gen0)
    shutil.rmtree(gen1)
    assert (rel_dir / "generations" / f"{key}.json").is_file()
    capsys.readouterr()

    # Second repair must advance to gen 2, NOT fall back to gen 0.
    assert cli.launch(
        ["repair", "--targets", str(manifest)],
        env=env,
        cwd=proj,
        data_dir=b_dir,
        platform="linux",
    ) == 0
    out = capsys.readouterr().out
    gen2 = gen0.parent / f"{key}.g2"
    assert str(gen2) in out and "(generation 2)" in out, out
    assert gen2.is_dir()
    assert not gen0.exists()

    pointer = json.loads((rel_dir / "generations" / f"{key}.json").read_text(encoding="utf-8"))
    assert pointer["generation"] == 2
    assert pointer["active"] == f"{key}.g2"

    # Next launch MUST reuse gen 2 directly without extracting again.
    def _fail_extract(*args, **kwargs):
        raise AssertionError("next launch must reuse repaired gen 2 without re-extracting")

    monkeypatch.setattr(cli, "extract_working_copy", _fail_extract)
    assert cli.launch(
        ["list", "--targets", str(manifest)],
        env=env,
        cwd=proj,
        data_dir=b_dir,
        exec_fn=lambda exe, argv, cenv: (homes.append(Path(cenv["SLT_FRAMEWORK_HOME"])), 0)[1],
        platform="linux",
    ) == 0
    assert homes[-1] == gen2.resolve()


def test_repair_fetch_rebuilds_altered_fetch_working_copy_and_next_fetch_succeeds(
    tmp_path, capsys
):
    """`striim-test repair --fetch` repairs the `_fetch` working copy."""
    b_dir = _make_bundle(tmp_path / "bundle")
    bundle = inventory.load_bundle(b_dir)
    dest = tmp_path / "fetch-dest"
    xdg = tmp_path / "xdg"
    env = {"XDG_DATA_HOME": str(xdg), "HOME": str(tmp_path)}

    # 1. Initial fetch creates _fetch gen 0 via stubbed handoff.
    homes: list[Path] = []
    assert cli.launch(
        ["fetch", "--gcs-prefix", "gs://bucket/tool/1", "--destination", str(dest)],
        env=env,
        cwd=tmp_path,
        data_dir=b_dir,
        exec_fn=lambda exe, argv, cenv: (homes.append(Path(cenv["SLT_FRAMEWORK_HOME"])), 0)[1],
        platform="linux",
    ) == 0
    fetch_gen0 = homes[0]
    assert fetch_gen0.is_dir()

    # 2. Drop a stray file in _fetch gen 0 -> next fetch refuses exit 2 naming `repair --fetch`.
    stray = fetch_gen0 / "stray.txt"
    stray.write_text("stray\n", encoding="utf-8")
    with pytest.raises(errors.LauncherError, match="striim-test repair --fetch") as exc:
        cli.launch(
            ["fetch", "--gcs-prefix", "gs://bucket/tool/1", "--destination", str(dest)],
            env=env,
            cwd=tmp_path,
            data_dir=b_dir,
            exec_fn=lambda exe, argv, cenv: 0,
            platform="linux",
        )
    assert exc.value.code == 2

    # 3. `repair --fetch` builds .g1 beside altered gen 0.
    assert cli.launch(
        ["repair", "--fetch"],
        env=env,
        cwd=tmp_path,
        data_dir=b_dir,
        platform="linux",
    ) == 0
    out = capsys.readouterr().out
    fetch_gen1 = fetch_gen0.parent / f"{fetch_gen0.name}.g1"
    assert str(fetch_gen1) in out
    assert fetch_gen1.is_dir()
    assert stray.is_file()  # old copy left untouched
    inventory.verify_working_copy(fetch_gen1, bundle, allow_generated=False)

    # 4. Next fetch succeeds through stubbed handoff using .g1.
    assert cli.launch(
        ["fetch", "--gcs-prefix", "gs://bucket/tool/1", "--destination", str(dest)],
        env=env,
        cwd=tmp_path,
        data_dir=b_dir,
        exec_fn=lambda exe, argv, cenv: (homes.append(Path(cenv["SLT_FRAMEWORK_HOME"])), 0)[1],
        platform="linux",
    ) == 0
    assert homes[-1] == fetch_gen1.resolve()

    # 5. Combining --fetch with --targets is refused (exit 2).
    manifest = _make_project(tmp_path / "proj")
    with pytest.raises(errors.LauncherError) as exc2:
        cli.launch(
            ["repair", "--fetch", "--targets", str(manifest)],
            env=env,
            cwd=tmp_path,
            data_dir=b_dir,
            platform="linux",
        )
    assert exc2.value.code == 2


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

    with pytest.raises(errors.LauncherError, match="symlink"):
        cli.launch(
            ["list", "--targets", str(manifest)],
            env=env,
            cwd=proj,
            data_dir=b_dir,
            exec_fn=lambda exe, argv, cenv: 0,
            platform="linux",
        )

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

    outside = tmp_path / "outside"
    outside.mkdir()
    xdg.mkdir(parents=True, exist_ok=True)
    (xdg / "striim-test").symlink_to(outside)
    with pytest.raises(errors.LauncherError, match="symlink"):
        cli.launch(
            ["repair", "--targets", str(manifest)],
            env=env,
            cwd=proj,
            data_dir=b_dir,
            platform="linux",
        )


# --- 3. Cross-release project-binding protection --------------------------------------------

@pytest.mark.git_checkout
def test_installed_launcher_refuses_writes_into_any_release_under_data_root(tmp_path):
    """Project binding refuses state, state children, records,
    evidence, and project roots resolving into ANY launcher release under data_root."""
    out_dir = tmp_path / "dist"
    wheel = release.build_wheel(REPO, ref="HEAD", out_dir=out_dir, python=sys.executable)
    venv_dir = tmp_path / "clean-venv"
    script = _install_wheel_offline_venv(wheel, venv_dir)

    xdg = tmp_path / "xdg"
    data_root = xdg / "striim-test"
    other_rel_work = data_root / "0.3.1+012345abcdef" / "work"
    saved_runs = other_rel_work / "saved-runs"
    saved_runs.mkdir(parents=True)
    saved_records = other_rel_work / "saved-records"
    saved_records.mkdir(parents=True)
    locks = tmp_path / "locks"
    env = _clean_sub_env({"XDG_DATA_HOME": str(xdg), "SLT_LOCK_DIR": str(locks)})

    # Probe 1 (reviewer's exact probe): .state/runs -> another release's work dir under data_root.
    consumer1 = tmp_path / "consumer-state-child"
    shutil.copytree(REPO / "templates" / "consumer-repo", consumer1)
    (consumer1 / ".state").mkdir()
    (consumer1 / ".state" / "runs").symlink_to(saved_runs)
    r1 = subprocess.run(
        [str(script), "list", "--targets", "gold-targets.yaml"],
        cwd=consumer1,
        env=env,
        capture_output=True,
        text=True,
        timeout=60,
    )
    assert r1.returncode == 2, f"expected exit 2, got {r1.returncode}\n{r1.stdout}\n{r1.stderr}"
    assert list(saved_runs.iterdir()) == [], "nothing may be written into another release dir"

    # Probe 2: whole consumer project placed inside another release's work dir under data_root.
    nested_proj = other_rel_work / "my-project"
    shutil.copytree(REPO / "templates" / "consumer-repo", nested_proj)
    r2 = subprocess.run(
        [str(script), "list", "--targets", "gold-targets.yaml"],
        cwd=nested_proj,
        env=env,
        capture_output=True,
        text=True,
        timeout=60,
    )
    assert r2.returncode == 2, f"expected exit 2, got {r2.returncode}\n{r2.stdout}\n{r2.stderr}"
    assert not (nested_proj / ".state").exists()

    # Probe 3: .local-evidence symlink and explicit SLT_CASE_RECORDS into another release dir.
    consumer3 = tmp_path / "consumer-evidence"
    shutil.copytree(REPO / "templates" / "consumer-repo", consumer3)
    (consumer3 / ".local-evidence").symlink_to(saved_records)
    r3 = subprocess.run(
        [str(script), "list", "--targets", "gold-targets.yaml"],
        cwd=consumer3,
        env=env,
        capture_output=True,
        text=True,
        timeout=60,
    )
    assert r3.returncode == 2, f"expected exit 2, got {r3.returncode}\n{r3.stdout}\n{r3.stderr}"

    consumer4 = tmp_path / "consumer-case-records-env"
    shutil.copytree(REPO / "templates" / "consumer-repo", consumer4)
    env_rec = dict(env, SLT_CASE_RECORDS=str(saved_records))
    r4 = subprocess.run(
        [str(script), "list", "--targets", "gold-targets.yaml"],
        cwd=consumer4,
        env=env_rec,
        capture_output=True,
        text=True,
        timeout=60,
    )
    assert r4.returncode == 2, f"expected exit 2, got {r4.returncode}\n{r4.stdout}\n{r4.stderr}"


# --- 4. Report-only striim-test cleanup -----------------------------------------------------

def test_cleanup_report_only_lists_all_states_and_makes_zero_fs_changes(tmp_path, capsys):
    """Report-only cleanup reports sizes, non-blocking lease status, and Docker reference
    status for running, stopped, HostConfig.Mounts, Compose, unreferenced, leased, and
    staging trees, prints manual removal guidance, and makes ZERO filesystem changes."""
    b_curr = _make_bundle(tmp_path / "b-curr", version="0.3.3", git_sha="3" * 40)
    b_old = _make_bundle(tmp_path / "b-old", version="0.3.2", git_sha="2" * 40)

    proj_a = tmp_path / "proj-a"
    man_a = _make_project(proj_a)
    proj_b = tmp_path / "proj-b"
    man_b = _make_project(proj_b)
    proj_c = tmp_path / "proj-c"
    man_c = _make_project(proj_c)
    proj_d = tmp_path / "proj-d"
    man_d = _make_project(proj_d)

    xdg = tmp_path / "xdg"
    bin_dir = tmp_path / "fake-bin"
    base_env = {
        "XDG_DATA_HOME": str(xdg),
        "HOME": str(tmp_path),
        "PATH": f"{bin_dir}{os.pathsep}{os.environ.get('PATH', '')}",
    }

    # Build old-release working copies (proj_a, proj_b).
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
    old_compose = old_rel_dir / "work" / "proj-compose-0123456789abcdef"
    old_compose.mkdir(parents=True)
    (old_compose / "marker.txt").write_text("old-compose\n")

    # Add a hard-linked outside file and an unreadable mode-000 dir inside old_b to verify
    # zero mode changes and no crash during size calculation.
    outside_scratch = tmp_path / "outside-scratch.txt"
    outside_scratch.write_text("outside-bytes\n", encoding="utf-8")
    outside_scratch.chmod(0o644)
    os.link(outside_scratch, old_b / "linked.txt")
    unreadable_dir = old_b / "locked-dir"
    unreadable_dir.mkdir()
    unreadable_dir.chmod(0o000)

    # Build current-release copies and repair them so each has old generations.
    curr_homes: list[Path] = []
    for m, p in ((man_a, proj_a), (man_b, proj_b), (man_c, proj_c), (man_d, proj_d)):
        assert cli.launch(
            ["list", "--targets", str(m)],
            env=base_env,
            cwd=p,
            data_dir=b_curr,
            exec_fn=lambda exe, argv, cenv: (curr_homes.append(Path(cenv["SLT_FRAMEWORK_HOME"])), 0)[1],
            platform="linux",
        ) == 0
    curr_a_gen0, curr_b_gen0, curr_c_gen0, curr_d_gen0 = curr_homes
    assert cli.launch(["repair", "--targets", str(man_a)], env=base_env, cwd=proj_a, data_dir=b_curr, platform="linux") == 0
    assert cli.launch(["repair", "--targets", str(man_a)], env=base_env, cwd=proj_a, data_dir=b_curr, platform="linux") == 0
    assert cli.launch(["repair", "--targets", str(man_b)], env=base_env, cwd=proj_b, data_dir=b_curr, platform="linux") == 0
    assert cli.launch(["repair", "--targets", str(man_c)], env=base_env, cwd=proj_c, data_dir=b_curr, platform="linux") == 0
    assert cli.launch(["repair", "--targets", str(man_d)], env=base_env, cwd=proj_d, data_dir=b_curr, platform="linux") == 0
    capsys.readouterr()

    curr_a_gen1 = curr_a_gen0.parent / f"{curr_a_gen0.name}.g1"
    curr_a_gen2 = curr_a_gen0.parent / f"{curr_a_gen0.name}.g2"
    curr_b_gen1 = curr_b_gen0.parent / f"{curr_b_gen0.name}.g1"
    curr_c_gen1 = curr_c_gen0.parent / f"{curr_c_gen0.name}.g1"
    curr_d_gen1 = curr_d_gen0.parent / f"{curr_d_gen0.name}.g1"

    staging_curr = curr_a_gen0.parent / f".staging-{curr_b_gen0.name}-99999-abcdef012345"
    staging_curr.mkdir()
    (staging_curr / "partial.txt").write_bytes(b"x" * 2048)

    containers = [
        {
            "Id": "aaa1111111110000",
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
            "Id": "bbb2222222220000",
            "State": {"Running": False, "Status": "exited"},
            "Mounts": [],
            "HostConfig": {
                "Binds": [f"{curr_a_gen1 / 'scripts/live/services/postgres'}:/pg:ro"]
            },
            "Config": {"Labels": {}},
        },
        {
            "Id": "ccc3333333330000",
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
            "Id": "ddd4444444440000",
            "State": {"Running": True, "Status": "running"},
            "Mounts": [],
            "HostConfig": {"Binds": []},
            "Config": {
                "Labels": {
                    "com.docker.compose.project.working_dir": str(old_compose / "scripts/live/services/postgres")
                }
            },
        },
        {
            "Id": "eee5555555550000",
            "State": {"Running": False, "Status": "exited"},
            "Mounts": [],
            "HostConfig": {
                "Binds": [],
                "Mounts": [
                    {
                        "Type": "bind",
                        "Source": str(curr_c_gen0 / "scripts/live"),
                        "Target": "/live",
                    }
                ],
            },
            "Config": {"Labels": {}},
        },
    ]
    _make_docker_stub(bin_dir, containers=containers)

    lock_d = curr_d_gen0.parent.parent / "leases" / f"{curr_d_gen0.name}.lock"
    proc, release_flag = _hold_lease_in_child(lock_d, curr_d_gen0, tmp_path)
    try:
        snap_before = _lstat_snapshot(xdg)
        known_regulars = [
            curr_a_gen0.parent.parent / "leases" / f"{curr_a_gen0.name}.lock",
            curr_b_gen0.parent.parent / "leases" / f"{curr_b_gen0.name}.lock",
            curr_a_gen0.parent.parent / "generations" / f"{curr_a_gen0.name}.json",
            curr_b_gen0.parent.parent / "generations" / f"{curr_b_gen0.name}.json",
        ]
        bytes_before = _regular_bytes_snapshot(known_regulars)
        outside_before = os.lstat(outside_scratch)

        for argv in (["cleanup"], ["cleanup", "--dry-run"]):
            rc = cli.launch(argv, env=base_env, cwd=proj_a, data_dir=b_curr, platform="linux")
            assert rc == 0
            out = capsys.readouterr().out
            by_path = _parse_cleanup_report(out)
            retired_by_path, preserve_by_path = _parse_cleanup_sections(out)

            # Active generations in current release must NOT be listed.
            for active in (curr_a_gen2, curr_b_gen1, curr_c_gen1, curr_d_gen1):
                assert str(active) not in by_path, f"active gen {active} must not be listed"

            # Only proven-retired, free, unreferenced generations of the invoking release appear
            # in the retired section.
            assert set(retired_by_path) == {str(curr_b_gen0)}, retired_by_path
            assert "lease: free" in retired_by_path[str(curr_b_gen0)] and "docker: none" in retired_by_path[str(curr_b_gen0)]

            # Everything else (container-referenced, leased, staging, other release) goes under preserve/verify.
            assert "lease: free" in preserve_by_path[str(curr_a_gen0)] and "docker: referenced (aaa111111111, running)" in preserve_by_path[str(curr_a_gen0)]
            assert "lease: free" in preserve_by_path[str(curr_a_gen1)] and "docker: referenced (bbb222222222, stopped)" in preserve_by_path[str(curr_a_gen1)]
            assert "lease: free" in preserve_by_path[str(curr_c_gen0)] and "docker: referenced (eee555555555, stopped)" in preserve_by_path[str(curr_c_gen0)]
            assert f"lease: held (pid {proc.pid}" in preserve_by_path[str(curr_d_gen0)] and "docker: none" in preserve_by_path[str(curr_d_gen0)]
            assert "staging dir" in preserve_by_path[str(staging_curr)] and "docker: none" in preserve_by_path[str(staging_curr)]
            assert "docker: referenced (ccc333333333, stopped)" in preserve_by_path[str(old_a)]
            assert "docker: referenced (ddd444444444, running)" in preserve_by_path[str(old_compose)]
            assert "lease: free" in preserve_by_path[str(old_b)] and "docker: none" in preserve_by_path[str(old_b)]
            assert "size:" in by_path[str(curr_b_gen0)] and "size:" in by_path[str(staging_curr)]

            assert "inventory" in out.lower()
            assert "report-only" in out.lower()
            assert "rm -rf" in out

        # ZERO filesystem changes: exact lstat tree match + byte-level equality on known locks/pointers.
        assert _lstat_snapshot(xdg) == snap_before
        assert _regular_bytes_snapshot(known_regulars) == bytes_before
        outside_after = os.lstat(outside_scratch)
        assert (outside_after.st_mode, outside_after.st_ino, outside_after.st_nlink) == (
            outside_before.st_mode,
            outside_before.st_ino,
            outside_before.st_nlink,
        )
    finally:
        unreadable_dir.chmod(0o755)
        _stop_lease_child(proc, release_flag)


def test_cleanup_classification_separates_other_release_active_records_nested_project_and_keep_file(
    tmp_path, capsys
):
    """Neutral inventory heading; removal advice names ONLY proven
    retired generations of the invoking release. Another release's active .g1, work/saved-runs
    with outcome.json, a release holding only a keep file (no work/), and a nested consumer
    project all appear under preserve / verify before removing."""
    b_old = _make_bundle(tmp_path / "b-032", version="0.3.2", git_sha="2" * 40)
    b_new = _make_bundle(tmp_path / "b-033", version="0.3.3", git_sha="3" * 40)
    proj = tmp_path / "proj"
    manifest = _make_project(proj)
    xdg = tmp_path / "xdg"
    bin_dir = tmp_path / "fake-bin"
    _make_docker_stub(bin_dir, containers=[])
    env = {
        "XDG_DATA_HOME": str(xdg),
        "HOME": str(tmp_path),
        "PATH": f"{bin_dir}{os.pathsep}{os.environ.get('PATH', '')}",
    }

    # Launch and repair both 0.3.2 and 0.3.3 -> each has retired gen0 and active .g1.
    homes_032: list[Path] = []
    homes_033: list[Path] = []
    assert cli.launch(
        ["list", "--targets", str(manifest)],
        env=env,
        cwd=proj,
        data_dir=b_old,
        exec_fn=lambda exe, argv, cenv: (homes_032.append(Path(cenv["SLT_FRAMEWORK_HOME"])), 0)[1],
        platform="linux",
    ) == 0
    assert cli.launch(["repair", "--targets", str(manifest)], env=env, cwd=proj, data_dir=b_old, platform="linux") == 0
    assert cli.launch(
        ["list", "--targets", str(manifest)],
        env=env,
        cwd=proj,
        data_dir=b_new,
        exec_fn=lambda exe, argv, cenv: (homes_033.append(Path(cenv["SLT_FRAMEWORK_HOME"])), 0)[1],
        platform="linux",
    ) == 0
    assert cli.launch(["repair", "--targets", str(manifest)], env=env, cwd=proj, data_dir=b_new, platform="linux") == 0
    capsys.readouterr()

    gen0_032 = homes_032[0]
    rel_032 = gen0_032.parent.parent
    gen0_033 = homes_033[0]
    gen1_033 = gen0_033.parent / f"{gen0_033.name}.g1"

    # Unrecognized entries in invoking release's work/ and other release's work/:
    saved_runs = rel_032 / "work" / "saved-runs"
    saved_runs.mkdir(parents=True)
    (saved_runs / "outcome.json").write_text('{"ok": true}\n', encoding="utf-8")

    nested_proj = gen0_033.parent / "my-project"
    shutil.copytree(REPO / "templates" / "consumer-repo", nested_proj)

    # A release directory with NO work/ dir containing a 14-byte `keep` file.
    rel_keep = xdg / "striim-test" / "0.3.1+012345abcdef"
    rel_keep.mkdir(parents=True)
    (rel_keep / "keep").write_bytes(b"keep this file")

    # Run cleanup from the OLDER 0.3.2 bundle.
    rc = cli.launch(["cleanup"], env=env, cwd=proj, data_dir=b_old, platform="linux")
    assert rc == 0
    out = capsys.readouterr().out
    retired, preserve = _parse_cleanup_sections(out)

    # Neutral heading, NOT "old or staging entries".
    assert "old or staging entr" not in out.lower()
    assert "inventory" in out.lower()

    # ONLY 0.3.2's proven-retired gen0 is in retired.
    assert set(retired) == {str(gen0_032)}, retired

    # Reviewer's 4 rows MUST be in preserve/verify, NEVER in retired:
    assert str(gen1_033) in preserve and "active" in preserve[str(gen1_033)].lower()
    assert str(gen0_033) in preserve
    assert str(saved_runs) in preserve and "unrecognized" in preserve[str(saved_runs)].lower()
    assert str(nested_proj) in preserve and "unrecognized" in preserve[str(nested_proj)].lower()
    assert str(rel_keep) in preserve
    assert "empty" not in preserve[str(rel_keep)].lower(), preserve[str(rel_keep)]
    assert "no work/" in preserve[str(rel_keep)].lower() or "missing work/" in preserve[str(rel_keep)].lower()

    # The output says what it leaves out, and never tells people to remove containers of an old release.
    low = out.lower()
    assert "not listed: the working copies this release uses now" in low
    assert "nothing in it is yours" in low
    assert "virtual environment" in low
    assert "running or stopped" in low and "services are shared" in low
    assert "docker compose down" not in low and "docker rm" not in low
    assert "recheck" in low


def test_cleanup_bounds_staging_lease_probes_and_size_walk_on_large_fixture(
    tmp_path, capsys, monkeypatch
):
    """Unparsed staging dirs probe each release's leases at most
    once per release, and the size walk respects a visit budget and reports partial size."""
    from striim_test_launcher import maintenance

    b_curr = _make_bundle(tmp_path / "b-curr", version="0.3.3", git_sha="3" * 40)
    xdg = tmp_path / "xdg"
    bin_dir = tmp_path / "fake-bin"
    _make_docker_stub(bin_dir, containers=[])
    env = {
        "XDG_DATA_HOME": str(xdg),
        "HOME": str(tmp_path),
        "PATH": f"{bin_dir}{os.pathsep}{os.environ.get('PATH', '')}",
    }

    rel_dir = xdg / "striim-test" / "0.3.1+111111111111"
    work_dir = rel_dir / "work"
    leases_dir = rel_dir / "leases"
    work_dir.mkdir(parents=True)
    leases_dir.mkdir(parents=True)

    # 40 unparsed staging dirs + 40 free lock files -> must do 40 probes (cached), NOT 1,600.
    for i in range(40):
        (work_dir / f".staging-aborted-{i:03d}").mkdir()
        (leases_dir / f"proj-{i:03d}-{i:016x}.lock").write_text("", encoding="utf-8")

    # One large directory with 80 files tested under a 25-entry visit budget -> partial size `>=`.
    big = work_dir / f"big-{'a' * 16}"
    big.mkdir()
    for i in range(80):
        (big / f"f{i:03d}.txt").write_bytes(b"x" * 100)

    probe_calls = 0
    orig_probe = maintenance._probe_lease

    def counting_probe(lock_path: Path):
        nonlocal probe_calls
        probe_calls += 1
        return orig_probe(lock_path)

    monkeypatch.setattr(maintenance, "_probe_lease", counting_probe)
    monkeypatch.setattr(maintenance, "MAX_SIZE_WALK_ENTRIES", 25)

    rc = cli.launch(["cleanup"], env=env, cwd=tmp_path, data_dir=b_curr, platform="linux")
    assert rc == 0
    out = capsys.readouterr().out
    # 40 cached probes for the release's leases + 1 probe for `big`'s own lock = 41 (never 40*40=1600).
    assert probe_calls <= 45, f"expected cached per-release lease probing, got {probe_calls} probes"
    by_path = _parse_cleanup_report(out)
    assert "size: >=" in by_path[str(big)], by_path[str(big)]


def test_cleanup_handles_oversized_and_deeply_nested_pointers_beside_healthy_entry(
    tmp_path, capsys
):
    """An oversized sparse pointer or deeply nested JSON pointer
    is treated as uncertain metadata under preserve/verify without aborting healthy entries."""
    b_curr = _make_bundle(tmp_path / "b-curr", version="0.3.3", git_sha="3" * 40)
    proj_a = tmp_path / "proj-a"
    man_a = _make_project(proj_a)
    proj_b = tmp_path / "proj-b"
    man_b = _make_project(proj_b)
    proj_c = tmp_path / "proj-c"
    man_c = _make_project(proj_c)
    xdg = tmp_path / "xdg"
    bin_dir = tmp_path / "fake-bin"
    _make_docker_stub(bin_dir, containers=[])
    env = {
        "XDG_DATA_HOME": str(xdg),
        "HOME": str(tmp_path),
        "PATH": f"{bin_dir}{os.pathsep}{os.environ.get('PATH', '')}",
    }

    homes: list[Path] = []
    for m, p in ((man_a, proj_a), (man_b, proj_b), (man_c, proj_c)):
        assert cli.launch(
            ["list", "--targets", str(m)],
            env=env,
            cwd=p,
            data_dir=b_curr,
            exec_fn=lambda exe, argv, cenv: (homes.append(Path(cenv["SLT_FRAMEWORK_HOME"])), 0)[1],
            platform="linux",
        ) == 0
        assert cli.launch(["repair", "--targets", str(m)], env=env, cwd=p, data_dir=b_curr, platform="linux") == 0
    capsys.readouterr()
    gen0_a, gen0_b, gen0_c = homes
    rel_dir = gen0_a.parent.parent

    # Replace proj_a pointer with a 64 MiB sparse regular file.
    ptr_a = rel_dir / "generations" / f"{gen0_a.name}.json"
    with ptr_a.open("wb") as fh:
        fh.truncate(64 * 1024 * 1024)

    # Confirm read_active_generation fails immediately on size limit (never allocating 64 MiB).
    from striim_test_launcher import maintenance

    with pytest.raises(errors.LauncherError, match="exceeds maximum size"):
        maintenance.read_active_generation(rel_dir, gen0_a.name)

    # Replace proj_c pointer with valid JSON padded past MAX_POINTER_BYTES (proves size cap
    # rejects oversized valid JSON, not only invalid null bytes).
    ptr_c = rel_dir / "generations" / f"{gen0_c.name}.json"
    orig_c_text = ptr_c.read_text(encoding="utf-8")
    ptr_c.write_text((" " * (maintenance.MAX_POINTER_BYTES + 256)) + orig_c_text, encoding="utf-8")

    # Also confirm deeply nested JSON (within MAX_POINTER_BYTES) is caught cleanly as LauncherError.
    nested_ptr = rel_dir / "generations" / f"nested-{'f' * 16}.json"
    nested_ptr.write_text("[" * 1500 + "]" * 1500, encoding="utf-8")
    with pytest.raises(
        errors.LauncherError,
        match=r"(corrupt generation pointer|unsupported generation pointer schema)",
    ):
        maintenance.read_active_generation(rel_dir, f"nested-{'f' * 16}")

    # Healthy proj_b pointer stays intact.
    ptr_b = rel_dir / "generations" / f"{gen0_b.name}.json"
    ptr_b_bytes = ptr_b.read_bytes()

    rc = cli.launch(["cleanup"], env=env, cwd=proj_b, data_dir=b_curr, platform="linux")
    assert rc == 0
    out = capsys.readouterr().out
    retired, preserve = _parse_cleanup_sections(out)

    # Healthy proj_b retired gen0 is cleanly reported in retired section.
    assert set(retired) == {str(gen0_b)}, retired
    # Both oversized pointers (64 MiB sparse and 4 KiB+ padded valid JSON) stay in preserve/verify.
    assert str(gen0_a) in preserve and "uncertain" in preserve[str(gen0_a)].lower()
    assert str(gen0_c) in preserve and "uncertain" in preserve[str(gen0_c)].lower()
    assert ptr_b.read_bytes() == ptr_b_bytes


@pytest.mark.parametrize(
    "mode",
    [
        "missing_cli",
        "ps_fails",
        "ps_bad_utf8",
        "inspect_fails",
        "inspect_bad_json",
        "inspect_truncated",
        "inspect_wrong_id",
        "inspect_empty_obj",
        "inspect_id_only",
        "inspect_bind_missing_source",
        "ps_timeout",
        "inspect_timeout",
    ],
)
def test_cleanup_report_only_reports_unknown_docker_and_stays_bounded_with_zero_fs_changes(
    tmp_path, capsys, mode
):
    b_curr = _make_bundle(tmp_path / "b-curr", version="0.3.3", git_sha="3" * 40)
    proj = tmp_path / "proj"
    manifest = _make_project(proj)
    xdg = tmp_path / "xdg"
    bin_dir = tmp_path / "fake-bin"
    env = {
        "XDG_DATA_HOME": str(xdg),
        "HOME": str(tmp_path),
        "PATH": str(bin_dir),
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
    capsys.readouterr()

    if mode == "missing_cli":
        bin_dir.mkdir(parents=True, exist_ok=True)
    elif mode == "ps_fails":
        _make_docker_stub(bin_dir, ps_rc=1, ps_stderr="Cannot connect to the Docker daemon\n")
    elif mode == "ps_bad_utf8":
        _make_docker_stub(bin_dir, ps_rc=0, ps_raw_bytes_hex="fffe0080\n".encode().hex())
    elif mode == "inspect_fails":
        _make_docker_stub(bin_dir, containers=[{"Id": "abc1234567890000"}], inspect_rc=1)
    elif mode == "inspect_bad_json":
        _make_docker_stub(bin_dir, containers=[{"Id": "abc1234567890000"}], inspect_raw_stdout="{bad")
    elif mode == "inspect_truncated":
        _make_docker_stub(
            bin_dir,
            containers=[{"Id": "abc1234567890000"}, {"Id": "def9876543210000"}],
            inspect_raw_stdout=json.dumps([{"Id": "abc1234567890000", "Mounts": []}]),
        )
    elif mode == "inspect_wrong_id":
        _make_docker_stub(
            bin_dir,
            containers=[{"Id": "abc1234567890000"}],
            inspect_raw_stdout=json.dumps([{"Id": "9999999999999999", "Mounts": []}]),
        )
    elif mode == "inspect_empty_obj":
        _make_docker_stub(
            bin_dir,
            containers=[{"Id": "abc1234567890000"}],
            inspect_raw_stdout=json.dumps([{}]),
        )
    elif mode == "inspect_id_only":
        full_id = "a" * 64
        _make_docker_stub(
            bin_dir,
            containers=[{"Id": full_id}],
            inspect_raw_stdout=json.dumps([{"Id": full_id}]),
        )
    elif mode == "inspect_bind_missing_source":
        _make_docker_stub(
            bin_dir,
            containers=[{"Id": "abc1234567890000"}],
            inspect_raw_stdout=json.dumps(
                [{"Id": "abc1234567890000", "State": {"Running": False}, "Mounts": [{"Type": "bind"}]}]
            ),
        )
    elif mode == "ps_timeout":
        _make_docker_stub(bin_dir, containers=[], ps_sleep_seconds=5.0)
        env["STRIIM_TEST_DOCKER_TIMEOUT"] = "0.25"
    elif mode == "inspect_timeout":
        _make_docker_stub(
            bin_dir,
            containers=[{"Id": "abc1234567890000"}],
            inspect_sleep_seconds=5.0,
        )
        env["STRIIM_TEST_DOCKER_TIMEOUT"] = "0.25"

    snap_before = _lstat_snapshot(xdg)
    t0 = time.monotonic()
    rc = cli.launch(["cleanup"], env=env, cwd=proj, data_dir=b_curr, platform="linux")
    elapsed = time.monotonic() - t0

    assert rc == 0
    assert elapsed < 3.0, f"cleanup took too long ({elapsed:.2f}s) in mode={mode}"
    out = capsys.readouterr().out
    retired, preserve = _parse_cleanup_sections(out)
    assert str(gen0) not in retired, "unknown Docker state must not appear in removal section"
    assert str(gen0) in preserve
    assert "docker: unknown" in preserve[str(gen0)], preserve[str(gen0)]
    assert _lstat_snapshot(xdg) == snap_before


def test_cleanup_accepts_legitimate_empty_or_nullable_docker_fields_as_none(tmp_path, capsys):
    """Positive control: legitimate empty or nullable Mounts/HostConfig
    fields still report `docker: none` (unlike ID-only records which report `unknown`)."""
    b_curr = _make_bundle(tmp_path / "b-curr", version="0.3.3", git_sha="3" * 40)
    proj = tmp_path / "proj"
    manifest = _make_project(proj)
    xdg = tmp_path / "xdg"
    bin_dir = tmp_path / "fake-bin"
    full_id = "b" * 64
    _make_docker_stub(
        bin_dir,
        containers=[
            {
                "Id": full_id,
                "State": {"Running": False},
                "Mounts": None,
                "HostConfig": {"Binds": None, "Mounts": None},
            }
        ],
    )
    env = {
        "XDG_DATA_HOME": str(xdg),
        "HOME": str(tmp_path),
        "PATH": f"{bin_dir}{os.pathsep}{os.environ.get('PATH', '')}",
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
    capsys.readouterr()

    rc = cli.launch(["cleanup"], env=env, cwd=proj, data_dir=b_curr, platform="linux")
    assert rc == 0
    out = capsys.readouterr().out
    retired, _preserve = _parse_cleanup_sections(out)
    assert str(gen0) in retired and "docker: none" in retired[str(gen0)]


def test_cleanup_report_only_never_hangs_on_fifo_lock_or_special_files(tmp_path):
    """Run cleanup inside a bounded child subprocess so a
    blocking FIFO open fails within the deadline instead of hanging forever; also verify exact
    bytes of known regular pointer files remain untouched."""
    b_curr = _make_bundle(tmp_path / "b-curr", version="0.3.3", git_sha="3" * 40)
    proj = tmp_path / "proj"
    manifest = _make_project(proj)
    xdg = tmp_path / "xdg"
    bin_dir = tmp_path / "fake-bin"
    _make_docker_stub(bin_dir, containers=[])
    env = {
        "XDG_DATA_HOME": str(xdg),
        "HOME": str(tmp_path),
        "PATH": f"{bin_dir}{os.pathsep}{os.environ.get('PATH', '')}",
        "PYTHONPATH": str(LAUNCHER_DIR),
        "PYTHONDONTWRITEBYTECODE": "1",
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

    lock_path = gen0.parent.parent / "leases" / f"{gen0.name}.lock"
    lock_path.unlink()
    os.mkfifo(lock_path)
    os.mkfifo(gen0 / "hanging.fifo")
    ptr_path = gen0.parent.parent / "generations" / f"{gen0.name}.json"

    snap_before = _lstat_snapshot(xdg)
    bytes_before = _regular_bytes_snapshot([ptr_path])

    child_code = (
        "import sys; from pathlib import Path; "
        "from striim_test_launcher import cli; "
        f"rc = cli.launch(['cleanup'], cwd=Path({str(proj)!r}), data_dir=Path({str(b_curr)!r}), platform='linux'); "
        "sys.exit(rc)"
    )
    try:
        res = subprocess.run(
            [sys.executable, "-c", child_code],
            env=env,
            capture_output=True,
            text=True,
            timeout=3.0,
        )
    except subprocess.TimeoutExpired as exc:
        pytest.fail(f"cleanup hung on FIFO past 3.0s deadline: {exc}")

    assert res.returncode == 0, res.stdout + res.stderr
    retired, preserve = _parse_cleanup_sections(res.stdout)
    assert str(gen0) not in retired
    assert str(gen0) in preserve
    assert "lease: unknown" in preserve[str(gen0)], preserve[str(gen0)]
    assert _lstat_snapshot(xdg) == snap_before
    assert _regular_bytes_snapshot([ptr_path]) == bytes_before


def test_cleanup_report_only_symlink_dotdot_xdg_matches_canonical_docker_bind(tmp_path, capsys):
    """Symlink followed by `..` in XDG_DATA_HOME still matches canonical Docker bind mounts."""
    b_curr = _make_bundle(tmp_path / "b-curr", version="0.3.3", git_sha="3" * 40)
    proj = tmp_path / "proj"
    manifest = _make_project(proj)

    real_xdg = tmp_path / "real-xdg"
    (real_xdg / "sub").mkdir(parents=True)
    alias = tmp_path / "alias"
    alias.symlink_to(real_xdg / "sub")
    xdg_via_dotdot = f"{alias}/.."

    bin_dir = tmp_path / "fake-bin"
    env = {
        "XDG_DATA_HOME": xdg_via_dotdot,
        "HOME": str(tmp_path),
        "PATH": f"{bin_dir}{os.pathsep}{os.environ.get('PATH', '')}",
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
    gen0_canonical = homes[0].resolve()
    assert cli.launch(["repair", "--targets", str(manifest)], env=env, cwd=proj, data_dir=b_curr, platform="linux") == 0
    capsys.readouterr()

    _make_docker_stub(
        bin_dir,
        containers=[
            {
                "Id": "fff6666666660000",
                "State": {"Running": False, "Status": "exited"},
                "Mounts": [
                    {
                        "Type": "bind",
                        "Source": str(gen0_canonical / "scripts"),
                        "Destination": "/scripts",
                    }
                ],
                "HostConfig": {"Binds": []},
                "Config": {"Labels": {}},
            }
        ],
    )
    snap_before = _lstat_snapshot(real_xdg)
    rc = cli.launch(["cleanup"], env=env, cwd=proj, data_dir=b_curr, platform="linux")
    assert rc == 0
    out = capsys.readouterr().out
    by_path = _parse_cleanup_report(out)
    assert len(by_path) == 1
    line = next(iter(by_path.values()))
    assert "docker: referenced (fff666666666, stopped)" in line, line
    assert _lstat_snapshot(real_xdg) == snap_before


# --- 5. macOS layout (unit-tested on every platform) & native Windows refusal ------------------------

def test_macos_layout_paths_with_spaces_repair_and_cleanup_on_linux(tmp_path, capsys):
    """macOS path logic, unit-tested on every platform."""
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

    assert cli.launch(
        ["repair", "--targets", str(manifest)],
        env=env,
        cwd=proj,
        data_dir=b_dir,
        platform="darwin",
    ) == 0
    gen1 = gen0.parent / f"{gen0.name}.g1"
    assert gen1.is_dir()
    capsys.readouterr()

    _make_docker_stub(
        bin_dir,
        containers=[
            {
                "Id": "abc1111111110000",
                "State": {"Running": False, "Status": "exited"},
                "Mounts": [{"Type": "bind", "Source": str(gen0 / "scripts/live"), "Destination": "/live"}],
                "HostConfig": {"Binds": []},
                "Config": {"Labels": {}},
            }
        ],
    )
    snap_before = _lstat_snapshot(fake_home)
    assert cli.launch(["cleanup"], env=env, cwd=proj, data_dir=b_dir, platform="darwin") == 0
    out = capsys.readouterr().out
    by_path = _parse_cleanup_report(out)
    assert "docker: referenced (abc111111111, stopped)" in by_path[str(gen0)]
    assert _lstat_snapshot(fake_home) == snap_before


@pytest.mark.parametrize(
    "argv",
    [["--version"], ["repair"], ["repair", "--fetch"], ["cleanup"], ["cleanup", "--dry-run"]],
)
def test_native_windows_refused_with_exit_2_for_all_phase3_commands(argv, tmp_path):
    with pytest.raises(errors.LauncherError, match="Windows") as exc:
        cli.launch(argv, env={}, cwd=tmp_path, platform="win32")
    assert exc.value.code == 2


# --- 6. CI workflows ------------------------------------------------------------------------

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
    assert "RUNNER_TEMP" in run
    assert "secrets." not in text


def test_disabled_pypi_trusted_publishing_workflow():
    pub_path = REPO / ".github" / "workflows" / "publish-pypi.yml"
    assert pub_path.is_file(), "disabled PyPI Trusted Publishing workflow is missing"
    text = pub_path.read_text(encoding="utf-8")
    wf = yaml.safe_load(text)
    triggers = wf[True]
    assert list(triggers.keys()) == ["workflow_dispatch"], triggers
    assert "secrets." not in text
    assert "pull_request_target" not in text
    assert "sdist" not in text.lower() or "no sdist" in text.lower() or "wheel only" in text.lower()
    uses = re.findall(r"^\s*-?\s*uses:\s*(\S+)", text, re.M)
    assert uses, "publish-pypi.yml must pin its actions"
    for ref in uses:
        assert re.fullmatch(r"[\w.-]+/[\w.-]+@[0-9a-f]{40}", ref), f"{ref} is not pinned to a commit SHA"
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


# --- 7. Customer docs -----------------------------------------------------------------------

def test_docs_cover_pip_route_without_packages_url_and_keep_editable_route():
    readme = (REPO / "README.md").read_text(encoding="utf-8")
    setup = (REPO / "docs" / "SET-UP-YOUR-OWN-REPO.md").read_text(encoding="utf-8")
    upgrading = (REPO / "docs" / "UPGRADING.md").read_text(encoding="utf-8")

    for name, text in (
        ("README.md", readme),
        ("docs/SET-UP-YOUR-OWN-REPO.md", setup),
        ("docs/UPGRADING.md", upgrading),
    ):
        assert "SLT_STRIIM_PACKAGES_URL" not in text, f"{name} must not promise dropped SLT_STRIIM_PACKAGES_URL"
        assert "report-only" in text.lower(), f"{name} must describe cleanup as report-only"

    for name, text in (("README.md", readme), ("docs/SET-UP-YOUR-OWN-REPO.md", setup)):
        assert "pip install" in text, name
        assert "SLT_STRIIM_DEPS_MANIFEST" in text, name
        assert "STRIIM_URL" in text, name
        assert "SLT_INFRA_OWNERSHIP=shared" in text, name
        assert "SLT_KEEP_SERVICES=1" in text, name
        assert "striim-test repair" in text, name
        assert "striim-test cleanup" in text, name
        assert "pip install -e \"git+https://" in text or "pip install -e 'git+https://" in text, (
            f"{name} must document the editable git one-liner"
        )
        assert "stateDir: .state" in text, name
        assert "Windows" in text, name
        assert "reuse" in text.lower() or "reuses" in text.lower(), name
        assert "detached" in text.lower() or "close" in text.lower(), name

    # Deleting by hand: the upgrade notes must not tell people to remove containers of an old release,
    # which may serve runs of the new one; they warn and point to the checks. The checks say what the
    # report leaves out and cover stopped containers and shared services.
    up, guide = (" ".join(t.split()) for t in (upgrading, setup))
    assert "Do not remove such a container just because" in up
    assert "(SET-UP-YOUR-OWN-REPO.md#clean-up-and-uninstall)" in up
    assert "It does not list the copies your installed release uses now" in guide
    assert "No container refers to it, running or stopped" in guide
    assert "Services are shared" in guide
    assert "inventory" in readme.lower() and "inventory" in setup.lower()


PIP_DOCS = (
    "README.md",
    "docs/SET-UP-YOUR-OWN-REPO.md",
    "docs/UPGRADING.md",
    "docs/TROUBLESHOOTING.md",
    "docs/internals/RELEASING.md",
)


@pytest.mark.parametrize("name", PIP_DOCS)
def test_docs_do_not_install_the_package_by_name_from_pypi(name):
    """The package is not on PyPI, so a `pip install` by name fails today and would install a
    stranger's package if the name were taken. Only a named index or a wheel folder may use it."""
    text = (REPO / name).read_text(encoding="utf-8")
    assert "not on PyPI" in " ".join(text.replace("*", "").split()), f"{name} must say the package is not on PyPI"
    for line in text.splitlines():
        command = line.strip()
        if re.match(r"(\S*/)?(pip|python\S* -m pip) install\b", command) and re.search(
            r"(?<!/)striim-testing-framework-utility(?!\.git)", command.split("git+https://")[0]
        ):
            assert "--index-url" in command or "--no-index" in command, f"{name}: {command}"


def _pip_troubleshooting_rows() -> list[str]:
    text = (REPO / "docs" / "TROUBLESHOOTING.md").read_text(encoding="utf-8")
    section = text.split("## Pip-installed `striim-test`\n", 1)[1].split("\n## ", 1)[0]
    rows = [r.split(" | ")[0].lstrip("| ") for r in section.splitlines() if r.startswith("| ")]
    return rows[1:]


def test_troubleshooting_quotes_messages_the_launcher_really_prints():
    """Each launcher message in the pip troubleshooting table is found in the launcher's source, so
    a reworded message cannot leave the table behind. pip's and Python's own messages are skipped."""
    import ast

    texts: list[str] = []
    for src in sorted((LAUNCHER_DIR / "striim_test_launcher").glob("*.py")):
        for node in ast.walk(ast.parse(src.read_text(encoding="utf-8"))):
            if isinstance(node, ast.JoinedStr):
                texts.append("".join(
                    v.value if isinstance(v, ast.Constant)
                    else _setting_name(v) for v in node.values
                ))
            elif isinstance(node, ast.Constant) and isinstance(node.value, str):
                texts.append(node.value)
    checked = 0
    for row in _pip_troubleshooting_rows():
        if row.startswith("pip") or "ModuleNotFoundError" in row or "disabled://" in row \
                or "infrastructure ownership" in row:        # the framework's own message
            continue
        for quoted in re.findall(r"``(.+?)``|`([^`]+)`", row):
            pieces = [p.strip(" ()'") for p in re.split("…", quoted[0] or quoted[1])]
            pieces = [p for p in pieces if len(p) > 3]
            assert any(all(p in t for p in pieces) for t in texts), f"no launcher message has {pieces}"
            checked += 1
    assert checked >= 10


def _setting_name(value) -> str:
    """The text an f-string field contributes when it is one of the launcher's setting names."""
    import ast

    from striim_test_launcher import striim_source

    if isinstance(value, ast.FormattedValue) and isinstance(value.value, ast.Name):
        found = getattr(striim_source, value.value.id, None)
        if isinstance(found, str):
            return found
        if value.value.id == "key":
            return striim_source.DEPS_MANIFEST_ENV
    return "\x00"


def test_documented_manifest_snippet_makes_a_manifest_the_launcher_accepts(tmp_path):
    from striim_test_launcher import striim_source

    text = (REPO / "docs" / "SET-UP-YOUR-OWN-REPO.md").read_text(encoding="utf-8")
    snippet = text.split("python3 - /path/to/installers <<'PY'\n", 1)[1].split("\nPY\n", 1)[0]
    folder = tmp_path / "installers"
    folder.mkdir()
    drivers = [
        "sqljdbc_6.0.8112.200_enu.tar.gz",
        "mysql-connector-java-8.0.30.zip",
        "vertica-jdbc-25.3.0-0.jar",
        "jmx_prometheus_javaagent-0.16.1.jar",
        "instantclient-basic-linux.x64-21.6.0.0.0dbru.zip",
    ]
    debs = [f"striim-{part}-5.4.2-Linux.deb" for part in ("dbms", "node", "agent", "samples")]
    for name in drivers + debs:
        (folder / name).write_bytes(name.encode())
    (folder / ".gitignore").write_text("*\n")          # as in a clone's deps folder
    (folder / "extra-lib").mkdir()
    # Run as documented: from the test repo, naming the folder. The printed export is absolute, and
    # nothing in the block leaves the repo, so the relative gold-targets.yaml after it still works.
    repo = tmp_path / "my tests"
    repo.mkdir()
    r = subprocess.run(
        [sys.executable, "-", "../installers"], input=snippet, cwd=repo, check=True,
        capture_output=True, text=True, timeout=30,
    )
    assert r.stdout == f"export SLT_STRIIM_DEPS_MANIFEST='{folder}/deps-manifest.json'\n"
    pip_guide = text.split("## Install with pip\n", 1)[1].split("\n## ", 1)[0]
    assert not re.search(r"^cd ", pip_guide, re.M), "a cd breaks the relative paths that follow"

    files = _minimal_framework_files()
    files["scripts/live/services/striim/deps.sha256"] = (
        "".join(f"{hashlib.sha256(n.encode()).hexdigest()}  {n}\n" for n in drivers).encode(), False
    )
    bundle = inventory.load_bundle(_make_bundle(tmp_path / "data", files))
    got = striim_source.read_and_validate_manifest(folder / "deps-manifest.json", bundle)
    assert set(got.digests) == set(drivers + debs)


@pytest.mark.git_checkout
def test_installed_wheel_repair_and_report_only_cleanup_end_to_end(tmp_path, macos_data_dir):
    """End-to-end subprocess test through the real wheel-installed ``striim-test`` console script."""
    out_dir = tmp_path / "dist"
    wheel = release.build_wheel(REPO, ref="HEAD", out_dir=out_dir, python=sys.executable)
    venv_dir = tmp_path / "clean venv"
    script = _install_wheel_offline_venv(wheel, venv_dir)
    consumer = tmp_path / "consumer repo"
    shutil.copytree(REPO / "templates" / "consumer-repo", consumer)
    xdg = macos_data_dir(tmp_path / "xdg data")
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

    # 4. Report-only cleanup with unreachable docker exits 0, reports unknown, makes zero changes.
    _make_docker_stub(bin_dir, ps_rc=1, ps_stderr="daemon down\n")
    snap = _lstat_snapshot(xdg)
    r_unk = subprocess.run(
        [str(script), "cleanup"],
        cwd=consumer,
        env=env,
        capture_output=True,
        text=True,
        timeout=60,
    )
    assert r_unk.returncode == 0, r_unk.stderr
    by_path_unk = _parse_cleanup_report(r_unk.stdout)
    assert str(gen0) in by_path_unk and "docker: unknown" in by_path_unk[str(gen0)]
    assert _lstat_snapshot(xdg) == snap

    # 5. Report-only cleanup with healthy docker (no containers) reports gen0 and makes zero changes.
    _make_docker_stub(bin_dir, containers=[])
    r_clean = subprocess.run(
        [str(script), "cleanup"],
        cwd=consumer,
        env=env,
        capture_output=True,
        text=True,
        timeout=60,
    )
    assert r_clean.returncode == 0, r_clean.stderr
    by_path_ok = _parse_cleanup_report(r_clean.stdout)
    assert str(gen0) in by_path_ok and "docker: none" in by_path_ok[str(gen0)]
    assert str(gen1) not in by_path_ok
    assert _lstat_snapshot(xdg) == snap
