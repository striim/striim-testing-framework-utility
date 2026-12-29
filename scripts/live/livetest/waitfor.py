"""`wait_for:` -- hold a seed, a `run_script` step or a `recover.while_down` restart until stated table
counts all hold in one poll (docs/TEST-YAML.md, "`wait_for:`"). manifest.py calls ``normalize``; plugin.py
owns the admins and calls ``wait``."""
from __future__ import annotations

import time

from livetest.assertions import NotYetReadable

_KEYS = {"counts", "timeout", "poll"}
_COUNT_KEYS = {"db", "table", "where", "rows", "min_rows"}
_NO_TABLES = ("kafka", "gcs", "bigtable", "bigquery")


class WaitError(Exception):
    pass


def normalize(raw, label: str, path) -> dict:
    """``{"counts": [...], "timeout": seconds or None (the case's), "poll": seconds}``."""
    from livetest.manifest import ManifestError, _parse_positive_duration

    def refuse(message):
        raise ManifestError(f"{path}: {label} 'wait_for' {message}")
    if not isinstance(raw, dict):
        refuse(f"must be a mapping with 'counts', got {raw!r}")
    unknown = sorted(str(k) for k in raw if k not in _KEYS)
    if unknown:
        refuse(f"has unknown key(s) {unknown} -- allowed: {sorted(_KEYS)}")
    counts = raw.get("counts")
    if not isinstance(counts, list) or not counts:
        refuse(f"needs 'counts', a non-empty list, got {counts!r}")
    out = []
    for i, c in enumerate(counts):
        if not isinstance(c, dict):
            refuse(f"counts[{i}] must be a mapping, got {c!r}")
        unknown = sorted(str(k) for k in c if k not in _COUNT_KEYS)
        if unknown:
            refuse(f"counts[{i}] has unknown key(s) {unknown} -- allowed: {sorted(_COUNT_KEYS)}")
        for key in ("db", "table"):
            if not isinstance(c.get(key), str) or not c[key].strip():
                refuse(f"counts[{i}] needs a non-empty '{key}'")
        if c["db"].startswith(_NO_TABLES):
            refuse(f"counts[{i}] db {c['db']!r} has no SQL tables to count")
        if ("rows" in c) == ("min_rows" in c):
            refuse(f"counts[{i}] needs exactly one of 'rows' and 'min_rows'")
        for key, least in (("rows", 0), ("min_rows", 1)):
            if key in c and (isinstance(c[key], bool) or not isinstance(c[key], int) or c[key] < least):
                refuse(f"counts[{i}] '{key}' must be an integer >= {least}, got {c[key]!r}")
        if "where" in c and (not isinstance(c["where"], str) or not c["where"].strip() or ";" in c["where"]):
            refuse(f"counts[{i}] 'where' must be one SQL condition without ';', got {c['where']!r}")
        out.append(dict(c))
    return {"counts": out,
            "timeout": _parse_positive_duration(raw["timeout"], "wait_for.timeout", path) if "timeout" in raw else None,
            "poll": _parse_positive_duration(raw.get("poll", 1), "wait_for.poll", path)}


def _reader(admins: dict, spec: dict, tokens: dict):
    from livetest.substitute import render
    entry = admins.get(spec["db"])
    if entry is None:
        raise WaitError(f"db {spec['db']!r} is not a route of a required service")
    admin = entry["admin"]
    # A dirty count (SQL Server, Teradata) could release the seed on rows that then roll back.
    count = getattr(admin, "count_rows_committed", None) or getattr(admin, "count_rows", None)
    if count is None:
        raise WaitError(f"db {spec['db']!r} cannot count table rows")
    args = [render(spec["table"], tokens)]
    if "where" in spec:
        args.append(render(spec["where"], tokens))
    return lambda: int(count(*args))


def _holds(spec: dict, seen) -> bool:
    return seen is not None and (seen == spec["rows"] if "rows" in spec else seen >= spec["min_rows"])


def _shown(spec: dict, seen, tokens: dict) -> str:
    from livetest.substitute import render
    where = f" where {render(spec['where'], tokens)}" if "where" in spec else ""
    want = f"{spec['rows']}" if "rows" in spec else f"at least {spec['min_rows']}"
    return (f"{spec['db']} {render(spec['table'], tokens)}{where}: "
            f"{'not read' if seen is None else seen} (wanted {want})")


def wait(spec: dict, *, what: str, admins: dict, tokens: dict, default_timeout: float, record,
         status_probe=None, progress=None, now=time.monotonic, sleep=time.sleep) -> None:
    """Poll until every count holds in one poll that ends before the deadline, else raise WaitError with
    the counts of the last poll. The counts are read one after another, not in one snapshot."""
    from livetest.lifecycle import ProbeHung, bounded
    from livetest.progress import _timed_out
    from livetest.resultschema import build_assertion_result
    from livetest.striim import redact
    from livetest.substitute import render
    timeout = float(default_timeout if spec["timeout"] is None else spec["timeout"])
    started = now()
    deadline = started + timeout
    counts = spec["counts"]
    seen, polls, error = [None] * len(counts), 0, None      # seen: the last poll that read every table

    def save(ok, detail):
        record(build_assertion_result(
            type="wait_for", status="passed" if ok else "failed", target=what, db=None,
            spec={**spec, "timeout": timeout}, detail=detail,
            expected={"kind": "rows", "rows": counts},
            actual={"kind": "rows", "rows": [{"db": c["db"], "table": c["table"], "rows": n}
                                             for c, n in zip(counts, seen)]}))

    try:
        readers = [_reader(admins, c, tokens) for c in counts]
        while True:
            if status_probe is not None:
                status_probe()
            found, error = [None] * len(counts), None
            for i, read in enumerate(readers):
                left = deadline - now()
                if left <= 0:
                    break
                try:
                    found[i] = bounded(read, left)
                except (NotYetReadable, ProbeHung) as e:
                    error = e
                except Exception as e:      # noqa: BLE001 - only a time-out is worth another poll
                    if not _timed_out(e):
                        raise WaitError(f"cannot count {counts[i]['db']} {render(counts[i]['table'], tokens)}: {e}") from e
                    error = e
            polls += 1
            if None not in found or all(n is None for n in seen):
                seen = found
            if now() <= deadline and all(_holds(c, n) for c, n in zip(counts, found)):
                save(True, f"held after {now() - started:.1f}s ({polls} poll(s))")
                return
            if now() >= deadline:
                raise WaitError(
                    f"the counts did not hold within {timeout:g}s; last "
                    + ("complete poll: " if None not in seen else "poll: ")
                    + "; ".join(_shown(c, n, tokens) for c, n in zip(counts, seen))
                    + (f"; last read error: {error}" if error is not None else ""))
            if progress is not None:
                progress(now() - started, timeout)
            sleep(max(0.0, min(spec["poll"], deadline - now())))
    except Exception as e:
        detail = redact(f"wait_for before {what}: {e}")
        save(False, detail)
        raise WaitError(detail) from e
