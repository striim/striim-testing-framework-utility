"""inttest.bigtablereal: the INT_BIGTABLE_CREDENTIALS real-mode settings are validated, never guessed."""
import pytest

from inttest import bigtablereal


def _key(tmp_path):
    key = tmp_path / "sa.json"
    key.write_text("not json: the validator must never open this file")
    return key


def _real_env(tmp_path, **extra):
    env = {"INT_BIGTABLE_CREDENTIALS": str(_key(tmp_path)),
           "INT_BIGTABLE_PROJECT": "proj", "INT_BIGTABLE_INSTANCE": "inst"}
    env.update(extra)
    return env


def test_unset_or_blank_key_is_emulator_mode(tmp_path):
    assert bigtablereal.real_config({}) is None
    assert bigtablereal.real_config({"INT_BIGTABLE_CREDENTIALS": "   "}) is None


def test_valid_real_settings_are_returned_with_an_absolute_key(tmp_path):
    cfg = bigtablereal.real_config(_real_env(tmp_path))
    assert cfg == {"credentials": str(_key(tmp_path)), "project": "proj", "instance": "inst"}


def test_a_relative_key_is_made_absolute(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    _key(tmp_path)
    cfg = bigtablereal.real_config({"INT_BIGTABLE_CREDENTIALS": "sa.json",
                                    "INT_BIGTABLE_PROJECT": "p", "INT_BIGTABLE_INSTANCE": "i"})
    assert cfg["credentials"] == str(tmp_path / "sa.json")


def test_a_missing_key_file_is_named(tmp_path):
    env = _real_env(tmp_path, INT_BIGTABLE_CREDENTIALS=str(tmp_path / "absent.json"))
    with pytest.raises(bigtablereal.RealBigtableError, match="INT_BIGTABLE_CREDENTIALS names"):
        bigtablereal.real_config(env)


def test_project_and_instance_have_no_defaults(tmp_path):
    env = {"INT_BIGTABLE_CREDENTIALS": str(_key(tmp_path))}
    with pytest.raises(bigtablereal.RealBigtableError) as err:
        bigtablereal.real_config(env)
    assert "INT_BIGTABLE_PROJECT" in str(err.value) and "INT_BIGTABLE_INSTANCE" in str(err.value)


@pytest.mark.parametrize("emulator", [
    {"INT_BIGTABLE_HOST": "localhost"},
    {"INT_BIGTABLE_PORT": "19470"},
    {"BIGTABLE_EMULATOR_HOST": "localhost:19470"},
])
def test_an_emulator_setting_cannot_be_mixed_in(tmp_path, emulator):
    (name,) = emulator
    with pytest.raises(bigtablereal.RealBigtableError, match=f"unset the emulator setting.*{name}"):
        bigtablereal.real_config(_real_env(tmp_path, **emulator))


def test_every_problem_is_reported_in_one_error(tmp_path):
    env = {"INT_BIGTABLE_CREDENTIALS": str(tmp_path / "absent.json"),
           "BIGTABLE_EMULATOR_HOST": "localhost:19470"}
    with pytest.raises(bigtablereal.RealBigtableError) as err:
        bigtablereal.real_config(env)
    text = str(err.value)
    for fragment in ("BIGTABLE_EMULATOR_HOST", "INT_BIGTABLE_PROJECT", "INT_BIGTABLE_INSTANCE",
                     "which is not a file"):
        assert fragment in text
