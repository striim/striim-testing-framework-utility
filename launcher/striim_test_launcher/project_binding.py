"""Project manifest binding, .env reading, installer digest, and path safety checks."""
from __future__ import annotations

import hashlib
import os
import re
from dataclasses import dataclass
from pathlib import Path

import yaml

from striim_test_launcher.errors import LauncherError

_OFF_VALUES = frozenset({"off", "0", "false", "no"})


@dataclass(frozen=True)
class BoundProject:
    manifest: Path
    root: Path
    state_dir: Path


def read_dotenv(path: Path) -> dict[str, str]:
    """Parse ``KEY=VALUE`` pairs matching ``livetest.paths.read_dotenv`` dialect."""
    try:
        text = Path(path).read_text(encoding="utf-8-sig")
    except (FileNotFoundError, IsADirectoryError, NotADirectoryError, PermissionError, OSError):
        return {}
    out: dict[str, str] = {}
    for raw in text.splitlines():
        line = raw.strip()
        if not line or line.startswith("#"):
            continue
        if line.startswith("export") and line[6:7].isspace():
            line = line[6:].lstrip()
        key, sep, value = line.partition("=")
        key, value = key.strip(), value.strip()
        if not sep or not key:
            continue
        if value[:1] in ('"', "'") and value.find(value[0], 1) > 0:
            value = value[1 : value.index(value[0], 1)]
        else:
            value = re.split(r"\s#", value, maxsplit=1)[0].rstrip()
        out[key] = value
    return out


def resolve_against(raw: str, base: Path) -> Path:
    p = Path(raw).expanduser()
    if not p.is_absolute():
        p = base / p
    return p.resolve()


def is_within(candidate: Path, protected: Path) -> bool:
    cand = candidate.resolve()
    prot = protected.resolve()
    return cand == prot or prot in cand.parents


def check_not_protected(path: Path, label: str, protected_roots: list[Path]) -> None:
    """Refuse any path that lands inside the working copy, release dir, or installed payload."""
    resolved = path.resolve()
    for root in protected_roots:
        if is_within(resolved, root):
            raise LauncherError(
                f"{label} ({resolved}) must not point inside the launcher working copy "
                f"or installed package data ({root.resolve()})"
            )


def bind_project(
    raw_targets: str | None,
    env: dict[str, str],
    cwd: Path,
) -> BoundProject:
    """Resolve and validate the required project manifest (``--targets`` or ``GOLD_TARGETS``).

    Requires literal ``stateDir: .state`` so every tier writes state under ``<project>/.state``.
    """
    if raw_targets is not None and raw_targets.strip():
        raw = raw_targets.strip()
        source = "--targets"
    else:
        raw = (env.get("GOLD_TARGETS") or "").strip()
        source = "GOLD_TARGETS"
    if not raw:
        raise LauncherError(
            "--targets <path> or GOLD_TARGETS is required; pass your project's "
            "gold-targets.yaml manifest"
        )

    manifest = resolve_against(raw, cwd)
    if not manifest.is_file():
        raise LauncherError(
            f"project manifest not found: {raw!r} (from {source}, resolved to {manifest})"
        )

    try:
        doc = yaml.safe_load(manifest.read_text(encoding="utf-8"))
    except (OSError, UnicodeDecodeError, yaml.YAMLError) as exc:
        raise LauncherError(f"cannot read project manifest {manifest}: {exc}") from exc

    if not isinstance(doc, dict):
        raise LauncherError(f"project manifest {manifest} must be a YAML mapping")

    state_dir_raw = doc.get("stateDir")
    if not isinstance(state_dir_raw, str) or state_dir_raw != ".state":
        raise LauncherError(
            f"project manifest {manifest} must set `stateDir: .state` literally "
            f"(got {state_dir_raw!r})"
        )

    root = manifest.parent.resolve()
    return BoundProject(manifest=manifest, root=root, state_dir=(root / ".state").resolve())


def effective_installer_digest(env: dict[str, str], cwd: Path) -> str:
    """Digest of the effective Striim installer inputs that participate in the working-copy key."""
    manifest_raw = (env.get("SLT_STRIIM_DEPS_MANIFEST") or "").strip()
    url_raw = (env.get("SLT_STRIIM_PACKAGES_URL") or "").strip()
    teradata_raw = (env.get("SLT_TERADATA_JDBC") or "").strip()
    version_raw = (env.get("STRIIM_VERSION") or "").strip()

    parts: list[str] = []
    if manifest_raw:
        mpath = resolve_against(manifest_raw, cwd)
        try:
            if mpath.is_file():
                msha = hashlib.sha256(mpath.read_bytes()).hexdigest()
                parts.append(f"manifest:{mpath}:{msha}")
            else:
                parts.append(f"manifest-missing:{mpath}")
        except OSError:
            parts.append(f"manifest-unreadable:{mpath}")
    elif url_raw:
        parts.append(f"packages-url:{url_raw}:{version_raw}")
    else:
        parts.append("none")

    if teradata_raw:
        parts.append(f"teradata:{teradata_raw}")

    return hashlib.sha256("\n".join(parts).encode("utf-8")).hexdigest()


def check_framework_home_conflict(
    env: dict[str, str],
    cwd: Path,
    project_root: Path | None,
    work_dir: Path,
) -> None:
    """Refuse a caller-supplied ``SLT_FRAMEWORK_HOME`` (in env or project ``.env``) that
    points anywhere other than this working copy, BEFORE overwriting it for the child."""
    allowed = {work_dir.resolve(), (work_dir / "scripts").resolve()}

    env_val = (env.get("SLT_FRAMEWORK_HOME") or "").strip()
    if env_val:
        resolved = resolve_against(env_val, cwd)
        if resolved not in allowed:
            raise LauncherError(
                f"conflicting SLT_FRAMEWORK_HOME={env_val!r} (set in environment, resolved to "
                f"{resolved}); unset SLT_FRAMEWORK_HOME when running the pip-installed "
                f"striim-test (working copy is {work_dir})"
            )

    if project_root is not None:
        dotenv_path = project_root / ".env"
        dotenv_val = (read_dotenv(dotenv_path).get("SLT_FRAMEWORK_HOME") or "").strip()
        if dotenv_val:
            resolved = resolve_against(dotenv_val, project_root)
            if resolved not in allowed:
                raise LauncherError(
                    f"conflicting SLT_FRAMEWORK_HOME={dotenv_val!r} (set in {dotenv_path}, "
                    f"resolved to {resolved}); remove SLT_FRAMEWORK_HOME from {dotenv_path} "
                    f"when running the pip-installed striim-test (working copy is {work_dir})"
                )


def check_state_dir_overrides(
    env: dict[str, str],
    cwd: Path,
    project_root: Path,
    protected_roots: list[Path],
) -> None:
    """Refuse any explicit ``SLT_STATE_DIR`` (env or project ``.env``) inside protected roots."""
    env_val = (env.get("SLT_STATE_DIR") or "").strip()
    if env_val:
        check_not_protected(resolve_against(env_val, cwd), "SLT_STATE_DIR", protected_roots)
    dotenv_path = project_root / ".env"
    dotenv_val = (read_dotenv(dotenv_path).get("SLT_STATE_DIR") or "").strip()
    if dotenv_val:
        check_not_protected(
            resolve_against(dotenv_val, project_root),
            f"SLT_STATE_DIR (in {dotenv_path})",
            protected_roots,
        )


def resolve_case_records(
    env: dict[str, str],
    cwd: Path,
    project_root: Path,
    protected_roots: list[Path],
) -> str:
    """Resolve ``SLT_CASE_RECORDS`` against caller cwd (defaulting to ``<project>/.local-evidence/case-records``)
    and refuse any path inside protected roots."""
    raw = (env.get("SLT_CASE_RECORDS") or "").strip()
    if raw.lower() in _OFF_VALUES:
        return raw
    if raw:
        resolved = resolve_against(raw, cwd)
        check_not_protected(resolved, "SLT_CASE_RECORDS", protected_roots)
        return str(resolved)
    default = (project_root / ".local-evidence" / "case-records").resolve()
    check_not_protected(default, "default SLT_CASE_RECORDS", protected_roots)
    return str(default)
