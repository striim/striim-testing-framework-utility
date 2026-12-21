"""Striim source binding (native vs Docker manifest/packages URL) and write-once installer store."""
from __future__ import annotations

import hashlib
import http.client
import json
import os
import re
import secrets
import ssl
import tarfile
import time
import urllib.parse
import urllib.request
from pathlib import Path

from striim_test_launcher.errors import LauncherError
from striim_test_launcher.platform_paths import user_data_root
from striim_test_launcher.project_binding import (
    _lane_key,
    _machine_env_path,
    read_dotenv,
    resolve_framework_dotenv,
)

DEPS_MANIFEST_ENV = "SLT_STRIIM_DEPS_MANIFEST"
PACKAGES_URL_ENV = "SLT_STRIIM_PACKAGES_URL"
NATIVE_ONLY_ENV = "SLT_STRIIM_NATIVE_ONLY"
TERADATA_JDBC_ENV = "SLT_TERADATA_JDBC"
TERADATA_JDBC_JAR = "terajdbc-20.00.00.46.jar"

# Private non-SLT_* hints handed from launcher to child/doctor (never added to doctor.known_keys).
INTERNAL_PACKAGES_CONFIGURED_ENV = "_STRIIM_TEST_PACKAGES_CONFIGURED"
INTERNAL_MISSING_SOURCE_HINT_ENV = "_STRIIM_TEST_MISSING_SOURCE_HINT"
INTERNAL_SOURCE_BINDING_ENV = "_STRIIM_TEST_SOURCE_BINDING"
INTERNAL_BOUND_MANIFEST_PATH_ENV = "_STRIIM_TEST_BOUND_MANIFEST_PATH"
INTERNAL_BOUND_MANIFEST_SHA256_ENV = "_STRIIM_TEST_BOUND_MANIFEST_SHA256"
INTERNAL_BOUND_MODE_ENV = "_STRIIM_TEST_BOUND_MODE"
INTERNAL_BOUND_STRIIM_URL_ENV = "_STRIIM_TEST_BOUND_STRIIM_URL"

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


def resolve_striim_home(env: dict[str, str], caller_cwd: Path) -> str | None:
    """Resolve relative ``STRIIM_HOME`` against ``caller_cwd`` without tilde expansion
    (matching ``livetest.releases.detect_release``) so tier cwd changes never break it."""
    raw = (env.get("STRIIM_HOME") or "").strip()
    if not raw:
        return None
    p = Path(raw)
    if not p.is_absolute():
        p = caller_cwd / p
    return str(p.resolve())


def resolve_striim_version(env: dict[str, str]) -> str:
    """Mirror ``livetest.releases.resolve_release(env)['STRIIM_VERSION']``."""
    home = (env.get("STRIIM_HOME") or "").strip()
    if not home:
        return DEFAULT_STRIIM_VERSION
    lib = Path(home) / "lib"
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


def effective_native_only(
    env: dict[str, str],
    project_root: Path | None,
    cwd: Path | None = None,
) -> str:
    """Resolve effective ``SLT_STRIIM_NATIVE_ONLY`` across shell > project ``.env`` >
    ``SLT_FRAMEWORK_DOTENV`` > ``machine.env``."""
    shell_val = (env.get(NATIVE_ONLY_ENV) or "").strip()
    if shell_val:
        return shell_val
    if project_root is not None:
        proj_val = (read_dotenv(project_root / ".env").get(NATIVE_ONLY_ENV) or "").strip()
        if proj_val:
            return proj_val
    clone_dotenv = resolve_framework_dotenv(env, cwd)
    if clone_dotenv is not None:
        clone_val = (read_dotenv(clone_dotenv).get(NATIVE_ONLY_ENV) or "").strip()
        if clone_val:
            return clone_val
    if not _lane_key(NATIVE_ONLY_ENV):
        mach_val = (read_dotenv(_machine_env_path(env)).get(NATIVE_ONLY_ENV) or "").strip()
        if mach_val:
            return mach_val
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


def _sanitize_url_for_error(raw: str) -> str:
    """Never echo credentials or userinfo in diagnostics."""
    try:
        parsed = urllib.parse.urlsplit(raw)
        if parsed.username is not None or parsed.password is not None:
            return "<redacted URL>"
        if parsed.scheme in ("http", "https") and parsed.hostname:
            port = f":{parsed.port}" if parsed.port else ""
            return f"{parsed.scheme}://{parsed.hostname}{port}{parsed.path}"
        if parsed.scheme == "file":
            return raw
    except ValueError:
        pass
    return "<malformed URL>"


def validate_packages_url(raw: str) -> str:
    """Validate and normalize ``SLT_STRIIM_PACKAGES_URL`` (``http://``, ``https://``, or ``file://``).

    Rejects embedded credentials (userinfo), malformed URLs (e.g. unmatched brackets), query
    strings, fragments, and control/whitespace characters with sanitized exit-2 diagnostics.
    """
    val = (raw or "").strip()
    if not val:
        raise LauncherError(f"{PACKAGES_URL_ENV} must not be empty")
    if any(ch.isspace() or ord(ch) < 32 for ch in val):
        raise LauncherError(f"{PACKAGES_URL_ENV} contains invalid whitespace or control characters")
    try:
        parsed = urllib.parse.urlsplit(val)
    except ValueError as exc:
        raise LauncherError(f"{PACKAGES_URL_ENV} is not a valid URL: {exc}") from exc

    scheme = parsed.scheme.lower()
    if scheme not in ("http", "https", "file"):
        raise LauncherError(
            f"{PACKAGES_URL_ENV} must use http://, https://, or file:// (got scheme {scheme!r})"
        )
    if parsed.username is not None or parsed.password is not None or "@" in parsed.netloc:
        raise LauncherError(
            f"{PACKAGES_URL_ENV} must not include embedded credentials (userinfo)"
        )
    if parsed.query or parsed.fragment:
        raise LauncherError(
            f"{PACKAGES_URL_ENV} must be a base URL with no query string or fragment"
        )
    if scheme in ("http", "https"):
        try:
            _ = parsed.port
        except ValueError as exc:
            raise LauncherError(f"{PACKAGES_URL_ENV} has an invalid port: {exc}") from exc
        if not parsed.hostname:
            raise LauncherError(f"{PACKAGES_URL_ENV} has no host")
        return val.rstrip("/")
    # file://
    if parsed.netloc not in ("", "localhost"):
        raise LauncherError(f"{PACKAGES_URL_ENV} with file:// must target the local filesystem")
    local_dir = Path(urllib.request.url2pathname(parsed.path))
    if not local_dir.is_absolute():
        raise LauncherError(f"{PACKAGES_URL_ENV} with file:// must use an absolute path")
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


def _variant_ref_name(*, teradata: bool) -> str:
    return "manifest-teradata.ref" if teradata else "manifest-base.ref"


def _variant_prefix(*, teradata: bool) -> str:
    return "manifest-teradata-" if teradata else "manifest-base-"


def existing_packages_manifest(
    normalized_url: str,
    version: str,
    env: dict[str, str],
    *,
    teradata_opt_in: str = "0",
    platform: str | None = None,
) -> Path | None:
    """Return the immutable manifest path already published for ``(normalized_url, version, teradata)``
    without downloading anything."""
    store = packages_store_dir(normalized_url, version, env, platform=platform)
    if store.is_symlink() or not store.is_dir():
        return None
    ref_path = store / _variant_ref_name(teradata=is_teradata_enabled(teradata_opt_in))
    if ref_path.is_symlink() or not ref_path.is_file():
        return None
    try:
        name = ref_path.read_text(encoding="utf-8").strip()
    except OSError:
        return None
    if not name or "/" in name or "\\" in name or name in (".", ".."):
        return None
    manifest = store / name
    if manifest.is_symlink() or not manifest.is_file():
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


def _write_bytes_atomic(path: Path, data: bytes, mode: int = 0o644) -> None:
    if path.is_symlink():
        raise LauncherError(f"refusing to write through symlink: {path}")
    tmp = path.with_name(f".{path.name}.tmp-{os.getpid()}-{secrets.token_hex(6)}")
    nofollow = getattr(os, "O_NOFOLLOW", 0)
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_EXCL | nofollow, mode)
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


def _write_json_atomic(path: Path, payload: dict, mode: int = 0o644) -> bytes:
    data = (json.dumps(payload, indent=2, sort_keys=True) + "\n").encode("utf-8")
    _write_bytes_atomic(path, data, mode=mode)
    return data


def _open_http_following_redirects(
    url: str,
    *,
    timeout_s: float,
    deadline: float,
    label: str,
) -> tuple[http.client.HTTPConnection, http.client.HTTPResponse, str]:
    """Open an HTTP/HTTPS GET connection following up to ``_MAX_REDIRECTS`` hops.

    Enforces ``deadline`` across connect, headers, and redirects, and closes intermediate
    redirect connections immediately WITHOUT draining redirect response bodies.
    """
    current_url = url
    for hop in range(_MAX_REDIRECTS + 1):
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            raise LauncherError(
                f"download timed out for {label} ({_sanitize_url_for_error(current_url)})"
            )
        try:
            parsed = urllib.parse.urlsplit(current_url)
        except ValueError as exc:
            raise LauncherError(f"malformed URL for {label}: {exc}") from exc
        scheme = parsed.scheme.lower()
        if scheme not in ("http", "https"):
            raise LauncherError(
                f"refused redirect to unsupported URL scheme {scheme!r} while downloading {label}"
            )
        if parsed.username is not None or parsed.password is not None or "@" in parsed.netloc:
            raise LauncherError(f"refused URL with embedded credentials while downloading {label}")
        host = parsed.hostname
        if not host:
            raise LauncherError(f"download URL for {label} has no host")
        try:
            port = parsed.port
        except ValueError as exc:
            raise LauncherError(f"invalid port in download URL for {label}: {exc}") from exc
        target = parsed.path or "/"
        if parsed.query:
            target = f"{target}?{parsed.query}"

        step_timeout = max(0.001, min(timeout_s, remaining))
        if scheme == "https":
            ctx = ssl.create_default_context()
            conn: http.client.HTTPConnection = http.client.HTTPSConnection(
                host, port, timeout=step_timeout, context=ctx
            )
        else:
            conn = http.client.HTTPConnection(host, port, timeout=step_timeout)

        try:
            conn.connect()
            rem = deadline - time.monotonic()
            if rem <= 0:
                raise TimeoutError("total download deadline exceeded")
            if conn.sock is not None:
                conn.sock.settimeout(max(0.001, min(timeout_s, rem)))
            conn.request(
                "GET",
                target,
                headers={
                    "User-Agent": "striim-test-launcher",
                    "Accept-Encoding": "identity",
                    "Connection": "close",
                },
            )
            rem = deadline - time.monotonic()
            if rem <= 0:
                raise TimeoutError("total download deadline exceeded")
            if conn.sock is not None:
                conn.sock.settimeout(max(0.001, min(timeout_s, rem)))
            resp = conn.getresponse()
        except (TimeoutError, OSError, http.client.HTTPException) as exc:
            try:
                conn.close()
            except OSError:
                pass
            if isinstance(exc, TimeoutError) or "timed out" in str(exc).lower():
                raise LauncherError(
                    f"download timed out for {label} ({_sanitize_url_for_error(current_url)})"
                ) from exc
            raise LauncherError(
                f"failed to download {label} ({_sanitize_url_for_error(current_url)}): {exc}"
            ) from exc

        if resp.status in (301, 302, 303, 307, 308):
            loc = resp.getheader("Location")
            # Close IMMEDIATELY without draining the redirect response body.
            try:
                conn.close()
            except OSError:
                pass
            if not loc:
                raise LauncherError(
                    f"redirect HTTP {resp.status} without Location header while downloading {label}"
                )
            if hop >= _MAX_REDIRECTS:
                raise LauncherError(
                    f"too many redirects (>{_MAX_REDIRECTS}) while downloading {label}"
                )
            current_url = urllib.parse.urljoin(current_url, loc.strip())
            continue

        return conn, resp, current_url

    raise LauncherError(f"too many redirects (>{_MAX_REDIRECTS}) while downloading {label}")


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
    """Download ``url`` into a unique temp file beside ``dest``, require a complete HTTP 200
    response (or readable local file), enforce timeouts/deadlines/size/digest, and atomically
    rename into ``dest``. Partial files are always deleted on failure."""
    try:
        parsed = urllib.parse.urlsplit(url)
    except ValueError as exc:
        raise LauncherError(f"malformed download URL for {label}: {exc}") from exc
    scheme = parsed.scheme.lower()
    if scheme not in ("http", "https", "file"):
        raise LauncherError(f"unsupported download URL scheme {scheme!r} for {label}")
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
                    raise LauncherError(f"installer file not found for {label}: {src_path}")
                try:
                    st = src_path.stat()
                except OSError as exc:
                    raise LauncherError(f"cannot stat installer file for {label}: {exc}") from exc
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
                conn, resp, final_url = _open_http_following_redirects(
                    url, timeout_s=timeout_s, deadline=deadline, label=label
                )
                try:
                    if resp.status != 200:
                        if resp.status == 206:
                            raise LauncherError(
                                f"refused HTTP 206 partial content for {label} "
                                f"({_sanitize_url_for_error(final_url)})"
                            )
                        raise LauncherError(
                            f"failed to download {label} ({_sanitize_url_for_error(final_url)}): "
                            f"HTTP {resp.status}"
                        )
                    if resp.getheader("Content-Range") is not None:
                        raise LauncherError(
                            f"refused unsolicited Content-Range header for {label} "
                            f"({_sanitize_url_for_error(final_url)})"
                        )

                    cl_headers = resp.headers.get_all("Content-Length") or []
                    if len(cl_headers) > 1 and len({h.strip() for h in cl_headers}) > 1:
                        raise LauncherError(f"conflicting Content-Length headers for {label}")
                    if cl_headers and cl_headers[0].strip():
                        try:
                            expected_length = int(cl_headers[0].strip())
                        except ValueError as exc:
                            raise LauncherError(
                                f"invalid Content-Length header {cl_headers[0]!r} for {label}"
                            ) from exc
                        if expected_length < 0:
                            raise LauncherError(
                                f"invalid Content-Length header {cl_headers[0]!r} for {label}"
                            )
                        if expected_length > max_bytes:
                            raise LauncherError(
                                f"{label} exceeds size limit ({expected_length} > {max_bytes} bytes)"
                            )

                    # Require reliable framing (Content-Length or chunked TE) so a silently
                    # truncated unframed close-delimited 200 can never become a permanent pin.
                    if not resp.chunked and expected_length is None:
                        raise LauncherError(
                            f"refused unframed HTTP 200 response (missing Content-Length and "
                            f"chunked transfer encoding) for {label} ({_sanitize_url_for_error(final_url)})"
                        )

                    while True:
                        remaining = deadline - time.monotonic()
                        if remaining <= 0:
                            raise LauncherError(
                                f"download timed out for {label} after {total_timeout_s:g}s"
                            )
                        if conn.sock is not None:
                            conn.sock.settimeout(max(0.001, min(timeout_s, remaining)))
                        try:
                            # read1 performs a single underlying recv so trickle servers cannot
                            # starve the total deadline while buffering up to 1 MiB.
                            chunk = resp.read1(_CHUNK_SIZE)
                        except http.client.IncompleteRead as exc:
                            raise LauncherError(
                                f"partial/incomplete HTTP transfer refused for {label} "
                                f"({_sanitize_url_for_error(final_url)}): {exc}"
                            ) from exc
                        except (TimeoutError, OSError, http.client.HTTPException) as exc:
                            if isinstance(exc, TimeoutError) or "timed out" in str(exc).lower():
                                raise LauncherError(
                                    f"download timed out for {label} "
                                    f"({_sanitize_url_for_error(final_url)})"
                                ) from exc
                            raise LauncherError(
                                f"download interrupted (partial transfer) for {label} "
                                f"({_sanitize_url_for_error(final_url)}): {exc}"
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
                finally:
                    try:
                        conn.close()
                    except OSError:
                        pass

            if total_read == 0:
                raise LauncherError(
                    f"partial/empty download refused for {label} ({_sanitize_url_for_error(url)})"
                )
            if expected_length is not None and total_read != expected_length:
                raise LauncherError(
                    f"partial/truncated download refused for {label} ({_sanitize_url_for_error(url)}): "
                    f"received {total_read} of {expected_length} bytes"
                )
            got_sha = hasher.hexdigest()
            if expected_sha256 is not None and got_sha != expected_sha256:
                raise LauncherError(
                    f"digest mismatch for {label} ({_sanitize_url_for_error(url)}): downloaded "
                    f"file changed from expected SHA-256 (refusing to re-pin)"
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


def _read_existing_pins(store_dir: Path, pins_path: Path) -> dict[str, str]:
    """Load recorded write-once digests from ``pins.json`` and any published immutable manifests."""
    pins: dict[str, str] = {}

    def _load(path: Path) -> dict[str, str]:
        if path.is_symlink():
            raise LauncherError(f"refusing symlink in installer store: {path}")
        if not path.exists():
            return {}
        try:
            doc = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, ValueError) as exc:
            raise LauncherError(f"cannot read installer store record {path}: {exc}") from exc
        if not isinstance(doc, dict) or doc.get("schemaVersion") != 1:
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

    records = [pins_path]
    for ref_name in (_variant_ref_name(teradata=False), _variant_ref_name(teradata=True)):
        ref_path = store_dir / ref_name
        if ref_path.is_symlink():
            raise LauncherError(f"refusing symlink in installer store: {ref_path}")
        if ref_path.is_file():
            mname = ref_path.read_text(encoding="utf-8").strip()
            if mname and "/" not in mname and "\\" not in mname:
                records.append(store_dir / mname)

    for rec_path in records:
        loaded = _load(rec_path)
        for k, v in loaded.items():
            if k in pins and pins[k] != v:
                raise LauncherError(
                    f"installer store pin conflict for {k!r} in {rec_path}"
                )
            pins[k] = v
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
    published URLs into the user data dir, record write-once installer pins in ``pins.json``,
    and publish an IMMUTABLE per-effective-set manifest file beside ``files/``.

    A changed file at the same URL (or on disk) is refused with exit 2 and never silently re-pinned.
    Enabling Teradata publishes a separate immutable manifest without touching the base manifest.
    Returns the resolved absolute path to the immutable manifest for this effective set.
    """
    normalized_url = validate_packages_url(packages_url)
    url_sha = hashlib.sha256(normalized_url.encode("utf-8")).hexdigest()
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
                or src_doc.get("urlSha256") != url_sha
                or src_doc.get("version") != version
            ):
                raise LauncherError(
                    f"installer store {store_dir} source record does not match expected source/version"
                )

        recorded = _read_existing_pins(store_dir, pins_path)
        deb_pins = {k: v for k, v in recorded.items() if k not in shipped_drivers}
        effective_sha: dict[str, str] = {}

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
                effective_sha[name] = pinned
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
                effective_sha[name] = got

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
                effective_sha[name] = expected_sha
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
                effective_sha[name] = expected_sha

        if not source_path.exists():
            _write_json_atomic(
                source_path,
                {"schemaVersion": 1, "urlSha256": url_sha, "version": version},
            )

        # Publish an IMMUTABLE manifest for this exact effective set (never rewriting another set's).
        manifest_payload = {
            "directory": "files",
            "schemaVersion": 1,
            "sha256": dict(sorted(effective_sha.items())),
        }
        manifest_bytes = (json.dumps(manifest_payload, indent=2, sort_keys=True) + "\n").encode("utf-8")
        manifest_sha = hashlib.sha256(manifest_bytes).hexdigest()
        manifest_name = f"{_variant_prefix(teradata=teradata)}{manifest_sha[:16]}.json"
        manifest_path = store_dir / manifest_name
        ref_path = store_dir / _variant_ref_name(teradata=teradata)

        if manifest_path.is_symlink():
            raise LauncherError(f"refusing symlink in installer store: {manifest_path}")
        if manifest_path.exists():
            if manifest_path.read_bytes() != manifest_bytes:
                raise LauncherError(
                    f"immutable manifest {manifest_path} content mismatch; refusing to overwrite"
                )
        else:
            _write_bytes_atomic(manifest_path, manifest_bytes)

        if ref_path.is_symlink():
            raise LauncherError(f"refusing symlink in installer store: {ref_path}")
        if ref_path.exists():
            existing_ref = ref_path.read_text(encoding="utf-8").strip()
            if existing_ref != manifest_name:
                raise LauncherError(
                    f"installer store ref {ref_path} already points to {existing_ref!r}, "
                    f"cannot switch to {manifest_name!r}"
                )
        else:
            _write_bytes_atomic(ref_path, (manifest_name + "\n").encode("utf-8"))

        return manifest_path.resolve()
    finally:
        try:
            os.close(lock_fd)
        except OSError:
            pass


def write_source_binding(
    normalized_url: str,
    version: str,
    env: dict[str, str],
    bundle_dir: Path,
    *,
    teradata_opt_in: str = "0",
    platform: str | None = None,
    driver_urls: dict[str, str] | None = None,
    timeout_s: float = DEFAULT_DOWNLOAD_TIMEOUT_S,
    total_timeout_s: float = DEFAULT_DOWNLOAD_TOTAL_TIMEOUT_S,
    max_deb_bytes: int = DEFAULT_MAX_DEB_BYTES,
    max_driver_bytes: int = DEFAULT_MAX_DRIVER_BYTES,
) -> Path:
    """Write a private ``0o600`` lazy-materialization binding file inside the user data dir so
    the child process never carries the literal packages URL in its environment."""
    store_dir = packages_store_dir(normalized_url, version, env, platform=platform)
    if store_dir.is_symlink():
        raise LauncherError(f"installer store path {store_dir} is a symlink")
    store_dir.mkdir(parents=True, exist_ok=True)
    record = {
        "bundleDir": str(bundle_dir.resolve()),
        "driverUrls": dict(driver_urls) if driver_urls else None,
        "home": env.get("HOME"),
        "maxDebBytes": max_deb_bytes,
        "maxDriverBytes": max_driver_bytes,
        "platform": platform,
        "schemaVersion": 1,
        "teradataOptIn": teradata_opt_in,
        "timeoutS": timeout_s,
        "totalTimeoutS": total_timeout_s,
        "url": normalized_url,
        "version": version,
        "xdgDataHome": env.get("XDG_DATA_HOME"),
    }
    digest = hashlib.sha256(
        json.dumps(record, sort_keys=True, separators=(",", ":")).encode("utf-8")
    ).hexdigest()[:16]
    binding_path = store_dir / f".binding-{digest}.json"
    _write_json_atomic(binding_path, record, mode=0o600)
    return binding_path.resolve()


def materialize_from_binding(binding_path: Path | str) -> tuple[Path, str]:
    """Lazy materialization invoked only when a real clone live boundary needs installers."""
    from striim_test_launcher.inventory import load_bundle

    path = Path(binding_path)
    if path.is_symlink() or not path.is_file():
        raise LauncherError(f"Striim source binding file is missing or invalid: {path}")
    try:
        doc = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError) as exc:
        raise LauncherError(f"cannot read Striim source binding {path}: {exc}") from exc
    if not isinstance(doc, dict) or doc.get("schemaVersion") != 1:
        raise LauncherError(f"invalid Striim source binding schema in {path}")

    env: dict[str, str] = {}
    if doc.get("xdgDataHome"):
        env["XDG_DATA_HOME"] = str(doc["xdgDataHome"])
    if doc.get("home"):
        env["HOME"] = str(doc["home"])
    bundle = load_bundle(Path(doc["bundleDir"]))
    manifest_path = ensure_packages_manifest(
        doc["url"],
        doc["version"],
        env,
        bundle,
        teradata_opt_in=str(doc.get("teradataOptIn") or "0"),
        platform=doc.get("platform"),
        driver_urls=doc.get("driverUrls"),
        timeout_s=float(doc.get("timeoutS", DEFAULT_DOWNLOAD_TIMEOUT_S)),
        total_timeout_s=float(doc.get("totalTimeoutS", DEFAULT_DOWNLOAD_TOTAL_TIMEOUT_S)),
        max_deb_bytes=int(doc.get("maxDebBytes", DEFAULT_MAX_DEB_BYTES)),
        max_driver_bytes=int(doc.get("maxDriverBytes", DEFAULT_MAX_DRIVER_BYTES)),
    )
    return manifest_path, _sha256_file(manifest_path)
