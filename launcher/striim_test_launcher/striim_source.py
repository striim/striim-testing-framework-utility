"""Striim source binding (native vs Docker manifest/packages URL) and write-once installer store."""
from __future__ import annotations

import hashlib
import json
import os
import re
import secrets
import tarfile
import time
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path

import yaml

from striim_test_launcher.errors import LauncherError
from striim_test_launcher.platform_paths import user_data_root
from striim_test_launcher.project_binding import (
    BoundProject,
    _machine_env_path,
    read_dotenv,
    resolve_against,
    resolve_framework_dotenv,
)

DEPS_MANIFEST_ENV = "SLT_STRIIM_DEPS_MANIFEST"
PACKAGES_URL_ENV = "SLT_STRIIM_PACKAGES_URL"
NATIVE_ONLY_ENV = "SLT_STRIIM_NATIVE_ONLY"
TERADATA_JDBC_ENV = "SLT_TERADATA_JDBC"
TERADATA_JDBC_JAR = "terajdbc-20.00.00.46.jar"

# Private non-SLT_* hints handed from launcher to doctor (never added to doctor.known_keys).
INTERNAL_PACKAGES_URL_ENV = "_STRIIM_TEST_PACKAGES_URL"
INTERNAL_MISSING_SOURCE_HINT_ENV = "_STRIIM_TEST_MISSING_SOURCE_HINT"

DEFAULT_STRIIM_VERSION = "5.4.2"
DEPS_SHA256_REL = "scripts/live/services/striim/deps.sha256"

DEFAULT_DOWNLOAD_TIMEOUT_S = 60.0
DEFAULT_DOWNLOAD_TOTAL_TIMEOUT_S = 1800.0
DEFAULT_STORE_LOCK_TIMEOUT_S = 30.0
DEFAULT_MAX_DEB_BYTES = 8 * 1024 * 1024 * 1024
DEFAULT_MAX_DRIVER_BYTES = 512 * 1024 * 1024
_MAX_REDIRECTS = 5
_CHUNK_SIZE = 1 << 20
_HEX64_RE = re.compile(r"^[0-9a-f]{64}$")

MISSING_SOURCE_MESSAGE = (
    "no Striim source configured: set STRIIM_URL (in the shell or project .env) for native mode, "
    f"or export {DEPS_MANIFEST_ENV} or {PACKAGES_URL_ENV} in the shell for Docker mode"
)

# Published third-party driver URLs (kept in sync with download-dependencies.sh; never bundled).
THIRD_PARTY_URLS: dict[str, str] = {
    "sqljdbc_6.0.8112.200_enu.tar.gz": (
        "https://download.microsoft.com/download/0/2/A/"
        "02AAE597-3865-456C-AE7F-613F99F850A8/sqljdbc_6.0.8112.200_enu.tar.gz"
    ),
    "mysql-connector-java-8.0.30.zip": (
        "https://cdn.mysql.com/archives/mysql-connector-java-8.0/mysql-connector-java-8.0.30.zip"
    ),
    "vertica-jdbc-25.3.0-0.jar": (
        "https://repo1.maven.org/maven2/com/vertica/jdbc/vertica-jdbc/25.3.0-0/"
        "vertica-jdbc-25.3.0-0.jar"
    ),
    "jmx_prometheus_javaagent-0.16.1.jar": (
        "https://repo1.maven.org/maven2/io/prometheus/jmx/jmx_prometheus_javaagent/0.16.1/"
        "jmx_prometheus_javaagent-0.16.1.jar"
    ),
    "instantclient-basic-linux.x64-21.6.0.0.0dbru.zip": (
        "https://download.oracle.com/otn_software/linux/instantclient/216000/"
        "instantclient-basic-linux.x64-21.6.0.0.0dbru.zip"
    ),
    TERADATA_JDBC_JAR: (
        "https://repo1.maven.org/maven2/com/teradata/jdbc/terajdbc/20.00.00.46/"
        "terajdbc-20.00.00.46.jar"
    ),
}

REQUIRED_THIRD_PARTY_NAMES: tuple[str, ...] = (
    "sqljdbc_6.0.8112.200_enu.tar.gz",
    "mysql-connector-java-8.0.30.zip",
    "vertica-jdbc-25.3.0-0.jar",
    "jmx_prometheus_javaagent-0.16.1.jar",
    "instantclient-basic-linux.x64-21.6.0.0.0dbru.zip",
)


def required_deb_names(version: str = DEFAULT_STRIIM_VERSION) -> list[str]:
    return [
        f"striim-dbms-{version}-Linux.deb",
        f"striim-node-{version}-Linux.deb",
        f"striim-agent-{version}-Linux.deb",
        f"striim-samples-{version}-Linux.deb",
    ]


def required_third_party_names(*, teradata: bool = False) -> list[str]:
    names = list(REQUIRED_THIRD_PARTY_NAMES)
    if teradata:
        names.append(TERADATA_JDBC_JAR)
    return names


def is_teradata_enabled(teradata_opt_in: str | None) -> bool:
    return (teradata_opt_in or "").strip() == "1"


def resolve_striim_version(env: dict[str, str]) -> str:
    """Mirror ``livetest.releases.resolve_release(env)['STRIIM_VERSION']``."""
    home = (env.get("STRIIM_HOME") or "").strip()
    if not home:
        return DEFAULT_STRIIM_VERSION
    lib = Path(home).expanduser() / "lib"
    if not lib.is_dir():
        raise LauncherError(
            f"STRIIM_HOME={home!r}: no Platform-*.jar under {lib} — set STRIIM_HOME to a Striim install root"
        )
    plats = sorted(
        p
        for p in lib.glob("Platform-*.jar")
        if not p.name.endswith(("-sources.jar", "-javadoc.jar"))
    )
    if not plats:
        raise LauncherError(
            f"STRIIM_HOME={home!r}: no Platform-*.jar under {lib} — set STRIIM_HOME to a Striim install root"
        )
    if len(plats) > 1:
        raise LauncherError(
            f"STRIIM_HOME={home!r}: ambiguous install with multiple Platform-*.jar under {lib}: "
            f"{[p.name for p in plats]}"
        )
    return plats[0].name[len("Platform-") : -len(".jar")]


def effective_striim_url(
    env: dict[str, str],
    project_root: Path | None,
    cwd: Path | None = None,
) -> str:
    """Resolve effective ``STRIIM_URL``: shell > project ``.env`` > ``SLT_FRAMEWORK_DOTENV``.

    Never reads ``machine.env`` (``STRIIM_URL`` is a lane key).
    """
    shell_val = (env.get("STRIIM_URL") or "").strip()
    if shell_val:
        return shell_val
    if project_root is not None:
        proj_val = (read_dotenv(project_root / ".env").get("STRIIM_URL") or "").strip()
        if proj_val:
            return proj_val
    clone_dotenv = resolve_framework_dotenv(env, cwd)
    if clone_dotenv is not None:
        clone_val = (read_dotenv(clone_dotenv).get("STRIIM_URL") or "").strip()
        if clone_val:
            return clone_val
    return ""


def check_shell_only_source_keys(
    env: dict[str, str],
    project_root: Path | None,
    cwd: Path | None = None,
) -> None:
    """Refuse ``SLT_STRIIM_DEPS_MANIFEST`` and ``SLT_STRIIM_PACKAGES_URL`` in dotenv files."""
    files_to_check: list[Path] = []
    if project_root is not None:
        files_to_check.append(project_root / ".env")
    clone_dotenv = resolve_framework_dotenv(env, cwd)
    if clone_dotenv is not None and clone_dotenv not in files_to_check:
        files_to_check.append(clone_dotenv)
    mpath = _machine_env_path(env)
    if mpath not in files_to_check:
        files_to_check.append(mpath)

    for path in files_to_check:
        vals = read_dotenv(path)
        for key in (DEPS_MANIFEST_ENV, PACKAGES_URL_ENV):
            if (vals.get(key) or "").strip():
                raise LauncherError(
                    f"{key} is set in {path}, but Striim installer sources are refused in "
                    f".env files; export {key} in the shell instead"
                )


def validate_packages_url(raw: str) -> str:
    """Validate and normalize ``SLT_STRIIM_PACKAGES_URL`` (``http://``, ``https://``, or ``file://``)."""
    val = (raw or "").strip()
    if not val:
        raise LauncherError(f"{PACKAGES_URL_ENV} must not be empty")
    parsed = urllib.parse.urlsplit(val)
    scheme = parsed.scheme.lower()
    if scheme not in ("http", "https", "file"):
        raise LauncherError(
            f"{PACKAGES_URL_ENV}={raw!r} must use http://, https://, or file:// (got {scheme!r})"
        )
    if parsed.query or parsed.fragment:
        raise LauncherError(
            f"{PACKAGES_URL_ENV}={raw!r} must be a base URL with no query string or fragment"
        )
    if scheme in ("http", "https"):
        try:
            _ = parsed.port
        except ValueError as exc:
            raise LauncherError(f"{PACKAGES_URL_ENV}={raw!r} is not a valid URL: {exc}") from exc
        if not parsed.hostname:
            raise LauncherError(f"{PACKAGES_URL_ENV}={raw!r} has no host")
        return val.rstrip("/")
    # file://
    if parsed.netloc not in ("", "localhost"):
        raise LauncherError(
            f"{PACKAGES_URL_ENV}={raw!r} with file:// must target the local filesystem"
        )
    local_dir = Path(urllib.request.url2pathname(parsed.path))
    if not local_dir.is_absolute():
        raise LauncherError(f"{PACKAGES_URL_ENV}={raw!r} with file:// must use an absolute path")
    return val.rstrip("/")


def packages_store_dir(
    normalized_url: str,
    version: str,
    env: dict[str, str],
    *,
    platform: str | None = None,
) -> Path:
    """User-data-dir store for one ``(normalized_url, version)`` installer set."""
    digest = hashlib.sha256(f"{normalized_url}\n{version}\n".encode("utf-8")).hexdigest()[:16]
    return user_data_root(env, platform=platform) / "installers" / digest


def existing_packages_manifest(
    normalized_url: str,
    version: str,
    env: dict[str, str],
    *,
    platform: str | None = None,
) -> Path | None:
    """Return the already-written manifest path for ``(normalized_url, version)`` without downloading."""
    store = packages_store_dir(normalized_url, version, env, platform=platform)
    manifest = store / "manifest.json"
    if store.is_symlink() or manifest.is_symlink() or not manifest.is_file():
        return None
    return manifest.resolve()


def parse_deps_sha256(text: str, source_label: str) -> dict[str, str]:
    """Parse ``<sha256>  <filename>`` lines from ``deps.sha256``."""
    out: dict[str, str] = {}
    for lineno, raw in enumerate(text.splitlines(), 1):
        line = raw.strip()
        if not line or line.startswith("#"):
            continue
        parts = line.split()
        if len(parts) != 2 or not _HEX64_RE.fullmatch(parts[0].lower()):
            raise LauncherError(f"{source_label}:{lineno}: invalid deps.sha256 entry")
        name = parts[1]
        if "/" in name or "\\" in name or name in (".", ".."):
            raise LauncherError(f"{source_label}:{lineno}: unsafe filename {name!r}")
        out[name] = parts[0].lower()
    if not out:
        raise LauncherError(f"{source_label}: no dependency digests found")
    return out


def read_bundle_deps_sha256(bundle) -> dict[str, str]:
    """Read and cryptographically verify ``scripts/live/services/striim/deps.sha256`` from ``bundle``."""
    entry = bundle.entries.get(DEPS_SHA256_REL)
    if entry is None:
        raise LauncherError(f"installed release bundle is missing {DEPS_SHA256_REL}")
    try:
        with tarfile.open(bundle.payload_path, "r:gz") as tf:
            member = tf.getmember(DEPS_SHA256_REL)
            if not member.isreg():
                raise LauncherError(f"{DEPS_SHA256_REL} in payload is not a regular file")
            src = tf.extractfile(member)
            if src is None:
                raise LauncherError(f"cannot read {DEPS_SHA256_REL} from payload")
            data = src.read()
    except LauncherError:
        raise
    except (OSError, KeyError, tarfile.TarError) as exc:
        raise LauncherError(f"cannot read {DEPS_SHA256_REL} from payload: {exc}") from exc
    if hashlib.sha256(data).hexdigest() != entry.sha256:
        raise LauncherError(f"{DEPS_SHA256_REL} digest mismatch in installed payload")
    return parse_deps_sha256(data.decode("utf-8"), DEPS_SHA256_REL)


def _sha256_file(path: Path) -> str:
    h = hashlib.sha256()
    with path.open("rb") as fh:
        for chunk in iter(lambda: fh.read(_CHUNK_SIZE), b""):
            h.update(chunk)
    return h.hexdigest()


def _write_json_atomic(path: Path, payload: dict) -> None:
    if path.is_symlink():
        raise LauncherError(f"refusing to write through symlink: {path}")
    data = (json.dumps(payload, indent=2, sort_keys=True) + "\n").encode("utf-8")
    tmp = path.with_name(f".{path.name}.tmp-{os.getpid()}-{secrets.token_hex(6)}")
    nofollow = getattr(os, "O_NOFOLLOW", 0)
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_EXCL | nofollow, 0o644)
    try:
        with os.fdopen(fd, "wb") as fh:
            fh.write(data)
            fh.flush()
            os.fsync(fh.fileno())
        os.replace(tmp, path)
    except BaseException:
        try:
            if tmp.is_symlink() or tmp.exists():
                tmp.unlink()
        except OSError:
            pass
        raise


class _SafeHttpRedirectHandler(urllib.request.HTTPRedirectHandler):
    """Allow HTTP/HTTPS redirects only (never to file:// or ftp://) and bound redirect hops."""

    def __init__(self, max_redirects: int = _MAX_REDIRECTS):
        self._max_redirects = max_redirects

    def http_error_302(self, req, fp, code, msg, headers):
        loc = headers.get("location") or headers.get("uri")
        if loc:
            resolved = urllib.parse.urljoin(req.full_url, loc)
            scheme = urllib.parse.urlsplit(resolved).scheme.lower()
            if scheme not in ("http", "https"):
                raise LauncherError(
                    f"refused redirect to unsupported URL scheme {scheme!r} while downloading {req.full_url}"
                )
        count = getattr(req, "_striim_redirect_count", 0) + 1
        if count > self._max_redirects:
            raise LauncherError(
                f"too many redirects (>{self._max_redirects}) while downloading {req.full_url}"
            )
        req._striim_redirect_count = count
        return super().http_error_302(req, fp, code, msg, headers)

    http_error_301 = http_error_303 = http_error_307 = http_error_308 = http_error_302

    def redirect_request(self, req, fp, code, msg, headers, newurl):
        new_req = super().redirect_request(req, fp, code, msg, headers, newurl)
        if new_req is not None:
            new_req._striim_redirect_count = getattr(req, "_striim_redirect_count", 0)
        return new_req


def _download_file(
    url: str,
    dest: Path,
    *,
    timeout_s: float,
    total_timeout_s: float,
    max_bytes: int,
    expected_sha256: str | None = None,
    label: str,
) -> str:
    """Download ``url`` into a unique temp file beside ``dest``, validate completeness/size/digest,
    and atomically rename into ``dest``. Partial files are always deleted on failure."""
    parsed = urllib.parse.urlsplit(url)
    scheme = parsed.scheme.lower()
    if scheme not in ("http", "https", "file"):
        raise LauncherError(f"unsupported download URL scheme for {label}: {url!r}")
    if dest.is_symlink():
        raise LauncherError(f"refusing to overwrite symlink in installer store: {dest}")

    tmp = dest.with_name(f".{dest.name}.part-{os.getpid()}-{secrets.token_hex(6)}")
    nofollow = getattr(os, "O_NOFOLLOW", 0)
    deadline = time.monotonic() + total_timeout_s
    hasher = hashlib.sha256()
    total_read = 0
    expected_length: int | None = None

    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_EXCL | nofollow, 0o644)
    try:
        with os.fdopen(fd, "wb") as out_fh:
            if scheme == "file":
                src_path = Path(urllib.request.url2pathname(parsed.path))
                if not src_path.is_file():
                    raise LauncherError(f"installer file not found at {url!r} ({label})")
                try:
                    st = src_path.stat()
                except OSError as exc:
                    raise LauncherError(f"cannot stat {url!r} ({label}): {exc}") from exc
                if st.st_size > max_bytes:
                    raise LauncherError(
                        f"{label} exceeds size limit ({st.st_size} > {max_bytes} bytes)"
                    )
                expected_length = st.st_size
                with src_path.open("rb") as src_fh:
                    while True:
                        if time.monotonic() > deadline:
                            raise LauncherError(
                                f"download timed out for {label} after {total_timeout_s:g}s"
                            )
                        chunk = src_fh.read(_CHUNK_SIZE)
                        if not chunk:
                            break
                        total_read += len(chunk)
                        if total_read > max_bytes:
                            raise LauncherError(
                                f"{label} exceeded size limit ({max_bytes} bytes) while reading"
                            )
                        hasher.update(chunk)
                        out_fh.write(chunk)
            else:
                opener = urllib.request.build_opener(_SafeHttpRedirectHandler())
                req = urllib.request.Request(url, headers={"User-Agent": "striim-test-launcher"})
                try:
                    resp = opener.open(req, timeout=timeout_s)
                except LauncherError:
                    raise
                except urllib.error.HTTPError as exc:
                    raise LauncherError(
                        f"failed to download {label} from {url}: HTTP {exc.code}"
                    ) from exc
                except (urllib.error.URLError, TimeoutError, OSError) as exc:
                    reason = getattr(exc, "reason", exc)
                    if isinstance(reason, TimeoutError) or "timed out" in str(reason).lower():
                        raise LauncherError(
                            f"download timed out for {label} from {url} (timeout {timeout_s:g}s)"
                        ) from exc
                    raise LauncherError(f"failed to download {label} from {url}: {reason}") from exc

                with resp:
                    cl_header = resp.headers.get("Content-Length") if resp.headers else None
                    if cl_header is not None and cl_header.strip():
                        try:
                            expected_length = int(cl_header.strip())
                        except ValueError as exc:
                            raise LauncherError(
                                f"invalid Content-Length header {cl_header!r} for {label}"
                            ) from exc
                        if expected_length < 0:
                            raise LauncherError(
                                f"invalid Content-Length header {cl_header!r} for {label}"
                            )
                        if expected_length > max_bytes:
                            raise LauncherError(
                                f"{label} exceeds size limit ({expected_length} > {max_bytes} bytes)"
                            )
                    while True:
                        if time.monotonic() > deadline:
                            raise LauncherError(
                                f"download timed out for {label} from {url} after {total_timeout_s:g}s"
                            )
                        try:
                            chunk = resp.read(_CHUNK_SIZE)
                        except (TimeoutError, OSError) as exc:
                            if isinstance(exc, TimeoutError) or "timed out" in str(exc).lower():
                                raise LauncherError(
                                    f"download timed out for {label} from {url} (timeout {timeout_s:g}s)"
                                ) from exc
                            raise LauncherError(
                                f"download interrupted (partial transfer) for {label} from {url}: {exc}"
                            ) from exc
                        if not chunk:
                            break
                        total_read += len(chunk)
                        if total_read > max_bytes:
                            raise LauncherError(
                                f"{label} exceeded size limit ({max_bytes} bytes) during download"
                            )
                        hasher.update(chunk)
                        out_fh.write(chunk)

            if total_read == 0:
                raise LauncherError(f"partial/empty download refused for {label} from {url}")
            if expected_length is not None and total_read != expected_length:
                raise LauncherError(
                    f"partial/truncated download refused for {label} from {url}: "
                    f"received {total_read} of {expected_length} bytes"
                )
            got_sha = hasher.hexdigest()
            if expected_sha256 is not None and got_sha != expected_sha256:
                raise LauncherError(
                    f"digest mismatch for {label} from {url}: downloaded file changed from "
                    f"expected SHA-256 (refusing to re-pin)"
                )
            out_fh.flush()
            os.fsync(out_fh.fileno())

        os.replace(tmp, dest)
        return got_sha
    except BaseException:
        try:
            if tmp.is_symlink() or tmp.exists():
                tmp.unlink()
        except OSError:
            pass
        raise


def _read_existing_pins(pins_path: Path, manifest_path: Path) -> dict[str, str]:
    """Load recorded write-once digests from ``pins.json`` and ``manifest.json`` and verify consistency."""
    pins: dict[str, str] = {}

    def _load(path: Path, *, required_schema: int) -> dict[str, str]:
        if path.is_symlink():
            raise LauncherError(f"refusing symlink in installer store: {path}")
        if not path.exists():
            return {}
        try:
            doc = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, ValueError) as exc:
            raise LauncherError(f"cannot read installer store record {path}: {exc}") from exc
        if not isinstance(doc, dict) or doc.get("schemaVersion") != required_schema:
            raise LauncherError(f"invalid schema in installer store record {path}")
        raw_sha = doc.get("sha256")
        if not isinstance(raw_sha, dict):
            raise LauncherError(f"invalid sha256 map in installer store record {path}")
        parsed: dict[str, str] = {}
        for k, v in raw_sha.items():
            if not isinstance(k, str) or not k or "/" in k or "\\" in k:
                raise LauncherError(f"invalid entry name {k!r} in {path}")
            if not isinstance(v, str) or not _HEX64_RE.fullmatch(v.lower()):
                raise LauncherError(f"invalid sha256 for {k!r} in {path}")
            parsed[k] = v.lower()
        return parsed

    from_pins = _load(pins_path, required_schema=1)
    from_manifest = _load(manifest_path, required_schema=1)
    for k, v in from_pins.items():
        if k in from_manifest and from_manifest[k] != v:
            raise LauncherError(
                f"installer store pin conflict for {k!r} between {pins_path} and {manifest_path}"
            )
        pins[k] = v
    for k, v in from_manifest.items():
        pins.setdefault(k, v)
    return pins


def _acquire_store_lock(lock_path: Path, timeout_s: float) -> int:
    import fcntl

    if lock_path.parent.is_symlink():
        raise LauncherError(f"installer store directory {lock_path.parent} is a symlink")
    lock_path.parent.mkdir(parents=True, exist_ok=True)
    if lock_path.is_symlink():
        raise LauncherError(f"installer store lock {lock_path} is a symlink")
    nofollow = getattr(os, "O_NOFOLLOW", 0)
    fd = os.open(lock_path, os.O_RDWR | os.O_CREAT | nofollow, 0o600)
    deadline = time.monotonic() + timeout_s
    try:
        while True:
            try:
                fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
                return fd
            except BlockingIOError:
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    raise LauncherError(
                        f"installer store {lock_path.parent} is busy (lock not acquired within {timeout_s:g}s)"
                    ) from None
                time.sleep(min(0.05, remaining))
    except BaseException:
        try:
            os.close(fd)
        except OSError:
            pass
        raise


def ensure_packages_manifest(
    packages_url: str,
    version: str,
    env: dict[str, str],
    bundle,
    *,
    teradata_opt_in: str = "0",
    platform: str | None = None,
    driver_urls: dict[str, str] | None = None,
    timeout_s: float = DEFAULT_DOWNLOAD_TIMEOUT_S,
    total_timeout_s: float = DEFAULT_DOWNLOAD_TOTAL_TIMEOUT_S,
    max_deb_bytes: int = DEFAULT_MAX_DEB_BYTES,
    max_driver_bytes: int = DEFAULT_MAX_DRIVER_BYTES,
    lock_timeout_s: float = DEFAULT_STORE_LOCK_TIMEOUT_S,
) -> Path:
    """Download/verify Striim ``.deb``s from ``packages_url`` and third-party drivers from their
    published URLs into the user data dir, record write-once installer pins in ``manifest.json``,
    and verify every file against its recorded/shipped digest on every run.

    A changed file at the same URL (or on disk) is refused with exit 2 and never silently re-pinned.
    Returns the resolved absolute path to the store's ``manifest.json``.
    """
    normalized_url = validate_packages_url(packages_url)
    shipped_drivers = read_bundle_deps_sha256(bundle)
    teradata = is_teradata_enabled(teradata_opt_in)
    deb_names = required_deb_names(version)
    driver_names = required_third_party_names(teradata=teradata)
    url_map = dict(THIRD_PARTY_URLS)
    if driver_urls:
        url_map.update(driver_urls)

    store_dir = packages_store_dir(normalized_url, version, env, platform=platform)
    if store_dir.is_symlink():
        raise LauncherError(f"installer store path {store_dir} is a symlink")
    store_dir.mkdir(parents=True, exist_ok=True)
    lock_fd = _acquire_store_lock(store_dir / ".store.lock", lock_timeout_s)
    try:
        files_dir = store_dir / "files"
        if files_dir.is_symlink():
            raise LauncherError(f"installer store files dir {files_dir} is a symlink")
        files_dir.mkdir(parents=True, exist_ok=True)

        source_path = store_dir / "source.json"
        pins_path = store_dir / "pins.json"
        manifest_path = store_dir / "manifest.json"

        if source_path.is_symlink():
            raise LauncherError(f"installer store source record {source_path} is a symlink")
        if source_path.exists():
            try:
                src_doc = json.loads(source_path.read_text(encoding="utf-8"))
            except (OSError, ValueError) as exc:
                raise LauncherError(f"cannot read {source_path}: {exc}") from exc
            if (
                not isinstance(src_doc, dict)
                or src_doc.get("schemaVersion") != 1
                or src_doc.get("url") != normalized_url
                or src_doc.get("version") != version
            ):
                raise LauncherError(
                    f"installer store {store_dir} source record does not match "
                    f"({normalized_url}, {version})"
                )

        recorded = _read_existing_pins(pins_path, manifest_path)
        manifest_sha = dict(recorded)
        deb_pins = {k: v for k, v in recorded.items() if k not in shipped_drivers}

        # 1. Striim .deb installers from customer-supplied SLT_STRIIM_PACKAGES_URL.
        for name in deb_names:
            dest = files_dir / name
            pinned = deb_pins.get(name)
            if dest.is_symlink():
                raise LauncherError(f"refusing symlink in installer store: {dest}")
            if dest.exists():
                st = dest.stat()
                if not dest.is_file() or st.st_nlink != 1 or st.st_size == 0:
                    raise LauncherError(f"invalid cached installer file in store: {dest}")
                if pinned is None:
                    raise LauncherError(
                        f"unpinned cached installer {name} in {files_dir}; remove {store_dir} to re-fetch"
                    )
                got = _sha256_file(dest)
                if got != pinned:
                    raise LauncherError(
                        f"digest mismatch for cached installer {name} in {files_dir}: "
                        f"differs from recorded SHA-256 (refusing to re-pin)"
                    )
                manifest_sha[name] = pinned
            else:
                got = _download_file(
                    f"{normalized_url}/{name}",
                    dest,
                    timeout_s=timeout_s,
                    total_timeout_s=total_timeout_s,
                    max_bytes=max_deb_bytes,
                    expected_sha256=pinned,
                    label=name,
                )
                if pinned is None:
                    deb_pins[name] = got
                    _write_json_atomic(pins_path, {"schemaVersion": 1, "sha256": deb_pins})
                manifest_sha[name] = got

        # 2. Third-party drivers from published URLs, ALWAYS verified against deps.sha256.
        for name in driver_names:
            expected_sha = shipped_drivers.get(name)
            if not expected_sha:
                raise LauncherError(f"shipped {DEPS_SHA256_REL} has no digest for {name}")
            if name in recorded and recorded[name] != expected_sha:
                raise LauncherError(
                    f"installer store manifest digest for {name} conflicts with shipped {DEPS_SHA256_REL}"
                )
            dest = files_dir / name
            if dest.is_symlink():
                raise LauncherError(f"refusing symlink in installer store: {dest}")
            if dest.exists():
                st = dest.stat()
                if not dest.is_file() or st.st_nlink != 1 or st.st_size == 0:
                    raise LauncherError(f"invalid cached driver file in store: {dest}")
                got = _sha256_file(dest)
                if got != expected_sha:
                    raise LauncherError(
                        f"digest mismatch for cached third-party driver {name} in {files_dir} "
                        f"against shipped {DEPS_SHA256_REL}"
                    )
                manifest_sha[name] = expected_sha
            else:
                url = url_map.get(name)
                if not url:
                    raise LauncherError(f"no published download URL configured for driver {name}")
                _download_file(
                    url,
                    dest,
                    timeout_s=timeout_s,
                    total_timeout_s=total_timeout_s,
                    max_bytes=max_driver_bytes,
                    expected_sha256=expected_sha,
                    label=name,
                )
                manifest_sha[name] = expected_sha

        if not source_path.exists():
            _write_json_atomic(
                source_path,
                {"schemaVersion": 1, "url": normalized_url, "version": version},
            )
        _write_json_atomic(
            manifest_path,
            {"directory": "files", "schemaVersion": 1, "sha256": manifest_sha},
        )
        return manifest_path.resolve()
    finally:
        try:
            os.close(lock_fd)
        except OSError:
            pass


# --- Command / selection analysis for Striim requirement ------------------------------------

def _load_manifest_doc(bound: BoundProject) -> dict:
    try:
        doc = yaml.safe_load(bound.manifest.read_text(encoding="utf-8"))
        return doc if isinstance(doc, dict) else {}
    except (OSError, UnicodeDecodeError, yaml.YAMLError):
        return {}


def _suite_roots(bound: BoundProject, doc: dict, tier: str) -> list[Path]:
    suites = doc.get("suites")
    if not isinstance(suites, dict) or tier not in suites:
        return []
    raw = suites[tier]
    items = [raw] if isinstance(raw, str) else (list(raw) if isinstance(raw, list) else [])
    roots: list[Path] = []
    for item in items:
        if isinstance(item, str) and item.strip():
            roots.append(resolve_against(item.strip(), bound.root))
    return roots


def _case_ids_under(roots: list[Path], project_root: Path) -> set[str]:
    ids: set[str] = set()
    for root in roots:
        if not root.is_dir():
            continue
        for test_yaml in root.rglob("test.yaml"):
            case_dir = test_yaml.parent.resolve()
            ids.add(case_dir.name)
            try:
                ids.add(case_dir.relative_to(project_root).as_posix())
            except ValueError:
                pass
            try:
                mdoc = yaml.safe_load(test_yaml.read_text(encoding="utf-8"))
                if isinstance(mdoc, dict) and isinstance(mdoc.get("name"), str) and mdoc["name"].strip():
                    ids.add(mdoc["name"].strip())
            except (OSError, UnicodeDecodeError, yaml.YAMLError):
                pass
    return ids


def _parse_run_args(module_argv: list[str]) -> tuple[bool, str | None, str | None, str | None, list[str]]:
    """Lightweight parser for ``run`` arguments: returns ``(dry_run, tier, suite, path, cases)``."""
    args = list(module_argv[1:]) if module_argv and module_argv[0] == "run" else list(module_argv)
    dry_run = False
    tier: str | None = None
    suite: str | None = None
    pos_path: str | None = None
    cases: list[str] = []
    i = 0
    while i < len(args):
        tok = args[i]
        if tok == "--":
            if i + 1 < len(args) and pos_path is None:
                pos_path = args[i + 1]
            break
        if tok == "--dry-run":
            dry_run = True
            i += 1
        elif tok in ("--parallel", "--keep-resources"):
            i += 1
        elif tok == "--tier" and i + 1 < len(args):
            tier = args[i + 1]
            i += 2
        elif tok.startswith("--tier="):
            tier = tok.split("=", 1)[1]
            i += 1
        elif tok == "--suite" and i + 1 < len(args):
            suite = args[i + 1]
            i += 2
        elif tok.startswith("--suite="):
            suite = tok.split("=", 1)[1]
            i += 1
        elif tok == "--targets" and i + 1 < len(args):
            i += 2
        elif tok.startswith("--targets="):
            i += 1
        elif tok == "--case":
            i += 1
            while i < len(args) and not args[i].startswith("-"):
                cases.append(args[i])
                i += 1
        elif tok.startswith("--case="):
            cases.append(tok.split("=", 1)[1])
            i += 1
        elif tok.startswith("-"):
            i += 1
        else:
            if pos_path is None:
                pos_path = tok
            i += 1
    return dry_run, tier, suite, pos_path, cases


def _path_under_any(path: Path, roots: list[Path]) -> bool:
    rp = path.resolve()
    return any(rp == r or r in rp.parents for r in roots)


def command_requires_striim(
    command: str,
    target_module: str,
    module_argv: list[str],
    bound: BoundProject | None,
    caller_cwd: Path,
    *,
    env: dict[str, str] | None = None,
) -> bool:
    """True when this invocation will provision or execute against Striim (and therefore requires
    a Striim source and may download from ``SLT_STRIIM_PACKAGES_URL``).

    ``list``, ``run --dry-run``, ``doctor``, ``fetch``, ``ledger``, teardown/stop commands,
    pure DB ``service live start <db>``, and integration-only runs all return False.
    """
    if command in ("list", "doctor", "fetch", "ledger"):
        return False

    if command == "preflight":
        # `--teardown` tears down containers; provision and `--restart-app-nodes` need Striim.
        for tok in module_argv:
            if tok == "--":
                break
            if tok == "--teardown":
                return False
        return True

    if command == "service":
        if target_module != "livetest.cli":
            return False
        if not module_argv or module_argv[0] != "start":
            return False
        targets = [t for t in module_argv[1:] if not t.startswith("-")]
        if any(t in ("striim", "all") for t in targets):
            return True
        if bound is not None and targets:
            doc = _load_manifest_doc(bound)
            live_roots = _suite_roots(bound, doc, "live")
            # Also honor SLT_LIVE_CASES when no manifest live suite is declared.
            if not live_roots and env is not None:
                raw_lc = (env.get("SLT_LIVE_CASES") or "").strip()
                if not raw_lc:
                    raw_lc = (read_dotenv(bound.root / ".env").get("SLT_LIVE_CASES") or "").strip()
                if raw_lc:
                    for part in raw_lc.split(os.pathsep):
                        if part.strip():
                            live_roots.append(resolve_against(part.strip(), bound.root))
            if live_roots:
                live_ids = _case_ids_under(live_roots, bound.root)
                if any(t in live_ids for t in targets):
                    return True
        return False

    if command == "run":
        dry_run, tier, suite, pos_path, cases = _parse_run_args(module_argv)
        if dry_run:
            return False
        if bound is None:
            return False
        doc = _load_manifest_doc(bound)
        live_roots = _suite_roots(bound, doc, "live")
        int_roots = _suite_roots(bound, doc, "integration") + _suite_roots(bound, doc, "perf")
        runners = doc.get("runners") if isinstance(doc.get("runners"), list) else []
        runner_tiers = {
            r.get("name"): r.get("tier")
            for r in runners
            if isinstance(r, dict) and isinstance(r.get("name"), str)
        }

        if tier is not None:
            return tier == "live"
        if not live_roots:
            return False
        if pos_path is not None:
            resolved = resolve_against(pos_path, caller_cwd)
            in_live = _path_under_any(resolved, live_roots)
            in_int = _path_under_any(resolved, int_roots)
            if in_int and not in_live:
                return False
            return True
        if suite is not None:
            if suite in runner_tiers:
                return runner_tiers[suite] == "live"
            resolved = resolve_against(suite, bound.root)
            in_live = _path_under_any(resolved, live_roots)
            in_int = _path_under_any(resolved, int_roots)
            if in_int and not in_live:
                return False
            return True
        if cases and int_roots:
            live_ids = _case_ids_under(live_roots, bound.root)
            int_ids = _case_ids_under(int_roots, bound.root)
            matched_live = False
            all_int_only = True
            for cid in cases:
                if cid.startswith("live:"):
                    matched_live = True
                    all_int_only = False
                elif cid.startswith(("integration:", "perf:")):
                    continue
                elif cid in live_ids:
                    matched_live = True
                    all_int_only = False
                elif cid not in int_ids:
                    all_int_only = False
            if all_int_only and not matched_live:
                return False
        return True

    return False
