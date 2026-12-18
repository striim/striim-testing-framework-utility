"""Manifest-level validation of `relabel_fields:`; each check fails before a container starts."""
import pytest

from inttest.manifest import ManifestError, load_manifest


def write(tmp_path, assert_block):
    (tmp_path / "in.json").write_text("[]")
    (tmp_path / "out.json").write_text("[]")
    (tmp_path / "test.yaml").write_text(
        "name: c\npurpose: p\nop: {jar: java/OpenProcessors/X}\n" + assert_block)
    return tmp_path / "test.yaml"


def test_relabel_fields_is_accepted_and_normalized(tmp_path):
    m = load_manifest(write(tmp_path, """
assert:
  data:
    - input: in.json
      match: out.json
      relabel_fields: metadata.TxnID
"""))
    assert m.assert_.data[0].relabel_fields == ("metadata.TxnID",)


def test_absent_relabel_fields_is_empty(tmp_path):
    m = load_manifest(write(tmp_path, "assert:\n  data:\n    - input: in.json\n      match: out.json\n"))
    assert m.assert_.data[0].relabel_fields == ()


@pytest.mark.parametrize("other,message", [
    ("ignore_fields: [metadata.TxnID]", "also declares them in 'ignore_fields'"),
    ("sort_by: [metadata.TxnID]", "and sorts by them"),
    ("project: [metadata.TableName]", "which 'project' excludes"),
])
def test_contradictions_are_rejected(tmp_path, other, message):
    with pytest.raises(ManifestError, match=message):
        load_manifest(write(tmp_path, f"""
assert:
  data:
    - input: in.json
      match: out.json
      relabel_fields: [metadata.TxnID]
      {other}
"""))


def test_relabelling_a_projected_field_is_accepted(tmp_path):
    m = load_manifest(write(tmp_path, """
assert:
  data:
    - input: in.json
      match: out.json
      relabel_fields: [metadata.TxnID]
      project: [metadata.TxnID, metadata.OperationName]
"""))
    assert m.assert_.data[0].relabel_fields == ("metadata.TxnID",)


def test_a_malformed_path_is_rejected(tmp_path):
    with pytest.raises(ManifestError, match=r"relabel_fields': unparseable"):
        load_manifest(write(tmp_path, """
assert:
  data:
    - input: in.json
      match: out.json
      relabel_fields: ["data[0"]
"""))
