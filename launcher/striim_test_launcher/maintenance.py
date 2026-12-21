"""Working-copy generations, ``striim-test repair``, and report-only ``striim-test cleanup``."""
from __future__ import annotations

import json
import os
import re
import secrets
import stat
import subprocess
import time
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

MAX_POINTER_BYTES = 4096
MAX_SIZE_WALK_ENTRIES = 10_000
MAX_SIZE_WALK_SECONDS = 2.0
MAX_RELEASE_LEASE_PROBES = 500

_KEY_RE = re.compile(r"^[A-Za-z0-9._-]+-[0-9a-f]{16}$")
_GEN_SUFFIX_RE = re.compile(r"^(?P<key>.+)\.g(?P<num>[1-9]\d*)$")
_STAGING_RE = re.compile(r"^\.staging-(?P<work>.+)-(?P<pid>\d+)-(?P<tok>[0-9a-f]{12})$")
_RELEASE_DIR_RE = re.compile(r"^[^/\\]+\+[0-9a-f]{12}$")
_CONTAINER_ID_RE = re.compile(r"^[0-9a-f]{12,64}$")
_INSPECT_BATCH_SIZE = 100


@dataclass(frozen=True)
class RepairResult:
    target_label: str
    previous_path: Path
    previous_status: str
    active_path: Path
    generation: int


@dataclass(frozen=True)
class ContainerRef:
    cid: str
    state: str  # "running" | "stopped" | "unknown"
    paths: list[Path]


@dataclass(frozen=True)
class CleanupReportEntry:
    path: Path
    category: str  # "retired" | "preserve"
    kind: str
    size_bytes: int
    size_partial: bool
    lease_status: str
    docker_status: str


@dataclass(frozen=True)
class CleanupReport:
    data_root: Path
    current_release: str
    entries: list[CleanupReportEntry]
    docker_error: str | None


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


def _is_recognized_key(key: str) -> bool:
    return bool(_KEY_RE.fullmatch(key))


def _parse_staging_key(name: str) -> str | None:
    m = _STAGING_RE.fullmatch(name)
    if not m:
        return None
    key, _ = _parse_work_name(m.group("work"))
    return key if _is_recognized_key(key) else None


def read_active_generation(rel_dir: Path, key: str) -> tuple[int, Path]:
    """Return ``(generation, active_work_dir)`` for ``key`` inside ``rel_dir``.

    Generation 0 is ``rel_dir / "work" / key`` when no pointer file exists yet.
    Reads at most ``MAX_POINTER_BYTES`` using a nonblocking regular-file check.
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
    try:
        st = gen_path.lstat()
    except FileNotFoundError:
        return 0, rel_dir / "work" / key
    except OSError as exc:
        raise LauncherError(
            f"cannot inspect generation pointer {gen_path}: {exc}. Run `striim-test repair`"
        ) from exc

    if not stat.S_ISREG(st.st_mode) or st.st_nlink != 1:
        raise LauncherError(
            f"generation pointer {gen_path} must be a regular unshared file. "
            f"Run `striim-test repair`"
        )
    if st.st_size > MAX_POINTER_BYTES:
        raise LauncherError(
            f"generation pointer {gen_path} exceeds maximum size ({MAX_POINTER_BYTES} bytes). "
            f"Run `striim-test repair`"
        )

    flags = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_NONBLOCK", 0)
    try:
        fd = os.open(gen_path, flags)
    except OSError as exc:
        raise LauncherError(
            f"cannot read generation pointer {gen_path}: {exc}. Run `striim-test repair`"
        ) from exc
    try:
        fst = os.fstat(fd)
        if not stat.S_ISREG(fst.st_mode) or fst.st_nlink != 1:
            raise LauncherError(
                f"generation pointer {gen_path} must be a regular unshared file. "
                f"Run `striim-test repair`"
            )
        if fst.st_size > MAX_POINTER_BYTES:
            raise LauncherError(
                f"generation pointer {gen_path} exceeds maximum size ({MAX_POINTER_BYTES} bytes). "
                f"Run `striim-test repair`"
            )
        chunks: list[bytes] = []
        total = 0
        while total <= MAX_POINTER_BYTES:
            chunk = os.read(fd, MAX_POINTER_BYTES + 1 - total)
            if not chunk:
                break
            chunks.append(chunk)
            total += len(chunk)
        raw = b"".join(chunks)
    except OSError as exc:
        raise LauncherError(
            f"cannot read generation pointer {gen_path}: {exc}. Run `striim-test repair`"
        ) from exc
    finally:
        try:
            os.close(fd)
        except OSError:
            pass

    if len(raw) > MAX_POINTER_BYTES:
        raise LauncherError(
            f"generation pointer {gen_path} exceeds maximum size ({MAX_POINTER_BYTES} bytes). "
            f"Run `striim-test repair`"
        )
    try:
        doc = json.loads(raw.decode("utf-8"))
    except (UnicodeDecodeError, ValueError, RecursionError) as exc:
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

    # Advance from a positive recorded generation even when all work dirs were removed,
    # so the reported path, pointer file, and next launch always agree.
    if current_gen is None or current_gen > 0 or has_gen0 or existing_gens:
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
    target_label: str,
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
        target_label=target_label,
        previous_path=prev_path,
        previous_status=prev_status,
        active_path=new_work_dir,
        generation=next_gen,
    )


# --- Best-effort Docker container reference detection (report-only, bounded timeout) --------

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
    """Resolve with filesystem semantics first (handling symlink followed by ``..``), then keep
    the lexical normalized spelling when distinct."""
    cleaned = raw.strip()
    if not cleaned.startswith("/"):
        return []
    variants: list[Path] = []
    try:
        resolved = Path(cleaned).resolve(strict=False)
        variants.append(resolved)
    except OSError:
        pass
    lex = Path(os.path.normpath(cleaned))
    if lex not in variants:
        variants.append(lex)
    return variants


def _extract_container_ref(container: dict) -> tuple[ContainerRef | None, str | None]:
    """Parse one ``docker inspect`` record; returns ``(ContainerRef, None)`` or ``(None, err)``.

    Requires usable mount/bind fields (legitimate empty or nullable Docker fields are accepted,
    while an ID-only or field-stripped object is rejected as incomplete).
    """
    cid = container.get("Id")
    if not isinstance(cid, str) or not _CONTAINER_ID_RE.fullmatch(cid.lower()):
        return None, "missing or invalid container Id"

    state_obj = container.get("State")
    if isinstance(state_obj, dict) and isinstance(state_obj.get("Running"), bool):
        state = "running" if state_obj["Running"] else "stopped"
    else:
        state = "unknown"

    has_mount_info = False
    paths: list[Path] = []
    if "Mounts" in container:
        mounts = container.get("Mounts")
        if mounts is not None:
            if not isinstance(mounts, list):
                return None, "malformed Mounts field"
            has_mount_info = True
            for m in mounts:
                if not isinstance(m, dict):
                    return None, "malformed Mounts entry"
                mtype = m.get("Type")
                src = m.get("Source")
                if mtype == "bind" and (not isinstance(src, str) or not src.startswith("/")):
                    return None, "bind mount missing host Source"
                if isinstance(src, str) and src.startswith("/"):
                    paths.extend(_path_variants(src))

    if "HostConfig" in container:
        host_cfg = container.get("HostConfig")
        if host_cfg is not None:
            if not isinstance(host_cfg, dict):
                return None, "malformed HostConfig field"
            if "Mounts" in host_cfg or "Binds" in host_cfg:
                has_mount_info = True
            hc_mounts = host_cfg.get("Mounts")
            if hc_mounts is not None:
                if not isinstance(hc_mounts, list):
                    return None, "malformed HostConfig.Mounts field"
                for m in hc_mounts:
                    if not isinstance(m, dict):
                        return None, "malformed HostConfig.Mounts entry"
                    mtype = m.get("Type")
                    src = m.get("Source")
                    if mtype == "bind" and (not isinstance(src, str) or not src.startswith("/")):
                        return None, "HostConfig bind mount missing Source"
                    if isinstance(src, str) and src.startswith("/"):
                        paths.extend(_path_variants(src))
            binds = host_cfg.get("Binds")
            if binds is not None:
                if not isinstance(binds, list):
                    return None, "malformed HostConfig.Binds field"
                for entry in binds:
                    if isinstance(entry, str) and entry.startswith("/"):
                        host_part = entry.split(":", 1)[0]
                        if host_part.startswith("/"):
                            paths.extend(_path_variants(host_part))

    if not has_mount_info:
        return None, "missing mount/bind fields"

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

    return ContainerRef(cid=cid, state=state, paths=paths), None


def probe_container_references(
    env: dict[str, str],
) -> tuple[list[ContainerRef] | None, str | None]:
    """Best-effort query of Docker containers (running and stopped).

    Returns ``(refs, None)`` on a complete validated snapshot, or ``(None, reason)`` when Docker
    is unavailable, fails, returns malformed/incomplete output, or times out.
    """
    timeout = docker_timeout(env)
    try:
        ps = subprocess.run(
            ["docker", "ps", "-aq", "--no-trunc"],
            env=env,
            stdin=subprocess.DEVNULL,
            capture_output=True,
            timeout=timeout,
        )
    except FileNotFoundError:
        return None, "docker CLI not found"
    except subprocess.TimeoutExpired:
        return None, f"docker ps timed out after {timeout:g}s"
    except OSError as exc:
        return None, f"docker ps error: {exc.__class__.__name__}"

    if ps.returncode != 0:
        err_text = (ps.stderr or ps.stdout or b"").decode("utf-8", errors="replace").strip()
        summary = err_text.splitlines()[0] if err_text else f"exit {ps.returncode}"
        return None, f"docker ps failed: {summary}"

    try:
        ps_stdout = ps.stdout.decode("utf-8")
    except UnicodeDecodeError:
        return None, "malformed docker ps output"

    ids: list[str] = []
    seen_ids: set[str] = set()
    for raw_line in ps_stdout.splitlines():
        line = raw_line.strip()
        if not line:
            continue
        if not _CONTAINER_ID_RE.fullmatch(line.lower()):
            return None, "malformed container ID from docker ps"
        if line in seen_ids:
            return None, "duplicate container ID from docker ps"
        seen_ids.add(line)
        ids.append(line)

    if not ids:
        return [], None

    refs: list[ContainerRef] = []
    for i in range(0, len(ids), _INSPECT_BATCH_SIZE):
        batch = ids[i : i + _INSPECT_BATCH_SIZE]
        try:
            insp = subprocess.run(
                ["docker", "inspect", "--type", "container", "--", *batch],
                env=env,
                stdin=subprocess.DEVNULL,
                capture_output=True,
                timeout=timeout,
            )
        except subprocess.TimeoutExpired:
            return None, f"docker inspect timed out after {timeout:g}s"
        except OSError as exc:
            return None, f"docker inspect error: {exc.__class__.__name__}"

        if insp.returncode != 0:
            err_text = (insp.stderr or insp.stdout or b"").decode("utf-8", errors="replace").strip()
            summary = err_text.splitlines()[0] if err_text else f"exit {insp.returncode}"
            return None, f"docker inspect failed: {summary}"

        try:
            parsed = json.loads(insp.stdout.decode("utf-8"))
        except (UnicodeDecodeError, ValueError):
            return None, "malformed docker inspect JSON"

        if not isinstance(parsed, list) or len(parsed) != len(batch):
            return None, "incomplete docker inspect response"

        returned_ids: set[str] = set()
        for item in parsed:
            if not isinstance(item, dict):
                return None, "invalid container record"
            cref, err = _extract_container_ref(item)
            if err is not None or cref is None:
                return None, f"incomplete container record ({err})"
            if cref.cid in returned_ids:
                return None, "duplicate container record"
            returned_ids.add(cref.cid)
            refs.append(cref)

        if returned_ids != set(batch):
            return None, "mismatched container IDs in docker inspect response"

    return refs, None


def _find_referencing_container(
    candidate: Path,
    container_refs: list[ContainerRef],
) -> ContainerRef | None:
    """Return the first container whose mount/bind/label overlaps ``candidate``."""
    cand_variants = _path_variants(str(candidate))
    for cref in container_refs:
        for rp in cref.paths:
            for cv in cand_variants:
                if rp == cv or cv in rp.parents or rp in cv.parents:
                    return cref
    return None


# --- Read-only lease probe and bounded size inspection --------------------------------------

def _probe_lease(lock_path: Path) -> tuple[str, dict]:
    """Non-blocking, read-only lease probe. Never creates files and never opens special files."""
    import fcntl
    from striim_test_launcher.lease import _read_holder

    if lock_path.parent.is_symlink():
        return "unknown (symlink lease dir)", {}
    try:
        st = os.lstat(lock_path)
    except FileNotFoundError:
        return "free", {}
    except OSError as exc:
        return f"unknown ({exc.__class__.__name__})", {}
    if stat.S_ISLNK(st.st_mode):
        return "unknown (symlink lock file)", {}
    if not stat.S_ISREG(st.st_mode):
        return "unknown (non-regular lock file)", {}

    flags = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_NONBLOCK", 0)
    try:
        fd = os.open(lock_path, flags)
    except FileNotFoundError:
        return "free", {}
    except OSError as exc:
        return f"unknown ({exc.__class__.__name__})", {}
    try:
        fst = os.fstat(fd)
        if not stat.S_ISREG(fst.st_mode):
            return "unknown (non-regular lock file)", {}
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
            return "free", {}
        except BlockingIOError:
            return "held", _read_holder(fd)
    except OSError as exc:
        return f"unknown ({exc.__class__.__name__})", {}
    finally:
        try:
            os.close(fd)
        except OSError:
            pass


def _format_lease_status(state: str, holder: dict) -> str:
    if state == "held":
        pid = holder.get("pid", "unknown")
        started = holder.get("started", "unknown")
        return f"held (pid {pid}, started {started})"
    return state


def _any_release_lease_status(rel_dir: Path, cache: dict[Path, str]) -> str:
    """Summarize whether any lease file under ``rel_dir/leases`` is held or non-regular,
    computed at most once per release and capped at ``MAX_RELEASE_LEASE_PROBES``."""
    cached = cache.get(rel_dir)
    if cached is not None:
        return cached

    leases_dir = rel_dir / "leases"
    if leases_dir.is_symlink():
        result = "unknown (symlink leases dir)"
        cache[rel_dir] = result
        return result
    try:
        lst = os.lstat(leases_dir)
    except FileNotFoundError:
        cache[rel_dir] = "free"
        return "free"
    except OSError as exc:
        result = f"unknown ({exc.__class__.__name__})"
        cache[rel_dir] = result
        return result
    if not stat.S_ISDIR(lst.st_mode):
        result = "unknown (non-directory leases path)"
        cache[rel_dir] = result
        return result
    try:
        entries = sorted(os.scandir(leases_dir), key=lambda e: e.name)
    except OSError as exc:
        result = f"unknown ({exc.__class__.__name__})"
        cache[rel_dir] = result
        return result

    probed = 0
    unknown_seen: str | None = None
    for entry in entries:
        if not entry.name.endswith(".lock"):
            continue
        if probed >= MAX_RELEASE_LEASE_PROBES:
            result = f"unknown (exceeded {MAX_RELEASE_LEASE_PROBES} lease files)"
            cache[rel_dir] = result
            return result
        probed += 1
        state, holder = _probe_lease(Path(entry.path))
        if state == "held":
            result = _format_lease_status(state, holder)
            cache[rel_dir] = result
            return result
        if state != "free" and unknown_seen is None:
            unknown_seen = state

    result = unknown_seen if unknown_seen is not None else "free"
    cache[rel_dir] = result
    return result


def _dir_size_bytes(path: Path) -> tuple[int, bool]:
    """Compute regular-file byte total under ``path`` using ``lstat`` only (never follows
    symlinks, never opens files, skips special files, and enforces entry/time budgets)."""
    total = 0
    partial = False
    try:
        st = os.lstat(path)
    except OSError:
        return 0, True
    if stat.S_ISLNK(st.st_mode) or not stat.S_ISDIR(st.st_mode):
        return (st.st_size if stat.S_ISREG(st.st_mode) else 0), False

    visited = 0
    deadline = time.monotonic() + MAX_SIZE_WALK_SECONDS
    stack = [path]
    while stack:
        if visited >= MAX_SIZE_WALK_ENTRIES or time.monotonic() >= deadline:
            partial = True
            break
        cur = stack.pop()
        try:
            with os.scandir(cur) as it:
                for entry in it:
                    visited += 1
                    if visited > MAX_SIZE_WALK_ENTRIES or time.monotonic() >= deadline:
                        partial = True
                        stack.clear()
                        break
                    try:
                        est = entry.stat(follow_symlinks=False)
                    except OSError:
                        partial = True
                        continue
                    mode = est.st_mode
                    if stat.S_ISREG(mode):
                        total += est.st_size
                    elif stat.S_ISDIR(mode):
                        stack.append(Path(entry.path))
        except OSError:
            partial = True
    return total, partial


def format_size(size_bytes: int, *, partial: bool = False) -> str:
    prefix = ">=" if partial else ""
    value = float(size_bytes)
    for unit in ("B", "KiB", "MiB", "GiB", "TiB"):
        if value < 1024.0 or unit == "TiB":
            if unit == "B":
                return f"{prefix}{int(value)} B"
            return f"{prefix}{value:.1f} {unit}"
        value /= 1024.0
    return f"{prefix}{size_bytes} B"


def _format_docker_status(
    cand: Path,
    container_refs: list[ContainerRef] | None,
    docker_error: str | None,
) -> str:
    if container_refs is None:
        return f"unknown ({docker_error or 'docker unavailable'})"
    hit = _find_referencing_container(cand, container_refs)
    if hit is not None:
        return f"referenced ({hit.cid[:12]}, {hit.state})"
    return "none"


def _describe_missing_or_empty_work(rel_dir: Path, rel_name: str, *, work_missing: bool) -> str:
    """Accurately describe a release directory whose ``work/`` dir is missing or empty."""
    try:
        top_names = sorted(e.name for e in os.scandir(rel_dir))
    except OSError:
        return f"other release ({rel_name}, unreadable directory)"
    other_entries = [n for n in top_names if n != "work"]
    if work_missing:
        if not other_entries:
            return f"other release ({rel_name}, empty dir; no work/ dir)"
        return f"other release ({rel_name}, missing work/ dir; has other entries)"
    if not other_entries:
        return f"other release ({rel_name}, empty work/ dir)"
    return f"other release ({rel_name}, empty work/ dir; has other entries)"


def inspect_cleanup_report(
    bundle: ReleaseBundle,
    env: dict[str, str],
    *,
    platform: str | None = None,
) -> CleanupReport:
    """Report-only inventory of launcher-managed data under the user's data directory.

    Only entries proven retired (non-active recognised generations of the invoking release whose
    active pointer was read cleanly, with a free lease and ``docker: none``) are classified as
    ``"retired"``. Everything else (other releases' generations active or not, unrecognised
    ``work/`` entries, staging dirs, uncertain/oversized pointers, held leases, and referenced or
    unknown Docker state) is classified as ``"preserve"``.

    Never deletes files, never creates lock files, never changes modes, and never opens special
    files.
    """
    data_root = user_data_root(env, platform=platform)
    if data_root.is_symlink():
        raise LauncherError(
            f"launcher data directory {data_root} must not be a symlink; refusing inspection"
        )

    docker_timeout(env)
    current_rel_name = f"{bundle.version}+{bundle.release_digest[:12]}"
    container_refs, docker_error = probe_container_references(env)

    if not data_root.exists():
        return CleanupReport(
            data_root=data_root,
            current_release=current_rel_name,
            entries=[],
            docker_error=docker_error,
        )
    if not data_root.is_dir():
        raise LauncherError(f"launcher data path {data_root} is not a directory")

    entries: list[CleanupReportEntry] = []
    release_lease_cache: dict[Path, str] = {}
    pointer_cache: dict[tuple[Path, str], tuple[str, Path | None]] = {}

    def _cached_pointer(rel_dir: Path, key: str) -> tuple[str, Path | None]:
        ckey = (rel_dir, key)
        if ckey in pointer_cache:
            return pointer_cache[ckey]
        gen_path = generation_file(rel_dir, key)
        if gen_path.is_symlink():
            res = ("uncertain", None)
        elif not gen_path.exists():
            res = ("absent", None)
        else:
            try:
                _, active_path = read_active_generation(rel_dir, key)
            except LauncherError:
                res = ("uncertain", None)
            else:
                res = ("valid", active_path)
        pointer_cache[ckey] = res
        return res

    try:
        rel_entries = sorted(os.scandir(data_root), key=lambda e: e.name)
    except OSError as exc:
        raise LauncherError(f"cannot inspect launcher data directory {data_root}: {exc}") from exc

    for rel_entry in rel_entries:
        if not _RELEASE_DIR_RE.fullmatch(rel_entry.name):
            continue
        rel_dir = Path(rel_entry.path)
        try:
            rst = rel_entry.stat(follow_symlinks=False)
        except OSError:
            continue
        if stat.S_ISLNK(rst.st_mode) or not stat.S_ISDIR(rst.st_mode):
            continue

        is_current_release = rel_entry.name == current_rel_name
        work_root = rel_dir / "work"
        try:
            wst = os.lstat(work_root)
        except FileNotFoundError:
            if not is_current_release:
                size_b, partial = _dir_size_bytes(rel_dir)
                entries.append(
                    CleanupReportEntry(
                        path=rel_dir,
                        category="preserve",
                        kind=_describe_missing_or_empty_work(rel_dir, rel_entry.name, work_missing=True),
                        size_bytes=size_b,
                        size_partial=partial,
                        lease_status=_any_release_lease_status(rel_dir, release_lease_cache),
                        docker_status=_format_docker_status(rel_dir, container_refs, docker_error),
                    )
                )
            continue
        except OSError:
            continue
        if stat.S_ISLNK(wst.st_mode) or not stat.S_ISDIR(wst.st_mode):
            continue

        try:
            work_entries = sorted(os.scandir(work_root), key=lambda e: e.name)
        except OSError:
            continue

        if not work_entries and not is_current_release:
            size_b, partial = _dir_size_bytes(rel_dir)
            entries.append(
                CleanupReportEntry(
                    path=rel_dir,
                    category="preserve",
                    kind=_describe_missing_or_empty_work(rel_dir, rel_entry.name, work_missing=False),
                    size_bytes=size_b,
                    size_partial=partial,
                    lease_status=_any_release_lease_status(rel_dir, release_lease_cache),
                    docker_status=_format_docker_status(rel_dir, container_refs, docker_error),
                )
            )
            continue

        for entry in work_entries:
            cand = Path(entry.path)
            try:
                est = entry.stat(follow_symlinks=False)
            except OSError:
                continue
            if stat.S_ISLNK(est.st_mode) or not stat.S_ISDIR(est.st_mode):
                continue

            is_staging = entry.name.startswith(".staging-")
            proven_retired = False

            if is_staging:
                base_key = _parse_staging_key(entry.name)
                kind = "staging dir" if is_current_release else f"other release ({rel_entry.name}, staging dir)"
            else:
                base_key_raw, gen_num = _parse_work_name(entry.name)
                if not _is_recognized_key(base_key_raw):
                    base_key = None
                    kind = (
                        "unrecognized work/ entry"
                        if is_current_release
                        else f"other release ({rel_entry.name}, unrecognized work/ entry)"
                    )
                else:
                    base_key = base_key_raw
                    ptr_state, active_path = _cached_pointer(rel_dir, base_key)
                    if is_current_release:
                        if ptr_state == "absent":
                            if gen_num == 0:
                                # Active generation 0 of the invoking release; omit from inventory.
                                continue
                            kind = "generation (no active pointer)"
                        elif ptr_state == "uncertain":
                            kind = "generation (uncertain metadata)"
                        else:
                            assert active_path is not None
                            if active_path.name == entry.name:
                                # Active generation of the invoking release; omit from inventory.
                                continue
                            kind = "retired generation"
                            proven_retired = True
                    else:
                        if ptr_state == "absent":
                            role = "active generation" if gen_num == 0 else "non-active generation"
                        elif ptr_state == "uncertain":
                            role = "uncertain metadata"
                        else:
                            assert active_path is not None
                            role = "active generation" if active_path.name == entry.name else "non-active generation"
                        kind = f"other release ({rel_entry.name}, {role})"

            size_b, partial = _dir_size_bytes(cand)
            if base_key is None:
                lease_str = _any_release_lease_status(rel_dir, release_lease_cache)
            else:
                lstate, holder = _probe_lease(rel_dir / "leases" / f"{base_key}.lock")
                lease_str = _format_lease_status(lstate, holder)

            docker_str = _format_docker_status(cand, container_refs, docker_error)
            category = (
                "retired"
                if (proven_retired and lease_str == "free" and docker_str == "none")
                else "preserve"
            )

            entries.append(
                CleanupReportEntry(
                    path=cand,
                    category=category,
                    kind=kind,
                    size_bytes=size_b,
                    size_partial=partial,
                    lease_status=lease_str,
                    docker_status=docker_str,
                )
            )

    return CleanupReport(
        data_root=data_root,
        current_release=current_rel_name,
        entries=entries,
        docker_error=docker_error,
    )
