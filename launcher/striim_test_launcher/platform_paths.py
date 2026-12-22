"""Platform guards and user-data directory layout for launcher working copies."""
from __future__ import annotations

import hashlib
import json
import os
import re
import sys
from pathlib import Path

from striim_test_launcher.errors import LauncherError

_SLUG_RE = re.compile(r"[^A-Za-z0-9._-]+")
_DIGEST12_RE = re.compile(r"^[0-9a-f]{12,}$")


def check_supported_platform(platform: str | None = None, os_name: str | None = None) -> None:
    """Refuse native Windows (the framework relies on pwd, fcntl, and POSIX process groups)."""
    plat = sys.platform if platform is None else platform
    name = os.name if os_name is None else os_name
    if plat == "win32" or plat.startswith("win") or name == "nt":
        raise LauncherError(
            "native Windows is not supported by striim-test (the framework requires POSIX "
            "process groups, fcntl, and pwd); run under Linux, WSL2, or macOS"
        )


def check_python_version(version_info=None) -> None:
    """Require Python 3.12+ (matching pyproject.toml requires-python)."""
    info = sys.version_info if version_info is None else version_info
    if tuple(info[:2]) < (3, 12):
        raise LauncherError(
            f"striim-test requires Python 3.12 or later, but {sys.executable} is "
            f"{info[0]}.{info[1]}"
        )


def user_data_root(env: dict[str, str] | None = None, *, platform: str | None = None) -> Path:
    """Per-user data directory holding side-by-side framework releases and working copies.

    - Linux / POSIX: ``${XDG_DATA_HOME:-~/.local/share}/striim-test``
    - macOS: ``~/Library/Application Support/striim-test``
    """
    e = os.environ if env is None else env
    plat = sys.platform if platform is None else platform
    check_supported_platform(platform=plat, os_name="posix" if plat != "win32" else "nt")
    home = Path(e.get("HOME") or str(Path.home())).expanduser()
    if plat == "darwin":
        base = home / "Library" / "Application Support"
    else:
        xdg = (e.get("XDG_DATA_HOME") or "").strip()
        base = Path(xdg).expanduser() if xdg else (home / ".local" / "share")
    if not base.is_absolute():
        raise LauncherError(f"XDG_DATA_HOME={str(base)!r} must be an absolute path")
    return base / "striim-test"


def release_root(
    version: str,
    release_digest: str,
    env: dict[str, str] | None = None,
    *,
    platform: str | None = None,
) -> Path:
    """``<data_root>/<version>+<digest12>``."""
    digest = release_digest.lower()
    if not _DIGEST12_RE.fullmatch(digest):
        raise LauncherError(f"invalid release digest: {release_digest!r}")
    if not version or "/" in version or "\\" in version or ".." in version:
        raise LauncherError(f"invalid release version: {version!r}")
    return user_data_root(env, platform=platform) / f"{version}+{digest[:12]}"


def project_key(
    canonical_project_dir: Path | str,
    release_digest: str,
    installer_digest: str,
) -> str:
    """Deterministic key for (canonical project manifest dir, release digest, installer digest)."""
    canonical = str(canonical_project_dir)
    payload = json.dumps(
        {
            "installerDigest": installer_digest,
            "projectDir": canonical,
            "releaseDigest": release_digest.lower(),
        },
        sort_keys=True,
        separators=(",", ":"),
    ).encode("utf-8")
    digest = hashlib.sha256(payload).hexdigest()[:16]
    leaf = Path(canonical).name or "project"
    slug = _SLUG_RE.sub("_", leaf).strip("._-")[:32] or "project"
    return f"{slug}-{digest}"


def working_copy_paths(
    version: str,
    release_digest: str,
    key: str,
    env: dict[str, str] | None = None,
    *,
    platform: str | None = None,
) -> tuple[Path, Path, Path]:
    """Return ``(release_dir, work_dir, lease_file)`` for ``key``."""
    rel_dir = release_root(version, release_digest, env, platform=platform)
    work_dir = rel_dir / "work" / key
    lease_file = rel_dir / "leases" / f"{key}.lock"
    return rel_dir, work_dir, lease_file
