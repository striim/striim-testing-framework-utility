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
        wait_done = time.monotonic() + 10.0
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
def test_subreaper_holds_lease_when_cli_child_is_killed_during_pytest_cleanup(reg_cli, tmp_path):
    """Kill the inner CLI child (_child_bootstrap) while pytest runs 2.5s SIGTERM cleanup;
    the outer launcher (Linux subreaper) must keep holding the lease until pytest exits."""
    if not sys.platform.startswith("linux"):
        pytest.skip("PR_SET_CHILD_SUBREAPER is Linux-only")
    proj = tmp_path / "proj"
    shutil.copytree(REPO / "templates" / "consumer-repo", proj)
    started = tmp_path / "child-started"
    finished = tmp_path / "child-finished"
    (proj / "tests" / "live" / "conftest.py").write_text(
        "import os, signal, time\n"
        "from pathlib import Path\n"
        "def pytest_configure(config):\n"
        "    got_term = []\n"
        "    signal.signal(signal.SIGTERM, lambda s, f: got_term.append(s))\n"
        f"    Path({str(started)!r}).write_text(str(os.getppid()))\n"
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
        assert started.is_file(), "pytest child never started"
        inner_cli_pid = int(started.read_text().strip())
        assert inner_cli_pid != p1.pid
        runs_before = sorted((proj / ".state" / "runs").iterdir())
        assert len(runs_before) == 1

        # Kill ONLY the inner CLI child; launcher stays alive as subreaper.
        os.kill(inner_cli_pid, 9)

        # Second invocation during pytest's 2.5s cleanup MUST time out on the busy lease.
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
        assert sorted((proj / ".state" / "runs").iterdir()) == runs_before
        assert not finished.is_file(), "pytest already finished before second launch checked lease"

        p1.communicate(timeout=15)
        assert finished.is_file()
    finally:
        if p1.poll() is None:
            p1.kill()
            p1.wait(timeout=10)


# --- waiting invocation rechecks stateDir and SLT_FRAMEWORK_HOME under lease ----------------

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

    # Hold the real lease, launch a waiting `list`, mutate manifest + .env while it waits, then release.
    held = lease.WorkingCopyLease.acquire(lease_files[0], work_dirs[0], timeout=2.0)
    try:
        p = subprocess.Popen(
            [str(reg_cli), "list", "--targets", "gold-targets.yaml"],
            cwd=proj,
            env=env,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
        )
        time.sleep(0.5)
        assert p.poll() is None, "second launch should be waiting on the lease"
        manifest_text = (proj / "gold-targets.yaml").read_text(encoding="utf-8")
        (proj / "gold-targets.yaml").write_text(
            manifest_text.replace("stateDir: .state", "stateDir: scratch"), encoding="utf-8"
        )
        other_home = tmp_path / "other-clone"
        other_home.mkdir()
        (proj / ".env").write_text(f"SLT_FRAMEWORK_HOME={other_home}\n", encoding="utf-8")
    finally:
        held.release()

    out, err = p.communicate(timeout=20)
    assert p.returncode == 2, f"expected exit 2 after mutation while waiting; stdout={out}\nstderr={err}"
    assert not (proj / "scratch").exists()
    assert "stateDir" in err or "SLT_FRAMEWORK_HOME" in err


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
    env = _clean_sub_env({"XDG_DATA_HOME": str(xdg), "SLT_LOCK_DIR": str(locks)})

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

        r_svc = subprocess.run(
            [str(reg_cli), "service", "live", "start", case_id, "--targets", "../proj-b/gold-targets.yaml"],
            cwd=proj_a,
            env=env,
            capture_output=True,
            text=True,
            timeout=30,
        )
        svc_out = r_svc.stdout + r_svc.stderr
        assert "unknown target" not in svc_out.lower(), f"{case_id}: {svc_out}"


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
        env = _clean_sub_env({"XDG_DATA_HOME": str(xdg), "SLT_LOCK_DIR": str(bad_lock_dir)})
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
        run_dir = sorted((proj / ".state" / "runs").iterdir())[-1]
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

    # 2. Implied directory case collision (POSTGRES vs postgres) -> build_wheel refuses
    def add_case_dir(w: Path):
        p = w / "scripts/live/services/POSTGRES/notes.txt"
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text("collision\n", encoding="utf-8")

    disp2 = _make_disposable_git_export(tmp_path / "dir-case", add_case_dir)
    out2 = tmp_path / "dist2"
    with pytest.raises(release.Refused, match="case-colliding"):
        release.build_wheel(disp2, ref="HEAD", out_dir=out2, python=sys.executable)
    assert not out2.exists()

    # 3. Deleting striim_test_launcher/cli.py from a built wheel (with updated RECORD) -> validate_wheel refuses
    bad_whl = _rewrite_wheel_with_record(
        reg_wheel,
        tmp_path / "missing-cli.whl",
        lambda members, _di: members.pop("striim_test_launcher/cli.py"),
    )
    with pytest.raises(release.Refused, match="cli.py"):
        release.validate_wheel(bad_whl)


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
