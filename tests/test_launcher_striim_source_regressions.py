"""Regression tests for Striim source binding, download framing/deadlines, verified release
stamps, and generated-output revalidation.

All tests are hermetic: local 127.0.0.1 HTTP servers or file:// paths, no real network,
no Docker, no Striim, no Maven.
"""
from __future__ import annotations

import hashlib
import http.server
import json
import os
import shutil
import socket
import socketserver
import subprocess
import sys
import threading
import time
import types
import tracemalloc
from pathlib import Path

import pytest

REPO = Path(__file__).resolve().parents[1]
LAUNCHER_DIR = REPO / "launcher"
if str(LAUNCHER_DIR) not in sys.path:
    sys.path.insert(0, str(LAUNCHER_DIR))
if str(REPO / "tests") not in sys.path:
    sys.path.insert(0, str(REPO / "tests"))

from striim_test_launcher import cli, errors, inventory, striim_source  # noqa: E402
from test_launcher_core import _make_bundle, _make_project  # noqa: E402
from test_launcher_release_and_acceptance import (  # noqa: E402
    _clean_sub_env,
    _install_wheel_offline_venv,
    release,
)
from test_launcher_striim_source import (  # noqa: E402
    DEPS_SHA256_REL,
    PROVENANCE_REL,
    REQUIRED_DEBS,
    REQUIRED_THIRD_PARTY,
    TERADATA_JAR,
    VERSION,
    _LocalAssetServer,
    _make_manifest_inputs,
    _phase2_framework_files,
    _release_provenance_bytes,
    _sha256,
)


@pytest.fixture(scope="module")
def r2_wheel(tmp_path_factory):
    check = subprocess.run(
        ["git", "-C", str(REPO), "rev-parse", "--verify", "--quiet", "HEAD^{commit}"],
        capture_output=True,
        text=True,
        timeout=30,
    )
    if check.returncode != 0:
        pytest.skip("needs a git checkout with HEAD")
    out_dir = tmp_path_factory.mktemp("r2-wheel")
    return release.build_wheel(REPO, ref="HEAD", out_dir=out_dir, python=sys.executable)


@pytest.fixture(scope="module")
def r2_cli(r2_wheel, tmp_path_factory):
    venv_dir = tmp_path_factory.mktemp("r2-venv") / "venv"
    return _install_wheel_offline_venv(r2_wheel, venv_dir)


def _extract_verified_work_copy(tmp_path: Path, name: str = "proj"):
    """Extract a synthetic verified release bundle into `<tmp>/rel/work/<name>`."""
    files, drivers = _phase2_framework_files()
    data_dir = _make_bundle(tmp_path / "data", files)
    bundle = inventory.load_bundle(data_dir)
    work_dir = tmp_path / "rel" / "work" / name
    inventory.extract_working_copy(bundle, work_dir)
    return bundle, work_dir, drivers


# --- Docker launches cannot silently adopt a native Striim -----------------------------------

def test_docker_mode_refuses_contradictory_native_only_and_never_adopts_unmanaged_striim(
    tmp_path, monkeypatch
):
    """1. Launcher refuses SLT_STRIIM_NATIVE_ONLY=1 when Docker mode is selected, before downloading.
    2. In a verified release copy, plugin._resolve_striim in Docker mode with a warm probe and NO
       managed container refuses to adopt an unmanaged Striim as native."""
    try:
        import striim_api  # noqa: F401
    except ImportError:
        monkeypatch.setitem(sys.modules, "striim_api", types.ModuleType("striim_api"))
    from livetest import plugin, striim_provision as sp

    files, drivers = _phase2_framework_files()
    data_dir = _make_bundle(tmp_path / "data", files)
    proj = _make_project(tmp_path / "proj")
    manifest = _make_manifest_inputs(tmp_path / "m")
    xdg = tmp_path / "xdg"

    # Contradictory SLT_STRIIM_NATIVE_ONLY=1 with manifest or packages URL -> exit 2 before download.
    with _LocalAssetServer({}) as srv:
        for extra in (
            {"SLT_STRIIM_DEPS_MANIFEST": str(manifest)},
            {"SLT_STRIIM_PACKAGES_URL": srv.base_url},
        ):
            with pytest.raises(errors.LauncherError, match="SLT_STRIIM_NATIVE_ONLY"):
                cli.launch(
                    ["run", "--targets", str(proj)],
                    env={"XDG_DATA_HOME": str(xdg), "SLT_STRIIM_NATIVE_ONLY": "1", **extra},
                    cwd=tmp_path,
                    data_dir=data_dir,
                    exec_fn=lambda *a: pytest.fail("must not launch"),
                )
        assert srv.requests == []

    # Warm probe + NO managed container in a verified release tree -> must NOT return mode='native'.
    _, work_dir, _ = _extract_verified_work_copy(tmp_path / "wc")
    fake_sp = work_dir / "scripts" / "live" / "livetest" / "striim_provision.py"
    fake_sp.write_text("# copy\n", encoding="utf-8")
    monkeypatch.setattr(sp, "__file__", str(fake_sp))
    monkeypatch.delenv("STRIIM_URL", raising=False)
    monkeypatch.delenv("SLT_STRIIM_NATIVE_ONLY", raising=False)
    monkeypatch.setenv("SLT_STRIIM_DEPS_MANIFEST", str(manifest))
    monkeypatch.setattr(plugin, "_cluster_provision_lock", lambda: tmp_path / "cluster.lock")
    monkeypatch.setattr(plugin, "probe_reachable", lambda *a, **k: True)
    monkeypatch.setattr(plugin, "_striim5_running", lambda: False)
    monkeypatch.setattr(plugin, "StriimClient", types.SimpleNamespace(
        from_url=lambda *a, **k: types.SimpleNamespace(list_deployment_groups=lambda: [])
    ))
    monkeypatch.setattr(plugin, "parse_deployment_groups", lambda *a, **k: {})

    cfg = types.SimpleNamespace()
    ctx = plugin._resolve_striim(cfg)
    assert ctx is None, f"Docker mode must not silently adopt unmanaged Striim, got {ctx!r}"
    assert "unmanaged" in getattr(cfg, "_slt_striim_reason", "").lower() or "docker" in getattr(
        cfg, "_slt_striim_reason", ""
    ).lower()


# --- No parallel selector; real clone boundaries enforce Striim source ----------------------

@pytest.mark.git_checkout
def test_real_clone_boundaries_cover_all_four_selection_paths(r2_cli, tmp_path):
    """Covers four installed-wheel selection paths through the clone's real boundaries:
    1. Live case named `integration:orders-cdc` in a dual-suite project -> exit 2 without source.
    2. `suites.live: [tests/live, "$CASE_ROOT"]` -> `service live start orders-cdc` -> exit 2 without source.
    3. `preflight --teardown --restart-app-nodes` -> exit 2 without source (restart beats teardown).
    4. Integration runner declared via runner YAML path selected via `run --suite custom-check`
       -> runs without Striim and makes ZERO downloads when SLT_STRIIM_PACKAGES_URL is set."""
    xdg = tmp_path / "xdg"
    locks = tmp_path / "locks"
    base_env = _clean_sub_env({"XDG_DATA_HOME": str(xdg), "SLT_LOCK_DIR": str(locks)})

    # Path 1: dual-suite project with live case named `integration:orders-cdc`.
    p1 = tmp_path / "p1"
    shutil.copytree(REPO / "templates" / "consumer-repo", p1)
    (p1 / "tests" / "integration").mkdir(parents=True, exist_ok=True)
    case_yaml = p1 / "tests" / "live" / "orders-cdc" / "test.yaml"
    case_yaml.write_text(
        case_yaml.read_text(encoding="utf-8").replace("name: orders-cdc", "name: integration:orders-cdc"),
        encoding="utf-8",
    )
    (p1 / "gold-targets.yaml").write_text(
        "schemaVersion: 1\n"
        "targets: []\n"
        "suites:\n"
        "  live: tests/live\n"
        "  integration: tests/integration\n"
        "stateDir: .state\n",
        encoding="utf-8",
    )
    (p1 / ".env").write_text("SLT_INFRA_OWNERSHIP=shared\nSLT_KEEP_SERVICES=1\n", encoding="utf-8")
    live_executed = tmp_path / "p1-live-executed.txt"
    (p1 / "tests" / "live" / "conftest.py").write_text(
        "from pathlib import Path\n"
        "def pytest_runtestloop(session):\n"
        "    if not session.config.option.collectonly:\n"
        f"        Path({str(live_executed)!r}).write_text('ENTERED')\n",
        encoding="utf-8",
    )
    r1 = subprocess.run(
        [str(r2_cli), "run", "--targets", "gold-targets.yaml", "--case", "integration:orders-cdc"],
        cwd=p1,
        env=base_env,
        capture_output=True,
        text=True,
        timeout=60,
    )
    assert r1.returncode == 2, f"stdout:\n{r1.stdout}\nstderr:\n{r1.stderr}"
    assert not live_executed.exists(), "live execution loop must not start without a Striim source"
    assert "STRIIM_URL" in (r1.stdout + r1.stderr)

    # Path 2: `suites.live: [tests/live, "$CASE_ROOT"]` with case only in second root.
    p2 = tmp_path / "p2"
    (p2 / "tests" / "live").mkdir(parents=True)
    ext_root = tmp_path / "p2-ext-root"
    shutil.copytree(REPO / "templates" / "consumer-repo" / "tests" / "live" / "orders-cdc", ext_root / "orders-cdc")
    (p2 / "gold-targets.yaml").write_text(
        "schemaVersion: 1\n"
        "targets: []\n"
        "suites:\n"
        "  live:\n"
        "    - tests/live\n"
        '    - "$CASE_ROOT"\n'
        "stateDir: .state\n",
        encoding="utf-8",
    )
    r2 = subprocess.run(
        [str(r2_cli), "service", "live", "start", "orders-cdc", "--targets", "gold-targets.yaml"],
        cwd=p2,
        env={**base_env, "CASE_ROOT": str(ext_root)},
        capture_output=True,
        text=True,
        timeout=60,
    )
    assert r2.returncode == 2, f"stdout:\n{r2.stdout}\nstderr:\n{r2.stderr}"
    assert "SLT_INFRA_OWNERSHIP" not in (r2.stdout + r2.stderr)
    assert "STRIIM_URL" in (r2.stdout + r2.stderr)

    # Path 3: `preflight --teardown --restart-app-nodes` -> restart beats teardown -> exit 2 without source.
    r3 = subprocess.run(
        [str(r2_cli), "preflight", "--targets", "gold-targets.yaml", "--teardown", "--restart-app-nodes"],
        cwd=p1,
        env=base_env,
        capture_output=True,
        text=True,
        timeout=60,
    )
    assert r3.returncode == 2, f"stdout:\n{r3.stdout}\nstderr:\n{r3.stderr}"
    assert "SLT_INFRA_OWNERSHIP" not in (r3.stdout + r3.stderr)
    assert "STRIIM_URL" in (r3.stdout + r3.stderr)

    # Path 4: integration runner declared via runner YAML path selected with `run --suite custom-check`
    # works WITHOUT Striim AND makes ZERO requests when SLT_STRIIM_PACKAGES_URL is set.
    p4 = tmp_path / "p4"
    shutil.copytree(REPO / "templates" / "consumer-repo", p4)
    (p4 / "runners").mkdir(parents=True)
    runner_script = p4 / "runners" / "ok.py"
    runner_out = p4 / "runners" / "out.txt"
    runner_script.write_text(
        "import time\n"
        "from pathlib import Path\n"
        f"Path({str(runner_out)!r}).write_text(f'ok {{time.time_ns()}}\\n')\n",
        encoding="utf-8",
    )
    (p4 / "runners" / "custom-check.yaml").write_text(
        "schemaVersion: 1\n"
        "name: custom-check\n"
        "tier: integration\n"
        "argv:\n"
        f"  - {json.dumps(sys.executable)}\n"
        f"  - {json.dumps(str(runner_script))}\n"
        "artifacts:\n"
        "  reports:\n"
        "    - kind: file\n"
        "      path: runners/out.txt\n"
        "      required: true\n"
        "timeout:\n"
        "  total: 30\n"
        "result:\n"
        "  adapter: none\n"
        "  policy:\n"
        "    zeroTests: fail\n"
        "    requiredSkip: fail\n",
        encoding="utf-8",
    )
    (p4 / "gold-targets.yaml").write_text(
        "schemaVersion: 1\n"
        "targets: []\n"
        "suites:\n"
        "  live: tests/live\n"
        "runners:\n"
        "  - runners/custom-check.yaml\n"
        "stateDir: .state\n",
        encoding="utf-8",
    )
    with _LocalAssetServer({}) as srv:
        r4_no_src = subprocess.run(
            [str(r2_cli), "run", "--suite", "custom-check", "--targets", "gold-targets.yaml"],
            cwd=p4,
            env=base_env,
            capture_output=True,
            text=True,
            timeout=60,
        )
        assert r4_no_src.returncode == 0, f"stdout:\n{r4_no_src.stdout}\nstderr:\n{r4_no_src.stderr}"

        r4_url = subprocess.run(
            [str(r2_cli), "run", "--suite", "custom-check", "--targets", "gold-targets.yaml"],
            cwd=p4,
            env={**base_env, "SLT_STRIIM_PACKAGES_URL": srv.base_url},
            capture_output=True,
            text=True,
            timeout=60,
        )
        assert r4_url.returncode == 0, f"stdout:\n{r4_url.stdout}\nstderr:\n{r4_url.stderr}"
        assert srv.requests == [], f"integration runner must not download installers: {srv.requests}"


# --- Bound manifest bytes verified at point of use + immutable per-set manifests ------------

def test_manifest_bytes_verified_at_point_of_use_and_immutable_per_set_store(tmp_path, monkeypatch):
    """1. Replacing a local manifest after binding is refused by striim_provision.load_striim_deps_manifest.
    2. Enabling Teradata in Project B publishes a separate immutable manifest without mutating
       Project A's manifest or changing Project A's working-copy key."""
    from livetest import striim_provision as sp

    bundle, work_dir, drivers = _extract_verified_work_copy(tmp_path / "wc")
    fake_sp = work_dir / "scripts" / "live" / "livetest" / "striim_provision.py"
    fake_sp.write_text("# copy\n", encoding="utf-8")
    monkeypatch.setattr(sp, "__file__", str(fake_sp))

    manifest = _make_manifest_inputs(tmp_path / "m", salt=b"A")
    orig_sha = _sha256(manifest.read_bytes())
    env = {
        "SLT_STRIIM_DEPS_MANIFEST": str(manifest.resolve()),
        "_STRIIM_TEST_BOUND_MANIFEST_PATH": str(manifest.resolve()),
        "_STRIIM_TEST_BOUND_MANIFEST_SHA256": orig_sha,
    }
    sp.load_striim_deps_manifest(env=env)

    # Mutate manifest bytes after binding -> refused immediately!
    _make_manifest_inputs(tmp_path / "m", salt=b"B")
    with pytest.raises(sp.StriimDepsError, match="changed|mismatch|bound"):
        sp.load_striim_deps_manifest(env=env)

    # Shared store: Project A (teradata=0) gets immutable manifest A; Project B enables teradata=1
    # and gets a DIFFERENT immutable manifest B; manifest A's path and bytes NEVER change!
    debs = {name: f"deb:{name}".encode("utf-8") for name in REQUIRED_DEBS}
    xdg = tmp_path / "xdg"
    with _LocalAssetServer({**debs, **drivers}) as srv:
        driver_urls = {n: f"{srv.base_url}/{n}" for n in drivers}
        m_a = striim_source.ensure_packages_manifest(
            srv.base_url, VERSION, {"XDG_DATA_HOME": str(xdg)}, bundle, teradata_opt_in="0", driver_urls=driver_urls
        )
        m_a_bytes = m_a.read_bytes()
        m_b = striim_source.ensure_packages_manifest(
            srv.base_url, VERSION, {"XDG_DATA_HOME": str(xdg)}, bundle, teradata_opt_in="1", driver_urls=driver_urls
        )
        assert m_b != m_a, "Teradata opt-in must publish a distinct immutable manifest"
        assert m_a.read_bytes() == m_a_bytes, "Project A's manifest must never be rewritten"
        assert TERADATA_JAR not in json.loads(m_a_bytes)["sha256"]
        assert TERADATA_JAR in json.loads(m_b.read_text(encoding="utf-8"))["sha256"]

        # Subsequent launch for Project A (teradata=0) resolves the exact same manifest path & bytes.
        m_a_again = striim_source.existing_packages_manifest(
            srv.base_url, VERSION, {"XDG_DATA_HOME": str(xdg)}, teradata_opt_in="0"
        )
        assert m_a_again == m_a


# --- Exact native URL pinned through dispatch and late Docker URL refused -------------------

@pytest.mark.git_checkout
def test_native_url_pinned_and_late_url_during_docker_refused(r2_cli, tmp_path):
    """1. Switching STRIIM_URL in .env from port 10001 to 10002 during handoff is rejected (exit 2)
       or keeps 10001 — never runs against 10002.
    2. A late STRIIM_URL appearing in .env after Docker binding is refused in dispatch."""
    from striim_test import dispatch
    from striim_test.errors import CliError

    # Test dispatch.striim_env directly for post-bootstrap .env flips:
    proj = tmp_path / "proj"
    proj.mkdir()
    (proj / ".env").write_text("STRIIM_URL=http://127.0.0.1:10002\n", encoding="utf-8")

    # Late URL appearing in .env after Docker mode was bound -> CliError (exit 2).
    with pytest.raises(CliError) as exc:
        dispatch.striim_env(
            {"SLT_PROJECT_ROOT": str(proj), "_STRIIM_TEST_BOUND_MODE": "docker"}
        )
    assert exc.value.code == 2 and "STRIIM_URL" in exc.value.message

    # Nonempty-to-nonempty URL switch in .env after native mode bound to 10001 -> CliError (exit 2).
    with pytest.raises(CliError) as exc2:
        dispatch.striim_env(
            {
                "SLT_PROJECT_ROOT": str(proj),
                "_STRIIM_TEST_BOUND_MODE": "native",
                "_STRIIM_TEST_BOUND_STRIIM_URL": "http://127.0.0.1:10001",
            }
        )
    assert exc2.value.code == 2 and "STRIIM_URL" in exc2.value.message

    # End-to-end through installed CLI: dotenv STRIIM_URL is pinned into child_env so post-bootstrap
    # edits cannot redirect to another port.
    proj2 = tmp_path / "proj2"
    shutil.copytree(REPO / "templates" / "consumer-repo", proj2)
    (proj2 / ".env").write_text(
        "SLT_INFRA_OWNERSHIP=shared\nSLT_KEEP_SERVICES=1\nSTRIIM_URL=http://127.0.0.1:10001\n",
        encoding="utf-8",
    )
    seen = tmp_path / "seen-url.json"
    (proj2 / "tests" / "live" / "conftest.py").write_text(
        "import json, os\nfrom pathlib import Path\n"
        "def pytest_sessionstart(session):\n"
        f"    Path({str(seen)!r}).write_text(json.dumps({{'url': os.environ.get('STRIIM_URL'), 'native': os.environ.get('SLT_STRIIM_NATIVE_ONLY')}}))\n",
        encoding="utf-8",
    )
    r = subprocess.run(
        [str(r2_cli), "list", "--targets", "gold-targets.yaml"],
        cwd=proj2,
        env=_clean_sub_env({"XDG_DATA_HOME": str(tmp_path / "xdg"), "SLT_LOCK_DIR": str(tmp_path / "locks")}),
        capture_output=True,
        text=True,
        timeout=60,
    )
    assert r.returncode == 0, r.stderr
    assert json.loads(seen.read_text(encoding="utf-8")) == {
        "url": "http://127.0.0.1:10001",
        "native": "1",
    }


# --- Relative STRIIM_HOME resolved once to absolute before tier cwd change ------------------

@pytest.mark.git_checkout
def test_relative_striim_home_resolved_to_absolute_for_tier(r2_cli, tmp_path):
    """Relative STRIIM_HOME=rel under caller cwd reaches the tier as an absolute path so
    livetest.releases.resolve_release resolves Platform-5.4.9.jar even after cwd changes."""
    caller = tmp_path / "caller"
    rel_home = caller / "rel"
    (rel_home / "lib").mkdir(parents=True)
    (rel_home / "lib" / "Platform-5.4.9.jar").write_bytes(b"jar")

    proj = tmp_path / "proj"
    shutil.copytree(REPO / "templates" / "consumer-repo", proj)
    probe_out = tmp_path / "home-probe.json"
    (proj / "tests" / "live" / "conftest.py").write_text(
        "import json, os\nfrom pathlib import Path\nfrom livetest import releases\n"
        "def pytest_sessionstart(session):\n"
        "    rel = releases.resolve_release(os.environ)\n"
        f"    Path({str(probe_out)!r}).write_text(json.dumps({{'home': os.environ.get('STRIIM_HOME'), 'ver': rel['STRIIM_VERSION']}}))\n",
        encoding="utf-8",
    )
    r = subprocess.run(
        [str(r2_cli), "list", "--targets", str(proj / "gold-targets.yaml")],
        cwd=caller,
        env=_clean_sub_env(
            {"XDG_DATA_HOME": str(tmp_path / "xdg"), "SLT_LOCK_DIR": str(tmp_path / "locks"), "STRIIM_HOME": "rel"}
        ),
        capture_output=True,
        text=True,
        timeout=60,
    )
    assert r.returncode == 0, f"stdout:\n{r.stdout}\nstderr:\n{r.stderr}"
    info = json.loads(probe_out.read_text(encoding="utf-8"))
    assert info["home"] == str(rel_home.resolve())
    assert info["ver"] == "5.4.9"


# --- Shipped deps.sha256 enforced on local manifests in verified release trees --------------

def test_local_manifest_with_self_consistent_wrong_driver_refused_in_release_tree(
    tmp_path, monkeypatch
):
    """In a verified release tree, a self-consistent local manifest whose third-party driver
    (or opted-in Teradata) disagrees with shipped deps.sha256 is refused on first build,
    warm reuse, and doctor — while matching drivers + arbitrary customer .debs succeed."""
    from livetest import striim_provision as sp
    from striim_test import doctor

    _, work_dir, drivers = _extract_verified_work_copy(tmp_path / "wc")
    fake_sp = work_dir / "scripts" / "live" / "livetest" / "striim_provision.py"
    fake_sp.write_text("# copy\n", encoding="utf-8")
    monkeypatch.setattr(sp, "__file__", str(fake_sp))
    monkeypatch.setattr(sp, "SHIPPED_DEP_DIGESTS", work_dir / DEPS_SHA256_REL)

    # Self-consistent manifest with WRONG vertica bytes.
    bad_dir = tmp_path / "bad-inputs" / "files"
    bad_dir.mkdir(parents=True)
    digests = {}
    for name in REQUIRED_DEBS:
        raw = b"customer-deb:" + name.encode()
        (bad_dir / name).write_bytes(raw)
        digests[name] = _sha256(raw)
    for name in REQUIRED_THIRD_PARTY:
        raw = b"WRONG-VERTICA" if "vertica" in name else drivers[name]
        (bad_dir / name).write_bytes(raw)
        digests[name] = _sha256(raw)
    bad_manifest = tmp_path / "bad-inputs" / "manifest.json"
    bad_manifest.write_text(json.dumps({"schemaVersion": 1, "directory": "files", "sha256": digests}))

    monkeypatch.setenv("SLT_STRIIM_DEPS_MANIFEST", str(bad_manifest))
    ctx = work_dir / "scripts" / "live" / "services" / "striim"

    # First build (ensure_deps) refuses.
    with pytest.raises(sp.StriimDepsError, match="vertica-jdbc"):
        sp.ensure_deps(ctx, {"STRIIM_VERSION": VERSION}, run=lambda *a, **k: pytest.fail("ran"))
    # Warm reuse (verify_current_inputs) refuses.
    with pytest.raises(sp.StriimDepsError, match="vertica-jdbc"):
        sp.verify_current_inputs(ctx, {"STRIIM_VERSION": VERSION})
    # Doctor refuses.
    checks = doctor.check_installers({"SLT_STRIIM_DEPS_MANIFEST": str(bad_manifest)})
    assert any(c.status == "FAIL" and "vertica-jdbc" in c.message for c in checks)

    # Positive control: fix vertica to match deps.sha256 -> succeeds with customer .debs!
    (bad_dir / "vertica-jdbc-25.3.0-0.jar").write_bytes(drivers["vertica-jdbc-25.3.0-0.jar"])
    digests["vertica-jdbc-25.3.0-0.jar"] = _sha256(drivers["vertica-jdbc-25.3.0-0.jar"])
    bad_manifest.write_text(json.dumps({"schemaVersion": 1, "directory": "files", "sha256": digests}))
    sp.ensure_deps(ctx, {"STRIIM_VERSION": VERSION}, run=lambda *a, **k: pytest.fail("ran"))
    assert sp.verify_current_inputs(ctx, {"STRIIM_VERSION": VERSION}) is True


# --- HTTP 206, unframed 200, truncated chunked, trickle deadline, 302 body ------------------

def test_http_framing_partial_pin_trickle_deadline_and_redirect_body(tmp_path):
    """1. HTTP 206 Partial Content refused cleanly, no pin written, complete retry succeeds.
    2. Unframed 200 (no Content-Length, not chunked) refused before first pin.
    3. Truncated chunked response translated to LauncherError (no uncaught IncompleteRead).
    4. Trickle 1 byte / 35 ms (faster than 300 ms socket timeout) hits 150 ms total deadline
       well under 0.6 s, deletes partial, and releases store lock immediately.
    5. 302 redirect with a 3 MiB body followed by 200 does not drain the 3 MiB body."""
    files, drivers = _phase2_framework_files()
    data_dir = _make_bundle(tmp_path / "data", files)
    bundle = inventory.load_bundle(data_dir)
    debs = {name: f"full-deb-bytes:{name}".encode("utf-8") for name in REQUIRED_DEBS}
    all_assets = {**debs, **drivers}

    mode = {"kind": "206"}
    redirect_chunk = b"R" * 65536
    redirect_total = len(redirect_chunk) * 64  # 4 MiB, pre-allocated outside tracemalloc

    class RawTCPServer:
        def __init__(self):
            self._sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
            self._sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
            self._sock.bind(("127.0.0.1", 0))
            self._sock.listen(16)
            self.port = self._sock.getsockname()[1]
            self.base_url = f"http://127.0.0.1:{self.port}"
            self._stop = threading.Event()
            self._thread = threading.Thread(target=self._serve, daemon=True)

        def _serve(self):
            self._sock.settimeout(0.1)
            while not self._stop.is_set():
                try:
                    conn, _ = self._sock.accept()
                except socket.timeout:
                    continue
                except OSError:
                    break
                threading.Thread(target=self._handle, args=(conn,), daemon=True).start()

        def _handle(self, conn: socket.socket):
            try:
                conn.settimeout(2.0)
                req = b""
                while b"\r\n\r\n" not in req and len(req) < 8192:
                    chunk = conn.recv(4096)
                    if not chunk:
                        return
                    req += chunk
                first = req.split(b"\r\n", 1)[0].decode("ascii", "replace")
                path = first.split()[1].lstrip("/")
                kind = mode["kind"]
                if path == REQUIRED_DEBS[0] and kind == "206":
                    conn.sendall(
                        b"HTTP/1.1 206 Partial Content\r\n"
                        b"Content-Range: bytes 0-2/1000\r\n"
                        b"Content-Length: 3\r\n"
                        b"Connection: close\r\n\r\nabc"
                    )
                elif path == REQUIRED_DEBS[0] and kind == "unframed":
                    conn.sendall(b"HTTP/1.0 200 OK\r\nConnection: close\r\n\r\nabc")
                elif path == REQUIRED_DEBS[0] and kind == "bad-chunked":
                    conn.sendall(
                        b"HTTP/1.1 200 OK\r\nTransfer-Encoding: chunked\r\nConnection: close\r\n\r\n"
                        b"10\r\nabc"
                    )
                elif path == REQUIRED_DEBS[0] and kind == "trickle":
                    conn.sendall(
                        b"HTTP/1.1 200 OK\r\nContent-Length: 30\r\nConnection: close\r\n\r\n"
                    )
                    for _ in range(30):
                        try:
                            conn.sendall(b"x")
                        except OSError:
                            break
                        time.sleep(0.035)
                elif path == REQUIRED_DEBS[0] and kind == "big-redirect":
                    loc = f"http://127.0.0.1:{self.port}/real-{path}".encode("ascii")
                    conn.sendall(
                        b"HTTP/1.1 302 Found\r\nLocation: "
                        + loc
                        + f"\r\nContent-Length: {redirect_total}\r\nConnection: close\r\n\r\n".encode("ascii")
                    )
                    for _ in range(64):
                        try:
                            conn.sendall(redirect_chunk)
                        except OSError:
                            break
                else:
                    real_name = path.removeprefix("real-")
                    data = all_assets[real_name]
                    conn.sendall(
                        b"HTTP/1.1 200 OK\r\n"
                        + f"Content-Length: {len(data)}\r\nConnection: close\r\n\r\n".encode("ascii")
                        + data
                    )
            except OSError:
                pass
            finally:
                try:
                    conn.close()
                except OSError:
                    pass

        def __enter__(self):
            self._thread.start()
            return self

        def __exit__(self, *a):
            self._stop.set()
            try:
                self._sock.close()
            except OSError:
                pass
            self._thread.join(timeout=3)

    with RawTCPServer() as srv:
        driver_urls = {n: f"{srv.base_url}/{n}" for n in drivers}

        # 1. HTTP 206 -> refused, no pin/file kept, retry with complete 200 succeeds!
        xdg_206 = tmp_path / "xdg-206"
        mode["kind"] = "206"
        with pytest.raises(errors.LauncherError, match="206|partial"):
            striim_source.ensure_packages_manifest(
                srv.base_url, VERSION, {"XDG_DATA_HOME": str(xdg_206)}, bundle, driver_urls=driver_urls
            )
        store_206 = striim_source.packages_store_dir(srv.base_url, VERSION, {"XDG_DATA_HOME": str(xdg_206)})
        assert not (store_206 / "pins.json").exists()
        assert not (store_206 / "files" / REQUIRED_DEBS[0]).exists()
        mode["kind"] = "ok"
        m = striim_source.ensure_packages_manifest(
            srv.base_url, VERSION, {"XDG_DATA_HOME": str(xdg_206)}, bundle, driver_urls=driver_urls
        )
        assert json.loads(m.read_text())["sha256"][REQUIRED_DEBS[0]] == _sha256(debs[REQUIRED_DEBS[0]])

        # 2. Unframed 200 -> refused before first pin.
        mode["kind"] = "unframed"
        with pytest.raises(errors.LauncherError, match="Content-Length|chunked|unframed"):
            striim_source.ensure_packages_manifest(
                srv.base_url, VERSION, {"XDG_DATA_HOME": str(tmp_path / "xdg-unframed")}, bundle, driver_urls=driver_urls
            )

        # 3. Truncated chunked -> clean LauncherError (NOT uncaught IncompleteRead).
        mode["kind"] = "bad-chunked"
        with pytest.raises(errors.LauncherError, match="partial|incomplete|truncated"):
            striim_source.ensure_packages_manifest(
                srv.base_url, VERSION, {"XDG_DATA_HOME": str(tmp_path / "xdg-chunked")}, bundle, driver_urls=driver_urls
            )

        # 4. Trickle 1 byte / 35 ms (faster than 0.3 s socket timeout) hits 0.15 s total deadline!
        xdg_trickle = tmp_path / "xdg-trickle"
        mode["kind"] = "trickle"
        t0 = time.monotonic()
        with pytest.raises(errors.LauncherError, match="timed out|timeout"):
            striim_source.ensure_packages_manifest(
                srv.base_url,
                VERSION,
                {"XDG_DATA_HOME": str(xdg_trickle)},
                bundle,
                driver_urls=driver_urls,
                timeout_s=0.35,
                total_timeout_s=0.15,
            )
        elapsed = time.monotonic() - t0
        assert elapsed < 0.6, f"trickle took {elapsed:.3f}s instead of stopping near 0.15s deadline"
        store_t = striim_source.packages_store_dir(srv.base_url, VERSION, {"XDG_DATA_HOME": str(xdg_trickle)})
        assert not list((store_t / "files").glob("*.part-*"))
        # Store lock must be immediately free after failure.
        lock_fd = striim_source._acquire_store_lock(store_t / ".store.lock", 0.1)
        os.close(lock_fd)

        # 5. 302 with 3 MiB redirect body does not drain 3 MiB into memory.
        mode["kind"] = "big-redirect"
        tracemalloc.start()
        try:
            striim_source.ensure_packages_manifest(
                srv.base_url,
                VERSION,
                {"XDG_DATA_HOME": str(tmp_path / "xdg-redir")},
                bundle,
                driver_urls=driver_urls,
                max_deb_bytes=1024,
            )
            _, peak = tracemalloc.get_traced_memory()
        finally:
            tracemalloc.stop()
        assert peak < 1_000_000, f"redirect body drained into memory: peak={peak} bytes"


# --- Unified release stamp + symlinked download-dependencies.sh -----------------------------

@pytest.mark.parametrize(
    "prov_text",
    [
        None,
        'BUILT_FROM = "release"\n',
        'BUILT_FROM = "release"\nDIRTY = False\n',
        _release_provenance_bytes().decode("utf-8"),
    ],
)
def test_stray_or_copied_provenance_in_clone_leaves_all_four_surfaces_at_baseline(
    tmp_path, monkeypatch, prov_text
):
    """Absent, partial, or full copied _provenance.py in an unverified clone layout must leave
    shell script, harness, striim_provision._in_checkout(), and doctor identical to 5737620."""
    from inttest import harness
    from livetest import striim_provision as sp
    from striim_test import doctor

    clone = tmp_path / "clone"
    livetest_dir = clone / "scripts" / "live" / "livetest"
    striim_dir = clone / "scripts" / "live" / "services" / "striim"
    deps_dir = striim_dir / "images" / "striim" / "deps"
    java_dir = clone / "scripts" / "integration" / "java"
    for d in (livetest_dir, deps_dir, java_dir / "src" / "main" / "java", java_dir / "target", clone / "scripts" / "integration" / "inttest"):
        d.mkdir(parents=True, exist_ok=True)

    sh = striim_dir / "download-dependencies.sh"
    shutil.copy2(REPO / "scripts/live/services/striim/download-dependencies.sh", sh)
    (striim_dir / "deps.sha256").write_text("0" * 64 + "  vertica-jdbc-25.3.0-0.jar\n", encoding="utf-8")
    vertica = deps_dir / "vertica-jdbc-25.3.0-0.jar"
    vertica.write_bytes(b"local-vertica")

    if prov_text is not None:
        (livetest_dir / "_provenance.py").write_text(prov_text, encoding="utf-8")

    # 1. striim_provision._in_checkout() & doctor.check_installers()
    fake_sp = livetest_dir / "striim_provision.py"
    fake_sp.write_text("# copy\n", encoding="utf-8")
    monkeypatch.setattr(sp, "__file__", str(fake_sp))
    assert sp._in_checkout() is True
    (c,) = doctor.check_installers({})
    assert c.status == "ok"

    # 2. harness._is_stale (text record) & _extra_jars (includes local vertica)
    fake_h = clone / "scripts" / "integration" / "inttest" / "harness.py"
    fake_h.write_text("# copy\n", encoding="utf-8")
    (java_dir / "pom.xml").write_bytes((REPO / "scripts/integration/java/pom.xml").read_bytes())
    (java_dir / "src" / "main" / "java" / "A.java").write_text("class A {}\n", encoding="utf-8")
    for p in (java_dir / "pom.xml", java_dir / "src" / "main" / "java" / "A.java"):
        os.utime(p, (1000, 1000))
    jar = java_dir / "target" / "inttest-harness.jar"
    jar.write_bytes(b"jar")
    os.utime(jar, (2000, 2000))
    monkeypatch.setattr(harness, "__file__", str(fake_h))
    monkeypatch.setattr(harness, "_JAVA_DIR", java_dir)
    monkeypatch.setattr(harness, "_JAVA_SRC", java_dir / "src")
    monkeypatch.setattr(harness, "_JAVA_POM", java_dir / "pom.xml")
    (java_dir / "target" / "inttest-harness.jar.sources").write_text(
        "\n".join(harness._source_names(harness._sources())) + "\n", encoding="utf-8"
    )
    assert harness._is_stale(jar) is False
    assert str(vertica) in harness._extra_jars()

    # 3. download-dependencies.sh reaches the durable curl trap (does NOT exit 2).
    bindir = tmp_path / "bin"
    bindir.mkdir()
    trap_marker = tmp_path / "curl-hit.txt"
    fake_curl = bindir / "curl"
    fake_curl.write_text(
        f'#!/usr/bin/env bash\necho "$@" >> "{trap_marker}"\nexit 22\n', encoding="utf-8"
    )
    fake_curl.chmod(0o755)
    env = _clean_sub_env({"PATH": f"{bindir}{os.pathsep}{os.environ.get('PATH', '')}"})
    r = subprocess.run(["bash", str(sh)], cwd=tmp_path, env=env, capture_output=True, text=True, timeout=30)
    assert r.returncode == 1
    assert trap_marker.is_file(), "unstamped clone script must reach S3 curl probe"


def test_download_dependencies_sh_refuses_through_outside_file_symlink(tmp_path):
    """Invoking download-dependencies.sh inside a verified release tree via an outside file
    symlink must still exit 2 before creating dirs or calling curl."""
    files, _ = _phase2_framework_files()
    files["scripts/live/services/striim/download-dependencies.sh"] = (
        (REPO / "scripts/live/services/striim/download-dependencies.sh").read_bytes(),
        True,
    )
    data_dir = _make_bundle(tmp_path / "data", files)
    bundle = inventory.load_bundle(data_dir)
    work_dir = tmp_path / "rel" / "work" / "proj"
    inventory.extract_working_copy(bundle, work_dir)

    real_sh = work_dir / "scripts" / "live" / "services" / "striim" / "download-dependencies.sh"
    outside_link = tmp_path / "outside-dl.sh"
    outside_link.symlink_to(real_sh)

    bindir = tmp_path / "bin"
    bindir.mkdir()
    trap_marker = tmp_path / "curl-hit.txt"
    fake_curl = bindir / "curl"
    fake_curl.write_text(
        f'#!/usr/bin/env bash\necho "$@" >> "{trap_marker}"\nexit 99\n', encoding="utf-8"
    )
    fake_curl.chmod(0o755)
    env = _clean_sub_env({"PATH": f"{bindir}{os.pathsep}{os.environ.get('PATH', '')}"})

    for target in (real_sh, outside_link):
        r = subprocess.run(["bash", str(target)], cwd=tmp_path, env=env, capture_output=True, text=True, timeout=30)
        assert r.returncode == 2, f"{target}: stdout={r.stdout}\nstderr={r.stderr}"
        assert not trap_marker.exists(), f"{target} reached curl!"


# --- Harness rejects mid-build source change and wrong-name jar -----------------------------

def test_harness_discards_mid_build_edited_jar_and_wrong_name_output(tmp_path, monkeypatch):
    """Mid-build source edit followed by restoration must NOT leave a reusable jar or record;
    a sole wrong-name output on first build is also discarded with HarnessError."""
    from inttest import harness
    from livetest import dockercmd

    _, work_dir, _ = _extract_verified_work_copy(tmp_path / "wc")
    java_dir = work_dir / "scripts" / "integration" / "java"
    src_a = java_dir / "src" / "main" / "java" / "A.java"
    orig_src = src_a.read_bytes()
    orig_mtime = src_a.stat().st_mtime
    tdir = java_dir / "target"

    monkeypatch.setattr(harness, "_JAVA_DIR", java_dir)
    monkeypatch.setattr(harness, "_JAVA_SRC", java_dir / "src")
    monkeypatch.setattr(harness, "_JAVA_POM", java_dir / "pom.xml")

    # 1. Mid-build edit -> must raise HarnessError and leave NO jar or .sources record behind.
    def edit_during_mvn(argv, **kwargs):
        src_a.write_bytes(b"class A { int mutated; }\n")
        tdir.mkdir(parents=True, exist_ok=True)
        (tdir / "inttest-harness.jar").write_bytes(b"jar-from-mutated-src")
        return types.SimpleNamespace(returncode=0, stdout="", stderr="")

    monkeypatch.setattr(dockercmd, "run", edit_during_mvn)
    with pytest.raises(harness.HarnessError, match="changed"):
        harness.ensure_harness_jar()
    # Even after restoring A.java and its mtime, NO jar or record exists!
    src_a.write_bytes(orig_src)
    os.utime(src_a, (orig_mtime, orig_mtime))
    assert not (tdir / "inttest-harness.jar").exists()
    assert not (tdir / "inttest-harness.jar.sources").exists()

    # 2. Sole wrong-name output on first build -> discarded with HarnessError.
    def wrong_name_mvn(argv, **kwargs):
        tdir.mkdir(parents=True, exist_ok=True)
        (tdir / "inttest-harness-stale.jar").write_bytes(b"wrong-name")
        return types.SimpleNamespace(returncode=0, stdout="", stderr="")

    monkeypatch.setattr(dockercmd, "run", wrong_name_mvn)
    with pytest.raises(harness.HarnessError, match="unexpected|inttest-harness.jar"):
        harness.ensure_harness_jar()
    assert not (tdir / "inttest-harness-stale.jar").exists()


# --- Doctor gets presence hint only (no URL); userinfo & malformed URLs refused -------------

def test_url_sanitization_and_doctor_never_receives_or_prints_raw_url(tmp_path):
    """Userinfo and malformed URLs (unmatched bracket) raise sanitized LauncherError (exit 2);
    cold doctor receives only a presence hint and never sees or prints the literal URL."""
    files, _ = _phase2_framework_files()
    data_dir = _make_bundle(tmp_path / "data", files)
    proj = _make_project(tmp_path / "proj")
    xdg = tmp_path / "xdg"

    # Userinfo rejected without leaking secret password.
    with pytest.raises(errors.LauncherError) as exc_u:
        striim_source.validate_packages_url("https://alice:s3cr3t-pass@packages.example.com/striim")
    assert exc_u.value.code == 2
    assert "s3cr3t-pass" not in exc_u.value.message
    assert "alice" not in exc_u.value.message

    # Unmatched bracket -> clean LauncherError (NOT uncaught ValueError).
    with pytest.raises(errors.LauncherError) as exc_b:
        striim_source.validate_packages_url("http://[::1/striim")
    assert exc_b.value.code == 2

    # Cold doctor receives NO literal URL in child_env!
    secret_url = "http://127.0.0.1:43210/private-repo-token-xyz"
    captured = []
    rc = cli.launch(
        ["doctor", "--targets", str(proj)],
        env={"XDG_DATA_HOME": str(xdg), "SLT_STRIIM_PACKAGES_URL": secret_url},
        cwd=tmp_path,
        data_dir=data_dir,
        exec_fn=lambda py, argv, env: captured.append(env) or 0,
    )
    assert rc == 0
    for k, v in captured[0].items():
        assert secret_url not in str(v), f"literal URL leaked in child env {k}"


# --- Leftover valid Teradata jar excluded when opt-in disabled ------------------------------

def test_disabled_teradata_excludes_leftover_valid_teradata_jar_in_release(tmp_path, monkeypatch):
    """In a verified release tree with SLT_TERADATA_JDBC=0, a correctly hashed leftover
    terajdbc jar is excluded by harness._extra_jars() and cleaned up by revalidation."""
    from inttest import harness

    bundle, work_dir, drivers = _extract_verified_work_copy(tmp_path / "wc")
    fake_h = work_dir / "scripts" / "integration" / "inttest" / "harness.py"
    fake_h.parent.mkdir(parents=True, exist_ok=True)
    fake_h.write_text("# copy\n", encoding="utf-8")
    monkeypatch.setattr(harness, "__file__", str(fake_h))
    monkeypatch.delenv("INT_EXTRA_CLASSPATH", raising=False)
    monkeypatch.setenv("SLT_TERADATA_JDBC", "0")

    deps = work_dir / "scripts" / "live" / "services" / "striim" / "images" / "striim" / "deps"
    tera = deps / TERADATA_JAR
    vertica = deps / "vertica-jdbc-25.3.0-0.jar"
    tera.write_bytes(drivers[TERADATA_JAR])
    vertica.write_bytes(drivers["vertica-jdbc-25.3.0-0.jar"])

    got_disabled = harness._extra_jars()
    assert str(vertica) in got_disabled
    assert str(tera) not in got_disabled

    # Opt-in enabled -> included!
    monkeypatch.setenv("SLT_TERADATA_JDBC", "1")
    got_enabled = harness._extra_jars()
    assert str(tera) in got_enabled

    # Launcher revalidation removes leftover Teradata jar when teradata_opt_in="0".
    invalidated = inventory.revalidate_generated_outputs(work_dir, bundle, teradata_opt_in="0")
    assert any(TERADATA_JAR in item for item in invalidated)
    assert not tera.exists()
    assert vertica.is_file()
