"""Working-copy generations, ``striim-test repair``, and ``striim-test cleanup``."""
from __future__ import annotations

import json
import os
import re
import secrets
import shutil
import stat
import subprocess
from dataclasses import dataclass
from pathlib import Path

from striim_test_launcher.errors import LauncherError
from striim_test_launcher.inventory import (
    ReleaseBundle,
    extract_working_copy,
    verify_working_copy,
)
from striim_test_launcher.platform_paths import user_data_root

GENERATION_SCHEMA_VERSION = 1
GENERATIONS_DIRNAME = "generations"
DEFAULT_DOCKER_TIMEOUT_S = 15.0
DOCKER_TIMEOUT_ENV = "STRIIM_TEST_DOCKER_TIMEOUT"

_GEN_SUFFIX_RE = re.compile(r"^(?P<key>.+)\.g(?P<num>[1-9]\d*)$")
_STAGING_RE = re.compile(r"^\.staging-(?P<work>.+)-(?P<pid>\d+)-(?P<tok>[0-9a-f]{12})$")
_RELEASE_DIR_RE = re.compile(r"^[^/\\]+\+[0-9a-f]{12}$")
_INSPECT_BATCH_SIZE = 100


@dataclass(frozen=True)
class RepairResult:
    project_root: Path
    previous_path: Path
    previous_status: str
    active_path: Path
    generation: int


@dataclass(frozen=True)
class CleanupAction:
    path: Path
    action: str  # "removed" | "would_remove" | "skipped"
    reason: str = ""


def check_no_symlink_ancestors(rel_dir: Path) -> None:
    """Refuse symlinks at ``striim-test/``, ``rel_dir``, or its managed subdirectories."""
    to_check: list[Path] = []
    if rel_dir.parent.name == "striim-test":
        to_check.append(rel_dir.parent)
    to_check.extend(
        [
            rel_dir,
            rel_dir / "work",
            rel_dir / "leases",
            rel_dir / GENERATIONS_DIRNAME,
        ]
    )
    for p in to_check:
        if p.is_symlink():
            raise LauncherError(
                f"launcher managed directory {p} must not be a symlink; remove the symlink first"
            )


def generation_file(rel_dir: Path, key: str) -> Path:
    return rel_dir / GENERATIONS_DIRNAME / f"{key}.json"


def _parse_work_name(name: str) -> tuple[str, int]:
    """Return ``(base_key, generation_number)`` for a working-copy directory name."""
    m = _GEN_SUFFIX_RE.fullmatch(name)
    if m:
        return m.group("key"), int(m.group("num"))
    return name, 0


def _parse_staging_key(name: str) -> str | None:
    m = _STAGING_RE.fullmatch(name)
    if not m:
        return None
    key, _ = _parse_work_name(m.group("work"))
    return key


def read_active_generation(rel_dir: Path, key: str) -> tuple[int, Path]:
    """Return ``(generation, active_work_dir)`` for ``key`` inside ``rel_dir``.

    Generation 0 is ``rel_dir / "work" / key`` when no pointer file exists yet.
    """
    gen_dir = rel_dir / GENERATIONS_DIRNAME
    if gen_dir.is_symlink():
        raise LauncherError(
            f"launcher generations directory {gen_dir} must not be a symlink; remove the symlink"
        )
    gen_path = generation_file(rel_dir, key)
    if gen_path.is_symlink():
        raise LauncherError(
            f"generation pointer {gen_path} must not be a symlink; remove the symlink"
        )
    if not gen_path.exists():
        return 0, rel_dir / "work" / key

    try:
        st = gen_path.lstat()
    except OSError as exc:
        raise LauncherError(
            f"cannot inspect generation pointer {gen_path}: {exc}. Run `striim-test repair`"
        ) from exc
    if not stat.S_ISREG(st.st_mode) or st.st_nlink != 1:
        raise LauncherError(
            f"generation pointer {gen_path} must be a regular unshared file. "
            f"Run `striim-test repair`"
        )
    try:
        doc = json.loads(gen_path.read_text(encoding="utf-8"))
    except (OSError, UnicodeDecodeError, ValueError) as exc:
        raise LauncherError(
            f"corrupt generation pointer {gen_path}: {exc}. Run `striim-test repair`"
        ) from exc

    if not isinstance(doc, dict) or doc.get("schemaVersion") != GENERATION_SCHEMA_VERSION:
        raise LauncherError(
            f"unsupported generation pointer schema in {gen_path}. Run `striim-test repair`"
        )
    gen_num = doc.get("generation")
    active = doc.get("active")
    if (
        doc.get("key") != key
        or type(gen_num) is not int
        or gen_num < 1
        or active != f"{key}.g{gen_num}"
    ):
        raise LauncherError(
            f"invalid generation pointer metadata in {gen_path}. Run `striim-test repair`"
        )
    return gen_num, rel_dir / "work" / active


def write_active_generation(rel_dir: Path, key: str, generation: int) -> Path:
    """Atomically record ``generation`` (>= 1) as the active working copy for ``key``."""
    if generation < 1:
        raise LauncherError(f"generation must be >= 1, got {generation}")
    check_no_symlink_ancestors(rel_dir)
    gen_dir = rel_dir / GENERATIONS_DIRNAME
    gen_dir.mkdir(parents=True, exist_ok=True)
    dest = generation_file(rel_dir, key)
    if dest.is_symlink():
        raise LauncherError(f"generation pointer {dest} must not be a symlink")

    payload = (
        json.dumps(
            {
                "active": f"{key}.g{generation}",
                "generation": generation,
                "key": key,
                "schemaVersion": GENERATION_SCHEMA_VERSION,
            },
            indent=2,
            sort_keys=True,
        )
        + "\n"
    ).encode("utf-8")
    tmp = gen_dir / f".{key}.json.tmp-{os.getpid()}-{secrets.token_hex(4)}"
    nofollow = getattr(os, "O_NOFOLLOW", 0)
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_EXCL | nofollow, 0o644)
    try:
        with os.fdopen(fd, "wb") as fh:
            fh.write(payload)
            fh.flush()
            os.fsync(fh.fileno())
        os.replace(tmp, dest)
    except BaseException:
        try:
            if tmp.is_symlink() or tmp.exists():
                tmp.unlink()
        except OSError:
            pass
        raise
    return dest


def _allocate_next_generation(rel_dir: Path, key: str, current_gen: int | None) -> tuple[int, Path]:
    work_root = rel_dir / "work"
    existing_gens: list[int] = []
    has_gen0 = False
    if work_root.is_dir() and not work_root.is_symlink():
        try:
            with os.scandir(work_root) as it:
                for entry in it:
                    if entry.name == key:
                        has_gen0 = True
                        existing_gens.append(0)
                    else:
                        m = _GEN_SUFFIX_RE.fullmatch(entry.name)
                        if m and m.group("key") == key:
                            existing_gens.append(int(m.group("num")))
        except OSError as exc:
            raise LauncherError(f"cannot inspect working copies under {work_root}: {exc}") from exc

    if current_gen is None or has_gen0 or existing_gens:
        max_seen = max([current_gen or 0, *existing_gens])
        next_gen = max_seen + 1
        while True:
            cand = work_root / f"{key}.g{next_gen}"
            if not cand.exists() and not cand.is_symlink():
                return next_gen, cand
            next_gen += 1
    return 0, work_root / key


def repair_working_copy(
    rel_dir: Path,
    key: str,
    bundle: ReleaseBundle,
    project_root: Path,
) -> RepairResult:
    """Build a fresh generation beside the old working copy. Caller must hold the exclusive lease.

    Never edits or deletes the previous working copy and never touches project state.
    """
    check_no_symlink_ancestors(rel_dir)
    gen_path = generation_file(rel_dir, key)
    if gen_path.is_symlink():
        raise LauncherError(
            f"generation pointer {gen_path} must not be a symlink; remove the symlink"
        )

    prev_gen: int | None
    try:
        prev_gen, prev_path = read_active_generation(rel_dir, key)
    except LauncherError:
        prev_gen = None
        prev_path = rel_dir / "work" / key
        prev_status = "corrupt generation metadata"
    else:
        if prev_path.is_symlink():
            prev_status = "symlink"
        elif not prev_path.exists():
            prev_status = "missing"
        else:
            try:
                verify_working_copy(prev_path, bundle, allow_generated=True)
                prev_status = "intact"
            except LauncherError:
                prev_status = "mismatch"

    next_gen, new_work_dir = _allocate_next_generation(rel_dir, key, prev_gen)
    extract_working_copy(bundle, new_work_dir)
    if next_gen > 0:
        write_active_generation(rel_dir, key, next_gen)
    return RepairResult(
        project_root=project_root,
        previous_path=prev_path,
        previous_status=prev_status,
        active_path=new_work_dir,
        generation=next_gen,
    )


# --- Docker container reference detection (fail-closed, bounded timeouts) -------------------

def docker_timeout(env: dict[str, str] | None = None) -> float:
    e = os.environ if env is None else env
    raw = (e.get(DOCKER_TIMEOUT_ENV) or "").strip()
    if not raw:
        return DEFAULT_DOCKER_TIMEOUT_S
    try:
        value = float(raw)
    except ValueError as exc:
        raise LauncherError(
            f"{DOCKER_TIMEOUT_ENV}={raw!r} must be a positive number of seconds"
        ) from exc
    if value <= 0 or value != value or value == float("inf"):
        raise LauncherError(
            f"{DOCKER_TIMEOUT_ENV}={raw!r} must be a finite positive number of seconds"
        )
    return value


def _path_variants(raw: str) -> list[Path]:
    """Return lexical-normalized and realpath-resolved variants of an absolute host path."""
    cleaned = raw.strip()
    if not cleaned.startswith("/"):
        return []
    lex = Path(os.path.normpath(cleaned))
    variants = [lex]
    try:
        res = lex.resolve(strict=False)
        if res != lex:
            variants.append(res)
    except OSError:
        pass
    return variants


def _extract_container_host_paths(container: dict) -> list[Path]:
    """Extract all host paths referenced by a container via mounts, binds, or Compose labels."""
    paths: list[Path] = []
    mounts = container.get("Mounts")
    if isinstance(mounts, list):
        for m in mounts:
            if isinstance(m, dict):
                src = m.get("Source")
                if isinstance(src, str) and src.startswith("/"):
                    paths.extend(_path_variants(src))

    host_cfg = container.get("HostConfig")
    if isinstance(host_cfg, dict):
        hc_mounts = host_cfg.get("Mounts")
        if isinstance(hc_mounts, list):
            for m in hc_mounts:
                if isinstance(m, dict):
                    src = m.get("Source")
                    if isinstance(src, str) and src.startswith("/"):
                        paths.extend(_path_variants(src))
        binds = host_cfg.get("Binds")
        if isinstance(binds, list):
            for entry in binds:
                if isinstance(entry, str) and entry.startswith("/"):
                    host_part = entry.split(":", 1)[0]
                    if host_part.startswith("/"):
                        paths.extend(_path_variants(host_part))

    cfg = container.get("Config")
    if isinstance(cfg, dict):
        labels = cfg.get("Labels")
        if isinstance(labels, dict):
            wdir = labels.get("com.docker.compose.project.working_dir")
            if isinstance(wdir, str) and wdir.startswith("/"):
                paths.extend(_path_variants(wdir))
            cfiles = labels.get("com.docker.compose.project.config_files")
            if isinstance(cfiles, str):
                for item in cfiles.split(","):
                    item = item.strip()
                    if item.startswith("/"):
                        paths.extend(_path_variants(item))
    return paths


def list_container_references(env: dict[str, str]) -> list[tuple[str, list[Path]]]:
    """Query Docker for all containers (running and stopped) and return ``[(id, [paths])]``.

    Fails closed with ``LauncherError`` (exit 2) if ``docker`` is missing, fails, returns
    unexpected output, or times out.
    """
    timeout = docker_timeout(env)
    try:
        ps = subprocess.run(
            ["docker", "ps", "-aq", "--no-trunc"],
            env=env,
            stdin=subprocess.DEVNULL,
            capture_output=True,
            text=True,
            timeout=timeout,
        )
    except FileNotFoundError as exc:
        raise LauncherError(
            f"cannot determine Docker container references (docker CLI not found: {exc}); "
            "deleting nothing"
        ) from exc
    except subprocess.TimeoutExpired as exc:
        raise LauncherError(
            f"cannot determine Docker container references (docker ps timed out after "
            f"{timeout:g}s); deleting nothing"
        ) from exc
    except OSError as exc:
        raise LauncherError(
            f"cannot determine Docker container references (failed to invoke docker: {exc}); "
            "deleting nothing"
        ) from exc

    if ps.returncode != 0:
        detail = (ps.stderr or ps.stdout or "").strip().splitlines()
        summary = detail[0] if detail else f"exit {ps.returncode}"
        raise LauncherError(
            f"cannot determine Docker container references (docker ps failed: {summary}); "
            "deleting nothing"
        )

    ids = [line.strip() for line in ps.stdout.splitlines() if line.strip()]
    if not ids:
        return []

    refs: list[tuple[str, list[Path]]] = []
    for i in range(0, len(ids), _INSPECT_BATCH_SIZE):
        batch = ids[i : i + _INSPECT_BATCH_SIZE]
        try:
            insp = subprocess.run(
                ["docker", "inspect", "--type", "container", "--", *batch],
                env=env,
                stdin=subprocess.DEVNULL,
                capture_output=True,
                text=True,
                timeout=timeout,
            )
        except subprocess.TimeoutExpired as exc:
            raise LauncherError(
                f"cannot determine Docker container references (docker inspect timed out after "
                f"{timeout:g}s); deleting nothing"
            ) from exc
        except OSError as exc:
            raise LauncherError(
                f"cannot determine Docker container references (docker inspect error: {exc}); "
                "deleting nothing"
            ) from exc

        if insp.returncode != 0:
            detail = (insp.stderr or insp.stdout or "").strip().splitlines()
            summary = detail[0] if detail else f"exit {insp.returncode}"
            raise LauncherError(
                f"cannot determine Docker container references (docker inspect failed: {summary}); "
                "deleting nothing"
            )

        try:
            parsed = json.loads(insp.stdout)
        except ValueError as exc:
            raise LauncherError(
                f"cannot determine Docker container references (malformed docker inspect JSON: "
                f"{exc}); deleting nothing"
            ) from exc
        if not isinstance(parsed, list) or len(parsed) != len(batch):
            raise LauncherError(
                "cannot determine Docker container references (unexpected docker inspect response); "
                "deleting nothing"
            )
        for item in parsed:
            if not isinstance(item, dict):
                raise LauncherError(
                    "cannot determine Docker container references (invalid container record); "
                    "deleting nothing"
                )
            cid = str(item.get("Id") or "unknown")
            refs.append((cid, _extract_container_host_paths(item)))

    return refs


def _find_referencing_container(
    candidate: Path,
    container_refs: list[tuple[str, list[Path]]],
) -> str | None:
    """Return short container ID if any container mount/bind/label overlaps ``candidate``."""
    cand_variants = _path_variants(str(candidate))
    for cid, ref_paths in container_refs:
        for rp in ref_paths:
            for cv in cand_variants:
                if rp == cv or cv in rp.parents or rp in cv.parents:
                    return cid[:12]
    return None


# --- Lease probing and confined deletion for cleanup ----------------------------------------

def _probe_lease(lock_path: Path) -> tuple[bool, dict]:
    """Non-blocking check whether ``lock_path`` is held, without creating files."""
    import fcntl
    from striim_test_launcher.lease import _read_holder

    if lock_path.parent.is_symlink():
        raise LauncherError(f"lease directory {lock_path.parent} is a symlink; refusing to follow it")
    if lock_path.is_symlink():
        raise LauncherError(f"lease file {lock_path} is a symlink; refusing to follow it")
    if not lock_path.exists():
        return False, {}
    nofollow = getattr(os, "O_NOFOLLOW", 0)
    try:
        fd = os.open(lock_path, os.O_RDONLY | nofollow)
    except FileNotFoundError:
        return False, {}
    except OSError as exc:
        raise LauncherError(f"cannot inspect lease {lock_path}: {exc}") from exc
    try:
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
            return False, {}
        except BlockingIOError:
            return True, _read_holder(fd)
    finally:
        try:
            os.close(fd)
        except OSError:
            pass


def _try_acquire_lease_nowait(lock_path: Path, work_dir: Path):
    """Attempt non-blocking exclusive lease acquisition for cleanup."""
    import fcntl
    from striim_test_launcher.lease import WorkingCopyLease, _read_holder, _utc_now

    parent = lock_path.parent
    if parent.is_symlink():
        raise LauncherError(f"lease directory {parent} is a symlink; refusing to follow it")
    parent.mkdir(parents=True, exist_ok=True)
    if lock_path.is_symlink():
        raise LauncherError(f"lease file {lock_path} is a symlink; refusing to follow it")

    nofollow = getattr(os, "O_NOFOLLOW", 0)
    try:
        fd = os.open(lock_path, os.O_RDWR | os.O_CREAT | nofollow, 0o600)
    except OSError as exc:
        raise LauncherError(f"cannot open lease {lock_path}: {exc}") from exc

    try:
        fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except BlockingIOError:
        holder = _read_holder(fd)
        try:
            os.close(fd)
        except OSError:
            pass
        return None, holder
    except BaseException:
        try:
            os.close(fd)
        except OSError:
            pass
        raise

    return WorkingCopyLease(lock_path, fd, work_dir, _utc_now(), "cleanup"), {}


def _format_lease_holder(holder: dict) -> str:
    pid = holder.get("pid", "unknown")
    started = holder.get("started", "unknown")
    return f"leased by pid {pid}, started {started}"


def _any_release_lease_held(rel_dir: Path) -> tuple[bool, dict]:
    """Return ``(True, holder)`` if any lease file under ``rel_dir/leases`` is currently locked."""
    leases_dir = rel_dir / "leases"
    if leases_dir.is_symlink():
        return True, {"pid": "symlink", "started": "unknown"}
    if not leases_dir.is_dir():
        return False, {}
    try:
        entries = sorted(os.scandir(leases_dir), key=lambda e: e.name)
    except OSError:
        return True, {"pid": "unreadable", "started": "unknown"}
    for entry in entries:
        if not entry.name.endswith(".lock"):
            continue
        p = Path(entry.path)
        if p.is_symlink():
            return True, {"pid": "symlink", "started": "unknown"}
        held, holder = _probe_lease(p)
        if held:
            return True, holder
    return False, {}


def _assert_real_dir_strictly_within(target: Path, data_root: Path, data_root_real: Path) -> None:
    """Confirm ``target`` and every component from ``data_root`` down is a real directory
    strictly inside ``data_root_real`` (never a symlink and never escaping ``data_root``)."""
    if data_root.is_symlink():
        raise LauncherError(f"launcher data directory {data_root} must not be a symlink")
    try:
        rel_parts = target.relative_to(data_root).parts
    except ValueError as exc:
        raise LauncherError(
            f"refusing to delete {target}: path is outside launcher data dir {data_root}"
        ) from exc
    if not rel_parts:
        raise LauncherError(f"refusing to delete launcher data root {data_root}")

    cur = data_root
    for part in rel_parts:
        cur = cur / part
        if cur.is_symlink():
            raise LauncherError(f"refusing to traverse or delete symlink {cur}")

    st = target.lstat()
    if not stat.S_ISDIR(st.st_mode):
        raise LauncherError(f"refusing to remove non-directory {target}")
    target_real = target.resolve()
    if data_root_real not in target_real.parents:
        raise LauncherError(
            f"refusing to delete {target}: resolved path {target_real} escapes {data_root_real}"
        )


def _safe_rmtree_within(target: Path, data_root: Path, data_root_real: Path) -> None:
    """Recursively delete ``target`` strictly inside ``data_root`` without following symlinks."""
    _assert_real_dir_strictly_within(target, data_root, data_root_real)
    target_real = target.resolve()

    def _onexc(func, path_str, exc):
        p = Path(path_str)
        if p.is_symlink():
            raise exc
        try:
            p_real = p.resolve(strict=False)
        except OSError:
            raise exc
        if p_real != target_real and target_real not in p_real.parents:
            raise exc
        if data_root_real not in p_real.parents:
            raise exc
        parent = p.parent
        if not parent.is_symlink():
            parent_real = parent.resolve(strict=False)
            if (parent_real == target_real or target_real in parent_real.parents) and (
                data_root_real in parent_real.parents
            ):
                try:
                    os.chmod(parent, 0o700)
                except OSError:
                    pass
        try:
            st = os.lstat(p)
            if stat.S_ISDIR(st.st_mode):
                os.chmod(p, 0o700)
            elif stat.S_ISREG(st.st_mode):
                os.chmod(p, 0o600)
        except OSError:
            pass
        func(path_str)

    shutil.rmtree(target, onexc=_onexc)


def _is_candidate_still_inactive(rel_dir: Path, name: str, key: str) -> bool:
    """Re-verify under lease that ``name`` in the current release is not the active generation."""
    gen_path = generation_file(rel_dir, key)
    if gen_path.is_symlink():
        return False
    if not gen_path.exists():
        _, gen_num = _parse_work_name(name)
        return gen_num >= 1
    try:
        _, active_path = read_active_generation(rel_dir, key)
    except LauncherError:
        return False
    return active_path.name != name


def _try_remove_empty_old_release(
    rel_dir: Path,
    data_root: Path,
    data_root_real: Path,
    container_refs: list[tuple[str, list[Path]]],
) -> bool:
    """Remove an old release directory once its ``work/`` dir is empty and unreferenced/unleased."""
    if rel_dir.is_symlink() or not rel_dir.is_dir():
        return False
    if _find_referencing_container(rel_dir, container_refs) is not None:
        return False
    allowed_children = {"work", "leases", GENERATIONS_DIRNAME}
    try:
        top_entries = list(os.scandir(rel_dir))
    except OSError:
        return False
    for entry in top_entries:
        if entry.is_symlink() or entry.name not in allowed_children:
            return False

    work_dir = rel_dir / "work"
    if work_dir.exists():
        if work_dir.is_symlink() or not work_dir.is_dir():
            return False
        try:
            with os.scandir(work_dir) as it:
                if next(it, None) is not None:
                    return False
        except OSError:
            return False

    # Acquire every lease file in the old release non-blocking so removal cannot race an old run.
    acquired = []
    leases_dir = rel_dir / "leases"
    try:
        if leases_dir.is_dir() and not leases_dir.is_symlink():
            for entry in sorted(os.scandir(leases_dir), key=lambda e: e.name):
                if entry.is_symlink():
                    return False
                if not entry.name.endswith(".lock"):
                    continue
                lease_obj, _ = _try_acquire_lease_nowait(Path(entry.path), rel_dir)
                if lease_obj is None:
                    return False
                acquired.append(lease_obj)
        _safe_rmtree_within(rel_dir, data_root, data_root_real)
        return True
    finally:
        for lease_obj in acquired:
            lease_obj.release()


def cleanup_data_dir(
    bundle: ReleaseBundle,
    env: dict[str, str],
    *,
    dry_run: bool = False,
    platform: str | None = None,
) -> list[CleanupAction]:
    """Remove old generations, old release working copies, and staging dirs inside the
    launcher's data dir.

    Skips leased trees, container-referenced trees (running or stopped), and symlinks.
    Deletes nothing and raises ``LauncherError`` (exit 2) when Docker container references
    cannot be determined. Never touches project state or anything outside the data dir.
    """
    data_root = user_data_root(env, platform=platform)
    if data_root.is_symlink():
        raise LauncherError(
            f"launcher data directory {data_root} must not be a symlink; refusing cleanup"
        )

    # Always query Docker first (fail-closed if unreachable, missing, failing, or timed out).
    container_refs = list_container_references(env)

    if not data_root.exists():
        return []
    if not data_root.is_dir():
        raise LauncherError(f"launcher data path {data_root} is not a directory")

    data_root_real = data_root.resolve()
    current_rel_name = f"{bundle.version}+{bundle.release_digest[:12]}"
    actions: list[CleanupAction] = []

    try:
        rel_entries = sorted(os.scandir(data_root), key=lambda e: e.name)
    except OSError as exc:
        raise LauncherError(f"cannot inspect launcher data directory {data_root}: {exc}") from exc

    for rel_entry in rel_entries:
        if not _RELEASE_DIR_RE.fullmatch(rel_entry.name):
            continue
        rel_dir = Path(rel_entry.path)
        if rel_entry.is_symlink():
            actions.append(CleanupAction(rel_dir, "skipped", "symlink"))
            continue
        if not rel_entry.is_dir(follow_symlinks=False):
            continue

        is_current_release = rel_entry.name == current_rel_name
        work_root = rel_dir / "work"
        if work_root.is_symlink():
            actions.append(CleanupAction(work_root, "skipped", "symlink"))
            continue
        if not work_root.exists():
            if not is_current_release:
                if dry_run:
                    cid = _find_referencing_container(rel_dir, container_refs)
                    if cid is not None:
                        actions.append(CleanupAction(rel_dir, "skipped", f"referenced by container {cid}"))
                    else:
                        held, holder = _any_release_lease_held(rel_dir)
                        if held:
                            actions.append(CleanupAction(rel_dir, "skipped", _format_lease_holder(holder)))
                        else:
                            actions.append(CleanupAction(rel_dir, "would_remove", "empty old release"))
                else:
                    if _try_remove_empty_old_release(rel_dir, data_root, data_root_real, container_refs):
                        actions.append(CleanupAction(rel_dir, "removed", "empty old release"))
            continue
        if not work_root.is_dir():
            continue

        try:
            work_entries = sorted(os.scandir(work_root), key=lambda e: e.name)
        except OSError as exc:
            actions.append(CleanupAction(work_root, "skipped", f"unreadable: {exc}"))
            continue

        for entry in work_entries:
            cand = Path(entry.path)
            if entry.is_symlink():
                actions.append(CleanupAction(cand, "skipped", "symlink"))
                continue
            if not entry.is_dir(follow_symlinks=False):
                continue

            is_staging = entry.name.startswith(".staging-")
            if is_staging:
                base_key = _parse_staging_key(entry.name)
            else:
                base_key, gen_num = _parse_work_name(entry.name)
                if is_current_release:
                    gen_path = generation_file(rel_dir, base_key)
                    if gen_path.is_symlink():
                        actions.append(CleanupAction(cand, "skipped", "symlink generation metadata"))
                        continue
                    if not gen_path.exists():
                        if gen_num == 0:
                            # Active generation 0 in current release; keep.
                            continue
                    else:
                        try:
                            _, active_path = read_active_generation(rel_dir, base_key)
                        except LauncherError:
                            actions.append(CleanupAction(cand, "skipped", "corrupt generation metadata"))
                            continue
                        if active_path.name == entry.name:
                            # Active generation in current release; keep.
                            continue

            # Check container references (running or stopped).
            cid = _find_referencing_container(cand, container_refs)
            if cid is not None:
                actions.append(CleanupAction(cand, "skipped", f"referenced by container {cid}"))
                continue

            # Check exclusive lease.
            if base_key is None:
                held, holder = _any_release_lease_held(rel_dir)
                if held:
                    actions.append(CleanupAction(cand, "skipped", _format_lease_holder(holder)))
                    continue
                if dry_run:
                    actions.append(CleanupAction(cand, "would_remove", "staging dir"))
                else:
                    _safe_rmtree_within(cand, data_root, data_root_real)
                    actions.append(CleanupAction(cand, "removed", "staging dir"))
                continue

            lock_path = rel_dir / "leases" / f"{base_key}.lock"
            if dry_run:
                try:
                    held, holder = _probe_lease(lock_path)
                except LauncherError as exc:
                    actions.append(CleanupAction(cand, "skipped", exc.message))
                    continue
                if held:
                    actions.append(CleanupAction(cand, "skipped", _format_lease_holder(holder)))
                    continue
                reason = "staging dir" if is_staging else ("old generation" if is_current_release else "old release")
                actions.append(CleanupAction(cand, "would_remove", reason))
                continue

            try:
                lease_obj, holder = _try_acquire_lease_nowait(lock_path, cand)
            except LauncherError as exc:
                actions.append(CleanupAction(cand, "skipped", exc.message))
                continue
            if lease_obj is None:
                actions.append(CleanupAction(cand, "skipped", _format_lease_holder(holder)))
                continue
            try:
                if is_current_release and not is_staging:
                    if not _is_candidate_still_inactive(rel_dir, entry.name, base_key):
                        actions.append(CleanupAction(cand, "skipped", "became active generation"))
                        continue
                _safe_rmtree_within(cand, data_root, data_root_real)
                reason = "staging dir" if is_staging else ("old generation" if is_current_release else "old release")
                actions.append(CleanupAction(cand, "removed", reason))
            finally:
                lease_obj.release()

        if not is_current_release and not dry_run:
            _try_remove_empty_old_release(rel_dir, data_root, data_root_real, container_refs)

    return actions
