"""SLT_RESOURCE_SAMPLING: per-case container CPU/memory and Striim JVM heap/GC (livetest/resources.py).

Hermetic: the `docker stats` stream and the exporter scrapes are recorded payloads (trimmed from a run
against Docker 29.10 and jmx_prometheus_javaagent 0.16.1), fed with a fake clock.
"""
from __future__ import annotations

import json
import types

import pytest

from livetest import paths, plugin, resources, resultschema
from livetest.assertions.data import assert_data, parse_data_specs
from livetest.assertions.diff import assert_diff


def _row(name, cpu, mem, net="1MB / 1MB", cid=None):
    return json.dumps({"BlockIO": "0B / 1MB", "CPUPerc": cpu, "Container": (cid or name) * 2,
                       "ID": cid or name, "MemPerc": "1.00%", "MemUsage": mem, "Name": name,
                       "NetIO": net, "PIDs": "90"})


def _frame(rows):
    """One repaint as the CLI writes it with no TTY: home, rows each ending in erase-line, erase-below."""
    lines = [f"\x1b[H{rows[0]}\x1b[K\n"] + [f"{r}\x1b[K\n" for r in rows[1:]]
    return lines + ["\x1b[K\n", "\x1b[J"]


METRICS = """\
# HELP process_cpu_seconds_total Total user and system CPU time spent in seconds.
# TYPE process_cpu_seconds_total counter
process_cpu_seconds_total {cpu}
process_resident_memory_bytes 3.693449216E9
jvm_threads_current {threads}
jvm_gc_collection_seconds_count{{gc="G1 Young Generation",}} {young_n}
jvm_gc_collection_seconds_sum{{gc="G1 Young Generation",}} {young_s}
jvm_gc_collection_seconds_count{{gc="G1 Old Generation",}} 0.0
jvm_gc_collection_seconds_sum{{gc="G1 Old Generation",}} 0.0
jvm_memory_bytes_used{{area="heap",}} {heap}
jvm_memory_bytes_used{{area="nonheap",}} 3.34990024E8
jvm_memory_bytes_committed{{area="heap",}} 1.484783616E9
jvm_memory_bytes_committed{{area="nonheap",}} 3.43343104E8
jvm_memory_bytes_max{{area="heap",}} 1.7179869184E10
com_hazelcast_Metrics_heapUsed{{instance="x",}} 1.0
"""


def _metrics(cpu=730.71, threads=228.0, young_n=104.0, young_s=1.467, heap=6.31379736e8):
    return METRICS.format(cpu=cpu, threads=threads, young_n=young_n, young_s=young_s, heap=heap)


# --- the switch ----------------------------------------------------------------------------------

def test_switch_is_checked_like_every_other():
    assert "SLT_RESOURCE_SAMPLING" in paths.SWITCHES
    with pytest.raises(paths.FlagError):
        paths.flag("SLT_RESOURCE_SAMPLING", {"SLT_RESOURCE_SAMPLING": "yes"})


def test_off_is_never_refused():
    assert resources.refusal({}) is None
    assert resources.refusal({"SLT_RESOURCE_SAMPLING": "0", "SLT_PARALLEL": "1"}) is None


def test_serial_local_run_is_allowed():
    assert resources.refusal({"SLT_RESOURCE_SAMPLING": "1"}) is None
    assert resources.refusal({"SLT_RESOURCE_SAMPLING": "1", "SLT_SERVICES_HOST": " "}) is None


@pytest.mark.parametrize("env,kw", [
    ({"SLT_PARALLEL": "1"}, {}),
    ({"PYTEST_XDIST_WORKER": "gw0"}, {}),
    ({}, {"numprocesses": 4}),
    ({}, {"dist": "loadscope"}),
])
def test_parallel_runs_are_refused(env, kw):
    msg = resources.refusal({"SLT_RESOURCE_SAMPLING": "1", **env}, **kw)
    assert msg and "parallel" in msg and "SLT_RESOURCE_SAMPLING" in msg


def test_a_stack_on_another_host_is_refused():
    msg = resources.refusal({"SLT_RESOURCE_SAMPLING": "1", "SLT_SERVICES_HOST": "build-7"})
    assert msg and "SLT_SERVICES_HOST" in msg


def test_plugin_refuses_at_configure():
    """The refusal is wired into pytest_configure beside the xdist guard."""
    import inspect
    src = inspect.getsource(plugin.pytest_configure)
    assert "_slt_resources.refusal(os.environ, numprocesses=nprocs, dist=dist)" in src


# --- parsing -------------------------------------------------------------------------------------

@pytest.mark.parametrize("text,want", [("697.2MiB", 697.2 * 2 ** 20), ("2.741GiB", 2.741 * 2 ** 30),
                                       ("0B", 0.0), ("12kB", 12000.0), ("--", None), ("", None)])
def test_parse_size(text, want):
    assert resources.parse_size(text) == pytest.approx(want) if want is not None else \
        resources.parse_size(text) is None


def test_parse_metrics_takes_only_the_jvm_figures():
    m = resources.parse_metrics(_metrics())
    assert m["cpu_s"] == 730.71 and m["threads"] == 228.0
    assert m["heap_used"] == 6.31379736e8 and m["heap_committed"] == 1.484783616e9
    assert m["nonheap_used"] == 3.34990024e8 and m["rss"] == 3.693449216e9
    assert m["gc"] == {"G1 Young Generation": (1.467, 104.0), "G1 Old Generation": (0.0, 0.0)}


def test_stream_drops_priming_and_repaints_and_sums_foreign():
    own = lambda n: n.startswith("slt-")
    buf = resources.StatsBuffer(own)
    frames = [
        # t=0: priming for every container (dropped)
        [_row("slt-striim", "0.00%", "3.8GiB / 46.96GiB"), _row("int-pg", "0.00%", "100MiB / 2GiB")],
        # t=0.5: first real sample
        [_row("slt-striim", "150.00%", "3.9GiB / 46.96GiB"), _row("int-pg", "20.00%", "100MiB / 2GiB")],
        # t=1.0: repaint of the same daemon sample (dropped for the container; counted in foreign)
        [_row("slt-striim", "150.00%", "3.9GiB / 46.96GiB"), _row("int-pg", "20.00%", "100MiB / 2GiB")],
        # t=1.5: next sample
        [_row("slt-striim", "250.00%", "4GiB / 46.96GiB"), _row("int-pg", "40.00%", "101MiB / 2GiB")],
    ]
    for i, fr in enumerate(frames):
        for line in _frame(fr):
            buf.feed(line, i * 0.5)
    buf.flush()
    assert [(t, c) for t, c, _m in buf.containers["slt-striim"]] == [(0.5, 150.0), (1.5, 250.0)]
    assert buf.containers["slt-striim"][1][2] == 4 * 2 ** 30
    assert [f for _t, f in buf.foreign] == [0.0, 20.0, 20.0, 40.0]
    assert buf.errors == []


def test_stream_without_repaint_markers_splits_frames_on_a_repeated_name():
    buf = resources.StatsBuffer(lambda n: n.startswith("slt-"))
    for t in range(4):
        buf.feed(_row("slt-node", f"{t}.00%", "1GiB / 2GiB") + "\n", float(t))
        buf.feed(_row("other", "5.00%", f"{t}MiB / 2GiB") + "\n", float(t))
    buf.flush()
    assert len(buf.foreign) == 4
    assert [c for _t, c, _m in buf.containers["slt-node"]] == [1.0, 2.0, 3.0]


def test_stream_noise_is_recorded_not_raised():
    buf = resources.StatsBuffer(lambda n: True)
    buf.feed("Cannot connect to the Docker daemon at unix:///nonexistent\n", 0.0)
    assert buf.errors and "Cannot connect" in buf.errors[0]


# --- windows -------------------------------------------------------------------------------------

def test_docker_window_counts_only_samples_inside_it():
    s = [(t, 100.0 + t, 1e9 + t) for t in range(10)]
    d = resources.summarize_docker(s, 2.0, 6.0, ncpu=10)
    assert d["sample_count"] == 5
    assert d["cpu_percent_avg"] == 104.0 and d["cpu_percent_peak"] == 106.0
    assert d["cpu_percent_avg_normalized"] == 10.4 and d["memory_peak_bytes"] == int(1e9 + 6)
    assert d["span_s"] == 4.0 and d["coverage"] == 1.0


def test_fewer_than_three_samples_is_insufficient():
    d = resources.summarize_docker([(1.0, 5.0, 1.0), (2.0, 5.0, 1.0)], 0.0, 3.0)
    assert d == {"sample_count": 2, "insufficient_samples": True}


def _jmx(t, cpu, young_n, young_s, heap=1e9):
    return (t, None, resources.parse_metrics(_metrics(cpu=cpu, young_n=young_n, young_s=young_s, heap=heap)))


def test_jmx_counters_are_deltas_and_gauges_are_peaks():
    s = [_jmx(0, 100.0, 10, 0.1), _jmx(5, 105.0, 12, 0.3, heap=2e9), _jmx(10, 110.0, 15, 0.6)]
    j = resources.summarize_jmx(s, 0.0, 12.5)
    assert j["sample_count"] == 3
    assert j["jvm_cpu_percent_avg"] == 100.0           # 10 CPU-seconds over 10 s
    assert j["gc_seconds"] == 0.5 and j["gc_count"] == 5
    assert j["gc"]["G1 Young Generation"] == {"seconds": 0.5, "count": 5}
    assert j["heap_used_peak_bytes"] == int(2e9) and j["threads_peak"] == 228
    assert j["counter_span_s"] == 10.0 and j["counter_coverage"] == 0.8
    assert "counter_resets" not in j


def test_a_counter_that_goes_down_starts_a_new_series():
    s = [_jmx(0, 500.0, 50, 1.0), _jmx(5, 505.0, 51, 1.1),          # before a restart
         _jmx(10, 2.0, 1, 0.01), _jmx(15, 4.0, 2, 0.02)]            # after it
    j = resources.summarize_jmx(s, 0.0, 15.0)
    assert j["counter_resets"] == 1
    assert j["counter_span_s"] == 10.0                               # 5 s + 5 s, not 15
    assert j["jvm_cpu_percent_avg"] == 70.0                          # (5 + 2) / 10 s
    assert j["gc_count"] == 2


def test_a_container_that_is_gone_is_reported_missing_not_raised():
    s = [(t, "http://localhost:7075/metrics: Connection refused", {}) for t in (0, 5, 10)]
    j = resources.summarize_jmx(s, 0.0, 10.0)
    assert j["sample_count"] == 0 and j["errors"] == 3 and j["insufficient_samples"]
    assert "Connection refused" in j["last_error"]
    assert "jvm_cpu_percent_avg" not in j


def test_done_is_the_latest_passing_assertion():
    marks = {"call_start": 0.0, "deploy_start": 10.0, "deploy_end": 14.0, "assert_end": 60.0,
             "call_end": 70.0}
    records = [{"type": "smoke", "status": "passed"},
               {"type": "diff", "status": "passed", "done_s": 20.0},
               {"type": "data", "status": "passed", "done_s": 31.5}]
    windows, done_from = resources.windows_for(marks, records)
    assert done_from == "assertions"
    assert windows == {"deploy": (10.0, 14.0, False), "run": (14.0, 41.5, False),
                       "work": (10.0, 41.5, False), "case": (0.0, 70.0, False)}


def test_a_case_with_no_passing_assertion_is_run_incomplete():
    marks = {"call_start": 0.0, "deploy_start": 1.0, "deploy_end": 2.0, "assert_end": 50.0, "call_end": 55.0}
    for records in ([], [{"type": "diff", "status": "failed"}],
                    [{"type": "diff", "status": "passed", "done_s": 3.0}, {"type": "data", "status": "failed"}]):
        windows, done_from = resources.windows_for(marks, records)
        assert windows["run"] == (2.0, 50.0, True) and windows["work"] == (1.0, 50.0, True)
        assert done_from == "assertion_phase_end"


def test_a_passing_assertion_without_an_end_point_uses_the_phase_end():
    marks = {"call_start": 0.0, "deploy_start": 1.0, "deploy_end": 2.0, "assert_end": 50.0, "call_end": 55.0}
    windows, done_from = resources.windows_for(marks, [{"type": "data", "status": "passed"}])
    assert windows["run"] == (2.0, 50.0, False) and done_from == "assertion_phase_end"


def test_a_case_that_never_deployed_has_only_its_case_window():
    windows, done_from = resources.windows_for({"call_start": 0.0, "call_end": 3.0}, [])
    assert windows == {"case": (0.0, 3.0, False)} and done_from is None


# --- the sampler, end to end with fakes -----------------------------------------------------------

class _Clock:
    def __init__(self):
        self.t = 100.0

    def __call__(self):
        return self.t


def _sampler(clock, fetch, stream_lines=(), info="16 50425081856 2\n"):
    stops = []

    def start_stream(argv, **kw):
        assert argv[:2] == ["docker", "stats"] and "{{json .}}" in argv
        return types.SimpleNamespace(stdout=iter(stream_lines), poll=lambda: 0), lambda: stops.append(1)

    def run(argv, **kw):
        assert argv[:2] == ["docker", "info"]
        return types.SimpleNamespace(returncode=0, stdout=info, stderr="")

    env = {"SLT_STACK_PREFIX": "alt", "STRIIM_URL": "http://localhost:9180",
           "SLT_STRIIM_JMX_HOST_PORT": "7171"}
    return resources.Sampler(env, clock=clock, fetch=fetch, run=run, start_stream=start_stream), stops


def test_sampler_block_validates_in_the_sidecar(tmp_path):
    clock = _Clock()
    cpu = {"v": 100.0}

    def fetch(url):
        if ":7171/" not in url:
            raise OSError("Connection refused")
        return _metrics(cpu=cpu["v"])

    s, _stops = _sampler(clock, fetch)
    assert [u for _r, _n, u in s.jvms] == ["http://localhost:7171/metrics", "http://localhost:7075/metrics",
                                          "http://localhost:7076/metrics"]
    s._docker_loop()                                  # docker info, then the (empty) stream ends
    assert s.host == {"ncpu": 16, "mem_total_bytes": 50425081856, "cgroup_version": "2"}
    assert any("exited early" in e for e in s.errors)
    for i in range(12):
        clock.t = 100.0 + i
        for line in _frame([_row("alt-slt-striim", f"{100 + i}.00%", "3GiB / 46GiB"),
                            _row("slt-striim", "50.00%", f"{i}MiB / 46GiB")]):
            s.stats.feed(line, clock.t)
        if i % 3 == 0:
            cpu["v"] = 100.0 + i
            s.scrape_once()
    s.stats.flush()
    marks = {"call_start": 100.0, "deploy_start": 101.0, "deploy_end": 102.0, "assert_end": 110.0,
             "call_end": 111.0}
    s.record_case("c/test.yaml::c", marks, [{"type": "diff", "status": "passed", "done_s": 8.0}])
    rec = {"name": "c", "nodeid": "c/test.yaml::c", "status": "passed", "topology": "cluster",
           "services": [], "duration": 11.0, "skip_reason": None, "assertions": []}
    config = types.SimpleNamespace(_slt_resource_sampler=s)
    resources.attach(config, {"c/test.yaml::c": rec})
    block = rec["resources"]
    resultschema.write_sidecar(tmp_path / "x.slt.json", [rec])     # validates
    assert block["done_from"] == "assertions"
    assert block["sampler"]["stack_prefix"] == "alt" and block["sampler"]["host"]["ncpu"] == 16
    work = block["windows"]["work"]
    assert work["start_s"] == 1.0 and work["length_s"] == 8.0
    striim = work["containers"]["alt-slt-striim"]
    assert striim["docker"]["cpu_percent_peak"] == 109.0
    assert striim["docker"]["cpu_percent_peak_normalized"] == round(109.0 / 16, 2)
    assert striim["jmx"]["sample_count"] == 3                       # scrapes at 103, 106, 109
    assert striim["jmx"]["jvm_cpu_percent_avg"] == 100.0
    assert "slt-striim" not in work["containers"]                   # another stack: foreign
    assert work["foreign_cpu_percent_avg"] == 50.0
    node = work["containers"]["alt-slt-node"]["jmx"]
    assert node["errors"] == 3 and node["sample_count"] == 0
    assert block["windows"]["deploy"]["containers"]["alt-slt-striim"]["docker"]["insufficient_samples"]


def test_a_failing_docker_info_is_recorded():
    s, _ = _sampler(_Clock(), lambda u: "")
    s._run = lambda argv, **kw: types.SimpleNamespace(returncode=1, stdout="", stderr="daemon down")
    s._docker_loop()
    assert any("docker info: exit 1: daemon down" in e for e in s.errors)


def test_stop_ends_the_stream_and_is_idempotent():
    s, stops = _sampler(_Clock(), lambda u: "")
    s._docker_loop()
    s.stop()
    s.stop()
    assert stops == [1]


def test_attach_does_nothing_without_a_sampler():
    rec = {"nodeid": "x"}
    resources.attach(types.SimpleNamespace(), {"x": rec})
    assert rec == {"nodeid": "x"}


def test_marks_are_noops_when_sampling_is_off():
    item = types.SimpleNamespace(config=types.SimpleNamespace())
    assert resources.mark(item, "deploy_start", scrape=True) is None
    assert resources.done_clock(item) == {}
    assert resources.session(types.SimpleNamespace(), {}) is None


# --- the assertion end point ---------------------------------------------------------------------

class _Pg:
    def __init__(self, tables):
        self._t = tables

    def select_rows(self, table):
        return self._t.get(table, [])


def test_diff_carries_done_s_only_when_asked():
    rows = [{"id": "1"}]
    pg = {"postgres-source": _Pg({"s.src": rows, "s.tgt": rows})}
    spec = [{"source": "s.src", "target": "s.tgt"}]
    plain = assert_diff(pg, spec, timeout=1, poll=0)
    assert "done_s" not in plain[0]
    import time
    timed = assert_diff(pg, spec, timeout=1, poll=0, done_clock=time.monotonic() - 2.0)
    assert 2.0 <= timed[0]["done_s"] < 10.0


def test_data_carries_done_s_only_when_asked(tmp_path):
    class Pg:
        def count_rows(self, t):
            return 3

        def select_rows(self, t):
            return []

    spec = parse_data_specs([{"target": "s.t", "min_rows": 1}])
    assert "done_s" not in assert_data(Pg(), spec, tmp_path, timeout=1, poll=0)[0]
    import time
    rec = assert_data(Pg(), spec, tmp_path, timeout=1, poll=0, done_clock=time.monotonic() - 1.0)[0]
    assert 1.0 <= rec["done_s"] < 10.0


def test_done_s_is_refused_off_a_passed_diff_or_data():
    with pytest.raises(resultschema.SchemaError, match="done_s"):
        resultschema.build_assertion_result(type="smoke", status="passed", spec={}, done_s=1.0)
    with pytest.raises(resultschema.SchemaError, match="done_s"):
        resultschema.build_assertion_result(type="diff", status="failed", spec={}, done_s=1.0)
    with pytest.raises(resultschema.SchemaError, match="done_s"):
        resultschema.build_assertion_result(type="diff", status="passed", spec={}, done_s=True)


def test_a_test_record_without_resources_is_unchanged_and_a_bad_block_is_refused():
    rec = {"name": "c", "nodeid": "c", "status": "passed", "topology": "single", "services": [],
           "duration": 1.0, "skip_reason": None, "assertions": []}
    resultschema.validate({"schema_version": 1, "tests": [rec]})
    with pytest.raises(resultschema.SchemaError, match="resources"):
        resultschema.validate({"schema_version": 1, "tests": [dict(rec, resources={"windows": {}})]})
    with pytest.raises(resultschema.SchemaError, match="unexpected"):
        resultschema.validate({"schema_version": 1, "tests": [dict(rec, other=1)]})


def test_runtest_records_the_case_windows_when_on(monkeypatch):
    monkeypatch.setenv("SLT_RESOURCE_SAMPLING", "1")
    s, _ = _sampler(_Clock(), lambda u: "")
    s.start = lambda: None
    item = types.SimpleNamespace(config=types.SimpleNamespace(_slt_resource_sampler=s), nodeid="n",
                                 _slt_records=[])

    def body():
        resources.mark(item, "deploy_start", scrape=True)
        resources.mark(item, "deploy_end", scrape=True)
        item._slt_records = [{"type": "diff", "status": "passed", "done_s": 1000.0}]
        resources.mark(item, "assert_end")

    item._runtest = body
    item._runtest_sampled = lambda: plugin.LiveItem._runtest_sampled(item)
    monkeypatch.setattr(plugin, "_interrupt_teardown", lambda run, it: run())
    plugin.LiveItem.runtest(item)
    assert set(s.cases["n"]["windows"]) == {"deploy", "run", "work", "case"}
    assert s.cases["n"]["done_from"] == "assertions"
    assert s._wake.is_set()                                         # start-edge scrapes requested


def test_runtest_is_unchanged_when_off(monkeypatch):
    monkeypatch.delenv("SLT_RESOURCE_SAMPLING", raising=False)
    item = types.SimpleNamespace(_runtest=lambda: "ran")
    monkeypatch.setattr(plugin, "_interrupt_teardown", lambda run, it: run())
    assert plugin.LiveItem.runtest(item) == "ran"
    assert not hasattr(item, "_slt_res_marks")
