"""`performance.correctness.events_per_replay`: an absolute emitted-event count per replay.

For a source whose output cannot be fixed in an expected file (a cyclic generator's sequence
keeps rising across replays, so `sampled` cannot match it), the count is still known. With
`mode: disabled` the case then asserts that every measured replay emitted exactly that many.
"""
from __future__ import annotations

import pytest

from inttest import perf
from inttest.perfmanifest import PerfCorrectnessSpec, PerfManifestError, load_perf_manifest


def _load(tmp_path, correctness: str, kind: str = "op"):
    head = {
        "op": "op:\n  jar: java/OpenProcessors/FakeOp\nproperties:\n  Foo: bar\n",
        "source": "op:\n  jar: java/OpenProcessors/FakeOp\nsource:\n  max_ticks: 4\n",
        "target": "op:\n  jar: java/OpenProcessors/FakeOp\ntarget: {}\n",
    }[kind]
    perf_input = "" if kind == "source" else "  input: performance/in.json\n"
    (tmp_path / "test.yaml").write_text(
        f"name: fake-case\n{head}performance:\n{perf_input}  run_sizes: [10]\n  correctness:\n{correctness}")
    return load_perf_manifest(tmp_path / "test.yaml")


def test_events_per_replay_is_accepted_with_mode_disabled(tmp_path):
    m = _load(tmp_path, "    mode: disabled\n    events_per_replay: 8\n", kind="source")
    assert m.performance.correctness == PerfCorrectnessSpec(mode="disabled", events_per_replay=8)


def test_events_per_replay_defaults_to_none(tmp_path):
    assert _load(tmp_path, "    mode: disabled\n").performance.correctness.events_per_replay is None


@pytest.mark.parametrize("value", [0, -1, "8", 2.5, True])
def test_events_per_replay_must_be_a_positive_integer(tmp_path, value):
    with pytest.raises(PerfManifestError, match="events_per_replay.*must be a positive integer"):
        _load(tmp_path, f"    mode: disabled\n    events_per_replay: {value!r}\n".replace("'", '"'))


@pytest.mark.parametrize("mode", ["full", "sampled"])
def test_events_per_replay_is_refused_beside_an_expected_file(tmp_path, mode):
    with pytest.raises(PerfManifestError, match="expected file already fixes"):
        _load(tmp_path, f"    mode: {mode}\n    events_per_replay: 8\n")


def test_events_per_replay_is_refused_for_a_target_case(tmp_path):
    with pytest.raises(PerfManifestError, match="writer emits no events"):
        _load(tmp_path, "    mode: disabled\n    events_per_replay: 8\n", kind="target")


def _result(**overrides):
    result = {"measuredInputEvents": 40, "measuredOutputEvents": 80, "perReplayOutputEventsStable": True,
              "comparedReplayOutputEvents": 8, "comparedRecords": [], "errorMessage": None,
              "firstUnstableReplayIndex": None}
    result.update(overrides)
    return result


def _check(result, events_per_replay):
    return perf.check_correctness(result, events_in_file=4, run_size=10, correctness_mode="disabled",
                                  sample_indices=None, expected_events=None,
                                  events_per_replay=events_per_replay)


def test_the_expected_count_passes():
    outcome = _check(_result(), 8)
    assert outcome.passed, outcome.reason


@pytest.mark.parametrize("overrides", [
    {"comparedReplayOutputEvents": 7, "measuredOutputEvents": 70},
    {"comparedReplayOutputEvents": 0, "measuredOutputEvents": 0},
    {"measuredOutputEvents": 79},
])
def test_a_different_count_fails(overrides):
    outcome = _check(_result(**overrides), 8)
    assert not outcome.passed
    assert "events_per_replay" in outcome.reason


@pytest.mark.parametrize("key", ["comparedReplayOutputEvents", "measuredOutputEvents"])
def test_a_missing_count_fails(key):
    result = _result()
    del result[key]
    outcome = _check(result, 8)
    assert not outcome.passed and key in outcome.reason


def test_without_events_per_replay_disabled_checks_no_count():
    assert _check(_result(comparedReplayOutputEvents=7, measuredOutputEvents=70), None).passed
