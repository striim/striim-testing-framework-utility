from __future__ import annotations
import os
import re
import json
import threading
import time
from livetest.sqlutil import coerce_cell, where_clause

# Spanner admin client — the Spanner counterpart to PgAdmin/OraAdmin, on the
# google-cloud-spanner client (which targets the emulator when SPANNER_EMULATOR_HOST
# is set). Bound to one database (a dialect); the live tier registers one admin per
# dialect (spanner-google -> GoogleSQL db, spanner-postgres -> PostgreSQL db).
# Used to bootstrap the instance + database, run target-table DDL, and read rows back
# for assertions. Reads the emulator directly from the host (localhost:9010).

_IDENT = re.compile(r"^[A-Za-z_][A-Za-z0-9_$#]*$")

def _check_table(table: str) -> str:
    parts = table.split(".")
    if not (1 <= len(parts) <= 2) or not all(_IDENT.match(p) for p in parts):
        raise ValueError(f"unsafe table name: {table!r}")
    return ".".join(parts)

def _split_ddl(sql: str) -> list[str]:
    # DDL script -> list of statements for update_ddl (no trailing ';', no comments).
    from livetest.sqlutil import split_sql_statements
    return split_sql_statements(sql)   # string-aware ';' split (shared util)

def _rows_to_dicts(field_names, rows) -> list[dict]:
    return [{c: coerce_cell(v) for c, v in zip(field_names, r)} for r in rows]

def _jsonify(v):
    # Normalize one column value from the Spanner client into a plain JSON-comparable value.
    # A JSON column arrives as JsonObject (dict subclass); serialize() yields correct text even
    # for a top-level array, which we json.loads back to a plain dict/list/scalar. NULL JSON
    # serializes to None. A native ARRAY<T> column arrives as a plain list; its elements are
    # normalized too, since ARRAY<JSON> / jsonb[] holds JsonObjects, and one wrapping an array or
    # a scalar would otherwise read as {}.
    if v is None:
        return None
    if isinstance(v, list):
        return [_jsonify(e) for e in v]
    ser = getattr(v, "serialize", None)
    if callable(ser):
        text = ser()
        return None if text is None else json.loads(text)
    return v

# Cache of google Clients by (project, emulator_host). A Client -- and every Database
# handed out by one -- owns gRPC channels that are never closed, and each channel burns
# fds (on macOS grpc polls, so every completion queue costs a wakeup pipe). Building one
# per call leaks until the process hits EMFILE ("Too many open files"), which surfaces as
# grpc core noise (completion_queue.cc / wakeup_fd_pipe.cc) rather than a Python error.
_CLIENTS: dict = {}
_ENV_LOCK = threading.Lock()


def _with_emulator_env(emulator: str, make):
    """``make()`` with SPANNER_EMULATOR_HOST set to ``emulator``, then the variable as it was.

    google-cloud-spanner's Client reads the variable once, in its constructor, and dials that
    emulator for its whole life. Setting it for the process (the old ``setdefault``) kept the first
    emulator for every later Client, so a worker that had reached the stack's emulator would build its
    own emulator's Client against the stack's (livetest.spanner_worker)."""
    with _ENV_LOCK:
        prior = os.environ.get("SPANNER_EMULATOR_HOST")
        os.environ["SPANNER_EMULATOR_HOST"] = emulator
        try:
            return make()
        finally:
            if prior is None:
                os.environ.pop("SPANNER_EMULATOR_HOST", None)
            else:
                os.environ["SPANNER_EMULATOR_HOST"] = prior

# The emulator's refusal of a schema change while another, or a read-write transaction, is in progress.
_CONCURRENT = "concurrent schema change operation or read-write transaction is already in progress"
DDL_RETRY_BUDGET_S = 120.0
TEARDOWN_DDL_RETRY_BUDGET_S = 30.0     # one teardown drop's retry budget
# One deadline for a whole drop_test_tables (its stream drops included): it runs inside one bounded call of
# ownership.CLEANUP_OP_S (60 s), so every drop, retry, sleep and per-attempt wait ends well before that.
TEARDOWN_DDL_DEADLINE_S = 45.0

class SpannerAdmin:
    # assertions/diff.py: count_rows counts what select_rows returns, so a diff may count first.
    diff_counts_rows = True

    def __init__(self, dsn: dict, database=None, client=None):
        # dsn: {project, instance, database, dialect, emulator_host}
        #   dialect: "google_standard_sql" | "postgresql"
        self.dsn = dsn
        self._database = database   # injectable google Database (query/ddl)
        self._client = client       # injectable google Client (ensure)
        self._db_cache = None       # memoized real Database (see _CLIENTS)

    # --- google client plumbing (skipped when fakes are injected) ---------------
    def _spanner_client(self):
        if self._client is not None:
            return self._client
        emulator = self.dsn["emulator_host"]
        key = (self.dsn["project"], emulator)
        if key not in _CLIENTS:
            from google.cloud import spanner
            _CLIENTS[key] = _with_emulator_env(emulator, lambda: spanner.Client(project=self.dsn["project"]))
        return _CLIENTS[key]

    def _db(self):
        if self._database is not None:
            return self._database
        if self._db_cache is None:
            self._db_cache = (self._spanner_client()
                              .instance(self.dsn["instance"])
                              .database(self.dsn["database"]))
        return self._db_cache

    # --- service bootstrap ------------------------------------------------------
    def ensure(self) -> None:
        # Create the emulator instance (idempotent) and this database with its dialect.
        client = self._spanner_client()
        cfg = f"projects/{self.dsn['project']}/instanceConfigs/emulator-config"
        inst = client.instance(self.dsn["instance"], configuration_name=cfg, display_name="slt")
        if not inst.exists():
            inst.create().result(120)
        from google.cloud.spanner_admin_database_v1 import DatabaseDialect
        dialect = (DatabaseDialect.POSTGRESQL if self.dsn["dialect"] == "postgresql"
                   else DatabaseDialect.GOOGLE_STANDARD_SQL)
        db = inst.database(self.dsn["database"], database_dialect=dialect)
        if db.exists():
            # The dialect is fixed at creation and can't be changed in place. On a
            # long-lived shared emulator (isolation: none) a database created before
            # dialect-aware provisioning existed -- or under the wrong dialect from a
            # stray earlier run -- stays stuck: every DDL statement written for the
            # intended dialect syntax-errors against the wrong grammar forever. Detect
            # and self-heal rather than silently reusing a mismatched database.
            db.reload()
            if db.database_dialect != dialect:
                db.drop()
                db = inst.database(self.dsn["database"], database_dialect=dialect)
                db.create().result(120)
                self._db_cache = None   # a memoized handle now points at the dropped db
        else:
            db.create().result(120)

    # --- ddl + reads (uniform with PgAdmin/OraAdmin) ----------------------------
    def run_sql(self, sql: str) -> None:
        # Route DDL (CREATE/DROP/ALTER) through update_ddl and DML (INSERT/UPDATE/DELETE)
        # through a read-write transaction (execute_update), so this admin can both build
        # the schema AND seed rows on Spanner (needed now that a Spanner table can be the
        # source, read by SpannerBatchReader).
        ddl, dml = [], []
        for stmt in _split_ddl(sql):
            head = stmt.split(None, 1)[0].upper() if stmt.split() else ""
            (ddl if head in ("CREATE", "DROP", "ALTER") else dml).append(stmt)
        if ddl:
            self._update_ddl(ddl)
        if dml:
            def _txn(txn):
                for s in dml:
                    txn.execute_update(s)
            self._db().run_in_transaction(_txn)

    def _update_ddl(self, ddl: list[str], budget_s: float = DDL_RETRY_BUDGET_S, timeout: float = 120,
                    deadline: float | None = None) -> None:
        # The emulator runs one schema change or read-write transaction per database at a time and refuses
        # another with FAILED_PRECONDITION `... a concurrent schema change operation or read-write transaction
        # is already in progress`; parallel cases (pytest -n) setting up their DDL at once hit it. Only that
        # refusal is retried, with backoff, for ``budget_s``; anything else raises at once, and the refusal raises
        # once the budget is spent, with a note saying how long it was retried. ``deadline`` (a time.monotonic()
        # value) ends the retries sooner, caps each attempt's wait and is never slept past.
        # The emulator refuses the batch before applying any of it, so it is resent whole. Real Spanner queues
        # schema changes instead.
        started = time.monotonic()
        end = started + budget_s if deadline is None else min(started + budget_s, deadline)
        delay = 0.25
        while True:
            wait = timeout if deadline is None else max(0.05, min(timeout, deadline - time.monotonic()))
            try:
                self._db().update_ddl(ddl).result(wait)
                return
            except Exception as e:  # noqa: BLE001 -- narrowed to the refusal's text below
                if _CONCURRENT not in str(e):
                    raise
                left = end - time.monotonic()
                if left <= 0:
                    e.add_note(f"the emulator's concurrent schema change refusal was retried for "
                               f"{time.monotonic() - started:.1f}s (budget {end - started:.1f}s)")
                    raise
            time.sleep(min(delay, left))
            delay = min(delay * 2, 4.0)

    def _teardown_drop(self, stmt: str, deadline: float) -> None:
        if time.monotonic() >= deadline:
            raise TimeoutError(f"teardown deadline ({TEARDOWN_DDL_DEADLINE_S:g}s) passed before {stmt!r}")
        self._update_ddl([stmt], TEARDOWN_DDL_RETRY_BUDGET_S, timeout=TEARDOWN_DDL_RETRY_BUDGET_S, deadline=deadline)

    def drop_test_change_streams(self, prefix: str = "", deadline: float | None = None) -> None:
        """Teardown cleanup: drop this test's change streams. Same prefix contract as
        `drop_test_tables`.

        Not optional tidiness -- a change stream is a CAPPED resource. Spanner allows at
        most 3 tracking the same table (or ALL), so a leaked one is not clutter, it is a
        third of the budget gone until the emulator is recreated. The change-stream
        reader cases each ship `CREATE CHANGE STREAM IF NOT EXISTS ${TID}SltCdcReaderStream FOR
        ALL` in their `ddl:`, teardown dropped only TABLES, and three runs' worth of
        leftovers wedged every later run with

          400 ... it is not allowed to have more than 3 Change Streams tracking the
          same table or non-key column or ALL: ALL

        Dropped BEFORE the tables (see the caller): `FOR ALL` does not block a table drop,
        but a stream tracking a table explicitly does, and ordering it this way costs
        nothing. A database that cannot list streams is skipped, but a listed stream whose
        DROP fails raises once every stream has been tried: a leaked stream holds one of the
        three slots, so it must surface as a cleanup failure rather than read as clean.
        Every drop ends by ``deadline`` (time.monotonic(); default TEARDOWN_DDL_DEADLINE_S from now); a stream
        not dropped by then is one that failed."""
        if deadline is None:
            deadline = time.monotonic() + TEARDOWN_DDL_DEADLINE_S
        try:
            _, rows = self._query(
                "SELECT change_stream_name FROM information_schema.change_streams "
                "WHERE change_stream_schema IN ('', 'public')")
        except Exception:      # noqa: BLE001 -- best-effort teardown; never mask the real failure
            return
        names = [r[0] for r in rows]
        if prefix:
            low = prefix.lower()
            names = [n for n in names if n.lower().startswith(low)]
        failed = {}
        for name in names:
            if not _IDENT.match(name):
                continue
            try:
                self._teardown_drop(f"DROP CHANGE STREAM {name}", deadline)
            except Exception as e:  # noqa: BLE001 -- the rest are still tried; raised below
                failed[name] = repr(e)
        if failed:
            raise RuntimeError(f"could not drop change stream(s): {failed}")

    def drop_test_tables(self, prefix: str = "") -> None:
        """Teardown cleanup: drop user tables in this admin's database. prefix ""
        drops ALL user tables (serial runs); a non-empty prefix (the per-test ${TID})
        drops only this test's tables so a concurrent sibling's tables survive.
        Filters to the user schema ('' for GoogleSQL, 'public' for the PostgreSQL
        dialect) so information_schema/spanner_sys never match. Multi-pass: an
        interleaved child / FK parent can only drop after its dependents, so retry
        until no progress. Best-effort teardown.

        Drops this test's CHANGE STREAMS first: plugin.py's teardown reaches every admin
        through `drop_test_tables` alone, so hanging the stream cleanup here is what makes
        it run at all -- and streams are a capped resource whose leak is fatal rather than
        untidy (see `drop_test_change_streams`). A failed stream drop is raised after the
        tables have been tried. The streams and tables share one TEARDOWN_DDL_DEADLINE_S; a table
        still there when it passes is left (best-effort)."""
        deadline = time.monotonic() + TEARDOWN_DDL_DEADLINE_S
        try:
            self.drop_test_change_streams(prefix, deadline)
            stream_error = None
        except RuntimeError as e:
            stream_error = e
        try:
            _, rows = self._query(
                "SELECT table_name FROM information_schema.tables "
                "WHERE table_schema IN ('', 'public')")
        except Exception as e:
            if stream_error is not None:
                raise RuntimeError(f"{e!r}; and {stream_error}") from e
            raise
        tables = [r[0] for r in rows]
        if prefix:
            low = prefix.lower()
            tables = [t for t in tables if t.lower().startswith(low)]
        remaining = [t for t in tables if _IDENT.match(t)]
        while remaining and time.monotonic() < deadline:
            failed = []
            for t in remaining:
                try:
                    self._teardown_drop(f"DROP TABLE {t}", deadline)
                except Exception:      # noqa: BLE001 -- dependency ordering; retried below
                    failed.append(t)
            if len(failed) == len(remaining):
                break   # no progress -- leave the rest (best-effort)
            remaining = failed
        if stream_error is not None:
            raise stream_error

    def _query(self, sql: str):
        with self._db().snapshot() as snap:
            rs = snap.execute_sql(sql)
            rows = list(rs)
            cols = [f.name for f in rs.fields]
            return cols, rows

    def check_audit_table(self, table, key):
        from livetest.lifecycle import bounded
        table = _check_table(table).split(".")[-1]
        if not _IDENT.fullmatch(key):
            raise ValueError("audit-target-not-append-only: invalid delivery key")
        def query(sql):
            return bounded(lambda: self._query(sql), 10)[1]
        keys = query("SELECT k.column_name FROM information_schema.key_column_usage k "
                     "JOIN information_schema.table_constraints t ON k.constraint_name=t.constraint_name "
                     "AND k.constraint_schema=t.constraint_schema "
                     f"WHERE t.table_name='{table}' AND t.table_schema IN ('','public') "
                     "AND t.constraint_type='PRIMARY KEY' ORDER BY k.ordinal_position")
        defaults = query("SELECT column_default FROM information_schema.columns "
                         f"WHERE table_name='{table}' AND column_name='{key}'")
        default = str(defaults[0][0]).lower().replace(" ", "") if defaults else ""
        if [tuple(row) for row in keys] != [(key,)] or not re.fullmatch(
                r"\(?(?:spanner\.)?generate_uuid\(\)\)?(?:::(?:text|varchar|charactervarying)(?:\([0-9]+\))?)?", default):
            raise ValueError("audit-target-not-append-only: Spanner needs a sole UUID-default delivery primary key")

    def list_owned_tables(self):
        from livetest.lifecycle import bounded
        _cols, rows = bounded(lambda: self._query(
            "SELECT table_name FROM information_schema.tables WHERE table_schema IN ('', 'public')"), 30)
        return {r[0] for r in rows}

    def drop_owned_table(self, table):
        self._teardown_drop(f"DROP TABLE {_check_table(table)}", time.monotonic() + TEARDOWN_DDL_DEADLINE_S)

    def list_owned_change_streams(self):
        from livetest.lifecycle import bounded
        _cols, rows = bounded(lambda: self._query(
            "SELECT change_stream_name FROM information_schema.change_streams "
            "WHERE change_stream_schema IN ('', 'public')"), 30)
        return {r[0] for r in rows}

    def drop_owned_change_stream(self, name):
        if not _IDENT.fullmatch(name) or "." in name:
            raise ValueError(f"unsafe change stream name: {name!r}")
        self._teardown_drop(f"DROP CHANGE STREAM {name}", time.monotonic() + TEARDOWN_DDL_DEADLINE_S)

    def count_rows(self, table: str, where: str | None = None) -> int:
        _, rows = self._query(f"SELECT count(*) FROM {_check_table(table)}{where_clause(where)}")
        return int(rows[0][0])

    def count_key(self, table: str, key: str, value, remaining: float) -> int:
        """Count one sentinel key without scanning materialized application rows."""
        from google.cloud.spanner_v1 import param_types
        if not _IDENT.fullmatch(key):
            raise ValueError("sentinel key must be a plain column identifier")
        postgres = self.dsn["dialect"] == "postgresql"
        name, placeholder, cast = ("p1", "$1", "text") if postgres else ("sentinel_id", "@sentinel_id", "STRING")
        sql = f"SELECT count(*) FROM {_check_table(table)} WHERE CAST({key} AS {cast}) = {placeholder}"
        with self._db().snapshot() as snap:
            rows = snap.execute_sql(sql, params={name: str(value)}, param_types={name: param_types.STRING},
                                    timeout=max(0.05, remaining))
            return int(next(iter(rows))[0])

    def select_rows(self, table: str) -> list[dict]:
        cols, rows = self._query(f"SELECT * FROM {_check_table(table)}")
        return _rows_to_dicts(cols, rows)

    def select_json_rows(self, table: str, key_cols, column: str) -> list[tuple]:
        # Typed read for the `json` assert tier: return [(key_tuple, parsed_value), ...].
        # key_cols/column are whitelisted via _IDENT (interpolated into SQL).
        #
        # Read the raw column value and normalize it here rather than via SQL. A JSON column
        # comes back as google-cloud-spanner's JsonObject, a *dict* subclass that collapses to
        # {} under json.dumps even when it wraps a top-level JSON ARRAY -- so we convert it via
        # JsonObject.serialize() (which honors its internal array/scalar/object/null shape) and
        # json.loads back to a plain dict/list/scalar/None. A native Spanner ARRAY<T> column
        # comes back as a plain Python list and passes through untouched.
        #
        # NB: do NOT wrap the column in TO_JSON_STRING -- the emulator raises UNIMPLEMENTED for
        # TO_JSON_STRING over an ARRAY<T> column ("not supported on values of type ARRAY<...>").
        for c in list(key_cols) + [column]:
            if not _IDENT.match(c):
                raise ValueError(f"unsafe column name: {c!r}")
        keys = ", ".join(key_cols)
        _, rows = self._query(f"SELECT {keys}, {column} FROM {_check_table(table)}")
        n = len(key_cols)
        out = []
        for r in rows:
            key = tuple(str(r[i]) for i in range(n))
            out.append((key, _jsonify(r[n])))
        return out
