"""Root tests: both engines on the path, and no ambient location or stack settings.

The engine suites under scripts/live and scripts/integration carry their own pytest config.
These tests span both tiers, so this puts ``scripts/live`` and ``scripts/integration`` on
``sys.path`` (no install needed) and scrubs what a developer shell or ``.env`` could leak in.
"""
from __future__ import annotations

import functools
import os
import subprocess
import sys
from pathlib import Path

import pytest

os.environ["SLT_PRE_UP"] = "0"

_REPO = Path(__file__).resolve().parents[1]
for _p in (_REPO / "scripts" / "integration", _REPO / "scripts" / "live"):
    if str(_p) not in sys.path:
        sys.path.insert(0, str(_p))


@functools.lru_cache(maxsize=1)
def _not_a_git_checkout() -> str | None:
    """Why this tree is not a git checkout of its own (a ``git archive`` export, a copy without
    ``.git``, or a directory inside some other repository), or None when it is."""
    try:
        r = subprocess.run(["git", "-C", str(_REPO), "rev-parse", "--show-toplevel"],
                           capture_output=True, text=True, timeout=30)
    except (OSError, subprocess.TimeoutExpired) as e:
        return f"git cannot run here ({e})"
    if r.returncode != 0:
        return f"{_REPO} is not a git checkout (git rev-parse: {r.stderr.strip() or r.returncode})"
    if Path(r.stdout.strip()).resolve() != _REPO.resolve():
        return f"{_REPO} is not a git checkout of its own (git rev-parse found {r.stdout.strip()})"
    return None


def pytest_configure(config):
    config.addinivalue_line(
        "markers", "git_checkout: reads this repository's git history or index; skipped, with the "
                   "reason, in a tree that is not a git checkout")


def pytest_runtest_setup(item):
    if item.get_closest_marker("git_checkout") is not None:
        reason = _not_a_git_checkout()
        if reason:
            pytest.skip(f"needs a git checkout: {reason}")


@pytest.fixture(scope="session")
def _hermetic_lock_dir(tmp_path_factory):
    """The machine-wide lock dir (livetest.stack's) for this run alone. The integration session and
    compose locks live there, so a root test that drives a run, in process or through striim-test,
    would otherwise take a real stack's lock, and two runs of this suite on one machine would
    refuse each other."""
    return tmp_path_factory.mktemp("slt-locks")


@pytest.fixture(autouse=True)
def _hermetic_env(monkeypatch, _hermetic_lock_dir):
    for name in [n for n in os.environ if n.startswith(("SLT_", "INT_"))] + ["STRIIM_URL"]:
        monkeypatch.delenv(name, raising=False)
    from livetest import stack as _stack
    monkeypatch.setenv("SLT_LOCK_DIR", str(_hermetic_lock_dir))
    monkeypatch.setattr(_stack, "_LOCK_DIR", _hermetic_lock_dir)
    # No project manifest carried over from an earlier test (doctor and the CLI activate one in
    # process): example:/jar: roots resolve through the active project at call time.
    from livetest import layout as _layout, project as _project
    monkeypatch.setattr(_project, "_ACTIVE", None)
    _layout.set_manifest_roots(services=(), state=None)
    # Never a service's pre_up hook (it may fetch gigabytes), here or in a child.
    monkeypatch.setenv("SLT_PRE_UP", "0")
    from inttest import paths as int_paths
    from livetest import paths as live_paths
    for mod in (live_paths, int_paths):
        monkeypatch.setattr(mod, "dotenv_values", lambda env=None: {})
    # Docker free space: doctor and the build gate would otherwise ask the real daemon.
    from livetest import docker_disk
    monkeypatch.setattr(docker_disk, "vm_free_bytes", lambda run=None: (None, "hermetic test"))


@pytest.fixture(autouse=True)
def macos_data_dir(request):
    """On macOS the pip launcher keeps its data under ``$HOME`` and ignores ``XDG_DATA_HOME``, which
    the launcher tests isolate themselves with. Give each of them a private ``HOME`` whose
    ``Library/Application Support`` links to the test's ``xdg`` folder, so none writes to the user's
    own. A test that names its folder otherwise passes it to this and uses the path it returns.
    Elsewhere it changes nothing and returns the folder as it is."""
    if sys.platform != "darwin" or not request.module.__name__.startswith("test_launcher_"):
        yield lambda data_home: data_home
        return
    tmp_path = request.getfixturevalue("tmp_path")
    link = tmp_path / "mac-home" / "Library" / "Application Support"
    link.parent.mkdir(parents=True)

    def use(data_home: Path) -> Path:
        data_home.mkdir(exist_ok=True)
        link.unlink(missing_ok=True)
        link.symlink_to(data_home)
        return link

    use(tmp_path / "xdg")
    # Its own patcher: a test's monkeypatch.undo() must not bring the real HOME back.
    with pytest.MonkeyPatch.context() as mp:
        mp.setenv("HOME", str(tmp_path / "mac-home"))
        yield use
