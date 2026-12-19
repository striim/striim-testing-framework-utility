"""`on_agent: true` on `server_files:` and `generate:` entries: the file goes to the agent, not the app
nodes, for a reader deployed `IN ${SOURCE_GROUP}`. Hermetic: docker calls are recorded, not run."""
import inspect
import textwrap
from pathlib import Path
from types import SimpleNamespace

import pytest

from livetest import plugin, stack, striimfile
from livetest.manifest import AgentServerFile, ManifestError, _normalize_server_files, load_manifest

# The prefix is pinned for every test here: `stack` reads SLT_STACK_PREFIX from os.environ at call
# time, and a value set by the session (a checkout's .env) would otherwise differ from the one in
# force when this module was imported, so the expected name and the code's name would disagree.
_PREFIX = "t"
AGENT = stack.agent_container({"SLT_STACK_PREFIX": _PREFIX})


@pytest.fixture(autouse=True)
def _pinned_prefix(monkeypatch):
    monkeypatch.setenv("SLT_STACK_PREFIX", _PREFIX)
DOCKER = SimpleNamespace(mode="docker")
NATIVE = SimpleNamespace(mode="native")


def _recorder(stdout=""):
    calls = []

    def run(argv):
        calls.append(argv)
        return SimpleNamespace(returncode=0, stdout=stdout, stderr="")
    return run, calls


def _targets(calls):
    # The container each docker call reached: `docker exec <node> ...` or `docker cp <src> <node>:<dest>`.
    return [a[2] if a[1] == "exec" else a[3].split(":", 1)[0] for a in calls]


# ---- striimfile ---------------------------------------------------------------------------------

def test_place_on_agent_reaches_the_agent_only(tmp_path):
    src = tmp_path / "in.csv"
    src.write_text("a\n")
    run, calls = _recorder()
    striimfile.place_server_file(DOCKER, src, "/tmp/SLT_x/in.csv", run=run, on_agent=True)
    assert calls == [["docker", "exec", AGENT, "mkdir", "-p", "/tmp/SLT_x"],
                     ["docker", "cp", str(src), f"{AGENT}:/tmp/SLT_x/in.csv"]]


def test_place_by_default_reaches_the_app_nodes_as_before(tmp_path):
    src = tmp_path / "in.csv"
    src.write_text("a\n")
    run, calls = _recorder()
    striimfile.place_server_file(DOCKER, src, "/tmp/SLT_x/in.csv", run=run)
    nodes = stack.app_nodes()
    assert calls == ([["docker", "exec", n, "mkdir", "-p", "/tmp/SLT_x"] for n in nodes]
                     + [["docker", "cp", str(src), f"{n}:/tmp/SLT_x/in.csv"] for n in nodes])
    assert AGENT not in _targets(calls)


@pytest.mark.parametrize("call", [
    lambda run: striimfile.ensure_server_dir(DOCKER, "/tmp/SLT_x/in.csv", run=run, on_agent=True),
    lambda run: striimfile.clear_server_dir(DOCKER, "/tmp/SLT_x/in.csv", run=run, on_agent=True),
    lambda run: striimfile.read_server_files(DOCKER, "/tmp/SLT_x/rows.json", run=run, on_agent=True),
    lambda run: striimfile.clear_server_files(DOCKER, "/tmp/SLT_x/rows.json", run=run, on_agent=True),
    lambda run: striimfile.remove_agent_file(DOCKER, "/tmp/SLT_x/in.csv", run=run),
], ids=["ensure", "clear_dir", "read", "clear_files", "remove"])
def test_every_agent_call_reaches_the_agent_only(call):
    run, calls = _recorder()
    call(run)
    assert calls and set(_targets(calls)) == {AGENT}


def test_read_and_clear_on_agent_use_the_agent_listing():
    run, calls = _recorder(stdout="/tmp/SLT_x/rows.00.json\n")
    striimfile.clear_server_files(DOCKER, "/tmp/SLT_x/rows.json", run=run, on_agent=True)
    assert calls[-1] == ["docker", "exec", AGENT, "sh", "-c", "rm -f -- /tmp/SLT_x/rows.00.json"]


def test_remove_agent_file_removes_the_exact_path():
    run, calls = _recorder()
    striimfile.remove_agent_file(DOCKER, "/tmp/SLT_x/in.csv", run=run)
    assert calls == [["docker", "exec", AGENT, "rm", "-f", "--", "/tmp/SLT_x/in.csv"]]


def test_remove_agent_file_raises_on_a_failed_rm():
    def run(argv):
        return SimpleNamespace(returncode=1, stdout="", stderr="no such container")
    with pytest.raises(striimfile.StriimFileError, match="no such container"):
        striimfile.remove_agent_file(DOCKER, "/tmp/SLT_x/in.csv", run=run)


@pytest.mark.parametrize("call", [
    lambda: striimfile.place_server_file(NATIVE, "x", "/tmp/SLT_x/in.csv", on_agent=True),
    lambda: striimfile.ensure_server_dir(NATIVE, "/tmp/SLT_x/in.csv", on_agent=True),
    lambda: striimfile.read_server_files(NATIVE, "/tmp/SLT_x/rows.json", on_agent=True),
    lambda: striimfile.clear_server_files(NATIVE, "/tmp/SLT_x/rows.json", on_agent=True),
    lambda: striimfile.clear_server_dir(NATIVE, "/tmp/SLT_x/in.csv", on_agent=True),
    lambda: striimfile.remove_agent_file(NATIVE, "/tmp/SLT_x/in.csv"),
])
def test_on_agent_needs_the_docker_cluster(call, tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    with pytest.raises(striimfile.StriimFileError, match="on_agent: .*docker cluster"):
        call()


def test_agent_calls_follow_the_stack_prefix(monkeypatch):
    monkeypatch.setenv("SLT_STACK_PREFIX", "alt")
    run, calls = _recorder()
    striimfile.ensure_server_dir(DOCKER, "/tmp/SLT_x/in.csv", run=run, on_agent=True)
    assert _targets(calls) == ["alt-slt-agent"]


# ---- manifest -----------------------------------------------------------------------------------

def _case(tmp_path, body, files=("app.tql", "in.csv", "workload.yaml")):
    d = tmp_path / "case"
    d.mkdir(exist_ok=True)
    for f in files:
        (d / f).write_text("x\n")
    (d / "test.yaml").write_text("name: c\npurpose: p\ntql: app.tql\n" + textwrap.dedent(body))
    return d / "test.yaml"


def test_server_files_on_agent_parses_on_a_cluster_case(tmp_path):
    m = load_manifest(_case(tmp_path, """\
        topology: cluster
        server_files:
          - {file: in.csv, dest: '/tmp/${NS}/in.csv', on_agent: true}
          - {file: in.csv, dest: '/tmp/${NS}/app.csv', on_agent: false}
          - {file: in.csv, dest: '/tmp/${NS}/plain.csv'}
        assert: {smoke: true}
        """))
    agent, off, plain = m.server_files
    assert agent == ("in.csv", "/tmp/${NS}/in.csv", "pre_deploy", False)
    assert isinstance(agent, AgentServerFile) and agent.on_agent
    _f, _d, _w, _l = agent                                   # unpacks as every other entry
    assert type(off) is tuple and type(plain) is tuple
    assert not getattr(off, "on_agent", False) and not getattr(plain, "on_agent", False)


def test_the_agent_alias_topology_is_accepted(tmp_path):
    m = load_manifest(_case(tmp_path, """\
        topology: agent
        server_files: [{file: in.csv, dest: '/tmp/${NS}/in.csv', on_agent: true}]
        assert: {smoke: true}
        """))
    assert m.server_files[0].on_agent


@pytest.mark.parametrize("key, entry", [
    ("server_files", "{file: in.csv, dest: '/tmp/${NS}/in.csv', on_agent: true}"),
    ("generate", "{kind: ggtrail, workload: workload.yaml, dest: '/tmp/${NS}/gg', on_agent: true}"),
])
@pytest.mark.parametrize("topology", ["", "topology: single\n"])
def test_on_agent_is_refused_without_an_agent_topology(tmp_path, key, entry, topology):
    with pytest.raises(ManifestError, match=rf"'{key}' on_agent: true needs 'topology: cluster'"):
        load_manifest(_case(tmp_path, f"{topology}{key}: [{entry}]\nassert: {{smoke: true}}\n"))


@pytest.mark.parametrize("key, entry", [
    ("server_files", "{file: in.csv, dest: '/tmp/${NS}/in.csv', on_agent: 'yes'}"),
    ("generate", "{kind: ggtrail, workload: workload.yaml, dest: /tmp/x, on_agent: 1}"),
])
def test_on_agent_must_be_a_bool(tmp_path, key, entry):
    with pytest.raises(ManifestError, match=rf"'{key}' on_agent must be true or false"):
        load_manifest(_case(tmp_path, f"topology: cluster\n{key}: [{entry}]\nassert: {{smoke: true}}\n"))


def test_on_agent_is_refused_with_load(tmp_path):
    with pytest.raises(ManifestError, match="on_agent: true cannot be combined with load"):
        load_manifest(_case(tmp_path, """\
            topology: cluster
            server_files: [{file: in.csv, dest: x.jar, load: op, on_agent: true}]
            assert: {smoke: true}
            """))


def test_on_agent_is_refused_in_a_lifecycle_case():
    with pytest.raises(ManifestError, match="not supported in a lifecycle case"):
        _normalize_server_files([{"file": "in.csv", "dest": "/x/in.csv", "on_agent": True}],
                                "t.yaml", topology="cluster", lifecycle=True)


def test_generate_on_agent_is_carried_only_when_set(tmp_path):
    m = load_manifest(_case(tmp_path, """\
        topology: cluster
        generate:
          - {kind: ggtrail, workload: workload.yaml, dest: '/tmp/${NS}/a', on_agent: true}
          - {kind: ggtrail, workload: workload.yaml, dest: '/tmp/${NS}/b', on_agent: false}
          - {kind: ggtrail, workload: workload.yaml, dest: '/tmp/${NS}/c'}
        assert: {smoke: true}
        """))
    a, b, c = m.generate_specs
    assert a["on_agent"] is True
    assert "on_agent" not in b and "on_agent" not in c
    assert set(c) == {"kind", "workload", "dest", "when"}


# ---- runner -------------------------------------------------------------------------------------

def test_generate_on_agent_places_on_the_agent(tmp_path, monkeypatch):
    calls = []

    def gen(workload, out_dir):
        f = Path(out_dir) / "rt000000"
        f.write_bytes(b"t")
        return {"trail_files": [f], "def_file": None}
    monkeypatch.setattr(plugin, "GENERATORS", {"fake": gen})
    monkeypatch.setattr(plugin, "ensure_server_dir", lambda ctx, dest, **kw: calls.append(("ensure", dest, kw)))
    monkeypatch.setattr(plugin, "place_server_file",
                        lambda ctx, src, dest, **kw: calls.append(("place", dest, kw)))
    m = SimpleNamespace(name="c", generate_specs=[
        {"kind": "fake", "workload": tmp_path, "dest": "/tmp/${NS}/a", "when": "post_start", "on_agent": True},
        {"kind": "fake", "workload": tmp_path, "dest": "/tmp/${NS}/b", "when": "post_start"}])
    plugin._ensure_generate_dirs(m, {"NS": "n"}, DOCKER)
    plugin._run_generate_specs(m, "post_start", {"NS": "n"}, DOCKER)
    assert calls == [("ensure", "/tmp/n/a/.keep", {"on_agent": True}), ("ensure", "/tmp/n/b/.keep", {}),
                     ("ensure", "/tmp/n/a/rt000000", {"on_agent": True}),
                     ("place", "/tmp/n/a/rt000000", {"on_agent": True}),
                     ("ensure", "/tmp/n/b/rt000000", {}), ("place", "/tmp/n/b/rt000000", {})]


def test_runtest_routes_agent_entries_to_the_agent():
    # The setup reset, the pre_deploy placement and the post_start drop each read the entry's
    # on_agent; the ledger claim stays for app-node entries only.
    src = inspect.getsource(plugin.LiveItem._runtest)
    reset = src.index('if getattr(_entry, "on_agent", False):')
    assert src.index("remove_agent_file(ctx, render(_dest, tokens))", reset) < \
        src.index('ledger.claim_exact_file(ctx, render(_dest, tokens), "server-file")', reset)
    assert "ensure_server_dir(ctx, _rdest, **_on_agent)" in src
    assert "place_server_file(ctx, _staged, _rdest, **_on_agent)" in src
    assert '**_agent_kw(getattr(_entry, "on_agent", False)))' in src
    assert plugin._agent_kw(False) == {} and plugin._agent_kw(True) == {"on_agent": True}
