"""Hermetic tests for the pip launcher core (extraction, verification, leases, binding, maintenance)."""
from __future__ import annotations

import gzip
import hashlib
import io
import json
import os
import stat
import subprocess
import sys
import tarfile
import time
import tomllib
from pathlib import Path

import pytest

REPO = Path(__file__).resolve().parents[1]
LAUNCHER_DIR = REPO / "launcher"
if str(LAUNCHER_DIR) not in sys.path:
    sys.path.insert(0, str(LAUNCHER_DIR))

from striim_test_launcher import cli, errors, inventory, lease, platform_paths, project_binding  # noqa: E402


# --- helpers --------------------------------------------------------------------------------

def _make_bundle(
    data_dir: Path,
    files: dict[str, tuple[bytes, bool]],
    *,
    version: str = "0.3.2",
    git_sha: str = "a" * 40,
    extra_tar_members: list[tuple[tarfile.TarInfo, bytes | None]] | None = None,
) -> Path:
    """Create a synthetic release bundle (payload.tar.gz, inventory.json, release.json)."""
    data_dir.mkdir(parents=True, exist_ok=True)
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
            for info, payload in extra_tar_members or []:
                tf.addfile(info, io.BytesIO(payload) if payload is not None else None)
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


def _minimal_framework_files() -> dict[str, tuple[bytes, bool]]:
    return {
        "LICENSE": (b"Apache-2.0\n", False),
        "scripts/cli/striim_test/__init__.py": (b'__version__ = "0.3.2"\n', False),
        "scripts/live/livetest/__init__.py": (b'__version__ = "0.3.2"\n', False),
        "scripts/live/livetest/plugin.py": (b"# marker\n", False),
        "scripts/live/services/striim/download-dependencies.sh": (b"#!/bin/sh\necho hi\n", True),
        "scripts/live/services/striim/images/striim/deps/.gitignore": (b"*\n", False),
        "scripts/live/services/striim/images/striim/deps/extra-lib/README.md": (b"extra\n", False),
        "scripts/live/services/striim/images/striim/files/entrypoint.sh": (b"#!/bin/sh\n", True),
        "scripts/integration/inttest/__init__.py": (b'__version__ = "0.3.2"\n', False),
        "scripts/integration/java/pom.xml": (b"<project/>\n", False),
    }


def _make_project(proj_dir: Path, *, state_dir: str | None = ".state", dotenv: str = "") -> Path:
    proj_dir.mkdir(parents=True, exist_ok=True)
    (proj_dir / "tests" / "live").mkdir(parents=True, exist_ok=True)
    lines = ["schemaVersion: 1", "targets: []", "suites:", "  live: tests/live"]
    if state_dir is not None:
        lines.append(f"stateDir: {state_dir}")
    manifest = proj_dir / "gold-targets.yaml"
    manifest.write_text("\n".join(lines) + "\n", encoding="utf-8")
    if dotenv:
        (proj_dir / ".env").write_text(dotenv, encoding="utf-8")
    return manifest


# --- packaging config sync ------------------------------------------------------------------

def test_launcher_pyproject_matches_clone_dependencies_and_excludes_framework_packages():
    root = tomllib.loads((REPO / "pyproject.toml").read_text(encoding="utf-8"))
    launcher = tomllib.loads((LAUNCHER_DIR / "pyproject.toml").read_text(encoding="utf-8"))
    for key in ("name", "version", "requires-python", "dependencies", "optional-dependencies"):
        assert launcher["project"][key] == root["project"][key], key
    assert launcher["project"]["scripts"] == {"striim-test": "striim_test_launcher.cli:main"}
    pkgs = launcher["tool"]["setuptools"]["packages"]["find"]["include"]
    assert pkgs == ["striim_test_launcher*"]
    for forbidden in ("livetest", "inttest", "striim_test"):
        assert not any(p.rstrip("*") == forbidden or p.startswith(f"{forbidden}.") for p in pkgs)


# --- platform and layout --------------------------------------------------------------------

def test_native_windows_is_refused_with_exit_2():
    with pytest.raises(errors.LauncherError) as exc:
        platform_paths.check_supported_platform(platform="win32", os_name="nt")
    assert exc.value.code == 2
    assert "Windows" in exc.value.message


def test_python_below_312_is_refused_with_exit_2():
    with pytest.raises(errors.LauncherError) as exc:
        platform_paths.check_python_version((3, 11, 9))
    assert exc.value.code == 2
    assert "3.12" in exc.value.message


def test_user_data_root_linux_and_macos_layouts(tmp_path):
    xdg = tmp_path / "xdg data"
    assert (
        platform_paths.user_data_root({"XDG_DATA_HOME": str(xdg)}, platform="linux")
        == xdg / "striim-test"
    )
    home = tmp_path / "user home"
    assert (
        platform_paths.user_data_root({"HOME": str(home)}, platform="linux")
        == home / ".local" / "share" / "striim-test"
    )
    assert (
        platform_paths.user_data_root({"HOME": str(home)}, platform="darwin")
        == home / "Library" / "Application Support" / "striim-test"
    )
    with pytest.raises(errors.LauncherError, match="absolute"):
        platform_paths.user_data_root({"XDG_DATA_HOME": "relative/xdg"}, platform="linux")


# --- pre-extraction archive safety ----------------------------------------------------------

@pytest.mark.parametrize(
    "bad_name",
    ["/etc/passwd", "../escape.py", "a/../b.py", "a\\b.py", "C:drive.py", "./lead.py", "a//b.py"],
)
def test_unsafe_archive_member_names_refused_before_extraction(tmp_path, bad_name):
    info = tarfile.TarInfo(name=bad_name)
    info.size = 1
    info.mode = 0o644
    info.type = tarfile.REGTYPE
    data_dir = _make_bundle(
        tmp_path / "data", _minimal_framework_files(), extra_tar_members=[(info, b"x")]
    )
    bundle = inventory.load_bundle(data_dir)
    # Include bad_name in the inventory map passed to validate_payload_archive so ONLY
    # path validation (never "unlisted") can reject it.
    entries_with_bad = dict(bundle.entries)
    entries_with_bad[bad_name] = inventory.InventoryEntry(
        path=bad_name,
        sha256=hashlib.sha256(b"x").hexdigest(),
        executable=False,
    )
    with pytest.raises(
        errors.LauncherError, match=r"(unsafe|absolute|non-canonical|traversal)"
    ):
        inventory.validate_payload_archive(bundle.payload_path, entries_with_bad)

    work_dir = tmp_path / "work" / "proj"
    with pytest.raises(
        errors.LauncherError, match=r"(unsafe|absolute|non-canonical|traversal)"
    ):
        inventory.extract_working_copy(bundle, work_dir)
    assert not work_dir.exists()


@pytest.mark.parametrize("kind", [tarfile.SYMTYPE, tarfile.LNKTYPE])
def test_links_in_payload_archive_refused(tmp_path, kind):
    info = tarfile.TarInfo(name="scripts/live/evil_link")
    info.type = kind
    info.linkname = "LICENSE"
    data_dir = _make_bundle(
        tmp_path / "data", _minimal_framework_files(), extra_tar_members=[(info, None)]
    )
    bundle = inventory.load_bundle(data_dir)
    with pytest.raises(errors.LauncherError, match="link"):
        inventory.extract_working_copy(bundle, tmp_path / "work" / "proj")


def test_duplicate_and_case_colliding_archive_entries_refused(tmp_path):
    dup = tarfile.TarInfo(name="LICENSE")
    dup.size = 11
    dup.mode = 0o644
    dup.type = tarfile.REGTYPE
    data_dir = _make_bundle(
        tmp_path / "data-dup",
        _minimal_framework_files(),
        extra_tar_members=[(dup, b"Apache-2.0\n")],
    )
    bundle = inventory.load_bundle(data_dir)
    with pytest.raises(errors.LauncherError, match="duplicate"):
        inventory.extract_working_copy(bundle, tmp_path / "work-dup" / "proj")

    files = dict(_minimal_framework_files())
    files["scripts/live/livetest/Case.py"] = (b"a = 1\n", False)
    files["scripts/live/livetest/case.py"] = (b"a = 2\n", False)
    data_dir2 = _make_bundle(tmp_path / "data-case", files)
    with pytest.raises(errors.LauncherError, match="case-colliding"):
        inventory.load_bundle(data_dir2)


def test_corrupted_payload_digest_refused(tmp_path):
    data_dir = _make_bundle(tmp_path / "data", _minimal_framework_files())
    (data_dir / "payload.tar.gz").write_bytes((data_dir / "payload.tar.gz").read_bytes() + b"x")
    with pytest.raises(errors.LauncherError, match="digest mismatch"):
        inventory.load_bundle(data_dir)


# --- extraction, interrupted staging, tampering, bytecode, census allowlist -----------------

def test_interrupted_extraction_staging_dir_is_ignored_and_fresh_extract_succeeds(tmp_path):
    data_dir = _make_bundle(tmp_path / "data", _minimal_framework_files())
    bundle = inventory.load_bundle(data_dir)
    work_root = tmp_path / "work"
    work_dir = work_root / "proj-abc"
    stale_staging = work_root / ".staging-proj-abc-99999-deadbeef"
    stale_staging.mkdir(parents=True)
    (stale_staging / "partial.txt").write_text("interrupted")

    inventory.extract_working_copy(bundle, work_dir)
    assert work_dir.is_dir()
    assert not (work_dir / "partial.txt").exists()
    assert bool((work_dir / "scripts/live/services/striim/download-dependencies.sh").stat().st_mode & 0o111)
    assert not bool((work_dir / "LICENSE").stat().st_mode & 0o111)
    inventory.verify_working_copy(work_dir, bundle)


def test_tampered_file_changed_mode_missing_file_and_stray_pyc_fail_naming_repair(tmp_path):
    data_dir = _make_bundle(tmp_path / "data", _minimal_framework_files())
    bundle = inventory.load_bundle(data_dir)
    work_dir = tmp_path / "work" / "proj"
    inventory.extract_working_copy(bundle, work_dir)

    # 1. Tampered file content
    target = work_dir / "scripts/live/livetest/plugin.py"
    orig = target.read_bytes()
    target.write_bytes(orig + b"# tampered\n")
    with pytest.raises(errors.LauncherError) as exc:
        inventory.verify_working_copy(work_dir, bundle)
    assert exc.value.code == 2
    assert "striim-test repair" in exc.value.message
    assert "plugin.py" in exc.value.message
    target.write_bytes(orig)

    # 2. Stray .pyc / __pycache__
    pycache = work_dir / "scripts/live/livetest/__pycache__"
    pycache.mkdir()
    (pycache / "plugin.cpython-312.pyc").write_bytes(b"\x00\x00")
    with pytest.raises(errors.LauncherError) as exc:
        inventory.verify_working_copy(work_dir, bundle)
    assert exc.value.code == 2
    assert "bytecode" in exc.value.message
    assert "striim-test repair" in exc.value.message
    (pycache / "plugin.cpython-312.pyc").unlink()
    pycache.rmdir()

    # 3. Executable bit change
    sh = work_dir / "scripts/live/services/striim/download-dependencies.sh"
    sh.chmod(0o644)
    with pytest.raises(errors.LauncherError) as exc:
        inventory.verify_working_copy(work_dir, bundle)
    assert "executable bit" in exc.value.message and "striim-test repair" in exc.value.message
    sh.chmod(0o755)

    # 4. Missing file
    lic = work_dir / "LICENSE"
    lic_bytes = lic.read_bytes()
    lic.unlink()
    with pytest.raises(errors.LauncherError) as exc:
        inventory.verify_working_copy(work_dir, bundle)
    assert "missing file" in exc.value.message and "striim-test repair" in exc.value.message
    lic.write_bytes(lic_bytes)

    # Clean again
    inventory.verify_working_copy(work_dir, bundle)


def test_census_allowlist_accepts_declared_generated_outputs_and_rejects_everything_else(tmp_path):
    data_dir = _make_bundle(tmp_path / "data", _minimal_framework_files())
    bundle = inventory.load_bundle(data_dir)
    work_dir = tmp_path / "work" / "proj"
    inventory.extract_working_copy(bundle, work_dir)

    # Every declared census output is accepted.
    (work_dir / "scripts/integration/java/.int-harness-build.lock").write_text("")
    tdir = work_dir / "scripts/integration/java/target"
    (tdir / "classes").mkdir(parents=True)
    (tdir / "classes" / "Main.class").write_bytes(b"class")
    (tdir / "inttest-harness.jar").write_bytes(b"jar")
    (tdir / "original-inttest-harness.jar").write_bytes(b"jar")
    (tdir / "inttest-harness.jar.sources").write_text("pom.xml\n")
    deps = work_dir / "scripts/live/services/striim/images/striim/deps"
    (deps / "striim-node-5.4.2-Linux.deb").write_bytes(b"deb")
    (deps / "vertica-jdbc-25.3.0-0.jar").write_bytes(b"jar")
    (deps / "terajdbc-20.00.00.46.jar").write_bytes(b"jar")
    files_dir = work_dir / "scripts/live/services/striim/images/striim/files"
    (files_dir / "slt-installer-identity.json").write_text("{}\n")
    (files_dir / "slt-optional-jars.json").write_text("{}\n")

    inventory.verify_working_copy(work_dir, bundle, allow_generated=True)

    # Unexpected jar in target/ (root and nested), unexpected jar in deps/, extra-lib jar,
    # leftover staging file, checkout-only file, symlink at allowed path -> ALL refused.
    bad_cases = [
        (tdir / "unexpected.jar", "file"),
        (tdir / "classes" / "nested.jar", "file"),
        (deps / "unexpected.jar", "file"),
        (deps / "extra-lib" / "injected.jar", "file"),
        (deps / ".striim-node-5.4.2-Linux.deb.staging-123", "file"),
        (work_dir / "scripts/live/services/striim/.slt-sha256-verified.json", "file"),
        (work_dir / "scripts/live/.slt-provision-registry.json", "file"),
        (files_dir / "slt-installer-identity.json", "symlink"),
    ]
    for path, kind in bad_cases:
        saved = path.read_bytes() if path.is_file() and not path.is_symlink() else None
        if kind == "symlink":
            path.unlink()
            path.symlink_to(work_dir / "LICENSE")
        else:
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_bytes(b"bad")
        try:
            with pytest.raises(errors.LauncherError, match="striim-test repair"):
                inventory.verify_working_copy(work_dir, bundle, allow_generated=True)
        finally:
            if path.is_symlink() or path.exists():
                path.unlink()
            if saved is not None:
                path.write_bytes(saved)


# --- leases and concurrency (real processes, real flock, exec survival) ---------------------

def test_lease_survives_exec_and_blocks_overlapping_launch_naming_holder(tmp_path):
    lock_path = tmp_path / "leases" / "proj.lock"
    work_dir = tmp_path / "work" / "proj"
    ready_file = tmp_path / "child-execd.pid"

    holder_script = f"""
import os, sys
from pathlib import Path
sys.path.insert(0, {str(LAUNCHER_DIR)!r})
from striim_test_launcher.lease import WorkingCopyLease
lease = WorkingCopyLease.acquire(Path({str(lock_path)!r}), Path({str(work_dir)!r}), timeout=2.0, command=["run"])
lease.prepare_for_exec()
os.execve(
    sys.executable,
    [sys.executable, "-c", "import os, time; open({str(ready_file)!r}, 'w').write(str(os.getpid())); time.sleep(2.5)"],
    os.environ,
)
"""
    proc = subprocess.Popen([sys.executable, "-c", holder_script])
    try:
        deadline = time.monotonic() + 5.0
        while not ready_file.is_file() and time.monotonic() < deadline:
            time.sleep(0.05)
        assert ready_file.is_file(), "holder child did not exec in time"
        exec_pid = ready_file.read_text().strip()
        assert int(exec_pid) == proc.pid

        t0 = time.monotonic()
        with pytest.raises(errors.LauncherError) as exc:
            lease.WorkingCopyLease.acquire(lock_path, work_dir, timeout=0.35)
        elapsed = time.monotonic() - t0
        assert elapsed >= 0.3
        assert exc.value.code == 2
        assert f"pid {exec_pid}" in exc.value.message
        assert "started " in exc.value.message
    finally:
        proc.wait(timeout=10)

    # Once the exec'd child exits, the lease is immediately available.
    with lease.WorkingCopyLease.acquire(lock_path, work_dir, timeout=1.0):
        pass


def test_two_first_launches_at_once_serialize_cleanly(tmp_path):
    data_dir = _make_bundle(tmp_path / "data", _minimal_framework_files())
    bundle = inventory.load_bundle(data_dir)
    proj = _make_project(tmp_path / "proj")
    xdg = tmp_path / "xdg"
    rec1 = tmp_path / "rec1.json"
    rec2 = tmp_path / "rec2.json"

    def _child_script(rec_path: Path) -> str:
        return f"""
import json, sys, time
from pathlib import Path
sys.path.insert(0, {str(LAUNCHER_DIR)!r})
from striim_test_launcher.cli import launch
def _hold(py, argv, env):
    t0 = time.monotonic()
    time.sleep(0.45)
    t1 = time.monotonic()
    Path({str(rec_path)!r}).write_text(json.dumps({{"start": t0, "end": t1, "home": env["SLT_FRAMEWORK_HOME"]}}))
    return 0
rc = launch(
    ["list", "--targets", {str(proj)!r}],
    env={{"XDG_DATA_HOME": {str(xdg)!r}, "STRIIM_TEST_LEASE_TIMEOUT": "10"}},
    cwd=Path({str(tmp_path)!r}),
    data_dir=Path({str(data_dir)!r}),
    exec_fn=_hold,
)
raise SystemExit(rc)
"""

    p1 = subprocess.Popen([sys.executable, "-c", _child_script(rec1)], stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
    p2 = subprocess.Popen([sys.executable, "-c", _child_script(rec2)], stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
    o1, e1 = p1.communicate(timeout=20)
    o2, e2 = p2.communicate(timeout=20)
    assert p1.returncode == 0, e1
    assert p2.returncode == 0, e2

    r1 = json.loads(rec1.read_text(encoding="utf-8"))
    r2 = json.loads(rec2.read_text(encoding="utf-8"))
    assert r1["home"] == r2["home"]
    # Execution intervals inside the exclusive lease must not overlap.
    assert r1["end"] <= r2["start"] + 0.02 or r2["end"] <= r1["start"] + 0.02, (r1, r2)

    work_dirs = list((xdg / "striim-test").glob("*/work/*"))
    assert len(work_dirs) == 1
    work_dir = work_dirs[0]
    assert work_dir.resolve() == Path(r1["home"]).resolve()
    assert not list(work_dir.parent.glob(".staging-*"))
    assert (work_dir / "LICENSE").is_file()
    assert (work_dir / "scripts/live/livetest/plugin.py").is_file()
    inventory.verify_working_copy(work_dir, bundle, allow_generated=False)


def test_two_projects_get_distinct_working_copies_and_different_installers_change_key(tmp_path):
    data_dir = _make_bundle(tmp_path / "data", _minimal_framework_files())
    p_a = _make_project(tmp_path / "proj A")
    p_b = _make_project(tmp_path / "proj B")
    xdg = tmp_path / "xdg with spaces"
    seen: list[dict] = []

    def capture(py, argv, env):
        seen.append({"argv": argv, "env": env})
        return 0

    for manifest in (p_a, p_b):
        rc = cli.launch(
            ["list", "--targets", str(manifest)],
            env={"XDG_DATA_HOME": str(xdg)},
            cwd=tmp_path,
            data_dir=data_dir,
            exec_fn=capture,
        )
        assert rc == 0

    home_a = seen[0]["env"]["SLT_FRAMEWORK_HOME"]
    home_b = seen[1]["env"]["SLT_FRAMEWORK_HOME"]
    assert home_a != home_b
    assert Path(home_a).is_dir() and Path(home_b).is_dir()

    # Different installer manifest -> different working copy for the same project.
    m1 = tmp_path / "deps1.json"
    m2 = tmp_path / "deps2.json"
    m1.write_text('{"schemaVersion": 1, "directory": ".", "sha256": {"a": "' + "1" * 64 + '"}}\n')
    m2.write_text('{"schemaVersion": 1, "directory": ".", "sha256": {"a": "' + "2" * 64 + '"}}\n')
    for m in (m1, m2):
        rc = cli.launch(
            ["list", "--targets", str(p_a)],
            env={"XDG_DATA_HOME": str(xdg), "SLT_STRIIM_DEPS_MANIFEST": str(m)},
            cwd=tmp_path,
            data_dir=data_dir,
            exec_fn=capture,
        )
        assert rc == 0
    assert seen[2]["env"]["SLT_FRAMEWORK_HOME"] != seen[3]["env"]["SLT_FRAMEWORK_HOME"]
    assert seen[2]["env"]["SLT_FRAMEWORK_HOME"] != home_a


# --- project binding, conflicts, protected paths, maintenance entry points ------------------

@pytest.mark.parametrize(
    "argv",
    [
        ["list"],
        ["run"],
        ["doctor"],
        ["service", "live", "start", "postgres"],
        ["service", "integration", "stop", "all"],
        ["ledger", "replay", "some.json"],
        ["preflight"],
    ],
)
def test_project_commands_require_targets_or_gold_targets(tmp_path, argv):
    data_dir = _make_bundle(tmp_path / "data", _minimal_framework_files())
    with pytest.raises(errors.LauncherError) as exc:
        cli.launch(
            argv,
            env={"XDG_DATA_HOME": str(tmp_path / "xdg")},
            cwd=tmp_path,
            data_dir=data_dir,
            exec_fn=lambda *a: 0,
        )
    assert exc.value.code == 2
    assert "--targets" in exc.value.message and "GOLD_TARGETS" in exc.value.message


@pytest.mark.parametrize("bad_state", [None, "./.state", "${STATE_DIR}", "/tmp/custom", "state"])
def test_manifest_requires_literal_state_dir_dot_state(tmp_path, bad_state):
    data_dir = _make_bundle(tmp_path / "data", _minimal_framework_files())
    manifest = _make_project(tmp_path / "proj", state_dir=bad_state)
    with pytest.raises(errors.LauncherError) as exc:
        cli.launch(
            ["list", "--targets", str(manifest)],
            env={"XDG_DATA_HOME": str(tmp_path / "xdg")},
            cwd=tmp_path,
            data_dir=data_dir,
            exec_fn=lambda *a: 0,
        )
    assert exc.value.code == 2
    assert "stateDir: .state" in exc.value.message


def test_conflicting_framework_home_in_env_or_project_dotenv_refused_before_overwrite(tmp_path):
    data_dir = _make_bundle(tmp_path / "data", _minimal_framework_files())
    other_clone = tmp_path / "other-clone"
    other_clone.mkdir()
    proj = _make_project(tmp_path / "proj")
    xdg = tmp_path / "xdg"

    # Conflicting env value
    with pytest.raises(errors.LauncherError) as exc:
        cli.launch(
            ["list", "--targets", str(proj)],
            env={"XDG_DATA_HOME": str(xdg), "SLT_FRAMEWORK_HOME": str(other_clone)},
            cwd=tmp_path,
            data_dir=data_dir,
            exec_fn=lambda *a: 0,
        )
    assert exc.value.code == 2
    assert "SLT_FRAMEWORK_HOME" in exc.value.message and "environment" in exc.value.message

    # Conflicting project .env value
    proj2 = _make_project(tmp_path / "proj2", dotenv=f"SLT_FRAMEWORK_HOME={other_clone}\n")
    with pytest.raises(errors.LauncherError) as exc:
        cli.launch(
            ["list", "--targets", str(proj2)],
            env={"XDG_DATA_HOME": str(xdg)},
            cwd=tmp_path,
            data_dir=data_dir,
            exec_fn=lambda *a: 0,
        )
    assert exc.value.code == 2
    assert "SLT_FRAMEWORK_HOME" in exc.value.message and str(proj2.parent / ".env") in exc.value.message


def test_case_records_default_relative_resolution_and_protected_path_refusal(tmp_path):
    data_dir = _make_bundle(tmp_path / "data", _minimal_framework_files())
    proj = _make_project(tmp_path / "proj with spaces")
    xdg = tmp_path / "xdg"
    caller_cwd = tmp_path / "caller dir"
    caller_cwd.mkdir()
    captured = []

    def capture(py, argv, env):
        captured.append((argv, env))
        return 0

    # Default case records -> <project>/.local-evidence/case-records
    cli.launch(
        ["list", "--targets", str(proj)],
        env={"XDG_DATA_HOME": str(xdg)},
        cwd=caller_cwd,
        data_dir=data_dir,
        exec_fn=capture,
    )
    work_dir = Path(captured[-1][1]["SLT_FRAMEWORK_HOME"])
    assert captured[-1][1]["SLT_CASE_RECORDS"] == str(
        (proj.parent / ".local-evidence" / "case-records").resolve()
    )
    assert captured[-1][1]["PYTHONDONTWRITEBYTECODE"] == "1"
    assert captured[-1][1]["SLT_PROJECT_ROOT"] == str(proj.parent.resolve())
    assert captured[-1][1]["GOLD_TARGETS"] == str(proj.resolve())
    assert captured[-1][1]["PYTHONPATH"].split(os.pathsep)[:3] == [
        str((work_dir / "scripts/cli").resolve()),
        str((work_dir / "scripts/live").resolve()),
        str((work_dir / "scripts/integration").resolve()),
    ]

    # Relative SLT_CASE_RECORDS resolved against caller_cwd
    cli.launch(
        ["list", "--targets", str(proj)],
        env={"XDG_DATA_HOME": str(xdg), "SLT_CASE_RECORDS": "rel-records/out"},
        cwd=caller_cwd,
        data_dir=data_dir,
        exec_fn=capture,
    )
    assert captured[-1][1]["SLT_CASE_RECORDS"] == str((caller_cwd / "rel-records/out").resolve())

    # SLT_CASE_RECORDS inside working copy or payload data_dir -> refused
    for bad in (work_dir / "records", data_dir / "records"):
        with pytest.raises(errors.LauncherError, match="SLT_CASE_RECORDS"):
            cli.launch(
                ["list", "--targets", str(proj)],
                env={"XDG_DATA_HOME": str(xdg), "SLT_CASE_RECORDS": str(bad)},
                cwd=caller_cwd,
                data_dir=data_dir,
                exec_fn=capture,
            )

    # Ledger path inside working copy or payload data_dir -> refused
    for bad in (work_dir / "bad.json", data_dir / "bad.json"):
        with pytest.raises(errors.LauncherError, match="ledger path"):
            cli.launch(
                ["ledger", "replay", str(bad), "--targets", str(proj)],
                env={"XDG_DATA_HOME": str(xdg)},
                cwd=caller_cwd,
                data_dir=data_dir,
                exec_fn=capture,
            )


def test_maintenance_entry_points_dispatch_to_working_copy_modules(tmp_path):
    data_dir = _make_bundle(tmp_path / "data", _minimal_framework_files())
    proj = _make_project(tmp_path / "my project")
    xdg = tmp_path / "my xdg"
    caller_cwd = tmp_path / "caller"
    caller_cwd.mkdir()
    ledger_rel = "ledgers/run1.json"
    captured = []

    def capture(py, argv, env):
        captured.append((argv, env))
        return 0

    cases = [
        (
            ["service", "live", "--targets", str(proj), "start", "postgres"],
            ["-P", "-m", "livetest.cli", "start", "postgres"],
        ),
        (
            ["service", "integration", "stop", "all", "--targets", str(proj)],
            ["-P", "-m", "inttest.cli", "stop", "all"],
        ),
        (
            ["ledger", "replay", ledger_rel, "--targets", str(proj)],
            ["-P", "-m", "livetest.ownership", "replay", str((caller_cwd / ledger_rel).resolve())],
        ),
        (
            ["preflight", "--targets", str(proj), "--teardown"],
            ["-P", "-m", "livetest.preflight", "--teardown"],
        ),
    ]
    for argv_in, want_tail in cases:
        rc = cli.launch(
            argv_in,
            env={"XDG_DATA_HOME": str(xdg), "STRIIM_URL": "http://127.0.0.1:9"},
            cwd=caller_cwd,
            data_dir=data_dir,
            exec_fn=capture,
        )
        assert rc == 0
        got_argv, got_env = captured[-1]
        assert got_argv == [sys.executable, *want_tail]
        assert got_env["SLT_STATE_DIR"] == str((proj.parent / ".state").resolve())
        assert (proj.parent / ".state").is_dir()
        assert got_env["GOLD_TARGETS"] == str(proj.resolve())
        assert got_env["SLT_PROJECT_ROOT"] == str(proj.parent.resolve())
        assert got_env["PYTHONDONTWRITEBYTECODE"] == "1"


def test_external_overrides_passed_through_unchanged(tmp_path):
    data_dir = _make_bundle(tmp_path / "data", _minimal_framework_files())
    proj = _make_project(tmp_path / "proj")
    ext_svc = tmp_path / "ext-services"
    ext_svc.mkdir()
    captured = []

    rc = cli.launch(
        ["list", "--targets", str(proj)],
        env={"XDG_DATA_HOME": str(tmp_path / "xdg"), "SLT_SERVICES_DIR": str(ext_svc)},
        cwd=tmp_path,
        data_dir=data_dir,
        exec_fn=lambda py, argv, env: captured.append(env) or 0,
    )
    assert rc == 0
    assert captured[0]["SLT_SERVICES_DIR"] == str(ext_svc)


# --- help text ------------------------------------------------------------------------------

def _described_options(help_text: str) -> set[str]:
    """The options the help explains: those starting a line under ``options:``/``arguments:``."""
    import re

    return set(re.findall(r"^  (--[a-z-]+|-h)", help_text, re.M))


def test_help_explains_every_framework_option_and_shows_how_to_pass_a_project():
    """The launcher prints its own help before any working copy exists, so it must explain each
    option the framework's own parsers accept."""
    import argparse

    from striim_test import cli as framework_cli
    from striim_test_launcher import cli

    subparsers = next(
        a for a in framework_cli.build_parser()._actions if isinstance(a, argparse._SubParsersAction)
    )
    for command, parser in subparsers.choices.items():
        want = {o for a in parser._actions for o in a.option_strings if o.startswith("--")} - {"--help"}
        missing = want - _described_options(cli._SUB_HELP[command])
        assert not missing, f"striim-test {command} --help does not explain {sorted(missing)}"
    for command in cli._ALL_COMMANDS:
        assert f"  {command} " in cli._TOP_HELP
        assert f"usage: striim-test {command}" in cli._SUB_HELP[command]
    assert "gold-targets.yaml" in cli._TOP_HELP
    assert {"--tests", "--teardown", "--restart-app-nodes"} <= _described_options(cli._SUB_HELP["preflight"])
    assert "--force" in _described_options(cli._SUB_HELP["service"])
