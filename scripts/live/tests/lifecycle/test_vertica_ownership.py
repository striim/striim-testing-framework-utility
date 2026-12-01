"""Vertica tables in the ownership ledger (vertica-table), through a real VerticaAdmin on a fake catalog."""
import re
from types import SimpleNamespace

import pytest

from livetest import ownership, runident
from livetest.verticaadmin import VerticaAdmin


class Catalog:
    """One Vertica database: {schema: set(tables)}, driven by the SQL VerticaAdmin sends."""

    def __init__(self, **schemas):
        self.schemas = {k: set(v) for k, v in schemas.items()}
        self.executed = []

    def connect(self, host, port, database, user, password, **kw):
        rows = []

        def execute(sql, params=None):
            self.executed.append(sql)
            rows[:] = [(1,)]
            if sql.startswith("SELECT table_name FROM v_catalog.tables"):
                rows[:] = [(t,) for t in sorted(self.schemas.get(params["s"].lower(), ()))]
                return
            m = re.match(r"(?i)DROP TABLE IF EXISTS (\w+)\.([\w$]+)", sql)
            if m:
                self.schemas.get(m[1].lower(), set()).discard(m[2].lower())
                return
            m = re.match(r'(?i)CREATE TABLE (?:(\w+)\.)?"?([\w$]+)', sql)
            if m:
                self.schemas.setdefault((m[1] or user).lower(), set()).add(m[2].lower())
            if sql.startswith("FAIL"):
                raise RuntimeError("file failed")

        cur = SimpleNamespace(execute=execute, fetchall=lambda: list(rows), description=[("A",)])
        return SimpleNamespace(cursor=lambda: cur, close=lambda: None)


def _dsn(host="h"):
    return {"host": host, "port": 5433, "dbname": "sltdb", "admin_user": "dbadmin", "admin_password": "pw",
            "source_user": "qasource", "source_password": "pw", "source_schema": "qasource",
            "target_user": "qatarget", "target_password": "pw", "target_schema": "qatarget"}


def _admins(cat, route="vertica-target", host="h"):
    role = "target" if route.endswith("target") else "source"
    return {route: {"admin": VerticaAdmin(_dsn(host), connect=cat.connect, role=role)}}


def _ledger(tmp_path, attempt="abcd1234"):
    ident = runident.derive("vertica", {"SLT_RUN_EPOCH": "run"}, attempt=attempt)
    return ownership.Ledger(tmp_path / "ledger.json", ident, {"entries": [], "bindings": {}}, env={})


def _ddl(led, admins, sqls, route="vertica-target"):
    """Run each SQL as one DDL file through VerticaAdmin.run_sql."""
    led.run_ddl_files([(route, f"f{i}.sql") for i in range(len(sqls))], admins=admins, tokens={},
                      render_file=lambda f: sqls[int(f[1:-4])],
                      run_one=lambda db, f: admins[db]["admin"].run_sql(sqls[int(f[1:-4])]))


@pytest.mark.parametrize("route", ownership.VERTICA_ROUTES)
def test_tables_acquired_confirmed_and_dropped_by_cleanup(tmp_path, route):
    cat = Catalog(qatarget={"keep_me"}, qasource={"keep_me"})
    admins = _admins(cat, route)
    led = _ledger(tmp_path)
    schema = "qatarget" if route.endswith("target") else "qasource"
    _ddl(led, admins, [f"DROP TABLE IF EXISTS {schema}.T1_rows; CREATE TABLE {schema}.T1_rows (id INT);"
                       f"CREATE TABLE \"T1_Mark$\" (id INT);"], route)
    assert {e["name"]: e["state"] for e in led.entries} == {f"{schema}.t1_rows": "confirmed",
                                                            f"{schema}.t1_mark$": "confirmed"}
    assert led.owns("vertica-table", route, f"{schema}.t1_rows")
    assert not led.owns("vertica-table", "vertica-eon-target" if route == "vertica-target" else "vertica-target",
                        f"{schema}.t1_rows")
    result = led.cleanup(client=None, admins=admins, ctx=None, tokens={})
    assert result.status == "ok" and result.verified is True, result.gaps
    assert cat.schemas[schema] == {"keep_me"}
    assert f"DROP TABLE IF EXISTS {schema}.t1_rows CASCADE" in cat.executed
    assert "pw" not in str(led.doc["bindings"])


def test_preexisting_table_is_a_collision_refused_before_the_file_runs(tmp_path):
    cat = Catalog(qatarget={"t1_rows"})
    led = _ledger(tmp_path)
    with pytest.raises(ownership.OwnershipError, match="collision:vertica-table:qatarget.t1_rows"):
        led.run_ddl_files([("vertica-target", "f.sql")], admins=_admins(cat), tokens={},
                          render_file=lambda f: "DROP TABLE IF EXISTS T1_ROWS; CREATE TABLE T1_ROWS (id INT);",
                          run_one=lambda *a: pytest.fail("must not run"))
    assert led.entries == [] and cat.schemas["qatarget"] == {"t1_rows"}


def test_a_later_file_of_the_same_attempt_may_recreate_its_own_table(tmp_path):
    cat = Catalog(qatarget=set())
    admins = _admins(cat)
    led = _ledger(tmp_path)
    sql = "DROP TABLE IF EXISTS qatarget.t1_rows; CREATE TABLE qatarget.t1_rows (id INT);"
    _ddl(led, admins, [sql, sql])
    assert [(e["name"], e["state"]) for e in led.entries] == [("qatarget.t1_rows", "confirmed")]


def test_a_prior_attempts_table_is_still_a_collision(tmp_path):
    cat = Catalog(qatarget=set())
    admins = _admins(cat)
    sql = "CREATE TABLE t1_rows (id INT);"
    first = _ledger(tmp_path / "a")
    _ddl(first, admins, [sql])
    led = _ledger(tmp_path / "b", attempt="ffff0000")
    led.doc["entries"] = [dict(e) for e in first.entries]
    with pytest.raises(ownership.OwnershipError, match="collision:vertica-table"):
        _ddl(led, admins, [sql])


@pytest.mark.parametrize("name", ["public.t1_rows", "qasource.t1_rows", "sltdb.qatarget.t1_rows"])
def test_a_table_outside_the_routes_schema_or_unsafe_is_refused_before_the_file_runs(tmp_path, name):
    led = _ledger(tmp_path)
    with pytest.raises(ownership.OwnershipError, match="unsupported-resource|unsafe vertica table name"):
        led.run_ddl_files([("vertica-target", "f.sql")], admins=_admins(Catalog()), tokens={},
                          render_file=lambda f: f"CREATE TABLE {name} (id INT);",
                          run_one=lambda *a: pytest.fail("must not run"))
    assert led.entries == []


def test_failed_file_keeps_only_the_tables_it_created_and_raises(tmp_path):
    cat = Catalog(qatarget=set())
    admins = _admins(cat)
    led = _ledger(tmp_path)
    with pytest.raises(RuntimeError, match="file failed"):
        _ddl(led, admins, ["CREATE TABLE t1_a (id INT); FAIL; CREATE TABLE t1_b (id INT);"])
    assert [(e["name"], e["state"]) for e in led.entries] == [("qatarget.t1_a", "confirmed")]


def test_views_and_admin_routes_stay_gaps(tmp_path):
    cat = Catalog(qatarget=set())
    admins = {**_admins(cat), "vertica-admin": {"admin": VerticaAdmin(_dsn(), connect=cat.connect, role="admin")}}
    led = _ledger(tmp_path)
    led.run_ddl_files([("vertica-target", "v.sql"), ("vertica-admin", "a.sql")], admins=admins, tokens={},
                      render_file=lambda f: ("CREATE TABLE t1_r (id INT); CREATE VIEW t1_v AS SELECT 1;"
                                             if f == "v.sql" else "GRANT CREATE ON SCHEMA public TO qatarget;"),
                      run_one=lambda db, f: admins[db]["admin"].run_sql(
                          "CREATE TABLE t1_r (id INT)" if f == "v.sql" else "SELECT 1"))
    assert [e["name"] for e in led.entries] == ["qatarget.t1_r"]
    assert any(g.startswith("vertica-objects vertica-target: what v.sql creates") for g in led.gaps)
    assert any(g.startswith("engine-tables vertica-admin: the tables of a.sql are not acquired") for g in led.gaps)


def test_target_problem_refuses_a_prior_attempt_and_a_changed_route(tmp_path):
    # Reached by reset and replay only; the current attempt's cleanup does not check the binding.
    cat = Catalog(qatarget=set())
    led = _ledger(tmp_path)
    led.bind(_admins(cat), None)
    _ddl(led, _admins(cat), ["CREATE TABLE t1_r (id INT);"])
    entry = led.entries[0]
    same = ownership.snapshot_targets(_admins(cat), None)
    assert led.target_problem(entry, same) is None
    moved = ownership.snapshot_targets(_admins(cat, host="elsewhere"), None)
    assert "changed or is not bound" in led.target_problem(entry, moved)
    assert "changed or is not bound" in led.target_problem(entry, ownership.snapshot_targets({}, None))
    later = _ledger(tmp_path / "later", attempt="ffff0000")
    later.doc["bindings"] = dict(led.doc["bindings"])
    assert "prior-attempt" in later.target_problem(entry, same)


def test_delete_refuses_an_entry_outside_the_routes_schema(tmp_path):
    cat = Catalog(qasource={"t1_r"})
    led = _ledger(tmp_path)
    entry = led.add("vertica-table", "qasource.t1_r", "vertica-target", "confirmed")
    with pytest.raises(ownership.OwnershipError):
        led._delete(entry, client=None, admins=_admins(cat), ctx=None, tokens={})
    assert cat.schemas["qasource"] == {"t1_r"}


def test_comments_literals_and_grant_create_are_not_creates(tmp_path):
    cat = Catalog(qatarget={"t1_old"})
    admins = _admins(cat)
    led = _ledger(tmp_path)
    sql = ("-- CREATE TABLE t1_old (id INT);\n/* CREATE VIEW t1_v AS SELECT 1; */\n"
           "GRANT CREATE ON SCHEMA qatarget TO qasource;\n"
           "CREATE TABLE t1_new AS SELECT table_name FROM v_catalog.tables WHERE table_name NOT ILIKE 'CREATE VIEW%';")
    led.run_ddl_files([("vertica-target", "f.sql")], admins=admins, tokens={}, render_file=lambda f: sql,
                      run_one=lambda db, f: admins[db]["admin"].run_sql("CREATE TABLE t1_new (id INT)"))
    assert [(e["name"], e["state"]) for e in led.entries] == [("qatarget.t1_new", "confirmed")]
    assert led.gaps == []


def test_database_qualified_name_is_refused_clearly(tmp_path):
    led = _ledger(tmp_path)
    with pytest.raises(ownership.OwnershipError, match="not database-qualified"):
        led.run_ddl_files([("vertica-target", "f.sql")], admins=_admins(Catalog()), tokens={},
                          render_file=lambda f: "CREATE TABLE sltdb.qatarget.t1_rows (id INT);",
                          run_one=lambda *a: pytest.fail("must not run"))
