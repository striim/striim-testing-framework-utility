"""Hermetic tests for Phase 2: Striim source binding, packages URL downloader,
release-stamp checkout guard, exit-2 missing-source surfaces, and generated-output revalidation.

No real network downloads, no Docker, no Striim, no Maven. Local fake installers and drivers are
served from an in-process 127.0.0.1 http.server or file:// in a temp dir.
"""
from __future__ import annotations

import functools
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
from pathlib import Path

import pytest

REPO = Path(__file__).resolve().parents[1]
LAUNCHER_DIR = REPO / "launcher"
if str(LAUNCHER_DIR) not in sys.path:
    sys.path.insert(0, str(LAUNCHER_DIR))
if str(REPO / "tests") not in sys.path:
    sys.path.insert(0, str(REPO / "tests"))

from striim_test_launcher import cli, errors, inventory  # noqa: E402
from test_launcher_core import _make_bundle, _make_project, _minimal_framework_files  # noqa: E402
from test_launcher_release_and_acceptance import (  # noqa: E402
    _clean_sub_env,
    _install_wheel_offline_venv,
    release,
)

VERSION = "5.4.2"
DEPS_SHA256_REL = "scripts/live/services/striim/deps.sha256"
PROVENANCE_REL = "scripts/live/livetest/_provenance.py"
TERADATA_JAR = "terajdbc-20.00.00.46.jar"
REQUIRED_THIRD_PARTY = (
    "sqljdbc_6.0.8112.200_enu.tar.gz",
    "mysql-connector-java-8.0.30.zip",
    "vertica-jdbc-25.3.0-0.jar",
    "jmx_prometheus_javaagent-0.16.1.jar",
    "instantclient-basic-linux.x64-21.6.0.0.0dbru.zip",
)
REQUIRED_DEBS = (
    f"striim-dbms-{VERSION}-Linux.deb",
    f"striim-node-{VERSION}-Linux.deb",
    f"striim-agent-{VERSION}-Linux.deb",
    f"striim-samples-{VERSION}-Linux.deb",
)


def _sha256(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def _release_provenance_bytes(version: str = "0.3.2", commit: str = "a" * 40) -> bytes:
    return (
        '"""Generated release build provenance; do not edit."""\n'
        f'VERSION = "{version}"\n'
        f'GIT_SHA = "{commit}"\n'
        "DIRTY = False\n"
        'BUILT_FROM = "release"\n'
    ).encode("utf-8")


def _phase2_framework_files(
    *,
    third_party_bytes: dict[str, bytes] | None = None,
    version: str = "0.3.2",
    commit: str = "a" * 40,
) -> tuple[dict[str, tuple[bytes, bool]], dict[str, bytes]]:
    """Minimal bundle carrying release-stamped _provenance.py, deps.sha256, and real pom.xml."""
    files = dict(_minimal_framework_files())
    files[PROVENANCE_REL] = (_release_provenance_bytes(version, commit), False)
    if third_party_bytes is None:
        third_party_bytes = {
            name: f"driver-payload:{name}".encode("utf-8")
            for name in (*REQUIRED_THIRD_PARTY, TERADATA_JAR)
        }
    deps_lines = [f"{_sha256(raw)}  {name}" for name, raw in sorted(third_party_bytes.items())]
    files[DEPS_SHA256_REL] = (("\n".join(deps_lines) + "\n").encode("utf-8"), False)
    files["scripts/integration/java/pom.xml"] = (
        (REPO / "scripts/integration/java/pom.xml").read_bytes(),
        False,
    )
    files["scripts/integration/java/src/main/java/A.java"] = (b"class A {}\n", False)
    files["scripts/integration/java/src/main/resources/log4j2.xml"] = (b"<Configuration/>\n", False)
    return files, third_party_bytes


def _make_manifest_inputs(root: Path, *, version: str = VERSION, salt: bytes = b"v1") -> Path:
    ddir = root / "files"
    ddir.mkdir(parents=True, exist_ok=True)
    digests = {}
    for name in (*REQUIRED_DEBS, *REQUIRED_THIRD_PARTY):
        payload = salt + b":" + name.encode("utf-8")
        (ddir / name).write_bytes(payload)
        digests[name] = _sha256(payload)
    manifest = root / "deps-manifest.json"
    manifest.write_text(
        json.dumps({"schemaVersion": 1, "directory": "files", "sha256": digests}, indent=2) + "\n",
        encoding="utf-8",
    )
    return manifest


class _LocalAssetServer:
    """Controllable 127.0.0.1 HTTP server for hermetic installer/driver download tests."""

    def __init__(self, assets: dict[str, bytes]):
        self.assets = dict(assets)
        self.requests: list[str] = []
        self.truncate_paths: dict[str, int] = {}
        self.hang_paths: dict[str, float] = {}
        self.trickle_paths: dict[str, tuple[int, float]] = {}
        self.redirect_paths: dict[str, str] = {}
        self.omit_length_paths: set[str] = set()
        self.chunked_paths: set[str] = set()
        server_ref = self

        class Handler(http.server.BaseHTTPRequestHandler):
            protocol_version = "HTTP/1.1"

            def log_message(self, fmt, *args):
                return

            def do_GET(self):
                name = self.path.lstrip("/")
                server_ref.requests.append(name)
                if name in server_ref.redirect_paths:
                    self.send_response(302)
                    self.send_header("Location", server_ref.redirect_paths[name])
                    self.send_header("Connection", "close")
                    self.end_headers()
                    return
                if name in server_ref.hang_paths:
                    delay = server_ref.hang_paths[name]
                    self.send_response(200)
                    self.send_header("Content-Length", "1024")
                    self.send_header("Connection", "close")
                    self.end_headers()
                    time.sleep(delay)
                    return
                if name in server_ref.trickle_paths:
                    total, interval = server_ref.trickle_paths[name]
                    self.send_response(200)
                    self.send_header("Content-Length", str(total))
                    self.send_header("Connection", "close")
                    self.end_headers()
                    for _ in range(total):
                        try:
                            self.wfile.write(b"x")
                            self.wfile.flush()
                        except OSError:
                            return
                        time.sleep(interval)
                    return
                if name not in server_ref.assets:
                    self.send_response(404)
                    self.send_header("Connection", "close")
                    self.end_headers()
                    return
                data = server_ref.assets[name]
                self.send_response(200)
                self.send_header("Connection", "close")
                if name in server_ref.chunked_paths:
                    self.send_header("Transfer-Encoding", "chunked")
                    self.end_headers()
                    pos = 0
                    while pos < len(data):
                        piece = data[pos : pos + 256]
                        pos += len(piece)
                        try:
                            self.wfile.write(f"{len(piece):x}\r\n".encode("ascii") + piece + b"\r\n")
                            self.wfile.flush()
                        except OSError:
                            return
                    try:
                        self.wfile.write(b"0\r\n\r\n")
                        self.wfile.flush()
                    except OSError:
                        return
                    return
                if name not in server_ref.omit_length_paths:
                    self.send_header("Content-Length", str(len(data)))
                self.end_headers()
                if name in server_ref.truncate_paths:
                    cut = server_ref.truncate_paths[name]
                    self.wfile.write(data[:cut])
                    self.wfile.flush()
                    return
                self.wfile.write(data)
                self.wfile.flush()

        class _ThreadedHTTPServer(socketserver.ThreadingMixIn, http.server.HTTPServer):
            daemon_threads = True
            allow_reuse_address = True

        self._httpd = _ThreadedHTTPServer(("127.0.0.1", 0), Handler)
        self.port = self._httpd.server_address[1]
        self.base_url = f"http://127.0.0.1:{self.port}"
        self._thread = threading.Thread(target=self._httpd.serve_forever, daemon=True)

    def __enter__(self) -> "_LocalAssetServer":
        self._thread.start()
        return self

    def __exit__(self, exc_type, exc, tb) -> None:
        self._httpd.shutdown()
        self._httpd.server_close()
        self._thread.join(timeout=5)


def _unused_local_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


@pytest.fixture(scope="module")
def p2_wheel(tmp_path_factory):
    check = subprocess.run(
        ["git", "-C", str(REPO), "rev-parse", "--verify", "--quiet", "HEAD^{commit}"],
        capture_output=True,
        text=True,
        timeout=30,
    )
    if check.returncode != 0:
        pytest.skip("needs a git checkout with HEAD")
    out_dir = tmp_path_factory.mktemp("p2-wheel")
    return release.build_wheel(REPO, ref="HEAD", out_dir=out_dir, python=sys.executable)


@pytest.fixture(scope="module")
def p2_cli(p2_wheel, tmp_path_factory):
    venv_dir = tmp_path_factory.mktemp("p2-venv") / "venv"
    return _install_wheel_offline_venv(p2_wheel, venv_dir)


# --- 1. Verified release stamp ends checkout behaviour -------------------------------------

def test_release_stamp_ends_checkout_mode_in_working_copy_while_clone_stays_checkout(tmp_path, monkeypatch):
    from livetest import striim_provision as sp

    # Clone itself has no _provenance.py -> _in_checkout() is True and candidate_mode() is False.
    monkeypatch.delenv(sp.DEPS_MANIFEST_ENV, raising=False)
    assert sp._in_checkout() is True
    assert sp.candidate_mode() is False

    # Verified release working copy extracted under rel/work/proj carries release.json,
    # inventory.json, and matching release-stamped _provenance.py.
    files, _ = _phase2_framework_files()
    data_dir = _make_bundle(tmp_path / "data", files)
    bundle = inventory.load_bundle(data_dir)
    work_dir = tmp_path / "rel" / "work" / "proj"
    inventory.extract_working_copy(bundle, work_dir)
    wc_live = work_dir / "scripts" / "live" / "livetest"
    fake_sp = wc_live / "striim_provision.py"
    fake_sp.write_text("# copy\n", encoding="utf-8")

    monkeypatch.setattr(sp, "__file__", str(fake_sp))
    assert sp._in_checkout() is False
    assert sp.candidate_mode() is True

    # Ensure staging, builds, and warm reuse all demand a verified manifest (never call downloader).
    ctx = tmp_path / "ctx"
    with pytest.raises(sp.StriimDepsError, match=sp.DEPS_MANIFEST_ENV):
        sp.ensure_deps(ctx, {"STRIIM_VERSION": VERSION}, run=lambda *a, **k: pytest.fail("downloaded"))
    with pytest.raises(sp.StriimDepsError, match=sp.DEPS_MANIFEST_ENV):
        sp.ensure_image(ctx, {"STRIIM_VERSION": VERSION}, run=lambda *a, **k: pytest.fail("built"))
    with pytest.raises(sp.StriimDepsError, match=sp.DEPS_MANIFEST_ENV):
        sp.verify_current_inputs(ctx, {"STRIIM_VERSION": VERSION})

    # Tampered/non-release _provenance.py OR a bare _provenance.py without verified release metadata
    # does NOT falsely trigger release mode in a clone.
    (wc_live / "_provenance.py").write_text('BUILT_FROM = "checkout"\n', encoding="utf-8")
    assert sp._in_checkout() is True
    assert sp.candidate_mode() is False

    bare_live = tmp_path / "bare-clone" / "scripts" / "live" / "livetest"
    bare_live.mkdir(parents=True)
    bare_sp = bare_live / "striim_provision.py"
    bare_sp.write_text("# copy\n", encoding="utf-8")
    (bare_live / "_provenance.py").write_bytes(_release_provenance_bytes())
    monkeypatch.setattr(sp, "__file__", str(bare_sp))
    assert sp._in_checkout() is True
    assert sp.candidate_mode() is False


def test_download_dependencies_sh_refuses_beside_release_stamp_and_works_without_it(tmp_path):
    # Verified release working copy: extract a real bundle into rel/work/proj so
    # release.json + inventory.json + _provenance.py verify identically to a real install.
    files, _ = _phase2_framework_files()
    files["scripts/live/services/striim/download-dependencies.sh"] = (
        (REPO / "scripts/live/services/striim/download-dependencies.sh").read_bytes(),
        True,
    )
    data_dir = _make_bundle(tmp_path / "data", files)
    bundle = inventory.load_bundle(data_dir)
    work_dir = tmp_path / "rel" / "work" / "proj"
    inventory.extract_working_copy(bundle, work_dir)
    sh = work_dir / "scripts" / "live" / "services" / "striim" / "download-dependencies.sh"

    # Durable marker trap curl (since the S3 probe discards stderr).
    bindir = tmp_path / "bin"
    bindir.mkdir()
    trap_marker = tmp_path / "curl-called.txt"
    trap_curl = bindir / "curl"
    trap_curl.write_text(
        f'#!/usr/bin/env bash\necho "$@" >> "{trap_marker}"\nexit 22\n', encoding="utf-8"
    )
    trap_curl.chmod(0o755)
    env = _clean_sub_env({"PATH": f"{bindir}{os.pathsep}{os.environ.get('PATH', '')}"})

    # 1. Verified release working copy -> exit 2, curl trap marker absent, no deps/ created.
    r = subprocess.run(["bash", str(sh)], cwd=tmp_path, env=env, capture_output=True, text=True, timeout=30)
    assert r.returncode == 2, f"stdout={r.stdout}\nstderr={r.stderr}"
    assert not trap_marker.exists(), "released download-dependencies.sh must never call curl"
    assert "disabled" in r.stderr.lower() or "released" in r.stderr.lower()

    # 2. Unstamped clone positive control -> reaches curl trap (proves script is not unconditionally disabled).
    clone_striim = tmp_path / "clone" / "scripts" / "live" / "services" / "striim"
    clone_striim.mkdir(parents=True)
    clone_sh = clone_striim / "download-dependencies.sh"
    shutil.copy2(REPO / "scripts/live/services/striim/download-dependencies.sh", clone_sh)
    r_clone = subprocess.run(
        ["bash", str(clone_sh)], cwd=tmp_path, env=env, capture_output=True, text=True, timeout=30
    )
    assert r_clone.returncode == 1
    assert trap_marker.is_file(), "unstamped clone download-dependencies.sh must reach curl"


def test_no_new_slt_literal_added_under_scripts_compared_to_baseline(tmp_path):
    """doctor.known_keys on HEAD must stay identical to 5737620 (no new SLT_* literal under scripts/)."""
    check = subprocess.run(
        ["git", "-C", str(REPO), "rev-parse", "--verify", "--quiet", "5737620^{commit}"],
        capture_output=True,
        text=True,
        timeout=30,
    )
    if check.returncode != 0:
        pytest.skip("baseline commit 5737620 not present")
    from striim_test import doctor
    from test_launcher_release_and_acceptance import _export_commit_to_dir

    base = tmp_path / "base"
    _export_commit_to_dir("5737620", base)
    base_exact, base_pats = doctor.known_keys(base)
    curr_exact, curr_pats = doctor.known_keys(REPO)
    assert curr_exact == base_exact, f"diff={curr_exact ^ base_exact}"
    assert [p.pattern for p in curr_pats] == [p.pattern for p in base_pats]


# --- 2. Native mode: STRIIM_URL sets SLT_STRIIM_NATIVE_ONLY=1 and never provisions ----------

def test_native_mode_sets_native_only_from_shell_or_dotenv_and_never_downloads(tmp_path):
    files, _ = _phase2_framework_files()
    data_dir = _make_bundle(tmp_path / "data", files)
    xdg = tmp_path / "xdg"

    # Shell STRIIM_URL -> sets SLT_STRIIM_NATIVE_ONLY=1, strips SLT_STRIIM_PACKAGES_URL, zero requests.
    proj_shell = _make_project(tmp_path / "proj-shell")
    captured = []
    with _LocalAssetServer({}) as srv:
        rc = cli.launch(
            ["run", "--targets", str(proj_shell)],
            env={
                "XDG_DATA_HOME": str(xdg),
                "STRIIM_URL": "http://127.0.0.1:9080",
                "SLT_STRIIM_PACKAGES_URL": srv.base_url,
            },
            cwd=tmp_path,
            data_dir=data_dir,
            exec_fn=lambda py, argv, env: captured.append(env) or 0,
        )
        assert rc == 0
        assert srv.requests == []
    assert captured[-1]["SLT_STRIIM_NATIVE_ONLY"] == "1"
    assert "SLT_STRIIM_PACKAGES_URL" not in captured[-1]

    # Project .env STRIIM_URL -> also sets SLT_STRIIM_NATIVE_ONLY=1 (even if shell had =0).
    proj_dot = _make_project(tmp_path / "proj-dot", dotenv="STRIIM_URL=http://127.0.0.1:9080\n")
    rc = cli.launch(
        ["run", "--targets", str(proj_dot)],
        env={"XDG_DATA_HOME": str(xdg), "SLT_STRIIM_NATIVE_ONLY": "0"},
        cwd=tmp_path,
        data_dir=data_dir,
        exec_fn=lambda py, argv, env: captured.append(env) or 0,
    )
    assert rc == 0
    assert captured[-1]["SLT_STRIIM_NATIVE_ONLY"] == "1"


def test_native_mode_unreachable_url_fails_before_provisioning(tmp_path, monkeypatch):
    """With STRIIM_URL pointing at a closed port (or failing probe) and SLT_STRIIM_NATIVE_ONLY=1,
    _resolve_striim raises RuntimeError (failing the case) and never reaches _provision."""
    try:
        import striim_api  # noqa: F401
    except ImportError:
        monkeypatch.setitem(sys.modules, "striim_api", types.ModuleType("striim_api"))
    from livetest import plugin, striim_provision as sp

    closed_port = _unused_local_port()
    monkeypatch.setenv("STRIIM_URL", f"http://127.0.0.1:{closed_port}")
    monkeypatch.setenv("SLT_STRIIM_NATIVE_ONLY", "1")
    monkeypatch.setattr(plugin, "_cluster_provision_lock", lambda: tmp_path / "cluster.lock")
    monkeypatch.setattr(plugin, "probe_reachable", lambda *a, **k: False)
    monkeypatch.setattr(time, "sleep", lambda _s: None)
    monkeypatch.setattr(
        sp, "ensure_deps", lambda *a, **k: pytest.fail("must never reach provisioning in native mode")
    )
    monkeypatch.setattr(
        sp, "ensure_image", lambda *a, **k: pytest.fail("must never reach provisioning in native mode")
    )
    monkeypatch.setattr(
        sp, "cluster_up", lambda *a, **k: pytest.fail("must never reach provisioning in native mode")
    )

    with pytest.raises(RuntimeError, match="SLT_STRIIM_NATIVE_ONLY=1"):
        plugin._resolve_striim(types.SimpleNamespace())


# --- 3. Docker mode: packages URL download, pinning, refusal on change/partial/timeout/bad digest

def test_packages_url_downloads_pins_reuses_and_refuses_changed_file(tmp_path):
    from striim_test_launcher import striim_source

    files, drivers = _phase2_framework_files()
    data_dir = _make_bundle(tmp_path / "data", files)
    bundle = inventory.load_bundle(data_dir)
    debs = {name: f"deb-v1:{name}".encode("utf-8") for name in REQUIRED_DEBS}
    all_assets = {**debs, **drivers}

    xdg = tmp_path / "xdg"
    env = {"XDG_DATA_HOME": str(xdg)}
    with _LocalAssetServer(all_assets) as srv:
        driver_urls = {name: f"{srv.base_url}/{name}" for name in drivers}
        # First run downloads 4 debs + 5 required third-party drivers (NOT Teradata).
        manifest = striim_source.ensure_packages_manifest(
            srv.base_url,
            VERSION,
            env,
            bundle,
            teradata_opt_in="0",
            driver_urls=driver_urls,
        )
        assert manifest.is_absolute() and manifest.is_file()
        assert TERADATA_JAR not in srv.requests
        assert set(srv.requests) == set(REQUIRED_DEBS) | set(REQUIRED_THIRD_PARTY)
        doc = json.loads(manifest.read_text(encoding="utf-8"))
        assert doc["schemaVersion"] == 1
        assert doc["directory"] == "files"
        for name in REQUIRED_DEBS:
            assert doc["sha256"][name] == _sha256(debs[name])
        assert TERADATA_JAR not in doc["sha256"]

        # Second run verifies cached files without re-downloading.
        srv.requests.clear()
        manifest2 = striim_source.ensure_packages_manifest(
            srv.base_url,
            VERSION,
            env,
            bundle,
            teradata_opt_in="0",
            driver_urls=driver_urls,
        )
        assert manifest2 == manifest
        assert srv.requests == []

        # Opting into Teradata fetches ONLY Teradata, publishes a SEPARATE immutable manifest,
        # and leaves the base manifest bytes and deb pins completely untouched.
        base_manifest_bytes = manifest.read_bytes()
        manifest_td = striim_source.ensure_packages_manifest(
            srv.base_url,
            VERSION,
            env,
            bundle,
            teradata_opt_in="1",
            driver_urls=driver_urls,
        )
        assert manifest_td != manifest
        assert manifest.read_bytes() == base_manifest_bytes
        assert srv.requests == [TERADATA_JAR]
        doc_td = json.loads(manifest_td.read_text(encoding="utf-8"))
        assert doc_td["sha256"][TERADATA_JAR] == _sha256(drivers[TERADATA_JAR])

        # Mutate cached deb on disk -> refused (never silently re-pinned).
        cached_deb = manifest.parent / "files" / REQUIRED_DEBS[0]
        orig_bytes = cached_deb.read_bytes()
        cached_deb.write_bytes(b"tampered-deb-bytes")
        with pytest.raises(errors.LauncherError, match=REQUIRED_DEBS[0]):
            striim_source.ensure_packages_manifest(
                srv.base_url,
                VERSION,
                env,
                bundle,
                teradata_opt_in="0",
                driver_urls=driver_urls,
            )

        # Delete cached deb and change upstream bytes at the SAME URL -> refused, never re-pinned!
        cached_deb.unlink()
        srv.assets[REQUIRED_DEBS[0]] = b"upstream-changed-deb-v2"
        with pytest.raises(errors.LauncherError, match="changed|mismatch|re-pin"):
            striim_source.ensure_packages_manifest(
                srv.base_url,
                VERSION,
                env,
                bundle,
                teradata_opt_in="0",
                driver_urls=driver_urls,
            )
        # No partial or replaced file kept, and recorded pin stays v1!
        assert not cached_deb.exists()
        assert not list((manifest.parent / "files").glob("*.part-*"))
        assert json.loads(manifest.read_text(encoding="utf-8"))["sha256"][REQUIRED_DEBS[0]] == _sha256(orig_bytes)


def test_packages_url_supports_file_scheme(tmp_path):
    from striim_test_launcher import striim_source

    files, drivers = _phase2_framework_files()
    data_dir = _make_bundle(tmp_path / "data", files)
    bundle = inventory.load_bundle(data_dir)
    src_dir = tmp_path / "local-pkg-dir"
    src_dir.mkdir()
    for name in REQUIRED_DEBS:
        (src_dir / name).write_bytes(f"file-deb:{name}".encode("utf-8"))
    for name, raw in drivers.items():
        (src_dir / name).write_bytes(raw)

    base_url = src_dir.as_uri()
    driver_urls = {name: (src_dir / name).as_uri() for name in drivers}
    manifest = striim_source.ensure_packages_manifest(
        base_url,
        VERSION,
        {"XDG_DATA_HOME": str(tmp_path / "xdg")},
        bundle,
        teradata_opt_in="0",
        driver_urls=driver_urls,
    )
    assert manifest.is_file()
    assert (manifest.parent / "files" / REQUIRED_DEBS[0]).read_bytes() == f"file-deb:{REQUIRED_DEBS[0]}".encode()


def test_packages_url_refuses_partial_timeout_oversize_wrong_driver_digest_and_file_redirect(tmp_path):
    from striim_test_launcher import striim_source

    files, drivers = _phase2_framework_files()
    data_dir = _make_bundle(tmp_path / "data", files)
    bundle = inventory.load_bundle(data_dir)
    debs = {name: f"deb-data-0123456789:{name}".encode("utf-8") for name in REQUIRED_DEBS}

    # 1. Partial download (Content-Length says full length, server closes early) -> never counts.
    with _LocalAssetServer({**debs, **drivers}) as srv:
        srv.truncate_paths[REQUIRED_DEBS[0]] = 5
        xdg = tmp_path / "xdg-partial"
        with pytest.raises(errors.LauncherError, match="partial|truncated|incomplete"):
            striim_source.ensure_packages_manifest(
                srv.base_url,
                VERSION,
                {"XDG_DATA_HOME": str(xdg)},
                bundle,
                driver_urls={n: f"{srv.base_url}/{n}" for n in drivers},
            )
        store = striim_source.packages_store_dir(srv.base_url, VERSION, {"XDG_DATA_HOME": str(xdg)})
        assert not (store / "files" / REQUIRED_DEBS[0]).exists()
        assert not list((store / "files").glob("*.part-*")) if (store / "files").exists() else True

    # 2. Timeout (trickle faster than per-read socket timeout so ONLY total deadline can trip it)
    #    -> fails cleanly within bounded time, leaves no partial file.
    with _LocalAssetServer({**debs, **drivers}) as srv:
        srv.trickle_paths[REQUIRED_DEBS[0]] = (100, 0.03)
        xdg = tmp_path / "xdg-timeout"
        t0 = time.monotonic()
        with pytest.raises(errors.LauncherError, match="timed out|timeout"):
            striim_source.ensure_packages_manifest(
                srv.base_url,
                VERSION,
                {"XDG_DATA_HOME": str(xdg)},
                bundle,
                driver_urls={n: f"{srv.base_url}/{n}" for n in drivers},
                timeout_s=0.4,
                total_timeout_s=0.25,
            )
        elapsed = time.monotonic() - t0
        assert elapsed < 1.2, f"total deadline did not interrupt trickle: {elapsed:.2f}s"
        store = striim_source.packages_store_dir(srv.base_url, VERSION, {"XDG_DATA_HOME": str(xdg)})
        assert not (store / "files" / REQUIRED_DEBS[0]).exists()

    # 3. Size bound exceeded on chunked transfer (no Content-Length) -> refused, no partial kept.
    with _LocalAssetServer({**debs, **drivers}) as srv:
        srv.assets[REQUIRED_DEBS[0]] = b"X" * 4096
        srv.chunked_paths.add(REQUIRED_DEBS[0])
        xdg = tmp_path / "xdg-oversize"
        with pytest.raises(errors.LauncherError, match="size|limit|exceed"):
            striim_source.ensure_packages_manifest(
                srv.base_url,
                VERSION,
                {"XDG_DATA_HOME": str(xdg)},
                bundle,
                driver_urls={n: f"{srv.base_url}/{n}" for n in drivers},
                max_deb_bytes=1024,
            )
        store = striim_source.packages_store_dir(srv.base_url, VERSION, {"XDG_DATA_HOME": str(xdg)})
        assert not (store / "files" / REQUIRED_DEBS[0]).exists()

    # 4. Wrong third-party driver digest vs deps.sha256 -> refused, driver not kept.
    bad_driver = REQUIRED_THIRD_PARTY[1]
    bad_assets = {**debs, **drivers, bad_driver: b"corrupted-mysql-driver"}
    with _LocalAssetServer(bad_assets) as srv:
        xdg = tmp_path / "xdg-bad-driver"
        with pytest.raises(errors.LauncherError, match=bad_driver):
            striim_source.ensure_packages_manifest(
                srv.base_url,
                VERSION,
                {"XDG_DATA_HOME": str(xdg)},
                bundle,
                driver_urls={n: f"{srv.base_url}/{n}" for n in drivers},
            )
        store = striim_source.packages_store_dir(srv.base_url, VERSION, {"XDG_DATA_HOME": str(xdg)})
        assert not (store / "files" / bad_driver).exists()

    # 5. HTTP redirect to file:// -> refused.
    with _LocalAssetServer({**debs, **drivers}) as srv:
        srv.redirect_paths[REQUIRED_DEBS[0]] = (tmp_path / "secret").as_uri()
        xdg = tmp_path / "xdg-redir"
        with pytest.raises(errors.LauncherError, match="redirect"):
            striim_source.ensure_packages_manifest(
                srv.base_url,
                VERSION,
                {"XDG_DATA_HOME": str(xdg)},
                bundle,
                driver_urls={n: f"{srv.base_url}/{n}" for n in drivers},
            )


def test_source_keys_refused_in_project_dotenv_and_only_absolute_manifest_reaches_child(tmp_path):
    files, drivers = _phase2_framework_files()
    data_dir = _make_bundle(tmp_path / "data", files)
    xdg = tmp_path / "xdg"

    # Both keys refused in project .env.
    for key, val in (
        ("SLT_STRIIM_DEPS_MANIFEST", "/tmp/m.json"),
        ("SLT_STRIIM_PACKAGES_URL", "https://example.invalid/striim"),
    ):
        proj = _make_project(tmp_path / f"proj-{key}", dotenv=f"{key}={val}\n")
        with pytest.raises(errors.LauncherError) as exc:
            cli.launch(
                ["list", "--targets", str(proj)],
                env={"XDG_DATA_HOME": str(xdg)},
                cwd=tmp_path,
                data_dir=data_dir,
                exec_fn=lambda *a: 0,
            )
        assert exc.value.code == 2
        assert key in exc.value.message and "shell" in exc.value.message.lower()

    # Relative SLT_STRIIM_DEPS_MANIFEST in shell -> resolved against caller_cwd before child runs.
    caller = tmp_path / "caller-dir"
    manifest = _make_manifest_inputs(caller / "rel-deps")
    proj = _make_project(tmp_path / "proj-ok")
    captured = []
    rc = cli.launch(
        ["run", "--targets", str(proj)],
        env={"XDG_DATA_HOME": str(xdg), "SLT_STRIIM_DEPS_MANIFEST": "rel-deps/deps-manifest.json"},
        cwd=caller,
        data_dir=data_dir,
        exec_fn=lambda py, argv, env: captured.append(env) or 0,
    )
    assert rc == 0
    assert captured[-1]["SLT_STRIIM_DEPS_MANIFEST"] == str(manifest.resolve())
    assert "SLT_STRIIM_PACKAGES_URL" not in captured[-1]

    # SLT_STRIIM_PACKAGES_URL in shell -> launcher never downloads eagerly and never leaks the URL
    # to the child; lazy materialization at the live boundary fetches and produces an absolute manifest.
    from striim_test_launcher import striim_source

    debs = {name: f"deb:{name}".encode("utf-8") for name in REQUIRED_DEBS}
    with _LocalAssetServer({**debs, **drivers}) as srv:
        rc = cli.launch(
            ["run", "--targets", str(proj)],
            env={"XDG_DATA_HOME": str(xdg), "SLT_STRIIM_PACKAGES_URL": srv.base_url},
            cwd=caller,
            data_dir=data_dir,
            exec_fn=lambda py, argv, env: captured.append(env) or 0,
            driver_urls={n: f"{srv.base_url}/{n}" for n in drivers},
        )
        assert rc == 0
        assert srv.requests == [], "launcher must not download before real live boundary"
        got_env = captured[-1]
        assert "SLT_STRIIM_PACKAGES_URL" not in got_env
        assert srv.base_url not in json.dumps(got_env)
        binding = Path(got_env["_STRIIM_TEST_SOURCE_BINDING"])
        got_manifest, got_sha = striim_source.materialize_from_binding(binding)
        assert set(srv.requests) == set(REQUIRED_DEBS) | set(REQUIRED_THIRD_PARTY)
    assert got_manifest.is_absolute() and got_manifest.is_file()
    assert got_sha == _sha256(got_manifest.read_bytes())


# --- 4. Missing source -> exit 2 on every live surface; list/dry-run/doctor never download --

@pytest.mark.git_checkout
@pytest.mark.parametrize(
    "argv",
    [
        ["run", "--targets", "{manifest}"],
        ["run", "--tier", "live", "--targets", "{manifest}"],
        ["preflight", "--targets", "{manifest}", "--tests", "orders-cdc"],
        ["service", "live", "start", "striim", "--targets", "{manifest}"],
        ["service", "live", "start", "all", "--targets", "{manifest}"],
    ],
)
def test_missing_striim_source_exits_2_on_every_live_surface(p2_cli, tmp_path, argv):
    proj = tmp_path / "proj"
    shutil.copytree(REPO / "templates" / "consumer-repo", proj)
    (proj / ".env").write_text("SLT_INFRA_OWNERSHIP=shared\nSLT_KEEP_SERVICES=1\n", encoding="utf-8")
    manifest = proj / "gold-targets.yaml"
    rendered = [a.format(manifest=str(manifest)) for a in argv]
    r = subprocess.run(
        [str(p2_cli), *rendered],
        cwd=tmp_path,
        env=_clean_sub_env(
            {"XDG_DATA_HOME": str(tmp_path / "xdg"), "SLT_LOCK_DIR": str(tmp_path / "locks")}
        ),
        capture_output=True,
        text=True,
        timeout=60,
    )
    assert r.returncode == 2, f"argv={rendered}\nstdout:\n{r.stdout}\nstderr:\n{r.stderr}"
    combined = r.stdout + "\n" + r.stderr
    assert "STRIIM_URL" in combined
    assert "SLT_STRIIM_DEPS_MANIFEST" in combined
    assert "SLT_STRIIM_PACKAGES_URL" in combined


def test_list_dry_run_and_doctor_never_download_and_integration_runs_without_striim(tmp_path):
    files, _ = _phase2_framework_files()
    data_dir = _make_bundle(tmp_path / "data", files)
    proj_dir = tmp_path / "dual-proj"
    (proj_dir / "tests" / "live").mkdir(parents=True)
    (proj_dir / "tests" / "integration").mkdir(parents=True)
    manifest = proj_dir / "gold-targets.yaml"
    manifest.write_text(
        "schemaVersion: 1\n"
        "targets: []\n"
        "suites:\n"
        "  live: tests/live\n"
        "  integration: tests/integration\n"
        "stateDir: .state\n",
        encoding="utf-8",
    )
    xdg = tmp_path / "xdg"

    with _LocalAssetServer({}) as srv:
        for argv in (
            ["list", "--targets", str(manifest)],
            ["run", "--dry-run", "--targets", str(manifest)],
            ["doctor", "--targets", str(manifest)],
        ):
            seen = []
            rc = cli.launch(
                argv,
                env={"XDG_DATA_HOME": str(xdg), "SLT_STRIIM_PACKAGES_URL": srv.base_url},
                cwd=tmp_path,
                data_dir=data_dir,
                exec_fn=lambda py, a, e: seen.append(e) or 0,
            )
            assert rc == 0, argv
            assert "SLT_STRIIM_PACKAGES_URL" not in seen[0], argv
        assert srv.requests == [], f"unexpected downloads: {srv.requests}"

    # Integration-only run works with NO Striim source at all.
    seen_int = []
    rc = cli.launch(
        ["run", "--tier", "integration", "--targets", str(manifest)],
        env={"XDG_DATA_HOME": str(xdg)},
        cwd=tmp_path,
        data_dir=data_dir,
        exec_fn=lambda py, a, e: seen_int.append(a) or 0,
    )
    assert rc == 0
    assert seen_int


@pytest.mark.git_checkout
def test_installed_cli_doctor_missing_source_exits_2_and_relative_manifest_survives_tier_cwd(
    p2_cli, tmp_path
):
    """End-to-end through the real installed console script:
    1. doctor live checks with NO Striim source exit 2 naming what to set (even with Docker down).
    2. doctor with SLT_STRIIM_PACKAGES_URL makes zero HTTP requests and reports [ ok ] installers.
    3. Relative SLT_STRIIM_DEPS_MANIFEST survives dispatch's tier cwd change to .state/runs/<epoch>/live.
    4. Licence keys placed in project .env are ignored by doctor / never treated as set.
    """
    proj = tmp_path / "proj"
    shutil.copytree(REPO / "templates" / "consumer-repo", proj)
    # Give valid ownership in .env so ONLY missing Striim source triggers exit 2!
    (proj / ".env").write_text(
        "SLT_INFRA_OWNERSHIP=shared\n"
        "SLT_KEEP_SERVICES=1\n"
        "PRODUCT_KEY=should-be-ignored-in-dotenv\n"
        "LICENCE_KEY=should-be-ignored-in-dotenv\n",
        encoding="utf-8",
    )
    xdg = tmp_path / "xdg"
    locks = tmp_path / "locks"
    base_env = _clean_sub_env({"XDG_DATA_HOME": str(xdg), "SLT_LOCK_DIR": str(locks)})

    # 1. Missing source in doctor -> exit 2 (NOT exit 3!) naming what to set.
    r_missing = subprocess.run(
        [str(p2_cli), "doctor", "--targets", "gold-targets.yaml"],
        cwd=proj,
        env=base_env,
        capture_output=True,
        text=True,
        timeout=60,
    )
    assert r_missing.returncode == 2, f"stdout:\n{r_missing.stdout}\nstderr:\n{r_missing.stderr}"
    assert "[FAIL] installers:" in r_missing.stdout
    assert "STRIIM_URL" in r_missing.stdout
    assert "SLT_STRIIM_DEPS_MANIFEST" in r_missing.stdout
    assert "SLT_STRIIM_PACKAGES_URL" in r_missing.stdout

    # 2. doctor with SLT_STRIIM_PACKAGES_URL -> ZERO HTTP requests and [ ok ] installers.
    with _LocalAssetServer({}) as srv:
        r_pkg_doc = subprocess.run(
            [str(p2_cli), "doctor", "--targets", "gold-targets.yaml"],
            cwd=proj,
            env={**base_env, "SLT_STRIIM_PACKAGES_URL": srv.base_url},
            capture_output=True,
            text=True,
            timeout=60,
        )
        assert srv.requests == []
    assert "[ ok ] env:" in r_pkg_doc.stdout, r_pkg_doc.stdout
    assert "[ ok ] installers:" in r_pkg_doc.stdout, r_pkg_doc.stdout
    assert "SLT_STRIIM_PACKAGES_URL" not in r_pkg_doc.stderr
    assert srv.base_url not in r_pkg_doc.stdout
    assert srv.base_url not in r_pkg_doc.stderr

    # 3. Relative SLT_STRIIM_DEPS_MANIFEST survives tier cwd change in a real pytest collection child,
    #    and licence keys placed in project .env never enter the tier environment or enrich_license_env.
    rel_manifest = _make_manifest_inputs(tmp_path / "caller-sub" / "rel-m")
    probe_dir = proj / "tests" / "live"
    conftest = probe_dir / "conftest.py"
    probe_out = tmp_path / "tier-cwd-probe.json"
    conftest.write_text(
        "import json, os\n"
        "from pathlib import Path\n"
        "from livetest import striim_provision as sp\n"
        "def pytest_sessionstart(session):\n"
        "    enriched, sources = sp.enrich_license_env(os.environ)\n"
        f"    Path({str(probe_out)!r}).write_text(json.dumps({{\n"
        "        'cwd': os.getcwd(),\n"
        "        'manifest': os.environ.get('SLT_STRIIM_DEPS_MANIFEST'),\n"
        "        'in_checkout': sp._in_checkout(),\n"
        "        'candidate_mode': sp.candidate_mode(),\n"
        "        'manifest_exists': Path(os.environ['SLT_STRIIM_DEPS_MANIFEST']).is_file(),\n"
        "        'product_key_env': os.environ.get('PRODUCT_KEY'),\n"
        "        'licence_key_env': os.environ.get('LICENCE_KEY'),\n"
        "        'licence_sources': sources,\n"
        "    }))\n",
        encoding="utf-8",
    )
    r_list = subprocess.run(
        [str(p2_cli), "list", "--targets", str(proj / "gold-targets.yaml")],
        cwd=tmp_path / "caller-sub",
        env={**base_env, "SLT_STRIIM_DEPS_MANIFEST": "rel-m/deps-manifest.json"},
        capture_output=True,
        text=True,
        timeout=60,
    )
    assert r_list.returncode == 0, f"stdout:\n{r_list.stdout}\nstderr:\n{r_list.stderr}"
    info = json.loads(probe_out.read_text(encoding="utf-8"))
    assert Path(info["cwd"]).resolve() != (tmp_path / "caller-sub").resolve()
    assert info["manifest"] == str(rel_manifest.resolve())
    assert info["manifest_exists"] is True
    assert info["in_checkout"] is False
    assert info["candidate_mode"] is True
    assert info["product_key_env"] is None
    assert info["licence_key_env"] is None
    assert info["licence_sources"]["PRODUCT_KEY"] == "unset"
    assert info["licence_sources"]["LICENCE_KEY"] == "unset"


# --- 5. Revalidate generated outputs before reuse, or rebuild them --------------------------

def test_revalidate_staged_drivers_keeps_valid_and_invalidates_corrupt(tmp_path):
    files, drivers = _phase2_framework_files()
    data_dir = _make_bundle(tmp_path / "data", files)
    bundle = inventory.load_bundle(data_dir)
    work_dir = tmp_path / "work" / "proj"
    inventory.extract_working_copy(bundle, work_dir)

    deps = work_dir / "scripts/live/services/striim/images/striim/deps"
    files_dir = work_dir / "scripts/live/services/striim/images/striim/files"
    vertica = deps / "vertica-jdbc-25.3.0-0.jar"
    mysql = deps / "mysql-connector-java-8.0.30.zip"
    vertica.write_bytes(drivers["vertica-jdbc-25.3.0-0.jar"])
    mysql.write_bytes(drivers["mysql-connector-java-8.0.30.zip"])
    (files_dir / "slt-installer-identity.json").write_text("{}\n", encoding="utf-8")
    (files_dir / "slt-optional-jars.json").write_text("{}\n", encoding="utf-8")

    # Matching drivers are kept untouched.
    inventory.verify_working_copy(work_dir, bundle, allow_generated=True)
    invalidated = inventory.revalidate_generated_outputs(work_dir, bundle)
    assert invalidated == []
    assert vertica.is_file() and mysql.is_file()

    # Corrupt vertica driver -> removed and stale build identities cleared; valid mysql kept.
    vertica.write_bytes(b"corrupted-vertica-jar")
    inventory.verify_working_copy(work_dir, bundle, allow_generated=True)
    invalidated = inventory.revalidate_generated_outputs(work_dir, bundle)
    assert any("vertica-jdbc-25.3.0-0.jar" in item for item in invalidated)
    assert not vertica.exists()
    assert mysql.is_file()
    assert not (files_dir / "slt-installer-identity.json").exists()
    assert not (files_dir / "slt-optional-jars.json").exists()


def test_harness_jar_hash_bound_to_source_digest_and_stale_jar_selection_case(tmp_path, monkeypatch):
    """Covers both harness._is_stale/_build_harness_jar and launcher revalidation:
    - Real build writes jarSha256 + sourcesSha256 -> second launch reuses it without rebuild.
    - Tampering jar bytes (fresh mtime) -> stale + invalidated on next launch.
    - Editing a source with an old mtime -> stale + invalidated.
    - Round 2 stale-jar selection case: sole inert `inttest-harness-stale.jar` with fresh mtime
      and matching legacy or forged `.sources` -> refused by harness._is_stale AND removed by
      launcher revalidation so the real candidate selector never picks it!
    """
    from inttest import harness
    from livetest import dockercmd

    files, _ = _phase2_framework_files()
    data_dir = _make_bundle(tmp_path / "data", files)
    bundle = inventory.load_bundle(data_dir)
    work_dir = tmp_path / "rel" / "work" / "proj"
    inventory.extract_working_copy(bundle, work_dir)

    java_dir = work_dir / "scripts/integration/java"
    tdir = java_dir / "target"
    monkeypatch.setattr(harness, "_JAVA_DIR", java_dir)
    monkeypatch.setattr(harness, "_JAVA_SRC", java_dir / "src")
    monkeypatch.setattr(harness, "_JAVA_POM", java_dir / "pom.xml")

    builds = []

    def fake_mvn(argv, **kwargs):
        builds.append(list(argv))
        if tdir.exists():
            shutil.rmtree(tdir)
        tdir.mkdir(parents=True)
        (tdir / "inttest-harness.jar").write_bytes(b"real-built-harness-jar-v1")
        (tdir / "original-inttest-harness.jar").write_bytes(b"original-backup")
        return types.SimpleNamespace(returncode=0, stdout="", stderr="")

    monkeypatch.setattr(dockercmd, "run", fake_mvn)

    # 1. Real build creates jar + structured .sources with jarSha256 and sourcesSha256.
    built = harness.ensure_harness_jar()
    assert built == tdir / "inttest-harness.jar"
    assert len(builds) == 1
    assert harness._is_stale(built) is False
    rec = json.loads(harness._source_record(built).read_text(encoding="utf-8"))
    assert rec["schemaVersion"] == 1
    assert rec["jarName"] == "inttest-harness.jar"
    assert rec["jarSha256"] == _sha256(b"real-built-harness-jar-v1")

    # Second launch revalidates and KEEPS the valid built jar -> ensure_harness_jar reuses it!
    inventory.verify_working_copy(work_dir, bundle, allow_generated=True)
    assert inventory.revalidate_generated_outputs(work_dir, bundle) == []
    assert harness.ensure_harness_jar() == built
    assert len(builds) == 1

    # 2. Tamper jar bytes while keeping mtime fresh -> _is_stale is True AND launcher invalidates.
    future = time.time() + 120
    built.write_bytes(b"tampered-jar-bytes")
    os.utime(built, (future, future))
    assert harness._is_stale(built) is True
    invalidated = inventory.revalidate_generated_outputs(work_dir, bundle)
    assert invalidated and not tdir.exists()

    # Rebuild cleanly.
    built = harness.ensure_harness_jar()
    assert len(builds) == 2

    # 3. Round 2 stale-jar selection case: sole inert `inttest-harness-stale.jar`, fresh mtime,
    #    matching legacy plain-text `.sources` -> candidate selector picks it, _is_stale MUST say
    #    True, AND launcher revalidation MUST remove target/ so candidate selector returns [].
    shutil.rmtree(tdir)
    tdir.mkdir(parents=True)
    stale_jar = tdir / "inttest-harness-stale.jar"
    stale_jar.write_bytes(b"inert-stale-jar")
    os.utime(stale_jar, (future, future))
    (tdir / "inttest-harness-stale.jar.sources").write_text(
        "\n".join(harness._source_names(harness._sources())) + "\n", encoding="utf-8"
    )
    assert harness._candidate_jars() == [stale_jar]
    assert harness._is_stale(stale_jar) is True
    invalidated = inventory.revalidate_generated_outputs(work_dir, bundle)
    assert invalidated and not tdir.exists()
    assert harness._candidate_jars() == []

    # Even with a forged schemaVersion=1 .sources matching inttest-harness-stale.jar's own bytes
    # and current sourcesSha256, pom.xml pins finalName=inttest-harness.jar -> still refused!
    tdir.mkdir(parents=True)
    stale_jar.write_bytes(b"inert-stale-jar")
    os.utime(stale_jar, (future, future))
    (tdir / "inttest-harness-stale.jar.sources").write_text(
        json.dumps(
            {
                "jarName": "inttest-harness-stale.jar",
                "jarSha256": _sha256(b"inert-stale-jar"),
                "schemaVersion": 1,
                "sources": harness._source_names(harness._sources()),
                "sourcesSha256": harness._source_digest(harness._sources()),
            }
        )
        + "\n",
        encoding="utf-8",
    )
    assert harness._is_stale(stale_jar) is True
    invalidated = inventory.revalidate_generated_outputs(work_dir, bundle)
    assert invalidated and not tdir.exists()


def test_second_launch_revalidates_before_child_runs_on_stale_jar(tmp_path):
    """End-to-end through cli.launch(): planting inttest-harness-stale.jar in an existing working
    copy is cleaned up by revalidation before the child process runs."""
    files, _ = _phase2_framework_files()
    data_dir = _make_bundle(tmp_path / "data", files)
    proj = _make_project(tmp_path / "proj")
    xdg = tmp_path / "xdg"
    homes = []

    rc = cli.launch(
        ["list", "--targets", str(proj)],
        env={"XDG_DATA_HOME": str(xdg)},
        cwd=tmp_path,
        data_dir=data_dir,
        exec_fn=lambda py, argv, env: homes.append(Path(env["SLT_FRAMEWORK_HOME"])) or 0,
    )
    assert rc == 0
    work_dir = homes[0]
    tdir = work_dir / "scripts/integration/java/target"
    tdir.mkdir(parents=True)
    (tdir / "inttest-harness-stale.jar").write_bytes(b"inert")
    (tdir / "inttest-harness-stale.jar.sources").write_text("pom.xml\n", encoding="utf-8")

    # Second launch must remove target/ before child runs.
    seen_target_in_child = []
    rc2 = cli.launch(
        ["list", "--targets", str(proj)],
        env={"XDG_DATA_HOME": str(xdg)},
        cwd=tmp_path,
        data_dir=data_dir,
        exec_fn=lambda py, argv, env: seen_target_in_child.append(tdir.exists()) or 0,
    )
    assert rc2 == 0
    assert seen_target_in_child == [False]


def test_harness_extra_jars_checks_deps_sha256_in_release_tree_only(tmp_path, monkeypatch):
    """In a release-stamped working copy, harness._extra_jars() excludes drivers whose SHA-256
    does not match deps.sha256; in a clone (no release stamp), clone behaviour is unchanged."""
    from inttest import harness

    files, drivers = _phase2_framework_files()
    data_dir = _make_bundle(tmp_path / "data", files)
    bundle = inventory.load_bundle(data_dir)
    work_dir = tmp_path / "rel" / "work" / "proj"
    inventory.extract_working_copy(bundle, work_dir)

    fake_harness = work_dir / "scripts/integration/inttest/harness.py"
    fake_harness.parent.mkdir(parents=True, exist_ok=True)
    fake_harness.write_text("# copy\n", encoding="utf-8")
    monkeypatch.setattr(harness, "__file__", str(fake_harness))
    monkeypatch.delenv("INT_EXTRA_CLASSPATH", raising=False)
    monkeypatch.setenv("SLT_TERADATA_JDBC", "1")

    deps = work_dir / "scripts/live/services/striim/images/striim/deps"
    vertica = deps / "vertica-jdbc-25.3.0-0.jar"
    tera = deps / TERADATA_JAR
    vertica.write_bytes(drivers["vertica-jdbc-25.3.0-0.jar"])
    tera.write_bytes(b"corrupted-teradata-jar")

    got = harness._extra_jars()
    assert str(vertica) in got
    assert str(tera) not in got

    # Valid Teradata jar is included when opted in, excluded when opted out.
    tera.write_bytes(drivers[TERADATA_JAR])
    assert str(tera) in harness._extra_jars()
    monkeypatch.setenv("SLT_TERADATA_JDBC", "0")
    assert str(tera) not in harness._extra_jars()

    # Remove release stamp -> clone mode restores unmodified glob behaviour.
    tera.write_bytes(b"corrupted-teradata-jar")
    (work_dir / PROVENANCE_REL).unlink()
    got_clone = harness._extra_jars()
    assert str(vertica) in got_clone and str(tera) in got_clone


def test_harness_clone_layout_preserves_5737620_text_record_and_staleness_rules(tmp_path, monkeypatch):
    """In a clone layout (no release stamp), harness._is_stale() and _build_harness_jar()
    behave identically to 5737620: plain-text source list record, mtime/name rules only,
    and no jar-name, digest, or symlink checks."""
    from inttest import harness
    from livetest import dockercmd

    clone_root = tmp_path / "clone"
    java_dir = clone_root / "scripts" / "integration" / "java"
    src_a = java_dir / "src" / "main" / "java" / "A.java"
    src_b = java_dir / "src" / "main" / "java" / "B.java"
    pom = java_dir / "pom.xml"
    src_a.parent.mkdir(parents=True)
    pom.write_bytes((REPO / "scripts/integration/java/pom.xml").read_bytes())
    src_a.write_text("class A {}\n", encoding="utf-8")
    src_b.write_text("class B {}\n", encoding="utf-8")
    for p in (pom, src_a, src_b):
        os.utime(p, (1000, 1000))

    monkeypatch.setattr(harness, "_JAVA_DIR", java_dir)
    monkeypatch.setattr(harness, "_JAVA_SRC", java_dir / "src")
    monkeypatch.setattr(harness, "_JAVA_POM", pom)

    # 1. Existing 5737620 text record -> fresh=False (no digest/jar-name check in clone mode).
    tdir = java_dir / "target"
    tdir.mkdir(parents=True)
    jar = tdir / "inttest-harness.jar"
    jar.write_bytes(b"pre-existing-clone-jar")
    os.utime(jar, (2000, 2000))
    expected_text = "\n".join(harness._source_names(harness._sources())) + "\n"
    harness._source_record(jar).write_text(expected_text, encoding="utf-8")
    assert harness._is_stale(jar) is False

    # Same 5737620 rules: editing content behind an older mtime does NOT trigger digest staleness
    # in a clone, while a newer source mtime DOES.
    src_a.write_text("class A { int x; }\n", encoding="utf-8")
    os.utime(src_a, (1000, 1000))
    assert harness._is_stale(jar) is False
    os.utime(src_a, (3000, 3000))
    assert harness._is_stale(jar) is True
    os.utime(src_a, (1000, 1000))
    assert harness._is_stale(jar) is False

    # Deleted source -> stale (True).
    src_b.unlink()
    assert harness._is_stale(jar) is True

    # 2. _build_harness_jar() in a clone writes the exact 5737620 plain-text format (not JSON).
    def fake_mvn(argv, **kwargs):
        if tdir.exists():
            shutil.rmtree(tdir)
        tdir.mkdir(parents=True)
        (tdir / "inttest-harness.jar").write_bytes(b"rebuilt-clone-jar")
        os.utime(tdir / "inttest-harness.jar", (2000, 2000))
        return types.SimpleNamespace(returncode=0, stdout="", stderr="")

    monkeypatch.setattr(dockercmd, "run", fake_mvn)
    built = harness._build_harness_jar()
    assert built == jar
    raw_record = harness._source_record(built).read_text(encoding="utf-8")
    assert raw_record == "\n".join(harness._source_names(harness._sources())) + "\n"
    assert not raw_record.lstrip().startswith("{")
    assert harness._is_stale(built) is False


def test_harness_release_stamped_layout_writes_json_record_and_checks_digests(tmp_path, monkeypatch):
    """Matching release-stamped layout test: plain-text 5737620 record is stale, _build_harness_jar()
    writes the schemaVersion=1 JSON record with jarSha256 and sourcesSha256, and both jar tampering
    and old-mtime source edits are detected as stale."""
    from inttest import harness
    from livetest import dockercmd

    files, _ = _phase2_framework_files()
    data_dir = _make_bundle(tmp_path / "data", files)
    bundle = inventory.load_bundle(data_dir)
    wc_root = tmp_path / "rel" / "work" / "proj"
    inventory.extract_working_copy(bundle, wc_root)
    java_dir = wc_root / "scripts" / "integration" / "java"
    src_a = java_dir / "src" / "main" / "java" / "A.java"
    pom = java_dir / "pom.xml"
    monkeypatch.setattr(harness, "_JAVA_DIR", java_dir)
    monkeypatch.setattr(harness, "_JAVA_SRC", java_dir / "src")
    monkeypatch.setattr(harness, "_JAVA_POM", pom)
    for p in harness._sources():
        os.utime(p, (1000, 1000))

    # Legacy 5737620 plain-text record is treated as stale in a release-stamped working copy.
    tdir = java_dir / "target"
    tdir.mkdir(parents=True)
    jar = tdir / "inttest-harness.jar"
    jar.write_bytes(b"legacy-jar")
    os.utime(jar, (2000, 2000))
    harness._source_record(jar).write_text(
        "\n".join(harness._source_names(harness._sources())) + "\n", encoding="utf-8"
    )
    assert harness._is_stale(jar) is True

    # _build_harness_jar() writes the JSON record bound to jarSha256 and sourcesSha256.
    def fake_mvn(argv, **kwargs):
        if tdir.exists():
            shutil.rmtree(tdir)
        tdir.mkdir(parents=True)
        (tdir / "inttest-harness.jar").write_bytes(b"release-built-jar")
        os.utime(tdir / "inttest-harness.jar", (2000, 2000))
        return types.SimpleNamespace(returncode=0, stdout="", stderr="")

    monkeypatch.setattr(dockercmd, "run", fake_mvn)
    built = harness._build_harness_jar()
    rec = json.loads(harness._source_record(built).read_text(encoding="utf-8"))
    assert rec["schemaVersion"] == 1
    assert rec["jarName"] == "inttest-harness.jar"
    assert rec["jarSha256"] == _sha256(b"release-built-jar")
    assert rec["sourcesSha256"] == harness._source_digest(harness._sources())
    assert harness._is_stale(built) is False

    # Old-mtime source content edit is detected as stale via sourcesSha256.
    src_a.write_text("class A { int changed; }\n", encoding="utf-8")
    os.utime(src_a, (1000, 1000))
    assert harness._is_stale(built) is True


@pytest.mark.git_checkout
def test_missing_source_on_live_test_id_service_start_and_dual_suite_case_selection(p2_cli, tmp_path):
    """service live start <live-test-id> and dual-suite `run --case <live-id>` require Striim
    (exit 2 when missing), while `run --case <int-id>` runs the integration case without Striim."""
    proj_dir = tmp_path / "dual"
    shutil.copytree(REPO / "templates" / "consumer-repo", proj_dir)
    (proj_dir / ".env").write_text("SLT_INFRA_OWNERSHIP=shared\nSLT_KEEP_SERVICES=1\n", encoding="utf-8")
    (proj_dir / "tests/integration/my-int").mkdir(parents=True)
    (proj_dir / "tests/integration/my-int/test_int.py").write_text(
        "def test_pure_python_integration():\n    assert 1 + 1 == 2\n", encoding="utf-8"
    )
    manifest = proj_dir / "gold-targets.yaml"
    manifest.write_text(
        "schemaVersion: 1\n"
        "targets: []\n"
        "suites:\n"
        "  live: tests/live\n"
        "  integration: tests/integration\n"
        "stateDir: .state\n",
        encoding="utf-8",
    )
    env = _clean_sub_env(
        {"XDG_DATA_HOME": str(tmp_path / "xdg"), "SLT_LOCK_DIR": str(tmp_path / "locks")}
    )

    for argv in (
        ["service", "live", "start", "orders-cdc", "--targets", str(manifest)],
        ["run", "--case", "orders-cdc", "--targets", str(manifest)],
    ):
        r = subprocess.run(
            [str(p2_cli), *argv],
            cwd=tmp_path,
            env=env,
            capture_output=True,
            text=True,
            timeout=60,
        )
        assert r.returncode == 2, f"argv={argv}\nstdout:\n{r.stdout}\nstderr:\n{r.stderr}"
        assert "STRIIM_URL" in (r.stdout + r.stderr)

    # Integration-only --case runs cleanly with NO Striim source at all.
    r_int = subprocess.run(
        [str(p2_cli), "run", "--case", "test_pure_python_integration", "--targets", str(manifest)],
        cwd=tmp_path,
        env=env,
        capture_output=True,
        text=True,
        timeout=60,
    )
    assert r_int.returncode == 0, f"stdout:\n{r_int.stdout}\nstderr:\n{r_int.stderr}"


def test_both_manifest_and_packages_url_set_in_docker_mode_exits_2(tmp_path):
    files, _ = _phase2_framework_files()
    data_dir = _make_bundle(tmp_path / "data", files)
    proj = _make_project(tmp_path / "proj")
    m = _make_manifest_inputs(tmp_path / "m")
    with pytest.raises(errors.LauncherError, match="not both") as exc:
        cli.launch(
            ["list", "--targets", str(proj)],
            env={
                "XDG_DATA_HOME": str(tmp_path / "xdg"),
                "SLT_STRIIM_DEPS_MANIFEST": str(m),
                "SLT_STRIIM_PACKAGES_URL": "http://127.0.0.1:9999/striim",
            },
            cwd=tmp_path,
            data_dir=data_dir,
            exec_fn=lambda *a: 0,
        )
    assert exc.value.code == 2


def test_packages_url_uses_striim_home_detected_version(tmp_path):
    from striim_test_launcher import striim_source

    files, drivers = _phase2_framework_files()
    data_dir = _make_bundle(tmp_path / "data", files)
    bundle = inventory.load_bundle(data_dir)
    fake_home = tmp_path / "striim-5.4.3"
    (fake_home / "lib").mkdir(parents=True)
    (fake_home / "lib" / "Platform-5.4.3.jar").write_bytes(b"jar")

    custom_ver = striim_source.resolve_striim_version({"STRIIM_HOME": str(fake_home)})
    assert custom_ver == "5.4.3"
    debs_543 = {
        f"striim-{part}-5.4.3-Linux.deb": f"deb-543:{part}".encode("utf-8")
        for part in ("dbms", "node", "agent", "samples")
    }
    with _LocalAssetServer({**debs_543, **drivers}) as srv:
        manifest = striim_source.ensure_packages_manifest(
            srv.base_url,
            custom_ver,
            {"XDG_DATA_HOME": str(tmp_path / "xdg"), "STRIIM_HOME": str(fake_home)},
            bundle,
            driver_urls={n: f"{srv.base_url}/{n}" for n in drivers},
        )
    doc = json.loads(manifest.read_text(encoding="utf-8"))
    for name, raw in debs_543.items():
        assert doc["sha256"][name] == _sha256(raw)


def test_third_party_urls_match_download_dependencies_sh():
    """Guard against divergence between launcher THIRD_PARTY_URLS and download-dependencies.sh."""
    from striim_test_launcher import striim_source

    sh_text = (REPO / "scripts/live/services/striim/download-dependencies.sh").read_text(encoding="utf-8")
    for name, url in striim_source.THIRD_PARTY_URLS.items():
        assert name in sh_text, f"{name} missing from download-dependencies.sh"
        if "instantclient" not in name:
            assert url in sh_text, f"URL for {name} diverged from download-dependencies.sh"


@pytest.mark.git_checkout
def test_installed_cli_native_unreachable_url_fails_case_without_provisioning(p2_cli, tmp_path):
    """End-to-end through the real installed CLI: STRIIM_URL at an unreachable closed port
    sets SLT_STRIIM_NATIVE_ONLY=1 and fails the live case without ever reaching provisioning."""
    proj = tmp_path / "proj-native"
    shutil.copytree(REPO / "templates" / "consumer-repo", proj)
    closed_port = _unused_local_port()
    (proj / ".env").write_text(
        "SLT_INFRA_OWNERSHIP=shared\n"
        "SLT_KEEP_SERVICES=1\n"
        f"STRIIM_URL=http://127.0.0.1:{closed_port}\n",
        encoding="utf-8",
    )
    # Shorten _probe_retry sleep in the test project's conftest so the run finishes quickly
    # and assert _provision / ensure_deps is never called.
    provision_called = tmp_path / "provision-called.txt"
    (proj / "tests" / "live" / "conftest.py").write_text(
        "import os, time\n"
        "from pathlib import Path\n"
        "from livetest import striim_provision as sp\n"
        "def pytest_sessionstart(session):\n"
        "    assert os.environ.get('SLT_STRIIM_NATIVE_ONLY') == '1'\n"
        f"    sp.ensure_deps = lambda *a, **k: Path({str(provision_called)!r}).write_text('YES')\n"
        f"    sp.ensure_image = lambda *a, **k: Path({str(provision_called)!r}).write_text('YES')\n"
        "    time.sleep = lambda _s: None\n",
        encoding="utf-8",
    )
    xdg = tmp_path / "xdg"
    locks = tmp_path / "locks"
    r = subprocess.run(
        [str(p2_cli), "run", "--tier", "live", "--targets", "gold-targets.yaml"],
        cwd=proj,
        env=_clean_sub_env({"XDG_DATA_HOME": str(xdg), "SLT_LOCK_DIR": str(locks)}),
        capture_output=True,
        text=True,
        timeout=60,
    )
    assert r.returncode == 1, f"stdout:\n{r.stdout}\nstderr:\n{r.stderr}"
    assert not provision_called.exists(), "native mode must never reach _provision"
    runs = sorted((proj / ".state" / "runs").iterdir())
    assert runs
    stdout_log = (runs[-1] / "live" / "stdout.log").read_text(encoding="utf-8")
    assert "SLT_STRIIM_NATIVE_ONLY=1" in stdout_log

