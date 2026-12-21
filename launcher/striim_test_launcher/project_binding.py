"""Project manifest binding, .env/machine.env reading, installer digest, and write-path checks."""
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


def _machine_env_path(env: dict[str, str]) -> Path:
    """Mirror ``livetest.paths.machine_env_path(env)``."""
    raw = (env.get("SLT_MACHINE_ENV") or "").strip()
    if raw:
        return Path(raw).expanduser()
    config = (env.get("XDG_CONFIG_HOME") or "").strip()
    if not config:
        home = env.get("HOME") or str(Path.home())
        config = str(Path(home) / ".config")
    return Path(config).expanduser() / "striim-test" / "machine.env"


def _lane_key(key: str) -> bool:
    """Mirror ``livetest.paths.lane_key(key)``."""
    return (
        key in (
            "SLT_STACK_PREFIX", "INT_STACK_PREFIX", "STRIIM_URL", "CONSOLE_PORT",
            "PYTHON", "VIRTUAL_ENV", "MAVEN_OPTS", "XDG_CACHE_HOME", "GOLD_TARGETS",
            "SLT_FRAMEWORK_HOME", "SLT_PROJECT_ROOT", "SLT_LIVE_CASES", "SLT_INT_CASES",
            "SLT_SERVICES_DIR", "SLT_INT_SERVICES_DIR", "SLT_STATE_DIR",
        )
        or key.endswith(("_HOST_PORT", "_CLIENT_PORT"))
    )


def resolve_framework_dotenv(env: dict[str, str], cwd: Path | None = None) -> Path | None:
    """Resolve ``SLT_FRAMEWORK_DOTENV`` (process env only, mirroring ``livetest.paths.dotenv_path``)."""
    raw = (env.get("SLT_FRAMEWORK_DOTENV") or "").strip()
    if not raw:
        return None
    p = Path(raw).expanduser()
    if not p.is_absolute() and cwd is not None:
        p = cwd / p
    return p.resolve()


def effective_teradata_opt_in(
    env: dict[str, str],
    project_root: Path | None,
    cwd: Path | None = None,
) -> str:
    """Resolve effective ``SLT_TERADATA_JDBC`` across shell > project ``.env`` >
    ``SLT_FRAMEWORK_DOTENV`` > ``machine.env`` matching ``livetest.service_env.values``."""
    shell_val = (env.get("SLT_TERADATA_JDBC") or "").strip()
    if shell_val:
        return shell_val
    if project_root is not None:
        proj_val = (read_dotenv(project_root / ".env").get("SLT_TERADATA_JDBC") or "").strip()
        if proj_val:
            return proj_val
    clone_dotenv = resolve_framework_dotenv(env, cwd)
    if clone_dotenv is not None:
        clone_val = (read_dotenv(clone_dotenv).get("SLT_TERADATA_JDBC") or "").strip()
        if clone_val:
            return clone_val
    mpath = _machine_env_path(env)
    mach_vals = read_dotenv(mpath)
    if not _lane_key("SLT_TERADATA_JDBC"):
        mach_val = (mach_vals.get("SLT_TERADATA_JDBC") or "").strip()
        if mach_val:
            return mach_val
    return ""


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
    """Refuse any path that resolves inside the working copy, release dir, or installed payload."""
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


def effective_installer_digest(
    env: dict[str, str],
    cwd: Path,
    project_root: Path | None = None,
    *,
    teradata_opt_in: str | None = None,
    resolved_manifest: Path | None = None,
    packages_url_normalized: str | None = None,
    striim_version: str | None = None,
) -> str:
    """Digest of the effective Striim installer inputs that participate in the working-copy key."""
    manifest_raw = (env.get("SLT_STRIIM_DEPS_MANIFEST") or "").strip()
    url_raw = (
        packages_url_normalized
        if packages_url_normalized is not None
        else (env.get("SLT_STRIIM_PACKAGES_URL") or "").strip()
    )
    teradata_raw = (
        effective_teradata_opt_in(env, project_root, cwd)
        if teradata_opt_in is None
        else teradata_opt_in
    )
    version_raw = (
        (env.get("STRIIM_VERSION") or "").strip()
        if striim_version is None
        else striim_version
    )

    parts: list[str] = []
    if url_raw:
        url_sha = hashlib.sha256(url_raw.encode("utf-8")).hexdigest()
        parts.append(f"packages-url:{url_sha}:{version_raw}")
    elif resolved_manifest is not None:
        mpath = resolved_manifest.resolve()
        try:
            if mpath.is_file():
                msha = hashlib.sha256(mpath.read_bytes()).hexdigest()
                parts.append(f"manifest:{mpath}:{msha}")
            else:
                parts.append(f"manifest-missing:{mpath}")
        except OSError:
            parts.append(f"manifest-unreadable:{mpath}")
    elif manifest_raw:
        mpath = resolve_against(manifest_raw, cwd)
        try:
            if mpath.is_file():
                msha = hashlib.sha256(mpath.read_bytes()).hexdigest()
                parts.append(f"manifest:{mpath}:{msha}")
            else:
                parts.append(f"manifest-missing:{mpath}")
        except OSError:
            parts.append(f"manifest-unreadable:{mpath}")
    else:
        parts.append("none")

    # Normalize unset and "0" to the same disabled state; "1" or any other value gets its own key.
    td_key = "0" if teradata_raw in ("", "0") else teradata_raw
    parts.append(f"teradata:{td_key}")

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


def resolve_lock_dir(
    env: dict[str, str],
    cwd: Path,
    protected_roots: list[Path],
) -> str | None:
    """Resolve explicit ``SLT_LOCK_DIR`` against caller cwd, refuse protected targets, and
    return the absolute path to export (or ``None`` when unset)."""
    if "SLT_LOCK_DIR" not in env:
        return None
    raw = (env.get("SLT_LOCK_DIR") or "").strip()
    target = resolve_against(raw, cwd) if raw else cwd.resolve()
    check_not_protected(target, "SLT_LOCK_DIR", protected_roots)
    return str(target)


def check_lock_dir(env: dict[str, str], cwd: Path, protected_roots: list[Path]) -> None:
    """Refuse an explicit ``SLT_LOCK_DIR`` that resolves inside protected launcher/working trees."""
    resolve_lock_dir(env, cwd, protected_roots)


def _scan_symlinks_within_depth(
    root: Path,
    label: str,
    protected_roots: list[Path],
    *,
    max_depth: int = 2,
) -> None:
    """Refuse any symlink at ``root`` or within ``max_depth`` levels below it that resolves
    into a protected root (``followlinks=False``). Legitimate external targets remain allowed."""
    check_not_protected(root, label, protected_roots)
    if not root.is_dir():
        return

    def _walk(current: Path, rel_label: str, depth: int) -> None:
        if depth > max_depth:
            return
        try:
            with os.scandir(current) as it:
                entries = list(it)
        except OSError as exc:
            raise LauncherError(f"cannot inspect {rel_label} ({current}): {exc}") from exc
        for entry in entries:
            entry_path = Path(entry.path)
            entry_label = f"{rel_label}/{entry.name}"
            if entry.is_symlink():
                check_not_protected(entry_path, entry_label, protected_roots)
            elif depth < max_depth and entry.is_dir(follow_symlinks=False):
                _walk(entry_path, entry_label, depth + 1)

    _walk(root, label, 1)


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


def check_write_locations(
    env: dict[str, str],
    cwd: Path,
    bound: BoundProject | None,
    protected_roots: list[Path],
    *,
    check_state_children: bool = True,
) -> None:
    """Validate effective framework write directories (including existing links below ``.state``
    and ``SLT_LOCK_DIR``) before dispatch. Legitimate external targets stay allowed."""
    check_lock_dir(env, cwd, protected_roots)
    if bound is None:
        return
    check_not_protected(bound.root, "project root", protected_roots)
    check_not_protected(bound.state_dir, "stateDir", protected_roots)
    check_state_dir_overrides(env, cwd, bound.root, protected_roots)

    if check_state_children:
        raw_state = bound.root / ".state"
        _scan_symlinks_within_depth(raw_state, "stateDir", protected_roots, max_depth=2)
        # Resolve effective lifecycle/ledgers independently (even across an external lifecycle link).
        check_not_protected(
            raw_state / "lifecycle" / "ledgers",
            "stateDir/lifecycle/ledgers",
            protected_roots,
        )

    # Check default .local-evidence location when records aren't explicitly off.
    raw_rec = (env.get("SLT_CASE_RECORDS") or "").strip()
    if raw_rec.lower() not in _OFF_VALUES:
        if raw_rec:
            check_not_protected(resolve_against(raw_rec, cwd), "SLT_CASE_RECORDS", protected_roots)
        else:
            _scan_symlinks_within_depth(
                bound.root / ".local-evidence", ".local-evidence", protected_roots, max_depth=1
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
    check_not_protected(project_root / ".local-evidence", ".local-evidence", protected_roots)
    check_not_protected(default, "default SLT_CASE_RECORDS", protected_roots)
    return str(default)
