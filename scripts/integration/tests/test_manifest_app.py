"""inttest.manifest's `app:` block (drive an Open Processor's App) and `assert.sent:`."""
from __future__ import annotations

import pytest

from inttest.manifest import AppSpec, ManifestError, app_to_wire, load_manifest


def _write(tmp_path, text: str):
    test_dir = tmp_path / "app-case"
    test_dir.mkdir()
    path = test_dir / "test.yaml"
    path.write_text(text)
    return path, test_dir


BASE = """
name: app-case
op:
  jar: java/OpenProcessors/ReferenceOp
properties:
  EnableMetrics: 'true'
"""

APP = BASE + """
app:
  input: input/events.json
  await_log: 'MON inttest.app.source'
assert:
  sent: 2
  expect_log: ['eventsIn=2']
"""


def test_app_block_normalizes_and_reaches_the_wire(tmp_path):
    path, test_dir = _write(tmp_path, APP)
    m = load_manifest(path)
    assert isinstance(m.app, AppSpec)
    assert m.app.input_path == (test_dir / "input/events.json").resolve()
    assert (m.app.await_log, m.app.await_seconds) == ("MON inttest.app.source", 30)
    assert m.assert_.sent == 2 and m.assert_.expect_log == ["eventsIn=2"]
    assert app_to_wire(m.app) == {"awaitLog": "MON inttest.app.source", "awaitSeconds": 30}


def test_an_empty_app_block_starts_and_closes(tmp_path):
    path, _ = _write(tmp_path, BASE + "app: {}\nassert:\n  sent: 0\n")
    m = load_manifest(path)
    assert m.app.input_path is None and m.app.await_log is None
    assert app_to_wire(m.app) == {"awaitLog": None, "awaitSeconds": None}


def test_expect_error_is_allowed_on_an_app_case(tmp_path):
    path, _ = _write(tmp_path, BASE + "app: {}\nassert:\n  expect_error: 'LogSink must be'\n")
    assert load_manifest(path).assert_.expect_error == "LogSink must be"


@pytest.mark.parametrize("block,match", [
    ("app: []", "must be a mapping"),
    ("app: {wait: 1}", "unknown key"),
    ("app: {input: ''}", "non-empty WAEvent-JSON"),
    ("app: {await_log: ' '}", "non-blank text"),
    ("app: {await_log: x, await_seconds: 0}", "at least 1"),
    ("app: {await_seconds: 5}", "no meaning without"),
    ("app: {await_log: x, await_seconds: 200}", "below the case's 'timeout'"),
])
def test_app_rejects(tmp_path, block, match):
    path, _ = _write(tmp_path, BASE + block + "\nassert:\n  sent: 0\n")
    with pytest.raises(ManifestError, match=match):
        load_manifest(path)


@pytest.mark.parametrize("other", [
    "target: {input: in.json}",
    "source: {max_ticks: 1}",
])
def test_app_is_exclusive(tmp_path, other):
    path, _ = _write(tmp_path, BASE + "requires: [postgres]\n" + other + "\napp: {}\nassert:\n  sent: 0\n")
    with pytest.raises(ManifestError, match="'app' cannot be combined"):
        load_manifest(path)


def test_data_and_jmx_are_the_core_drive(tmp_path):
    path, _ = _write(tmp_path, BASE + """app: {}
assert:
  data:
    - input: input/e.json
      match: expected/e.json
""")
    with pytest.raises(ManifestError, match="an 'app:' case drives"):
        load_manifest(path)


def test_sent_needs_an_app(tmp_path):
    path, _ = _write(tmp_path, BASE + "assert:\n  sent: 1\n")
    with pytest.raises(ManifestError, match="needs an 'app:' block"):
        load_manifest(path)


def test_expect_log_alone_is_not_an_assertion(tmp_path):
    path, _ = _write(tmp_path, BASE + "app: {}\nassert:\n  expect_log: ['MON x']\n")
    with pytest.raises(ManifestError):
        load_manifest(path)
