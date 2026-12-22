"""Release wheel build/validation, clean-venv acceptance, A-targets-B, and clone parity."""
from __future__ import annotations

import importlib.util
import json
import os
import re
import shlex
import shutil
import stat
import subprocess
import sys
import sysconfig
import tarfile
import time
import venv
import zipfile
from pathlib import Path

import pytest

REPO = Path(__file__).resolve().parents[1]
UNSUPPORTED_REF = "v0.3.2"      # the last release without the launcher

_spec = importlib.util.spec_from_file_location("release", REPO / "tools" / "release.py")
release = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(release)


# --- helpers --------------------------------------------------------------------------------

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
    """Create a fresh venv outside the checkout, link third-party runtime deps from the
    current venv (excluding any editable/framework packages), and install the built wheel
    with pip offline so pip itself generates the console script from entry_points.txt."""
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
    assert install.returncode == 0, f"pip install failed:\n{install.stdout}\n{install.stderr}"
    script = venv_dir / "bin" / "striim-test"
    assert script.is_file(), f"pip did not generate console script at {script}"
    return script


@pytest.fixture(scope="module")
def built_wheel(tmp_path_factory):
    """Build the real launcher wheel once from a clean git archive of HEAD."""
    check = subprocess.run(
        ["git", "-C", str(REPO), "rev-parse", "--verify", "--quiet", "HEAD^{commit}"],
        capture_output=True,
        text=True,
        timeout=30,
    )
    if check.returncode != 0:
        pytest.skip("needs a git checkout with HEAD")
    out_dir = tmp_path_factory.mktemp("wheel-dist")
    return release.build_wheel(REPO, ref="HEAD", out_dir=out_dir, python=sys.executable)


@pytest.fixture(scope="module")
def installed_cli(built_wheel, tmp_path_factory):
    """Install the built wheel into a fresh venv outside the worktree."""
    venv_dir = tmp_path_factory.mktemp("clean venv") / "venv"
    script = _install_wheel_offline_venv(built_wheel, venv_dir)
    # Confirm the installed venv has NO livetest, inttest, or striim_test on sys.path.
    py = venv_dir / "bin" / "python"
    probe = subprocess.run(
        [
            str(py),
            "-c",
            "import importlib.util; "
            "assert importlib.util.find_spec('striim_test_launcher') is not None; "
            "assert all(importlib.util.find_spec(m) is None for m in ('livetest', 'inttest', 'striim_test'))",
        ],
        env=_clean_sub_env(),
        capture_output=True,
        text=True,
        timeout=30,
    )
    assert probe.returncode == 0, probe.stderr
    return script


# --- release wheel build & validation -------------------------------------------------------

@pytest.mark.git_checkout
def test_release_build_produces_validated_wheel_only_and_excludes_tests(built_wheel):
    assert built_wheel.suffix == ".whl"
    siblings = list(built_wheel.parent.iterdir())
    assert siblings == [built_wheel], f"expected wheel only, got {siblings}"

    commit = subprocess.check_output(
        ["git", "-C", str(REPO), "rev-parse", "HEAD"], text=True, timeout=30
    ).strip()
    meta = release.validate_wheel(built_wheel, expected_commit=commit)
    assert meta["builtFrom"] == "release"
    assert meta["gitSha"] == commit

    with zipfile.ZipFile(built_wheel, "r") as zf:
        inv = json.loads(zf.read("striim_test_launcher/_data/inventory.json").decode("utf-8"))
        paths = {e["path"] for e in inv["entries"]}
    assert "scripts/live/livetest/plugin.py" in paths
    assert "scripts/live/livetest/paths.py" in paths
    assert "scripts/live/livetest/_provenance.py" in paths
    assert "tools/python/striim_api.py" in paths
    assert any(p.startswith("scripts/live/regression/") and p.endswith("/test.yaml") for p in paths)
    assert any(p.startswith("scripts/integration/regression/") and p.endswith("/test.yaml") for p in paths)
    assert not any("/tests/" in p or p.startswith("tests/") for p in paths)
    assert "scripts/live/conftest.py" not in paths
    assert "scripts/integration/conftest.py" not in paths
    assert not any(p.endswith((".deb", ".jar", ".zip", ".tar.gz", ".pyc")) for p in paths)


@pytest.mark.git_checkout
def test_unsupported_ref_fails_before_writing_any_artifact(tmp_path):
    out_dir = tmp_path / "never-created"
    rc = release.main(
        ["--repo", str(REPO), "--build-wheel", "--ref", UNSUPPORTED_REF, "--out-dir", str(out_dir)]
    )
    assert rc == 2
    assert not out_dir.exists()


@pytest.mark.git_checkout
def test_validate_wheel_rejects_stray_top_level_package(built_wheel, tmp_path):
    bad = tmp_path / built_wheel.name
    with zipfile.ZipFile(built_wheel, "r") as src, zipfile.ZipFile(bad, "w") as dst:
        for item in src.infolist():
            dst.writestr(item, src.read(item))
        dst.writestr("livetest/__init__.py", b"")
    with pytest.raises(release.Refused, match="top-level package"):
        release.validate_wheel(bad)


# --- acceptance test: consumer template in fresh venv outside worktree ----------------------

@pytest.mark.git_checkout
def test_wheel_acceptance_consumer_template_list_and_doctor(installed_cli, tmp_path, macos_data_dir):
    consumer = tmp_path / "my consumer repo"
    shutil.copytree(REPO / "templates" / "consumer-repo", consumer)
    xdg = macos_data_dir(tmp_path / "xdg data dir")
    locks = tmp_path / "slt locks"
    # Unset PYTHONDONTWRITEBYTECODE so only the launcher's own suppression prevents .pyc writes.
    env = _clean_sub_env({"XDG_DATA_HOME": str(xdg), "SLT_LOCK_DIR": str(locks)})
    env.pop("PYTHONDONTWRITEBYTECODE", None)
    assert "PYTHONDONTWRITEBYTECODE" not in env

    r_list = subprocess.run(
        [str(installed_cli), "list", "--targets", "gold-targets.yaml"],
        cwd=consumer,
        env=env,
        capture_output=True,
        text=True,
        timeout=60,
    )
    assert r_list.returncode == 0, f"stdout:\n{r_list.stdout}\nstderr:\n{r_list.stderr}"
    assert "orders-cdc" in r_list.stdout

    # Working copy extracted with zero bytecode files.
    work_dirs = list((xdg / "striim-test").glob("*/work/*"))
    assert len(work_dirs) == 1
    assert not list(work_dirs[0].rglob("*.pyc"))
    assert not list(work_dirs[0].rglob("__pycache__"))

    # Doctor gets past provenance and reports missing Striim / Docker.
    r_doc = subprocess.run(
        [str(installed_cli), "doctor", "--targets", "gold-targets.yaml"],
        cwd=consumer,
        env=env,
        capture_output=True,
        text=True,
        timeout=60,
    )
    assert r_doc.returncode in (2, 3), f"stdout:\n{r_doc.stdout}\nstderr:\n{r_doc.stderr}"
    assert "provenance" not in r_doc.stderr.lower()
    assert "[ ok ] env:" in r_doc.stdout
    assert "[FAIL] striim:" in r_doc.stdout

    # Tamper detection through the real installed CLI: edit a file -> exit 2 naming repair.
    plugin_py = work_dirs[0] / "scripts" / "live" / "livetest" / "plugin.py"
    orig = plugin_py.read_bytes()
    try:
        plugin_py.write_bytes(orig + b"\n# tampered\n")
        r_tampered = subprocess.run(
            [str(installed_cli), "list", "--targets", "gold-targets.yaml"],
            cwd=consumer,
            env=env,
            capture_output=True,
            text=True,
            timeout=60,
        )
        assert r_tampered.returncode == 2
        assert "striim-test repair" in r_tampered.stderr
    finally:
        plugin_py.write_bytes(orig)

    # Stray .pyc through the real installed CLI -> exit 2 naming repair.
    pyc = work_dirs[0] / "scripts" / "live" / "livetest" / "stray.pyc"
    try:
        pyc.write_bytes(b"\x00\x00")
        r_pyc = subprocess.run(
            [str(installed_cli), "list", "--targets", "gold-targets.yaml"],
            cwd=consumer,
            env=env,
            capture_output=True,
            text=True,
            timeout=60,
        )
        assert r_pyc.returncode == 2
        assert "bytecode" in r_pyc.stderr and "striim-test repair" in r_pyc.stderr
    finally:
        pyc.unlink(missing_ok=True)


# --- A targets B with conflicting .env (doctor, parent, and actual pytest worker) -----------

@pytest.mark.git_checkout
def test_project_a_targeting_project_b_with_conflicting_dotenv(installed_cli, tmp_path):
    proj_a = tmp_path / "project A"
    proj_b = tmp_path / "project B"
    shutil.copytree(REPO / "templates" / "consumer-repo", proj_a)
    shutil.copytree(REPO / "templates" / "consumer-repo", proj_b)

    (proj_a / ".env").write_text(
        "STRIIM_URL=http://proj-a.invalid:9080\n"
        "SLT_INFRA_OWNERSHIP=exclusive\n"
        "SLT_PG_HOST=pg-a.invalid\n",
        encoding="utf-8",
    )
    (proj_b / ".env").write_text(
        "STRIIM_URL=http://proj-b.invalid:9080\n"
        "SLT_INFRA_OWNERSHIP=shared\n"
        "SLT_KEEP_SERVICES=1\n"
        "SLT_PG_HOST=pg-b.invalid\n",
        encoding="utf-8",
    )
    # Conftest in project B records the actual pytest worker's observed env during collection.
    probe_out = proj_b / ".state" / "worker-probe.json"
    (proj_b / "tests" / "live" / "conftest.py").write_text(
        "import json, os\n"
        "from pathlib import Path\n"
        "def pytest_configure(config):\n"
        f"    p = Path({str(probe_out)!r})\n"
        "    p.parent.mkdir(parents=True, exist_ok=True)\n"
        "    keys = ('SLT_PROJECT_ROOT', 'SLT_STATE_DIR', 'SLT_FRAMEWORK_HOME', 'GOLD_TARGETS', "
        "'SLT_CASE_RECORDS', 'STRIIM_URL', 'SLT_PG_HOST', 'SLT_INFRA_OWNERSHIP', 'SLT_KEEP_SERVICES')\n"
        "    p.write_text(json.dumps({k: os.environ.get(k) for k in keys}, indent=2))\n",
        encoding="utf-8",
    )

    xdg = tmp_path / "xdg"
    locks = tmp_path / "locks"
    env = _clean_sub_env({"XDG_DATA_HOME": str(xdg), "SLT_LOCK_DIR": str(locks)})

    # 1. Doctor from A targeting B (relative path)
    r_doc = subprocess.run(
        [str(installed_cli), "doctor", "--targets", "../project B/gold-targets.yaml"],
        cwd=proj_a,
        env=env,
        capture_output=True,
        text=True,
        timeout=60,
    )
    assert str(proj_b / ".env") in r_doc.stdout
    assert "proj-b.invalid" in r_doc.stdout
    assert "shared" in r_doc.stdout
    assert "proj-a.invalid" not in r_doc.stdout
    assert str(proj_a / ".env") not in r_doc.stdout

    # 2. List from A targeting B -> parent run dir + actual pytest worker both report B.
    r_list = subprocess.run(
        [str(installed_cli), "list", "--targets", "../project B/gold-targets.yaml"],
        cwd=proj_a,
        env=env,
        capture_output=True,
        text=True,
        timeout=60,
    )
    assert r_list.returncode == 0, f"stdout:\n{r_list.stdout}\nstderr:\n{r_list.stderr}"
    assert "orders-cdc" in r_list.stdout
    assert not (proj_a / ".state").exists()

    run_dirs = sorted((proj_b / ".state" / "runs").iterdir())
    assert len(run_dirs) == 1
    ident = json.loads((run_dirs[0] / "identity.json").read_text())
    assert ident["consumerRoot"] == str(proj_b.resolve())
    assert ident["manifest"]["path"] == str((proj_b / "gold-targets.yaml").resolve())
    assert ident["infraOwnership"] == "shared"

    worker = json.loads(probe_out.read_text())
    assert worker["SLT_PROJECT_ROOT"] == str(proj_b.resolve())
    assert worker["SLT_STATE_DIR"] == str((proj_b / ".state").resolve())
    assert worker["GOLD_TARGETS"] == str((proj_b / "gold-targets.yaml").resolve())
    assert worker["SLT_CASE_RECORDS"] == str((proj_b / ".local-evidence" / "case-records").resolve())
    assert worker["STRIIM_URL"] == "http://proj-b.invalid:9080"
    assert worker["SLT_PG_HOST"] == "pg-b.invalid"
    assert worker["SLT_INFRA_OWNERSHIP"] == "shared"
    assert worker["SLT_KEEP_SERVICES"] == "1"


# --- same-project overlap and maintenance commands via real installed wheel -----------------

@pytest.mark.git_checkout
def test_real_wheel_same_project_overlap_waits_and_exits_2(installed_cli, tmp_path):
    proj = tmp_path / "proj"
    shutil.copytree(REPO / "templates" / "consumer-repo", proj)
    started = tmp_path / "worker-started"
    # Slow down collection in worker 1 so launch 2 overlaps while the exec'd CLI holds the lease.
    (proj / "tests" / "live" / "conftest.py").write_text(
        "import time\n"
        "from pathlib import Path\n"
        "def pytest_configure(config):\n"
        f"    Path({str(started)!r}).write_text('running')\n"
        "    time.sleep(2.5)\n",
        encoding="utf-8",
    )
    xdg = tmp_path / "xdg"
    locks = tmp_path / "locks"
    env1 = _clean_sub_env({"XDG_DATA_HOME": str(xdg), "SLT_LOCK_DIR": str(locks)})
    env2 = _clean_sub_env(
        {"XDG_DATA_HOME": str(xdg), "SLT_LOCK_DIR": str(locks), "STRIIM_TEST_LEASE_TIMEOUT": "0.35"}
    )

    p1 = subprocess.Popen(
        [str(installed_cli), "list", "--targets", "gold-targets.yaml"],
        cwd=proj,
        env=env1,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
    )
    try:
        deadline = time.monotonic() + 10.0
        while not started.is_file() and time.monotonic() < deadline:
            time.sleep(0.05)
        assert started.is_file(), "first launch did not reach pytest worker"

        t0 = time.monotonic()
        r2 = subprocess.run(
            [str(installed_cli), "list", "--targets", "gold-targets.yaml"],
            cwd=proj,
            env=env2,
            capture_output=True,
            text=True,
            timeout=15,
        )
        assert time.monotonic() - t0 >= 0.3
        assert r2.returncode == 2
        assert f"pid {p1.pid}" in r2.stderr
        assert "started " in r2.stderr
    finally:
        out1, err1 = p1.communicate(timeout=30)
    assert p1.returncode == 0, err1


@pytest.mark.git_checkout
def test_real_wheel_maintenance_entry_points_run_inside_working_copy(installed_cli, tmp_path):
    proj = tmp_path / "proj"
    shutil.copytree(REPO / "templates" / "consumer-repo", proj)
    xdg = tmp_path / "xdg"
    locks = tmp_path / "locks"
    env = _clean_sub_env({
        "XDG_DATA_HOME": str(xdg), "SLT_LOCK_DIR": str(locks), "STRIIM_URL": "http://127.0.0.1:9",
    })

    # Bad target name proves livetest.cli / inttest.cli actually executed from the working copy.
    r_live = subprocess.run(
        [str(installed_cli), "service", "live", "start", "no-such-svc", "--targets", "gold-targets.yaml"],
        cwd=proj,
        env=env,
        capture_output=True,
        text=True,
        timeout=30,
    )
    assert r_live.returncode != 0
    assert "unknown target" in r_live.stderr

    r_int = subprocess.run(
        [str(installed_cli), "service", "integration", "stop", "no-such-svc", "--targets", "gold-targets.yaml"],
        cwd=proj,
        env=env,
        capture_output=True,
        text=True,
        timeout=30,
    )
    assert r_int.returncode != 0
    assert "unknown target" in r_int.stderr

    # Ledger replay with a nonexistent file outside working copy reaches livetest.ownership.
    missing_ledger = proj / ".state" / "lifecycle" / "ledgers" / "absent.json"
    r_led = subprocess.run(
        [str(installed_cli), "ledger", "replay", str(missing_ledger), "--targets", "gold-targets.yaml"],
        cwd=proj,
        env=env,
        capture_output=True,
        text=True,
        timeout=30,
    )
    assert r_led.returncode != 0
    assert "absent.json" in r_led.stderr

    # Preflight --teardown and --restart-app-nodes both execute livetest.preflight inside the working copy.
    r_pre = subprocess.run(
        [str(installed_cli), "preflight", "--targets", "gold-targets.yaml", "--teardown"],
        cwd=proj,
        env=env,
        capture_output=True,
        text=True,
        timeout=30,
    )
    assert r_pre.returncode == 1
    assert "[preflight]" in r_pre.stdout

    r_restart = subprocess.run(
        [str(installed_cli), "preflight", "--targets", "gold-targets.yaml", "--restart-app-nodes"],
        cwd=proj,
        env=env,
        capture_output=True,
        text=True,
        timeout=30,
    )
    assert r_restart.returncode == 2
    assert "SLT_INFRA_OWNERSHIP" in (r_restart.stdout + r_restart.stderr)


@pytest.mark.git_checkout
def test_real_wheel_two_projects_run_concurrently_and_missing_targets_exits_2(installed_cli, tmp_path):
    proj_a = tmp_path / "proj alpha"
    proj_b = tmp_path / "proj beta"
    shutil.copytree(REPO / "templates" / "consumer-repo", proj_a)
    shutil.copytree(REPO / "templates" / "consumer-repo", proj_b)
    xdg = tmp_path / "xdg"
    locks = tmp_path / "locks"
    env = _clean_sub_env(
        {"XDG_DATA_HOME": str(xdg), "SLT_LOCK_DIR": str(locks), "STRIIM_TEST_LEASE_TIMEOUT": "0.5"}
    )

    # Missing --targets and GOLD_TARGETS exits 2 through the real installed CLI.
    r_miss = subprocess.run(
        [str(installed_cli), "list"],
        cwd=proj_a,
        env=env,
        capture_output=True,
        text=True,
        timeout=30,
    )
    assert r_miss.returncode == 2
    assert "--targets" in r_miss.stderr and "GOLD_TARGETS" in r_miss.stderr

    # Project A holds its lease while Project B runs concurrently without blocking.
    started_a = tmp_path / "a-started"
    (proj_a / "tests" / "live" / "conftest.py").write_text(
        "import time\nfrom pathlib import Path\n"
        f"def pytest_configure(config):\n    Path({str(started_a)!r}).write_text('1')\n    time.sleep(2.0)\n",
        encoding="utf-8",
    )
    pa = subprocess.Popen(
        [str(installed_cli), "list", "--targets", "gold-targets.yaml"],
        cwd=proj_a,
        env=env,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
    )
    try:
        deadline = time.monotonic() + 10.0
        while not started_a.is_file() and time.monotonic() < deadline:
            time.sleep(0.05)
        assert started_a.is_file()
        rb = subprocess.run(
            [str(installed_cli), "list", "--targets", "gold-targets.yaml"],
            cwd=proj_b,
            env=env,
            capture_output=True,
            text=True,
            timeout=30,
        )
        assert rb.returncode == 0, rb.stderr
        assert "orders-cdc" in rb.stdout
    finally:
        oa, ea = pa.communicate(timeout=30)
    assert pa.returncode == 0, ea
    work_dirs = list((xdg / "striim-test").glob("*/work/*"))
    assert len(work_dirs) == 2


# --- clone parity: the lease helper changes nothing in a clone -------------------------------

_HEX32_RE = re.compile(r"^[0-9a-f]{32}$")
_VOLATILE_HEX32_KEYS = frozenset({"SLT_INVOCATION_ID", "invocationId"})


def _normalize_text(text: str, *, clone_root: Path, proj_root: Path, run_dir: Path | None = None) -> str:
    s = text.replace(sys.executable, "<PYTHON>")
    s = s.replace(str(Path(sys.executable).resolve()), "<PYTHON>")
    s = s.replace(str(clone_root.resolve()), "<CLONE>")
    s = s.replace(str(proj_root.resolve()), "<PROJ>")
    if run_dir is not None:
        s = s.replace(run_dir.name, "<RUN_EPOCH>")
    s = re.sub(r"\d{8}T\d{6}Z-[0-9a-f]{8}", "<RUN_EPOCH>", s)
    return s


def _normalize_json(
    obj,
    *,
    clone_root: Path,
    proj_root: Path,
    expected_version: str | None = None,
    key_path: tuple[str, ...] = (),
):
    if isinstance(obj, dict):
        return {
            k: _normalize_json(
                v,
                clone_root=clone_root,
                proj_root=proj_root,
                expected_version=expected_version,
                key_path=(*key_path, k),
            )
            for k, v in obj.items()
        }
    if isinstance(obj, list):
        return [
            _normalize_json(
                v,
                clone_root=clone_root,
                proj_root=proj_root,
                expected_version=expected_version,
                key_path=key_path,
            )
            for v in obj
        ]
    if isinstance(obj, str):
        leaf = key_path[-1] if key_path else ""
        if leaf in _VOLATILE_HEX32_KEYS and _HEX32_RE.fullmatch(obj):
            return "<INVOCATION_ID>"
        if key_path == ("version",) and expected_version is not None:
            assert obj == expected_version, (
                f"identity.version {obj!r} != checkout pyproject.toml version {expected_version!r}"
            )
            return "<RELEASE_VERSION>"
        return _normalize_text(obj, clone_root=clone_root, proj_root=proj_root)
    return obj


def _run_clone(clone_root: Path, argv: list[str], cwd: Path, locks: Path):
    pypath = os.pathsep.join(
        str(clone_root / p) for p in ("scripts/cli", "scripts/live", "scripts/integration")
    )
    env = _clean_sub_env({"PYTHONPATH": pypath, "SLT_LOCK_DIR": str(locks)})
    return subprocess.run(
        [sys.executable, "-m", "striim_test", *argv],
        cwd=cwd,
        env=env,
        capture_output=True,
        text=True,
        timeout=60,
    )


def _collect_clone_parity_snapshot(clone_root: Path, proj: Path, locks: Path) -> dict:
    """Run list, run --dry-run, doctor, and dispatch.child_env on ``clone_root`` and return
    raw and normalized snapshots (comparing manifest SHA-256 intact and checking version)."""
    expected_version = release.read_version((clone_root / "pyproject.toml").read_text(encoding="utf-8"))
    shutil.copytree(REPO / "templates" / "consumer-repo", proj)
    (proj / ".env").write_text(
        "SLT_INFRA_OWNERSHIP=shared\nSLT_KEEP_SERVICES=1\n", encoding="utf-8"
    )
    r_list = _run_clone(clone_root, ["list", "--targets", "gold-targets.yaml"], proj, locks)
    run_dirs = sorted((proj / ".state" / "runs").iterdir())
    assert len(run_dirs) == 1
    rd = run_dirs[0]

    r_dry = _run_clone(clone_root, ["run", "--dry-run", "--targets", "gold-targets.yaml"], proj, locks)
    r_doc = _run_clone(clone_root, ["doctor", "--targets", "gold-targets.yaml"], proj, locks)

    pypath = os.pathsep.join(
        str(clone_root / p) for p in ("scripts/cli", "scripts/live", "scripts/integration")
    )
    child_probe = subprocess.run(
        [
            sys.executable,
            "-c",
            "import json; from striim_test import _bootstrap, dispatch; "
            "o = _bootstrap.check_provenance(); "
            f"env = dispatch.child_env(o, base={{}}, location={{'SLT_PROJECT_ROOT': {str(proj)!r}}}); "
            "print(json.dumps(env, sort_keys=True))",
        ],
        cwd=proj,
        env=_clean_sub_env({"PYTHONPATH": pypath, "SLT_LOCK_DIR": str(locks)}),
        capture_output=True,
        text=True,
        timeout=30,
    )
    assert child_probe.returncode == 0, child_probe.stderr

    raw_identity = json.loads((rd / "identity.json").read_text())
    return {
        "raw_identity": raw_identity,
        "expected_version": expected_version,
        "normalized": {
            "list_rc": r_list.returncode,
            "list_out": _normalize_text(r_list.stdout, clone_root=clone_root, proj_root=proj, run_dir=rd),
            "list_err": _normalize_text(r_list.stderr, clone_root=clone_root, proj_root=proj, run_dir=rd),
            "identity": _normalize_json(
                raw_identity,
                clone_root=clone_root,
                proj_root=proj,
                expected_version=expected_version,
            ),
            "outcome": _normalize_json(
                json.loads((rd / "outcome.json").read_text()), clone_root=clone_root, proj_root=proj
            ),
            "guard": _normalize_json(
                json.loads((rd / "live" / "guard.json").read_text()), clone_root=clone_root, proj_root=proj
            ),
            "selection": _normalize_json(
                json.loads((rd / "live" / "selection.json").read_text()), clone_root=clone_root, proj_root=proj
            ),
            "dry_rc": r_dry.returncode,
            "dry_out": _normalize_text(r_dry.stdout, clone_root=clone_root, proj_root=proj),
            "doc_rc": r_doc.returncode,
            "doc_out": _normalize_text(r_doc.stdout, clone_root=clone_root, proj_root=proj),
            "child_env": _normalize_json(
                json.loads(child_probe.stdout), clone_root=clone_root, proj_root=proj
            ),
        },
    }


def _export_commit_to_dir(commit: str, dest: Path) -> None:
    dest.mkdir(parents=True, exist_ok=True)
    archive = subprocess.run(
        ["git", "-C", str(REPO), "archive", "--format=tar", commit],
        capture_output=True,
        check=True,
        timeout=60,
    )
    with tarfile.open(fileobj=__import__("io").BytesIO(archive.stdout), mode="r:") as tf:
        tf.extractall(dest, filter="data")


def _turn_off_lease_helper(clone_root: Path) -> None:
    """Make ``_lease_pass_fds`` return ``()`` whatever the environment says: the framework without
    the one thing the launcher adds to it."""
    dispatch = clone_root / "scripts" / "cli" / "striim_test" / "dispatch.py"
    text = dispatch.read_text(encoding="utf-8")
    off, n = re.subn(
        r"(?ms)^def _lease_pass_fds\(.*?(?=^def )", "def _lease_pass_fds(env=None):\n    return ()\n\n\n", text
    )
    assert n == 1, "dispatch.py no longer defines _lease_pass_fds"
    dispatch.write_text(off, encoding="utf-8")


@pytest.mark.git_checkout
def test_clone_outputs_are_the_same_without_the_lease_helper(tmp_path):
    """Normalized comparison of clone outputs (help, errors, exit codes, run records, guard,
    child env, doctor) between this checkout and the same commit with the lease helper turned off.
    The comparison is with this tree, not an old commit, so a change to any output stays free."""
    base_clone = tmp_path / "baseline-clone"
    _export_commit_to_dir("HEAD", base_clone)
    _turn_off_lease_helper(base_clone)
    locks = tmp_path / "locks"

    # 1. Help & error text + exit codes
    for argv in (["--help"], ["list", "--help"], ["run", "--help"], ["doctor", "--help"], ["bogus-cmd"]):
        r_base = _run_clone(base_clone, argv, tmp_path, locks)
        r_curr = _run_clone(REPO, argv, tmp_path, locks)
        assert r_curr.returncode == r_base.returncode, argv
        assert r_curr.stdout == r_base.stdout, argv
        assert r_curr.stderr == r_base.stderr, argv

    # 2. List, run --dry-run, doctor, run records, guard values, and child env
    base_snap = _collect_clone_parity_snapshot(base_clone, tmp_path / "proj-baseline", locks)
    curr_snap = _collect_clone_parity_snapshot(REPO, tmp_path / "proj-current", locks)

    # Manifest SHA-256 is preserved verbatim (never collapsed to a placeholder).
    assert re.fullmatch(r"[0-9a-f]{64}", curr_snap["normalized"]["identity"]["manifest"]["sha256"])
    assert curr_snap["normalized"] == base_snap["normalized"]

    # Mutation 1: replacing manifest SHA-256 with 64 zeros MUST fail parity comparison.
    mutated_identity = json.loads(json.dumps(curr_snap["raw_identity"]))
    mutated_identity["manifest"]["sha256"] = "0" * 64
    mutated_norm = _normalize_json(
        mutated_identity,
        clone_root=REPO,
        proj_root=tmp_path / "proj-current",
        expected_version=curr_snap["expected_version"],
    )
    assert mutated_norm != base_snap["normalized"]["identity"]

    # Mutation 2: bumping all 7 version files on a clean export MUST pass parity
    # (identity.version matches it before normalization, and everything else matches baseline).
    bumped_clone = tmp_path / "bumped-clone"
    _export_commit_to_dir("HEAD", bumped_clone)
    next_version = release.bump(curr_snap["expected_version"], "patch")
    for rel in (*release.PYPROJECTS, release.LAUNCHER_PYPROJECT):
        p = bumped_clone / rel
        p.write_text(release.set_version(p.read_text(encoding="utf-8"), next_version), encoding="utf-8")
    for rel in release.RUNTIME_VERSIONS:
        p = bumped_clone / rel
        p.write_text(
            release.set_runtime_version(p.read_text(encoding="utf-8"), next_version),
            encoding="utf-8",
        )
    bumped_snap = _collect_clone_parity_snapshot(bumped_clone, tmp_path / "proj-bumped", locks)
    assert bumped_snap["raw_identity"]["version"] == next_version
    assert bumped_snap["normalized"] == base_snap["normalized"]
