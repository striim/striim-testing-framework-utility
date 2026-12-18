"""Container CPU and memory, and Striim JVM heap and GC, per live case (``SLT_RESOURCE_SAMPLING=1``).

Off by default: with the switch unset nothing here runs and the sidecar is unchanged. On, one sampler
runs for the session (the stack stays up between cases, so its streams and counters span them) and each
case's record in the ``.slt.json`` sidecar gains a ``resources`` block: its windows (``deploy``, ``run``,
``work``, ``case``), each summarised from the samples taken inside it. Sampling never fails a case: an
error is recorded in the block.

Sources:

- ``docker stats --format '{{json .}}'``, one long-running CLI child for every running container. The CLI
  repaints every 0.5 s from the daemon's 1 s stream, so a repeated row is a repaint and is dropped; a
  container's first row primes the CLI's CPU delta and is dropped too. ``CPUPerc`` is percent of one core;
  ``MemUsage`` is usage less inactive file cache, as the CLI shows it (three significant figures).
  Containers named ``<prefix->slt-*`` are the stack under test; every other container is summed into
  ``foreign_cpu_percent``.
- The Striim JVMs' Prometheus JMX exporters (server, node, agent), every 5 s, plus one scrape requested
  at each window start. The scrape runs on the sampler's thread; the harness never waits for it.

Window rules (framework-metrics design, adapted from PERF_SPEC §7): only samples inside the window count;
fewer than ``MIN_SAMPLES`` reports ``insufficient_samples`` with the count; JVM counters are the delta
between the first and last in-window samples, and a counter that goes down (a restart) starts a new series.

Refused under parallel runs (cases overlap on the same containers) and with ``SLT_SERVICES_HOST`` set (the
daemon and the exporters are on another host).
"""
from __future__ import annotations

import json
import re
import subprocess
import threading
import time
import urllib.request
from urllib.parse import urlparse

from livetest import dockercmd, paths, stack

SWITCH = "SLT_RESOURCE_SAMPLING"
JMX_INTERVAL_S = 5.0
MIN_SAMPLES = 3
_MAX_ERRORS = 20

# The Striim JVMs: (role, container base name, exporter host-port variable, compose default).
JVMS = (("server", "slt-striim", "SLT_STRIIM_JMX_HOST_PORT", "7071"),
        ("node", "slt-node", "SLT_STRIIM_NODE_JMX_HOST_PORT", "7075"),
        ("agent", "slt-agent", "SLT_STRIIM_AGENT_JMX_HOST_PORT", "7076"))

_ESCAPE = re.compile(r"\x1b\[[0-9;?]*[A-Za-z]")
_HOME = "\x1b[H"
_UNITS = {"B": 1, "KIB": 1 << 10, "MIB": 1 << 20, "GIB": 1 << 30, "TIB": 1 << 40, "PIB": 1 << 50,
          "KB": 10 ** 3, "MB": 10 ** 6, "GB": 10 ** 9, "TB": 10 ** 12, "PB": 10 ** 15}
_SIZE = re.compile(r"\s*([0-9.]+)\s*([A-Za-z]*)\s*\Z")
_WANTED = ("process_cpu_seconds_total", "process_resident_memory_bytes", "jvm_memory_bytes_used",
           "jvm_memory_bytes_committed", "jvm_gc_collection_seconds_sum", "jvm_gc_collection_seconds_count",
           "jvm_threads_current")


# --- the switch ----------------------------------------------------------------------------------

def enabled(env) -> bool:
    return paths.flag(SWITCH, env)


def refusal(env, *, numprocesses=None, dist=None) -> str | None:
    """Why ``SLT_RESOURCE_SAMPLING=1`` cannot run here, or None (also None when it is off)."""
    if not enabled(env):
        return None
    if paths.flag("SLT_PARALLEL", env) or env.get("PYTEST_XDIST_WORKER") or numprocesses \
            or (dist and dist != "no"):
        return (f"{SWITCH}=1 is refused in a parallel run (SLT_PARALLEL=1, --parallel or pytest-xdist): "
                f"cases overlap on the same containers, so a window would not be one case's load. "
                f"Run serially, or unset {SWITCH}.")
    if (env.get("SLT_SERVICES_HOST") or "").strip():
        return (f"{SWITCH}=1 is refused with SLT_SERVICES_HOST set: the Docker daemon and the JMX "
                f"exporters are on another host. Run on the stack's host, or unset {SWITCH}.")
    return None


# --- parsing -------------------------------------------------------------------------------------

def parse_size(text) -> float | None:
    """``"697.2MiB"`` -> bytes; None for anything else (``"--"``, empty)."""
    m = _SIZE.match(text or "")
    if not m:
        return None
    mult = _UNITS.get(m.group(2).upper() or "B")
    try:
        return float(m.group(1)) * mult if mult else None
    except ValueError:
        return None


def parse_percent(text) -> float | None:
    try:
        return float((text or "").strip().rstrip("%"))
    except ValueError:
        return None


def parse_stats_row(row: dict) -> dict:
    """One ``docker stats`` JSON row -> {name, id, cpu, mem, key}; cpu and mem are None when unknown."""
    mem = (row.get("MemUsage") or "").split("/")[0]
    return {"name": row.get("Name") or row.get("ID") or "?", "id": row.get("ID") or row.get("Container"),
            "cpu": parse_percent(row.get("CPUPerc")), "mem": parse_size(mem),
            "key": tuple(row.get(k) for k in ("CPUPerc", "MemUsage", "NetIO", "BlockIO", "PIDs"))}


def parse_metrics(text: str) -> dict:
    """The figures used here from one exporter scrape. Missing metrics are absent from the dict."""
    from livetest.assertions.jmx import parse_samples
    wanted = "\n".join(line for line in text.splitlines() if line.startswith(_WANTED))
    out, gc = {}, {}
    for name, labels, value, _line in parse_samples(wanted):
        area = labels.get("area")
        if name == "process_cpu_seconds_total":
            out["cpu_s"] = value
        elif name == "process_resident_memory_bytes":
            out["rss"] = value
        elif name == "jvm_memory_bytes_used" and area == "heap":
            out["heap_used"] = value
        elif name == "jvm_memory_bytes_used" and area == "nonheap":
            out["nonheap_used"] = value
        elif name == "jvm_memory_bytes_committed" and area == "heap":
            out["heap_committed"] = value
        elif name == "jvm_threads_current":
            out["threads"] = value
        elif name.startswith("jvm_gc_collection_seconds_") and "gc" in labels:
            gc.setdefault(labels["gc"], [0.0, 0.0])[0 if name.endswith("_sum") else 1] = value
    if gc:
        out["gc"] = {k: tuple(v) for k, v in gc.items()}
    return out


# --- the stream buffer ---------------------------------------------------------------------------

class StatsBuffer:
    """Samples from the ``docker stats`` stream: per container ``(t, cpu, mem)``, and per repaint
    ``(t, foreign cpu sum)``. ``own`` decides which container names are the stack under test."""

    def __init__(self, own):
        self._own = own
        self.containers: dict[str, list] = {}
        self.foreign: list = []
        self._last: dict = {}            # container id -> last row key (repaint and priming filter)
        self._frame_t = None
        self._frame_names: set = set()
        self._frame_foreign = 0.0
        self.errors: list = []

    def feed(self, line: str, t: float) -> None:
        if _HOME in line or self._frame_t is None:
            self._close_frame(t)
        text = _ESCAPE.sub("", line).strip()
        if not text:
            return
        try:
            row = parse_stats_row(json.loads(text))
        except (ValueError, TypeError, AttributeError):
            if len(self.errors) < _MAX_ERRORS:
                self.errors.append(f"docker stats: {text[:300]}")
            return
        if row["name"] in self._frame_names:   # no repaint marker: a repeated name starts the next frame
            self._close_frame(t)
        self._frame_names.add(row["name"])
        cid = row["id"] or row["name"]
        prev = self._last.get(cid)
        self._last[cid] = row["key"]
        if prev is None:
            return          # priming: the CLI's first CPU figure for a container has no delta
        if not self._own(row["name"]):
            self._frame_foreign += row["cpu"] or 0.0
        if prev == row["key"]:
            return          # a repaint of the daemon's last sample
        self.containers.setdefault(row["name"], []).append((t, row["cpu"], row["mem"]))

    def _close_frame(self, t) -> None:
        if self._frame_t is not None and self._frame_names:
            self.foreign.append((self._frame_t, self._frame_foreign))
        self._frame_t, self._frame_names, self._frame_foreign = t, set(), 0.0

    def flush(self) -> None:
        self._close_frame(None)


# --- window summaries ----------------------------------------------------------------------------

def _r(x, n=2):
    return None if x is None else round(float(x), n)


def _inside(samples, a, b):
    return [s for s in samples if a <= s[0] <= b]


def summarize_docker(samples, a, b, ncpu=None) -> dict:
    s = _inside(samples, a, b)
    out = {"sample_count": len(s)}
    if len(s) < MIN_SAMPLES:
        out["insufficient_samples"] = True
        return out
    cpu = [x[1] for x in s if x[1] is not None]
    mem = [x[2] for x in s if x[2] is not None]
    if cpu:
        avg, peak = sum(cpu) / len(cpu), max(cpu)
        out.update(cpu_percent_avg=_r(avg), cpu_percent_peak=_r(peak))
        if ncpu:
            out.update(cpu_percent_avg_normalized=_r(avg / ncpu), cpu_percent_peak_normalized=_r(peak / ncpu))
    if mem:
        out["memory_peak_bytes"] = int(max(mem))
    span = s[-1][0] - s[0][0]
    out["span_s"] = _r(span, 3)
    out["coverage"] = _r(span / (b - a), 3) if b > a else None
    return out


def _series(samples):
    """Split JMX samples where a counter went down (a JVM restart): no delta is taken across it."""
    runs, cur = [], []
    for s in samples:
        if cur and s[2].get("cpu_s") is not None and cur[-1][2].get("cpu_s") is not None \
                and s[2]["cpu_s"] < cur[-1][2]["cpu_s"]:
            runs.append(cur)
            cur = []
        cur.append(s)
    if cur:
        runs.append(cur)
    return runs


def summarize_jmx(samples, a, b) -> dict:
    """``samples``: ``(t, error, figures)``, error None on success."""
    s = _inside(samples, a, b)
    ok = [x for x in s if x[1] is None]
    errs = [x[1] for x in s if x[1] is not None]
    out = {"sample_count": len(ok)}
    if errs:
        out.update(errors=len(errs), last_error=errs[-1])
    if len(ok) < MIN_SAMPLES:
        out["insufficient_samples"] = True
    else:
        for key, name in (("rss", "memory_rss_peak_bytes"), ("heap_used", "heap_used_peak_bytes"),
                          ("heap_committed", "heap_committed_peak_bytes"),
                          ("nonheap_used", "nonheap_used_peak_bytes"), ("threads", "threads_peak")):
            vals = [x[2][key] for x in ok if key in x[2]]
            if vals:
                out[name] = int(max(vals))
    runs = [r for r in _series(ok) if len(r) >= 2]
    if not runs:
        return out
    span = sum(r[-1][0] - r[0][0] for r in runs)
    cpu = sum(r[-1][2]["cpu_s"] - r[0][2]["cpu_s"] for r in runs
              if r[-1][2].get("cpu_s") is not None and r[0][2].get("cpu_s") is not None)
    gc: dict = {}
    for r in runs:
        first, last = r[0][2].get("gc", {}), r[-1][2].get("gc", {})
        for name, (sec, cnt) in last.items():
            s0, c0 = first.get(name, (0.0, 0.0))
            g = gc.setdefault(name, [0.0, 0.0])
            g[0] += sec - s0
            g[1] += cnt - c0
    if span > 0:
        out["jvm_cpu_percent_avg"] = _r(100.0 * cpu / span)
    out["gc_seconds"] = _r(sum(g[0] for g in gc.values()), 3)
    out["gc_count"] = int(sum(g[1] for g in gc.values()))
    out["gc"] = {name: {"seconds": _r(g[0], 3), "count": int(g[1])} for name, g in sorted(gc.items())}
    out["counter_span_s"] = _r(span, 3)
    out["counter_coverage"] = _r(span / (b - a), 3) if b > a else None
    resets = len(_series(ok)) - 1
    if resets:
        out["counter_resets"] = resets
    return out


def summarize_foreign(frames, a, b) -> dict:
    s = _inside(frames, a, b)
    out = {"foreign_sample_count": len(s)}
    if len(s) < MIN_SAMPLES:
        out["foreign_insufficient_samples"] = True
        return out
    vals = [x[1] for x in s]
    out.update(foreign_cpu_percent_avg=_r(sum(vals) / len(vals)), foreign_cpu_percent_peak=_r(max(vals)))
    return out


def case_done(marks: dict, records: list) -> tuple:
    """``(done, run_incomplete, done_from)`` for one case.

    ``done`` is the latest ``done_s`` of the case's data and diff assertions (the first passing poll),
    when every one of them passed and carries it. With none declared, or one that did not pass, it is the
    end of the assertion phase (else the end of the call) and the run is incomplete. When they all passed
    but one carries no ``done_s`` (an exact or ``nothing`` assertion), it is the end of the assertion
    phase, which overstates the run by that assertion's last reads."""
    phase_end = marks.get("assert_end") or marks.get("call_end")
    dd = [r for r in records if r.get("type") in ("data", "diff")]
    if not dd or any(r.get("status") != "passed" for r in dd):
        return phase_end, True, "assertion_phase_end"
    start = marks.get("deploy_start")
    if start is not None and all("done_s" in r for r in dd):
        return start + max(float(r["done_s"]) for r in dd), False, "assertions"
    return phase_end, False, "assertion_phase_end"


def windows_for(marks: dict, records: list) -> tuple:
    """``({name: (start, end, run_incomplete)}, done_from)`` from a case's monotonic marks."""
    out = {}
    ds, de = marks.get("deploy_start"), marks.get("deploy_end")
    done, incomplete, done_from = case_done(marks, records)
    if ds is not None and de is not None:
        out["deploy"] = (ds, de, False)
        if done is not None and done >= de:
            out["run"] = (de, done, incomplete)
        if done is not None and done >= ds:
            out["work"] = (ds, done, incomplete)
    if marks.get("call_start") is not None and marks.get("call_end") is not None:
        out["case"] = (marks["call_start"], marks["call_end"], False)
    return out, (done_from if ds is not None and de is not None else None)


# --- the sampler ---------------------------------------------------------------------------------

def _fetch(url: str) -> str:
    with urllib.request.urlopen(url, timeout=5) as r:
        return r.read().decode("utf-8", "replace")


class Sampler:
    """One per session. ``start()`` once; ``mark()`` the case's stamps; ``stop()`` before the sidecar is
    written. Every public method swallows its own errors into ``errors``."""

    def __init__(self, env, *, clock=time.monotonic, fetch=_fetch, run=dockercmd.run,
                 start_stream=None):
        self._env = env
        self._clock, self._fetch, self._run = clock, fetch, run
        self._start_stream = start_stream or dockercmd.start_streaming
        self.prefix = stack.prefix(env)
        self._own_prefix = stack.prefixed("slt-", env)
        host = urlparse(env.get("STRIIM_URL") or "http://localhost:9080").hostname or "localhost"
        self.jvms = [(role, stack.prefixed(base, env), f"http://{host}:{env.get(var) or default}/metrics")
                     for role, base, var, default in JVMS]
        self.stats = StatsBuffer(self.own)
        self.jmx: dict[str, list] = {name: [] for _r, name, _u in self.jvms}
        self.host: dict = {}
        self.errors: list = []
        self.cases: dict = {}
        self._lock = threading.Lock()
        self._wake = threading.Event()
        self._stopping = threading.Event()
        self._threads: list = []
        self._stop_stream = None
        self.started = False

    def own(self, name: str) -> bool:
        return name.startswith(self._own_prefix)

    def _error(self, msg: str) -> None:
        with self._lock:
            if len(self.errors) < _MAX_ERRORS:
                self.errors.append(msg)

    # threads
    def start(self) -> None:
        if self.started:
            return
        self.started = True
        for target in (self._docker_loop, self._jmx_loop):
            t = threading.Thread(target=target, name=f"slt-resources-{target.__name__}", daemon=True)
            t.start()
            self._threads.append(t)

    def _docker_loop(self) -> None:
        try:
            r = self._run(["docker", "info", "--format", "{{.NCPU}} {{.MemTotal}} {{.CgroupVersion}}"])
            parts = (r.stdout or "").split()
            if r.returncode == 0 and len(parts) >= 2:
                self.host = {"ncpu": int(parts[0]), "mem_total_bytes": int(parts[1]),
                             "cgroup_version": parts[2] if len(parts) > 2 else None}
            else:
                self._error(f"docker info: exit {r.returncode}: {(r.stderr or r.stdout or '').strip()[:300]}")
        except Exception as e:
            self._error(f"docker info: {e!r}")
        if self._stopping.is_set():
            return
        try:
            proc, self._stop_stream = self._start_stream(
                ["docker", "stats", "--format", "{{json .}}"],
                stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True, bufsize=1)
        except Exception as e:
            self._error(f"docker stats: could not start: {e!r}")
            return
        try:
            for line in proc.stdout:
                with self._lock:
                    self.stats.feed(line, self._clock())
        except Exception as e:
            if not self._stopping.is_set():
                self._error(f"docker stats: {e!r}")
        if not self._stopping.is_set():
            self._error(f"docker stats exited early (status {proc.poll()}); no Docker samples after that")

    def _jmx_loop(self) -> None:
        next_at = self._clock()
        while not self._stopping.is_set():
            self._wake.wait(max(0.0, next_at - self._clock()))
            if self._stopping.is_set():
                return
            self._wake.clear()
            self.scrape_once()
            # A requested (start-edge) scrape leaves the periodic schedule where it was.
            if self._clock() >= next_at:
                next_at = self._clock() + JMX_INTERVAL_S

    def scrape_once(self) -> None:
        for _role, name, url in self.jvms:
            t0 = self._clock()
            try:
                figures, err = parse_metrics(self._fetch(url)), None
            except Exception as e:
                figures, err = {}, f"{url}: {e}"[:300]
            t = (t0 + self._clock()) / 2.0
            with self._lock:
                self.jmx[name].append((t, err, figures))

    def request_scrape(self) -> None:
        self._wake.set()

    def stop(self) -> None:
        if self._stopping.is_set():
            return
        self._stopping.set()
        self._wake.set()
        if self._stop_stream is not None:
            try:
                self._stop_stream()
            except Exception as e:
                self._error(f"docker stats: stop: {e!r}")
        for t in self._threads:
            t.join(timeout=10)
        with self._lock:
            self.stats.flush()

    # cases
    def record_case(self, nodeid: str, marks: dict, records: list) -> None:
        windows, done_from = windows_for(marks, records)
        self.cases[nodeid] = {"origin": marks.get("call_start"), "windows": windows, "done_from": done_from}

    def block(self, nodeid: str) -> dict | None:
        case = self.cases.get(nodeid)
        if case is None:
            return None
        with self._lock:
            containers = {k: list(v) for k, v in self.stats.containers.items()}
            foreign = list(self.stats.foreign)
            jmx = {k: list(v) for k, v in self.jmx.items()}
            errors = self.errors + self.stats.errors
        ncpu = self.host.get("ncpu")
        origin = case["origin"] or 0.0
        out_windows = {}
        for wname, (a, b, incomplete) in case["windows"].items():
            w = {"start_s": _r(a - origin, 3), "length_s": _r(b - a, 3)}
            if incomplete:
                w["run_incomplete"] = True
            per = {}
            for cname in sorted(n for n in containers if self.own(n)):
                d = summarize_docker(containers[cname], a, b, ncpu)
                if d["sample_count"]:
                    per.setdefault(cname, {})["docker"] = d
            for cname, samples in sorted(jmx.items()):
                j = summarize_jmx(samples, a, b)
                if j["sample_count"] or j.get("errors"):
                    per.setdefault(cname, {})["jmx"] = j
            w["containers"] = per
            w.update(summarize_foreign(foreign, a, b))
            out_windows[wname] = w
        return {
            "sampler": {"docker": "docker stats (CLI stream)", "jmx_interval_s": JMX_INTERVAL_S,
                        "min_samples": MIN_SAMPLES, "stack_prefix": self.prefix, "host": dict(self.host),
                        "errors": list(errors)},
            "done_from": case["done_from"],
            "windows": out_windows,
        }


# --- the plugin's entry points (each never raises) -----------------------------------------------

def session(config, env):
    """The session's sampler, created on first use; None when the switch is off."""
    try:
        if not enabled(env):
            return None
        s = getattr(config, "_slt_resource_sampler", None)
        if s is None:
            s = Sampler(env)
            config._slt_resource_sampler = s
        return s
    except Exception as e:
        print(f"[slt] resource sampling: could not start: {e!r}")
        return None


def mark(item, key: str, *, scrape: bool = False):
    """Stamp ``key`` on the case's marks (time.monotonic()); request a JMX scrape at a window start.
    Returns the stamp, or None when sampling is off."""
    marks = getattr(item, "_slt_res_marks", None)
    if marks is None:
        return None
    marks[key] = t = time.monotonic()
    if scrape:
        s = getattr(item.config, "_slt_resource_sampler", None)
        if s is not None:
            s.request_scrape()
    return t


def done_clock(item) -> dict:
    """``{"done_clock": deploy_start}`` for a data or diff assertion when sampling is on, else ``{}``, so
    the call is unchanged when it is off."""
    marks = getattr(item, "_slt_res_marks", None)
    if marks is None or marks.get("deploy_start") is None:
        return {}
    return {"done_clock": marks["deploy_start"]}


def stop(config) -> None:
    s = getattr(config, "_slt_resource_sampler", None)
    if s is not None:
        try:
            s.stop()
        except Exception as e:
            print(f"[slt] resource sampling: stop failed: {e!r}")


def attach(config, results: dict) -> None:
    """Add each sampled case's ``resources`` block to its sidecar record."""
    s = getattr(config, "_slt_resource_sampler", None)
    if s is None:
        return
    for nodeid, rec in results.items():
        try:
            block = s.block(nodeid)
        except Exception as e:
            block = {"sampler": {"errors": [f"summary failed: {e!r}"]}, "done_from": None, "windows": {}}
        if block is not None:
            rec["resources"] = block
