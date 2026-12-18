"""The public names a test repo's own tooling uses to build and load an OP jar as a live run does.

They wrap the engine's own lock and registration, so a caller and a running live tier serialise on
the same file and register through the same cross-process record."""
import types

from livetest import plugin


def test_module_build_lock_is_the_engines_lock(monkeypatch, tmp_path):
    monkeypatch.setattr(plugin.stack, "lock_path", lambda name: tmp_path / name)
    assert plugin._module_build_lock is plugin.module_build_lock
    a = plugin.module_build_lock({"jar": "java/OpenProcessors/AOp"})
    b = plugin.module_build_lock({"jar": "java/OpenProcessors/BOp/pom.xml"})
    assert a.lock_file != b.lock_file
    assert a.lock_file == plugin.module_build_lock({"jar": "java/OpenProcessors/AOp/pom.xml"}).lock_file
    assert a.lock_file.endswith("-AOp.lock")


def test_register_op_jar_passes_the_mode_to_the_engines_registration(monkeypatch):
    calls = []
    monkeypatch.setattr(plugin, "_register_op_jar", lambda ctx, client, built: calls.append((ctx, client, built)))
    client, built = object(), object()
    plugin.register_op_jar(client, built)
    plugin.register_op_jar(client, built, mode="native")
    assert [(c.mode, cl, b) for c, cl, b in calls] == [("docker", client, built), ("native", client, built)]
    assert all(isinstance(c, types.SimpleNamespace) for c, _, _ in calls)
