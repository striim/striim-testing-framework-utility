"""OP jar build-or-reuse, adapted from scripts/live/livetest/opartifacts.py (docs/INTEGRATION-TESTS.md).

Build an OpenProcessor's jar AGAINST A GIVEN RELEASE (once, if missing/stale) and hand
back its path. Behavior mirrors the live tier's build-or-reuse exactly -- fingerprint
guard, bytecode Java-level guard, mtime staleness, ambiguous-output and corrupt-jar
clean-rebuild triggers, `mvn` invocation -- with the live-only pieces dropped (there is
no docker-cp / UploadedFiles upload step in this tier: the harness takes the built jar
path directly, per SPEC §6/§7).

A test.yaml `op.jar`/`udf.jar` field is a repo-relative MODULE reference (the module dir, or its
pom.xml) -- never a versioned jar path. The release (detected from STRIIM_HOME by
`inttest.releases`) fixes STRIIM_SERIES, which the gold-standard poms bake into the
shaded jar's finalName (`${artifactId}-${STRIIM_SERIES}.jar`); we glob for that rather
than hardcoding a name, so the same code builds every gold OP.

**Shared source roots in the staleness check (SPEC §8's "build-staleness gotcha").** The
shared contracts (`EventProcessor`, `Logger`, `TypeResolver`, ...) are add-source'd from
`java/OpenProcessors/OpenProcessorCommon/src/main/java` into EVERY op's own build and
shaded into its single output jar -- they compile as if they were the op's own sources,
but they live outside the op's `src/` tree. If `_stale_trigger` only looked at the op's
own `src/**` + `pom.xml`, editing a shared interface would leave every dependent op's
jar's mtime untouched and stale, so a real regression would be silently built over. So
the staleness inputs (`_sources`) are what `jarinputs` reads from the module's pom, exactly
as the live engine does: every root it add-sources (OpenProcessorCommon, FieldCommon, ...)
and the parent poms it inherits from -- see `_sources` below.
"""
from __future__ import annotations

import os
import re
import subprocess
from dataclasses import dataclass, field
from pathlib import Path

from inttest import opjarrelease
from livetest import dockercmd, jarinputs

from inttest import paths

def _root() -> Path:
    """Where `jar:` module refs resolve, at call time: the live engine's active project (its
    consumer root) when installed, else SLT_PROJECT_ROOT, else this clone."""
    try:
        from livetest import project as _project
    except ImportError:
        return paths.project_root()
    return _project.example_root()


class OpArtifactError(Exception):
    pass


class OpBuildFailed(OpArtifactError):
    """The build ran and failed, or produced a jar that does not match the release it was asked
    for: the module's code or pom is broken, or the release does not reach the build."""


class OpJarRejected(OpArtifactError):
    """A prebuilt jar the run was told to use (SLT_PREBUILT_JAR[_<MODULE>] / SLT_PREBUILT_DIR) that
    cannot be used: missing, ambiguous, unreadable, another module's, or the wrong Java level."""


class OpModuleMissing(OpArtifactError):
    """The module reference names a directory that does not exist: the case is mis-authored (a
    rename it missed), not this host lacking something."""


@dataclass(frozen=True)
class BuiltArtifact:
    path: Path    # absolute path to the built, series-suffixed jar
    name: str     # OP_JAR  -- the jar's filename, e.g. "ReferenceOpV1-5.4.jar"
    op_name: str  # OP_NAME -- filename with the trailing "-<SERIES>.jar" removed,
                  #            e.g. "ReferenceOpV1"
    sha256: str = ""
    origin: str = field(default="", compare=False)  # "built" (mvn ran), "reused" (an up-to-date target/ jar) or "prebuilt"
    record_sha256: str = field(default="", compare=False)  # its sha256, taken under the build lock


def file_sha256(path: Path) -> str:
    import hashlib
    h = hashlib.sha256()
    with open(path, "rb") as f:
        for chunk in iter(lambda: f.read(65536), b""):
            h.update(chunk)
    return h.hexdigest()


def _module_dir(module_ref: str) -> Path:
    # module_ref is normally a repo-relative module dir (e.g.
    # "java/OpenProcessors/ReferenceOp") or its pom.xml. Back-compat: also accepts
    # the old "<module>/target/<versioned>.jar" shape some callers may still pass.
    p = Path(module_ref)
    if p.name == "pom.xml":
        return p.parent
    parts = p.parts
    if "target" in parts:
        return Path(*parts[:parts.index("target")])
    return p


def module_name(module_ref: str) -> str:
    """The module's directory name, e.g. "ReferenceOp" -- used for per-module
    identification/guards."""
    return _module_dir(module_ref).name


def name_tag(module_ref: str) -> str:
    """The module's name tag: its pom's `OP_TAG` or `UDF_TAG` property (e.g. "CustExt"), which
    sits between the module name and the version in its jar and Striim-Module-Name; "" if none."""
    try:
        text = (_root() / _module_dir(module_ref) / "pom.xml").read_text(encoding="utf-8", errors="replace")
    except OSError:
        return ""
    m = re.search(r"<(OP_TAG|UDF_TAG)>\s*([A-Za-z0-9]+)\s*</\1>", text)
    return m.group(2) if m else ""


def _release_jar_candidates(module_dir: Path, series: str) -> list[Path]:
    target = module_dir / "target"
    if not target.is_dir():
        return []
    return sorted(
        p for p in target.glob(f"*-{series}.jar")
        if not p.name.startswith("original-") and not p.name.endswith("-SNAPSHOT.jar"))


def op_name_for(jar_name: str, suffix: str, series: str | None = None) -> str:
    """The OP name: `jar_name` without its "-<suffix>.jar", or, when `series` is given, without
    "-<series>.jar" (a prebuilt jar named for the series, as Maven names it)."""
    ends = list(dict.fromkeys(f"-{s}.jar" for s in (suffix, series) if s))
    for end in ends:
        if jar_name.endswith(end):
            return jar_name[: -len(end)]
    raise OpBuildFailed(
        f"jar {jar_name!r} does not end with the expected "
        f"{' or '.join(repr(e) for e in ends)} suffix")


def jar_module_name(path) -> str:
    """The jar's `Striim-Module-Name` manifest entry, or "" if it has none."""
    import zipfile
    try:
        with zipfile.ZipFile(path) as z:
            text = z.read("META-INF/MANIFEST.MF").decode("utf-8", "replace")
    except (OSError, KeyError, zipfile.BadZipFile):
        return ""
    m = re.search(r"^Striim-Module-Name:\s*(\S+)", text, re.MULTILINE)
    return m.group(1) if m else ""


def _stale_trigger(jar: Path, module_dir: Path, srcs: list[Path] | None = None) -> Path | None:
    # Return the SOURCE that is newest-newer than the built jar (so a rebuild note can
    # name what changed), or None when the jar is up to date. Rebuild if any source is
    # newer -- otherwise an edit (without `mvn clean`) is silently ignored and this tier
    # would drive the OLD jar, reporting green over a real regression. The inputs are
    # `_sources`: what Maven builds the jar from.
    #
    # Mtimes cannot see a DELETED source, nor bytes restored with an old mtime, so the jar's source
    # record (`_source_record`: each input with its content digest) is compared too: a missing
    # record, a recorded path that is gone, or an input whose digest changed is answered by
    # `build_jar` with a clean rebuild. `srcs` is the build's one walk of the inputs.
    if srcs is None:
        srcs = _sources(module_dir)
    return jarinputs.stale_trigger(jar, module_dir, srcs)


def _sources(module_dir: Path) -> list[Path]:
    # jarinputs.inputs: src/main (src/test is excluded, see there), pom.xml, the parent poms it
    # inherits from, and every root the pom add-sources (OpenProcessorCommon, FieldCommon, ...),
    # read from the pom as the build reads it. It is the same set the live engine uses, and
    # both engines read and write the same `.sources` record beside the jar, so it must stay the
    # same set: a module whose inputs differed between engines would rebuild every time the
    # other engine had built it.
    return jarinputs.inputs(module_dir)


def _source_record(jar: Path) -> Path:
    return jarinputs.record_path(jar)


def _write_source_record(jar: Path, module_dir: Path, recorded: dict[str, str] | None = None) -> None:
    # The record beside a jar built from module_dir: `recorded`, the digests build_jar took before Maven
    # ran, or (None) the inputs' digests now, for a jar that is current with the tree.
    if recorded is None:
        recorded = jarinputs.digests(module_dir, _sources(module_dir))
    jarinputs.write_record(jar, recorded)


def _running_java_major(run=None) -> str | None:
    # Best-effort major version of whatever `java` the ambient JAVA_HOME/PATH resolves
    # to, so a build that already matches JAVA_RELEASE doesn't need a JAVA_HOME
    # override. Returns None if it can't be determined (java missing / unparseable).
    run = run or dockercmd.run
    java_bin = "java"
    home = os.environ.get("JAVA_HOME")
    if home:
        candidate = Path(home) / "bin" / "java"
        if candidate.exists():
            java_bin = str(candidate)
    try:
        r = run([java_bin, "-version"])
    except FileNotFoundError:
        return None
    text = (getattr(r, "stderr", "") or "") + (getattr(r, "stdout", "") or "")
    m = re.search(r'version "(\d+)(?:\.(\d+))?', text)
    if not m:
        return None
    return m.group(2) if m.group(1) == "1" else m.group(1)   # "1.8.0_x" -> "8"


def resolve_build_java_home(java_release: str, run=None, platform: str | None = None) -> str | None:
    """A JAVA_HOME override for the build subprocess, or None to leave the ambient
    JAVA_HOME/PATH java alone (it already matches JAVA_RELEASE). Raises
    OpArtifactError naming the missing JDK when the release needs a different major
    version and macOS's `java_home` can't find it.

    Off macOS the JDK comes only from SLT_JDK<release>_HOME:
    one variable, no /usr/lib/jvm guess; unset, or a home without bin/java, is an
    OpArtifactError naming it. ``platform`` takes the os.uname().sysname spelling."""
    if _running_java_major(run=run) == str(java_release):
        return None
    if (platform or os.uname().sysname) == "Darwin":
        probe = run or dockercmd.run
        r = probe(["/usr/libexec/java_home", "-v", str(java_release)])
        out = (getattr(r, "stdout", "") or "").strip()
        if getattr(r, "returncode", 1) != 0 or not out:
            raise OpArtifactError(
                f"build needs JDK {java_release} (JAVA_RELEASE) but it was not found via "
                f"'/usr/libexec/java_home -v {java_release}'; install it "
                f"(e.g. 'brew install openjdk@{java_release}' and register it with "
                f"/usr/libexec/java_home, or set JAVA_HOME yourself) and retry.")
        return out
    var = f"SLT_JDK{java_release}_HOME"
    home = os.environ.get(var)
    if not home:
        raise OpArtifactError(
            f"build needs JDK {java_release} (JAVA_RELEASE) but the running java is a different major "
            f"version and {var} is unset; set {var} to a JDK {java_release} home "
            f"(no /usr/lib/jvm guess is made)")
    # Absolute before the check: mvn runs in the module dir, and a quoted ~ is not expanded.
    home = str(Path(home).expanduser().resolve())
    if not (Path(home) / "bin" / "java").is_file():
        raise OpArtifactError(f"{var}={home} has no bin/java")
    return home


def _default_run(argv, cwd, env):
    return dockercmd.run(argv, timeout=dockercmd.BUILD_TIMEOUT_S, cwd=cwd, env=env)


def _verify_striim_home(build_env: dict, release: dict) -> None:
    """Fail fast if STRIIM_HOME points at an install that does not contain STRIIM_VERSION.

    Guards the classic mismatch: a stale exported STRIIM_HOME (say Striim_5.4.0.6) combined
    with a release-set STRIIM_VERSION (say 5.4.0.6C) otherwise produces an impossible
    systemPath (`.../lib/Platform-5.4.0.6C.jar` under the 5.4.0.6 install) that surfaces as a
    confusing 'could not find artifact' deep in `mvn`. Platform-<version>.jar is present in
    every Striim install's lib/, so it is the marker. Skipped when STRIIM_HOME is unset (the
    pom then falls back to its own default)."""
    home = build_env.get("STRIIM_HOME")
    version = release.get("STRIIM_VERSION")
    if not home or not version:
        return
    marker = Path(home) / "lib" / f"Platform-{version}.jar"
    if not marker.exists():
        raise OpArtifactError(
            f"STRIIM_HOME={home} does not contain STRIIM_VERSION={version} (missing {marker}). "
            f"Point STRIIM_HOME at the {version} install, or set STRIIM_RELEASE to the release "
            f"matching your install.")


# --- release fingerprint + bytecode guards ---------------------------------------
# A built jar is only valid for the exact release it was compiled against. `_stale_trigger`
# catches SOURCE edits; these catch a changed BUILD ENVIRONMENT (Striim version/series or
# Java level), which leaves source mtimes untouched so mtime alone can't see it. Two guards:
# (1) each gold pom stamps STRIIM_VERSION/SERIES/JAVA_RELEASE into the jar's MANIFEST.MF
# (Striim-Build-* entries), so ANY builder's jar self-describes and reuse is refused when the
# stamped release differs from the current one; (2) a builder-agnostic check that the jar's own
# bytecode is compiled at the expected Java level -- catches a stale-repackage whose manifest
# lies, and any jar built before the manifest stamp existed. A jar with no stamp falls back to (2).

def _build_fingerprint(release: dict) -> dict:
    jr = release.get("JAVA_RELEASE")
    return {
        "STRIIM_VERSION": release.get("STRIIM_VERSION"),
        "STRIIM_SERIES": release.get("STRIIM_SERIES"),
        "JAVA_RELEASE": None if jr is None else str(jr),
    }


def _read_manifest_fingerprint(jar: Path) -> dict | None:
    # The release identity a jar was built against, read from the Striim-Build-* entries its pom
    # stamps into META-INF/MANIFEST.MF. None when the jar has no COMPLETE stamp -- built before the
    # entries existed, by another toolchain, or with an unresolved ${property}; callers treat None
    # as "unknown" (fall back to the bytecode guard), NOT as a mismatch.
    import zipfile
    keymap = {"Striim-Build-Version": "STRIIM_VERSION",
              "Striim-Build-Series": "STRIIM_SERIES",
              "Striim-Build-Java": "JAVA_RELEASE"}
    try:
        with zipfile.ZipFile(jar) as z:
            text = z.read("META-INF/MANIFEST.MF").decode("utf-8", "replace")
    except (zipfile.BadZipFile, OSError, KeyError):
        return None
    fp = {}
    for line in text.splitlines():
        key, sep, val = line.partition(":")
        if sep and key.strip() in keymap:
            fp[keymap[key.strip()]] = val.strip()
    if len(fp) != 3 or any(not v or v.startswith("${") for v in fp.values()):
        return None
    return fp


# class-file major = 44 + Java feature version (Java 8 -> 52, 11 -> 55, 17 -> 61).
_CLASS_MAJOR_BASE = 44


def _expected_class_major(java_release) -> int | None:
    try:
        return _CLASS_MAJOR_BASE + int(java_release)
    except (TypeError, ValueError):
        return None


def _own_class_pattern(module_dir: Path | None):
    # The module's own classes, from its sources: a jar class at a source file's package path,
    # where a path segment may carry a suffix (a versioned build relocates com/acme/FooOp to
    # com/acme/FooOpV2C). A path, not just a file name, because a shaded or bundled dependency
    # can share a simple name (com/google/cloud/spanner/Dialect beside Orm/Dialect.java).
    import re
    if module_dir is None:
        return None
    src = Path(module_dir) / "src" / "main" / "java"
    alts = set()
    for f in (src.rglob("*.java") if src.is_dir() else ()):
        parts = f.relative_to(src).with_suffix("").parts
        alts.add("/".join(re.escape(p) + "[A-Za-z0-9_]*" for p in parts[:-1])
                 + "/" * bool(parts[:-1]) + re.escape(parts[-1]) + r"\.class")
    return re.compile("(?:" + "|".join(sorted(alts)) + ")") if alts else None


def _jar_own_class_major(jar: Path, module_dir: Path | None = None) -> int | None:
    # Major version of one of the module's OWN classes -- NOT a shaded dependency, which may
    # legitimately be compiled at a different level. Own classes follow `module_dir`'s sources
    # (_own_class_pattern); when none match, the template's com/example/**. None if the jar has
    # no such class or can't be read.
    import zipfile, struct
    own = _own_class_pattern(module_dir)
    try:
        with zipfile.ZipFile(jar) as z:
            classes = [n for n in z.namelist()
                       if n.endswith(".class") and "-info" not in n.rsplit("/", 1)[-1]]
            names = sorted(n for n in classes if own and own.fullmatch(n)) or sorted(
                n for n in classes if n.startswith("com/example/"))   # the template's package
            if not names:
                return None
            data = z.read(names[0])
            if len(data) < 8 or data[:4] != b"\xca\xfe\xba\xbe":
                return None
            return struct.unpack(">H", data[6:8])[0]
    except (zipfile.BadZipFile, OSError, KeyError):
        return None


def _jar_unreadable(jar: Path) -> str | None:
    # A short human-readable reason when the jar on disk is not a readable zip archive
    # (truncated/corrupt -- typically an interrupted or concurrent `mvn`), or None when
    # it opens fine. This is deliberately a SEPARATE probe from the guards above: they
    # return None both for "corrupt" and for legitimately-unknowable cases (no manifest
    # stamp, no own classes in a valid jar), and those must stay reusable -- only actual
    # unreadability may force a rebuild.
    import zipfile
    try:
        with zipfile.ZipFile(jar):
            pass
    except (zipfile.BadZipFile, OSError) as e:
        return f"{type(e).__name__}: {e}"
    return None


def _assert_jar_java_version(jar: Path, java_release, module_dir: Path) -> None:
    expected = _expected_class_major(java_release)
    got = _jar_own_class_major(jar, module_dir)
    if expected is None or got is None:
        return   # can't determine -> don't block
    if got != expected:
        raise OpArtifactError(
            f"{jar.name} contains Java class-file major version {got}, but this release needs "
            f"JAVA_RELEASE={java_release} (major {expected}) -- the jar was compiled with the wrong "
            f"JDK (a stale build from another release). Run 'mvn clean' in {module_dir} and retry.")


def prebuilt_env_var(module_ref: str) -> str:
    """The module's own prebuilt-jar variable, e.g. SLT_PREBUILT_JAR_FOOOP for module FooOp.

    It outranks SLT_PREBUILT_JAR and SLT_PREBUILT_DIR, so a caller that loads several modules in
    one process (a pre-flight) gives each module its own jar."""
    return "SLT_PREBUILT_JAR_" + re.sub(r"[^A-Z0-9]", "_", module_name(module_ref).upper())


def _tag_re(module_ref: str) -> str:
    """The optional name tag in a jar name: a module that gained a tag keeps older untagged jars."""
    tag = name_tag(module_ref)
    return f"(?:{re.escape(tag)})?" if tag else ""


def _prebuilt_jar(module_ref: str, suffix: str, series: str | None = None
                  ) -> tuple[Path, str] | None:
    """The prebuilt jar to use instead of building `module_ref`, and the variable that chose it;
    None when no prebuilt variable is set. A directory must hold exactly one jar of THIS module
    named "<module>[<tag>][V<version>]-<suffix>.jar" or "-<series>.jar" (the name Maven gives the jar that
    ships), searched recursively; one of each is ambiguous. Another module's jar never stands in."""
    for var in (prebuilt_env_var(module_ref), "SLT_PREBUILT_JAR", "SLT_PREBUILT_DIR"):
        value = os.environ.get(var)
        if value:
            break
    else:
        return None
    path = Path(value).resolve()
    names = list(dict.fromkeys(n for n in (suffix, series) if n))
    if path.is_dir():
        mod = module_name(module_ref)
        # A release jar beside a series jar is ambiguous: one may be a stale framework copy.
        own = re.compile(rf"{re.escape(mod)}{_tag_re(module_ref)}(?:V\d[^-]*)?-(?:{'|'.join(map(re.escape, names))})\.jar",
                         re.IGNORECASE)
        matches = sorted(p for p in path.rglob("*.jar")
                         if own.fullmatch(p.name) and not opjarrelease.is_private_cache(p))
        if not matches:
            wanted = (f"series {suffix}" if len(names) == 1
                      else f"release suffix {suffix} or series {series}")
            raise OpJarRejected(f"{var}: no {mod} jar for {wanted} in {path}")
        if len(matches) > 1:
            raise OpJarRejected(f"{var}: multiple candidates for {mod} in {path}: "
                                  f"{[p.name for p in matches]}")
        path = matches[0]
    elif var == "SLT_PREBUILT_JAR" and path.is_file():
        mod_id = jar_module_name(path)
        mod = module_name(module_ref)
        own = re.compile(rf"{re.escape(mod)}{_tag_re(module_ref)}(?:V\d[^-]*)?", re.IGNORECASE)
        if mod_id and not own.fullmatch(mod_id):
            raise OpJarRejected(
                f"{var}: Striim-Module-Name {mod_id!r} does not match module {mod!r}: {path}")
        # No entry (UDF jars carry none): the file name must name the module, as in a folder. A
        # name ending in neither suffix is left to op_name_for's error.
        end = next((f"-{n}.jar" for n in names if path.name.endswith(f"-{n}.jar")), None)
        if not mod_id and end and not own.fullmatch(path.name[: -len(end)]):
            raise OpJarRejected(
                f"{var}: {path.name} has no Striim-Module-Name and is not named for module "
                f"{mod!r}: {path}")
    if not path.is_file():
        raise OpJarRejected(f"{var}: prebuilt jar not found: {path}")
    return path, var


def build_jar(module_ref: str, release: dict, run=None, report=None) -> BuiltArtifact:
    """Build module_ref (a repo-relative module dir or its pom.xml) against `release`
    (a dict as returned by inttest.releases.resolve_release / detect_release) and return the
    resulting BuiltArtifact. A matching `*-<SERIES>.jar` is REUSED only when it is newer than
    every module source (including OpenProcessorCommon's, see module docstring) AND its
    fingerprint sidecar records the same release; otherwise it is (re)built with the release
    env merged into the subprocess so each pom's `release-from-env` profile activates. A jar
    whose MANIFEST is stamped for a DIFFERENT release fails fast (asking for `mvn clean`); a
    jar with no stamp (built before the entries existed / by another toolchain) is accepted so
    long as the builder-agnostic bytecode guard confirms the right Java level.

    When configured releases share a series, opjarrelease extends the file suffix
    and isolates Maven output; STRIIM_SERIES and the deployed OP name stay unchanged.

    When a jar is (re)built, `report` (a callable taking one string) is invoked once with a
    human-readable trigger -- the reason the automatic rebuild fired (source changed / no jar
    for this series / stale target-classes cleared). It is NOT called when an up-to-date jar
    is reused. Defaults to a no-op so direct callers need not pass it."""
    module_dir = _root() / _module_dir(module_ref)
    notify = report or (lambda _reason: None)
    series = release.get("STRIIM_SERIES")
    if not series:
        raise OpArtifactError(f"release is missing STRIIM_SERIES: {release!r}")
    # File identity may extend the series; the build environment keeps the real series.
    versions = opjarrelease.configured_versions(_root())
    suffix = opjarrelease.jar_suffix(release, versions)
    fingerprint = _build_fingerprint(release)
    java_release = release.get("JAVA_RELEASE")
    chosen = _prebuilt_jar(module_ref, suffix, series)
    if chosen:
        prebuilt, var = chosen
        corrupt = _jar_unreadable(prebuilt)
        if corrupt is not None:
            raise OpJarRejected(f"prebuilt jar is not a readable jar ({corrupt}): {prebuilt}")
        try:
            _assert_jar_java_version(prebuilt, java_release, module_dir)
        except OpArtifactError as e:
            raise OpJarRejected(f"prebuilt jar ({var}) {prebuilt}: {e}") from None
        jar_name = prebuilt.name
        op_name = op_name_for(jar_name, suffix, series)
        digest = file_sha256(prebuilt)
        notify(f"using prebuilt jar ({var}): {prebuilt} (sha256: {digest})")
        return BuiltArtifact(path=prebuilt, name=jar_name, op_name=op_name, sha256=digest, origin="prebuilt")

    if not module_dir.is_dir():
        # Checked here, not left to `mvn`: with no directory, the build's subprocess raises
        # FileNotFoundError, which reads exactly like `mvn` missing from this host.
        raise OpModuleMissing(
            f"module directory {module_dir} does not exist -- check the case's module reference "
            f"{module_ref!r}")
    existing = _release_jar_candidates(module_dir, suffix)
    # >1 candidate is stale build output, not a broken repo: a version bump changes the
    # pom's finalName, and `mvn package` writes the new jar BESIDE the old one instead of
    # replacing it. Treated as a clean-rebuild trigger below rather than an error, because
    # (a) the harness cannot know which jar to drive, and (b) a plain rebuild would not
    # help -- only `mvn clean` removes the stale one. Erroring here instead made the test
    # SKIP (plugin.py turns OpArtifactError into pytest.skip), which reads like a pass in
    # a summary line. Same rationale and shape as the live tier (commit 2f313977a).
    ambiguous = len(existing) > 1
    jar = existing[0] if len(existing) == 1 else None
    # A jar that is not a readable zip (truncated by an interrupted/concurrent `mvn`) must
    # never be reused: the manifest/bytecode guards read it as None ("unknown", which is
    # legitimate for a VALID jar and must not block), and the mtime check cannot see
    # corruption -- so without this probe the truncated jar was handed to the Java harness,
    # which died with `ZipException: zip END header not found` and reported a test FAILURE
    # where PERF_SPEC.md §2 wants a rebuild (or, if unbuildable, a skip).
    corrupt = _jar_unreadable(jar) if jar is not None else None
    # One walk of the inputs serves the staleness check, the rebuild's reason and the record.
    srcs = _sources(module_dir)

    if jar is not None and corrupt is None:
        recorded = _read_manifest_fingerprint(jar)
        if recorded is not None and recorded != fingerprint:
            # The jar's MANIFEST is stamped for a different release -> refuse to reuse it.
            raise OpArtifactError(
                f"{jar.name} in {module_dir / 'target'} was built for {recorded}, but this run "
                f"resolves to {fingerprint}. Refusing to reuse a jar from a different Striim "
                f"release / Java level. Run 'mvn clean' in {module_dir} and retry.")
        # recorded matches, OR is absent (no Striim-Build-* manifest stamp -- a jar built before the
        # entries existed or by another toolchain). Absent is NOT a failure -- but the builder-
        # agnostic bytecode guard must hold: it catches a wrong Java LEVEL no matter who built the
        # jar (e.g. a 5.4/Java17 <-> 5.0/Java11 switch) and a stale-repackage whose manifest lies.
        _assert_jar_java_version(jar, java_release, module_dir)
        trigger = _stale_trigger(jar, module_dir, srcs)
        if trigger is None:
            return BuiltArtifact(path=jar, name=jar.name, op_name=op_name_for(jar.name, suffix), origin="reused")
        # Any stale input forces `mvn clean`, as in the live engine. The trigger is only the
        # FIRST reason found: another input may have changed behind an old mtime (a checkout,
        # an archive extract, a timestamp-preserving copy), and Maven, recompiling and
        # recopying by mtime, would keep its old output in an incremental `package` -- which
        # the build's source record would then vouch for. A removed source's
        # class or resource likewise stays in target/classes until a clean.
        clean = True
        try:
            changed = trigger.relative_to(module_dir)
        except ValueError:
            changed = trigger
        reason = f"source changed ({changed} is newer than {jar.name}) -> clean rebuild"
        if trigger == _source_record(jar):
            # Built by an older framework or by hand: what it was built from is unknown.
            reason = f"no source record for {jar.name} -> clean rebuild"
        elif jarinputs.is_removed(trigger, module_dir, srcs):
            reason = f"source removed ({changed} was built into {jar.name}) -> clean rebuild"
        elif jarinputs.mtime_hides(trigger, jar):
            reason = (f"source changed ({changed} differs from what {jar.name} was built from, "
                      f"mtime not newer) -> clean rebuild")
    elif corrupt is not None:
        # The interrupted build that truncated the jar may have left target/classes
        # half-written too, and shade would fold those into a plain `package` -- only
        # `mvn clean` guarantees a known-good state.
        clean = True
        reason = f"{jar.name} is not a readable jar ({corrupt}) -> clean rebuild"
    elif ambiguous:
        # Several *-<suffix>.jar in target/ (typically a version bump: V1B alongside V1C).
        # `clean` is mandatory -- a plain `package` leaves the stale jar in place and the
        # next run is ambiguous again.
        clean = True
        reason = (f"multiple *-{suffix}.jar in target/ "
                  f"({', '.join(p.name for p in existing)}) -> clean rebuild")
    else:
        # No jar for this suffix. If target/ still holds a DIFFERENT release's compiled output,
        # clean it -- mvn's compiler skips unchanged sources, so a plain `package` could shade
        # stale .class files (e.g. Java-17 bytecode into a nominally-5.0 jar). A fresh checkout
        # (no target/classes) needs no clean.
        clean = (module_dir / "target" / "classes").is_dir()
        reason = (f"no *-{suffix}.jar and stale target/classes present -> clean rebuild"
                  if clean else f"no *-{suffix}.jar found -> initial build")

    run = run or _default_run
    if suffix != series or len(versions) > 1:
        run = opjarrelease.release_runner(run, module_dir, release, suffix)
    build_env = {**os.environ, **{k: str(v) for k, v in release.items() if v is not None}}
    _verify_striim_home(build_env, release)
    if java_release:
        java_home = resolve_build_java_home(str(java_release))
        if java_home:
            build_env["JAVA_HOME"] = java_home
    # -DskipTests (not -Dmaven.test.skip): COMPILE the test sources at the release's Java level
    # so a Java-16+ construct slipping into a test is caught here, but do NOT RUN the suites.
    # `clean` is prepended whenever target/ holds output that cannot be trusted (above).
    # Announce the automatic (re)build and the trigger that caused it, so a long silent `mvn`
    # step isn't a silent surprise.
    notify(reason)
    # The record vouches for what the build read, so it is digested before Maven starts: an input
    # saved during the build may not be in the jar, and must still read as changed next run.
    started_from = jarinputs.digests(module_dir, srcs)
    goals = ["mvn", "-q"] + (["clean"] if clean else []) + ["package", "-DskipTests=true"]
    r = run(goals, str(module_dir), build_env)
    if getattr(r, "returncode", 1) != 0:
        out = (getattr(r, "stderr", "") or getattr(r, "stdout", "") or "")[-800:]
        raise OpBuildFailed(f"mvn package failed in {module_dir}:\n{out}")
    existing = _release_jar_candidates(module_dir, suffix)
    if len(existing) != 1:
        raise OpBuildFailed(
            f"build succeeded but no unambiguous *-{suffix}.jar found in "
            f"{module_dir / 'target'} (found: {[p.name for p in existing]})")
    jar = existing[0]
    # The MANIFEST stamp is written by the pom during the build, not here; verify what landed.
    # This run built it, so a wrong Java level here is a build that did not produce the release
    # it was asked for (OpBuildFailed), not a stale jar to clean (the reuse path's OpArtifactError).
    try:
        _assert_jar_java_version(jar, java_release, module_dir)
    except OpArtifactError as e:
        raise OpBuildFailed(str(e)) from None
    _write_source_record(jar, module_dir, started_from)
    return BuiltArtifact(path=jar, name=jar.name, op_name=op_name_for(jar.name, suffix), origin="built")


# --- assert.junit: the module's own JUnit tests, against the services the case provisions --------

@dataclass(frozen=True)
class JUnitResult:
    """What one `mvn test` run did, read from the surefire reports it wrote."""
    returncode: int
    tests: int = 0
    failures: int = 0
    errors: int = 0
    skipped: int = 0
    failed: tuple = ()        # "Class.method" of each failing or erroring test
    skipped_names: tuple = ()  # "Class.method" (or the class) of each skipped test
    unreadable: tuple = ()    # report files that could not be parsed
    output: str = ""          # Maven's stdout and stderr
    reports: str = ""         # the surefire reports directory read

    @property
    def ran(self) -> int:
        return self.tests - self.skipped


def _write_release_pom(module_dir: Path, output: Path) -> Path:
    """A temporary POM beside the module's, building into `output`: the directory
    `opjarrelease.release_runner` builds this release's jar into, so the tests compile and run
    against the same release's classes. Named with opjarrelease's prefix, so a POM left by a killed
    run is removed as theirs are."""
    import tempfile
    import xml.etree.ElementTree as ET
    opjarrelease._remove_abandoned_poms(module_dir)
    tree = ET.parse(module_dir / "pom.xml")
    project = tree.getroot()
    ns = project.tag.removesuffix("project")
    if ns:
        ET.register_namespace("", ns[1:-1])
    build = project.find(ns + "build")
    if build is None:
        build = ET.SubElement(project, ns + "build")
    directory = build.find(ns + "directory")
    if directory is None:
        directory = ET.SubElement(build, ns + "directory")
    directory.text = str(output)
    with tempfile.NamedTemporaryFile(prefix=f"{opjarrelease._POM_PREFIX}{os.getpid()}-",
                                     suffix=".xml", dir=module_dir, delete=False) as f:
        pom = Path(f.name)
    tree.write(pom, encoding="utf-8", xml_declaration=True)
    return pom


def _read_surefire_reports(reports: Path) -> dict:
    import xml.etree.ElementTree as ET
    out = {"tests": 0, "failures": 0, "errors": 0, "skipped": 0,
           "failed": [], "skipped_names": [], "unreadable": []}
    for report in sorted(reports.glob("TEST-*.xml")):
        try:
            root = ET.parse(report).getroot()
        except (ET.ParseError, OSError):
            out["unreadable"].append(report.name)
            continue
        for suite in root.iter("testsuite"):
            for key in ("tests", "failures", "errors", "skipped"):
                try:
                    out[key] += int(suite.get(key) or 0)
                except ValueError:
                    out["unreadable"].append(report.name)
            for case in suite.findall("testcase"):
                name = ".".join(n for n in (case.get("classname"), case.get("name")) if n)
                if case.find("failure") is not None or case.find("error") is not None:
                    out["failed"].append(name)
                if case.find("skipped") is not None:
                    out["skipped_names"].append(name)
    return out


def run_module_tests(module_ref: str, release: dict, pattern: str, run=None) -> JUnitResult:
    """Run `module_ref`'s JUnit tests matching `pattern` (surefire's -Dtest) with Maven, in the
    environment `build_jar` builds in (the release's variables, STRIIM_HOME checked, the release's
    JDK) on top of this process's, so a service variable the engine exported (BIGTABLE_EMULATOR_HOST)
    reaches the forked test JVM. MAVEN_OPTS, and with it a lane's local repository, comes from the
    environment as for `build_jar`. No `clean`: the case's `build_jar` has just brought the
    module's output up to date for this release.

    Only this run's reports are read: the `TEST-*.xml` files in the reports directory are removed
    first, and nothing else is. The caller holds the module's build lock.

    Raises OpModuleMissing for a module directory that does not exist, OpArtifactError for a
    missing build prerequisite (no STRIIM_SERIES, STRIIM_HOME without the release, no JDK for it)
    and FileNotFoundError when `mvn` is not installed."""
    module_dir = _root() / _module_dir(module_ref)
    series = release.get("STRIIM_SERIES")
    if not series:
        raise OpArtifactError(f"release is missing STRIIM_SERIES: {release!r}")
    if not module_dir.is_dir():
        raise OpModuleMissing(
            f"module directory {module_dir} does not exist -- check the case's module reference "
            f"{module_ref!r}")
    build_env = {**os.environ, **{k: str(v) for k, v in release.items() if v is not None}}
    _verify_striim_home(build_env, release)
    java_release = release.get("JAVA_RELEASE")
    if java_release:
        java_home = resolve_build_java_home(str(java_release))
        if java_home:
            build_env["JAVA_HOME"] = java_home
    argv = ["mvn", "-q", "test", f"-Dtest={pattern}", "-Dsurefire.failIfNoSpecifiedTests=false"]
    # Where build_jar's output is: target/, or, when releases share a series, the release's own
    # build directory (opjarrelease.release_runner).
    versions = opjarrelease.configured_versions(_root())
    isolated = opjarrelease.jar_suffix(release, versions) != series or len(versions) > 1
    output = (module_dir / "target" / ".releases" / release["STRIIM_VERSION"] if isolated
              else module_dir / "target")
    reports = output / "surefire-reports"
    for old in reports.glob("TEST-*.xml"):
        old.unlink(missing_ok=True)
    run = run or _default_run
    pom = None
    try:
        if isolated:
            try:
                pom = _write_release_pom(module_dir, output)
            except Exception as e:   # noqa: BLE001 -- an unreadable pom fails the run, as mvn would
                return JUnitResult(returncode=1, output=f"cannot read {module_dir / 'pom.xml'}: {e}",
                                   reports=str(reports))
            argv += ["-f", str(pom)]
        r = run(argv, str(module_dir), build_env)
    finally:
        if pom is not None:
            pom.unlink(missing_ok=True)
    text = (getattr(r, "stdout", "") or "") + (getattr(r, "stderr", "") or "")
    counts = _read_surefire_reports(reports)
    return JUnitResult(returncode=getattr(r, "returncode", 1), tests=counts["tests"],
                       failures=counts["failures"], errors=counts["errors"],
                       skipped=counts["skipped"], failed=tuple(counts["failed"]),
                       skipped_names=tuple(counts["skipped_names"]),
                       unreadable=tuple(counts["unreadable"]), output=text, reports=str(reports))


def junit_problems(result: JUnitResult, min_tests: int) -> list[str]:
    """Why `result` fails an `assert.junit` case; empty when it passes. A skipped test fails it: in
    this tier a skip means the service's environment did not reach the test JVM."""
    problems = []
    if result.returncode != 0:
        named = f"; failing: {', '.join(result.failed)}" if result.failed else ""
        problems.append(f"mvn test exited {result.returncode}{named}\n"
                        f"--- mvn output (tail) ---\n{result.output[-1500:]}")
    elif result.failed:
        problems.append(f"failing tests: {', '.join(result.failed)}")
    if result.unreadable:
        problems.append(f"unreadable surefire report(s) in {result.reports}: "
                        f"{', '.join(result.unreadable)}")
    if result.skipped:
        names = ", ".join(result.skipped_names) or "(not named in the reports)"
        problems.append(
            f"{result.skipped} test(s) skipped: {names}. A skip here means the service's "
            f"environment (e.g. BIGTABLE_EMULATOR_HOST) did not reach the test JVM, or the "
            f"tests are disabled; either way they did not test the service")
    if result.ran < min_tests:
        problems.append(f"{result.ran} test(s) ran, fewer than min_tests {min_tests} "
                        f"(reports: {result.reports})")
    return problems
