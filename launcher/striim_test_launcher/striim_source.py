"""Striim source binding for the pip launcher (plain-clone mode).

The launcher resolves the Striim source once before exec from a single read of each input
and hands the clone only plain settings it already honours without downloading:

- Native (``STRIIM_URL``): exports the exact effective ``STRIIM_URL`` and
  ``SLT_STRIIM_NATIVE_ONLY=1``.
- Docker (shell ``SLT_STRIIM_DEPS_MANIFEST``): reads and validates the manifest once
  (checking third-party driver entries against the shipped ``deps.sha256``, with Teradata
  allowed only when opted in), feeds those exact bytes into the working-copy key, exports
  the resolved absolute manifest path and ``SLT_STRIIM_NATIVE_ONLY=0``, and re-checks the
  bound SHA-256 in ``_child_bootstrap`` immediately before handoff.
- No source: binds ``STRIIM_URL`` to an unroutable sentinel URL with a path component,
  ``SLT_STRIIM_NATIVE_ONLY=1``, and ``SLT_STRIIM_DEPS_MANIFEST`` to an existing unsatisfiable
  sentinel manifest file so every clone path that would provision or download refuses first,
  while ``list``, ``--dry-run``, integration runs, and integration-only ``doctor`` succeed.
- Contradictions (Docker manifest with ``SLT_STRIIM_NATIVE_ONLY=1``, both ``STRIIM_URL`` and
  ``SLT_STRIIM_DEPS_MANIFEST``, or unsupported ``SLT_STRIIM_PACKAGES_URL``): refused exit 2
  before exec.
"""
from __future__ import annotations

import hashlib
import json
import os
import re
import secrets
import stat
import tarfile
from dataclasses import dataclass
from pathlib import Path

from striim_test_launcher.errors import LauncherError
from striim_test_launcher.inventory import ReleaseBundle
from striim_test_launcher.project_binding import read_dotenv, resolve_framework_dotenv

DEPS_MANIFEST_ENV = "SLT_STRIIM_DEPS_MANIFEST"
PACKAGES_URL_ENV = "SLT_STRIIM_PACKAGES_URL"
NATIVE_ONLY_ENV = "SLT_STRIIM_NATIVE_ONLY"
TERADATA_JDBC_ENV = "SLT_TERADATA_JDBC"
TERADATA_JDBC_JAR = "terajdbc-20.00.00.46.jar"

DEPS_SHA256_REL = "scripts/live/services/striim/deps.sha256"
_DEPS_MANIFEST_KEYS = frozenset({"schemaVersion", "directory", "sha256"})
_HEX64_RE = re.compile(r"^[0-9a-f]{64}$")

# Plain 5737620 settings used when no Striim source is configured:
# - unsupported non-HTTP scheme ("disabled://") prevents requests from selecting any HTTP/HTTPS
#   adapter or routing credentials through HTTP_PROXY/HTTPS_PROXY, and doctor.url_problem()
#   rejects it immediately with exit 2 (CONFIG);
# - host/port 127.0.0.1:1 with path never probes :9080 so plugin._resolve_striim hits
#   `if native_only: raise RuntimeError(...)` without provisioning or adopting :9080;
# - an existing read-only (0o444) unsatisfiable sentinel manifest passes doctor.check_env (so
#   integration-only `doctor --case` exits 0) while causing any direct ensure_deps /
#   load_striim_deps_manifest call to fail with StriimDepsError and zero downloads.
NO_SOURCE_SENTINEL_URL = "disabled://127.0.0.1:1/no-striim-source-configured"
NO_SOURCE_MANIFEST_NAME = "no-striim-source-configured.json"
_NO_SOURCE_MANIFEST_BYTES = (
    json.dumps(
        {
            "directory": "no-striim-source-configured",
            "schemaVersion": 1,
            "sha256": {},
        },
        indent=2,
        sort_keys=True,
    )
    + "\n"
).encode("utf-8")

MISSING_SOURCE_MESSAGE = (
    "no Striim source configured; set STRIIM_URL (native mode) or export "
    f"{DEPS_MANIFEST_ENV} in the shell (Docker mode)"
)

SHELL_ONLY_SOURCE_KEYS = (DEPS_MANIFEST_ENV, PACKAGES_URL_ENV)


@dataclass(frozen=True)
class ValidatedManifest:
    path: Path
    sha256: str
    directory: Path
    digests: dict[str, str]


def _is_hex64(value: object) -> bool:
    return isinstance(value, str) and bool(_HEX64_RE.fullmatch(value.lower()))


def resolve_striim_home(env: dict[str, str], caller_cwd: Path) -> str | None:
    """Resolve a caller-relative ``STRIIM_HOME`` once against ``caller_cwd`` before any tier
    changes directory. Does not expand ``~`` (matching ``livetest.releases.detect_release``)."""
    raw = (env.get("STRIIM_HOME") or "").strip()
    if not raw:
        return None
    p = Path(raw)
    if p.is_absolute():
        return raw
    return str((caller_cwd / p).resolve())


def check_shell_only_source_keys(
    env: dict[str, str],
    project_root: Path | None,
    cwd: Path | None = None,
) -> None:
    """Refuse ``SLT_STRIIM_DEPS_MANIFEST`` and ``SLT_STRIIM_PACKAGES_URL`` in dotenv files,
    and refuse unsupported ``SLT_STRIIM_PACKAGES_URL`` in the shell."""
    candidates: list[Path] = []
    if project_root is not None:
        candidates.append(project_root / ".env")
    fw_dotenv = resolve_framework_dotenv(env, cwd)
    if fw_dotenv is not None and fw_dotenv not in candidates:
        candidates.append(fw_dotenv)
    for path in candidates:
        vals = read_dotenv(path)
        for key in SHELL_ONLY_SOURCE_KEYS:
            if (vals.get(key) or "").strip():
                raise LauncherError(
                    f"{key} is set in {path}, but Striim installer sources must be "
                    f"exported in the shell environment (not in .env)"
                )
    if (env.get(PACKAGES_URL_ENV) or "").strip():
        raise LauncherError(
            f"{PACKAGES_URL_ENV} is not supported; provide Striim via STRIIM_URL (native mode) "
            f"or export {DEPS_MANIFEST_ENV} in the shell (Docker mode)"
        )


def effective_striim_url(
    env: dict[str, str],
    project_root: Path | None,
    cwd: Path | None = None,
) -> tuple[str, str]:
    """Return ``(url, origin)`` matching clone precedence: shell > project ``.env`` >
    ``SLT_FRAMEWORK_DOTENV`` (``machine.env`` refuses ``STRIIM_URL`` as a lane key).
    ``origin`` is ``"env"``, ``"dotenv"``, or ``""``."""
    shell_val = (env.get("STRIIM_URL") or "").strip()
    if shell_val:
        return shell_val, "env"
    if project_root is not None:
        proj_val = (read_dotenv(project_root / ".env").get("STRIIM_URL") or "").strip()
        if proj_val:
            return proj_val, "dotenv"
    fw_dotenv = resolve_framework_dotenv(env, cwd)
    if fw_dotenv is not None:
        fw_val = (read_dotenv(fw_dotenv).get("STRIIM_URL") or "").strip()
        if fw_val:
            return fw_val, "dotenv"
    return "", ""


def effective_native_only(
    env: dict[str, str],
    project_root: Path | None,
    cwd: Path | None = None,
) -> str:
    """Resolve raw ``SLT_STRIIM_NATIVE_ONLY`` across shell > project ``.env`` >
    ``SLT_FRAMEWORK_DOTENV``, preserving whitespace so ``parse_native_only_flag`` matches
    ``livetest.paths.parse_flag`` (where ``' 1'`` is invalid)."""
    shell_raw = env.get(NATIVE_ONLY_ENV)
    if shell_raw is not None and shell_raw.strip():
        return shell_raw
    if project_root is not None:
        proj_val = read_dotenv(project_root / ".env").get(NATIVE_ONLY_ENV)
        if proj_val is not None and proj_val.strip():
            return proj_val
    fw_dotenv = resolve_framework_dotenv(env, cwd)
    if fw_dotenv is not None:
        fw_val = read_dotenv(fw_dotenv).get(NATIVE_ONLY_ENV)
        if fw_val is not None and fw_val.strip():
            return fw_val
    return ""


def parse_native_only_flag(raw: str | None) -> bool:
    """Validate ``SLT_STRIIM_NATIVE_ONLY`` with ``livetest.paths.parse_flag``'s exact rule:
    ``'1'`` -> True, ``'0'`` or unset/blank -> False, anything else (including ``'true'`` and
    ``' 1'``) raises ``LauncherError`` (exit 2) naming the switch."""
    value = raw or ""
    if value in ("0", "1"):
        return value == "1"
    if not value.strip():
        return False
    raise LauncherError(
        f"{NATIVE_ONLY_ENV}={raw!r}: a switch is 1 (on) or 0 (off), and unset is off. "
        f"Set it to 1 or 0, or unset it."
    )


def load_shipped_driver_digests(bundle: ReleaseBundle) -> dict[str, str]:
    """Read shipped third-party driver digests from ``deps.sha256`` inside the verified payload."""
    if DEPS_SHA256_REL not in bundle.entries:
        return {}
    expected_sha = bundle.entries[DEPS_SHA256_REL].sha256
    with tarfile.open(bundle.payload_path, "r:gz") as tf:
        try:
            member = tf.getmember(DEPS_SHA256_REL)
        except KeyError as exc:
            raise LauncherError(f"payload archive missing {DEPS_SHA256_REL}") from exc
        fh = tf.extractfile(member)
        if fh is None:
            raise LauncherError(f"cannot read {DEPS_SHA256_REL} from payload archive")
        raw = fh.read()
    if hashlib.sha256(raw).hexdigest() != expected_sha:
        raise LauncherError(f"{DEPS_SHA256_REL} digest mismatch in payload archive")
    digests: dict[str, str] = {}
    for lineno, line in enumerate(raw.decode("utf-8").splitlines(), 1):
        line = line.strip()
        if not line or line.startswith("#"):
            continue
        parts = line.split()
        if len(parts) != 2 or not _is_hex64(parts[0]):
            raise LauncherError(f"{DEPS_SHA256_REL}:{lineno}: invalid digest entry")
        digests[parts[1]] = parts[0].lower()
    return digests


def read_and_validate_manifest(
    manifest_path: Path,
    bundle: ReleaseBundle,
    *,
    teradata_opt_in: str = "0",
) -> ValidatedManifest:
    """Read ``manifest_path`` ONCE, validate its schema, directory confinement, and third-party
    driver digests against shipped ``deps.sha256`` (Teradata allowed only when opted in), and
    return its exact bytes SHA-256 for both working-copy keying and bootstrap verification."""
    mpath = manifest_path.resolve()
    if not mpath.is_file():
        raise LauncherError(f"{DEPS_MANIFEST_ENV} does not exist: {mpath}")
    try:
        raw_bytes = mpath.read_bytes()
        text = raw_bytes.decode("utf-8")
    except (OSError, UnicodeDecodeError) as exc:
        raise LauncherError(
            f"cannot read {DEPS_MANIFEST_ENV} {mpath}: {exc.__class__.__name__}"
        ) from exc
    manifest_sha = hashlib.sha256(raw_bytes).hexdigest()

    try:
        data = json.loads(text)
    except ValueError as exc:
        raise LauncherError(f"{DEPS_MANIFEST_ENV} {mpath} is not valid JSON: {exc}") from exc
    if not isinstance(data, dict):
        raise LauncherError(f"{DEPS_MANIFEST_ENV} {mpath} must be a JSON object")
    unknown = sorted(set(data) - _DEPS_MANIFEST_KEYS)
    if unknown:
        raise LauncherError(f"{DEPS_MANIFEST_ENV} {mpath}: unknown field(s) {unknown}")
    schema_ver = data.get("schemaVersion")
    if type(schema_ver) is not int or schema_ver != 1:
        raise LauncherError(
            f"{DEPS_MANIFEST_ENV} {mpath}: unsupported schemaVersion {schema_ver!r} (expected 1)"
        )
    directory = data.get("directory")
    if not isinstance(directory, str) or not directory.strip():
        raise LauncherError(
            f"{DEPS_MANIFEST_ENV} {mpath}: directory must be a non-empty relative path"
        )
    if Path(directory).is_absolute():
        raise LauncherError(
            f"{DEPS_MANIFEST_ENV} {mpath}: directory must be relative to the manifest file"
        )
    base = mpath.parent
    ddir = (base / directory).resolve()
    if ddir != base and base not in ddir.parents:
        raise LauncherError(
            f"{DEPS_MANIFEST_ENV} {mpath}: directory {directory!r} escapes {base}"
        )
    if not ddir.is_dir():
        raise LauncherError(
            f"{DEPS_MANIFEST_ENV} {mpath}: directory {directory!r} does not exist"
        )
    raw_digests = data.get("sha256")
    if not isinstance(raw_digests, dict) or not raw_digests:
        raise LauncherError(
            f"{DEPS_MANIFEST_ENV} {mpath}: sha256 must be a non-empty object"
        )
    digests: dict[str, str] = {}
    for name, digest in raw_digests.items():
        if not isinstance(name, str) or not name or name in (".", "..") or "/" in name or "\\" in name:
            raise LauncherError(
                f"{DEPS_MANIFEST_ENV} {mpath}: sha256 key {name!r} is not a plain filename"
            )
        if not _is_hex64(digest):
            raise LauncherError(
                f"{DEPS_MANIFEST_ENV} {mpath}: sha256 value for {name} is not a 64-hex digest"
            )
        digests[name] = digest.lower()

    shipped = load_shipped_driver_digests(bundle)
    if shipped:
        td_enabled = (teradata_opt_in or "").strip() == "1"
        if not td_enabled and TERADATA_JDBC_JAR in digests:
            raise LauncherError(
                f"{DEPS_MANIFEST_ENV} {mpath}: {TERADATA_JDBC_JAR} is only allowed when "
                f"{TERADATA_JDBC_ENV}=1"
            )
        for name, expected_sha in sorted(shipped.items()):
            if name == TERADATA_JDBC_JAR:
                if not td_enabled:
                    continue
                if name not in digests:
                    raise LauncherError(
                        f"{DEPS_MANIFEST_ENV} {mpath}: {TERADATA_JDBC_ENV}=1 requires "
                        f"{TERADATA_JDBC_JAR} in sha256"
                    )
            elif name not in digests:
                raise LauncherError(
                    f"{DEPS_MANIFEST_ENV} {mpath}: missing required third-party driver {name}"
                )
            if digests[name] != expected_sha:
                raise LauncherError(
                    f"{DEPS_MANIFEST_ENV} {mpath}: digest mismatch for third-party driver "
                    f"{name} against shipped {DEPS_SHA256_REL}"
                )

    return ValidatedManifest(path=mpath, sha256=manifest_sha, directory=ddir, digests=digests)


def ensure_no_source_manifest(app_data_dir: Path) -> Path:
    """Create or verify the launcher's read-only unsatisfiable sentinel manifest used in
    no-source mode so any clone provisioning call fails before any download."""
    if app_data_dir.is_symlink():
        raise LauncherError(f"launcher data directory {app_data_dir} must not be a symlink")
    app_data_dir.mkdir(parents=True, exist_ok=True)
    dest = app_data_dir / NO_SOURCE_MANIFEST_NAME
    if dest.is_symlink():
        raise LauncherError(f"refusing symlink at sentinel manifest path: {dest}")
    if dest.is_file():
        st = dest.lstat()
        if (
            stat.S_IMODE(st.st_mode) == 0o444
            and st.st_nlink == 1
            and dest.read_bytes() == _NO_SOURCE_MANIFEST_BYTES
        ):
            return dest.resolve()
    tmp = app_data_dir / f".{NO_SOURCE_MANIFEST_NAME}.tmp-{os.getpid()}-{secrets.token_hex(4)}"
    nofollow = getattr(os, "O_NOFOLLOW", 0)
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_EXCL | nofollow, 0o444)
    try:
        with os.fdopen(fd, "wb") as fh:
            fh.write(_NO_SOURCE_MANIFEST_BYTES)
            fh.flush()
        os.chmod(tmp, 0o444)
        os.replace(tmp, dest)
    except BaseException:
        try:
            if tmp.is_symlink() or tmp.exists():
                tmp.unlink()
        except OSError:
            pass
        raise
    return dest.resolve()
