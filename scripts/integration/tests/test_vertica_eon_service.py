"""The integration tier's vertica-eon and minio service definitions, hermetically: tokens,
overrides, depends_on, and the values compose.yaml, entrypoint.sh and service.yaml must agree on.
Mirrors test_vertica_service.py and scripts/live/tests/test_vertica_eon_service.py for this tier."""
import re
import subprocess
from pathlib import Path

import yaml

from inttest import dbroutes
from inttest import services as services_mod
from inttest import tokens as tokens_mod

SERVICES = Path(__file__).resolve().parents[1] / "services"
EON = SERVICES / "vertica-eon"
MINIO = SERVICES / "minio"
IMAGE = EON / "images" / "vertica-eon"
LIVE = Path(__file__).resolve().parents[2] / "live" / "services"
LIVE_IMAGE = LIVE / "vertica-eon" / "images" / "vertica-eon"


def _compose(d: Path) -> dict:
    return yaml.safe_load((d / "compose.yaml").read_text())


def _node(n: int) -> dict:
    return _compose(EON)["services"][f"int-vertica-eon-{n}"]


def _defaults(d: Path = EON) -> dict:
    return yaml.safe_load((d / "service.yaml").read_text())["docker_defaults"]


def _entrypoint(image: Path = IMAGE) -> str:
    return (image / "entrypoint.sh").read_text()


def _entrypoint_var(name: str) -> str:
    m = re.search(rf"^{name}=(\S+)$", _entrypoint(), re.MULTILINE)
    assert m, f"entrypoint.sh must define {name}=<value>"
    return m.group(1)


def _bash(expr: str, env: dict) -> str:
    """A compose ${...} expression, rendered the way compose does (the forms used are bash's too)."""
    return subprocess.check_output(["bash", "-c", f'printf "%s" "{expr}"'], env=env, text=True)


def test_both_are_builtin_services():
    assert {"vertica-eon", "minio"} <= services_mod.supported_services()


def test_vertica_eon_depends_on_minio():
    assert services_mod.dependencies("vertica-eon") == ["minio"]
    assert services_mod.dependencies("minio") == []
    assert services_mod.with_dependencies(["postgres", "vertica-eon"]) == ["postgres", "minio", "vertica-eon"]
    assert services_mod.with_dependencies(["minio", "vertica-eon"]) == ["minio", "vertica-eon"]


def test_docker_default_tokens():
    t = tokens_mod.service_tokens("vertica-eon", env={})
    assert t["VERTICA_EON_URL"] == "jdbc:vertica://localhost:15435/intdb"
    assert t["VERTICA_EON_SECONDARY_URL"] == "jdbc:vertica://localhost:15436/intdb"
    assert (t["VERTICA_EON_HOST"], t["VERTICA_EON_PORT"], t["VERTICA_EON_SECONDARY_PORT"]) == (
        "localhost", "15435", "15436")
    assert (t["VERTICA_EON_ADMIN_USER"], t["VERTICA_EON_ADMIN_PASSWORD"]) == ("dbadmin", "striim")
    assert (t["VERTICA_EON_SOURCE_USER"], t["VERTICA_EON_SOURCE_SCHEMA"]) == ("qasource", "qasource")
    assert (t["VERTICA_EON_TARGET_USER"], t["VERTICA_EON_TARGET_SCHEMA"]) == ("qatarget", "qatarget")


def test_the_live_tiers_tokens_are_all_provided():
    live = yaml.safe_load((LIVE / "vertica-eon" / "service.yaml").read_text())["provides"]
    ours = yaml.safe_load((EON / "service.yaml").read_text())["provides"]
    assert set(live) <= set(ours)


def test_remapped_host_ports_move_the_client():
    t = tokens_mod.service_tokens("vertica-eon", env={"INT_VERTICA_EON_HOST_PORT": "16435",
                                                      "INT_VERTICA_EON_SECONDARY_HOST_PORT": "16436"})
    assert (t["VERTICA_EON_PORT"], t["VERTICA_EON_SECONDARY_PORT"]) == ("16435", "16436")


def test_live_env_wins():
    env = {"INT_VERTICA_EON_HOST": "eonhost", "INT_VERTICA_EON_PORT": "5433",
           "INT_VERTICA_EON_SECONDARY_PORT": "5434", "INT_VERTICA_EON_DB": "custdb"}
    t = tokens_mod.service_tokens("vertica-eon", env=env)
    assert t["VERTICA_EON_URL"] == "jdbc:vertica://eonhost:5433/custdb"
    assert t["VERTICA_EON_SECONDARY_URL"] == "jdbc:vertica://eonhost:5434/custdb"


def test_the_routes_resolve_against_its_tokens():
    t = tokens_mod.service_tokens("vertica-eon", env={})
    p = dbroutes.connection_params("vertica-eon-target", t)
    assert (p["host"], str(p["port"]), p["dbname"], p["user"], p["schema"]) == (
        "localhost", "15435", "intdb", "qatarget", "qatarget")
    assert dbroutes.connection_params("vertica-eon-source", t)["user"] == "qasource"


def test_minio_tokens():
    t = tokens_mod.service_tokens("minio", env={"INT_MINIO_HOST_PORT": "19999"})
    assert t["MINIO_ENDPOINT"] == "http://localhost:19999"
    assert (t["MINIO_ACCESS_KEY"], t["MINIO_SECRET_KEY"]) == ("minioadmin", "minioadmin-test")
    assert tokens_mod.service_tokens("minio", env={})["MINIO_PORT"] == "19100"


# ---- compose, entrypoint and the live tier's copy agree ----------------------------------------

def test_published_ports_match_service_defaults():
    d = _defaults()
    assert f"${{SLT_BIND_ADDRESS:-0.0.0.0}}:${{INT_VERTICA_EON_HOST_PORT:-{d['port']}}}:5433" in _node(1)["ports"]
    assert (f"${{SLT_BIND_ADDRESS:-0.0.0.0}}:${{INT_VERTICA_EON_SECONDARY_HOST_PORT:-{d['secondary_port']}}}:5433"
            in _node(2)["ports"])
    m = _compose(MINIO)["services"]["int-minio"]
    assert f"${{SLT_BIND_ADDRESS:-0.0.0.0}}:${{INT_MINIO_HOST_PORT:-{_defaults(MINIO)['port']}}}:9000" in m["ports"]


def test_host_ports_and_subnet_are_distinct_from_the_live_tier():
    ours = {str(v) for d in (EON, MINIO) for k, v in _defaults(d).items() if k.endswith("port")}
    others = set()
    for tier in ("live", "integration"):
        for f in (SERVICES.parents[1] / tier / "services").glob("*/service.yaml"):
            if f.parent in (EON, MINIO):
                continue
            raw = yaml.safe_load(f.read_text()) or {}
            others |= {str(v) for k, v in (raw.get("docker_defaults") or {}).items() if k.endswith("port")}
    assert ours == {"15435", "15436", "19100"} and not ours & others
    subnet = _compose(EON)["networks"]["int-vertica-eon-net"]["ipam"]["config"][0]["subnet"]
    live = yaml.safe_load((LIVE / "vertica-eon" / "compose.yaml").read_text())
    live_subnet = live["networks"]["slt-vertica-eon-net"]["ipam"]["config"][0]["subnet"]
    assert _bash(subnet, {}) == "172.16.240.0/24" != _bash(live_subnet, {})


def test_names_follow_the_stack_prefix():
    for n in (1, 2):
        svc = _node(n)
        assert svc["container_name"] == svc["hostname"] == f"${{INT_STACK_PREFIX:+${{INT_STACK_PREFIX}}-}}int-vertica-eon-{n}"
    env = _node(1)["environment"]
    assert _bash(env["EON_PRIMARY_HOST"], {"INT_STACK_PREFIX": "ec"}) == "ec-int-vertica-eon-1"
    assert _bash(env["EON_SECONDARY_HOST"], {}) == "int-vertica-eon-2"
    assert services_mod.declared_containers([EON / "compose.yaml"], env={"INT_STACK_PREFIX": "ec"})[:2] == [
        "ec-int-vertica-eon-2", "ec-int-vertica-eon-1"]
    assert services_mod.declared_containers([MINIO / "compose.yaml"], env={}) == ["int-minio"]


def test_node_ips_come_from_one_subnet_setting():
    ips = [_node(n)["networks"]["int-vertica-eon-net"]["ipv4_address"] for n in (1, 2)]
    cert_ips = _node(1)["environment"]["EON_CERT_IPS"]
    for env, base in (({}, "172.16.240"), ({"INT_VERTICA_EON_SUBNET": "172.16.241"}, "172.16.241")):
        assert [_bash(ip, env) for ip in ips] == [f"{base}.11", f"{base}.12"]
        assert _bash(cert_ips, env) == f"{base}.11 {base}.12"


def test_s3_endpoint_follows_the_minio_port_and_credentials():
    env = _node(1)["environment"]
    assert _bash(env["EON_S3_ENDPOINT"], {"INT_MINIO_HOST_PORT": "19999"}) == "host.docker.internal:19999"
    assert _bash(env["EON_S3_ENDPOINT"], {}) == f"host.docker.internal:{_defaults(MINIO)['port']}"
    m = _compose(MINIO)["services"]["int-minio"]["environment"]
    assert (env["EON_S3_ACCESS_KEY"], env["EON_S3_SECRET_KEY"]) == (m["MINIO_ROOT_USER"], m["MINIO_ROOT_PASSWORD"])
    assert (_defaults(MINIO)["access_key"], _defaults(MINIO)["secret_key"]) == (
        m["MINIO_ROOT_USER"], m["MINIO_ROOT_PASSWORD"])


def test_healthcheck_marker_and_database_match_entrypoint_and_defaults():
    d = _defaults()
    assert _entrypoint_var("DB") == d["dbname"] == "intdb"
    assert _entrypoint_var("PASSWORD") == d["admin_password"]
    for n in (1, 2):
        test = _node(n)["healthcheck"]["test"][1]
        assert _entrypoint_var("DONE_MARKER") in test
        assert f"-d {d['dbname']}" in test and "-U qasource" in test


def test_compose_differs_from_the_live_tiers_copy_only_by_names_and_defaults():
    def normalise(text: str) -> list:
        text = re.sub(r"(SLT|INT)_STACK_PREFIX", "<prefix>", text)
        text = re.sub(r"(SLT|INT)_(VERTICA_EON|MINIO)_", r"<tier>_\2_", text)
        text = text.replace("slt-vertica-eon", "<name>").replace("int-vertica-eon", "<name>")
        text = text.replace(".slt-init-done", "<marker>").replace(".int-init-done", "<marker>")
        text = re.sub(r"-d (slt|int)db", "-d <db>", text)
        text = re.sub(r":-(25433|15435|25434|15436|19000|19100|172\.16\.250|172\.16\.240)\}", ":-<default>}", text)
        return [ln for ln in text.splitlines() if ln.strip() and not ln.lstrip().startswith("#")]

    assert normalise((EON / "compose.yaml").read_text()) == normalise((LIVE / "vertica-eon" / "compose.yaml").read_text())


def test_image_differs_from_the_live_tiers_copy_only_by_names():
    for f in ("init.sql", "s3-mkbucket.py"):
        assert (IMAGE / f).read_text() == (LIVE_IMAGE / f).read_text()

    def normalise(text: str) -> str:
        text = text.replace("slt-vertica-eon", "<name>").replace("int-vertica-eon", "<name>")
        text = text.replace(".slt-init-done", "<marker>").replace(".int-init-done", "<marker>")
        text = text.replace("livetest.cli", "<cli>").replace("inttest.cli", "<cli>")
        return re.sub(r"^DB=\S+$", "DB=<db>", text, flags=re.MULTILINE)

    assert normalise(_entrypoint(IMAGE)) == normalise(_entrypoint(LIVE_IMAGE))
    ours = [ln for ln in (IMAGE / "Dockerfile").read_text().splitlines() if not ln.startswith("#")]
    live = [ln for ln in (LIVE_IMAGE / "Dockerfile").read_text().splitlines() if not ln.startswith("#")]
    assert ours == live


def test_the_profiles_pass_the_preflight():
    from inttest import resources
    for name in ("vertica-eon", "minio"):
        assert resources.select_profile(name).origin == SERVICES / name
