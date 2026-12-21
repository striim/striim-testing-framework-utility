from types import SimpleNamespace

import pytest

from livetest import ownership, runident


def ledger(tmp_path):
    ident = runident.derive("sink", {"SLT_RUN_EPOCH": "run"}, attempt="abcd1234")
    return ownership.Ledger(tmp_path / "ledger.json", ident, {"entries": [], "bindings": {}})


def test_topic_collision_is_refused_before_clear(tmp_path):
    l = ledger(tmp_path)
    admin = SimpleNamespace(topic_exists=lambda name: True)
    with pytest.raises(ownership.OwnershipError, match="collision:kafka-topic"):
        l.acquire_topic(admin, "rows", lambda: pytest.fail("must not clear"))


def test_fresh_topic_is_confirmed(tmp_path):
    l = ledger(tmp_path)
    names = set()
    admin = SimpleNamespace(topic_exists=lambda name: name in names)
    l.acquire_topic(admin, "rows", lambda: names.add("rows"))
    assert l.owns("topic", "kafka", "rows")


def test_spanner_collision_is_refused_before_ddl(tmp_path):
    l = ledger(tmp_path)
    admin = SimpleNamespace(list_owned_tables=lambda: {"test_rows"})
    with pytest.raises(ownership.OwnershipError, match="collision:spanner-table"):
        l.run_ddl_files([("spanner-google", "ddl.sql")], admins={"spanner-google": {"admin": admin}},
            tokens={}, acquire_sinks=True, render_file=lambda name: "CREATE TABLE test_rows (id INT64) PRIMARY KEY(id);",
            run_one=lambda *a: pytest.fail("must not run ddl"))


@pytest.mark.parametrize("table", ["Orders_test", "public.test_rows", '"test_rows"'])
def test_spanner_postgres_unsupported_names_refuse_before_ddl(tmp_path, table):
    l = ledger(tmp_path)
    admin = SimpleNamespace(list_owned_tables=lambda: set())
    message = "schema qualification" if "." in table else "spanner-postgres.*unquoted lowercase"
    with pytest.raises(ownership.OwnershipError, match=message):
        l.run_ddl_files([("spanner-postgres", "ddl.sql")], admins={"spanner-postgres": {"admin": admin}},
            tokens={}, acquire_sinks=True, render_file=lambda name: f"CREATE TABLE {table} (id bigint PRIMARY KEY);",
            run_one=lambda *a: pytest.fail("invalid name must be refused before execution"))
    assert not l.entries


@pytest.mark.parametrize("route", ["spanner-google", "spanner-postgres"])
def test_spanner_qualified_name_refuses_before_ddl(tmp_path, route):
    l = ledger(tmp_path)
    admin = SimpleNamespace(list_owned_tables=lambda: set())
    with pytest.raises(ownership.OwnershipError, match="schema qualification"):
        l.run_ddl_files([(route, "ddl.sql")], admins={route: {"admin": admin}}, tokens={}, acquire_sinks=True,
            render_file=lambda name: "CREATE TABLE public.test_rows (id bigint PRIMARY KEY);",
            run_one=lambda *a: pytest.fail("qualified names cannot be confirmed by the bare-name catalog"))


@pytest.mark.parametrize("route", ["spanner-google", "spanner-postgres"])
def test_spanner_ddl_exact_read_and_verified_cleanup(tmp_path, route):
    from livetest import exactdata, inputs
    from livetest.manifest import load_manifest
    from livetest.spanneradmin import SpannerAdmin
    import yaml
    events, tables = [], set()
    class Snapshot:
        def __enter__(self): return self
        def __exit__(self, *a): pass
        def execute_sql(self, sql, **kw):
            if "information_schema.tables" in sql:
                events.append("inventory")
                rows, cols = [(t,) for t in tables], ["table_name"]
            else:
                assert "FROM test_rows" in sql
                events.append("read")
                rows, cols = [(1,)], ["id"]
            class Result(list): pass
            result = Result(rows)
            result.fields = [SimpleNamespace(name=c) for c in cols]
            return result
    class Database:
        def snapshot(self): return Snapshot()
        def update_ddl(self, statements):
            for sql in statements:
                if sql.startswith("DROP TABLE"):
                    events.append("drop")
                    tables.remove("test_rows")
                else:
                    events.append("create")
                    tables.add("test_rows")
            return SimpleNamespace(result=lambda timeout: None)
    admin = SpannerAdmin({"dialect": "postgresql" if route.endswith("postgres") else "google_standard_sql"}, database=Database())
    admins = {route: {"admin": admin}}
    l = ledger(tmp_path)
    ddl = ("CREATE TABLE test_rows (id bigint PRIMARY KEY);" if route == "spanner-postgres"
           else "CREATE TABLE test_rows (id INT64) PRIMARY KEY(id);")
    l.run_ddl_files([(route, "ddl.sql")], admins=admins, tokens={}, acquire_sinks=True,
        render_file=lambda name: ddl, run_one=lambda db, name: admin.run_sql(ddl))
    assert l.owns("spanner-table", route, "test_rows")
    (tmp_path / "app.tql").write_text("-- test app\n")
    (tmp_path / "rows.csv").write_text("id\n1\n")
    raw = {"name": "owned-spanner", "tql": "app.tql", "requires": ["spanner"], "exact": {"version": 1},
           "assert": {"data": [{"target": "test_rows", "db": route, "match": "rows.csv", "exact": {"columns": {"id": "integer"}}}]}}
    (tmp_path / "test.yaml").write_text(yaml.safe_dump(raw))
    m = load_manifest(tmp_path / "test.yaml")
    m.timeout = 0
    comparisons = []
    records = exactdata.assert_exact_data(admins, exactdata.partition(m.assert_["data"], m, "data")[1], m,
        tokens={}, owned=l.owns, lifecycle=True, inputs=inputs.snapshot(m, tmp_path / "test.yaml"), collector=comparisons)
    assert records[0]["status"] == "passed"
    assert comparisons[0]["equal"] is True and comparisons[0]["actual"]["owned"] is True
    entry = l.entries[0]
    l._delete(entry, client=None, admins=admins, ctx=None, tokens={})
    assert l._verify(entry, client=None, admins=admins, ctx=None) is True
    assert events == ["inventory", "create", "inventory", "read", "drop", "inventory"]
    assert not tables


class _StreamDb:
    """A Spanner database fake with tables and change streams; ``events`` records each statement."""
    def __init__(self, tables=(), streams=(), fail_create=False):
        self.tables, self.streams, self.events, self.fail_create = set(tables), set(streams), [], fail_create
        self.stream_defs = {}

    def snapshot(self):
        db = self

        class Snapshot:
            def __enter__(self): return self
            def __exit__(self, *a): pass
            def execute_sql(self, sql, **kw):
                if "information_schema.change_streams" in sql:
                    rows, cols = [(s,) for s in db.streams], ["change_stream_name"]
                else:
                    assert "information_schema.tables" in sql
                    rows, cols = [(t,) for t in db.tables], ["table_name"]
                class Result(list): pass
                result = Result(rows)
                result.fields = [SimpleNamespace(name=c) for c in cols]
                return result
        return Snapshot()

    def update_ddl(self, statements):
        for sql in statements:
            self.events.append(sql)
            words = sql.split()
            if sql.startswith("DROP CHANGE STREAM"):
                self.streams.remove(words[3])
            elif sql.startswith("DROP TABLE"):
                # Spanner refuses to drop a table a change stream names explicitly.
                if any(f"FOR {words[2]}" in d for s, d in self.stream_defs.items() if s in self.streams):
                    raise RuntimeError(f"table {words[2]} is tracked by a change stream")
                self.tables.remove(words[2])
            elif self.fail_create:
                raise RuntimeError("DDL refused")
            elif sql.startswith("CREATE CHANGE STREAM"):
                name = words[6] if "IF NOT EXISTS" in sql else words[3]
                self.streams.add(name)
                self.stream_defs[name] = sql
            else:
                self.tables.add(words[2])
        return SimpleNamespace(result=lambda timeout: None)


def _stream_admin(db, route="spanner-google"):
    from livetest.spanneradmin import SpannerAdmin
    dialect = "postgresql" if route.endswith("postgres") else "google_standard_sql"
    return SpannerAdmin({"dialect": dialect}, database=db)


def _run_stream_ddl(l, admin, ddl, route="spanner-google"):
    l.run_ddl_files([(route, "ddl.sql")], admins={route: {"admin": admin}}, tokens={}, acquire_sinks=True,
                    render_file=lambda name: ddl, run_one=lambda db, name: admin.run_sql(ddl))


def test_change_stream_is_cleaned_before_its_table():
    assert ownership.CLEANUP_ORDER.index("spanner-change-stream") < ownership.CLEANUP_ORDER.index("spanner-table")


@pytest.mark.parametrize("route", ["spanner-google", "spanner-postgres"])
def test_change_stream_is_acquired_dropped_first_and_verified(tmp_path, route):
    l = ledger(tmp_path)
    tid = l.ident.tid
    db = _StreamDb()
    admin = _stream_admin(db, route)
    if route == "spanner-postgres":
        ddl = (f"CREATE TABLE {tid}rows (id bigint PRIMARY KEY);\n"
               f"-- CREATE CHANGE STREAM not_ours FOR ALL in a comment is not acquired\n"
               f"CREATE CHANGE STREAM IF NOT EXISTS {tid}stream FOR {tid}rows;")
    else:
        ddl = (f"CREATE TABLE {tid}Rows (id INT64) PRIMARY KEY(id);\n"
               f"CREATE CHANGE STREAM {tid}Stream FOR {tid}Rows OPTIONS (value_capture_type = 'NEW_ROW');")
    _run_stream_ddl(l, admin, ddl, route)
    stream = f"{tid}stream" if route == "spanner-postgres" else f"{tid}Stream"
    table = f"{tid}rows" if route == "spanner-postgres" else f"{tid}Rows"
    assert [(e["kind"], e["name"], e["db"], e["state"]) for e in l.entries] == [
        ("spanner-table", table, route, "confirmed"), ("spanner-change-stream", stream, route, "confirmed")]
    result = l.cleanup(client=None, admins={route: {"admin": admin}}, ctx=None, tokens={})
    assert result.status == "ok", result.detail
    drops = [e for e in db.events if e.startswith("DROP")]
    assert drops == [f"DROP CHANGE STREAM {stream}", f"DROP TABLE {table}"]
    assert {(e["kind"], e["state"]) for e in result.owned} == {
        ("spanner-table", "verified-absent"), ("spanner-change-stream", "verified-absent")}
    assert not db.streams and not db.tables


def test_change_stream_collision_is_refused_before_ddl(tmp_path):
    l = ledger(tmp_path)
    tid = l.ident.tid
    db = _StreamDb(streams={f"{tid}STREAM"})       # GoogleSQL names are case-insensitive
    admin = _stream_admin(db)
    with pytest.raises(ownership.OwnershipError, match="collision:spanner-change-stream"):
        l.run_ddl_files([("spanner-google", "ddl.sql")], admins={"spanner-google": {"admin": admin}}, tokens={},
                        acquire_sinks=True, render_file=lambda name: f"CREATE CHANGE STREAM IF NOT EXISTS {tid}Stream FOR ALL;",
                        run_one=lambda *a: pytest.fail("must not run ddl"))
    assert not l.entries


@pytest.mark.parametrize("route,name,message", [
    ("spanner-google", "SharedStream", "case prefix"),
    ("spanner-google", "other.{tid}Stream", "schema qualification"),
    ("spanner-postgres", "{tid}Stream", "unquoted lowercase"),
    ("spanner-postgres", '"{tid}stream"', "unquoted lowercase"),
])
def test_change_stream_unsupported_names_refuse_before_ddl(tmp_path, route, name, message):
    l = ledger(tmp_path)
    name = name.format(tid=l.ident.tid)
    admin = _stream_admin(_StreamDb(), route)
    with pytest.raises(ownership.OwnershipError, match=message):
        l.run_ddl_files([(route, "ddl.sql")], admins={route: {"admin": admin}}, tokens={}, acquire_sinks=True,
                        render_file=lambda f: f"CREATE CHANGE STREAM {name} FOR ALL;",
                        run_one=lambda *a: pytest.fail("refused before execution"))
    assert not l.entries


def test_change_stream_not_created_is_not_recorded(tmp_path):
    l = ledger(tmp_path)
    admin = _stream_admin(_StreamDb(fail_create=True))
    with pytest.raises(RuntimeError, match="DDL refused"):
        _run_stream_ddl(l, admin, f"CREATE CHANGE STREAM {l.ident.tid}Stream FOR ALL;")
    assert not l.entries


def test_prior_attempt_change_stream_is_a_named_gap_not_a_delete(tmp_path):
    l = ledger(tmp_path)
    tid = l.ident.tid
    db = _StreamDb()
    admin = _stream_admin(db)
    _run_stream_ddl(l, admin, f"CREATE TABLE {tid}Rows (id INT64) PRIMARY KEY(id);\n"
                              f"CREATE CHANGE STREAM {tid}Stream FOR {tid}Rows;")
    l.bind({"spanner-google": {"admin": admin}}, None)
    for e in l.entries:
        e["attempt"] = "earlier"
    l.doc["bindings"]["earlier"] = l.doc["bindings"][l.ident.attempt]
    now = ownership.snapshot_targets({"spanner-google": {"admin": admin}}, None)
    stream = next(e for e in l.entries if e["kind"] == "spanner-change-stream")
    assert "backend incarnation unverified" in l.target_problem(stream, now)
    l._delete_all([e for e in l.entries], None, lambda e: {"client": None, "admins": {}, "ctx": None}, {},
                  check=lambda e: l.target_problem(e, now))
    assert not any(e.startswith("DROP") for e in db.events)
    assert [g.split(":")[0] for g in l.gaps] == [f"spanner-change-stream {tid}Stream", f"spanner-table {tid}Rows"]
