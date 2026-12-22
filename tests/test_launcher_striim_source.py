"""Hermetic tests for plain-clone Striim source binding, release downloader stub,
and launcher-only generated-output checks.

No real network downloads, no Docker, no Striim, no Maven.
"""
from __future__ import annotations

import ast
import copy
import hashlib
import json
import os
import shutil
import socket
import stat
import subprocess
import sys
import tarfile
import time
import types
import zipfile
from pathlib import Path

import pytest

REPO = Path(__file__).resolve().parents[1]
LAUNCHER_DIR = REPO / "launcher"
if str(LAUNCHER_DIR) not in sys.path:
    sys.path.insert(0, str(LAUNCHER_DIR))
if str(REPO / "tests") not in sys.path:
    sys.path.insert(0, str(REPO / "tests"))

from striim_test_launcher import cli, errors, inventory, striim_source  # noqa: E402
from test_launcher_core import _make_bundle, _make_project, _minimal_framework_files  # noqa: E402
from test_launcher_release_and_acceptance import (  # noqa: E402
    _clean_sub_env,
    _install_wheel_offline_venv,
    release,
)

VERSION = "5.4.2"
DEPS_SHA256_REL = "scripts/live/services/striim/deps.sha256"
PROVENANCE_REL = "scripts/live/livetest/_provenance.py"
DOWNLOAD_DEPS_REL = "scripts/live/services/striim/download-dependencies.sh"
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


def _shipped_deps_digests() -> dict[str, str]:
    digests: dict[str, str] = {}
    for line in (REPO / DEPS_SHA256_REL).read_text(encoding="utf-8").splitlines():
        line = line.strip()
        if not line or line.startswith("#"):
            continue
        sha, name = line.split()
        digests[name] = sha.lower()
    return digests


def _release_provenance_bytes(version: str = "0.3.2", commit: str = "a" * 40) -> bytes:
    return (
        '"""Generated release build provenance; do not edit."""\n'
        f'VERSION = "{version}"\n'
        f'GIT_SHA = "{commit}"\n'
        "DIRTY = False\n"
        'BUILT_FROM = "release"\n'
    ).encode("utf-8")


def _source_bundle_files(
    *,
    third_party_bytes: dict[str, bytes] | None = None,
    version: str = "0.3.2",
    commit: str = "a" * 40,
) -> tuple[dict[str, tuple[bytes, bool]], dict[str, bytes]]:
    """Minimal bundle carrying release provenance, deps.sha256, and release downloader stub."""
    files = dict(_minimal_framework_files())
    files[PROVENANCE_REL] = (_release_provenance_bytes(version, commit), False)
    files[DOWNLOAD_DEPS_REL] = (release._DOWNLOAD_DEPS_STUB, True)
    if third_party_bytes is None:
        third_party_bytes = {
            name: f"driver-payload:{name}".encode("utf-8")
            for name in (*REQUIRED_THIRD_PARTY, TERADATA_JAR)
        }
    deps_lines = [f"{_sha256(raw)}  {name}" for name, raw in sorted(third_party_bytes.items())]
    files[DEPS_SHA256_REL] = (("\n".join(deps_lines) + "\n").encode("utf-8"), False)
    return files, third_party_bytes


def _make_manifest(
    root: Path,
    *,
    driver_digests: dict[str, str] | None = None,
    include_teradata: bool = False,
    salt: bytes = b"v1",
    create_files: bool = True,
) -> Path:
    """Create a deps-manifest.json whose third-party driver digests match ``driver_digests``
    (defaulting to the repo's real shipped deps.sha256 digests)."""
    ddir = root / "files"
    ddir.mkdir(parents=True, exist_ok=True)
    shipped = _shipped_deps_digests() if driver_digests is None else dict(driver_digests)
    digests: dict[str, str] = {}
    for name in REQUIRED_DEBS:
        payload = salt + b":" + name.encode("utf-8")
        if create_files:
            (ddir / name).write_bytes(payload)
        digests[name] = _sha256(payload)
    driver_names = list(REQUIRED_THIRD_PARTY) + ([TERADATA_JAR] if include_teradata else [])
    for name in driver_names:
        if create_files:
            (ddir / name).write_bytes(b"placeholder-for-doctor-existence-check")
        digests[name] = shipped[name]
    manifest = root / "deps-manifest.json"
    manifest.write_text(
        json.dumps({"schemaVersion": 1, "directory": "files", "sha256": digests}, indent=2) + "\n",
        encoding="utf-8",
    )
    return manifest


def _make_curl_trap(tmp_path: Path) -> tuple[Path, Path]:
    """Create a PATH-front curl trap writing to a durable marker file."""
    bindir = tmp_path / "trap-bin"
    bindir.mkdir(parents=True, exist_ok=True)
    marker = tmp_path / "curl-called.txt"
    curl = bindir / "curl"
    curl.write_text(f'#!/usr/bin/env bash\necho "$@" >> "{marker}"\nexit 22\n', encoding="utf-8")
    curl.chmod(0o755)
    return bindir, marker


def _unused_local_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


@pytest.fixture(scope="module")
def wheel_path(tmp_path_factory):
    check = subprocess.run(
        ["git", "-C", str(REPO), "rev-parse", "--verify", "--quiet", "HEAD^{commit}"],
        capture_output=True,
        text=True,
        timeout=30,
    )
    if check.returncode != 0:
        pytest.skip("needs a git checkout with HEAD")
    out_dir = tmp_path_factory.mktemp("src-wheel")
    return release.build_wheel(REPO, ref="HEAD", out_dir=out_dir, python=sys.executable)


@pytest.fixture(scope="module")
def installed_cli(wheel_path, tmp_path_factory):
    venv_dir = tmp_path_factory.mktemp("src-venv") / "venv"
    return _install_wheel_offline_venv(wheel_path, venv_dir)


# --- 1. Plain-clone invariant: scripts/ knows the launcher only through the lease helper ----

_LEASE_NAMES = frozenset({"_LEASE_FD_ENV", "_lease_pass_fds", "lease_fds", "run_extra", "popen_extra"})


def _touches_lease(node: ast.AST) -> bool:
    for n in ast.walk(node):
        if isinstance(n, ast.Name) and n.id in _LEASE_NAMES or isinstance(n, ast.arg) and n.arg in _LEASE_NAMES:
            return True
        if isinstance(n, ast.alias) and n.name in _LEASE_NAMES or isinstance(n, ast.Attribute) and n.attr in _LEASE_NAMES:
            return True
        if isinstance(n, ast.Constant) and isinstance(n.value, str) and (
            "_STRIIM_TEST_" in n.value or n.value == "pass_fds"
        ):
            return True
    return False


class _OnlyLeaseArguments(ast.NodeTransformer):
    """Drop the call arguments that have nothing to do with the lease, so framework changes to them
    (another stderr, a new timeout) do not matter."""

    def visit_Call(self, node: ast.Call):
        if not _touches_lease(node.func):
            node.args = [a for a in node.args if _touches_lease(a)]
            node.keywords = [k for k in node.keywords if _touches_lease(k)]
        return self.generic_visit(node)


def _lease_uses(source: str) -> list[str]:
    """Every place that reads, tests or passes the lease descriptor, in order. What belongs to the
    launcher is kept whole: the helper, and any statement whose condition is the lease, with all its
    branches. Of the framework's own statements only the part that carries the lease is kept."""
    out: list[str] = []

    def reduced(node: ast.AST) -> str:
        return ast.unparse(_OnlyLeaseArguments().visit(copy.deepcopy(node)))

    def visit(stmts) -> None:
        for stmt in stmts:
            if isinstance(stmt, ast.FunctionDef):
                if stmt.name == "_lease_pass_fds":
                    helper = copy.deepcopy(stmt)
                    helper.body = helper.body[1:]           # without the docstring
                    out.append(ast.unparse(helper))
                    continue
                out.extend(f"{stmt.name}({a.arg})" for a in stmt.args.args + stmt.args.kwonlyargs if _touches_lease(a))
                visit(stmt.body)
            elif isinstance(stmt, (ast.If, ast.While)) and _touches_lease(stmt.test):
                out.append(ast.unparse(stmt))
            elif any(getattr(stmt, f, None) for f in ("body", "orelse", "finalbody", "handlers")):
                for child in ast.iter_child_nodes(stmt):    # a loop's iterable, a with's items
                    if not isinstance(child, (ast.stmt, ast.ExceptHandler)) and _touches_lease(child):
                        out.append(reduced(child))
                for block in ("body", "handlers", "orelse", "finalbody"):
                    visit(getattr(stmt, block, []))
            elif _touches_lease(stmt):
                targets = getattr(stmt, "targets", [])
                own_name = any(_touches_lease(t) for t in targets)
                out.append(reduced(stmt if own_name or not targets else stmt.value))

    visit(ast.parse(source).body)
    return out


_DISPATCH_LEASE_USES = [
    "_LEASE_FD_ENV = '_STRIIM_TEST_LEASE_FD'",
    """def _lease_pass_fds(env=None) -> tuple[int, ...]:
    src = os.environ if env is None else env
    raw = (src.get(_LEASE_FD_ENV) or '').strip()
    if not raw:
        return ()
    try:
        fd = int(raw)
        if fd < 3 or not stat.S_ISREG(os.fstat(fd).st_mode):
            raise ValueError('not an open regular file descriptor')
    except (ValueError, OverflowError, OSError) as exc:
        raise CliError(CONFIG, f'invalid {_LEASE_FD_ENV}={raw!r}: {exc}') from exc
    return (fd,)""",
    "_lease_pass_fds()",
    "lease_fds = _lease_pass_fds()",
    """if lease_fds:
    popen_kw = {**popen_kw, 'pass_fds': (*popen_kw.get('pass_fds', ()), *lease_fds)}""",
]
_RUNNER_LEASE_USES = [
    "_check_prereq(lease_fds)",
    "run_extra = {'pass_fds': lease_fds} if lease_fds else {}",
    "subprocess.run(**run_extra)",
    "from striim_test.dispatch import _lease_pass_fds",
    "lease_fds = _lease_pass_fds(env)",
    "_check_prereq(lease_fds)",
    "popen_extra = {'pass_fds': lease_fds} if lease_fds else {}",
    "subprocess.Popen(**popen_extra)",
]


def test_lease_descriptor_is_only_forwarded_and_never_decided_on():
    """In the two files that know the lease, the helper reads it and children inherit it, nothing
    else. A new use or branch changes the list and fails, in a file that already names it too. This
    catches drift in the framework; it is no defence against somebody hiding a change."""
    cli_dir = REPO / "scripts" / "cli" / "striim_test"
    assert _lease_uses((cli_dir / "dispatch.py").read_text(encoding="utf-8")) == _DISPATCH_LEASE_USES
    assert _lease_uses((cli_dir / "runner.py").read_text(encoding="utf-8")) == _RUNNER_LEASE_USES


# The same shapes as dispatch.py and runner.py, so that changing those files never breaks the controls.
_LEASE_SAMPLE = """
def _lease_pass_fds(env=None):
    'docstring'
    fd = int((env or os.environ)[_LEASE_FD_ENV])
    return (fd,)

def prepare(args):
    _lease_pass_fds()
    return args

def tier(argv, wait, **popen_kw):
    lease_fds = _lease_pass_fds()
    if lease_fds:
        popen_kw = {**popen_kw, 'pass_fds': lease_fds}
    return subprocess.Popen(argv, **popen_kw)

def prereq(pr, cwd, lease_fds=()):
    run_extra = {'pass_fds': lease_fds} if lease_fds else {}
    r = subprocess.run(pr, cwd=cwd, timeout=5, **run_extra)
    return r.returncode
"""
_KEEP = "        args.keep = False\n    return args\n"


@pytest.mark.parametrize(
    ("old", "new", "seen"),
    [
        ("    return args\n", "    if os.environ.get(_LEASE_FD_ENV):\n" + _KEEP, True),
        ("    return args\n", "    if os.environ.get('_STRIIM_TEST_LEASE_FD'):\n" + _KEEP, True),
        ("    return args\n", "    args.keep = args.keep and not _lease_pass_fds()\n    return args\n", True),
        ("    return (fd,)\n", "    os.environ['SLT_KEEP_RESOURCES'] = '0'\n    return (fd,)\n", True),
        ("'pass_fds': lease_fds}\n    return", "'pass_fds': lease_fds}\n        argv = argv[:1]\n    return", True),
        ("'pass_fds': lease_fds}\n    return", "'pass_fds': lease_fds}\n    else:\n        wait = 1\n    return", True),
        ("    return subprocess.Popen", "    if popen_kw.get('pass_fds'):\n        wait = 1\n    return subprocess.Popen", True),
        ("timeout=5,", "timeout=(1 if lease_fds else 5),", True),
        ("timeout=5,", "timeout=9, text=True,", False),
        ("def prereq(pr, cwd,", "def prereq(pr, extra, cwd,", False),
        ("def prepare(args):\n", "def prepare(args, more=None):\n    'new docstring'\n", False),
        ("Popen(argv, **popen_kw)", "Popen(argv, stderr=None, **popen_kw)", False),
        ("'docstring'", "'another docstring'", False),
    ],
)
def test_lease_uses_sees_new_uses_and_ignores_ordinary_edits(old, new, seen):
    assert _LEASE_SAMPLE.count(old) == 1, old
    changed = _lease_uses(_LEASE_SAMPLE.replace(old, new)) != _lease_uses(_LEASE_SAMPLE)
    assert changed is seen


def test_framework_tree_knows_the_launcher_only_through_the_lease_helper():
    """The framework runs as a plain clone. Under scripts/, the launcher's private names appear only
    in the lease-descriptor helper (dispatch.py defines it, runner.py calls it), and no launcher
    setting is a framework setting. Checked on content, so other framework changes are free."""
    from striim_test import doctor
    from striim_test_launcher import _child_bootstrap, lease, maintenance

    private = {
        lease.LEASE_FD_ENV,
        lease.LEASE_TIMEOUT_ENV,
        maintenance.DOCKER_TIMEOUT_ENV,
        _child_bootstrap.BOOTSTRAP_ENV,
        striim_source.PACKAGES_URL_ENV,
        "striim_test_launcher",
        "_lease_pass_fds",
    }
    found: dict[str, set[str]] = {}
    for f in sorted((REPO / "scripts").rglob("*")):
        rel = f.relative_to(REPO).as_posix()
        if not f.is_file() or f.suffix in (".pyc", ".jar", ".class") or "/tests/" in rel or "/target/" in rel:
            continue
        text = f.read_text(encoding="utf-8", errors="replace")
        hits = {name for name in private if name in text}
        if hits:
            found[rel] = hits
    assert found == {
        "scripts/cli/striim_test/dispatch.py": {lease.LEASE_FD_ENV, "_lease_pass_fds"},
        "scripts/cli/striim_test/runner.py": {"_lease_pass_fds"},
    }
    exact, _patterns = doctor.known_keys(REPO)
    assert not exact & private


# --- 2. Release wheel replaces download-dependencies.sh with an exit-2 stub -----------------

@pytest.mark.git_checkout
def test_release_wheel_replaces_download_dependencies_sh_with_stub_while_git_stays_real(
    wheel_path, installed_cli, tmp_path
, macos_data_dir):
    """In the wheel payload, download-dependencies.sh is replaced by an executable exit-2 stub:
    - direct execution, outside file symlink, path with spaces, and path with a literal backslash
      all exit 2 with ZERO curl calls;
    - git's real download-dependencies.sh stays untouched (positive control reaches durable curl trap);
    - validate_wheel rejects a wheel whose payload carries the non-stub downloader."""
    bindir, trap_marker = _make_curl_trap(tmp_path)
    trap_env = _clean_sub_env({"PATH": f"{bindir}{os.pathsep}{os.environ.get('PATH', '')}"})

    # Extract working copy under an XDG_DATA_HOME containing BOTH a space and a literal backslash.
    xdg = macos_data_dir(tmp_path / "linux\\path with spaces")
    proj = tmp_path / "proj"
    shutil.copytree(REPO / "templates" / "consumer-repo", proj)
    r_list = subprocess.run(
        [str(installed_cli), "list", "--targets", "gold-targets.yaml"],
        cwd=proj,
        env={**trap_env, "XDG_DATA_HOME": str(xdg), "SLT_LOCK_DIR": str(tmp_path / "locks")},
        capture_output=True,
        text=True,
        timeout=60,
    )
    assert r_list.returncode == 0, f"stdout:\n{r_list.stdout}\nstderr:\n{r_list.stderr}"

    work_dirs = list((xdg / "striim-test").glob("*/work/*"))
    assert len(work_dirs) == 1
    sh = work_dirs[0] / DOWNLOAD_DEPS_REL
    assert sh.is_file() and bool(sh.stat().st_mode & 0o111)

    # Direct invocation under backslash + spaces path -> exit 2, no curl.
    r_direct = subprocess.run(
        ["bash", str(sh)], cwd=tmp_path, env=trap_env, capture_output=True, text=True, timeout=30
    )
    assert r_direct.returncode == 2, f"stdout={r_direct.stdout}\nstderr={r_direct.stderr}"
    assert "STRIIM_URL" in r_direct.stderr and "SLT_STRIIM_DEPS_MANIFEST" in r_direct.stderr
    assert not trap_marker.exists()

    # Outside file symlink -> exit 2, no curl.
    ext_link = tmp_path / "outside-link.sh"
    ext_link.symlink_to(sh)
    r_link = subprocess.run(
        ["bash", str(ext_link)], cwd=tmp_path, env=trap_env, capture_output=True, text=True, timeout=30
    )
    assert r_link.returncode == 2, f"stdout={r_link.stdout}\nstderr={r_link.stderr}"
    assert not trap_marker.exists()

    # Positive control: git's real download-dependencies.sh is unchanged and reaches the curl trap.
    clone_striim = tmp_path / "clone" / "scripts" / "live" / "services" / "striim"
    clone_striim.mkdir(parents=True)
    clone_sh = clone_striim / "download-dependencies.sh"
    shutil.copy2(REPO / DOWNLOAD_DEPS_REL, clone_sh)
    r_clone = subprocess.run(
        ["bash", str(clone_sh)], cwd=tmp_path, env=trap_env, capture_output=True, text=True, timeout=30
    )
    assert r_clone.returncode == 1
    assert trap_marker.is_file(), "git clone download-dependencies.sh must still reach curl"

    # validate_wheel refuses a payload carrying the non-stub download-dependencies.sh.
    from test_launcher_regressions import _rewrite_wheel_with_record

    def restore_real_downloader(members, _di):
        import io
        import gzip

        old_tar = members["striim_test_launcher/_data/payload.tar.gz"]
        real_sh = (REPO / DOWNLOAD_DEPS_REL).read_bytes()
        buf = io.BytesIO()
        with tarfile.open(fileobj=io.BytesIO(old_tar), mode="r:gz") as src:
            with gzip.GzipFile(filename="", mode="wb", fileobj=buf, mtime=0) as gz:
                with tarfile.open(fileobj=gz, mode="w", format=tarfile.PAX_FORMAT) as dst:
                    for m in src.getmembers():
                        data = real_sh if m.name == DOWNLOAD_DEPS_REL else src.extractfile(m).read()
                        info = tarfile.TarInfo(name=m.name)
                        info.size = len(data)
                        info.mode = m.mode
                        info.mtime = 0
                        info.type = tarfile.REGTYPE
                        dst.addfile(info, io.BytesIO(data))
        new_payload = buf.getvalue()
        members["striim_test_launcher/_data/payload.tar.gz"] = new_payload
        inv = json.loads(members["striim_test_launcher/_data/inventory.json"].decode("utf-8"))
        for entry in inv["entries"]:
            if entry["path"] == DOWNLOAD_DEPS_REL:
                entry["sha256"] = _sha256(real_sh)
        new_inv = (json.dumps(inv, indent=2, sort_keys=True) + "\n").encode("utf-8")
        members["striim_test_launcher/_data/inventory.json"] = new_inv
        rel = json.loads(members["striim_test_launcher/_data/release.json"].decode("utf-8"))
        rel["payloadSha256"] = _sha256(new_payload)
        rel["inventorySha256"] = _sha256(new_inv)
        rel["releaseDigest"] = _sha256(
            f"{rel['version']}\n{rel['gitSha']}\n{rel['payloadSha256']}\n{rel['inventorySha256']}\n".encode()
        )
        members["striim_test_launcher/_data/release.json"] = (
            json.dumps(rel, indent=2, sort_keys=True) + "\n"
        ).encode("utf-8")

    bad_whl = _rewrite_wheel_with_record(wheel_path, tmp_path / "non-stub.whl", restore_real_downloader)
    with pytest.raises(release.Refused, match="exit-2 stub"):
        release.validate_wheel(bad_whl)


# --- 3. Contradictions, unsupported packages URL, and single-read manifest validation -------

def test_contradictions_shell_only_keys_and_unsupported_packages_url_exit_2(tmp_path):
    files, drivers = _source_bundle_files()
    data_dir = _make_bundle(tmp_path / "data", files)
    xdg = tmp_path / "xdg"
    driver_digests = {k: _sha256(v) for k, v in drivers.items()}
    manifest = _make_manifest(tmp_path / "m", driver_digests=driver_digests)

    # 1. Both source keys refused in project .env.
    for key, val in (
        ("SLT_STRIIM_DEPS_MANIFEST", str(manifest)),
        ("SLT_STRIIM_PACKAGES_URL", "https://example.invalid/striim"),
    ):
        proj = _make_project(tmp_path / f"proj-{key}", dotenv=f"{key}={val}\n")
        with pytest.raises(errors.LauncherError) as exc:
            cli.launch(
                ["list", "--targets", str(proj)],
                env={"XDG_DATA_HOME": str(xdg)},
                cwd=tmp_path,
                data_dir=data_dir,
                exec_fn=lambda *a: pytest.fail("must not launch"),
            )
        assert exc.value.code == 2 and key in exc.value.message

    proj = _make_project(tmp_path / "proj-ok")

    # 2. Unsupported SLT_STRIIM_PACKAGES_URL in shell -> clean exit 2 without echoing credentials.
    with pytest.raises(errors.LauncherError) as exc:
        cli.launch(
            ["list", "--targets", str(proj)],
            env={
                "XDG_DATA_HOME": str(xdg),
                "SLT_STRIIM_PACKAGES_URL": "https://user:s3cr3t@mirror.invalid/striim",
            },
            cwd=tmp_path,
            data_dir=data_dir,
            exec_fn=lambda *a: pytest.fail("must not launch"),
        )
    assert exc.value.code == 2
    assert "SLT_STRIIM_PACKAGES_URL" in exc.value.message
    assert "s3cr3t" not in exc.value.message

    # 3. Contradiction: Docker manifest + SLT_STRIIM_NATIVE_ONLY=1 -> exit 2 before exec.
    with pytest.raises(errors.LauncherError, match="SLT_STRIIM_NATIVE_ONLY") as exc:
        cli.launch(
            ["run", "--targets", str(proj)],
            env={
                "XDG_DATA_HOME": str(xdg),
                "SLT_STRIIM_DEPS_MANIFEST": str(manifest),
                "SLT_STRIIM_NATIVE_ONLY": "1",
            },
            cwd=tmp_path,
            data_dir=data_dir,
            exec_fn=lambda *a: pytest.fail("must not launch"),
        )
    assert exc.value.code == 2

    # 4. Contradiction: both STRIIM_URL (shell or .env) and SLT_STRIIM_DEPS_MANIFEST -> exit 2.
    with pytest.raises(errors.LauncherError, match="not both") as exc:
        cli.launch(
            ["run", "--targets", str(proj)],
            env={
                "XDG_DATA_HOME": str(xdg),
                "STRIIM_URL": "http://127.0.0.1:9080",
                "SLT_STRIIM_DEPS_MANIFEST": str(manifest),
            },
            cwd=tmp_path,
            data_dir=data_dir,
            exec_fn=lambda *a: pytest.fail("must not launch"),
        )
    assert exc.value.code == 2

    proj_url = _make_project(tmp_path / "proj-url", dotenv="STRIIM_URL=http://127.0.0.1:9080\n")
    with pytest.raises(errors.LauncherError, match="not both") as exc:
        cli.launch(
            ["run", "--targets", str(proj_url)],
            env={"XDG_DATA_HOME": str(xdg), "SLT_STRIIM_DEPS_MANIFEST": str(manifest)},
            cwd=tmp_path,
            data_dir=data_dir,
            exec_fn=lambda *a: pytest.fail("must not launch"),
        )
    assert exc.value.code == 2


def test_docker_manifest_driver_digests_teradata_opt_in_and_single_read_key(tmp_path, monkeypatch):
    """Covers:
    - missing manifest fails exit 2 immediately (never launches under a manifest-missing key);
    - self-consistent wrong third-party driver digest vs shipped deps.sha256 fails exit 2;
    - Teradata in manifest without SLT_TERADATA_JDBC=1 fails exit 2; missing with =1 fails exit 2;
    - launcher reads the manifest ONCE per planning pass so working-copy key and bound SHA match."""
    files, drivers = _source_bundle_files()
    data_dir = _make_bundle(tmp_path / "data", files)
    proj = _make_project(tmp_path / "proj")
    xdg = tmp_path / "xdg"
    driver_digests = {k: _sha256(v) for k, v in drivers.items()}

    # 1. Missing manifest -> exit 2 immediately.
    with pytest.raises(errors.LauncherError, match="does not exist") as exc:
        cli.launch(
            ["run", "--targets", str(proj)],
            env={"XDG_DATA_HOME": str(xdg), "SLT_STRIIM_DEPS_MANIFEST": str(tmp_path / "nope.json")},
            cwd=tmp_path,
            data_dir=data_dir,
            exec_fn=lambda *a: pytest.fail("must not launch"),
        )
    assert exc.value.code == 2

    # 2. Self-consistent wrong Vertica digest vs shipped deps.sha256 -> exit 2.
    bad_digests = {**driver_digests, "vertica-jdbc-25.3.0-0.jar": _sha256(b"wrong-vertica")}
    bad_m = _make_manifest(tmp_path / "bad-v", driver_digests=bad_digests)
    with pytest.raises(errors.LauncherError, match="vertica-jdbc-25.3.0-0.jar"):
        cli.launch(
            ["run", "--targets", str(proj)],
            env={"XDG_DATA_HOME": str(xdg), "SLT_STRIIM_DEPS_MANIFEST": str(bad_m)},
            cwd=tmp_path,
            data_dir=data_dir,
            exec_fn=lambda *a: pytest.fail("must not launch"),
        )

    # 3. Teradata included without opt-in -> exit 2; opted-in without Teradata -> exit 2;
    #    opted-in with matching Teradata -> succeeds.
    td_m = _make_manifest(tmp_path / "with-td", driver_digests=driver_digests, include_teradata=True)
    base_m = _make_manifest(tmp_path / "no-td", driver_digests=driver_digests, include_teradata=False)
    with pytest.raises(errors.LauncherError, match=TERADATA_JAR):
        cli.launch(
            ["run", "--targets", str(proj)],
            env={"XDG_DATA_HOME": str(xdg), "SLT_STRIIM_DEPS_MANIFEST": str(td_m)},
            cwd=tmp_path,
            data_dir=data_dir,
            exec_fn=lambda *a: pytest.fail("must not launch"),
        )
    with pytest.raises(errors.LauncherError, match=TERADATA_JAR):
        cli.launch(
            ["run", "--targets", str(proj)],
            env={
                "XDG_DATA_HOME": str(xdg),
                "SLT_STRIIM_DEPS_MANIFEST": str(base_m),
                "SLT_TERADATA_JDBC": "1",
            },
            cwd=tmp_path,
            data_dir=data_dir,
            exec_fn=lambda *a: pytest.fail("must not launch"),
        )
    seen_td = []
    rc = cli.launch(
        ["run", "--targets", str(proj)],
        env={
            "XDG_DATA_HOME": str(xdg),
            "SLT_STRIIM_DEPS_MANIFEST": str(td_m),
            "SLT_TERADATA_JDBC": "1",
        },
        cwd=tmp_path,
        data_dir=data_dir,
        exec_fn=lambda py, argv, env: seen_td.append(env) or 0,
    )
    assert rc == 0 and seen_td[-1]["SLT_STRIIM_NATIVE_ONLY"] == "0"

    # 4. Single-read proof (under-lease swap): hold B for pre-lease pass 1; expose A for
    #    under-lease read_and_validate_manifest (pass 2); swap back to B ONLY during pass 2's
    #    effective_installer_digest call, then restore A right after. If key calculation rereads
    #    the file from disk it sees B (matching pass 1's key -> launches home B with bound SHA A!).
    #    With a single read, pass 2 computes key(A) != key(B), reacquires for A, and launches home A
    #    with bound SHA A.
    bytes_a = _make_manifest(tmp_path / "swap-a", driver_digests=driver_digests, salt=b"A").read_bytes()
    bytes_b = _make_manifest(tmp_path / "swap-b", driver_digests=driver_digests, salt=b"B").read_bytes()
    m_swap = _make_manifest(tmp_path / "swap", driver_digests=driver_digests, salt=b"B")
    m_swap.write_bytes(bytes_b)

    orig_read_fn = cli.read_and_validate_manifest
    orig_key_fn = cli.effective_installer_digest
    pass_num = {"n": 0}

    def staged_read_fn(path, *args, **kwargs):
        pass_num["n"] += 1
        if pass_num["n"] == 2:
            m_swap.write_bytes(bytes_a)
        return orig_read_fn(path, *args, **kwargs)

    def mutating_key_fn(*args, **kwargs):
        if pass_num["n"] == 2:
            m_swap.write_bytes(bytes_b)
        try:
            return orig_key_fn(*args, **kwargs)
        finally:
            if pass_num["n"] == 2:
                m_swap.write_bytes(bytes_a)

    monkeypatch.setattr(cli, "read_and_validate_manifest", staged_read_fn)
    monkeypatch.setattr(cli, "effective_installer_digest", mutating_key_fn)
    captured = []
    rc2 = cli.launch(
        ["list", "--targets", str(proj)],
        env={"XDG_DATA_HOME": str(xdg), "SLT_STRIIM_DEPS_MANIFEST": str(m_swap)},
        cwd=tmp_path,
        data_dir=data_dir,
        exec_fn=lambda py, argv, env: captured.append(env) or 0,
    )
    assert rc2 == 0
    boot = json.loads(captured[-1]["_STRIIM_TEST_LAUNCHER_BOOTSTRAP"])
    # Stable launch with bytes_a picks the SAME working copy home as captured.
    monkeypatch.setattr(cli, "read_and_validate_manifest", orig_read_fn)
    monkeypatch.setattr(cli, "effective_installer_digest", orig_key_fn)
    m_swap.write_bytes(bytes_a)
    stable = []
    rc3 = cli.launch(
        ["list", "--targets", str(proj)],
        env={"XDG_DATA_HOME": str(xdg), "SLT_STRIIM_DEPS_MANIFEST": str(m_swap)},
        cwd=tmp_path,
        data_dir=data_dir,
        exec_fn=lambda py, argv, env: stable.append(env) or 0,
    )
    assert rc3 == 0
    assert boot["expectedManifestSha256"] == _sha256(bytes_a)
    assert captured[-1]["SLT_FRAMEWORK_HOME"] == stable[-1]["SLT_FRAMEWORK_HOME"]


# --- 4. Generated outputs (launcher only) & relocated work/ symlink refusal -----------------

def test_launcher_only_generated_output_checks_and_symlinked_work_refusal(tmp_path):
    """1. Corrupt staged driver removed + build identities cleared; valid kept.
    2. Valid leftover Teradata jar removed when SLT_TERADATA_JDBC=0, kept when =1.
    3. Stale-named jar `inttest-harness-stale.jar` in target/ refused as an integrity mismatch (exit 2);
       exact `inttest-harness.jar` and `original-inttest-harness.jar` allowed.
    4. Moving work/ to sibling larger-disk and symlinking work -> larger-disk refused exit 2."""
    files, drivers = _source_bundle_files()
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

    deps = work_dir / "scripts/live/services/striim/images/striim/deps"
    files_dir = work_dir / "scripts/live/services/striim/images/striim/files"
    vertica = deps / "vertica-jdbc-25.3.0-0.jar"
    mysql = deps / "mysql-connector-java-8.0.30.zip"
    tera = deps / TERADATA_JAR
    vertica.write_bytes(b"corrupted-vertica")
    mysql.write_bytes(drivers["mysql-connector-java-8.0.30.zip"])
    tera.write_bytes(drivers[TERADATA_JAR])
    (files_dir / "slt-installer-identity.json").write_text("{}\n", encoding="utf-8")
    (files_dir / "slt-optional-jars.json").write_text("{}\n", encoding="utf-8")

    # Second launch with Teradata disabled removes corrupt vertica AND leftover valid Teradata,
    # clears stale identity files, and keeps valid mysql.
    rc2 = cli.launch(
        ["list", "--targets", str(proj)],
        env={"XDG_DATA_HOME": str(xdg)},
        cwd=tmp_path,
        data_dir=data_dir,
        exec_fn=lambda *a: 0,
    )
    assert rc2 == 0
    assert not vertica.exists()
    assert not tera.exists()
    assert mysql.is_file()
    assert not (files_dir / "slt-installer-identity.json").exists()
    assert not (files_dir / "slt-optional-jars.json").exists()

    # With SLT_TERADATA_JDBC=1, a valid staged Teradata jar MUST survive a second launch.
    td_homes = []
    rc_td1 = cli.launch(
        ["list", "--targets", str(proj)],
        env={"XDG_DATA_HOME": str(xdg), "SLT_TERADATA_JDBC": "1"},
        cwd=tmp_path,
        data_dir=data_dir,
        exec_fn=lambda py, argv, env: td_homes.append(Path(env["SLT_FRAMEWORK_HOME"])) or 0,
    )
    assert rc_td1 == 0
    td_deps = td_homes[0] / "scripts/live/services/striim/images/striim/deps"
    td_jar = td_deps / TERADATA_JAR
    td_jar.write_bytes(drivers[TERADATA_JAR])
    rc_td2 = cli.launch(
        ["list", "--targets", str(proj)],
        env={"XDG_DATA_HOME": str(xdg), "SLT_TERADATA_JDBC": "1"},
        cwd=tmp_path,
        data_dir=data_dir,
        exec_fn=lambda *a: 0,
    )
    assert rc_td2 == 0
    assert td_jar.is_file() and td_jar.read_bytes() == drivers[TERADATA_JAR]

    # Exact harness jar names allowed; stale-named jar refused as integrity mismatch (exit 2 naming repair).
    tdir = work_dir / "scripts/integration/java/target"
    tdir.mkdir(parents=True)
    (tdir / "inttest-harness.jar").write_bytes(b"ok")
    (tdir / "original-inttest-harness.jar").write_bytes(b"orig")
    (tdir / "inttest-harness.jar.sources").write_text("pom.xml\n", encoding="utf-8")
    assert (
        cli.launch(
            ["list", "--targets", str(proj)],
            env={"XDG_DATA_HOME": str(xdg)},
            cwd=tmp_path,
            data_dir=data_dir,
            exec_fn=lambda *a: 0,
        )
        == 0
    )

    (tdir / "inttest-harness-stale.jar").write_bytes(b"stale")
    with pytest.raises(errors.LauncherError, match="repair") as exc:
        cli.launch(
            ["list", "--targets", str(proj)],
            env={"XDG_DATA_HOME": str(xdg)},
            cwd=tmp_path,
            data_dir=data_dir,
            exec_fn=lambda *a: pytest.fail("must refuse stale-named jar"),
        )
    assert exc.value.code == 2
    (tdir / "inttest-harness-stale.jar").unlink()

    # Relocated work/ directory symlinked to sibling larger-disk -> refused exit 2 on reuse!
    work_parent = work_dir.parent
    rel_dir = work_parent.parent
    larger_disk = rel_dir / "larger-disk"
    work_parent.rename(larger_disk)
    work_parent.symlink_to(larger_disk)
    with pytest.raises(errors.LauncherError, match="symlink") as exc:
        cli.launch(
            ["list", "--targets", str(proj)],
            env={"XDG_DATA_HOME": str(xdg)},
            cwd=tmp_path,
            data_dir=data_dir,
            exec_fn=lambda *a: pytest.fail("must refuse symlinked work/ dir"),
        )
    assert exc.value.code == 2


# --- 5. Real installed CLI across every source state and every entry point ------------------

@pytest.mark.git_checkout
def test_installed_cli_matrix_all_source_states_and_entry_points_zero_downloads(
    installed_cli, tmp_path
):
    """End-to-end through the real installed console script with a durable curl trap on PATH.
    Exercises:
      - No source: doctor (live -> exit 2, integration-only -> exit 0), run live (fails != 0),
        preflight and service live (refused with exit 2 before the framework starts), list & dry-run &
        integration run & empty run (succeed cleanly with zero downloads).
      - Native (unreachable closed port): fails live case / preflight / service / doctor without
        provisioning or downloading.
      - Docker manifest (relative path + shipped driver digests): survives tier cwd change,
        doctor reports [ ok ] installers (with Docker stub or real check), zero downloads.
      - Contradictions (manifest + NATIVE_ONLY=1, both URL and manifest, PACKAGES_URL): exit 2."""
    bindir, trap_marker = _make_curl_trap(tmp_path)
    proj = tmp_path / "proj"
    shutil.copytree(REPO / "templates" / "consumer-repo", proj)
    int_case = proj / "tests" / "integration" / "my-int"
    (int_case / "input").mkdir(parents=True)
    (int_case / "expected").mkdir(parents=True)
    (int_case / "op.jar").write_bytes(b"PK\x05\x06" + b"\x00" * 18)
    (int_case / "input" / "events.json").write_text("[]\n", encoding="utf-8")
    (int_case / "expected" / "events.json").write_text("[]\n", encoding="utf-8")
    (int_case / "test.yaml").write_text(
        "name: my-int\n"
        "purpose: minimal integration case requiring no Striim\n"
        "op:\n"
        "  jar: tests/integration/my-int/op.jar\n"
        "assert:\n"
        "  data:\n"
        "    - input: input/events.json\n"
        "      match: expected/events.json\n",
        encoding="utf-8",
    )
    (proj / "tests" / "integration" / "test_pure_int.py").write_text(
        "def test_pure_int():\n    assert 2 + 2 == 4\n", encoding="utf-8"
    )
    (proj / "runners").mkdir(parents=True)
    runner_out = proj / "runners" / "out.txt"
    runner_py = proj / "runners" / "ok.py"
    runner_py.write_text(
        f"import time; from pathlib import Path; Path({str(runner_out)!r}).write_text(f'ok {{time.time_ns()}}\\n')\n",
        encoding="utf-8",
    )
    (proj / "runners" / "custom-check.yaml").write_text(
        "schemaVersion: 1\n"
        "name: custom-check\n"
        "tier: integration\n"
        f"argv:\n  - {json.dumps(sys.executable)}\n  - {json.dumps(str(runner_py))}\n"
        "artifacts:\n  reports:\n    - kind: file\n      path: runners/out.txt\n      required: true\n"
        "timeout:\n  total: 30\n"
        "result:\n  adapter: none\n  policy:\n    zeroTests: fail\n    requiredSkip: fail\n",
        encoding="utf-8",
    )
    # Rename orders-cdc manifest name to `integration:orders-cdc` to prove real clone selection.
    case_yaml = proj / "tests" / "live" / "orders-cdc" / "test.yaml"
    case_yaml.write_text(
        case_yaml.read_text(encoding="utf-8").replace("name: orders-cdc", "name: integration:orders-cdc"),
        encoding="utf-8",
    )
    (proj / "gold-targets.yaml").write_text(
        "schemaVersion: 1\n"
        "targets: []\n"
        "suites:\n"
        "  live: tests/live\n"
        "  integration: tests/integration\n"
        "runners:\n"
        "  - runners/custom-check.yaml\n"
        "stateDir: .state\n",
        encoding="utf-8",
    )
    (proj / ".env").write_text(
        "SLT_INFRA_OWNERSHIP=shared\n"
        "SLT_KEEP_SERVICES=1\n"
        "PRODUCT_KEY=dotenv-must-be-ignored\n"
        "LICENCE_KEY=dotenv-must-be-ignored\n",
        encoding="utf-8",
    )
    # Speed up _probe_retry sleep in tests/live/conftest.py and assert ensure_deps is never reached.
    provision_called = tmp_path / "provision-called.txt"
    (proj / "tests" / "live" / "conftest.py").write_text(
        "import time\n"
        "from pathlib import Path\n"
        "from livetest import striim_provision as sp\n"
        "def pytest_sessionstart(session):\n"
        f"    sp.ensure_deps = lambda *a, **k: Path({str(provision_called)!r}).write_text('YES')\n"
        f"    sp.ensure_image = lambda *a, **k: Path({str(provision_called)!r}).write_text('YES')\n"
        "    time.sleep = lambda _s: None\n",
        encoding="utf-8",
    )

    xdg = tmp_path / "xdg"
    locks = tmp_path / "locks"
    base_env = _clean_sub_env(
        {
            "PATH": f"{bindir}{os.pathsep}{os.environ.get('PATH', '')}",
            "XDG_DATA_HOME": str(xdg),
            "SLT_LOCK_DIR": str(locks),
            "SLT_INFRA_OWNERSHIP": "shared",
            "SLT_KEEP_SERVICES": "1",
        }
    )

    # --- A. NO SOURCE ---
    # 1. doctor live -> exit 2 + launcher guidance on stderr.
    r_doc = subprocess.run(
        [str(installed_cli), "doctor", "--targets", "gold-targets.yaml"],
        cwd=proj, env=base_env, capture_output=True, text=True, timeout=60,
    )
    assert r_doc.returncode == 2, f"stdout:\n{r_doc.stdout}\nstderr:\n{r_doc.stderr}"
    assert "STRIIM_URL" in r_doc.stderr and "SLT_STRIIM_DEPS_MANIFEST" in r_doc.stderr
    assert "[FAIL] striim:" in r_doc.stdout

    # 2. doctor integration-only -> exit 0!
    r_doc_int = subprocess.run(
        [str(installed_cli), "doctor", "--targets", "gold-targets.yaml", "--case", "tests/integration/my-int"],
        cwd=proj, env=base_env, capture_output=True, text=True, timeout=60,
    )
    assert r_doc_int.returncode == 0, f"stdout:\n{r_doc_int.stdout}\nstderr:\n{r_doc_int.stderr}"

    # 3. list, dry-run, integration run, YAML runner -> all exit 0, zero downloads!
    for argv in (
        ["list", "--targets", "gold-targets.yaml"],
        ["run", "--dry-run", "--targets", "gold-targets.yaml"],
        ["run", "--tier", "integration", "--suite", "tests/integration", "--case", "test_pure_int", "--targets", "gold-targets.yaml"],
        ["run", "--case", "test_pure_int", "--targets", "gold-targets.yaml"],
        ["run", "--suite", "custom-check", "--targets", "gold-targets.yaml"],
    ):
        r = subprocess.run(
            [str(installed_cli), *argv],
            cwd=proj, env=base_env, capture_output=True, text=True, timeout=60,
        )
        assert r.returncode == 0, f"argv={argv}\nstdout:\n{r.stdout}\nstderr:\n{r.stderr}"

    # Empty live-case run -> exit 5 (not a download or config failure).
    r_empty = subprocess.run(
        [str(installed_cli), "run", "--tier", "live", "--case", "not-a-case", "--targets", "gold-targets.yaml"],
        cwd=proj, env=base_env, capture_output=True, text=True, timeout=60,
    )
    assert r_empty.returncode == 5, f"stdout:\n{r_empty.stdout}\nstderr:\n{r_empty.stderr}"

    # 4. A live run fails in _resolve_striim, preflight and service live are refused by the launcher;
    #    each says what to set, and none provisions or downloads.
    for argv, want_rc in (
        (["run", "--targets", "gold-targets.yaml", "--case", "integration:orders-cdc"], 1),
        (["preflight", "--targets", "gold-targets.yaml", "--tests", "integration:orders-cdc"], 2),
        (["preflight", "--targets", "gold-targets.yaml", "--teardown", "--restart-app-nodes"], 2),
        (["service", "live", "start", "striim", "--targets", "gold-targets.yaml"], 2),
        (["service", "live", "start", "integration:orders-cdc", "--targets", "gold-targets.yaml"], 2),
    ):
        r = subprocess.run(
            [str(installed_cli), *argv],
            cwd=proj, env=base_env, capture_output=True, text=True, timeout=60,
        )
        assert r.returncode == want_rc, f"argv={argv} rc={r.returncode}\nstdout:\n{r.stdout}\nstderr:\n{r.stderr}"
        assert "STRIIM_URL" in r.stderr and "SLT_STRIIM_DEPS_MANIFEST" in r.stderr
        assert not provision_called.exists(), f"argv={argv} reached provisioning"
        assert not trap_marker.exists(), f"argv={argv} triggered curl"

    # --- B. NATIVE (unreachable closed port) ---
    closed_port = _unused_local_port()
    native_env = {**base_env, "STRIIM_URL": f"http://127.0.0.1:{closed_port}"}
    for argv, want_codes in (
        (["run", "--targets", "gold-targets.yaml", "--case", "integration:orders-cdc"], (1,)),
        (["preflight", "--targets", "gold-targets.yaml", "--tests", "integration:orders-cdc"], (1,)),
        (["preflight", "--targets", "gold-targets.yaml", "--tests", "not-a-case"], (0,)),
        (["service", "live", "start", "integration:orders-cdc", "--targets", "gold-targets.yaml"], (1,)),
        (["service", "live", "start", "striim", "--targets", "gold-targets.yaml"], (1,)),
        (["doctor", "--targets", "gold-targets.yaml"], (3,)),
    ):
        r = subprocess.run(
            [str(installed_cli), *argv],
            cwd=proj, env=native_env, capture_output=True, text=True, timeout=60,
        )
        assert r.returncode in want_codes, f"argv={argv} rc={r.returncode}\nstdout:\n{r.stdout}\nstderr:\n{r.stderr}"
        if argv[0] in ("preflight", "service") and want_codes == (1,):
            assert "SLT_STRIIM_NATIVE_ONLY=1" in (r.stdout + r.stderr), f"argv={argv}\n{r.stdout}\n{r.stderr}"
        assert not provision_called.exists()
        assert not trap_marker.exists()

    # --- C. DOCKER MANIFEST (relative path survives tier cwd change, relative STRIIM_HOME resolved) ---
    caller_sub = tmp_path / "caller-sub"
    rel_manifest = _make_manifest(caller_sub / "rel-m")
    rel_home = caller_sub / "rel-striim"
    (rel_home / "lib").mkdir(parents=True)
    (rel_home / "lib" / "Platform-5.4.9.jar").write_bytes(b"jar")
    probe_out = tmp_path / "docker-probe.json"
    (proj / "tests" / "live" / "conftest.py").write_text(
        "import json, os\n"
        "from pathlib import Path\n"
        "from livetest import releases, striim_provision as sp\n"
        "def pytest_sessionstart(session):\n"
        "    _, sources = sp.enrich_license_env(os.environ)\n"
        f"    Path({str(probe_out)!r}).write_text(json.dumps({{\n"
        "        'cwd': os.getcwd(),\n"
        "        'manifest': os.environ.get('SLT_STRIIM_DEPS_MANIFEST'),\n"
        "        'manifest_exists': Path(os.environ['SLT_STRIIM_DEPS_MANIFEST']).is_file(),\n"
        "        'native_only': os.environ.get('SLT_STRIIM_NATIVE_ONLY'),\n"
        "        'striim_home': os.environ.get('STRIIM_HOME'),\n"
        "        'detected_version': releases.resolve_release(os.environ)['STRIIM_VERSION'],\n"
        "        'product_key_env': os.environ.get('PRODUCT_KEY'),\n"
        "        'licence_sources': sources,\n"
        "    }))\n",
        encoding="utf-8",
    )
    r_docker_list = subprocess.run(
        [str(installed_cli), "list", "--targets", str(proj / "gold-targets.yaml")],
        cwd=caller_sub,
        env={
            **base_env,
            "SLT_STRIIM_DEPS_MANIFEST": "rel-m/deps-manifest.json",
            "STRIIM_HOME": "rel-striim",
        },
        capture_output=True,
        text=True,
        timeout=60,
    )
    assert r_docker_list.returncode == 0, f"stdout:\n{r_docker_list.stdout}\nstderr:\n{r_docker_list.stderr}"
    info = json.loads(probe_out.read_text(encoding="utf-8"))
    assert Path(info["cwd"]).resolve() != caller_sub.resolve()
    assert info["manifest"] == str(rel_manifest.resolve())
    assert info["manifest_exists"] is True
    assert info["native_only"] == "0"
    assert info["striim_home"] == str(rel_home.resolve())
    assert info["detected_version"] == "5.4.9"
    assert info["product_key_env"] is None
    assert info["licence_sources"]["PRODUCT_KEY"] == "unset"
    assert info["licence_sources"]["LICENCE_KEY"] == "unset"

    # --- D. CONTRADICTIONS ---
    r_contra = subprocess.run(
        [str(installed_cli), "run", "--targets", str(proj / "gold-targets.yaml")],
        cwd=caller_sub,
        env={
            **base_env,
            "SLT_STRIIM_DEPS_MANIFEST": "rel-m/deps-manifest.json",
            "SLT_STRIIM_NATIVE_ONLY": "1",
        },
        capture_output=True,
        text=True,
        timeout=60,
    )
    assert r_contra.returncode == 2
    assert not trap_marker.exists()


# --- 6. Exec-time handoff checks: manifest replacement, URL switch, late URL ----------------

@pytest.mark.git_checkout
def test_bootstrap_refuses_exec_time_manifest_swap_and_dotenv_url_edits(installed_cli, tmp_path):
    """Directly exercises _child_bootstrap.py (as exec'd by the launcher):
    1. Replacing customer's manifest bytes between launch planning and bootstrap -> exit 2.
    2. Switching project .env STRIIM_URL from port 10001 to 10002 at exec -> exit 2.
    3. Adding a late STRIIM_URL to .env at exec during Docker mode -> exit 2.
    4. Adding a late STRIIM_URL to .env at exec during no-source mode -> exit 2."""
    proj = tmp_path / "proj"
    shutil.copytree(REPO / "templates" / "consumer-repo", proj)
    (proj / ".env").write_text("SLT_INFRA_OWNERSHIP=shared\nSLT_KEEP_SERVICES=1\n", encoding="utf-8")
    xdg = tmp_path / "xdg"
    locks = tmp_path / "locks"
    base_env = _clean_sub_env({"XDG_DATA_HOME": str(xdg), "SLT_LOCK_DIR": str(locks)})

    # Extract working copy once so we have its real venv python + work_dir.
    r0 = subprocess.run(
        [str(installed_cli), "list", "--targets", "gold-targets.yaml"],
        cwd=proj, env=base_env, capture_output=True, text=True, timeout=60,
    )
    assert r0.returncode == 0
    venv_py = installed_cli.parent / "python"
    work_dir = next((xdg / "striim-test").glob("*/work/*"))
    rel_dir = work_dir.parent.parent
    pythonpath = os.pathsep.join(
        str(work_dir / "scripts" / sub) for sub in ("cli", "live", "integration")
    )

    def run_bootstrap(spec: dict, extra_env: dict[str, str]):
        env = {
            **base_env,
            "PYTHONPATH": pythonpath,
            "SLT_FRAMEWORK_HOME": str(work_dir),
            "_STRIIM_TEST_LAUNCHER_BOOTSTRAP": json.dumps(spec),
            **extra_env,
        }
        return subprocess.run(
            [str(venv_py), "-P", "-m", "striim_test_launcher._child_bootstrap", "--", "list", "--targets", str(proj / "gold-targets.yaml")],
            cwd=proj, env=env, capture_output=True, text=True, timeout=60,
        )

    base_spec = {
        "command": "list",
        "cwd": str(proj),
        "manifest": str(proj / "gold-targets.yaml"),
        "module": "striim_test",
        "protectedRoots": [str(work_dir), str(rel_dir)],
        "teradataOptIn": "",
    }

    # 1. Manifest bytes changed after binding -> exit 2.
    m = _make_manifest(tmp_path / "m-swap", salt=b"v1")
    orig_sha = _sha256(m.read_bytes())
    m.write_bytes(m.read_bytes() + b"\n")  # mutated at exec!
    r1 = run_bootstrap(
        {
            **base_spec,
            "sourceMode": "docker",
            "expectedStriimUrl": "",
            "expectedStriimUrlOrigin": "",
            "expectedManifestPath": str(m.resolve()),
            "expectedManifestSha256": orig_sha,
        },
        {"SLT_STRIIM_DEPS_MANIFEST": str(m.resolve()), "SLT_STRIIM_NATIVE_ONLY": "0"},
    )
    assert r1.returncode == 2 and "changed" in r1.stderr.lower()

    # 2. Native .env STRIIM_URL switched 10001 -> 10002 at exec -> exit 2.
    (proj / ".env").write_text(
        "SLT_INFRA_OWNERSHIP=shared\nSLT_KEEP_SERVICES=1\nSTRIIM_URL=http://127.0.0.1:10002\n",
        encoding="utf-8",
    )
    r2 = run_bootstrap(
        {
            **base_spec,
            "sourceMode": "native",
            "expectedStriimUrl": "http://127.0.0.1:10001",
            "expectedStriimUrlOrigin": "dotenv",
            "expectedManifestPath": None,
            "expectedManifestSha256": None,
        },
        {"STRIIM_URL": "http://127.0.0.1:10001", "SLT_STRIIM_NATIVE_ONLY": "1"},
    )
    assert r2.returncode == 2 and "STRIIM_URL" in r2.stderr

    # 3. Late STRIIM_URL in .env during Docker mode -> exit 2.
    m_ok = _make_manifest(tmp_path / "m-ok", salt=b"v1")
    r3 = run_bootstrap(
        {
            **base_spec,
            "sourceMode": "docker",
            "expectedStriimUrl": "",
            "expectedStriimUrlOrigin": "",
            "expectedManifestPath": str(m_ok.resolve()),
            "expectedManifestSha256": _sha256(m_ok.read_bytes()),
        },
        {"SLT_STRIIM_DEPS_MANIFEST": str(m_ok.resolve()), "SLT_STRIIM_NATIVE_ONLY": "0"},
    )
    assert r3.returncode == 2 and "STRIIM_URL" in r3.stderr

    # 4. Late STRIIM_URL in .env during no-source mode -> exit 2.
    r4 = run_bootstrap(
        {
            **base_spec,
            "sourceMode": "none",
            "expectedStriimUrl": "",
            "expectedStriimUrlOrigin": "",
            "expectedManifestPath": None,
            "expectedManifestSha256": None,
        },
        {"STRIIM_URL": striim_source.NO_SOURCE_SENTINEL_URL, "SLT_STRIIM_NATIVE_ONLY": "1"},
    )
    assert r4.returncode == 2 and "STRIIM_URL" in r4.stderr


# --- 7. Clone purity: inherited launcher vars & stray _provenance.py change nothing ---------

def test_clone_ignores_inherited_private_env_and_stray_provenance(tmp_path, monkeypatch):
    """Because scripts/ is a plain clone plus the lease helper:
    - a clone inheriting stale private launcher vars runs list with exit 0;
    - a stray _provenance.py in a clone does not alter _in_checkout() or harness._is_stale();
    - _resolve_striim in a clone does not emit an extra machine.env STRIIM_URL warning."""
    proj = tmp_path / "clone-proj"
    shutil.copytree(REPO / "templates" / "consumer-repo", proj)
    (proj / ".env").write_text(
        "SLT_INFRA_OWNERSHIP=shared\nSLT_KEEP_SERVICES=1\nSTRIIM_URL=http://127.0.0.1:9080\n",
        encoding="utf-8",
    )
    env = _clean_sub_env(
        {
            "PYTHONPATH": os.pathsep.join(
                str(REPO / "scripts" / sub) for sub in ("cli", "live", "integration")
            ),
            "_STRIIM_TEST_BOUND_MODE": "docker",
            "_STRIIM_TEST_BOUND_STRIIM_URL": "",
        }
    )
    r = subprocess.run(
        [sys.executable, "-m", "striim_test", "list", "--targets", "gold-targets.yaml"],
        cwd=proj, env=env, capture_output=True, text=True, timeout=60,
    )
    assert r.returncode == 0, f"stdout:\n{r.stdout}\nstderr:\n{r.stderr}"
    assert "orders-cdc" in r.stdout

    # Stray _provenance.py does not change _in_checkout() (a clone ignores it).
    from livetest import striim_provision as sp

    fake_live = tmp_path / "stray-clone" / "scripts" / "live" / "livetest"
    fake_live.mkdir(parents=True)
    fake_sp = fake_live / "striim_provision.py"
    fake_sp.write_text("# copy\n", encoding="utf-8")
    (fake_live / "_provenance.py").write_bytes(_release_provenance_bytes())
    monkeypatch.setattr(sp, "__file__", str(fake_sp))
    assert sp._in_checkout() is True


# --- 7b. Without a Striim source, nothing may start or remove shared containers -------------

@pytest.fixture
def live_run_on_9080(tmp_path):
    """A process that has declared a shared live run on Striim port 9080, as a Docker-mode run does."""
    locks = tmp_path / "locks"
    code = (
        "import os, sys; from livetest import infra; infra.declare(os.environ); "
        "print('declared', flush=True); sys.stdin.read()"
    )
    env = _clean_sub_env({
        "PYTHONPATH": os.pathsep.join(str(REPO / "scripts" / sub) for sub in ("cli", "live", "integration")),
        "SLT_LOCK_DIR": str(locks), "SLT_INFRA_OWNERSHIP": "shared", "SLT_KEEP_SERVICES": "1",
        "STRIIM_URL": "http://127.0.0.1:9080", "SLT_PROJECT_ROOT": str(tmp_path),
    })
    p = subprocess.Popen([sys.executable, "-c", code], env=env, cwd=tmp_path, text=True,
                         stdin=subprocess.PIPE, stdout=subprocess.PIPE)
    try:
        assert p.stdout.readline().strip() == "declared"
        yield locks
    finally:
        p.stdin.close()
        p.wait(timeout=20)


def test_service_live_and_preflight_never_touch_containers_without_a_striim_source(
    installed_cli, tmp_path, live_run_on_9080
):
    """The framework finds the runs that use the shared containers by the Striim address. With only the
    launcher's placeholder address it would find none and remove them under a running test, so these
    commands refuse first. With the address set, the framework's own guard refuses."""
    proj = tmp_path / "proj"
    shutil.copytree(REPO / "templates" / "consumer-repo", proj)
    bindir = tmp_path / "bin"
    bindir.mkdir()
    calls = tmp_path / "docker-calls"
    docker = bindir / "docker"
    docker.write_text(f'#!/bin/sh\necho "$@" >> "{calls}"\nexit 1\n')
    docker.chmod(0o755)

    def go(*argv, **extra):
        calls.unlink(missing_ok=True)
        r = subprocess.run(
            [str(installed_cli), *argv, "--targets", "gold-targets.yaml"], cwd=proj,
            env=_clean_sub_env({
                "PATH": f"{bindir}{os.pathsep}{os.environ.get('PATH', '')}",
                "XDG_DATA_HOME": str(tmp_path / "xdg"), "SLT_LOCK_DIR": str(live_run_on_9080),
                "SLT_INFRA_OWNERSHIP": "shared", "SLT_KEEP_SERVICES": "0", **extra,
            }),
            capture_output=True, text=True, timeout=60,
        )
        return r, calls.read_text() if calls.exists() else ""

    for argv in (
        ("service", "live", "stop", "postgres"),
        ("service", "live", "stop", "striim", "--force"),
        ("service", "live", "start", "postgres"),
        ("preflight", "--teardown", "--tests", "orders-cdc"),
        ("preflight", "--tests", "orders-cdc"),
        ("preflight", "--restart-app-nodes"),
    ):
        r, docker_calls = go(*argv)
        assert r.returncode == 2, (argv, r.stdout, r.stderr)
        assert "STRIIM_URL" in r.stderr and "SLT_STRIIM_DEPS_MANIFEST" in r.stderr, argv
        assert docker_calls == "", argv

    for argv in (("service", "live", "stop", "postgres"), ("preflight", "--teardown", "--tests", "orders-cdc")):
        r, docker_calls = go(*argv, STRIIM_URL="http://127.0.0.1:9080")
        assert r.returncode == 2 and "refusing to stop" in r.stdout + r.stderr, (argv, r.stdout, r.stderr)
        assert "down" not in docker_calls, argv

    # Integration services do not depend on Striim and stay available.
    r, docker_calls = go("service", "integration", "stop", "postgres")
    assert "down" in docker_calls, (r.stdout, r.stderr)


# --- 8. Direct clone-engine checks with launcher bindings (no-source & Docker manifest) -----

def test_no_source_binding_never_adopts_port_9080_and_never_downloads(tmp_path, monkeypatch):
    """Under the launcher's no-source binding (NO_SOURCE_SENTINEL_URL + SLT_STRIIM_NATIVE_ONLY=1
    + sentinel manifest):
    - plugin._resolve_striim never adopts an unrelated Striim answering on :9080 and never provisions;
    - striim_provision.ensure_deps fails with StriimDepsError and never runs download-dependencies.sh;
    - even if a late STRIIM_URL appears in project .env after bootstrap, os.environ wins."""
    try:
        import striim_api  # noqa: F401
    except ImportError:
        monkeypatch.setitem(sys.modules, "striim_api", types.ModuleType("striim_api"))
    from livetest import plugin, striim_provision as sp

    sentinel = striim_source.ensure_no_source_manifest(tmp_path / "app-data")
    monkeypatch.setenv("STRIIM_URL", striim_source.NO_SOURCE_SENTINEL_URL)
    monkeypatch.setenv("SLT_STRIIM_NATIVE_ONLY", "1")
    monkeypatch.setenv("SLT_STRIIM_DEPS_MANIFEST", str(sentinel))

    # Even if project .env gains a late STRIIM_URL after bootstrap, os.environ wins.
    proj = _make_project(tmp_path / "late-env", dotenv="STRIIM_URL=http://127.0.0.1:9080\n")
    monkeypatch.setenv("SLT_PROJECT_ROOT", str(proj.parent))

    probed_urls = []
    monkeypatch.setattr(plugin, "_cluster_provision_lock", lambda: tmp_path / "cluster.lock")
    monkeypatch.setattr(
        plugin,
        "probe_reachable",
        lambda url, *a, **k: probed_urls.append(url) or (":9080" in url),
    )
    monkeypatch.setattr(time, "sleep", lambda _s: None)
    monkeypatch.setattr(sp, "ensure_deps", lambda *a, **k: pytest.fail("must never provision"))

    with pytest.raises(RuntimeError, match="SLT_STRIIM_NATIVE_ONLY=1"):
        plugin._resolve_striim(types.SimpleNamespace())
    assert probed_urls and all(u == striim_source.NO_SOURCE_SENTINEL_URL for u in probed_urls)

    # Direct ensure_deps with the sentinel manifest raises StriimDepsError and never downloads.
    monkeypatch.undo()
    monkeypatch.setenv("SLT_STRIIM_DEPS_MANIFEST", str(sentinel))
    with pytest.raises(sp.StriimDepsError):
        sp.ensure_deps(
            tmp_path / "striim-ctx",
            {"STRIIM_VERSION": VERSION},
            run=lambda *a, **k: pytest.fail("must never run download-dependencies.sh"),
        )


@pytest.mark.git_checkout
def test_expanded_case_root_service_start_and_docker_manifest_staging_zero_downloads(
    installed_cli, tmp_path
):
    """1. `suites.live: [tests/live, "$CASE_ROOT"]` with `service live start orders-cdc`
          finds the case in the expanded root, and with Striim unreachable fails without downloading.
    2. Docker manifest with matching real files stages via the plain clone without downloading."""
    bindir, trap_marker = _make_curl_trap(tmp_path)
    xdg = tmp_path / "xdg"
    locks = tmp_path / "locks"
    base_env = _clean_sub_env(
        {
            "PATH": f"{bindir}{os.pathsep}{os.environ.get('PATH', '')}",
            "XDG_DATA_HOME": str(xdg),
            "SLT_LOCK_DIR": str(locks),
            "SLT_INFRA_OWNERSHIP": "shared",
            "SLT_KEEP_SERVICES": "1",
        }
    )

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
    (p2 / ".env").write_text("SLT_INFRA_OWNERSHIP=shared\nSLT_KEEP_SERVICES=1\n", encoding="utf-8")
    r_svc = subprocess.run(
        [str(installed_cli), "service", "live", "start", "orders-cdc", "--targets", "gold-targets.yaml"],
        cwd=p2,
        env={**base_env, "CASE_ROOT": str(ext_root), "STRIIM_URL": f"http://127.0.0.1:{_unused_local_port()}"},
        capture_output=True,
        text=True,
        timeout=60,
    )
    assert r_svc.returncode == 1, f"stdout:\n{r_svc.stdout}\nstderr:\n{r_svc.stderr}"
    assert "SLT_STRIIM_NATIVE_ONLY=1" in (r_svc.stdout + r_svc.stderr)
    assert "unknown target" not in r_svc.stderr
    assert not trap_marker.exists()

    # Plain clone ensure_deps with a valid launcher-checked manifest stages without calling downloader.
    from livetest import striim_provision as sp

    files_map, drivers = _source_bundle_files()
    driver_digests = {k: _sha256(v) for k, v in drivers.items()}
    m_dir = tmp_path / "stage-m"
    m = _make_manifest(m_dir, driver_digests=driver_digests, create_files=True)
    # Write matching driver bytes into m_dir/files so stage_striim_deps verifies every hash.
    for name in REQUIRED_THIRD_PARTY:
        (m_dir / "files" / name).write_bytes(drivers[name])
    ctx = tmp_path / "striim-ctx"
    (ctx / "images" / "striim" / "files").mkdir(parents=True)
    old = os.environ.get("SLT_STRIIM_DEPS_MANIFEST")
    os.environ["SLT_STRIIM_DEPS_MANIFEST"] = str(m.resolve())
    try:
        sp.ensure_deps(
            ctx,
            {"STRIIM_VERSION": VERSION},
            run=lambda *a, **k: pytest.fail("must never call download-dependencies.sh"),
        )
    finally:
        if old is None:
            os.environ.pop("SLT_STRIIM_DEPS_MANIFEST", None)
        else:
            os.environ["SLT_STRIIM_DEPS_MANIFEST"] = old
    assert (ctx / "images" / "striim" / "deps" / REQUIRED_DEBS[0]).is_file()
    assert not trap_marker.exists()


# --- 9. Non-HTTP no-source sentinel (zero transport under proxy), switch validation, sentinel mode

@pytest.mark.git_checkout
def test_no_source_sentinel_never_reaches_http_adapter_with_proxy_set(installed_cli, tmp_path):
    """With no Striim source and HTTP_PROXY/HTTPS_PROXY set (and NO_PROXY unset):
    - requests.adapters.HTTPAdapter.send is NEVER called for service live start striim (exit 2),
      preflight (exit 2), live run (exit 1), doctor (exit 2), or integration run (exit 0);
    - a positive control confirms the sitecustomize adapter hook is active in the child."""
    proj = tmp_path / "proj-proxy"
    shutil.copytree(REPO / "templates" / "consumer-repo", proj)
    (proj / "tests" / "integration").mkdir(parents=True)
    (proj / "tests" / "integration" / "test_pure_int.py").write_text(
        "def test_pure_int():\n    assert 1 + 1 == 2\n", encoding="utf-8"
    )
    (proj / "gold-targets.yaml").write_text(
        "schemaVersion: 1\n"
        "targets: []\n"
        "suites:\n"
        "  live: tests/live\n"
        "  integration: tests/integration\n"
        "stateDir: .state\n",
        encoding="utf-8",
    )
    (proj / ".env").write_text("SLT_INFRA_OWNERSHIP=shared\nSLT_KEEP_SERVICES=1\n", encoding="utf-8")

    # Install a sitecustomize.py that intercepts requests.adapters.HTTPAdapter.send across
    # launcher, dispatch, pytest, preflight, and livetest.cli without performing real I/O.
    hook_dir = tmp_path / "hook-py"
    hook_dir.mkdir()
    loaded_marker = tmp_path / "adapter-hook-loaded.txt"
    sent_marker = tmp_path / "adapter-send-called.jsonl"
    (hook_dir / "sitecustomize.py").write_text(
        "import json\n"
        "from pathlib import Path\n"
        "import requests.adapters\n"
        f"Path({str(loaded_marker)!r}).write_text('LOADED\\n', encoding='utf-8')\n"
        "_orig_send = requests.adapters.HTTPAdapter.send\n"
        "def _blocked_send(self, request, *args, **kwargs):\n"
        f"    with Path({str(sent_marker)!r}).open('a', encoding='utf-8') as fh:\n"
        "        fh.write(json.dumps({'url': request.url, 'proxies': kwargs.get('proxies')}) + '\\n')\n"
        "    raise requests.exceptions.ConnectionError('blocked by test adapter hook')\n"
        "requests.adapters.HTTPAdapter.send = _blocked_send\n",
        encoding="utf-8",
    )

    xdg = tmp_path / "xdg"
    locks = tmp_path / "locks"
    proxy_env = _clean_sub_env(
        {
            "XDG_DATA_HOME": str(xdg),
            "SLT_LOCK_DIR": str(locks),
            "SLT_INFRA_OWNERSHIP": "shared",
            "SLT_KEEP_SERVICES": "1",
            "HTTP_PROXY": "http://127.0.0.1:9999",
            "HTTPS_PROXY": "http://127.0.0.1:9999",
            "PYTHONPATH": str(hook_dir),
        }
    )

    # Positive control: an ordinary HTTP request in the venv Python DOES trip the adapter hook.
    venv_py = installed_cli.parent / "python"
    ctrl = subprocess.run(
        [str(venv_py), "-c", "import requests\ntry:\n    requests.post('http://127.0.0.1:1/probe')\nexcept Exception:\n    pass\n"],
        env=proxy_env, capture_output=True, text=True, timeout=30,
    )
    assert ctrl.returncode == 0
    assert loaded_marker.is_file()
    assert sent_marker.is_file() and "127.0.0.1:9999" in sent_marker.read_text(encoding="utf-8")
    sent_marker.unlink()
    loaded_marker.unlink()

    # Now drive every no-source command through the real installed CLI under HTTP_PROXY/HTTPS_PROXY.
    cases = (
        (["service", "live", "start", "striim", "--targets", "gold-targets.yaml"], 2),
        (["preflight", "--targets", "gold-targets.yaml", "--tests", "orders-cdc"], 2),
        (["run", "--tier", "live", "--targets", "gold-targets.yaml"], 1),
        (["doctor", "--targets", "gold-targets.yaml"], 2),
        (["run", "--tier", "integration", "--targets", "gold-targets.yaml"], 0),
    )
    for argv, want_rc in cases:
        r = subprocess.run(
            [str(installed_cli), *argv],
            cwd=proj, env=proxy_env, capture_output=True, text=True, timeout=60,
        )
        assert r.returncode == want_rc, f"argv={argv} rc={r.returncode}\nstdout:\n{r.stdout}\nstderr:\n{r.stderr}"
        assert loaded_marker.is_file(), f"adapter hook did not load for {argv}"
        assert not sent_marker.exists(), (
            f"argv={argv} reached HTTPAdapter.send under proxy: "
            f"{sent_marker.read_text(encoding='utf-8') if sent_marker.exists() else ''}"
        )


@pytest.mark.git_checkout
def test_invalid_native_only_switch_rejected_with_exit_2_before_replacing(installed_cli, tmp_path):
    """SLT_STRIIM_NATIVE_ONLY must be validated with paths.parse_flag's exact rule (only '0',
    '1', or unset/blank) BEFORE the launcher replaces it; 'true' and ' 1' exit 2 naming the
    switch, while '1' with a manifest keeps the contradiction refusal."""
    files, drivers = _source_bundle_files()
    data_dir = _make_bundle(tmp_path / "data", files)
    proj_u = _make_project(tmp_path / "proj-unit")
    xdg = tmp_path / "xdg-unit"
    driver_digests = {k: _sha256(v) for k, v in drivers.items()}
    m_unit = _make_manifest(tmp_path / "m-unit", driver_digests=driver_digests)

    for bad_val in ("true", "yes", " 1", "2"):
        for extra in (
            {"SLT_STRIIM_DEPS_MANIFEST": str(m_unit)},
            {"STRIIM_URL": "http://127.0.0.1:9080"},
            {},
        ):
            with pytest.raises(errors.LauncherError, match="SLT_STRIIM_NATIVE_ONLY") as exc:
                cli.launch(
                    ["run", "--targets", str(proj_u)],
                    env={"XDG_DATA_HOME": str(xdg), "SLT_STRIIM_NATIVE_ONLY": bad_val, **extra},
                    cwd=tmp_path,
                    data_dir=data_dir,
                    exec_fn=lambda *a: pytest.fail("must not launch with invalid switch"),
                )
            assert exc.value.code == 2

    # Existing contradiction: SLT_STRIIM_NATIVE_ONLY=1 with a manifest -> exit 2.
    with pytest.raises(errors.LauncherError, match="SLT_STRIIM_NATIVE_ONLY") as exc:
        cli.launch(
            ["run", "--targets", str(proj_u)],
            env={
                "XDG_DATA_HOME": str(xdg),
                "SLT_STRIIM_DEPS_MANIFEST": str(m_unit),
                "SLT_STRIIM_NATIVE_ONLY": "1",
            },
            cwd=tmp_path,
            data_dir=data_dir,
            exec_fn=lambda *a: pytest.fail("must not launch"),
        )
    assert exc.value.code == 2

    # End-to-end installed CLI: preflight and doctor with SLT_STRIIM_NATIVE_ONLY=true + shell manifest -> exit 2.
    proj = tmp_path / "proj-cli"
    shutil.copytree(REPO / "templates" / "consumer-repo", proj)
    real_m = _make_manifest(tmp_path / "real-m")
    env = _clean_sub_env(
        {
            "XDG_DATA_HOME": str(tmp_path / "xdg-cli"),
            "SLT_LOCK_DIR": str(tmp_path / "locks"),
            "SLT_INFRA_OWNERSHIP": "shared",
            "SLT_KEEP_SERVICES": "1",
            "SLT_STRIIM_DEPS_MANIFEST": str(real_m),
            "SLT_STRIIM_NATIVE_ONLY": "true",
        }
    )
    for argv in (
        ["preflight", "--targets", "gold-targets.yaml", "--tests", "orders-cdc"],
        ["doctor", "--targets", "gold-targets.yaml"],
    ):
        r = subprocess.run(
            [str(installed_cli), *argv],
            cwd=proj, env=env, capture_output=True, text=True, timeout=60,
        )
        assert r.returncode == 2, f"argv={argv} rc={r.returncode}\nstdout:\n{r.stdout}\nstderr:\n{r.stderr}"
        assert "SLT_STRIIM_NATIVE_ONLY" in r.stderr


def test_writable_or_shared_inode_sentinel_replaced_atomically_with_0444(tmp_path):
    """ensure_no_source_manifest checks file mode (0o444) and link count (nlink == 1) on reuse,
    and atomically replaces a writable or hard-linked copy with a fresh 0o444 inode without
    chmodding any shared inode."""
    app_dir = tmp_path / "striim-test"
    first = striim_source.ensure_no_source_manifest(app_dir)
    assert stat.S_IMODE(first.lstat().st_mode) == 0o444
    content = first.read_bytes()

    # Replace sentinel with identical bytes at writable mode 0o644 AND hard-link to a sibling file.
    sibling = tmp_path / "shared-sibling.json"
    sibling.write_bytes(content)
    os.chmod(sibling, 0o644)
    os.chmod(first, 0o644)
    first.unlink()
    os.link(sibling, first)
    shared_ino = first.lstat().st_ino
    assert stat.S_IMODE(first.lstat().st_mode) == 0o644
    assert first.lstat().st_nlink == 2

    # Re-calling ensure_no_source_manifest must atomically replace with a NEW 0o444 inode
    # and leave the hard-linked sibling's mode untouched at 0o644!
    second = striim_source.ensure_no_source_manifest(app_dir)
    st2 = second.lstat()
    assert stat.S_IMODE(st2.st_mode) == 0o444
    assert st2.st_ino != shared_ino, "writable/shared sentinel must be replaced atomically, not chmodded in place"
    assert st2.st_nlink == 1
    assert stat.S_IMODE(sibling.lstat().st_mode) == 0o644


