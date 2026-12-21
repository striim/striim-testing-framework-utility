"""Payload validation, atomic extraction, and per-launch working-copy verification."""
from __future__ import annotations

import ast
import hashlib
import json
import os
import re
import secrets
import shutil
import stat
import tarfile
from dataclasses import dataclass
from pathlib import Path, PurePosixPath

from striim_test_launcher.errors import LauncherError

INVENTORY_SCHEMA_VERSION = 1
RELEASE_SCHEMA_VERSION = 1
_HEX64_RE = re.compile(r"^[0-9a-f]{64}$")
_HEX40_RE = re.compile(r"^[0-9a-f]{40}$")
_DRIVE_RE = re.compile(r"^[A-Za-z]:")

# Closed census allowlist (paths the framework legitimately writes inside its own tree).
_HARNESS_LOCK = "scripts/integration/java/.int-harness-build.lock"
_HARNESS_JAVA_DIR = "scripts/integration/java"
_HARNESS_TARGET_DIR = "scripts/integration/java/target"
_HARNESS_RESOURCES_PREFIX = "scripts/integration/java/src/main/resources/"
_HARNESS_JAR_RE = re.compile(r"^(?:original-)?inttest-harness(?:-[A-Za-z0-9._-]+)?\.jar$")
_HARNESS_SOURCES_RE = re.compile(r"^inttest-harness(?:-[A-Za-z0-9._-]+)?\.jar\.sources$")
_PROVENANCE_REL = "scripts/live/livetest/_provenance.py"
_DEPS_SHA256_REL = "scripts/live/services/striim/deps.sha256"
_HARNESS_ALLOWED_TARGET_SUBDIRS = frozenset({
    "classes",
    "test-classes",
    "generated-sources",
    "generated-test-sources",
    "maven-archiver",
    "maven-status",
    "surefire-reports",
})
_STRIIM_DEPS_DIR = "scripts/live/services/striim/images/striim/deps"
_STRIIM_DEB_RE = re.compile(r"^striim-(?:dbms|node|agent|samples)-[A-Za-z0-9._-]+-Linux\.deb$")
_STRIIM_ALLOWED_THIRD_PARTY_DEPS = frozenset({
    "sqljdbc_6.0.8112.200_enu.tar.gz",
    "mysql-connector-java-8.0.30.zip",
    "vertica-jdbc-25.3.0-0.jar",
    "jmx_prometheus_javaagent-0.16.1.jar",
    "instantclient-basic-linux.x64-21.6.0.0.0dbru.zip",
    "terajdbc-20.00.00.46.jar",
})
_STRIIM_IDENTITY_FILES = frozenset({
    "scripts/live/services/striim/images/striim/files/slt-installer-identity.json",
    "scripts/live/services/striim/images/striim/files/slt-optional-jars.json",
})


@dataclass(frozen=True)
class InventoryEntry:
    path: str
    executable: bool
    sha256: str


@dataclass(frozen=True)
class ReleaseBundle:
    version: str
    git_sha: str
    built_from: str
    payload_sha256: str
    inventory_sha256: str
    release_digest: str
    payload_path: Path
    inventory_path: Path
    release_path: Path
    entries: dict[str, InventoryEntry]
    expected_dirs: frozenset[str]


def compute_release_digest(
    version: str,
    git_sha: str,
    payload_sha256: str,
    inventory_sha256: str,
) -> str:
    body = f"{version}\n{git_sha}\n{payload_sha256}\n{inventory_sha256}\n".encode("utf-8")
    return hashlib.sha256(body).hexdigest()


def sha256_file(path: Path) -> str:
    h = hashlib.sha256()
    with path.open("rb") as fh:
        for chunk in iter(lambda: fh.read(1 << 20), b""):
            h.update(chunk)
    return h.hexdigest()


def validate_relative_path(raw: str, *, allow_trailing_slash: bool = False) -> str:
    """Validate and normalize an archive/inventory path. Rejects unsafe paths."""
    if not isinstance(raw, str) or not raw:
        raise LauncherError(f"invalid payload entry name: {raw!r}")
    if "\x00" in raw or "\\" in raw or any(ord(c) < 32 for c in raw):
        raise LauncherError(f"unsafe payload entry name: {raw!r}")
    if raw.startswith("/") or _DRIVE_RE.match(raw):
        raise LauncherError(f"absolute payload entry name refused: {raw!r}")
    cleaned = raw.rstrip("/") if allow_trailing_slash else raw
    if not cleaned or cleaned in (".", ".."):
        raise LauncherError(f"unsafe payload entry name: {raw!r}")
    if cleaned.startswith("./") or "/./" in cleaned or cleaned.endswith("/."):
        raise LauncherError(f"non-canonical payload entry name refused: {raw!r}")
    if "//" in cleaned:
        raise LauncherError(f"non-canonical payload entry name refused: {raw!r}")
    parts = cleaned.split("/")
    if any(p in ("", ".", "..") for p in parts):
        raise LauncherError(f"path traversal in payload entry name refused: {raw!r}")
    if PurePosixPath(cleaned).as_posix() != cleaned:
        raise LauncherError(f"non-canonical payload entry name refused: {raw!r}")
    return cleaned


def _implied_dirs(paths: list[str]) -> set[str]:
    dirs: set[str] = set()
    for rel in paths:
        parts = rel.split("/")
        for i in range(1, len(parts)):
            dirs.add("/".join(parts[:i]))
    return dirs


def _check_name_collisions(file_paths: list[str], extra_dirs: list[str] | None = None) -> set[str]:
    """Reject duplicate paths, file/dir collisions, and case-insensitive collisions."""
    seen_exact: set[str] = set()
    seen_lower: dict[str, str] = {}
    for p in file_paths:
        if p in seen_exact:
            raise LauncherError(f"duplicate payload entry refused: {p!r}")
        seen_exact.add(p)
        low = p.lower()
        if low in seen_lower:
            raise LauncherError(
                f"case-colliding payload entries refused: {seen_lower[low]!r} and {p!r}"
            )
        seen_lower[low] = p

    dirs = _implied_dirs(file_paths)
    if extra_dirs:
        dirs |= set(extra_dirs)

    for d in sorted(dirs):
        if d in seen_exact:
            raise LauncherError(f"payload path is both a file and a directory: {d!r}")
        low = d.lower()
        if low in seen_lower and seen_lower[low] != d:
            raise LauncherError(
                f"case-colliding payload paths refused: {seen_lower[low]!r} and {d!r}"
            )
        seen_lower[low] = d
    return dirs


def _is_bytecode_rel(rel: str) -> bool:
    parts = rel.split("/")
    if "__pycache__" in parts:
        return True
    leaf = parts[-1]
    return leaf.endswith((".pyc", ".pyo"))


def load_bundle(data_dir: Path) -> ReleaseBundle:
    """Load and cryptographically verify the installed release metadata and inventory."""
    data_dir = Path(data_dir)
    release_path = data_dir / "release.json"
    inventory_path = data_dir / "inventory.json"
    payload_path = data_dir / "payload.tar.gz"
    for p in (release_path, inventory_path, payload_path):
        if p.is_symlink() or not p.is_file():
            raise LauncherError(
                f"installed package data is missing or invalid: {p} (reinstall the package)"
            )
    try:
        rel_doc = json.loads(release_path.read_text(encoding="utf-8"))
    except (OSError, ValueError) as exc:
        raise LauncherError(f"cannot read release metadata {release_path}: {exc}") from exc
    if not isinstance(rel_doc, dict) or rel_doc.get("schemaVersion") != RELEASE_SCHEMA_VERSION:
        raise LauncherError(f"unsupported release metadata schema in {release_path}")
    version = rel_doc.get("version")
    git_sha = rel_doc.get("gitSha")
    built_from = rel_doc.get("builtFrom")
    payload_sha = rel_doc.get("payloadSha256")
    inv_sha = rel_doc.get("inventorySha256")
    rel_digest = rel_doc.get("releaseDigest")
    if not isinstance(version, str) or not version:
        raise LauncherError("release metadata has invalid version")
    if not isinstance(git_sha, str) or not _HEX40_RE.fullmatch(git_sha):
        raise LauncherError("release metadata has invalid gitSha")
    if built_from != "release":
        raise LauncherError(f"release metadata builtFrom must be 'release', got {built_from!r}")
    for label, value in (
        ("payloadSha256", payload_sha),
        ("inventorySha256", inv_sha),
        ("releaseDigest", rel_digest),
    ):
        if not isinstance(value, str) or not _HEX64_RE.fullmatch(value):
            raise LauncherError(f"release metadata has invalid {label}")
    if sha256_file(payload_path) != payload_sha:
        raise LauncherError(
            f"installed payload digest mismatch ({payload_path}); reinstall the package"
        )
    if sha256_file(inventory_path) != inv_sha:
        raise LauncherError(
            f"installed inventory digest mismatch ({inventory_path}); reinstall the package"
        )
    expected_rel_digest = compute_release_digest(version, git_sha, payload_sha, inv_sha)
    if rel_digest != expected_rel_digest:
        raise LauncherError("installed release digest does not match payload and inventory")

    try:
        inv_doc = json.loads(inventory_path.read_text(encoding="utf-8"))
    except (OSError, ValueError) as exc:
        raise LauncherError(f"cannot read payload inventory {inventory_path}: {exc}") from exc
    if not isinstance(inv_doc, dict) or inv_doc.get("schemaVersion") != INVENTORY_SCHEMA_VERSION:
        raise LauncherError(f"unsupported inventory schema in {inventory_path}")
    if inv_doc.get("version") != version or inv_doc.get("gitSha") != git_sha:
        raise LauncherError("inventory version/gitSha does not match release metadata")
    raw_entries = inv_doc.get("entries")
    if not isinstance(raw_entries, list) or not raw_entries:
        raise LauncherError("payload inventory entries must be a non-empty list")

    entries: dict[str, InventoryEntry] = {}
    file_paths: list[str] = []
    for item in raw_entries:
        if not isinstance(item, dict):
            raise LauncherError("payload inventory entry must be a JSON object")
        if item.get("type") != "file":
            raise LauncherError(f"unsupported inventory entry type: {item.get('type')!r}")
        rel = validate_relative_path(item.get("path"))
        if _is_bytecode_rel(rel):
            raise LauncherError(f"bytecode entry refused in payload inventory: {rel!r}")
        exe = item.get("executable")
        if not isinstance(exe, bool):
            raise LauncherError(f"inventory entry {rel!r} executable flag must be boolean")
        digest = item.get("sha256")
        if not isinstance(digest, str) or not _HEX64_RE.fullmatch(digest):
            raise LauncherError(f"inventory entry {rel!r} has invalid sha256")
        file_paths.append(rel)
        entries[rel] = InventoryEntry(path=rel, executable=exe, sha256=digest)

    expected_dirs = frozenset(_check_name_collisions(file_paths))
    return ReleaseBundle(
        version=version,
        git_sha=git_sha,
        built_from=built_from,
        payload_sha256=payload_sha,
        inventory_sha256=inv_sha,
        release_digest=rel_digest,
        payload_path=payload_path,
        inventory_path=inventory_path,
        release_path=release_path,
        entries=entries,
        expected_dirs=expected_dirs,
    )


def validate_payload_archive(payload_path: Path, entries: dict[str, InventoryEntry]) -> None:
    """Inspect every tar member before writing anything to disk.

    Rejects unsafe names, links, special files, duplicates, case collisions,
    stray bytecode, executable-bit mismatches, and inventory mismatches.
    """
    seen_files: list[str] = []
    seen_dirs: list[str] = []
    try:
        with tarfile.open(payload_path, "r:gz") as tf:
            for member in tf.getmembers():
                if member.issym() or member.islnk():
                    raise LauncherError(f"link entry refused in payload archive: {member.name!r}")
                if member.ischr() or member.isblk() or member.isfifo() or member.isdev():
                    raise LauncherError(
                        f"special file entry refused in payload archive: {member.name!r}"
                    )
                if member.isdir():
                    rel = validate_relative_path(member.name, allow_trailing_slash=True)
                    if _is_bytecode_rel(rel):
                        raise LauncherError(f"bytecode directory refused in payload archive: {rel!r}")
                    if rel in seen_dirs:
                        raise LauncherError(f"duplicate directory entry in payload archive: {rel!r}")
                    seen_dirs.append(rel)
                    continue
                if not member.isreg():
                    raise LauncherError(
                        f"unsupported entry type in payload archive: {member.name!r}"
                    )
                rel = validate_relative_path(member.name, allow_trailing_slash=False)
                if _is_bytecode_rel(rel):
                    raise LauncherError(f"bytecode file refused in payload archive: {rel!r}")
                seen_files.append(rel)
                inv = entries.get(rel)
                if inv is None:
                    raise LauncherError(f"payload archive contains unlisted file: {rel!r}")
                if bool(member.mode & 0o111) != inv.executable:
                    raise LauncherError(
                        f"executable bit mismatch in payload archive for {rel!r}"
                    )
    except LauncherError:
        raise
    except (OSError, tarfile.TarError) as exc:
        raise LauncherError(f"cannot read payload archive {payload_path}: {exc}") from exc

    _check_name_collisions(seen_files, seen_dirs)
    if set(seen_files) != set(entries):
        missing = sorted(set(entries) - set(seen_files))
        raise LauncherError(
            f"payload archive is missing inventory file(s): {', '.join(missing[:5])}"
        )


def _ensure_real_dir(path: Path) -> None:
    """Create ``path`` and parents if needed, refusing any symlink along the created suffix."""
    if path.is_symlink():
        raise LauncherError(f"refusing symlinked working-copy root: {path}")
    path.mkdir(parents=True, exist_ok=True)
    if path.is_symlink() or not path.is_dir():
        raise LauncherError(f"working-copy root is not a real directory: {path}")


def _sync_release_metadata(bundle: ReleaseBundle, work_dir: Path) -> None:
    """Publish verified ``release.json`` and ``inventory.json`` beside ``work/`` so every
    framework surface inside a working copy can verify the release tree against the inventory."""
    if work_dir.parent.name != "work":
        return
    rel_dir = work_dir.parent.parent
    nofollow = getattr(os, "O_NOFOLLOW", 0)
    for src_path, dest_name, want_sha in (
        (bundle.inventory_path, "inventory.json", bundle.inventory_sha256),
        (bundle.release_path, "release.json", sha256_file(bundle.release_path)),
    ):
        dest = rel_dir / dest_name
        if dest.is_symlink():
            raise LauncherError(
                f"release metadata {dest} is a symlink; run `striim-test repair`"
            )
        if dest.is_file() and sha256_file(dest) == want_sha:
            continue
        data = src_path.read_bytes()
        if hashlib.sha256(data).hexdigest() != want_sha:
            raise LauncherError(f"installed release metadata digest mismatch for {src_path}")
        tmp = rel_dir / f".{dest_name}.tmp-{os.getpid()}-{secrets.token_hex(6)}"
        fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_EXCL | nofollow, 0o644)
        try:
            with os.fdopen(fd, "wb") as fh:
                fh.write(data)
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


def _verify_release_metadata(bundle: ReleaseBundle, work_dir: Path) -> None:
    """Ensure ``<release_dir>/{release.json,inventory.json}`` exist and match ``bundle``."""
    if work_dir.parent.name != "work":
        return
    rel_dir = work_dir.parent.parent
    for src_path, dest_name, want_sha in (
        (bundle.inventory_path, "inventory.json", bundle.inventory_sha256),
        (bundle.release_path, "release.json", sha256_file(bundle.release_path)),
    ):
        dest = rel_dir / dest_name
        if dest.is_symlink() or not dest.is_file() or sha256_file(dest) != want_sha:
            raise LauncherError(
                f"working copy release metadata mismatch at {dest}. "
                f"Run `striim-test repair` to rebuild a clean working copy"
            )


def extract_working_copy(bundle: ReleaseBundle, work_dir: Path) -> Path:
    """Safely unpack ``bundle`` into a private sibling directory, verify it, and rename atomically.

    Caller must hold the exclusive working-copy lease. Interrupted staging directories
    from prior crashed launches are ignored and never reused.
    """
    validate_payload_archive(bundle.payload_path, bundle.entries)
    parent = work_dir.parent
    _ensure_real_dir(parent)
    if work_dir.is_symlink():
        raise LauncherError(
            f"working copy {work_dir} is a symlink; run `striim-test repair`"
        )
    if work_dir.exists():
        verify_working_copy(work_dir, bundle)
        return work_dir

    _sync_release_metadata(bundle, work_dir)
    staging = parent / f".staging-{work_dir.name}-{os.getpid()}-{secrets.token_hex(6)}"
    os.mkdir(staging, 0o700)
    nofollow = getattr(os, "O_NOFOLLOW", 0)
    try:
        with tarfile.open(bundle.payload_path, "r:gz") as tf:
            for member in tf.getmembers():
                if not member.isreg():
                    continue
                rel = validate_relative_path(member.name, allow_trailing_slash=False)
                inv = bundle.entries[rel]
                dest = staging / rel
                dest.parent.mkdir(parents=True, exist_ok=True)
                mode = 0o755 if inv.executable else 0o644
                src = tf.extractfile(member)
                if src is None:
                    raise LauncherError(f"cannot extract payload member {rel!r}")
                h = hashlib.sha256()
                fd = os.open(
                    dest,
                    os.O_WRONLY | os.O_CREAT | os.O_EXCL | nofollow,
                    mode,
                )
                try:
                    with os.fdopen(fd, "wb") as out_fh:
                        while True:
                            chunk = src.read(1 << 20)
                            if not chunk:
                                break
                            h.update(chunk)
                            out_fh.write(chunk)
                finally:
                    src.close()
                os.chmod(dest, mode)
                if h.hexdigest() != inv.sha256:
                    raise LauncherError(
                        f"extracted bytes for {rel!r} do not match inventory SHA-256"
                    )
        verify_working_copy(staging, bundle, allow_generated=False)
        os.chmod(staging, 0o755)
        os.rename(staging, work_dir)
    except BaseException:
        shutil.rmtree(staging, ignore_errors=True)
        raise
    return work_dir


def _is_allowed_generated_dir(rel: str) -> bool:
    if rel == _HARNESS_TARGET_DIR:
        return True
    if not rel.startswith(_HARNESS_TARGET_DIR + "/"):
        return False
    sub = rel[len(_HARNESS_TARGET_DIR) + 1 :]
    top = sub.split("/", 1)[0]
    return top in _HARNESS_ALLOWED_TARGET_SUBDIRS


def _allowed_target_resources(bundle: ReleaseBundle) -> frozenset[str]:
    return frozenset(
        path[len(_HARNESS_RESOURCES_PREFIX) :]
        for path in bundle.entries
        if path.startswith(_HARNESS_RESOURCES_PREFIX)
    )


def _is_allowed_generated_file(rel: str, allowed_resources: frozenset[str]) -> bool:
    if rel == _HARNESS_LOCK:
        return True
    if rel in _STRIIM_IDENTITY_FILES:
        return True
    if rel.startswith(_HARNESS_TARGET_DIR + "/"):
        sub = rel[len(_HARNESS_TARGET_DIR) + 1 :]
        if "/" not in sub:
            if sub.lower().endswith(".jar"):
                return bool(_HARNESS_JAR_RE.fullmatch(sub))
            return bool(_HARNESS_SOURCES_RE.fullmatch(sub))
        top, rest = sub.split("/", 1)
        if rest.lower().endswith(".jar"):
            return False
        if top == "classes":
            return rest.endswith(".class") or rest in allowed_resources
        if top == "test-classes":
            return rest.endswith(".class")
        if top in ("generated-sources", "generated-test-sources"):
            return rest.endswith(".java")
        if top == "maven-archiver":
            return rest == "pom.properties"
        if top == "maven-status":
            return rest.endswith(".lst")
        if top == "surefire-reports":
            return rest.endswith((".txt", ".xml"))
        return False
    if rel.startswith(_STRIIM_DEPS_DIR + "/"):
        sub = rel[len(_STRIIM_DEPS_DIR) + 1 :]
        if "/" in sub:
            return False
        return bool(_STRIIM_DEB_RE.fullmatch(sub) or sub in _STRIIM_ALLOWED_THIRD_PARTY_DEPS)
    return False


def verify_working_copy(
    work_dir: Path,
    bundle: ReleaseBundle,
    *,
    allow_generated: bool = True,
) -> None:
    """Re-verify the working copy against the inventory and the closed census allowlist.

    Any missing/modified/extra file, wrong executable bit, symlink, unexpected jar, or stray
    bytecode raises ``LauncherError`` (exit 2) naming ``striim-test repair``.
    """
    if work_dir.is_symlink() or not work_dir.is_dir():
        raise LauncherError(
            f"working copy {work_dir} is missing or not a directory; run `striim-test repair`"
        )

    problems: list[str] = []
    seen_files: set[str] = set()
    seen_inodes: dict[tuple[int, int], str] = {}
    allowed_resources = _allowed_target_resources(bundle)

    def _scan(directory: Path, prefix: str) -> None:
        try:
            it = sorted(os.scandir(directory), key=lambda e: e.name)
        except OSError as exc:
            problems.append(f"unreadable directory {prefix or '.'}: {exc}")
            return
        for entry in it:
            rel = f"{prefix}/{entry.name}" if prefix else entry.name
            try:
                st = entry.stat(follow_symlinks=False)
            except OSError as exc:
                problems.append(f"unreadable path {rel}: {exc}")
                continue
            mode = st.st_mode
            if stat.S_ISLNK(mode):
                problems.append(f"symlink not allowed in working copy: {rel}")
                continue
            if _is_bytecode_rel(rel):
                problems.append(f"stray Python bytecode not allowed in working copy: {rel}")
                continue
            if stat.S_ISDIR(mode):
                if rel in bundle.expected_dirs or (allow_generated and _is_allowed_generated_dir(rel)):
                    _scan(Path(entry.path), rel)
                else:
                    problems.append(f"unexpected directory in working copy: {rel}")
                continue
            if not stat.S_ISREG(mode):
                problems.append(f"non-regular file not allowed in working copy: {rel}")
                continue
            if st.st_nlink != 1:
                problems.append(f"hard-linked file not allowed in working copy: {rel}")
                continue
            inode_key = (st.st_dev, st.st_ino)
            if inode_key in seen_inodes:
                problems.append(
                    f"shared inode (hard link) not allowed in working copy: {rel} and {seen_inodes[inode_key]}"
                )
                continue
            seen_inodes[inode_key] = rel
            inv = bundle.entries.get(rel)
            if inv is not None:
                seen_files.add(rel)
                if bool(mode & 0o111) != inv.executable:
                    problems.append(f"executable bit changed: {rel}")
                    continue
                try:
                    digest = sha256_file(Path(entry.path))
                except OSError as exc:
                    problems.append(f"unreadable file in working copy: {rel}: {exc}")
                    continue
                if digest != inv.sha256:
                    problems.append(f"file modified (SHA-256 mismatch): {rel}")
                continue
            if allow_generated and _is_allowed_generated_file(rel, allowed_resources):
                continue
            problems.append(f"unexpected file in working copy: {rel}")

    _scan(work_dir, "")

    missing = sorted(set(bundle.entries) - seen_files)
    for rel in missing[:5]:
        problems.append(f"missing file in working copy: {rel}")
    if len(missing) > 5:
        problems.append(f"... and {len(missing) - 5} more missing file(s)")

    if problems:
        shown = "; ".join(problems[:5])
        more = f" (+{len(problems) - 5} more)" if len(problems) > 5 else ""
        raise LauncherError(
            f"working copy integrity mismatch at {work_dir}: {shown}{more}. "
            f"Run `striim-test repair` to rebuild a clean working copy"
        )

    if _PROVENANCE_REL in bundle.entries:
        _verify_release_provenance_file(work_dir / _PROVENANCE_REL, bundle)
        _verify_release_metadata(bundle, work_dir)


def _verify_release_provenance_file(prov_path: Path, bundle: ReleaseBundle) -> None:
    """Confirm the inventory-verified ``_provenance.py`` carries a valid release stamp."""
    try:
        tree = ast.parse(prov_path.read_text(encoding="utf-8"), filename=_PROVENANCE_REL)
    except (OSError, UnicodeDecodeError, SyntaxError) as exc:
        raise LauncherError(
            f"invalid release provenance in working copy ({prov_path}): {exc}. "
            f"Run `striim-test repair` to rebuild a clean working copy"
        ) from exc
    values: dict[str, object] = {}
    for node in tree.body:
        if (
            isinstance(node, ast.Assign)
            and len(node.targets) == 1
            and isinstance(node.targets[0], ast.Name)
            and isinstance(node.value, ast.Constant)
        ):
            values[node.targets[0].id] = node.value.value
    want = {
        "VERSION": bundle.version,
        "GIT_SHA": bundle.git_sha,
        "DIRTY": False,
        "BUILT_FROM": "release",
    }
    if values != want:
        raise LauncherError(
            f"working copy release provenance mismatch at {prov_path}: got {values!r}, "
            f"expected {want!r}. Run `striim-test repair` to rebuild a clean working copy"
        )


def _parse_deps_sha256_file(path: Path) -> dict[str, str]:
    digests: dict[str, str] = {}
    for lineno, raw in enumerate(path.read_text(encoding="utf-8").splitlines(), 1):
        line = raw.strip()
        if not line or line.startswith("#"):
            continue
        parts = line.split()
        if len(parts) != 2 or not _HEX64_RE.fullmatch(parts[0].lower()):
            raise LauncherError(f"{path}:{lineno}: malformed deps.sha256 line")
        digests[parts[1]] = parts[0].lower()
    return digests


def _harness_sources(java_dir: Path) -> list[Path]:
    src_dir = java_dir / "src"
    sources = [p for p in src_dir.rglob("*") if p.is_file()] if src_dir.is_dir() else []
    pom = java_dir / "pom.xml"
    if pom.is_file():
        sources.append(pom)
    return sources


def _harness_source_digest(java_dir: Path, sources: list[Path]) -> tuple[list[str], str]:
    entries: dict[str, str] = {}
    for p in sources:
        rel = os.path.relpath(p, java_dir)
        entries[rel] = sha256_file(p)
    names = sorted(entries)
    payload = "".join(f"{entries[k]}  {k}\n" for k in names).encode("utf-8")
    return names, hashlib.sha256(payload).hexdigest()


def _expected_harness_jar_name(java_dir: Path) -> str | None:
    """Return ``inttest-harness.jar`` when ``pom.xml`` pins ``<finalName>${project.artifactId}</finalName>``."""
    pom = java_dir / "pom.xml"
    try:
        text = pom.read_text(encoding="utf-8")
    except OSError:
        return None
    if "<artifactId>inttest-harness</artifactId>" in text and "<finalName>${project.artifactId}</finalName>" in text:
        return "inttest-harness.jar"
    return None


def _select_harness_candidates(target_dir: Path) -> list[Path]:
    """Mirror ``inttest.harness._candidate_jars()`` exactly."""
    if not target_dir.is_dir():
        return []
    return sorted(
        p
        for p in target_dir.glob("inttest-harness*.jar")
        if not p.name.startswith("original-")
        and not p.name.endswith(("-sources.jar", "-javadoc.jar"))
    )


def _harness_target_valid(java_dir: Path, target_dir: Path) -> bool:
    candidates = _select_harness_candidates(target_dir)
    if len(candidates) != 1:
        return False
    selected = candidates[0]
    if selected.is_symlink() or not selected.is_file():
        return False
    expected_name = _expected_harness_jar_name(java_dir)
    if expected_name is not None and selected.name != expected_name:
        return False
    rec_path = selected.with_name(selected.name + ".sources")
    if rec_path.is_symlink() or not rec_path.is_file():
        return False
    try:
        doc = json.loads(rec_path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return False
    if not isinstance(doc, dict) or doc.get("schemaVersion") != 1:
        return False
    if doc.get("jarName") != selected.name:
        return False
    sources = _harness_sources(java_dir)
    src_names, src_digest = _harness_source_digest(java_dir, sources)
    if doc.get("sources") != src_names:
        return False
    if doc.get("sourcesSha256") != src_digest:
        return False
    if doc.get("jarSha256") != sha256_file(selected):
        return False
    jar_mtime = selected.stat().st_mtime
    if any(p.stat().st_mtime > jar_mtime for p in sources):
        return False
    return True


def revalidate_generated_outputs(
    work_dir: Path,
    bundle: ReleaseBundle,
    *,
    teradata_opt_in: str = "0",
) -> list[str]:
    """Revalidate generated outputs before reuse, removing any invalid ones so they are rebuilt.

    1. Staged third-party drivers under ``images/striim/deps/`` are checked against the verified
       ``deps.sha256``; any mismatching driver (or a leftover Teradata jar when opt-in is disabled)
       is removed along with stale image identity files.
    2. The integration shim jar selected by ``inttest.harness._candidate_jars()`` under
       ``scripts/integration/java/target/`` is checked against its recorded ``jarSha256`` bound to
       ``sourcesSha256`` and expected ``pom.xml`` finalName; any invalid/stale ``target/`` is
       removed so the harness rebuilds cleanly.
    """
    invalidated: list[str] = []
    teradata_enabled = (teradata_opt_in or "").strip() == "1"

    deps_sha_path = work_dir / _DEPS_SHA256_REL
    deps_dir = work_dir / _STRIIM_DEPS_DIR
    if deps_sha_path.is_file() and deps_dir.is_dir():
        shipped = _parse_deps_sha256_file(deps_sha_path)
        removed_driver = False
        for name, expected_sha in sorted(shipped.items()):
            staged = deps_dir / name
            if not staged.exists():
                continue
            if name == "terajdbc-20.00.00.46.jar" and not teradata_enabled:
                staged.unlink()
                invalidated.append(f"staged Teradata driver {name} removed (opt-in disabled)")
                removed_driver = True
                continue
            if staged.is_symlink() or not staged.is_file() or sha256_file(staged) != expected_sha:
                staged.unlink()
                invalidated.append(f"staged driver {name} did not match deps.sha256")
                removed_driver = True
        if removed_driver:
            for rel_id in sorted(_STRIIM_IDENTITY_FILES):
                p = work_dir / rel_id
                if p.exists() and not p.is_symlink():
                    p.unlink()

    java_dir = work_dir / _HARNESS_JAVA_DIR
    target_dir = work_dir / _HARNESS_TARGET_DIR
    if target_dir.exists():
        if target_dir.is_symlink() or not target_dir.is_dir() or not _harness_target_valid(java_dir, target_dir):
            shutil.rmtree(target_dir)
            invalidated.append("integration harness target/ failed hash/source revalidation")

    return invalidated
