#!/usr/bin/env python3
"""Cut a framework release: version, template pin, release notes, commit, tag, push, GitHub release.

    python tools/release.py 0.2.0             # dry run: check, then print every step
    python tools/release.py --bump minor      # the same, next minor version
    python tools/release.py --bump minor --apply   # commit and tag locally; push nothing
    python tools/release.py --bump minor --push    # also push main + tag, create the release
    python tools/release.py --bootstrap-pin --push # a fresh repository, once, before its first release

Maintainers only; see docs/internals/RELEASING.md. Refuses unless the checkout is `main`, has
no uncommitted or untracked files and equals `origin/main` after a fetch. The hermetic suites run
before any file changes (`--skip-tests` skips them, with a warning). The notes are either written
by hand (the `## Unreleased` section of RELEASE-NOTES.md, or `--notes-file`) or the titles of the pull
requests merged since the previous `vX.Y.Z` tag; generated notes need a deny-pattern file
(`--deny-patterns` or RELEASE_DENY_PATTERNS) and are refused if any title matches. The notes travel in
the annotated tag. The release turns the `## Unreleased` sections of RELEASE-NOTES.md and
docs/UPGRADING.md into the version's own and leaves each an empty `## Unreleased` for the next one.

A release refuses while the consumer template's pin names nothing in this repository, which is the
state of a fresh repository made from another one's tree. `--bootstrap-pin`, before the first
release only, pins the template to the current commit and commits that.
"""
from __future__ import annotations

import argparse
import ast
import base64
import configparser
import datetime
import email.parser
import gzip
import hashlib
import io
import json
import os
import re
import shlex
import shutil
import subprocess
import sys
import tarfile
import tempfile
import tomllib
import zipfile
from pathlib import Path, PurePosixPath

ROOT = Path(__file__).resolve().parents[1]
PYPROJECTS = ("pyproject.toml", "scripts/live/pyproject.toml", "scripts/integration/pyproject.toml")
NOTES = "RELEASE-NOTES.md"
NOTES_HEADER = ("# Release notes\n\nOne entry per release, newest first. `## Unreleased` at the top is what `main` has "
                "gained since\nthe last release; the release makes it that version's entry.\n")
UPGRADING = "docs/UPGRADING.md"
# The standing section each pull request that changes behaviour adds to, and what it holds when empty.
UNRELEASED = "## Unreleased"
UNRELEASED_EMPTY = "Nothing yet."
_UNRELEASED = re.compile(r"^## Unreleased[ \t]*\n", re.M)
# The hermetic suites: (directory, arguments after the interpreter). No Docker, no Striim. The same
# three as CONTRIBUTING.md and .github/workflows/hermetic-tests.yml (tests/test_ci_workflow.py).
SUITES = [
    (".", ["-m", "pytest", "-q", "-p", "no:cacheprovider", "-m", "not live and not docker", "tests"]),
    ("scripts/live", ["-m", "pytest", "-q", "-p", "no:cacheprovider", "-m", "not live", "tests"]),
    ("scripts/integration", ["-m", "pytest", "-q", "-p", "no:cacheprovider", "-m", "not integration and not docker",
                             "tests"]),
]
SEMVER = re.compile(r"(\d+)\.(\d+)\.(\d+)")
_SQUASH = re.compile(r"^(?P<title>.+) \(#(?P<n>\d+)\)$")
_MERGE = re.compile(r"^Merge pull request #(?P<n>\d+) from \S+")
# Every literal a package reports as its version at run time; tests/test_release.py checks the list.
RUNTIME_VERSIONS = ("scripts/cli/striim_test/__init__.py", "scripts/live/livetest/__init__.py",
                    "scripts/integration/inttest/__init__.py")
# The consumer template's pin: a release names itself, so a repo made from the template syncs to it.
TEMPLATE_PIN = "templates/consumer-repo/framework.pin"
_RUNTIME_LINE = re.compile(r'^__version__\s*=\s*"([^"]*)"', re.M)
# Always checked. Names (customers, hosts, private repositories) come from the caller's file, one
# `<kind> <regex>` per line, `#` comments allowed.
BUILTIN_DENY = [
    ("path", r"/home/[a-z][a-z0-9_-]+/"), ("path", r"/Users/[A-Za-z][A-Za-z0-9_.-]+/"),
    ("host", r"\b10\.\d{1,3}\.\d{1,3}\.\d{1,3}\b"), ("host", r"\b192\.168\.\d{1,3}\.\d{1,3}\b"),
    ("host", r"\b172\.(1[6-9]|2\d|3[01])\.\d{1,3}\.\d{1,3}\b"),
]

# --- Launcher wheel build & validation constants --------------------------------------------
LAUNCHER_PYPROJECT = "launcher/pyproject.toml"
LAUNCHER_PACKAGE = "striim_test_launcher"
LAUNCHER_ENTRY_POINT = "striim_test_launcher.cli:main"
WHEEL_BUILD_TIMEOUT_S = 120

_PAYLOAD_EXACT_FILES = frozenset({
    "LICENSE",
    "tools/python/striim_api.py",
    "scripts/integration/java/pom.xml",
})
_PAYLOAD_ALLOWED_PREFIXES = (
    "scripts/cli/striim_test/",
    "scripts/live/livetest/",
    "scripts/live/services/",
    "scripts/live/regression/",
    "scripts/integration/inttest/",
    "scripts/integration/services/",
    "scripts/integration/regression/",
    "scripts/integration/java/src/main/",
)
_PAYLOAD_FORBIDDEN_SUFFIXES = (
    ".deb", ".rpm", ".tar.gz", ".tgz", ".zip", ".jar", ".war", ".class",
    ".pem", ".jks", ".p12", ".key", ".pyc", ".pyo",
    ".part", ".tmp", ".bak", ".orig", ".swp",
)
_PAYLOAD_FORBIDDEN_SEGMENTS = frozenset({
    "tests", "__pycache__", "target", ".state", ".local-evidence",
    "runs", "lifecycle", "site-packages", "dist-packages",
})
_PAYLOAD_ALLOWED_ENV_FILE = "scripts/live/services/striim/.env"
_PAYLOAD_ALLOWED_STRIIM_ENV_KEYS = frozenset({
    "INSTANTCLIENT_VERSION", "INSTANTCLIENT_ZIPFILE", "INSTANTCLIENT_FOLDER",
})
_STRIIM_IMAGE_DEPS_PREFIX = "scripts/live/services/striim/images/striim/deps/"
_STRIIM_IMAGE_FILES_PREFIX = "scripts/live/services/striim/images/striim/files/"
_STRIIM_IMAGE_ALLOWED_DEPS = frozenset({
    "scripts/live/services/striim/images/striim/deps/.gitignore",
    "scripts/live/services/striim/images/striim/deps/extra-lib/README.md",
})
_STRIIM_IMAGE_ALLOWED_FILES = frozenset({
    "scripts/live/services/striim/images/striim/files/entrypoint.sh",
    "scripts/live/services/striim/images/striim/files/jmx_prometheus_config.yaml",
})
_LAUNCHER_MODULES = frozenset({
    "__init__.py",
    "__main__.py",
    "_child_bootstrap.py",
    "cli.py",
    "errors.py",
    "inventory.py",
    "lease.py",
    "maintenance.py",
    "platform_paths.py",
    "project_binding.py",
    "striim_source.py",
})
_PROVENANCE_REL = "scripts/live/livetest/_provenance.py"
_DOWNLOAD_DEPS_REL = "scripts/live/services/striim/download-dependencies.sh"
_DOWNLOAD_DEPS_STUB = (
    "#!/usr/bin/env bash\n"
    'echo "ERROR: download-dependencies.sh is disabled in a released framework package." >&2\n'
    'echo "  Provide Striim via STRIIM_URL (native mode), or export SLT_STRIIM_DEPS_MANIFEST in the shell (Docker mode)." >&2\n'
    "exit 2\n"
).encode("utf-8")
_REQUIRED_EXPORT_FILES = (
    "pyproject.toml",
    "LICENSE",
    "launcher/pyproject.toml",
    *(f"launcher/{LAUNCHER_PACKAGE}/{m}" for m in sorted(_LAUNCHER_MODULES)),
    "scripts/live/livetest/__init__.py",
    "scripts/live/livetest/plugin.py",
    "scripts/live/livetest/paths.py",
    "scripts/live/livetest/cli.py",
    "scripts/live/livetest/preflight.py",
    "scripts/live/livetest/ownership.py",
    "scripts/cli/striim_test/__init__.py",
    "scripts/cli/striim_test/__main__.py",
    "scripts/cli/striim_test/cli.py",
    "scripts/cli/striim_test/_bootstrap.py",
    "scripts/cli/striim_test/pytest_guard.py",
    "scripts/integration/inttest/__init__.py",
    "scripts/integration/inttest/plugin.py",
    "scripts/integration/inttest/paths.py",
    "scripts/integration/inttest/cli.py",
    "scripts/integration/java/pom.xml",
    "tools/python/striim_api.py",
)
_REQUIRED_PAYLOAD_FILES = (
    "LICENSE",
    "scripts/cli/striim_test/__init__.py",
    "scripts/cli/striim_test/__main__.py",
    "scripts/cli/striim_test/cli.py",
    "scripts/cli/striim_test/_bootstrap.py",
    "scripts/cli/striim_test/pytest_guard.py",
    "scripts/live/livetest/__init__.py",
    "scripts/live/livetest/plugin.py",
    "scripts/live/livetest/paths.py",
    "scripts/live/livetest/cli.py",
    "scripts/live/livetest/preflight.py",
    "scripts/live/livetest/ownership.py",
    _PROVENANCE_REL,
    _DOWNLOAD_DEPS_REL,
    "scripts/live/services/striim/deps.sha256",
    "scripts/integration/inttest/__init__.py",
    "scripts/integration/inttest/plugin.py",
    "scripts/integration/inttest/paths.py",
    "scripts/integration/inttest/cli.py",
    "scripts/integration/java/pom.xml",
    "tools/python/striim_api.py",
)
_DRIVE_RE = re.compile(r"^[A-Za-z]:")
_HEX64_RE = re.compile(r"^[0-9a-f]{64}$")
_HEX40_RE = re.compile(r"^[0-9a-f]{40}$")


class Refused(Exception):
    pass


def git(repo, *args, check=True, timeout=None):
    try:
        r = subprocess.run(
            ["git", "-C", str(repo), *args],
            capture_output=True,
            text=True,
            timeout=timeout,
        )
    except (OSError, subprocess.TimeoutExpired) as exc:
        raise Refused(f"git {' '.join(args)} failed: {exc}") from exc
    if check and r.returncode:
        raise Refused(f"git {' '.join(args)} failed: {r.stderr.strip()}")
    return r.stdout.strip() if r.returncode == 0 else None


def parse(version):
    m = SEMVER.fullmatch(version)
    if not m:
        raise Refused(f"version {version!r} is not X.Y.Z")
    return tuple(int(p) for p in m.groups())


def bump(version, part):
    major, minor, patch = parse(version)
    return {"major": f"{major + 1}.0.0", "minor": f"{major}.{minor + 1}.0",
            "patch": f"{major}.{minor}.{patch + 1}"}[part]


def _project_table(text):
    """(start, end) of the [project] table's body."""
    m = re.search(r"^\[project\]\s*$", text, re.M)
    if not m:
        raise Refused("no [project] table")
    nxt = re.search(r"^\[", text[m.end():], re.M)
    return m.end(), m.end() + nxt.start() if nxt else len(text)


_VERSION_LINE = re.compile(r'^version\s*=\s*"([^"]*)"', re.M)


def read_version(text):
    start, end = _project_table(text)
    m = _VERSION_LINE.search(text, start, end)
    if not m:
        raise Refused("no version in [project]")
    return m.group(1)


def set_version(text, version):
    start, end = _project_table(text)
    m = _VERSION_LINE.search(text, start, end)
    if not m:
        raise Refused("no version in [project]")
    return text[:m.start()] + f'version = "{version}"' + text[m.end():]


def read_runtime_version(text):
    m = _RUNTIME_LINE.search(text)
    if not m:
        raise Refused("no __version__ literal")
    return m.group(1)


def set_runtime_version(text, version):
    read_runtime_version(text)
    return _RUNTIME_LINE.sub(f'__version__ = "{version}"', text, count=1)


def load_patterns(path):
    patterns = list(BUILTIN_DENY)
    if path:
        try:
            lines = Path(path).read_text(encoding="utf-8").splitlines()
        except OSError as e:
            raise Refused(f"deny-pattern file: {e}")
        for line in lines:
            line = line.strip()
            if line and not line.startswith("#"):
                kind, _, pat = line.partition(" ")
                patterns.append((kind, pat.strip()))
    try:
        return [(kind, re.compile(pat)) for kind, pat in patterns]
    except re.error as e:
        raise Refused(f"deny-pattern file: bad pattern: {e}")


def deny_hits(labelled, patterns):
    """`label: text  [kind: match]` for each (label, text) a pattern matches."""
    return [f"{label}: {text}  [{kind}: {m.group(0)}]" for label, text in labelled
            for kind, rx in patterns if (m := rx.search(text))]


def previous_tag(repo):
    """The highest vX.Y.Z tag reachable from HEAD, or None."""
    tags = (git(repo, "tag", "--merged", "HEAD", "--list", "v*") or "").split()
    tags = [t for t in tags if SEMVER.fullmatch(t[1:])]
    return max(tags, key=lambda t: parse(t[1:])) if tags else None


def pull_requests(repo, since):
    """(number, title) of each pull request merged on main after `since` (all history if None)."""
    span = f"{since}..HEAD" if since else "HEAD"
    log = git(repo, "log", "--first-parent", "--reverse", "--format=%s%x1f%b%x1e", span) or ""
    found = {}
    for record in log.split("\x1e"):
        if not record.strip():
            continue
        subject, _, body = record.strip("\n").partition("\x1f")
        if m := _SQUASH.match(subject):
            found[int(m["n"])] = m["title"].strip()
        elif m := _MERGE.match(subject):
            title = next((line.strip() for line in body.splitlines() if line.strip()), subject)
            found[int(m["n"])] = title
    return sorted(found.items())


def notes_body(prs):
    lines = [f"- {title} (#{n})" for n, title in prs] or ["- No pull requests merged since the previous release."]
    return "\n".join(lines) + "\n"


def notes_entry(version, prs, date, body=None):
    return f"## v{version} ({date})\n\n" + (body.strip() + "\n" if body is not None else notes_body(prs))


def _unreleased_span(text):
    """(start, body start, end) of the `## Unreleased` section, or None."""
    m = _UNRELEASED.search(text or "")
    if not m:
        return None
    nxt = re.search(r"^## ", text[m.end():], re.M)
    return m.start(), m.end(), m.end() + nxt.start() if nxt else len(text)


def unreleased(text):
    """The `## Unreleased` section's entries ("" when it holds only the placeholder), or None without one."""
    span = _unreleased_span(text)
    if span is None:
        return None
    body = text[span[1]:span[2]].strip()
    return "" if body in ("", UNRELEASED_EMPTY) else body


def promote_unreleased(text, heading):
    """`text` with its `## Unreleased` entries under `heading` and an empty `## Unreleased` above, or
    None when the section is missing or empty."""
    body = unreleased(text)
    if not body:
        return None
    start, _, end = _unreleased_span(text)
    return text[:start] + f"{UNRELEASED}\n\n{UNRELEASED_EMPTY}\n\n{heading}\n\n{body}\n\n" + text[end:].lstrip("\n")


def add_entry(existing, entry):
    """The notes file with `entry` as its newest entry, below an empty `## Unreleased` if it has one."""
    text = existing if existing is not None else NOTES_HEADER
    span = _unreleased_span(text)
    if span is not None:
        start, _, end = span
        return text[:start] + f"{UNRELEASED}\n\n{UNRELEASED_EMPTY}\n\n" + entry + "\n" + text[end:].lstrip("\n")
    m = re.search(r"^## ", text, re.M)
    if m:
        return text[:m.start()] + entry + "\n" + text[m.start():]
    return text.rstrip("\n") + "\n\n" + entry


def preflight(repo, remote, fetch, notes_file=None):
    branch = git(repo, "symbolic-ref", "--quiet", "--short", "HEAD", check=False)
    if branch != "main":
        raise Refused(f"not on main (on {branch or 'a detached HEAD'})")
    if git(repo, "status", "--porcelain", "--untracked-files=no"):
        raise Refused("uncommitted tracked changes; commit or stash them first")
    allowed = set()
    if notes_file and notes_file.resolve().is_relative_to(repo):
        allowed.add(notes_file.resolve().relative_to(repo).as_posix())
    untracked = [p for p in (git(repo, "ls-files", "--others", "--exclude-standard") or "").splitlines()
                 if p not in allowed]
    if untracked:
        raise Refused("untracked files (move them out or ignore them; only --notes-file may be untracked): "
                      + ", ".join(untracked[:10]))
    if fetch:
        git(repo, "fetch", "--quiet", "--tags", remote, "main")
    upstream = git(repo, "rev-parse", "--verify", "--quiet", f"refs/remotes/{remote}/main", check=False)
    if upstream is None:
        raise Refused(f"no {remote}/main to compare with")
    if upstream != git(repo, "rev-parse", "HEAD"):
        raise Refused(f"main is not equal to {remote}/main; pull or push first")


def consumer_pins(repo):
    """The starter and worked consumer repos share the release pin lifecycle."""
    return [TEMPLATE_PIN, *sorted(str(p.relative_to(repo))
                                 for p in repo.glob("examples/*/framework.pin"))]


def pin_resolves(repo, relative=TEMPLATE_PIN):
    """The template pin (a full commit or a tag) names a commit of this repository."""
    path = repo / relative
    words = path.read_text().split() if path.exists() else []
    if not words:
        return False
    ref = words[0] if re.fullmatch(r"[0-9a-fA-F]{40}", words[0]) else f"refs/tags/{words[0]}"
    return git(repo, "rev-parse", "--verify", "--quiet", f"{ref}^{{commit}}", check=False) is not None


def bootstrap_pin(repo, args, dry):
    """Pin the template to HEAD so the first release's suites pass; the release then moves it to its tag."""
    prev = previous_tag(repo)
    if prev:
        raise Refused(f"--bootstrap-pin is for a repository's first release; {prev} exists, "
                      f"and each release moves the pin to its own tag")
    invalid = [relative for relative in consumer_pins(repo) if not pin_resolves(repo, relative)]
    if not invalid:
        print(f"{TEMPLATE_PIN} and worked consumer pins already name commits of this repository; nothing to do.")
        return 0
    head = git(repo, "rev-parse", "HEAD")
    if dry:
        print("DRY RUN: nothing is changed. --apply commits locally; --push also pushes main.")
    for relative in invalid:
        pin = repo / relative
        old = pin.read_text().strip() if pin.exists() else "(none)"
        step(f"{relative}: pin {old} -> {head}")
        if not dry:
            pin.write_text(head + "\n")
    commands = [["git", "add", *invalid],
                ["git", "commit", "-q", "-m", "Pin consumer repositories to this repository's baseline"],
                ["git", "push", args.remote, "main"]]
    for cmd in commands:
        step(shlex.join(cmd))
        if dry or (cmd[1] == "push" and not args.push):
            continue
        git(repo, *cmd[1:])
    print("DRY RUN complete." if dry else "Pin pushed; run the release next." if args.push
          else "Pin committed, not pushed: push main, then run the release.")
    return 0


def plan(repo, args):
    current = {rel: read_version((repo / rel).read_text()) for rel in PYPROJECTS}
    current.update({rel: read_runtime_version((repo / rel).read_text()) for rel in RUNTIME_VERSIONS})
    invalid = [relative for relative in consumer_pins(repo) if not pin_resolves(repo, relative)]
    if invalid:
        raise Refused(f"{invalid[0]} names nothing in this repository; a fresh repository runs "
                      f"`tools/release.py --bootstrap-pin --push` once before its first release")
    base = current[PYPROJECTS[0]]
    version = bump(base, args.bump) if args.bump else args.version
    parse(version)
    tag = f"v{version}"
    if git(repo, "rev-parse", "--verify", "--quiet", f"refs/tags/{tag}", check=False):
        raise Refused(f"tag {tag} already exists")
    prev = previous_tag(repo)
    if prev and parse(version) <= parse(prev[1:]):
        raise Refused(f"{version} is not above the previous release {prev}")
    date = datetime.date.today().isoformat()
    notes_path = repo / NOTES
    pending = unreleased(notes_path.read_text(encoding="utf-8")) if notes_path.exists() else None
    if pending and args.notes_file:
        raise Refused(f"{NOTES} has entries under {UNRELEASED!r} and --notes-file was given; release from "
                      f"the section (drop --notes-file), or move its entries into the notes file and leave "
                      f"the section {UNRELEASED_EMPTY!r}")
    if pending:
        # Hand-written in the tree by the pull requests themselves: checked like a --notes-file.
        labelled = [(f"{NOTES} {UNRELEASED} line {i}", line) for i, line in enumerate(pending.splitlines(), 1)]
        hits = deny_hits(labelled, load_patterns(args.deny_patterns))
        entry = notes_entry(version, None, date, pending)
    elif args.notes_file:
        try:
            body = args.notes_file.read_text(encoding="utf-8")
        except OSError as e:
            raise Refused(f"--notes-file: {e}")
        if not body.strip():
            raise Refused(f"--notes-file {args.notes_file} is empty")
        labelled = [(f"{args.notes_file.name} line {i}", line) for i, line in enumerate(body.splitlines(), 1)]
        hits = deny_hits(labelled, load_patterns(args.deny_patterns))
        entry = notes_entry(version, None, date, body)
    else:
        if not prev:
            # The history before the first release came from another repository, PR numbers and all.
            raise Refused("no previous vX.Y.Z tag: write the first release's notes by hand and pass --notes-file")
        if not args.deny_patterns:
            raise Refused("generated notes need a deny-pattern file (--deny-patterns or RELEASE_DENY_PATTERNS); "
                          "or write the notes by hand and pass --notes-file")
        prs = pull_requests(repo, prev)
        hits = deny_hits([(f"#{n}", title) for n, title in prs], load_patterns(args.deny_patterns))
        entry = notes_entry(version, prs, date)
    if hits:
        raise Refused("the release notes match the deny patterns; edit them into a --notes-file:\n  "
                      + "\n  ".join(hits))
    return version, tag, prev, current, entry


def step(text):
    print(f"==> {text}", flush=True)


def run_suites(repo, python, dry):
    for where, argv in SUITES:
        cwd = repo / where
        step(f"(cd {where} && {shlex.join([python, *argv])})")
        if dry:
            continue
        if subprocess.run([python, *argv], cwd=cwd).returncode:
            raise SystemExit(f"suite failed in {where}; nothing was changed")


# --- Launcher wheel build & validation ------------------------------------------------------

def _validate_rel_path(raw: str) -> str:
    if not isinstance(raw, str) or not raw:
        raise Refused(f"unsafe path in archive: {raw!r}")
    if "\x00" in raw or "\\" in raw or any(ord(c) < 32 for c in raw):
        raise Refused(f"unsafe path in archive: {raw!r}")
    if raw.startswith("/") or _DRIVE_RE.match(raw):
        raise Refused(f"absolute path in archive: {raw!r}")
    parts = raw.split("/")
    if any(p in ("", ".", "..") for p in parts) or PurePosixPath(raw).as_posix() != raw:
        raise Refused(f"non-canonical or traversing path in archive: {raw!r}")
    return raw


def _parse_service_keys_ast(source: str, label: str) -> tuple[str, ...]:
    """Parse ``SERVICE_KEYS`` from ``scripts/live/livetest/paths.py`` using AST only."""
    try:
        tree = ast.parse(source, filename=label)
    except SyntaxError as exc:
        raise Refused(f"{label} is not valid Python: {exc}") from exc
    tuples: dict[str, tuple[str, ...]] = {}
    for node in tree.body:
        if not isinstance(node, ast.Assign) or len(node.targets) != 1:
            continue
        target = node.targets[0]
        if not isinstance(target, ast.Name):
            continue
        name = target.id
        if isinstance(node.value, (ast.Tuple, ast.List)) and all(
            isinstance(el, ast.Constant) and isinstance(el.value, str) for el in node.value.elts
        ):
            tuples[name] = tuple(el.value for el in node.value.elts)
        elif name == "SERVICE_KEYS":
            resolved = _eval_name_add(node.value, tuples)
            if resolved is not None:
                tuples[name] = resolved
    keys = tuples.get("SERVICE_KEYS")
    if not keys:
        raise Refused(f"{label} does not declare a parseable non-empty SERVICE_KEYS tuple")
    return keys


def _eval_name_add(node: ast.AST, env: dict[str, tuple[str, ...]]) -> tuple[str, ...] | None:
    if isinstance(node, ast.Name):
        return env.get(node.id)
    if isinstance(node, (ast.Tuple, ast.List)) and all(
        isinstance(el, ast.Constant) and isinstance(el.value, str) for el in node.elts
    ):
        return tuple(el.value for el in node.elts)
    if isinstance(node, ast.BinOp) and isinstance(node.op, ast.Add):
        left = _eval_name_add(node.left, env)
        right = _eval_name_add(node.right, env)
        if left is not None and right is not None:
            return left + right
    return None


def _is_payload_allowed(rel: str) -> bool:
    if rel in _PAYLOAD_EXACT_FILES:
        return True
    if not rel.startswith(_PAYLOAD_ALLOWED_PREFIXES):
        return False
    parts = rel.split("/")
    if "tests" in parts or "__pycache__" in parts:
        return False
    if rel.endswith((".pyc", ".pyo")):
        return False
    return True


def _check_name_collisions(paths, label: str) -> None:
    """Enforce exact, file-vs-directory, and case-insensitive collisions across files and implied dirs."""
    seen_files: set[str] = set()
    seen_dirs: set[str] = set()
    seen_lower: dict[str, str] = {}
    for raw in paths:
        rel = _validate_rel_path(raw)
        if rel in seen_files:
            raise Refused(f"{label}: duplicate entry {rel!r}")
        if rel in seen_dirs:
            raise Refused(f"{label}: file/directory collision at {rel!r}")
        low = rel.lower()
        if low in seen_lower and seen_lower[low] != rel:
            raise Refused(f"{label}: case-colliding entries {seen_lower[low]!r} and {rel!r}")
        seen_files.add(rel)
        seen_lower[low] = rel

        parts = rel.split("/")
        for depth in range(1, len(parts)):
            d = "/".join(parts[:depth])
            if d in seen_files:
                raise Refused(f"{label}: file/directory collision at {d!r}")
            d_low = d.lower()
            if d_low in seen_lower and seen_lower[d_low] != d:
                raise Refused(
                    f"{label}: case-colliding directories/entries {seen_lower[d_low]!r} and {d!r}"
                )
            seen_dirs.add(d)
            seen_lower[d_low] = d


def _check_payload_denylist(rel: str, data: bytes) -> None:
    parts = rel.split("/")
    for seg in parts:
        if seg in _PAYLOAD_FORBIDDEN_SEGMENTS:
            raise Refused(f"forbidden path segment {seg!r} in payload entry {rel!r}")
    leaf = parts[-1]
    if (leaf.startswith("test_") and leaf.endswith(".py")) or leaf.endswith("_test.py"):
        raise Refused(f"unit test file refused in payload: {rel!r}")
    if ".staging-" in leaf:
        raise Refused(f"staging file refused in payload: {rel!r}")
    if rel.startswith(_STRIIM_IMAGE_DEPS_PREFIX) and rel not in _STRIIM_IMAGE_ALLOWED_DEPS:
        raise Refused(f"unshipped Striim image deps file refused in payload: {rel!r}")
    if rel.startswith(_STRIIM_IMAGE_FILES_PREFIX) and rel not in _STRIIM_IMAGE_ALLOWED_FILES:
        raise Refused(f"unshipped Striim image files entry refused in payload: {rel!r}")
    low = rel.lower()
    for suf in _PAYLOAD_FORBIDDEN_SUFFIXES:
        if low.endswith(suf):
            raise Refused(f"forbidden artifact extension {suf!r} in payload entry {rel!r}")
    if leaf == "fake-gcp-key.json" or leaf == "machine.env" or "sa-key" in leaf.lower():
        raise Refused(f"forbidden secret/local file in payload: {rel!r}")
    if leaf == ".env":
        if rel != _PAYLOAD_ALLOWED_ENV_FILE:
            raise Refused(f"forbidden .env file in payload: {rel!r}")
        for raw_line in data.decode("utf-8", errors="replace").splitlines():
            line = raw_line.strip()
            if not line or line.startswith("#"):
                continue
            key, sep, _ = line.partition("=")
            if not sep or key.strip() not in _PAYLOAD_ALLOWED_STRIIM_ENV_KEYS:
                raise Refused(
                    f"unexpected key {key.strip()!r} in {_PAYLOAD_ALLOWED_ENV_FILE}; "
                    f"only {sorted(_PAYLOAD_ALLOWED_STRIIM_ENV_KEYS)} are allowed"
                )


def _norm_req(req: str) -> tuple[str, tuple[str, ...], str, tuple[str, ...], str]:
    from packaging.requirements import InvalidRequirement, Requirement

    try:
        parsed = Requirement(req)
    except InvalidRequirement as exc:
        raise Refused(f"invalid requirement {req!r}: {exc}") from exc
    name = re.sub(r"[-_.]+", "-", parsed.name).lower()
    extras = tuple(sorted(re.sub(r"[-_.]+", "-", e).lower() for e in parsed.extras))
    url = (parsed.url or "").strip()
    specs = tuple(sorted(str(s) for s in parsed.specifier))
    marker = str(parsed.marker) if parsed.marker else ""
    return (name, extras, url, specs, marker)


def _expected_requires_dist(root_proj: dict) -> set[tuple[str, tuple[str, ...], str, tuple[str, ...], str]]:
    from packaging.requirements import Requirement

    expected = {_norm_req(d) for d in root_proj.get("dependencies") or []}
    for extra, deps in (root_proj.get("optional-dependencies") or {}).items():
        for dep in deps:
            parsed = Requirement(dep)
            if parsed.marker:
                head = dep.split(";", 1)[0].strip()
                combined = f'{head}; ({parsed.marker}) and extra == "{extra}"'
            else:
                combined = f'{dep}; extra == "{extra}"'
            expected.add(_norm_req(combined))
    return expected


def _render_provenance(version: str, commit: str) -> bytes:
    return (
        '"""Generated release build provenance; do not edit."""\n'
        f'VERSION = "{version}"\n'
        f'GIT_SHA = "{commit}"\n'
        "DIRTY = False\n"
        'BUILT_FROM = "release"\n'
    ).encode("utf-8")


def _export_git_ref(repo: Path, ref: str, dest: Path) -> str:
    """Resolve ``ref`` and unpack a clean ``git archive`` into ``dest``; returns 40-hex commit."""
    commit = git(
        repo,
        "rev-parse",
        "--verify",
        "--quiet",
        f"{ref}^{{commit}}",
        check=False,
        timeout=WHEEL_BUILD_TIMEOUT_S,
    )
    if not commit or not _HEX40_RE.fullmatch(commit):
        raise Refused(f"unsupported ref {ref!r}: does not resolve to a commit in {repo}")
    try:
        proc = subprocess.run(
            ["git", "-C", str(repo), "archive", "--format=tar", commit],
            capture_output=True,
            timeout=WHEEL_BUILD_TIMEOUT_S,
        )
    except (OSError, subprocess.TimeoutExpired) as exc:
        raise Refused(f"git archive {ref!r} failed: {exc}") from exc
    if proc.returncode != 0:
        raise Refused(f"git archive {ref!r} failed: {proc.stderr.decode('utf-8', 'replace').strip()}")
    with tarfile.open(fileobj=io.BytesIO(proc.stdout), mode="r:") as tf:
        for member in tf.getmembers():
            if member.issym() or member.islnk():
                raise Refused(f"ref {ref!r} archive contains a link ({member.name!r}); unsupported")
            if member.isdir():
                continue
            if not member.isreg():
                raise Refused(f"ref {ref!r} archive contains a non-regular entry ({member.name!r})")
            rel = _validate_rel_path(member.name)
            target = dest / rel
            target.parent.mkdir(parents=True, exist_ok=True)
            src = tf.extractfile(member)
            if src is None:
                raise Refused(f"cannot read archived member {rel!r}")
            with src:
                target.write_bytes(src.read())
            mode = 0o755 if (member.mode & 0o111) else 0o644
            os.chmod(target, mode)
    return commit


def _validate_supported_export(export_dir: Path, ref: str) -> tuple[str, dict]:
    """Fail with ``Refused`` if the exported ref lacks launcher support or has mismatched metadata."""
    missing = [rel for rel in _REQUIRED_EXPORT_FILES if not (export_dir / rel).is_file()]
    if missing:
        raise Refused(
            f"ref {ref!r} is not supported for launcher wheel builds: missing "
            + ", ".join(missing[:6])
            + (f" (+{len(missing) - 6} more)" if len(missing) > 6 else "")
        )
    if not any((export_dir / "scripts/live/regression").rglob("test.yaml")):
        raise Refused(f"ref {ref!r} has no live regression fixtures under scripts/live/regression/")
    if not any((export_dir / "scripts/integration/regression").rglob("test.yaml")):
        raise Refused(
            f"ref {ref!r} has no integration regression fixtures under scripts/integration/regression/"
        )

    root_toml = tomllib.loads((export_dir / "pyproject.toml").read_text(encoding="utf-8"))
    launcher_toml = tomllib.loads((export_dir / LAUNCHER_PYPROJECT).read_text(encoding="utf-8"))
    root_proj = root_toml.get("project") or {}
    launcher_proj = launcher_toml.get("project") or {}

    version = read_version((export_dir / "pyproject.toml").read_text(encoding="utf-8"))
    parse(version)
    for rel in (*PYPROJECTS, LAUNCHER_PYPROJECT):
        got = read_version((export_dir / rel).read_text(encoding="utf-8"))
        if got != version:
            raise Refused(f"ref {ref!r}: {rel} version {got!r} != pyproject.toml version {version!r}")
    for rel in RUNTIME_VERSIONS:
        got = read_runtime_version((export_dir / rel).read_text(encoding="utf-8"))
        if got != version:
            raise Refused(f"ref {ref!r}: {rel} __version__ {got!r} != {version!r}")

    for field in ("name", "requires-python", "dependencies", "optional-dependencies"):
        if launcher_proj.get(field) != root_proj.get(field):
            raise Refused(
                f"ref {ref!r}: {LAUNCHER_PYPROJECT} project.{field} differs from pyproject.toml"
            )
    scripts = launcher_proj.get("scripts") or {}
    if scripts != {"striim-test": LAUNCHER_ENTRY_POINT}:
        raise Refused(
            f"ref {ref!r}: {LAUNCHER_PYPROJECT} [project.scripts] must be "
            f"{{'striim-test': {LAUNCHER_ENTRY_POINT!r}}}, got {scripts!r}"
        )

    init_text = (export_dir / "scripts/live/livetest/__init__.py").read_text(encoding="utf-8")
    if "from livetest import _provenance" not in init_text:
        raise Refused(
            f"ref {ref!r}: scripts/live/livetest/__init__.py does not load livetest._provenance"
        )
    _parse_service_keys_ast(
        (export_dir / "scripts/live/livetest/paths.py").read_text(encoding="utf-8"),
        "scripts/live/livetest/paths.py",
    )

    # Restrict launcher/ in the export strictly to pyproject.toml and the shipped launcher modules.
    allowed_launcher = {
        "pyproject.toml",
        *(f"{LAUNCHER_PACKAGE}/{m}" for m in _LAUNCHER_MODULES),
    }
    found_launcher: set[str] = set()
    for p in sorted((export_dir / "launcher").rglob("*")):
        if p.is_symlink():
            raise Refused(f"ref {ref!r}: symlink in launcher/: {p.relative_to(export_dir)}")
        if not p.is_file():
            continue
        rel = _validate_rel_path(p.relative_to(export_dir / "launcher").as_posix())
        if rel not in allowed_launcher:
            raise Refused(f"ref {ref!r}: unexpected file under launcher/: launcher/{rel!r}")
        found_launcher.add(rel)
    missing_launcher = sorted(allowed_launcher - found_launcher)
    if missing_launcher:
        raise Refused(f"ref {ref!r}: missing launcher files: {missing_launcher}")
    return version, root_proj


def _build_payload_data(
    export_dir: Path,
    version: str,
    commit: str,
    dest_data_dir: Path,
) -> tuple[bytes, bytes, bytes]:
    """Create deterministic ``payload.tar.gz``, ``inventory.json``, and ``release.json``."""
    files: dict[str, tuple[bytes, bool]] = {}
    for p in sorted(export_dir.rglob("*")):
        if p.is_symlink():
            raise Refused(f"symlink refused in export tree: {p.relative_to(export_dir)}")
        if not p.is_file():
            continue
        rel = _validate_rel_path(p.relative_to(export_dir).as_posix())
        if not _is_payload_allowed(rel):
            continue
        if rel == _PROVENANCE_REL:
            raise Refused(f"{_PROVENANCE_REL} must be generated at release build time, not committed")
        data = p.read_bytes()
        _check_payload_denylist(rel, data)
        executable = bool(p.stat().st_mode & 0o111)
        files[rel] = (data, executable)

    files[_PROVENANCE_REL] = (_render_provenance(version, commit), False)
    files[_DOWNLOAD_DEPS_REL] = (_DOWNLOAD_DEPS_STUB, True)

    _check_name_collisions(sorted(files), "payload")

    tar_buf = io.BytesIO()
    with gzip.GzipFile(filename="", mode="wb", fileobj=tar_buf, mtime=0) as gz:
        with tarfile.open(fileobj=gz, mode="w", format=tarfile.PAX_FORMAT) as tf:
            for rel in sorted(files):
                data, executable = files[rel]
                info = tarfile.TarInfo(name=rel)
                info.size = len(data)
                info.mode = 0o755 if executable else 0o644
                info.mtime = 0
                info.uid = 0
                info.gid = 0
                info.uname = ""
                info.gname = ""
                info.type = tarfile.REGTYPE
                tf.addfile(info, io.BytesIO(data))
    payload_bytes = tar_buf.getvalue()
    payload_sha = hashlib.sha256(payload_bytes).hexdigest()

    inv_entries = [
        {
            "executable": files[rel][1],
            "path": rel,
            "sha256": hashlib.sha256(files[rel][0]).hexdigest(),
            "type": "file",
        }
        for rel in sorted(files)
    ]
    inventory_bytes = (
        json.dumps(
            {
                "entries": inv_entries,
                "gitSha": commit,
                "schemaVersion": 1,
                "version": version,
            },
            indent=2,
            sort_keys=True,
        )
        + "\n"
    ).encode("utf-8")
    inventory_sha = hashlib.sha256(inventory_bytes).hexdigest()

    release_digest = hashlib.sha256(
        f"{version}\n{commit}\n{payload_sha}\n{inventory_sha}\n".encode("utf-8")
    ).hexdigest()
    release_bytes = (
        json.dumps(
            {
                "builtFrom": "release",
                "gitSha": commit,
                "inventorySha256": inventory_sha,
                "payloadSha256": payload_sha,
                "releaseDigest": release_digest,
                "schemaVersion": 1,
                "version": version,
            },
            indent=2,
            sort_keys=True,
        )
        + "\n"
    ).encode("utf-8")

    dest_data_dir.mkdir(parents=True, exist_ok=True)
    (dest_data_dir / "payload.tar.gz").write_bytes(payload_bytes)
    (dest_data_dir / "inventory.json").write_bytes(inventory_bytes)
    (dest_data_dir / "release.json").write_bytes(release_bytes)
    return payload_bytes, inventory_bytes, release_bytes


def _expected_export_payload_files(export_dir: Path) -> set[str]:
    """Independently compute the expected payload file paths from ``export_dir``."""
    expected: set[str] = {_PROVENANCE_REL}
    for p in sorted(export_dir.rglob("*")):
        if not p.is_file() or p.is_symlink():
            continue
        rel = _validate_rel_path(p.relative_to(export_dir).as_posix())
        if _is_payload_allowed(rel):
            expected.add(rel)
    return expected


def _expected_export_payload_specs(
    export_dir: Path,
    version: str,
    commit: str,
) -> dict[str, tuple[str, bool]]:
    """Independently compute ``{rel: (sha256, executable)}`` from the clean export tree."""
    specs: dict[str, tuple[str, bool]] = {
        _PROVENANCE_REL: (hashlib.sha256(_render_provenance(version, commit)).hexdigest(), False),
        _DOWNLOAD_DEPS_REL: (hashlib.sha256(_DOWNLOAD_DEPS_STUB).hexdigest(), True),
    }
    for p in sorted(export_dir.rglob("*")):
        if not p.is_file() or p.is_symlink():
            continue
        rel = _validate_rel_path(p.relative_to(export_dir).as_posix())
        if _is_payload_allowed(rel) and rel != _DOWNLOAD_DEPS_REL:
            specs[rel] = (
                hashlib.sha256(p.read_bytes()).hexdigest(),
                bool(p.stat().st_mode & 0o111),
            )
    return specs


def _expected_export_launcher_specs(export_dir: Path) -> dict[str, tuple[str, bool]]:
    """Compute ``{module_name: (sha256, executable)}`` for shipped launcher modules in ``export_dir``."""
    pkg_dir = export_dir / "launcher" / LAUNCHER_PACKAGE
    specs: dict[str, tuple[str, bool]] = {}
    for mod in sorted(_LAUNCHER_MODULES):
        path = pkg_dir / mod
        if not path.is_file() or path.is_symlink():
            raise Refused(f"clean export missing launcher module: launcher/{LAUNCHER_PACKAGE}/{mod}")
        specs[mod] = (
            hashlib.sha256(path.read_bytes()).hexdigest(),
            bool(path.stat().st_mode & 0o111),
        )
    return specs


def _validate_bundle_with_launcher_loader(
    payload_bytes: bytes,
    inv_bytes: bytes,
    rel_bytes: bytes,
    export_dir: Path | None,
) -> None:
    """Validate ``_data/`` using the launcher's own ``inventory.load_bundle`` loader."""
    launcher_root = (export_dir / "launcher") if export_dir is not None else (ROOT / "launcher")
    if not (launcher_root / LAUNCHER_PACKAGE / "inventory.py").is_file():
        raise Refused(f"cannot locate launcher inventory loader under {launcher_root}")
    added = str(launcher_root) not in sys.path
    if added:
        sys.path.insert(0, str(launcher_root))
    try:
        from striim_test_launcher import errors as launcher_errors
        from striim_test_launcher import inventory as launcher_inventory

        with tempfile.TemporaryDirectory(prefix="striim-wheel-bundle-check-") as tmp:
            data_dir = Path(tmp)
            (data_dir / "payload.tar.gz").write_bytes(payload_bytes)
            (data_dir / "inventory.json").write_bytes(inv_bytes)
            (data_dir / "release.json").write_bytes(rel_bytes)
            try:
                launcher_inventory.load_bundle(data_dir)
            except launcher_errors.LauncherError as exc:
                raise Refused(f"launcher load_bundle rejected wheel _data/: {exc.message}") from exc
    finally:
        if added:
            try:
                sys.path.remove(str(launcher_root))
            except ValueError:
                pass


def validate_wheel(
    wheel_path: Path,
    *,
    expected_version: str | None = None,
    expected_commit: str | None = None,
    root_project: dict | None = None,
    expected_payload_files: set[str] | None = None,
    export_dir: Path | None = None,
) -> dict:
    """Validate a built launcher wheel and its nested payload against strict allowlists.

    Raises ``Refused`` on any violation. Returns parsed ``release.json`` on success.
    """
    wheel_path = Path(wheel_path)
    if not wheel_path.is_file() or wheel_path.suffix != ".whl":
        raise Refused(f"not a wheel file: {wheel_path}")

    with zipfile.ZipFile(wheel_path, "r") as zf:
        names = zf.namelist()
        _check_name_collisions(names, f"wheel {wheel_path.name}")
        for name in names:
            if "__pycache__" in name.split("/") or name.endswith((".pyc", ".pyo")):
                raise Refused(f"wheel {wheel_path.name} contains bytecode: {name!r}")

        dist_infos = sorted({n.split("/")[0] for n in names if n.split("/")[0].endswith(".dist-info")})
        if len(dist_infos) != 1:
            raise Refused(f"wheel {wheel_path.name} must have exactly one .dist-info dir, got {dist_infos}")
        dist_info = dist_infos[0]

        top_levels = sorted({n.split("/")[0] for n in names if n.split("/")[0] != dist_info})
        if top_levels != [LAUNCHER_PACKAGE]:
            raise Refused(
                f"wheel {wheel_path.name} must contain only top-level package {LAUNCHER_PACKAGE!r}, "
                f"got {top_levels!r}"
            )

        allowed_dist_info = {
            f"{dist_info}/METADATA",
            f"{dist_info}/WHEEL",
            f"{dist_info}/RECORD",
            f"{dist_info}/entry_points.txt",
            f"{dist_info}/top_level.txt",
            f"{dist_info}/LICENSE",
            f"{dist_info}/licenses/LICENSE",
        }
        allowed_data = {
            f"{LAUNCHER_PACKAGE}/_data/payload.tar.gz",
            f"{LAUNCHER_PACKAGE}/_data/inventory.json",
            f"{LAUNCHER_PACKAGE}/_data/release.json",
        }
        found_launcher_modules: set[str] = set()
        for name in names:
            if name.startswith(dist_info + "/"):
                if name not in allowed_dist_info:
                    raise Refused(f"unexpected .dist-info entry in wheel: {name!r}")
            elif name.startswith(f"{LAUNCHER_PACKAGE}/_data/"):
                if name not in allowed_data:
                    raise Refused(f"unexpected _data entry in wheel: {name!r}")
            elif name.startswith(f"{LAUNCHER_PACKAGE}/"):
                rest = name[len(LAUNCHER_PACKAGE) + 1 :]
                if rest not in _LAUNCHER_MODULES:
                    raise Refused(f"unexpected entry in launcher package: {name!r}")
                found_launcher_modules.add(rest)
            else:
                raise Refused(f"unexpected wheel entry: {name!r}")

        missing_mods = sorted(_LAUNCHER_MODULES - found_launcher_modules)
        if missing_mods:
            raise Refused(
                f"wheel {wheel_path.name} is missing required launcher module(s): "
                + ", ".join(f"{LAUNCHER_PACKAGE}/{m}" for m in missing_mods)
            )

        for req_entry in (
            f"{dist_info}/METADATA",
            f"{dist_info}/WHEEL",
            f"{dist_info}/RECORD",
            f"{dist_info}/entry_points.txt",
            f"{dist_info}/top_level.txt",
            *sorted(allowed_data),
        ):
            if req_entry not in names:
                raise Refused(f"wheel {wheel_path.name} is missing required entry {req_entry!r}")

        top_txt = [ln.strip() for ln in zf.read(f"{dist_info}/top_level.txt").decode("utf-8").splitlines() if ln.strip()]
        if top_txt != [LAUNCHER_PACKAGE]:
            raise Refused(f"wheel top_level.txt must be [{LAUNCHER_PACKAGE!r}], got {top_txt!r}")

        ep_text = zf.read(f"{dist_info}/entry_points.txt").decode("utf-8")
        cp = configparser.ConfigParser(interpolation=None)
        cp.optionxform = str
        try:
            cp.read_string(ep_text)
        except configparser.Error as exc:
            raise Refused(f"malformed wheel entry_points.txt: {exc}") from exc
        if cp.sections() != ["console_scripts"]:
            raise Refused(
                f"wheel entry_points.txt must declare only [console_scripts], got {cp.sections()!r}"
            )
        got_scripts = dict(cp.items("console_scripts"))
        want_scripts = {"striim-test": LAUNCHER_ENTRY_POINT}
        if got_scripts != want_scripts:
            raise Refused(
                f"wheel entry_points.txt [console_scripts] mismatch: got {got_scripts!r}, "
                f"expected {want_scripts!r}"
            )

        meta = email.parser.Parser().parsestr(zf.read(f"{dist_info}/METADATA").decode("utf-8"))
        version = (meta.get("Version") or "").strip()
        if expected_version is not None and version != expected_version:
            raise Refused(f"wheel METADATA Version {version!r} != expected {expected_version!r}")
        if root_project is not None:
            if (meta.get("Name") or "").strip() != root_project["name"]:
                raise Refused(f"wheel METADATA Name {meta.get('Name')!r} != {root_project['name']!r}")
            if (meta.get("Requires-Python") or "").strip() != root_project["requires-python"]:
                raise Refused(
                    f"wheel METADATA Requires-Python {meta.get('Requires-Python')!r} != "
                    f"{root_project['requires-python']!r}"
                )
            got_extras = {v.strip() for v in (meta.get_all("Provides-Extra") or [])}
            want_extras = set((root_project.get("optional-dependencies") or {}).keys())
            if got_extras != want_extras:
                raise Refused(f"wheel METADATA Provides-Extra {sorted(got_extras)} != {sorted(want_extras)}")
            got_reqs = {_norm_req(v) for v in (meta.get_all("Requires-Dist") or [])}
            want_reqs = _expected_requires_dist(root_project)
            if got_reqs != want_reqs:
                raise Refused(
                    f"wheel METADATA Requires-Dist mismatch: extra={sorted(got_reqs - want_reqs)}, "
                    f"missing={sorted(want_reqs - got_reqs)}"
                )

        # Verify RECORD hashes for every member except RECORD itself.
        record_rel = f"{dist_info}/RECORD"
        recorded: dict[str, tuple[str, str]] = {}
        for line in zf.read(record_rel).decode("utf-8").splitlines():
            if not line.strip():
                continue
            parts = line.split(",")
            if len(parts) != 3:
                raise Refused(f"malformed RECORD line: {line!r}")
            recorded[parts[0]] = (parts[1], parts[2])
        if set(recorded) != set(names):
            raise Refused("wheel RECORD entries do not match archive entries")
        for name in names:
            if name == record_rel:
                continue
            raw = zf.read(name)
            digest_b64 = base64.urlsafe_b64encode(hashlib.sha256(raw).digest()).rstrip(b"=").decode("ascii")
            want_hash, want_size = recorded[name]
            if want_hash != f"sha256={digest_b64}" or want_size != str(len(raw)):
                raise Refused(f"wheel RECORD mismatch for {name!r}")

        # Compare staged launcher module bytes and executable bits against the clean export.
        if export_dir is not None:
            want_launcher = _expected_export_launcher_specs(export_dir)
            for mod, (want_sha, want_exe) in want_launcher.items():
                member_name = f"{LAUNCHER_PACKAGE}/{mod}"
                got_sha = hashlib.sha256(zf.read(member_name)).hexdigest()
                if got_sha != want_sha:
                    raise Refused(
                        f"wheel launcher module {member_name!r} bytes differ from clean export"
                    )
                got_mode = (zf.getinfo(member_name).external_attr >> 16) & 0o777
                if bool(got_mode & 0o111) != want_exe:
                    raise Refused(
                        f"wheel launcher module {member_name!r} executable bit differs from clean export"
                    )

        # Validate release.json, inventory.json, and nested payload.tar.gz.
        rel_bytes = zf.read(f"{LAUNCHER_PACKAGE}/_data/release.json")
        inv_bytes = zf.read(f"{LAUNCHER_PACKAGE}/_data/inventory.json")
        payload_bytes = zf.read(f"{LAUNCHER_PACKAGE}/_data/payload.tar.gz")

    rel_doc = json.loads(rel_bytes.decode("utf-8"))
    inv_doc = json.loads(inv_bytes.decode("utf-8"))
    if rel_doc.get("schemaVersion") != 1 or rel_doc.get("builtFrom") != "release":
        raise Refused("invalid release.json schema or builtFrom in wheel")
    if rel_doc.get("version") != version:
        raise Refused(f"release.json version {rel_doc.get('version')!r} != wheel version {version!r}")
    commit = rel_doc.get("gitSha") or ""
    if not _HEX40_RE.fullmatch(commit):
        raise Refused(f"invalid gitSha in release.json: {commit!r}")
    if expected_commit is not None and commit != expected_commit:
        raise Refused(f"release.json gitSha {commit!r} != expected {expected_commit!r}")
    if inv_doc.get("schemaVersion") != 1:
        raise Refused(f"invalid inventory.json schemaVersion in wheel: {inv_doc.get('schemaVersion')!r}")
    if inv_doc.get("version") != version:
        raise Refused(f"inventory.json version {inv_doc.get('version')!r} != wheel version {version!r}")
    if inv_doc.get("gitSha") != commit:
        raise Refused(f"inventory.json gitSha {inv_doc.get('gitSha')!r} != release gitSha {commit!r}")
    payload_sha = hashlib.sha256(payload_bytes).hexdigest()
    inv_sha = hashlib.sha256(inv_bytes).hexdigest()
    if rel_doc.get("payloadSha256") != payload_sha or rel_doc.get("inventorySha256") != inv_sha:
        raise Refused("release.json digests do not match payload.tar.gz / inventory.json")
    want_rel_digest = hashlib.sha256(
        f"{version}\n{commit}\n{payload_sha}\n{inv_sha}\n".encode("utf-8")
    ).hexdigest()
    if rel_doc.get("releaseDigest") != want_rel_digest:
        raise Refused("release.json releaseDigest mismatch")
    _validate_bundle_with_launcher_loader(payload_bytes, inv_bytes, rel_bytes, export_dir)

    inv_entries = inv_doc.get("entries")
    if not isinstance(inv_entries, list) or not inv_entries:
        raise Refused("inventory.json has no entries")
    inv_map: dict[str, dict] = {}
    for entry in inv_entries:
        path = _validate_rel_path(entry.get("path"))
        if path in inv_map:
            raise Refused(f"duplicate inventory entry: {path!r}")
        if entry.get("type") != "file" or not isinstance(entry.get("executable"), bool):
            raise Refused(f"invalid inventory entry: {entry!r}")
        if not _HEX64_RE.fullmatch(entry.get("sha256") or ""):
            raise Refused(f"invalid sha256 in inventory for {path!r}")
        inv_map[path] = entry
    _check_name_collisions(inv_map.keys(), "inventory.json")

    seen_payload: dict[str, bytes] = {}
    with tarfile.open(fileobj=io.BytesIO(payload_bytes), mode="r:gz") as tf:
        for member in tf.getmembers():
            if member.issym() or member.islnk() or not member.isreg():
                raise Refused(f"non-regular or link entry in nested payload: {member.name!r}")
            rel = _validate_rel_path(member.name)
            if rel in seen_payload:
                raise Refused(f"duplicate nested payload entry: {rel!r}")
            if rel != _PROVENANCE_REL and not _is_payload_allowed(rel):
                raise Refused(f"nested payload entry outside allowlist: {rel!r}")
            src = tf.extractfile(member)
            data = src.read() if src is not None else b""
            _check_payload_denylist(rel, data)
            inv = inv_map.get(rel)
            if inv is None:
                raise Refused(f"nested payload entry missing from inventory: {rel!r}")
            if bool(member.mode & 0o111) != inv["executable"]:
                raise Refused(f"nested payload executable bit mismatch for {rel!r}")
            if hashlib.sha256(data).hexdigest() != inv["sha256"]:
                raise Refused(f"nested payload SHA-256 mismatch for {rel!r}")
            seen_payload[rel] = data

    _check_name_collisions(seen_payload.keys(), "nested payload")

    if set(seen_payload) != set(inv_map):
        raise Refused("nested payload files do not match inventory.json entries")
    if expected_payload_files is not None and set(seen_payload) != expected_payload_files:
        extra = sorted(set(seen_payload) - expected_payload_files)
        missing = sorted(expected_payload_files - set(seen_payload))
        raise Refused(
            f"nested payload membership differs from export: extra={extra[:5]}, missing={missing[:5]}"
        )
    if export_dir is not None:
        want_specs = _expected_export_payload_specs(export_dir, version, commit)
        if set(seen_payload) != set(want_specs):
            extra = sorted(set(seen_payload) - set(want_specs))
            missing = sorted(set(want_specs) - set(seen_payload))
            raise Refused(
                f"nested payload membership differs from export: extra={extra[:5]}, missing={missing[:5]}"
            )
        for rel, (want_sha, want_exe) in want_specs.items():
            got_sha = hashlib.sha256(seen_payload[rel]).hexdigest()
            if got_sha != want_sha:
                raise Refused(f"nested payload bytes for {rel!r} differ from clean export")
            if inv_map[rel]["executable"] != want_exe:
                raise Refused(f"nested payload mode for {rel!r} differs from clean export")

    # Verify required framework entry points, markers, provenance stamp, SERVICE_KEYS, and fixtures.
    for required in _REQUIRED_PAYLOAD_FILES:
        if required not in seen_payload:
            raise Refused(f"nested payload missing required file: {required!r}")
    if not any(p.startswith("scripts/live/regression/") and p.endswith("/test.yaml") for p in seen_payload):
        raise Refused("nested payload missing live regression fixtures")
    if not any(p.startswith("scripts/integration/regression/") and p.endswith("/test.yaml") for p in seen_payload):
        raise Refused("nested payload missing integration regression fixtures")

    _parse_service_keys_ast(
        seen_payload["scripts/live/livetest/paths.py"].decode("utf-8"),
        "payload:scripts/live/livetest/paths.py",
    )
    _validate_provenance_source(
        seen_payload[_PROVENANCE_REL].decode("utf-8"),
        expected_version=version,
        expected_commit=commit,
    )
    if seen_payload.get(_DOWNLOAD_DEPS_REL) != _DOWNLOAD_DEPS_STUB:
        raise Refused(f"{_DOWNLOAD_DEPS_REL} in nested payload must be the release exit-2 stub")
    if not inv_map[_DOWNLOAD_DEPS_REL]["executable"]:
        raise Refused(f"{_DOWNLOAD_DEPS_REL} in nested payload must be executable")
    return rel_doc


def _validate_provenance_source(source: str, *, expected_version: str, expected_commit: str) -> None:
    try:
        tree = ast.parse(source, filename=_PROVENANCE_REL)
    except SyntaxError as exc:
        raise Refused(f"{_PROVENANCE_REL} syntax error: {exc}") from exc
    values: dict[str, object] = {}
    for node in tree.body:
        if isinstance(node, ast.Assign) and len(node.targets) == 1 and isinstance(node.targets[0], ast.Name):
            if isinstance(node.value, ast.Constant):
                values[node.targets[0].id] = node.value.value
    want = {
        "VERSION": expected_version,
        "GIT_SHA": expected_commit,
        "DIRTY": False,
        "BUILT_FROM": "release",
    }
    if values != want:
        raise Refused(f"{_PROVENANCE_REL} stamp mismatch: got {values!r}, expected {want!r}")


def build_wheel(
    repo: Path,
    *,
    ref: str = "HEAD",
    out_dir: Path | None = None,
    python: str = sys.executable,
) -> Path:
    """Build and validate the launcher wheel from a clean ``git archive`` export of ``ref``.

    Refuses unsupported refs before creating ``out_dir`` or writing any artifact.
    Produces a wheel only (never an sdist).
    """
    repo = Path(repo).resolve()
    target_dir = (repo / "dist") if out_dir is None else Path(out_dir).resolve()

    with tempfile.TemporaryDirectory(prefix="striim-wheel-build-") as tmp:
        tmp_path = Path(tmp)
        export_dir = tmp_path / "export"
        export_dir.mkdir()
        commit = _export_git_ref(repo, ref, export_dir)
        version, root_proj = _validate_supported_export(export_dir, ref)

        staging = tmp_path / "launcher-staging"
        shutil.copytree(export_dir / "launcher", staging)
        shutil.copy2(export_dir / "LICENSE", staging / "LICENSE")
        _build_payload_data(export_dir, version, commit, staging / LAUNCHER_PACKAGE / "_data")

        wheel_tmp = tmp_path / "wheel-out"
        wheel_tmp.mkdir()
        build_script = (
            "import sys; from setuptools import build_meta; "
            "print(build_meta.build_wheel(sys.argv[1]))"
        )
        env = dict(os.environ)
        env["PYTHONDONTWRITEBYTECODE"] = "1"
        try:
            proc = subprocess.run(
                [python, "-c", build_script, str(wheel_tmp)],
                cwd=str(staging),
                env=env,
                capture_output=True,
                text=True,
                timeout=WHEEL_BUILD_TIMEOUT_S,
            )
        except (OSError, subprocess.TimeoutExpired) as exc:
            raise Refused(f"wheel build failed: {exc}") from exc
        if proc.returncode != 0:
            detail = (proc.stderr or proc.stdout or "").strip()[-2000:]
            raise Refused(f"wheel build failed (exit {proc.returncode}): {detail}")

        built = sorted(wheel_tmp.iterdir())
        wheels = [p for p in built if p.suffix == ".whl"]
        non_wheels = [p for p in built if p.suffix != ".whl"]
        if non_wheels or len(wheels) != 1:
            raise Refused(
                f"wheel build must produce exactly one .whl (no sdist); got {[p.name for p in built]}"
            )
        built_wheel = wheels[0]
        validate_wheel(
            built_wheel,
            expected_version=version,
            expected_commit=commit,
            root_project=root_proj,
            expected_payload_files=_expected_export_payload_files(export_dir),
            export_dir=export_dir,
        )

        target_dir.mkdir(parents=True, exist_ok=True)
        final_wheel = target_dir / built_wheel.name
        tmp_dest = target_dir / f".{built_wheel.name}.tmp-{os.getpid()}"
        shutil.copy2(built_wheel, tmp_dest)
        os.replace(tmp_dest, final_wheel)
        return final_wheel


def main(argv=None):
    p = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    p.add_argument("version", nargs="?", help="the release version, X.Y.Z")
    p.add_argument("--bump", choices=("patch", "minor", "major"), help="next version from pyproject.toml")
    p.add_argument("--apply", action="store_true", help="change files, commit and tag locally; push nothing")
    p.add_argument("--push", action="store_true", help="--apply, then push main + the tag and create the GitHub release")
    p.add_argument("--bootstrap-pin", action="store_true",
                   help="before the first release: pin the consumer template to the current commit")
    p.add_argument("--build-wheel", action="store_true",
                   help="build and validate the launcher wheel from a clean git archive export")
    p.add_argument("--ref", default="HEAD",
                   help="git ref to export for --build-wheel (default: HEAD)")
    p.add_argument("--out-dir", type=Path, default=None,
                   help="output directory for --build-wheel (default: <repo>/dist)")
    p.add_argument("--skip-tests", action="store_true", help="do not run the hermetic suites")
    p.add_argument("--python", default=sys.executable, help="interpreter for the suites (default: this one)")
    p.add_argument("--notes-file", type=Path, help="hand-written notes (Markdown) instead of generated ones")
    p.add_argument("--deny-patterns", default=os.environ.get("RELEASE_DENY_PATTERNS") or None,
                   help="`<kind> <regex>` lines the notes must not match (default: $RELEASE_DENY_PATTERNS)")
    p.add_argument("--remote", default="origin")
    p.add_argument("--no-fetch", action="store_true", help="compare with the last fetched origin/main")
    p.add_argument("--repo", type=Path, default=ROOT, help=argparse.SUPPRESS)
    args = p.parse_args(argv)
    if args.build_wheel:
        if args.version or args.bump or args.bootstrap_pin:
            p.error("--build-wheel cannot be combined with a version, --bump, or --bootstrap-pin")
        try:
            wheel = build_wheel(args.repo, ref=args.ref, out_dir=args.out_dir, python=args.python)
        except Refused as e:
            print(f"release: refused: {e}", file=sys.stderr)
            return 2
        print(f"Built and validated launcher wheel: {wheel}")
        return 0
    if args.bootstrap_pin:
        if args.version or args.bump:
            p.error("--bootstrap-pin takes no version")
    elif bool(args.version) == bool(args.bump):
        p.error("give a version or --bump, not both")
    repo, dry = args.repo.resolve(), not (args.apply or args.push)
    gh = os.environ.get("RELEASE_GH") or "gh"
    try:
        preflight(repo, args.remote, fetch=not args.no_fetch, notes_file=args.notes_file)
        if args.bootstrap_pin:
            return bootstrap_pin(repo, args, dry)
        version, tag, prev, current, entry = plan(repo, args)
    except Refused as e:
        print(f"release: refused: {e}", file=sys.stderr)
        return 2
    if dry:
        print("DRY RUN: nothing is changed. --apply commits and tags locally; --push also publishes.")
    print(f"release {tag} (previous: {prev or 'none'}; main = {git(repo, 'rev-parse', '--short', 'HEAD')})")

    if args.skip_tests:
        print("WARNING: --skip-tests: the hermetic suites were NOT run for this release.", file=sys.stderr)
    else:
        try:
            run_suites(repo, args.python, dry)
        except SystemExit as e:
            print(f"release: {e}", file=sys.stderr)
            return 1

    pins = consumer_pins(repo)
    for relative in pins:
        pin = repo / relative
        step(f"{relative}: pin {pin.read_text().strip() if pin.exists() else '(none)'} -> {tag}")
        if not dry:
            pin.write_text(tag + "\n")
    for rel, old in current.items():
        step(f"{rel}: version {old} -> {version}")
        if not dry:
            path = repo / rel
            setter = set_version if rel in PYPROJECTS else set_runtime_version
            path.write_text(setter(path.read_text(), version))
    launcher_pp = repo / LAUNCHER_PYPROJECT
    if launcher_pp.is_file():
        old_launcher = read_version(launcher_pp.read_text())
        step(f"{LAUNCHER_PYPROJECT}: version {old_launcher} -> {version}")
        if not dry:
            launcher_pp.write_text(set_version(launcher_pp.read_text(), version))
    notes = repo / NOTES
    step(f"{NOTES}: add this entry\n{entry}")
    if not dry:
        notes.write_text(add_entry(notes.read_text() if notes.exists() else None, entry))
    upgrading = repo / UPGRADING
    promoted = promote_unreleased(upgrading.read_text(encoding="utf-8"), f"## {tag}") if upgrading.exists() else None
    if promoted is not None:
        step(f"{UPGRADING}: {UNRELEASED!r} -> '## {tag}', and a new empty {UNRELEASED!r}")
        if not dry:
            upgrading.write_text(promoted, encoding="utf-8")

    body = entry.split("\n", 2)[2]                       # the entry without its heading
    extra_files = ([LAUNCHER_PYPROJECT] if launcher_pp.is_file() else []) + (
        [UPGRADING] if promoted is not None else []
    )
    commands = [(["git", "add", *current, *pins, NOTES, *extra_files], None),
                (["git", "commit", "-q", "-m", f"Release {tag}"], None),
                (["git", "tag", "-a", tag, "--cleanup=verbatim", "-m", body], "<the entry above, without its heading>")]
    for cmd, shown in commands:
        step(shlex.join(cmd[:-1]) + " " + shown if shown else shlex.join(cmd))
        if not dry:
            git(repo, *cmd[1:])

    # The notes are the tag's message, so these two work as printed, now or later.
    push = ["git", "push", "--atomic", args.remote, "main", tag]
    gh_cmd = [gh, "release", "create", tag, "--verify-tag", "--title", tag, "--notes-from-tag"]
    for cmd in (push, gh_cmd):
        step(shlex.join(cmd))
        if args.push and subprocess.run(cmd, cwd=repo).returncode:
            print(f"release: {cmd[0]} failed; the commit and tag {tag} are local. Fix it, then run the "
                  "remaining printed steps from the checkout", file=sys.stderr)
            return 1
    if not args.push:
        print(f"Not pushed. Review with `git show {tag}`; publish with the two steps above, from this checkout."
              if args.apply else "DRY RUN complete.")
    return 0


if __name__ == "__main__":
    sys.exit(main())
