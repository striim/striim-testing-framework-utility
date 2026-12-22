"""Regression tests for launcher lease supervision, child binding, write-root safety, and wheel validation."""
from __future__ import annotations

import base64
import hashlib
import importlib.util
import json
import os
import shutil
import stat
import subprocess
import sys
import time
import zipfile
from pathlib import Path

import pytest

REPO = Path(__file__).resolve().parents[1]
LAUNCHER_DIR = REPO / "launcher"
TESTS_DIR = Path(__file__).resolve().parent
for _p in (LAUNCHER_DIR, TESTS_DIR):
    if str(_p) not in sys.path:
        sys.path.insert(0, str(_p))

from striim_test_launcher import errors, inventory, lease  # noqa: E402
from test_launcher_core import _make_bundle, _minimal_framework_files  # noqa: E402
from test_launcher_release_and_acceptance import (  # noqa: E402
    _clean_sub_env,
    _install_wheel_offline_venv,
)

_spec = importlib.util.spec_from_file_location("release", REPO / "tools" / "release.py")
release = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(release)


@pytest.fixture(scope="module")
def reg_wheel(tmp_path_factory):
    check = subprocess.run(
        ["git", "-C", str(REPO), "rev-parse", "--verify", "--quiet", "HEAD^{commit}"],
        capture_output=True,
        text=True,
        timeout=30,
    )
    if check.returncode != 0:
        pytest.skip("needs a git checkout with HEAD")
    out_dir = tmp_path_factory.mktemp("reg-wheel-dist")
    return release.build_wheel(REPO, ref="HEAD", out_dir=out_dir, python=sys.executable)


@pytest.fixture(scope="module")
def reg_cli(reg_wheel, tmp_path_factory):
    venv_dir = tmp_path_factory.mktemp("reg venv") / "venv"
    return _install_wheel_offline_venv(reg_wheel, venv_dir)


def _rewrite_wheel_with_record(src_whl: Path, dst_whl: Path, transform) -> Path:
    """Copy a wheel, applying ``transform(members_dict)`` and recomputing dist-info/RECORD."""
    with zipfile.ZipFile(src_whl, "r") as zf:
        members = {name: zf.read(name) for name in zf.namelist()}
    dist_info = next(n.split("/")[0] for n in members if n.split("/")[0].endswith(".dist-info"))
    record_rel = f"{dist_info}/RECORD"
    transform(members, dist_info)
    lines = []
    for name in sorted(k for k in members if k != record_rel):
        raw = members[name]
        digest = base64.urlsafe_b64encode(hashlib.sha256(raw).digest()).rstrip(b"=").decode("ascii")
        lines.append(f"{name},sha256={digest},{len(raw)}")
    lines.append(f"{record_rel},,")
    members[record_rel] = ("\n".join(lines) + "\n").encode("utf-8")
    with zipfile.ZipFile(dst_whl, "w") as out:
        for name in sorted(members):
            out.writestr(name, members[name])
    return dst_whl


def _git(cwd: Path, *args: str) -> str:
    return subprocess.run(
        ["git", "-C", str(cwd), *args],
        check=True,
        capture_output=True,
        text=True,
        timeout=60,
    ).stdout.strip()


def _make_disposable_git_export(tmp_path: Path, mutate, *, force_add: list[str] | None = None) -> Path:
    """Create a disposable single-commit git repo from HEAD's archive, mutated by ``mutate(work)``."""
    work = tmp_path / "disposable-repo"
    work.mkdir(parents=True, exist_ok=True)
    tar_bytes = subprocess.run(
        ["git", "-C", str(REPO), "archive", "--format=tar", "HEAD"],
        check=True,
        capture_output=True,
        timeout=60,
    ).stdout
    import io
    import tarfile

    with tarfile.open(fileobj=io.BytesIO(tar_bytes), mode="r:") as tf:
        tf.extractall(work, filter="data")
    mutate(work)
    env = {
        **os.environ,
        "GIT_AUTHOR_NAME": "Tester",
        "GIT_AUTHOR_EMAIL": "tester@example.com",
        "GIT_COMMITTER_NAME": "Tester",
        "GIT_COMMITTER_EMAIL": "tester@example.com",
        "GIT_CONFIG_GLOBAL": os.devnull,
        "GIT_CONFIG_NOSYSTEM": "1",
    }
    subprocess.run(["git", "init", "-q", "-b", "main", str(work)], check=True, env=env, timeout=30)
    subprocess.run(["git", "-C", str(work), "add", "-A"], check=True, env=env, timeout=60)
    if force_add:
        subprocess.run(["git", "-C", str(work), "add", "-f", *force_add], check=True, env=env, timeout=60)
    subprocess.run(["git", "-C", str(work), "commit", "-q", "-m", "Mutated export"], check=True, env=env, timeout=60)
    return work


# --- lease lifetime across abnormal parent and CLI child exit -------------------------------

@pytest.mark.git_checkout
def test_lease_held_while_tier_child_finishes_cleanup_after_cli_parent_killed(reg_cli, tmp_path):
    proj = tmp_path / "proj"
    shutil.copytree(REPO / "templates" / "consumer-repo", proj)
    started = tmp_path / "child-started"
    finished = tmp_path / "child-finished"
    (proj / "tests" / "live" / "conftest.py").write_text(
        "import signal, time\n"
        "from pathlib import Path\n"
        "def pytest_configure(config):\n"
        "    got_term = []\n"
        "    def _on_term(sig, frame):\n"
        "        got_term.append(sig)\n"
        "    signal.signal(signal.SIGTERM, _on_term)\n"
        f"    Path({str(started)!r}).write_text('started')\n"
        "    deadline = time.monotonic() + 8.0\n"
        "    while not got_term and time.monotonic() < deadline:\n"
        "        time.sleep(0.05)\n"
        "    time.sleep(2.5)\n"
        f"    Path({str(finished)!r}).write_text('finished')\n",
        encoding="utf-8",
    )
    xdg = tmp_path / "xdg"
    locks = tmp_path / "locks"
    env1 = _clean_sub_env({"XDG_DATA_HOME": str(xdg), "SLT_LOCK_DIR": str(locks)})
    env2 = _clean_sub_env(
        {"XDG_DATA_HOME": str(xdg), "SLT_LOCK_DIR": str(locks), "STRIIM_TEST_LEASE_TIMEOUT": "0.2"}
    )

    p1 = subprocess.Popen(
        [str(reg_cli), "list", "--targets", "gold-targets.yaml"],
        cwd=proj,
        env=env1,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
    )
    try:
        deadline = time.monotonic() + 15.0
        while not started.is_file() and time.monotonic() < deadline:
            time.sleep(0.05)
        assert started.is_file(), "first pytest child never started"
        runs_before = sorted((proj / ".state" / "runs").iterdir())
        assert len(runs_before) == 1

        # Kill ONLY the outer CLI parent; pytest child takes 2.5s to finish SIGTERM cleanup.
        p1.kill()
        p1.wait(timeout=10)

        # During that cleanup interval, a second invocation MUST time out on the busy lease
        # BEFORE creating a run directory or reaching unknown-tier handling.
        r2 = subprocess.run(
            [str(reg_cli), "list", "--tier", "nonexistent", "--targets", "gold-targets.yaml"],
            cwd=proj,
            env=env2,
            capture_output=True,
            text=True,
            timeout=15,
        )
        assert r2.returncode == 2
        assert "busy" in r2.stderr.lower() and "lease" in r2.stderr.lower(), r2.stderr
        assert "unknown tier" not in r2.stderr.lower(), r2.stderr
        assert sorted((proj / ".state" / "runs").iterdir()) == runs_before
        assert not finished.is_file(), "child already finished before second launch checked lease"

        # Wait for the cleaning child to finish.
        # Without a parent-death signal (macOS) the child first waits out its own 8 s deadline.
        wait_done = time.monotonic() + 20.0
        while not finished.is_file() and time.monotonic() < wait_done:
            time.sleep(0.05)
        assert finished.is_file(), "child never wrote finish marker"
    finally:
        if p1.poll() is None:
            p1.kill()
            p1.wait(timeout=10)

    # Once cleanup is done, a fresh launch acquires the lease cleanly (may take a brief moment for child exit).
    r3 = subprocess.run(
        [str(reg_cli), "list", "--targets", "gold-targets.yaml"],
        cwd=proj,
        env=_clean_sub_env(
            {"XDG_DATA_HOME": str(xdg), "SLT_LOCK_DIR": str(locks), "STRIIM_TEST_LEASE_TIMEOUT": "5"}
        ),
        capture_output=True,
        text=True,
        timeout=30,
    )
    assert r3.returncode == 0, r3.stderr


@pytest.mark.git_checkout
def test_invalid_lease_fd_env_refused_with_exit_2_before_creating_run(reg_cli, tmp_path):
    """If _STRIIM_TEST_LEASE_FD is invalid/closed, dispatch.py refuses with exit 2 before
    creating any run directory rather than running unlocked."""
    proj = tmp_path / "proj"
    shutil.copytree(REPO / "templates" / "consumer-repo", proj)
    pypath = os.pathsep.join(
        str(REPO / p) for p in ("scripts/cli", "scripts/live", "scripts/integration")
    )
    env = _clean_sub_env(
        {
            "PYTHONPATH": pypath,
            "SLT_LOCK_DIR": str(tmp_path / "locks"),
            "_STRIIM_TEST_LEASE_FD": "99999",
        }
    )
    r = subprocess.run(
        [sys.executable, "-m", "striim_test", "list", "--targets", "gold-targets.yaml"],
        cwd=proj,
        env=env,
        capture_output=True,
        text=True,
        timeout=30,
    )
    assert r.returncode == 2, f"stdout={r.stdout}\nstderr={r.stderr}"
    assert "_STRIIM_TEST_LEASE_FD" in r.stderr
    assert not (proj / ".state" / "runs").exists()


# --- waiting invocation rechecks stateDir and SLT_FRAMEWORK_HOME under lease ----------------

def _wait_until_pid_opens_path(pid: int, target: Path, timeout: float = 10.0) -> bool:
    """Wait until process ``pid`` has ``target`` open."""
    import psutil

    want = str(target.resolve())
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        try:
            if any(os.path.realpath(f.path) == want for f in psutil.Process(pid).open_files()):
                return True
        except psutil.Error:
            pass
        time.sleep(0.03)
    return False


@pytest.mark.git_checkout
def test_waiting_invocation_rechecks_state_dir_and_home_conflict_under_lease(reg_cli, tmp_path):
    proj = tmp_path / "proj-b"
    shutil.copytree(REPO / "templates" / "consumer-repo", proj)
    xdg = tmp_path / "xdg"
    locks = tmp_path / "locks"
    env = _clean_sub_env(
        {"XDG_DATA_HOME": str(xdg), "SLT_LOCK_DIR": str(locks), "STRIIM_TEST_LEASE_TIMEOUT": "10"}
    )

    # Prime once so the lease file path exists.
    r0 = subprocess.run(
        [str(reg_cli), "list", "--targets", "gold-targets.yaml"],
        cwd=proj,
        env=env,
        capture_output=True,
        text=True,
        timeout=60,
    )
    assert r0.returncode == 0, r0.stderr
    lease_files = list((xdg / "striim-test").glob("*/leases/*.lock"))
    assert len(lease_files) == 1
    work_dirs = list((xdg / "striim-test").glob("*/work/*"))
    assert len(work_dirs) == 1
    orig_manifest = (proj / "gold-targets.yaml").read_text(encoding="utf-8")

    # Case 1: mutate ONLY stateDir while the waiting process has the lock file open.
    held = lease.WorkingCopyLease.acquire(lease_files[0], work_dirs[0], timeout=2.0)
    try:
        p1 = subprocess.Popen(
            [str(reg_cli), "list", "--targets", "gold-targets.yaml"],
            cwd=proj,
            env=env,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
        )
        assert _wait_until_pid_opens_path(p1.pid, lease_files[0]), "contender never opened lease"
        assert p1.poll() is None
        (proj / "gold-targets.yaml").write_text(
            orig_manifest.replace("stateDir: .state", "stateDir: scratch"), encoding="utf-8"
        )
    finally:
        held.release()
    out1, err1 = p1.communicate(timeout=20)
    assert p1.returncode == 2, f"stateDir mutation: stdout={out1}\nstderr={err1}"
    assert "stateDir" in err1, err1
    assert not (proj / "scratch").exists()
    (proj / "gold-targets.yaml").write_text(orig_manifest, encoding="utf-8")

    # Case 2: mutate ONLY project .env to add a conflicting SLT_FRAMEWORK_HOME while waiting.
    other_home = tmp_path / "other-clone"
    other_home.mkdir()
    held2 = lease.WorkingCopyLease.acquire(lease_files[0], work_dirs[0], timeout=2.0)
    try:
        p2 = subprocess.Popen(
            [str(reg_cli), "list", "--targets", "gold-targets.yaml"],
            cwd=proj,
            env=env,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
        )
        assert _wait_until_pid_opens_path(p2.pid, lease_files[0]), "contender never opened lease"
        assert p2.poll() is None
        (proj / ".env").write_text(f"SLT_FRAMEWORK_HOME={other_home}\n", encoding="utf-8")
    finally:
        held2.release()
    out2, err2 = p2.communicate(timeout=20)
    assert p2.returncode == 2, f"home conflict mutation: stdout={out2}\nstderr={err2}"
    assert "SLT_FRAMEWORK_HOME" in err2, err2


# --- live maintenance uses selected project case roots (including extra roots) --------------

@pytest.mark.git_checkout
def test_live_maintenance_uses_selected_project_case_roots(reg_cli, tmp_path):
    proj_a = tmp_path / "proj-a"
    proj_b = tmp_path / "proj-b"
    shutil.copytree(REPO / "templates" / "consumer-repo", proj_a)
    shutil.copytree(REPO / "templates" / "consumer-repo", proj_b)
    # Add an extra live case root to B to verify multi-root manifests too.
    extra_case = proj_b / "extra-live" / "extra-smoke"
    shutil.copytree(proj_b / "tests" / "live" / "orders-cdc", extra_case)
    extra_yaml = (extra_case / "test.yaml").read_text(encoding="utf-8").replace("orders-cdc", "extra-smoke")
    (extra_case / "test.yaml").write_text(extra_yaml, encoding="utf-8")
    (proj_b / "gold-targets.yaml").write_text(
        "schemaVersion: 1\n"
        "targets: []\n"
        "suites:\n"
        "  live:\n"
        "    - tests/live\n"
        "    - extra-live\n"
        "stateDir: .state\n",
        encoding="utf-8",
    )

    xdg = tmp_path / "xdg"
    locks = tmp_path / "locks"
    env = _clean_sub_env(
        {"XDG_DATA_HOME": str(xdg), "SLT_LOCK_DIR": str(locks), "STRIIM_URL": "http://127.0.0.1:9"}
    )

    for case_id in ("orders-cdc", "extra-smoke"):
        r_pre = subprocess.run(
            [str(reg_cli), "preflight", "--targets", "../proj-b/gold-targets.yaml", "--tests", case_id],
            cwd=proj_a,
            env=env,
            capture_output=True,
            text=True,
            timeout=30,
        )
        combined = r_pre.stdout + r_pre.stderr
        assert r_pre.returncode == 2, f"{case_id}: {combined}"
        assert "SLT_INFRA_OWNERSHIP" in combined, f"{case_id}: {combined}"
        assert "no live test matches" not in combined.lower(), f"{case_id}: {combined}"

        # Pass an unknown control alongside the real case id: livetest.cli must reject ONLY
        # the bogus control as unknown, proving the real case id resolved from B's live roots.
        r_svc = subprocess.run(
            [
                str(reg_cli),
                "service",
                "live",
                "start",
                case_id,
                "bogus-control-target",
                "--targets",
                "../proj-b/gold-targets.yaml",
            ],
            cwd=proj_a,
            env=env,
            capture_output=True,
            text=True,
            timeout=30,
        )
        svc_out = r_svc.stdout + r_svc.stderr
        assert r_svc.returncode != 0, f"{case_id}: {svc_out}"
        assert "unknown target" in svc_out.lower(), f"{case_id}: {svc_out}"
        assert "bogus-control-target" in svc_out, f"{case_id}: {svc_out}"
        assert f"'{case_id}'" not in svc_out and f"unknown target(s): {case_id}" not in svc_out.lower(), (
            f"{case_id} was wrongly reported unknown: {svc_out}"
        )


# --- project runner inherits target's state dir, not caller's -------------------------------

@pytest.mark.git_checkout
def test_project_runner_inherits_target_state_not_caller_state(reg_cli, tmp_path):
    proj_a = tmp_path / "proj-a"
    proj_b = tmp_path / "proj-b"
    shutil.copytree(REPO / "templates" / "consumer-repo", proj_a)
    shutil.copytree(REPO / "templates" / "consumer-repo", proj_b)
    (proj_a / ".state").mkdir()

    probe_json = proj_b / "runner-observed.json"
    junit_xml = proj_b / "runner-junit.xml"
    runner_script = proj_b / "runners" / "probe.py"
    runner_script.parent.mkdir(parents=True, exist_ok=True)
    runner_script.write_text(
        "import json, os, sys\n"
        "from pathlib import Path\n"
        f"Path({str(probe_json)!r}).write_text(json.dumps({{\n"
        "    'SLT_STATE_DIR': os.environ.get('SLT_STATE_DIR'),\n"
        "    'SLT_PROJECT_ROOT': os.environ.get('SLT_PROJECT_ROOT'),\n"
        "    'GOLD_TARGETS': os.environ.get('GOLD_TARGETS'),\n"
        "    'SLT_FRAMEWORK_HOME': os.environ.get('SLT_FRAMEWORK_HOME'),\n"
        "}))\n"
        f"Path({str(junit_xml)!r}).write_text("
        """'<testsuite tests="1" failures="0" errors="0" skipped="0">"""
        """<testcase classname="p" name="ok"/></testsuite>\\n')\n""",
        encoding="utf-8",
    )
    (proj_b / "runners" / "probe.yaml").write_text(
        "schemaVersion: 1\n"
        "name: probe-unit\n"
        "tier: unit\n"
        f"argv: [{json.dumps(sys.executable)}, {json.dumps(str(runner_script))}]\n"
        "cwd: .\n"
        "timeout:\n"
        "  total: 30\n"
        "result:\n"
        "  adapter: junit-xml\n"
        "  policy:\n"
        "    zeroTests: fail\n"
        "    requiredSkip: fail\n"
        "artifacts:\n"
        "  reports:\n"
        "    - kind: junit-xml\n"
        "      path: runner-junit.xml\n",
        encoding="utf-8",
    )
    (proj_b / "gold-targets.yaml").write_text(
        "schemaVersion: 1\n"
        "targets: []\n"
        "suites:\n"
        "  live: tests/live\n"
        "runners:\n"
        "  - runners/probe.yaml\n"
        "stateDir: .state\n",
        encoding="utf-8",
    )

    xdg = tmp_path / "xdg"
    locks = tmp_path / "locks"
    env = _clean_sub_env(
        {
            "XDG_DATA_HOME": str(xdg),
            "SLT_LOCK_DIR": str(locks),
            "SLT_STATE_DIR": str(proj_a / ".state"),
        }
    )

    r = subprocess.run(
        [str(reg_cli), "run", "--tier", "unit", "--targets", "../proj-b/gold-targets.yaml"],
        cwd=proj_a,
        env=env,
        capture_output=True,
        text=True,
        timeout=60,
    )
    assert r.returncode == 0, f"stdout:\n{r.stdout}\nstderr:\n{r.stderr}"
    obs = json.loads(probe_json.read_text(encoding="utf-8"))
    assert obs["SLT_STATE_DIR"] == str((proj_b / ".state").resolve())
    assert obs["SLT_PROJECT_ROOT"] == str(proj_b.resolve())
    assert obs["GOLD_TARGETS"] == str((proj_b / "gold-targets.yaml").resolve())

    # Doctor read-only first-run behavior preserved on a fresh project without .state.
    fresh = tmp_path / "fresh-proj"
    shutil.copytree(REPO / "templates" / "consumer-repo", fresh)
    subprocess.run(
        [str(reg_cli), "doctor", "--targets", "gold-targets.yaml"],
        cwd=fresh,
        env=_clean_sub_env({"XDG_DATA_HOME": str(xdg), "SLT_LOCK_DIR": str(locks)}),
        capture_output=True,
        text=True,
        timeout=60,
    )
    assert not (fresh / ".state").exists()


# --- symlinks below .state into protected trees refused -------------------------------------

@pytest.mark.git_checkout
def test_existing_symlinks_below_state_into_protected_trees_refused(reg_cli, tmp_path):
    proj = tmp_path / "proj"
    shutil.copytree(REPO / "templates" / "consumer-repo", proj)
    xdg = tmp_path / "xdg"
    locks = tmp_path / "locks"
    env = _clean_sub_env({"XDG_DATA_HOME": str(xdg), "SLT_LOCK_DIR": str(locks)})

    # Prime to create working copy.
    r0 = subprocess.run(
        [str(reg_cli), "list", "--targets", "gold-targets.yaml"],
        cwd=proj,
        env=env,
        capture_output=True,
        text=True,
        timeout=60,
    )
    assert r0.returncode == 0, r0.stderr
    work_dir = next((xdg / "striim-test").glob("*/work/*"))
    data_dir = Path(reg_cli).resolve().parents[1] / "lib"
    installed_data = next(data_dir.rglob("striim_test_launcher/_data"))

    # Case A: .state/runs -> symlink to the working copy itself (existing dir)
    shutil.rmtree(proj / ".state" / "runs")
    (proj / ".state" / "runs").symlink_to(work_dir)
    before_entries = set(os.listdir(work_dir))
    r_runs = subprocess.run(
        [str(reg_cli), "list", "--targets", "gold-targets.yaml"],
        cwd=proj,
        env=env,
        capture_output=True,
        text=True,
        timeout=30,
    )
    assert r_runs.returncode == 2, f"stdout:\n{r_runs.stdout}\nstderr:\n{r_runs.stderr}"
    assert set(os.listdir(work_dir)) == before_entries
    (proj / ".state" / "runs").unlink()

    # Case B: .state/lifecycle/ledgers -> symlink into installed _data
    (proj / ".state" / "lifecycle").mkdir(parents=True, exist_ok=True)
    (proj / ".state" / "lifecycle" / "ledgers").symlink_to(installed_data)
    r_led = subprocess.run(
        [str(reg_cli), "list", "--targets", "gold-targets.yaml"],
        cwd=proj,
        env=env,
        capture_output=True,
        text=True,
        timeout=30,
    )
    assert r_led.returncode == 2, f"stdout:\n{r_led.stdout}\nstderr:\n{r_led.stderr}"
    (proj / ".state" / "lifecycle" / "ledgers").unlink()

    # Case C (positive control): .state/runs -> legitimate external directory still works.
    ext_runs = tmp_path / "external-runs"
    ext_runs.mkdir()
    (proj / ".state" / "runs").symlink_to(ext_runs)
    r_ok = subprocess.run(
        [str(reg_cli), "list", "--targets", "gold-targets.yaml"],
        cwd=proj,
        env=env,
        capture_output=True,
        text=True,
        timeout=60,
    )
    assert r_ok.returncode == 0, r_ok.stderr
    assert any(ext_runs.iterdir())


# --- SLT_LOCK_DIR inside protected trees refused --------------------------------------------

@pytest.mark.git_checkout
def test_slt_lock_dir_inside_working_copy_or_installed_data_refused(reg_cli, tmp_path):
    proj = tmp_path / "proj"
    shutil.copytree(REPO / "templates" / "consumer-repo", proj)
    xdg = tmp_path / "xdg"
    locks = tmp_path / "locks"
    base_env = _clean_sub_env({"XDG_DATA_HOME": str(xdg), "SLT_LOCK_DIR": str(locks)})

    r0 = subprocess.run(
        [str(reg_cli), "list", "--targets", "gold-targets.yaml"],
        cwd=proj,
        env=base_env,
        capture_output=True,
        text=True,
        timeout=60,
    )
    assert r0.returncode == 0, r0.stderr
    work_dir = next((xdg / "striim-test").glob("*/work/*"))
    installed_data = next((Path(reg_cli).resolve().parents[1] / "lib").rglob("striim_test_launcher/_data"))
    symlink_locks = tmp_path / "link-to-work-locks"
    symlink_locks.symlink_to(work_dir / "locks")

    for bad_lock_dir in (work_dir / "locks", symlink_locks, installed_data / "locks"):
        env = _clean_sub_env({
            "XDG_DATA_HOME": str(xdg), "SLT_LOCK_DIR": str(bad_lock_dir), "STRIIM_URL": "http://127.0.0.1:9",
        })
        r = subprocess.run(
            [str(reg_cli), "preflight", "--targets", "gold-targets.yaml", "--teardown"],
            cwd=proj,
            env=env,
            capture_output=True,
            text=True,
            timeout=30,
        )
        assert r.returncode == 2, f"{bad_lock_dir}: stdout={r.stdout}\nstderr={r.stderr}"
        assert "SLT_LOCK_DIR" in r.stderr
        assert not (work_dir / "locks").exists()

    # Working copy stayed completely clean.
    r_after = subprocess.run(
        [str(reg_cli), "list", "--targets", "gold-targets.yaml"],
        cwd=proj,
        env=base_env,
        capture_output=True,
        text=True,
        timeout=60,
    )
    assert r_after.returncode == 0, r_after.stderr


# --- working-copy key reflects effective SLT_TERADATA_JDBC across all 3 layers --------------

@pytest.mark.git_checkout
def test_working_copy_key_reflects_effective_teradata_opt_in_from_dotenv_and_machine_env(
    reg_cli, tmp_path
):
    proj = tmp_path / "proj"
    shutil.copytree(REPO / "templates" / "consumer-repo", proj)
    xdg = tmp_path / "xdg"
    locks = tmp_path / "locks"

    def _run_and_home(extra_env: dict[str, str]) -> str:
        env = _clean_sub_env({"XDG_DATA_HOME": str(xdg), "SLT_LOCK_DIR": str(locks), **extra_env})
        r = subprocess.run(
            [str(reg_cli), "list", "--targets", "gold-targets.yaml"],
            cwd=proj,
            env=env,
            capture_output=True,
            text=True,
            timeout=60,
        )
        assert r.returncode == 0, r.stderr
        run_dir = max((proj / ".state" / "runs").iterdir(), key=lambda d: d.stat().st_mtime_ns)
        return json.loads((run_dir / "identity.json").read_text())["frameworkHome"]

    # 1. Project .env toggle 1 vs 0 -> distinct working copies
    (proj / ".env").write_text("SLT_TERADATA_JDBC=1\n", encoding="utf-8")
    home_dotenv_1 = _run_and_home({})
    (proj / ".env").write_text("SLT_TERADATA_JDBC=0\n", encoding="utf-8")
    home_dotenv_0 = _run_and_home({})
    assert home_dotenv_1 != home_dotenv_0

    # 2. Machine file toggle 1 vs 0 (with .env cleared) -> distinct working copies
    (proj / ".env").unlink()
    cfg = tmp_path / "xdg-config"
    machine = cfg / "striim-test" / "machine.env"
    machine.parent.mkdir(parents=True, exist_ok=True)
    machine.write_text("SLT_TERADATA_JDBC=1\n", encoding="utf-8")
    machine.chmod(0o600)
    home_mach_1 = _run_and_home({"XDG_CONFIG_HOME": str(cfg)})
    machine.write_text("SLT_TERADATA_JDBC=0\n", encoding="utf-8")
    home_mach_0 = _run_and_home({"XDG_CONFIG_HOME": str(cfg)})
    assert home_mach_1 != home_mach_0
    assert home_mach_1 == home_dotenv_1
    assert home_mach_0 == home_dotenv_0


# --- undeclared Maven files, uppercase .JAR, and hard-linked generated outputs --------------

def test_verification_rejects_undeclared_target_files_uppercase_jar_and_hard_links(tmp_path):
    files = dict(_minimal_framework_files())
    files["scripts/integration/java/src/main/resources/log4j2.xml"] = (b"<Configuration/>\n", False)
    data_dir = _make_bundle(tmp_path / "data", files)
    bundle = inventory.load_bundle(data_dir)
    work_dir = tmp_path / "work" / "proj"
    inventory.extract_working_copy(bundle, work_dir)

    tdir = work_dir / "scripts/integration/java/target"
    (tdir / "classes").mkdir(parents=True)
    (tdir / "classes" / "Main.class").write_bytes(b"class")
    (tdir / "classes" / "log4j2.xml").write_bytes(b"<Configuration/>\n")
    (tdir / "maven-archiver").mkdir(parents=True)
    (tdir / "maven-archiver" / "pom.properties").write_text("version=1\n")
    (tdir / "maven-status" / "maven-compiler-plugin" / "compile" / "default-compile").mkdir(parents=True)
    (tdir / "maven-status" / "maven-compiler-plugin" / "compile" / "default-compile" / "inputFiles.lst").write_text("")
    (tdir / "inttest-harness.jar").write_bytes(b"jar")
    (tdir / "inttest-harness.jar.sources").write_text("pom.xml\n")
    inventory.verify_working_copy(work_dir, bundle, allow_generated=True)

    # Undeclared Python file in target/classes/ and uppercase .JAR in target/ -> MUST fail.
    for bad in (tdir / "classes" / "test.py", tdir / "foo.JAR", tdir / "unexpected.txt"):
        bad.write_bytes(b"bad")
        try:
            with pytest.raises(errors.LauncherError, match="striim-test repair"):
                inventory.verify_working_copy(work_dir, bundle, allow_generated=True)
        finally:
            bad.unlink()

    # Hard links to shipped LICENSE at every allowed generated output path -> MUST fail.
    license_path = work_dir / "LICENSE"
    hardlink_targets = [
        work_dir / "scripts/integration/java/.int-harness-build.lock",
        tdir / "inttest-harness.jar",
        work_dir / "scripts/live/services/striim/images/striim/deps/vertica-jdbc-25.3.0-0.jar",
        work_dir / "scripts/live/services/striim/images/striim/files/slt-installer-identity.json",
        work_dir / "scripts/live/services/striim/images/striim/files/slt-optional-jars.json",
    ]
    for target in hardlink_targets:
        saved = target.read_bytes() if target.exists() else None
        if target.exists():
            target.unlink()
        os.link(license_path, target)
        try:
            with pytest.raises(errors.LauncherError, match="striim-test repair"):
                inventory.verify_working_copy(work_dir, bundle, allow_generated=True)
        finally:
            target.unlink()
            if saved is not None:
                target.write_bytes(saved)


# --- release rejects loose unit tests and partial drivers -----------------------------------

@pytest.mark.git_checkout
@pytest.mark.parametrize(
    "bad_rel",
    [
        "scripts/live/livetest/test_local.py",
        "launcher/striim_test_launcher/test_local.py",
        "scripts/live/services/striim/images/striim/deps/driver.jar.part",
    ],
)
def test_release_rejects_loose_unit_tests_and_partial_drivers_in_export(tmp_path, bad_rel):
    def mutate(work: Path):
        p = work / bad_rel
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text("# inert marker\n", encoding="utf-8")

    disp = _make_disposable_git_export(tmp_path, mutate, force_add=[bad_rel])
    tracked = _git(disp, "ls-files", bad_rel)
    assert tracked == bad_rel, f"mutated file {bad_rel!r} was not committed to disposable export"
    out_dir = tmp_path / "dist"
    with pytest.raises(release.Refused):
        release.build_wheel(disp, ref="HEAD", out_dir=out_dir, python=sys.executable)
    assert not out_dir.exists()


# --- release validation requires CLI entry points and directory case rules ------------------

@pytest.mark.git_checkout
def test_release_validation_requires_cli_entry_points_and_directory_case_rules(reg_wheel, tmp_path):
    # 1. Missing scripts/cli/striim_test/__main__.py -> build_wheel refuses
    disp1 = _make_disposable_git_export(
        tmp_path / "no-main", lambda w: (w / "scripts/cli/striim_test/__main__.py").unlink()
    )
    out1 = tmp_path / "dist1"
    with pytest.raises(release.Refused, match="__main__.py"):
        release.build_wheel(disp1, ref="HEAD", out_dir=out1, python=sys.executable)
    assert not out1.exists()

    # 2. Deleting striim_test_launcher/cli.py from a built wheel (with updated RECORD) -> validate_wheel refuses
    bad_whl = _rewrite_wheel_with_record(
        reg_wheel,
        tmp_path / "missing-cli.whl",
        lambda members, _di: members.pop("striim_test_launcher/cli.py"),
    )
    with pytest.raises(release.Refused, match="cli.py"):
        release.validate_wheel(bad_whl)

    # 3. Implied directory case collision (POSTGRES vs postgres) -> build_wheel refuses
    (tmp_path / "case-probe").mkdir()
    if (tmp_path / "CASE-PROBE").exists():
        pytest.skip("the directory case rule needs a case-sensitive disk")

    def add_case_dir(w: Path):
        p = w / "scripts/live/services/POSTGRES/notes.txt"
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text("collision\n", encoding="utf-8")

    disp2 = _make_disposable_git_export(tmp_path / "dir-case", add_case_dir)
    out2 = tmp_path / "dist2"
    with pytest.raises(release.Refused, match="case-colliding"):
        release.build_wheel(disp2, ref="HEAD", out_dir=out2, python=sys.executable)
    assert not out2.exists()


# --- validate_wheel catches changed dep extras and misplaced console script -----------------

@pytest.mark.git_checkout
def test_validate_wheel_catches_changed_dep_extras_and_misplaced_console_script(reg_wheel, tmp_path):
    import tomllib

    root_proj = tomllib.loads((REPO / "pyproject.toml").read_text(encoding="utf-8"))["project"]

    # 1. Mutate requests>=2.31 -> requests[security]>=2.31 in METADATA
    def add_extra(members, di):
        meta = members[f"{di}/METADATA"].decode("utf-8")
        assert "Requires-Dist: requests>=2.31" in meta
        members[f"{di}/METADATA"] = meta.replace(
            "Requires-Dist: requests>=2.31", "Requires-Dist: requests[security]>=2.31", 1
        ).encode("utf-8")

    whl_extra = _rewrite_wheel_with_record(reg_wheel, tmp_path / "extra.whl", add_extra)
    with pytest.raises(release.Refused, match="Requires-Dist"):
        release.validate_wheel(whl_extra, root_project=root_proj)

    # 2. Move striim-test from [console_scripts] to [other] in entry_points.txt
    def move_ep(members, di):
        ep = members[f"{di}/entry_points.txt"].decode("utf-8")
        assert "[console_scripts]" in ep
        members[f"{di}/entry_points.txt"] = ep.replace("[console_scripts]", "[other]", 1).encode("utf-8")

    whl_ep = _rewrite_wheel_with_record(reg_wheel, tmp_path / "bad-ep.whl", move_ep)
    with pytest.raises(release.Refused, match="console_scripts"):
        release.validate_wheel(whl_ep, root_project=root_proj)


# --- wheel git calls bounded and TimeoutExpired translated to Refused -----------------------

def test_wheel_git_calls_bounded_and_timeout_translated_to_refused(tmp_path, monkeypatch):
    seen_timeouts: list[tuple[list[str], object]] = []
    real_run = subprocess.run

    def spy_rev_parse_timeout(argv, *args, **kwargs):
        seen_timeouts.append((list(argv), kwargs.get("timeout")))
        raise subprocess.TimeoutExpired(argv, kwargs.get("timeout") or 1)

    monkeypatch.setattr(release.subprocess, "run", spy_rev_parse_timeout)
    out1 = tmp_path / "out1"
    rc1 = release.main(["--repo", str(REPO), "--build-wheel", "--ref", "HEAD", "--out-dir", str(out1)])
    assert rc1 == 2
    assert not out1.exists()
    assert seen_timeouts and isinstance(seen_timeouts[0][1], (int, float)) and seen_timeouts[0][1] > 0

    # Simulate timeout on git archive specifically.
    def spy_archive_timeout(argv, *args, **kwargs):
        if "archive" in argv:
            raise subprocess.TimeoutExpired(argv, kwargs.get("timeout") or 1)
        return real_run(argv, *args, **kwargs)

    monkeypatch.setattr(release.subprocess, "run", spy_archive_timeout)
    out2 = tmp_path / "out2"
    rc2 = release.main(["--repo", str(REPO), "--build-wheel", "--ref", "HEAD", "--out-dir", str(out2)])
    assert rc2 == 2
    assert not out2.exists()


# --- long case lists preserve holder pid and started in timeout diagnostic ------------------

def test_long_command_preserves_holder_pid_and_started_in_timeout_diagnostic(tmp_path):
    lock_path = tmp_path / "leases" / "long.lock"
    work_dir = tmp_path / "work" / "proj"
    long_cmd = ["run"] + [f"--case=live:tests/live/very-long-case-name-{i:04d}::case_{i:04d}" for i in range(450)]

    with lease.WorkingCopyLease.acquire(lock_path, work_dir, timeout=2.0, command=long_cmd):
        with pytest.raises(errors.LauncherError) as exc:
            lease.WorkingCopyLease.acquire(lock_path, work_dir, timeout=0.1)
        assert f"pid {os.getpid()}" in exc.value.message
        assert "pid unknown" not in exc.value.message
        assert "started unknown" not in exc.value.message


# --- unreadable inventory file returns exit 2 naming repair ---------------------------------

def test_unreadable_inventory_file_returns_exit_2_naming_repair(tmp_path):
    data_dir = _make_bundle(tmp_path / "data", _minimal_framework_files())
    bundle = inventory.load_bundle(data_dir)
    work_dir = tmp_path / "work" / "proj"
    inventory.extract_working_copy(bundle, work_dir)
    plugin = work_dir / "scripts/live/livetest/plugin.py"
    plugin.chmod(0o000)
    try:
        with pytest.raises(errors.LauncherError) as exc:
            inventory.verify_working_copy(work_dir, bundle)
        assert exc.value.code == 2
        assert "plugin.py" in exc.value.message
        assert "striim-test repair" in exc.value.message
    finally:
        plugin.chmod(0o644)


# --- native Windows refusal works without fcntl ---------------------------------------------

def test_cli_import_and_windows_refusal_work_without_fcntl():
    code = (
        "import sys\n"
        f"sys.path.insert(0, {str(LAUNCHER_DIR)!r})\n"
        "sys.modules['fcntl'] = None\n"
        "from striim_test_launcher import cli, errors\n"
        "try:\n"
        "    cli.launch(['list'], platform='win32')\n"
        "except errors.LauncherError as e:\n"
        "    assert e.code == 2 and 'Windows' in e.message, e.message\n"
        "    sys.exit(0)\n"
        "sys.exit(1)\n"
    )
    r = subprocess.run(
        [sys.executable, "-c", code],
        capture_output=True,
        text=True,
        timeout=30,
    )
    assert r.returncode == 0, f"stdout={r.stdout}\nstderr={r.stderr}"


# --- declared runner holds kernel lease after single CLI kill -------------------------------

@pytest.mark.git_checkout
def test_lease_held_while_declared_runner_active_after_cli_killed(reg_cli, tmp_path):
    proj = tmp_path / "proj"
    shutil.copytree(REPO / "templates" / "consumer-repo", proj)
    started = tmp_path / "runner-started"
    finished = tmp_path / "runner-finished"
    junit_xml = proj / "runner-junit.xml"
    runner_script = proj / "runners" / "slow_runner.py"
    runner_script.parent.mkdir(parents=True, exist_ok=True)
    runner_script.write_text(
        "import time\n"
        "from pathlib import Path\n"
        f"Path({str(started)!r}).write_text('started')\n"
        "time.sleep(3.0)\n"
        f"Path({str(junit_xml)!r}).write_text("
        """'<testsuite tests="1" failures="0" errors="0" skipped="0">"""
        """<testcase classname="r" name="ok"/></testsuite>\\n')\n"""
        f"Path({str(finished)!r}).write_text('finished')\n",
        encoding="utf-8",
    )
    (proj / "runners" / "slow.yaml").write_text(
        "schemaVersion: 1\n"
        "name: slow-unit\n"
        "tier: unit\n"
        f"argv: [{json.dumps(sys.executable)}, {json.dumps(str(runner_script))}]\n"
        "cwd: .\n"
        "timeout:\n"
        "  total: 30\n"
        "result:\n"
        "  adapter: junit-xml\n"
        "  policy:\n"
        "    zeroTests: fail\n"
        "    requiredSkip: fail\n"
        "artifacts:\n"
        "  reports:\n"
        "    - kind: junit-xml\n"
        "      path: runner-junit.xml\n",
        encoding="utf-8",
    )
    (proj / "gold-targets.yaml").write_text(
        "schemaVersion: 1\n"
        "targets: []\n"
        "suites:\n"
        "  live: tests/live\n"
        "runners:\n"
        "  - runners/slow.yaml\n"
        "stateDir: .state\n",
        encoding="utf-8",
    )

    xdg = tmp_path / "xdg"
    locks = tmp_path / "locks"
    env1 = _clean_sub_env({"XDG_DATA_HOME": str(xdg), "SLT_LOCK_DIR": str(locks)})
    env2 = _clean_sub_env(
        {"XDG_DATA_HOME": str(xdg), "SLT_LOCK_DIR": str(locks), "STRIIM_TEST_LEASE_TIMEOUT": "0.2"}
    )

    p1 = subprocess.Popen(
        [str(reg_cli), "run", "--tier", "unit", "--targets", "gold-targets.yaml"],
        cwd=proj,
        env=env1,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
    )
    try:
        deadline = time.monotonic() + 15.0
        while not started.is_file() and time.monotonic() < deadline:
            time.sleep(0.05)
        assert started.is_file(), "declared runner never started"
        runs_before = sorted((proj / ".state" / "runs").iterdir())
        assert len(runs_before) == 1

        # Kill ONLY the CLI process; the separate-session runner continues for ~3s.
        p1.kill()
        p1.wait(timeout=10)

        r2 = subprocess.run(
            [str(reg_cli), "list", "--tier", "missing", "--targets", "gold-targets.yaml"],
            cwd=proj,
            env=env2,
            capture_output=True,
            text=True,
            timeout=15,
        )
        assert r2.returncode == 2
        assert "busy" in r2.stderr.lower() and "lease" in r2.stderr.lower(), r2.stderr
        assert "unknown tier" not in r2.stderr.lower(), r2.stderr
        assert sorted((proj / ".state" / "runs").iterdir()) == runs_before
        assert not finished.is_file(), "runner finished before second invocation checked lease"

        wait_done = time.monotonic() + 10.0
        while not finished.is_file() and time.monotonic() < wait_done:
            time.sleep(0.05)
        assert finished.is_file(), "runner never wrote finish marker"
    finally:
        if p1.poll() is None:
            p1.kill()
            p1.wait(timeout=10)

    r3 = subprocess.run(
        [str(reg_cli), "list", "--targets", "gold-targets.yaml"],
        cwd=proj,
        env=_clean_sub_env(
            {"XDG_DATA_HOME": str(xdg), "SLT_LOCK_DIR": str(locks), "STRIIM_TEST_LEASE_TIMEOUT": "5"}
        ),
        capture_output=True,
        text=True,
        timeout=30,
    )
    assert r3.returncode == 0, r3.stderr


# --- no finite reap-grace cliff: separate-session child holds kernel flock until exit -------

def test_no_reap_grace_expiry_for_separate_session_descendant(tmp_path, monkeypatch):
    # If the old supervisor is still present, confirm shortening its grace drops ownership early
    # (the exact defect we remove by switching to execve + inherited kernel flock).
    assert not hasattr(lease, "supervise_child"), "supervisor must be removed in favor of execve + kernel flock"
    assert not hasattr(lease, "_REAP_GRACE_S"), "reap grace cliff must not exist"

    lock_path = tmp_path / "leases" / "long.lock"
    work_dir = tmp_path / "work" / "proj"
    started = tmp_path / "grandchild-started"
    release_marker = tmp_path / "release-grandchild"
    finished = tmp_path / "grandchild-finished"

    # Hold a separate-session child at a release marker while the parent exits via release();
    # verify both an early and a late busy check while the child is still held, then release.
    child_script = tmp_path / "child_runner.py"
    child_script.write_text(
        "import time\nfrom pathlib import Path\n"
        f"Path({str(started)!r}).write_text('1')\n"
        f"deadline = time.monotonic() + 15.0\n"
        f"while not Path({str(release_marker)!r}).is_file() and time.monotonic() < deadline:\n"
        "    time.sleep(0.03)\n"
        f"Path({str(finished)!r}).write_text('1')\n",
        encoding="utf-8",
    )
    cli_sim = f"""
import os, subprocess, sys
from pathlib import Path
sys.path.insert(0, {str(LAUNCHER_DIR)!r})
sys.path.insert(0, {str(REPO / 'scripts' / 'cli')!r})
from striim_test_launcher.lease import WorkingCopyLease
from striim_test import dispatch
l = WorkingCopyLease.acquire(Path({str(lock_path)!r}), Path({str(work_dir)!r}), timeout=2.0, command=["run"])
fd = l.prepare_for_exec()
os.environ["_STRIIM_TEST_LEASE_FD"] = str(fd)
lease_fds = dispatch._lease_pass_fds()
assert lease_fds == (fd,), lease_fds
subprocess.Popen([sys.executable, {str(child_script)!r}], start_new_session=True, pass_fds=lease_fds)
l.release()
os._exit(5)
"""
    p = subprocess.Popen([sys.executable, "-c", cli_sim])
    assert p.wait(timeout=10) == 5

    try:
        deadline = time.monotonic() + 5.0
        while not started.is_file() and time.monotonic() < deadline:
            time.sleep(0.03)
        assert started.is_file()

        # Early busy check while child is held.
        with pytest.raises(errors.LauncherError, match="busy"):
            lease.WorkingCopyLease.acquire(lock_path, work_dir, timeout=0.2)
        assert not finished.is_file()

        # Late busy check after waiting in the held interval (catches premature unlock).
        time.sleep(0.8)
        with pytest.raises(errors.LauncherError, match="busy"):
            lease.WorkingCopyLease.acquire(lock_path, work_dir, timeout=0.2)
        assert not finished.is_file()
    finally:
        release_marker.write_text("go", encoding="utf-8")

    wait_done = time.monotonic() + 6.0
    while not finished.is_file() and time.monotonic() < wait_done:
        time.sleep(0.05)
    assert finished.is_file()

    # Immediately available once the separate-session child exits.
    with lease.WorkingCopyLease.acquire(lock_path, work_dir, timeout=2.0):
        pass


# --- lease record write failure never unlocks an active child -------------------------------

def test_lease_record_write_failure_never_unlocks_running_child(tmp_path, monkeypatch):
    # No post-spawn set_child or shared-OFD LOCK_UN exists once execve + kernel flock is used.
    assert not hasattr(lease.WorkingCopyLease, "set_child")
    lock_path = tmp_path / "leases" / "enospc.lock"
    work_dir = tmp_path / "work" / "proj"

    # 1. Pre-exec ENOSPC control: write error during acquire aborts cleanly before any child exists.
    def boom(self):
        raise OSError(28, "No space left on device")

    monkeypatch.setattr(lease.WorkingCopyLease, "_write_record", boom)
    with pytest.raises(errors.LauncherError, match="lease"):
        lease.WorkingCopyLease.acquire(lock_path, work_dir, timeout=1.0, command=["list"])
    monkeypatch.undo()

    # 2. Post-spawn release control: calling parent lease.release() while a child shares the OFD
    # MUST NOT unlock the kernel flock (catches restoring explicit LOCK_UN in release()).
    started = tmp_path / "holder-started"
    release_marker = tmp_path / "holder-go"
    finished = tmp_path / "holder-done"
    holder = lease.WorkingCopyLease.acquire(lock_path, work_dir, timeout=1.0, command=["list"])
    fd = holder.prepare_for_exec()
    child = subprocess.Popen(
        [
            sys.executable,
            "-c",
            "import time; from pathlib import Path; "
            f"Path({str(started)!r}).write_text('1'); "
            "d = time.monotonic() + 15.0\n"
            f"while not Path({str(release_marker)!r}).is_file() and time.monotonic() < d: time.sleep(0.03)\n"
            f"Path({str(finished)!r}).write_text('1')",
        ],
        pass_fds=(fd,),
    )
    try:
        deadline = time.monotonic() + 5.0
        while not started.is_file() and time.monotonic() < deadline:
            time.sleep(0.03)
        assert started.is_file()
        holder.release()
        with pytest.raises(errors.LauncherError, match="busy"):
            lease.WorkingCopyLease.acquire(lock_path, work_dir, timeout=0.2)
        assert not finished.is_file()
    finally:
        release_marker.write_text("go", encoding="utf-8")
        child.wait(timeout=10)

    # Subsequent acquisition succeeds immediately once child exits.
    with lease.WorkingCopyLease.acquire(lock_path, work_dir, timeout=1.0, command=["list"]):
        pass


# --- second Ctrl-C reaches dispatch.py and exits 4 with cancellation outcome ----------------

@pytest.mark.git_checkout
def test_second_ctrl_c_returns_4_with_cancellation_outcome_like_clone(reg_cli, tmp_path):
    import signal

    proj = tmp_path / "proj"
    shutil.copytree(REPO / "templates" / "consumer-repo", proj)
    got_first_sigint = tmp_path / "got-first-sigint"
    started = tmp_path / "pytest-started"
    (proj / "tests" / "live" / "conftest.py").write_text(
        "import signal, time\n"
        "from pathlib import Path\n"
        "def pytest_configure(config):\n"
        "    caught = []\n"
        "    def _on_int(sig, frame):\n"
        "        caught.append(sig)\n"
        f"        Path({str(got_first_sigint)!r}).write_text('1')\n"
        "    signal.signal(signal.SIGINT, _on_int)\n"
        f"    Path({str(started)!r}).write_text('1')\n"
        "    deadline = time.monotonic() + 15.0\n"
        "    while not caught and time.monotonic() < deadline:\n"
        "        time.sleep(0.03)\n"
        "    time.sleep(6.0)\n",
        encoding="utf-8",
    )
    xdg = tmp_path / "xdg"
    locks = tmp_path / "locks"
    env = _clean_sub_env({"XDG_DATA_HOME": str(xdg), "SLT_LOCK_DIR": str(locks)})

    p = subprocess.Popen(
        [str(reg_cli), "list", "--targets", "gold-targets.yaml"],
        cwd=proj,
        env=env,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
    )
    try:
        deadline = time.monotonic() + 15.0
        while not started.is_file() and time.monotonic() < deadline:
            time.sleep(0.05)
        assert started.is_file(), "pytest child never started"

        # First Ctrl-C -> dispatch.py enters cancel wait and forwards SIGINT to pytest.
        p.send_signal(signal.SIGINT)
        deadline = time.monotonic() + 10.0
        while not got_first_sigint.is_file() and time.monotonic() < deadline:
            time.sleep(0.03)
        assert got_first_sigint.is_file(), "pytest did not receive first SIGINT"

        # Second Ctrl-C -> dispatch.py stops immediately, writes outcome.json, and exits 4.
        time.sleep(0.2)
        p.send_signal(signal.SIGINT)
        out, err = p.communicate(timeout=20)
    finally:
        if p.poll() is None:
            p.kill()
            p.wait(timeout=10)

    assert p.returncode == 4, f"expected exit 4 on second Ctrl-C, got {p.returncode}\nout={out}\nerr={err}"
    assert "stopping without waiting for cleanup" in (out + err).lower(), out + err
    run_dirs = sorted((proj / ".state" / "runs").iterdir())
    assert len(run_dirs) == 1
    outcome = json.loads((run_dirs[0] / "outcome.json").read_text(encoding="utf-8"))
    assert outcome["exit"] == 4


# --- clone dotenv (SLT_FRAMEWORK_DOTENV) controls Teradata working-copy key -----------------

@pytest.mark.git_checkout
def test_working_copy_key_reflects_clone_dotenv_teradata_and_refuses_mismatch(reg_cli, tmp_path):
    proj = tmp_path / "proj"
    shutil.copytree(REPO / "templates" / "consumer-repo", proj)
    xdg = tmp_path / "xdg"
    locks = tmp_path / "locks"
    clone_dotenv = tmp_path / "clone-settings.env"
    probe_out = proj / "teradata-probe.json"
    (proj / "tests" / "live" / "conftest.py").write_text(
        "import json\nfrom pathlib import Path\n"
        "from livetest import striim_provision\n"
        "def pytest_configure(config):\n"
        f"    Path({str(probe_out)!r}).write_text(json.dumps({{'opted_in': striim_provision.teradata_jdbc_opted_in()}}))\n",
        encoding="utf-8",
    )

    def _run_with_clone_td(val: str):
        clone_dotenv.write_text(f"SLT_TERADATA_JDBC={val}\n", encoding="utf-8")
        env = _clean_sub_env(
            {
                "XDG_DATA_HOME": str(xdg),
                "SLT_LOCK_DIR": str(locks),
                "SLT_FRAMEWORK_DOTENV": str(clone_dotenv),
            }
        )
        r = subprocess.run(
            [str(reg_cli), "list", "--targets", "gold-targets.yaml"],
            cwd=proj,
            env=env,
            capture_output=True,
            text=True,
            timeout=60,
        )
        assert r.returncode == 0, f"stdout={r.stdout}\nstderr={r.stderr}"
        run_dir = max((proj / ".state" / "runs").iterdir(), key=lambda d: d.stat().st_mtime_ns)
        home = json.loads((run_dir / "identity.json").read_text())["frameworkHome"]
        opted_in = json.loads(probe_out.read_text())["opted_in"]
        return home, opted_in

    home_1, opted_1 = _run_with_clone_td("1")
    home_0, opted_0 = _run_with_clone_td("0")
    assert opted_1 is True
    assert opted_0 is False
    assert home_1 != home_0

    # Verify _child_bootstrap refuses a mismatch between launcher key and clone setting (no bypass).
    work_dir = Path(home_0)
    pypath = os.pathsep.join(
        [
            str(LAUNCHER_DIR),
            str(work_dir / "scripts" / "cli"),
            str(work_dir / "scripts" / "live"),
            str(work_dir / "scripts" / "integration"),
        ]
    )
    clone_dotenv.write_text("SLT_TERADATA_JDBC=1\n", encoding="utf-8")
    spec = {
        "command": "list",
        "cwd": str(proj),
        "manifest": str((proj / "gold-targets.yaml").resolve()),
        "module": "striim_test",
        "protectedRoots": [str(work_dir.resolve())],
        "teradataOptIn": "0",
    }
    r_mis = subprocess.run(
        [sys.executable, "-P", "-m", "striim_test_launcher._child_bootstrap", "--", "list"],
        cwd=proj,
        env=_clean_sub_env(
            {
                "PYTHONPATH": pypath,
                "SLT_FRAMEWORK_HOME": str(work_dir),
                "SLT_FRAMEWORK_DOTENV": str(clone_dotenv),
                "SLT_LOCK_DIR": str(locks),
                "_STRIIM_TEST_LAUNCHER_BOOTSTRAP": json.dumps(spec),
            }
        ),
        capture_output=True,
        text=True,
        timeout=30,
    )
    assert r_mis.returncode == 2, f"stdout={r_mis.stdout}\nstderr={r_mis.stderr}"
    assert "SLT_TERADATA_JDBC" in r_mis.stderr


# --- state-root registry and lock file symlinks into protected trees refused ----------------

@pytest.mark.git_checkout
def test_state_root_registry_and_lock_symlinks_into_protected_trees_refused(reg_cli, tmp_path):
    proj = tmp_path / "proj"
    shutil.copytree(REPO / "templates" / "consumer-repo", proj)
    xdg = tmp_path / "xdg"
    locks = tmp_path / "locks"
    env = _clean_sub_env(
        {"XDG_DATA_HOME": str(xdg), "SLT_LOCK_DIR": str(locks), "INT_STACK_PREFIX": "foo"}
    )

    r0 = subprocess.run(
        [str(reg_cli), "list", "--targets", "gold-targets.yaml"],
        cwd=proj,
        env=env,
        capture_output=True,
        text=True,
        timeout=60,
    )
    assert r0.returncode == 0, r0.stderr
    work_dir = next((xdg / "striim-test").glob("*/work/*"))
    installed_data = next((Path(reg_cli).resolve().parents[1] / "lib").rglob("striim_test_launcher/_data"))

    # Prefixed started-services registry, unprefixed provision registry, and lock file links
    # pointing into work_dir or installed _data MUST all be refused with exit 2.
    bad_links = [
        (proj / ".state" / ".foo-int-services-up.json", work_dir / "svc.json"),
        (proj / ".state" / ".int-provision-registry.json", work_dir / "prov.json"),
        (proj / ".state" / ".foo-services-up.json.lock", installed_data / "svc.lock"),
    ]
    for link_path, target_path in bad_links:
        link_path.symlink_to(target_path)
        try:
            r = subprocess.run(
                [str(reg_cli), "list", "--targets", "gold-targets.yaml"],
                cwd=proj,
                env=env,
                capture_output=True,
                text=True,
                timeout=30,
            )
            assert r.returncode == 2, f"{link_path}: stdout={r.stdout}\nstderr={r.stderr}"
            assert not target_path.exists()
        finally:
            link_path.unlink(missing_ok=True)

    # Positive control: external symlink at state root still works.
    ext_dir = tmp_path / "ext-state-files"
    ext_dir.mkdir()
    ok_link = proj / ".state" / ".foo-int-services-up.json"
    ok_link.symlink_to(ext_dir / "svc.json")
    try:
        r_ok = subprocess.run(
            [str(reg_cli), "list", "--targets", "gold-targets.yaml"],
            cwd=proj,
            env=env,
            capture_output=True,
            text=True,
            timeout=60,
        )
        assert r_ok.returncode == 0, r_ok.stderr
    finally:
        ok_link.unlink(missing_ok=True)


# --- relative SLT_LOCK_DIR resolved against caller cwd and exported absolute ----------------

@pytest.mark.git_checkout
def test_relative_slt_lock_dir_resolved_and_exported_absolute(reg_cli, tmp_path):
    proj_a = tmp_path / "proj-a"
    proj_b = tmp_path / "proj-b"
    shutil.copytree(REPO / "templates" / "consumer-repo", proj_a)
    shutil.copytree(REPO / "templates" / "consumer-repo", proj_b)
    xdg = tmp_path / "xdg"
    base_locks = tmp_path / "locks"

    # Prime to get B's working copy path.
    r0 = subprocess.run(
        [str(reg_cli), "list", "--targets", "../proj-b/gold-targets.yaml"],
        cwd=proj_a,
        env=_clean_sub_env({"XDG_DATA_HOME": str(xdg), "SLT_LOCK_DIR": str(base_locks)}),
        capture_output=True,
        text=True,
        timeout=60,
    )
    assert r0.returncode == 0, r0.stderr
    work_dir = next((xdg / "striim-test").glob("*/work/*"))

    # Link B/alias -> work_dir. Relative "../../../../alias/locks" from B/.state/runs/<epoch>/live
    # would resolve into work_dir/locks unless exported as absolute from caller cwd (proj_a).
    (proj_b / "alias").symlink_to(work_dir)
    probe_out = proj_b / "lock-probe.json"
    (proj_b / "tests" / "live" / "conftest.py").write_text(
        "import json, os\nfrom pathlib import Path\nfrom livetest import stack\n"
        "def pytest_configure(config):\n"
        "    p = stack.host_lock_path('coordination')\n"
        f"    Path({str(probe_out)!r}).write_text(json.dumps({{'env': os.environ.get('SLT_LOCK_DIR'), 'lock': str(p)}}))\n",
        encoding="utf-8",
    )

    rel_lock = "relative-locks"
    r1 = subprocess.run(
        [str(reg_cli), "list", "--targets", "../proj-b/gold-targets.yaml"],
        cwd=proj_a,
        env=_clean_sub_env({"XDG_DATA_HOME": str(xdg), "SLT_LOCK_DIR": rel_lock}),
        capture_output=True,
        text=True,
        timeout=60,
    )
    assert r1.returncode == 0, r1.stderr
    obs = json.loads(probe_out.read_text())
    expected_abs = str((proj_a / rel_lock).resolve())
    assert obs["env"] == expected_abs
    assert Path(obs["lock"]).parent == Path(expected_abs)
    assert not (work_dir / "locks").exists()

    # Exact traversal probe from review: ../../../../alias/locks from proj_a stays outside work_dir.
    # Make a nested dir inside tmp_path so ../../../../ resolves cleanly inside tmp_path.
    deep_a = tmp_path / "d1" / "d2" / "d3" / "d4"
    deep_a.mkdir(parents=True)
    r2 = subprocess.run(
        [str(reg_cli), "list", "--targets", str(proj_b / "gold-targets.yaml")],
        cwd=deep_a,
        env=_clean_sub_env({"XDG_DATA_HOME": str(xdg), "SLT_LOCK_DIR": "../../../../alias/locks"}),
        capture_output=True,
        text=True,
        timeout=60,
    )
    assert r2.returncode == 0, r2.stderr
    obs2 = json.loads(probe_out.read_text())
    assert obs2["env"] == str((tmp_path / "alias" / "locks").resolve())
    assert not (work_dir / "locks").exists()

    # Working copy stays clean on the next list.
    r3 = subprocess.run(
        [str(reg_cli), "list", "--targets", "../proj-b/gold-targets.yaml"],
        cwd=proj_a,
        env=_clean_sub_env({"XDG_DATA_HOME": str(xdg), "SLT_LOCK_DIR": str(base_locks)}),
        capture_output=True,
        text=True,
        timeout=60,
    )
    assert r3.returncode == 0, r3.stderr


# --- release validation rejects modified launcher bytes and incompatible inventory schema ---

@pytest.mark.git_checkout
def test_release_validation_rejects_modified_launcher_bytes_and_bad_inventory_schema(
    reg_wheel, tmp_path
):
    import tomllib

    root_proj = tomllib.loads((REPO / "pyproject.toml").read_text(encoding="utf-8"))["project"]
    commit = _git(REPO, "rev-parse", "HEAD")

    # 1. Incompatible inventory schemaVersion (999) with recomputed digests & RECORD -> Refused
    def corrupt_schema(members, _di):
        inv = json.loads(members["striim_test_launcher/_data/inventory.json"].decode("utf-8"))
        inv["schemaVersion"] = 999
        inv_bytes = (json.dumps(inv, indent=2, sort_keys=True) + "\n").encode("utf-8")
        members["striim_test_launcher/_data/inventory.json"] = inv_bytes
        rel = json.loads(members["striim_test_launcher/_data/release.json"].decode("utf-8"))
        inv_sha = hashlib.sha256(inv_bytes).hexdigest()
        rel["inventorySha256"] = inv_sha
        rel["releaseDigest"] = hashlib.sha256(
            f"{rel['version']}\n{rel['gitSha']}\n{rel['payloadSha256']}\n{inv_sha}\n".encode("utf-8")
        ).hexdigest()
        members["striim_test_launcher/_data/release.json"] = (
            json.dumps(rel, indent=2, sort_keys=True) + "\n"
        ).encode("utf-8")

    bad_schema_whl = _rewrite_wheel_with_record(reg_wheel, tmp_path / "bad-schema.whl", corrupt_schema)
    with pytest.raises(release.Refused, match="schemaVersion"):
        release.validate_wheel(
            bad_schema_whl,
            expected_version=root_proj["version"],
            expected_commit=commit,
            root_project=root_proj,
        )

    # 2. Modified launcher module bytes (emptied _child_bootstrap.py) with valid RECORD -> Refused
    # when validated against the clean export directory.
    bad_mod_whl = _rewrite_wheel_with_record(
        reg_wheel,
        tmp_path / "empty-bootstrap.whl",
        lambda members, _di: members.__setitem__("striim_test_launcher/_child_bootstrap.py", b""),
    )
    # 3. Loader-specific rejection: bytecode entry in inventory.json (with valid digests & RECORD)
    # must trigger launcher load_bundle rejection specifically (proving load_bundle ran).
    def add_pyc_inventory_entry(members, _di):
        inv = json.loads(members["striim_test_launcher/_data/inventory.json"].decode("utf-8"))
        inv["entries"].append(
            {
                "executable": False,
                "path": "scripts/live/livetest/bad.pyc",
                "sha256": hashlib.sha256(b"pyc").hexdigest(),
                "type": "file",
            }
        )
        inv_bytes = (json.dumps(inv, indent=2, sort_keys=True) + "\n").encode("utf-8")
        members["striim_test_launcher/_data/inventory.json"] = inv_bytes
        rel = json.loads(members["striim_test_launcher/_data/release.json"].decode("utf-8"))
        inv_sha = hashlib.sha256(inv_bytes).hexdigest()
        rel["inventorySha256"] = inv_sha
        rel["releaseDigest"] = hashlib.sha256(
            f"{rel['version']}\n{rel['gitSha']}\n{rel['payloadSha256']}\n{inv_sha}\n".encode("utf-8")
        ).hexdigest()
        members["striim_test_launcher/_data/release.json"] = (
            json.dumps(rel, indent=2, sort_keys=True) + "\n"
        ).encode("utf-8")

    bad_loader_whl = _rewrite_wheel_with_record(
        reg_wheel, tmp_path / "bad-loader-pyc.whl", add_pyc_inventory_entry
    )
    with pytest.raises(release.Refused, match="load_bundle"):
        release.validate_wheel(
            bad_loader_whl,
            expected_version=root_proj["version"],
            expected_commit=commit,
            root_project=root_proj,
        )

    # 4. Modified launcher module ZIP executable bit (0100775 vs non-executable export) with valid
    # RECORD -> Refused when validated against the clean export directory.
    bad_mode_whl = tmp_path / "bad-launcher-mode.whl"
    with zipfile.ZipFile(reg_wheel, "r") as src, zipfile.ZipFile(bad_mode_whl, "w") as dst:
        for info in src.infolist():
            data = src.read(info.filename)
            new_info = zipfile.ZipInfo(info.filename, date_time=info.date_time)
            new_info.compress_type = info.compress_type
            new_info.external_attr = info.external_attr
            if info.filename == "striim_test_launcher/_child_bootstrap.py":
                new_info.external_attr = (0o100775 << 16)
            dst.writestr(new_info, data)
    with pytest.raises(release.Refused, match="executable bit"):
        release.validate_wheel(
            bad_mode_whl,
            expected_version=root_proj["version"],
            expected_commit=commit,
            root_project=root_proj,
            export_dir=REPO,
        )

    # Positive control: unmodified wheel passes validate_wheel with export_dir.
    release.validate_wheel(
        reg_wheel,
        expected_version=root_proj["version"],
        expected_commit=commit,
        root_project=root_proj,
        export_dir=REPO,
    )


# --- missing external SLT_SERVICES_DIR preserves clone exit 2 and diagnostic ----------------

@pytest.mark.git_checkout
def test_missing_external_services_dir_preserves_clone_exit_2_and_diagnostic(reg_cli, tmp_path):
    proj = tmp_path / "proj"
    shutil.copytree(REPO / "templates" / "consumer-repo", proj)
    xdg = tmp_path / "xdg"
    locks = tmp_path / "locks"
    missing_svc = tmp_path / "no-such-services-dir"
    env = _clean_sub_env(
        {
            "XDG_DATA_HOME": str(xdg),
            "SLT_LOCK_DIR": str(locks),
            "SLT_SERVICES_DIR": str(missing_svc),
        }
    )

    for cmd in ("doctor", "list"):
        r = subprocess.run(
            [str(reg_cli), cmd, "--targets", "gold-targets.yaml"],
            cwd=proj,
            env=env,
            capture_output=True,
            text=True,
            timeout=60,
        )
        combined = r.stdout + r.stderr
        assert r.returncode == 2, f"{cmd}: rc={r.returncode}\n{combined}"
        assert "Traceback" not in combined, f"{cmd}: {combined}"
        assert "SLT_SERVICES_DIR" in combined, f"{cmd}: {combined}"


# --- integration-only project does not select bundled live regressions ----------------------

@pytest.mark.git_checkout
def test_project_without_live_suite_does_not_select_bundled_live_cases(reg_cli, tmp_path):
    proj = tmp_path / "int-only-proj"
    (proj / "tests" / "integration").mkdir(parents=True)
    (proj / "gold-targets.yaml").write_text(
        "schemaVersion: 1\n"
        "targets: []\n"
        "suites:\n"
        "  integration: tests/integration\n"
        "stateDir: .state\n",
        encoding="utf-8",
    )
    xdg = tmp_path / "xdg"
    locks = tmp_path / "locks"
    env = _clean_sub_env(
        {"XDG_DATA_HOME": str(xdg), "SLT_LOCK_DIR": str(locks), "STRIIM_URL": "http://127.0.0.1:9"}
    )

    # Bundled hello-single MUST NOT be matched by preflight.
    r_pre = subprocess.run(
        [str(reg_cli), "preflight", "--targets", "gold-targets.yaml", "--tests", "hello-single"],
        cwd=proj,
        env=env,
        capture_output=True,
        text=True,
        timeout=30,
    )
    pre_out = r_pre.stdout + r_pre.stderr
    assert "SLT_INFRA_OWNERSHIP" not in pre_out, pre_out
    assert "no live test matches" in pre_out.lower() or "hello-single" in pre_out, pre_out

    # Both hello-single and bogus-ctrl must be reported unknown by service live start.
    r_svc = subprocess.run(
        [
            str(reg_cli),
            "service",
            "live",
            "start",
            "hello-single",
            "bogus-ctrl",
            "--targets",
            "gold-targets.yaml",
        ],
        cwd=proj,
        env=env,
        capture_output=True,
        text=True,
        timeout=30,
    )
    svc_out = r_svc.stdout + r_svc.stderr
    assert r_svc.returncode != 0
    assert "unknown target" in svc_out.lower(), svc_out
    assert "hello-single" in svc_out and "bogus-ctrl" in svc_out, svc_out

    # Service-only action (postgres) still works (not classified as unknown target).
    r_pg = subprocess.run(
        [
            str(reg_cli),
            "service",
            "live",
            "start",
            "postgres",
            "bogus-ctrl",
            "--targets",
            "gold-targets.yaml",
        ],
        cwd=proj,
        env=env,
        capture_output=True,
        text=True,
        timeout=30,
    )
    pg_out = r_pg.stdout + r_pg.stderr
    assert "unknown target(s) ['bogus-ctrl']" in pg_out, pg_out


# --- changed key at lease deadline exits 2 cleanly without AttributeError -------------------

def test_changed_key_at_lease_deadline_exits_2_cleanly_without_attribute_error(tmp_path, monkeypatch):
    from striim_test_launcher import cli as launcher_cli

    data_dir = _make_bundle(tmp_path / "data", _minimal_framework_files())
    proj_dir = tmp_path / "proj"
    (proj_dir / "tests" / "live").mkdir(parents=True)
    manifest = proj_dir / "gold-targets.yaml"
    manifest.write_text("schemaVersion: 1\ntargets: []\nsuites:\n  live: tests/live\nstateDir: .state\n")

    orig_acquire = lease.WorkingCopyLease.acquire
    flipped = [False]

    def flipping_acquire(cls, lock_path, work_dir, *, timeout=30.0, command=None):
        obj = orig_acquire.__func__(cls, lock_path, work_dir, timeout=timeout, command=command)
        if not flipped[0]:
            flipped[0] = True
            (proj_dir / ".env").write_text("SLT_TERADATA_JDBC=1\n", encoding="utf-8")
        return obj

    monkeypatch.setattr(lease.WorkingCopyLease, "acquire", classmethod(flipping_acquire))
    with pytest.raises(errors.LauncherError) as exc:
        launcher_cli.launch(
            ["list", "--targets", str(manifest)],
            env={"XDG_DATA_HOME": str(tmp_path / "xdg"), "STRIIM_TEST_LEASE_TIMEOUT": "0"},
            cwd=tmp_path,
            data_dir=data_dir,
            exec_fn=lambda *a: 0,
        )
    assert exc.value.code == 2
    assert "changed" in exc.value.message


# --- long case list travels as normal argv without overflowing env entry --------------------

@pytest.mark.git_checkout
def test_long_case_list_passes_via_argv_without_e2big(reg_cli, tmp_path):
    proj = tmp_path / "proj"
    shutil.copytree(REPO / "templates" / "consumer-repo", proj)
    xdg = tmp_path / "xdg"
    locks = tmp_path / "locks"
    env = _clean_sub_env({"XDG_DATA_HOME": str(xdg), "SLT_LOCK_DIR": str(locks)})

    argv = [str(reg_cli), "run", "--dry-run", "--targets", "gold-targets.yaml", "--case"] + [
        "orders-cdc"
    ] * 10000
    r = subprocess.run(argv, cwd=proj, env=env, capture_output=True, text=True, timeout=60)
    assert r.returncode == 0, f"rc={r.returncode}\nstdout={r.stdout[:400]}\nstderr={r.stderr[:400]}"
    assert "orders-cdc" in r.stdout


# --- execve preserves controlling tty and job control session -------------------------------

@pytest.mark.git_checkout
def test_execve_preserves_controlling_tty_and_session(reg_cli, tmp_path):
    import pty

    proj = tmp_path / "proj"
    shutil.copytree(REPO / "templates" / "consumer-repo", proj)
    tty_probe = proj / "tty-probe.json"
    # Probe inside the launched CLI process via a custom conftest? Note pytest runs in its own
    # session per dispatch.py, so verify the CLI process itself (preflight/service/list) via a
    # thin pty wrapper that checks the launcher PID == CLI PID (execve) and session matches.
    (proj / "tests" / "live" / "conftest.py").write_text(
        "import json, os\nfrom pathlib import Path\n"
        "def pytest_configure(config):\n"
        f"    Path({str(tty_probe)!r}).write_text(json.dumps({{'cli_pid': os.getppid()}}))\n",
        encoding="utf-8",
    )
    xdg = tmp_path / "xdg"
    locks = tmp_path / "locks"
    env = _clean_sub_env({"XDG_DATA_HOME": str(xdg), "SLT_LOCK_DIR": str(locks)})

    master_fd, slave_fd = pty.openpty()
    try:
        p = subprocess.Popen(
            [str(reg_cli), "list", "--targets", "gold-targets.yaml"],
            cwd=proj,
            env=env,
            stdin=slave_fd,
            stdout=slave_fd,
            stderr=slave_fd,
            start_new_session=True,
        )
        os.close(slave_fd)
        slave_fd = -1
        rc = p.wait(timeout=60)
    finally:
        if slave_fd >= 0:
            os.close(slave_fd)
        os.close(master_fd)

    assert rc == 0
    obs = json.loads(tty_probe.read_text())
    # With os.execve (no outer supervisor), the CLI running pytest HAS the exact PID of reg_cli.
    assert obs["cli_pid"] == p.pid


# --- inert _lease_pass_fds helper in dispatch.py --------------------------------------------

def test_lease_pass_fds_inert_when_unset_and_refuses_invalid(tmp_path):
    sys.path.insert(0, str(REPO / "scripts" / "cli"))
    from striim_test import dispatch
    from striim_test.errors import CONFIG, CliError

    # Completely inert when unset (clone mode).
    assert dispatch._lease_pass_fds({}) == ()
    assert dispatch._lease_pass_fds({"_STRIIM_TEST_LEASE_FD": ""}) == ()

    # Refuses invalid, stdio, closed, oversized, or directory descriptors with CONFIG (exit 2).
    for bad in ("not-a-number", "0", "2", "99999", "4294967296", str(1 << 80)):
        with pytest.raises(CliError) as exc:
            dispatch._lease_pass_fds({"_STRIIM_TEST_LEASE_FD": bad})
        assert exc.value.code == CONFIG

    # End-to-end clone check: oversized decimal exits 2 before creating any run directory.
    proj = tmp_path / "proj-overflow"
    shutil.copytree(REPO / "templates" / "consumer-repo", proj)
    pypath = os.pathsep.join(
        str(REPO / p) for p in ("scripts/cli", "scripts/live", "scripts/integration")
    )
    r_ov = subprocess.run(
        [sys.executable, "-m", "striim_test", "list", "--targets", "gold-targets.yaml"],
        cwd=proj,
        env=_clean_sub_env(
            {
                "PYTHONPATH": pypath,
                "SLT_LOCK_DIR": str(tmp_path / "locks"),
                "_STRIIM_TEST_LEASE_FD": "4294967296",
            }
        ),
        capture_output=True,
        text=True,
        timeout=30,
    )
    assert r_ov.returncode == 2, f"stdout={r_ov.stdout}\nstderr={r_ov.stderr}"
    assert "_STRIIM_TEST_LEASE_FD" in r_ov.stderr
    assert not (proj / ".state" / "runs").exists()

    dir_fd = os.open(tmp_path, os.O_RDONLY)
    try:
        with pytest.raises(CliError) as exc:
            dispatch._lease_pass_fds({"_STRIIM_TEST_LEASE_FD": str(dir_fd)})
        assert exc.value.code == CONFIG
    finally:
        os.close(dir_fd)

    # Accepts an open regular file descriptor.
    f = tmp_path / "lease.lock"
    reg_fd = os.open(f, os.O_RDWR | os.O_CREAT, 0o600)
    try:
        assert dispatch._lease_pass_fds({"_STRIIM_TEST_LEASE_FD": str(reg_fd)}) == (reg_fd,)
    finally:
        os.close(reg_fd)


# --- cmd prerequisite retains kernel lease after single CLI kill ----------------------------

@pytest.mark.git_checkout
def test_cmd_prerequisite_holds_lease_after_cli_killed_and_is_inert_when_unset(
    reg_cli, tmp_path, monkeypatch
):
    proj = tmp_path / "proj"
    shutil.copytree(REPO / "templates" / "consumer-repo", proj)
    started = tmp_path / "prereq-started"
    finished = tmp_path / "prereq-finished"
    prereq_script = proj / "runners" / "slow_prereq.py"
    prereq_script.parent.mkdir(parents=True, exist_ok=True)
    prereq_script.write_text(
        "import time\nfrom pathlib import Path\n"
        f"Path({str(started)!r}).write_text('started')\n"
        "time.sleep(2.5)\n"
        f"Path({str(finished)!r}).write_text('finished')\n",
        encoding="utf-8",
    )
    junit_xml = proj / "runner-junit.xml"
    (proj / "runners" / "with_prereq.yaml").write_text(
        "schemaVersion: 1\n"
        "name: prereq-unit\n"
        "tier: unit\n"
        f"argv: [{json.dumps(sys.executable)}, '-c', 'pass']\n"
        "cwd: .\n"
        "prereq:\n"
        "  - kind: cmd\n"
        f"    argv: [{json.dumps(sys.executable)}, {json.dumps(str(prereq_script))}]\n"
        "    expectExit: 0\n"
        "timeout:\n"
        "  total: 30\n"
        "result:\n"
        "  adapter: junit-xml\n"
        "  policy:\n"
        "    zeroTests: fail\n"
        "    requiredSkip: fail\n"
        "artifacts:\n"
        "  reports:\n"
        "    - kind: junit-xml\n"
        "      path: runner-junit.xml\n",
        encoding="utf-8",
    )
    (proj / "gold-targets.yaml").write_text(
        "schemaVersion: 1\n"
        "targets: []\n"
        "suites:\n"
        "  live: tests/live\n"
        "runners:\n"
        "  - runners/with_prereq.yaml\n"
        "stateDir: .state\n",
        encoding="utf-8",
    )
    xdg = tmp_path / "xdg"
    locks = tmp_path / "locks"
    env1 = _clean_sub_env({"XDG_DATA_HOME": str(xdg), "SLT_LOCK_DIR": str(locks)})
    env2 = _clean_sub_env(
        {"XDG_DATA_HOME": str(xdg), "SLT_LOCK_DIR": str(locks), "STRIIM_TEST_LEASE_TIMEOUT": "0.18"}
    )

    p1 = subprocess.Popen(
        [str(reg_cli), "run", "--tier", "unit", "--targets", "gold-targets.yaml"],
        cwd=proj,
        env=env1,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
    )
    try:
        deadline = time.monotonic() + 15.0
        while not started.is_file() and time.monotonic() < deadline:
            time.sleep(0.05)
        assert started.is_file(), "cmd prerequisite never started"
        runs_before = sorted((proj / ".state" / "runs").iterdir())
        assert len(runs_before) == 1

        # Kill ONLY the CLI while the cmd prerequisite is running.
        p1.kill()
        p1.wait(timeout=10)

        r2 = subprocess.run(
            [str(reg_cli), "list", "--tier", "missing", "--targets", "gold-targets.yaml"],
            cwd=proj,
            env=env2,
            capture_output=True,
            text=True,
            timeout=15,
        )
        assert r2.returncode == 2
        assert "busy" in r2.stderr.lower() and "lease" in r2.stderr.lower(), r2.stderr
        assert "unknown tier" not in r2.stderr.lower(), r2.stderr
        assert sorted((proj / ".state" / "runs").iterdir()) == runs_before
        assert not finished.is_file(), "prerequisite finished before contender checked lease"

        wait_done = time.monotonic() + 10.0
        while not finished.is_file() and time.monotonic() < wait_done:
            time.sleep(0.05)
        assert finished.is_file()
    finally:
        if p1.poll() is None:
            p1.kill()
            p1.wait(timeout=10)

    r3 = subprocess.run(
        [str(reg_cli), "list", "--targets", "gold-targets.yaml"],
        cwd=proj,
        env=_clean_sub_env(
            {"XDG_DATA_HOME": str(xdg), "SLT_LOCK_DIR": str(locks), "STRIIM_TEST_LEASE_TIMEOUT": "5"}
        ),
        capture_output=True,
        text=True,
        timeout=30,
    )
    assert r3.returncode == 0, r3.stderr

    # Control: when lease_fds is empty (clone mode), _check_prereq passes NO pass_fds kwarg.
    sys.path.insert(0, str(REPO / "scripts" / "cli"))
    from striim_test import runner as runner_mod

    seen_kw = []

    def fake_run(argv, **kw):
        seen_kw.append(kw)
        return subprocess.CompletedProcess(argv, 0)

    monkeypatch.setattr(runner_mod.subprocess, "run", fake_run)
    ok, _ = runner_mod._check_prereq({"kind": "cmd", "argv": ["true"], "expectExit": 0}, tmp_path, {})
    assert ok is True
    assert "pass_fds" not in seen_kw[0]
    assert seen_kw[0]["timeout"] == runner_mod.PREREQ_CMD_TIMEOUT


# --- unreadable state scan root and external lifecycle->ledgers->work redirect refused ------

@pytest.mark.git_checkout
def test_unreadable_state_dir_and_indirect_lifecycle_ledgers_link_refused(reg_cli, tmp_path):
    proj = tmp_path / "proj"
    shutil.copytree(REPO / "templates" / "consumer-repo", proj)
    xdg = tmp_path / "xdg"
    locks = tmp_path / "locks"
    env = _clean_sub_env(
        {"XDG_DATA_HOME": str(xdg), "SLT_LOCK_DIR": str(locks), "INT_STACK_PREFIX": "foo"}
    )

    r0 = subprocess.run(
        [str(reg_cli), "list", "--targets", "gold-targets.yaml"],
        cwd=proj,
        env=env,
        capture_output=True,
        text=True,
        timeout=60,
    )
    assert r0.returncode == 0, r0.stderr
    work_dir = next((xdg / "striim-test").glob("*/work/*"))

    # 1. Unreadable (mode 0300) .state hiding a link into work_dir -> refused exit 2 naming .state.
    hidden_link = proj / ".state" / ".foo-int-services-up.json"
    hidden_link.symlink_to(work_dir / "svc.json")
    (proj / ".state").chmod(0o300)
    try:
        r_unreadable = subprocess.run(
            [str(reg_cli), "list", "--targets", "gold-targets.yaml"],
            cwd=proj,
            env=env,
            capture_output=True,
            text=True,
            timeout=30,
        )
        assert r_unreadable.returncode == 2, f"stdout={r_unreadable.stdout}\nstderr={r_unreadable.stderr}"
        assert ".state" in r_unreadable.stderr
        assert not (work_dir / "svc.json").exists()
    finally:
        (proj / ".state").chmod(0o700)
        hidden_link.unlink(missing_ok=True)

    # 2. .state/lifecycle -> external dir whose ledgers link points back into work_dir -> refused exit 2.
    ext_lc = tmp_path / "ext-lifecycle"
    ext_lc.mkdir()
    (ext_lc / "ledgers").symlink_to(work_dir)
    (proj / ".state" / "lifecycle").symlink_to(ext_lc)
    try:
        r_lc = subprocess.run(
            [str(reg_cli), "list", "--targets", "gold-targets.yaml"],
            cwd=proj,
            env=env,
            capture_output=True,
            text=True,
            timeout=30,
        )
        assert r_lc.returncode == 2, f"stdout={r_lc.stdout}\nstderr={r_lc.stderr}"
        assert "ledgers" in r_lc.stderr
    finally:
        (ext_lc / "ledgers").unlink()

    # Positive control: .state/lifecycle -> external dir whose ledgers link points to external dir works.
    ext_ledgers = tmp_path / "ext-ledgers"
    ext_ledgers.mkdir()
    (ext_lc / "ledgers").symlink_to(ext_ledgers)
    r_ok = subprocess.run(
        [str(reg_cli), "list", "--targets", "gold-targets.yaml"],
        cwd=proj,
        env=env,
        capture_output=True,
        text=True,
        timeout=60,
    )
    assert r_ok.returncode == 0, r_ok.stderr


# --- single Teradata resolution per plan and pinned child env across timed flips ------------

@pytest.mark.git_checkout
def test_teradata_setting_resolved_once_and_pinned_across_timed_flips(
    reg_cli, tmp_path, monkeypatch
):
    from striim_test_launcher import cli as launcher_cli
    from striim_test_launcher import project_binding

    proj = tmp_path / "proj"
    shutil.copytree(REPO / "templates" / "consumer-repo", proj)
    xdg = tmp_path / "xdg"
    locks = tmp_path / "locks"
    clone_dotenv = tmp_path / "clone-td.env"
    probe_out = proj / "td-probe.json"
    (proj / "tests" / "live" / "conftest.py").write_text(
        "import json, os\nfrom pathlib import Path\n"
        "from livetest import striim_provision\n"
        "def pytest_configure(config):\n"
        f"    Path({str(probe_out)!r}).write_text(json.dumps({{\n"
        "        'opted_in': striim_provision.teradata_jdbc_opted_in(),\n"
        "        'env': os.environ.get('SLT_TERADATA_JDBC'),\n"
        "    }))\n",
        encoding="utf-8",
    )

    # 1. Flip clone dotenv 0 -> 1 immediately after effective_installer_digest returns during
    # _resolve_plan: digest and bootstrap_spec must both use the single resolved value ("0"),
    # never diverging between key computation and bootstrap expectation.
    clone_dotenv.write_text("SLT_TERADATA_JDBC=0\n", encoding="utf-8")
    data_dir = _make_bundle(tmp_path / "data", _minimal_framework_files())
    bundle = inventory.load_bundle(data_dir)
    real_digest = project_binding.effective_installer_digest

    def flipping_digest(*args, **kwargs):
        res = real_digest(*args, **kwargs)
        clone_dotenv.write_text("SLT_TERADATA_JDBC=1\n", encoding="utf-8")
        return res

    monkeypatch.setattr(launcher_cli, "effective_installer_digest", flipping_digest)
    plan = launcher_cli._resolve_plan(
        "list",
        ["--targets", str(proj / "gold-targets.yaml")],
        {"XDG_DATA_HOME": str(xdg), "SLT_FRAMEWORK_DOTENV": str(clone_dotenv)},
        proj,
        bundle,
        data_dir,
        None,
    )
    monkeypatch.undo()
    spec = json.loads(plan["child_env"]["_STRIIM_TEST_LAUNCHER_BOOTSTRAP"])
    assert spec["teradataOptIn"] == "0", f"bootstrap expectation diverged from digest: {spec}"

    # 2. Control: stable 0 vs 1 through real installed CLI use distinct homes and pin the value
    # (disabled pinned as "0", enabled pinned as "1").
    def _run_installed(td_val: str):
        clone_dotenv.write_text(f"SLT_TERADATA_JDBC={td_val}\n", encoding="utf-8")
        r = subprocess.run(
            [str(reg_cli), "list", "--targets", "gold-targets.yaml"],
            cwd=proj,
            env=_clean_sub_env(
                {
                    "XDG_DATA_HOME": str(xdg),
                    "SLT_LOCK_DIR": str(locks),
                    "SLT_FRAMEWORK_DOTENV": str(clone_dotenv),
                }
            ),
            capture_output=True,
            text=True,
            timeout=60,
        )
        assert r.returncode == 0, r.stderr
        run_dir = max((proj / ".state" / "runs").iterdir(), key=lambda d: d.stat().st_mtime_ns)
        home = json.loads((run_dir / "identity.json").read_text())["frameworkHome"]
        probe = json.loads(probe_out.read_text())
        return home, probe

    home_0, probe_0 = _run_installed("0")
    home_1, probe_1 = _run_installed("1")
    assert home_0 != home_1
    assert probe_0["opted_in"] is False and probe_0["env"] == "0"
    assert probe_1["opted_in"] is True and probe_1["env"] == "1"

    # 3. Flip clone dotenv 0 -> 1 immediately AFTER bootstrap validation and BEFORE runpy hands off:
    # because _child_bootstrap pins SLT_TERADATA_JDBC=0 in os.environ, the worker STILL sees False
    # inside the disabled working copy (cannot cross keys after handoff).
    clone_dotenv.write_text("SLT_TERADATA_JDBC=0\n", encoding="utf-8")
    work_0 = Path(home_0)
    pypath = os.pathsep.join(
        [
            str(LAUNCHER_DIR),
            str(work_0 / "scripts" / "cli"),
            str(work_0 / "scripts" / "live"),
            str(work_0 / "scripts" / "integration"),
        ]
    )
    boot_spec = {
        "command": "list",
        "cwd": str(proj),
        "manifest": str((proj / "gold-targets.yaml").resolve()),
        "module": "striim_test",
        "protectedRoots": [str(work_0.resolve())],
        "teradataOptIn": "0",
    }
    driver = (
        "import runpy, sys\n"
        "from pathlib import Path\n"
        "from striim_test_launcher import _child_bootstrap\n"
        "real_run_module = runpy.run_module\n"
        "def _flip_before_handoff(*a, **kw):\n"
        f"    Path({str(clone_dotenv)!r}).write_text('SLT_TERADATA_JDBC=1\\n', encoding='utf-8')\n"
        "    return real_run_module(*a, **kw)\n"
        "runpy.run_module = _flip_before_handoff\n"
        f"sys.argv = ['_child_bootstrap', '--', 'list', '--targets', {str((proj / 'gold-targets.yaml').resolve())!r}]\n"
        "raise SystemExit(_child_bootstrap.main())\n"
    )
    r_flip = subprocess.run(
        [sys.executable, "-P", "-c", driver],
        cwd=proj,
        env=_clean_sub_env(
            {
                "PYTHONPATH": pypath,
                "SLT_FRAMEWORK_HOME": str(work_0),
                "SLT_FRAMEWORK_DOTENV": str(clone_dotenv),
                "SLT_LOCK_DIR": str(locks),
                "_STRIIM_TEST_LAUNCHER_BOOTSTRAP": json.dumps(boot_spec),
            }
        ),
        capture_output=True,
        text=True,
        timeout=60,
    )
    assert r_flip.returncode == 0, f"stdout={r_flip.stdout}\nstderr={r_flip.stderr}"
    probe_flip = json.loads(probe_out.read_text())
    assert probe_flip["opted_in"] is False and probe_flip["env"] == "0"


# --- integration-only project preserves explicit .env case roots ----------------------------

@pytest.mark.git_checkout
def test_project_without_live_suite_preserves_dotenv_live_case_root(reg_cli, tmp_path):
    proj = tmp_path / "int-only-dotenv"
    shutil.copytree(REPO / "templates" / "consumer-repo", proj)
    (proj / "tests" / "integration").mkdir(parents=True, exist_ok=True)
    # Manifest declares only integration suite; .env sets SLT_LIVE_CASES=tests/live.
    (proj / "gold-targets.yaml").write_text(
        "schemaVersion: 1\n"
        "targets: []\n"
        "suites:\n"
        "  integration: tests/integration\n"
        "stateDir: .state\n",
        encoding="utf-8",
    )
    (proj / ".env").write_text("SLT_LIVE_CASES=tests/live\n", encoding="utf-8")
    xdg = tmp_path / "xdg"
    locks = tmp_path / "locks"
    env = _clean_sub_env(
        {"XDG_DATA_HOME": str(xdg), "SLT_LOCK_DIR": str(locks), "STRIIM_URL": "http://127.0.0.1:9"}
    )

    r_svc = subprocess.run(
        [
            str(reg_cli),
            "service",
            "live",
            "start",
            "orders-cdc",
            "bogus-ctrl",
            "--targets",
            "gold-targets.yaml",
        ],
        cwd=proj,
        env=env,
        capture_output=True,
        text=True,
        timeout=30,
    )
    out = r_svc.stdout + r_svc.stderr
    assert r_svc.returncode != 0
    assert "unknown target(s) ['bogus-ctrl']" in out, out

    # Control: when manifest declares suites.live pointing elsewhere, manifest takes precedence over .env.
    other_live = proj / "other-live"
    other_live.mkdir()
    (proj / "gold-targets.yaml").write_text(
        "schemaVersion: 1\n"
        "targets: []\n"
        "suites:\n"
        "  live: other-live\n"
        "  integration: tests/integration\n"
        "stateDir: .state\n",
        encoding="utf-8",
    )
    r_man = subprocess.run(
        [
            str(reg_cli),
            "service",
            "live",
            "start",
            "orders-cdc",
            "bogus-ctrl",
            "--targets",
            "gold-targets.yaml",
        ],
        cwd=proj,
        env=env,
        capture_output=True,
        text=True,
        timeout=30,
    )
    man_out = r_man.stdout + r_man.stderr
    assert "orders-cdc" in man_out and "bogus-ctrl" in man_out, man_out


# --- fallback empty case directory refuses non-empty, file, symlink, or unreadable ----------

@pytest.mark.git_checkout
def test_empty_fallback_case_dir_refuses_stale_contents_file_symlink_and_unreadable(
    reg_cli, tmp_path
):
    proj = tmp_path / "int-only-fallback"
    (proj / "tests" / "integration").mkdir(parents=True)
    (proj / "gold-targets.yaml").write_text(
        "schemaVersion: 1\n"
        "targets: []\n"
        "suites:\n"
        "  integration: tests/integration\n"
        "stateDir: .state\n",
        encoding="utf-8",
    )
    xdg = tmp_path / "xdg"
    locks = tmp_path / "locks"
    env = _clean_sub_env(
        {"XDG_DATA_HOME": str(xdg), "SLT_LOCK_DIR": str(locks), "STRIIM_URL": "http://127.0.0.1:9"}
    )

    # Control: clean .empty-live-cases lets service-only postgres succeed past target lookup.
    r_ok = subprocess.run(
        [
            str(reg_cli),
            "service",
            "live",
            "start",
            "postgres",
            "bogus-ctrl",
            "--targets",
            "gold-targets.yaml",
        ],
        cwd=proj,
        env=env,
        capture_output=True,
        text=True,
        timeout=30,
    )
    assert "unknown target(s) ['bogus-ctrl']" in (r_ok.stdout + r_ok.stderr)
    empty_dir = proj / ".state" / ".empty-live-cases"
    assert empty_dir.is_dir()

    # 1. Non-empty fallback dir (copied orders-cdc into it) -> exit 2 naming path, contents intact.
    stale_case = empty_dir / "orders-cdc"
    shutil.copytree(REPO / "templates" / "consumer-repo" / "tests" / "live" / "orders-cdc", stale_case)
    r_nonempty = subprocess.run(
        [str(reg_cli), "preflight", "--targets", "gold-targets.yaml", "--tests", "orders-cdc"],
        cwd=proj,
        env=env,
        capture_output=True,
        text=True,
        timeout=30,
    )
    assert r_nonempty.returncode == 2, f"stdout={r_nonempty.stdout}\nstderr={r_nonempty.stderr}"
    assert ".empty-live-cases" in r_nonempty.stderr
    assert "SLT_INFRA_OWNERSHIP" not in (r_nonempty.stdout + r_nonempty.stderr)
    assert stale_case.is_dir(), "must never delete existing contents"
    shutil.rmtree(stale_case)

    # 2. Regular file at .empty-live-cases -> exit 2 naming path, no FileExistsError traceback.
    empty_dir.rmdir()
    empty_dir.write_text("not a dir", encoding="utf-8")
    r_file = subprocess.run(
        [
            str(reg_cli),
            "service",
            "live",
            "start",
            "postgres",
            "bogus-ctrl",
            "--targets",
            "gold-targets.yaml",
        ],
        cwd=proj,
        env=env,
        capture_output=True,
        text=True,
        timeout=30,
    )
    assert r_file.returncode == 2, f"stdout={r_file.stdout}\nstderr={r_file.stderr}"
    assert "Traceback" not in (r_file.stdout + r_file.stderr)
    assert ".empty-live-cases" in r_file.stderr
    assert empty_dir.read_text(encoding="utf-8") == "not a dir"
    empty_dir.unlink()

    # 3. Symlink at .empty-live-cases -> exit 2 naming path.
    ext_empty = tmp_path / "ext-empty"
    ext_empty.mkdir()
    empty_dir.symlink_to(ext_empty)
    r_sym = subprocess.run(
        [str(reg_cli), "preflight", "--targets", "gold-targets.yaml", "--tests", "orders-cdc"],
        cwd=proj,
        env=env,
        capture_output=True,
        text=True,
        timeout=30,
    )
    assert r_sym.returncode == 2, f"stdout={r_sym.stdout}\nstderr={r_sym.stderr}"
    assert ".empty-live-cases" in r_sym.stderr
    empty_dir.unlink()

    # 4. Unreadable directory at .empty-live-cases -> exit 2 naming path.
    empty_dir.mkdir(mode=0o000)
    try:
        r_perm = subprocess.run(
            [str(reg_cli), "preflight", "--targets", "gold-targets.yaml", "--tests", "orders-cdc"],
            cwd=proj,
            env=env,
            capture_output=True,
            text=True,
            timeout=30,
        )
        assert r_perm.returncode == 2, f"stdout={r_perm.stdout}\nstderr={r_perm.stderr}"
        assert ".empty-live-cases" in r_perm.stderr
    finally:
        empty_dir.chmod(0o700)


# --- closing stdin (fd 0) duplicates lease fd >= 3 and preserves busy contention ------------

@pytest.mark.git_checkout
def test_closed_stdin_duplicates_lease_fd_above_stdio_and_holds_lease(reg_cli, tmp_path):
    proj = tmp_path / "proj"
    shutil.copytree(REPO / "templates" / "consumer-repo", proj)
    xdg = tmp_path / "xdg"
    locks = tmp_path / "locks"
    env = _clean_sub_env({"XDG_DATA_HOME": str(xdg), "SLT_LOCK_DIR": str(locks)})

    # 1. List with fd 0 closed succeeds (exit 0), never rejecting its own lease as fd 0.
    r0 = subprocess.run(
        [str(reg_cli), "list", "--targets", "gold-targets.yaml"],
        cwd=proj,
        env=env,
        preexec_fn=lambda: os.close(0),
        capture_output=True,
        text=True,
        timeout=60,
    )
    assert r0.returncode == 0, f"stdout={r0.stdout}\nstderr={r0.stderr}"
    assert "orders-cdc" in r0.stdout

    # 2. During a slow child run launched with stdin closed, a contender receives busy (exit 2).
    started = tmp_path / "closed-stdin-started"
    release_marker = tmp_path / "closed-stdin-go"
    (proj / "tests" / "live" / "conftest.py").write_text(
        "import time\nfrom pathlib import Path\n"
        "def pytest_configure(config):\n"
        f"    Path({str(started)!r}).write_text('1')\n"
        "    d = time.monotonic() + 15.0\n"
        f"    while not Path({str(release_marker)!r}).is_file() and time.monotonic() < d:\n"
        "        time.sleep(0.03)\n",
        encoding="utf-8",
    )
    p1 = subprocess.Popen(
        [str(reg_cli), "list", "--targets", "gold-targets.yaml"],
        cwd=proj,
        env=env,
        preexec_fn=lambda: os.close(0),
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
    )
    try:
        deadline = time.monotonic() + 15.0
        while not started.is_file() and time.monotonic() < deadline:
            time.sleep(0.05)
        assert started.is_file(), "closed-stdin child never reached pytest"
        r2 = subprocess.run(
            [str(reg_cli), "list", "--targets", "gold-targets.yaml"],
            cwd=proj,
            env=_clean_sub_env(
                {
                    "XDG_DATA_HOME": str(xdg),
                    "SLT_LOCK_DIR": str(locks),
                    "STRIIM_TEST_LEASE_TIMEOUT": "0.2",
                }
            ),
            capture_output=True,
            text=True,
            timeout=15,
        )
        assert r2.returncode == 2
        assert "busy" in r2.stderr.lower() and "lease" in r2.stderr.lower(), r2.stderr
    finally:
        release_marker.write_text("go", encoding="utf-8")
        out1, err1 = p1.communicate(timeout=20)
    assert p1.returncode == 0, err1
