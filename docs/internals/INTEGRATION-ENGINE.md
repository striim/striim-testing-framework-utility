# Integration engine (`scripts/integration/`, `inttest`)

How the integration tier works inside: its services, isolation, clean-up, fixtures and settings.
Writing integration cases is covered in [../INTEGRATION-TESTS.md](../INTEGRATION-TESTS.md); the
performance extension in [PERF_SPEC.md](PERF_SPEC.md).

## Running the engine's own tests

Create and activate the pinned `.venv-test` environment following
[../../CONTRIBUTING.md](../../CONTRIBUTING.md#tests), including its Python path and Docker settings.

```bash
cd scripts/integration
../../.venv-test/bin/python -m pytest -q -m 'not integration and not docker' tests     # hermetic, no Docker
```

## Architecture

### Services

Each service has its own compose file and network. The stock ones (all images are public):

- **Postgres** (port 15432): Source/target for Postgres-based operators
- **Oracle** (port 11521): Source/target for Oracle-based operators
- **Spanner** (ports 19010-19020): Source/target for Spanner-based operators
- **GCS** (port 14443, overridable via `INT_GCS_HOST_PORT` — the Docker-published port; set
  `INT_GCS_PORT` to the same value too, so the test client looks in the right place): a
  `fake-gcs-server` emulator. One fixed bucket
  (`${GCS_BUCKET}`), per-test isolation by `${TID}`-prefixed object paths rather than a per-test
  bucket. See `scripts/integration/services/gcs/README.md`.

MySQL, MariaDB, SQL Server and Vertica run too (see `docs/SERVICES.md`, "Integration tier"), and
Teradata and ServiceNow are connection-only. No stock service is opt-in: a case that requires one
starts it.

### Token Isolation

Tests are isolated by two token types:

- **`${TID}`**: Test slug (normalized test name)
  - Example: `test_lookup_by_key[cache-hit]` → `test_lookup_by_key_cache_hit`
- **`${TID_ORACLE}`**: Short hash (T + 9 hex chars)
  - Example: → `T0A1B2C3D`

All table names include tokens, allowing multiple tests to run in parallel without conflicts:

- Postgres: `${PG_SOURCE_SCHEMA}.${TID}tablename` (e.g., `qasource.test_lookup_by_keycustomers`)
- Oracle: `${ORACLE_SOURCE_SCHEMA}.${TID_ORACLE}TABLENAME` (e.g., `QASOURCE.T0A1B2C3CUSTOMERS`)

In a `test.yaml` case both are one random id per case (`t<9 hex>_`, `T<9 HEX>_`), serial runs
included. Setup and teardown drop only that prefix's Postgres, Oracle and Spanner tables; nothing
drops the shared `qasource`/`qatarget` schemas.

### Cleanup

After each test:
- Postgres schemas/tables are dropped automatically via `cleanup_postgres` fixture
- Oracle users/tables are dropped automatically via `cleanup_oracle` fixture
- Spanner tables (both dialect databases) are dropped automatically via
  `cleanup_spanner` fixture, prefixed by this test's `test_id` (Spanner is
  `isolation: none` -- one shared instance/databases -- so there's no per-test
  schema/user the way Postgres/Oracle have; the prefix is what keeps concurrent
  tests' tables apart). The YAML `requires:` pipeline instead drops this test's
  `${TID}`-prefixed tables imperatively (`IntYamlItem._teardown_db_isolation`, since
  a raw `pytest.Item` gets no fixtures), in serial runs too: `${TID}` is never empty.
  With real Cloud Spanner (`INT_SPANNER_CREDENTIALS`, see SERVICES.md) `SpannerAdmin`
  refuses any statement or teardown prefix that is not this test's `${TID}`. In both modes teardown also drops the prefix's change streams, views,
  foreign keys, indexes and sequences, since each blocks `DROP TABLE` or outlives it.
  Whatever it cannot list or drop is named: a failure with real Spanner, a warning on the emulator.

Cleanup is skipped if a test fails, allowing manual debugging.

A YAML case's teardown step that fails (`_teardown_leak`) does not change the case's outcome. It
is printed on the terminal as it happens, listed again under "integration teardown left objects
behind" at the end of the run (an xdist controller lists its workers' too), and counted in the
case record's `teardownLeaks`. The next case's setup reset tries again.

## Fixtures

Core fixtures (from `conftest.py`):

- **`tokens`**: Dict of all token values for the test
- **`pg_qasource`**, **`pg_qatarget`**: Postgres source/target connections
- **`ora_qasource`**, **`ora_qatarget`**: Oracle source/target connections
- **`spanner_client`**: raw `google.cloud.spanner.Client`, pointed at the emulator
- **`spanner_admins`**: `{"spanner-google": SpannerAdmin, "spanner-postgres": SpannerAdmin}`,
  instance + both databases ensured
- **`pg_schema`**, **`ora_schema`**: Schema names for this test (includes TID)

## Path settings
Nothing needs setting inside this checkout. The keys, their precedence and the `.env` rules are in
`docs/internals/ENGINE.md` ("Path and connection settings"). The integration engine reads:

| Key | Default |
|---|---|
| `SLT_PROJECT_ROOT` | the repo root (modules named by `jar:`) |
| `SLT_FRAMEWORK_HOME` | `scripts/` (shared with the live engine) |
| `SLT_INT_CASES` | `scripts/integration/regression`; perf cases are its sibling `perf/` |
| `SLT_INT_SERVICES_DIR` | `scripts/integration/services` |
| `SLT_STATE_DIR` | `scripts/integration` (`.int-*` files, `.perf-results/`) |

- `SLT_INT_CASES` is the tree `striim-test` collects, and the plugin reads the same root, so the
  perf root (its sibling `perf/`) follows it. Unset, it is this checkout's
  `scripts/integration/regression`, whatever `SLT_FRAMEWORK_HOME` says.
- `SLT_FRAMEWORK_HOME` moves the Java shim (`integration/java`: the harness jar is built and run
  from there) and the services and state defaults. `inttest` itself still loads from this checkout.
- The Java shim's own tests (`ModuleJars`, run by the shim's `mvn package`) find the modules they
  build under `SLT_PROJECT_ROOT` when it is set, as the case jars are; a module missing there skips
  the test. The value must be absolute (a leading `~/` is expanded). Unset, they walk up from the
  shim's own `integration/java`.
- Those tests build and use `target/*-<series>.jar` for the series of `STRIIM_HOME`
  (`ModuleJars.ensureFreshJarForRelease`), and pass that release to Maven. A fixed series that
  differs from `STRIIM_HOME`'s is refused rather than matched against a leftover jar.

## Environment Variables

Tests read from environment (with fallback defaults):

- `POSTGRES_HOST` (default: localhost)
- `POSTGRES_PORT` (default: 15432)
- `POSTGRES_SOURCE_SCHEMA` (default: qasource)
- `POSTGRES_TARGET_SCHEMA` (default: qatarget)
- `ORACLE_HOST` (default: localhost)
- `ORACLE_PORT` (default: 11521)
- `ORACLE_SOURCE_SCHEMA` (default: QASOURCE)
- `ORACLE_TARGET_SCHEMA` (default: QATARGET)
- `SPANNER_HOST` (default: localhost)
- `SPANNER_GRPC_PORT` (default: 19010)

Those defaults are the *service.yaml* defaults, not constants: each `service.yaml` declares
its published-port variable under `docker_env:` (`INT_PG_HOST_PORT`, `INT_ORA_HOST_PORT`,
`INT_SPANNER_GRPC_HOST_PORT`/`INT_SPANNER_REST_HOST_PORT`, `INT_GCS_HOST_PORT` — the same
variables `compose.yaml` interpolates), so remapping a busy port, or standing a second stack
up from another checkout, moves the container **and** every client that dials it.

Two narrower overrides still win over `docker_env`, and it matters which resolver honors which:
the bare names above (`POSTGRES_PORT`, ...) are read by `inttest/plugin.py`'s fixture path, and
the `live_env` names (`INT_PG_PORT`, `INT_ORA_PORT`, `INT_SPANNER_PORT`, `INT_GCS_PORT`) by
`inttest/tokens.py`, which is what the YAML `requires:` pipeline uses. Setting only one moves
only half the harness — the exact split that made a second stack drive the wrong database
before `docker_env` existed. Reach for either only when the client must dial somewhere other
than where docker published.

GCS has no `conftest.py` fixture (its client is built per-test inside `gcsadmin.py`/`plugin.py` from
the `tokens` dict, not exposed as a fixture) and no bare-name env override — it's overridden the
tokens.py way, via `services/gcs/service.yaml`'s `live_env`: `INT_GCS_HOST` (default: localhost),
`INT_GCS_PORT` (default: 14443), `INT_GCS_PROJECT` (default: test-project), `INT_GCS_BUCKET`
(default: the bucket in `services/gcs/service.yaml`). A `test.yaml`'s `${GCS_ENDPOINT}`/`${GCS_PROJECT}`/`${GCS_BUCKET}`
tokens are what those resolve to (`http://localhost:14443`/`test-project` and the default bucket) — see `scripts/integration/services/gcs/README.md`.

For parallel execution, set `SLT_PARALLEL=1`.

### ⚠ One session at a time

**Two pytest sessions cannot share this checkout, and the harness now refuses the second one.**
Service teardown is why: `ensure_up` registers only what it *started*, so a session that
borrowed an already-running service has it destroyed, volume and all, when the owner finishes.

The failures this produces name the wrong thing every time — a missing table, a missing
lookup row, in whichever module happened to be executing.

```
ERROR: another integration-test session is already running against this stack's services
       (/tmp/slt-locks/.int-session.lock).
```

The session lock and the compose lock are machine-wide (`<SLT_LOCK_DIR>/.int-session.lock` and
`.int-compose.lock`, prefixed by `INT_STACK_PREFIX`), because the containers they guard are one per
host and prefix: a second checkout, or a second `SLT_STATE_DIR`, on the same stack is a second
session. The started-services record (`.int-services-up.json`) stays in the state dir.

**A failed teardown fails the session.** At session end the controller runs `compose down -v` for
every service it started and checks that no same-named container survived. A failure is reported,
the session exits 1 (case results stand; a worse exit status is kept), and the failed names stay in
`.int-services-up.json`, so the next session tears them down.

**A dead session cannot strand the next one.** The marker is an OS `fcntl` lock, not the file's
existence — the kernel drops it when the holder dies, so even a `SIGKILL` (no `atexit`, no
`finally`, no `pytest_unconfigure`) frees it. The `.int-session.lock` file is left behind and is
inert; nothing ever consults whether it exists. Verified end to end: a real session `SIGKILL`ed
mid-run leaves the file on disk with the lock free, and the next run proceeds. There is no
"remove the stale lock" step, and there must never be one — see
`test_session_guard_cannot_strand_future_runs_with_a_stale_file`.

**Only a session that needs a service takes it.** The lock is taken in
`pytest_collection_finish`, once `-m`, `-k` and the plugin's own filters have run, and only when a
selected item is marked `integration`, `docker` or a service. A run of unit tests alone (a project's
hermetic gate that loads the plugin) neither waits for nor blocks a real session, and tears nothing
down at session end; neither does a refused session. An xdist controller collects nothing, so it
takes the lock in `pytest_configure`. A refusal exits 4 either way.

**The hermetic suite keeps its state out of the shell's state directory.** A session whose `-m` expression can select no
`integration` or `docker` item (the suite's own `-m 'not integration and not docker'`) touches no
service, so `scripts/integration/conftest.py` points `SLT_STATE_DIR` at a temporary directory and
drops `SLT_FRAMEWORK_HOME` and `INT_STACK_PREFIX` before the plugin's `pytest_configure` runs. A
unit run therefore neither waits for nor blocks a real session in the state directory the shell
names, and leaves no lock files there. Any other expression, or none, is a real session.

Parallelism *within* one session is fine and is what `SLT_PARALLEL=1 -n N` is for — xdist workers
share the controller's session and each test gets a unique `${TID}`. A variants case is one item
per `_variant_groups` group (`IntYamlFile.collect`, `_group_items`): each item drives its group,
provisions and is marked with only its services (`_group_requires`: those the group reaches, and
any no variant reaches). With `INT_VARIANT_ITEMS=0` the case is one item, and
`INT_VARIANT_WORKERS=N` drives its groups in up to N threads (`IntYamlItem._drive_runs`);
variants keep one `${TID}`, so the grouping by service is what keeps their tables apart. If you genuinely want two
stacks, give the second its own `INT_STACK_PREFIX` so it owns separate containers and state
files. `INT_ALLOW_CONCURRENT_SESSIONS=1` bypasses the check for anyone who has read this and
means it.

### Per-worker Spanner emulators (`spanner_emulator: per_worker`)

The emulator runs one read-write transaction at a time, so `requires: [spanner]` cases run in a
serial pass. A case whose operator reaches Spanner only through `${SPANNER_GSQL_URL}`/
`${SPANNER_PG_URL}` (DatabaseJdbcWriter, ExternalCacheOp) can opt in with
`spanner_emulator: per_worker`. It then carries the `spanner_per_worker` marker beside `spanner`,
and the split becomes `-m "integration and (not spanner or spanner_per_worker)"` in parallel, then
`-m "integration and spanner and not spanner_per_worker"` serially.

- **When.** Only in xdist worker `gw<N>` under `SLT_PARALLEL=1` (`inttest/spanner_worker.py`, on
  the live engine's `livetest/spanner_worker.py`). Serial runs, console subprocesses without xdist
  and perf runs use the stack's emulator. With `INT_SPANNER_HOST` or `INT_SPANNER_CREDENTIALS` set,
  the case fails, naming the serial pass.
- **What.** `services/spanner/compose.yaml` brought up as project and container
  `<INT_STACK_PREFIX->int-spanner-gw<N>`, gRPC on `INT_SPANNER_WORKER_GRPC_BASE_PORT` + N (19310)
  and REST on `INT_SPANNER_WORKER_REST_BASE_PORT` + N (19410), with its own instance and
  `gsql`/`pgdb` databases. The `${SPANNER_*}` tokens and the admin clients follow those ports;
  the stack's `int-spanner` is not provisioned for the case.
- **Refused at load.** Without `requires: [spanner]`, in a perf case, and for an `op:`/`udf:` module
  named as a Spanner reader or writer (`SpannerCdcReader`, ...): an operator on Google's client may
  read the JVM-wide `SPANNER_EMULATOR_HOST` instead of the emulator its properties name.
- **Ownership.** Run-owned and throwaway, under `SLT_INFRA_OWNERSHIP=shared` too. It is not in
  `.int-services-up.json` and the controller's teardown never sees it. A machine-wide lock on its
  gRPC port (`.slt-spanner-worker-port-<port>.lock`, the live engine's, held until the worker's
  session ends) keeps any other run off it; a second run on the machine needs its own base ports,
  or its cases fail naming the lock.
- **Teardown.** The worker removes its emulator (`docker compose down -v` of that project only) when
  its session finishes, whatever `INT_KEEP_SERVICES` says; a failed removal fails the session. A
  worker that dies leaves it; the next bring-up on that port removes it first, under the lock.

The engine never sets `SPANNER_EMULATOR_HOST` for the process: the admin clients and the
`spanner_client` fixture set it only while Google's client is built, then restore it. The harness
JVM therefore inherits only what the shell sets.

### ⚠ A tier REBUILDS the operator module — do not build it yourself while one runs

**The integration and perf tiers run `mvn` in the module under test**, because a tier that drove a
stale jar would report green over a real regression (`opartifacts.py` rebuilds whenever anything
under the module's `src/main`, its `pom.xml`, a parent pom it inherits from, or any source root its pom
add-sources (`OpenProcessorCommon`, `FieldCommon`, ...) is newer than the jar, was deleted since the
build, or no longer matches the content digest recorded beside the jar; `livetest/jarinputs.py`, which both engines import, lists those inputs). So a tier in flight and a packaging build in another shell are two Maven builds in one
module directory, and one of them deletes `target/` while the other is compiling.

**It breaks in BOTH directions, and neither failure names the cause.**

- *The build loses.* `javac` reports `NoSuchFileException` on `target/classes/*.class` files that
  plainly exist, plus cascade errors that look like real ones (javac unable to read a class file
  it needs to resolve a lambda's target type). Nothing in the output says "another process
  deleted this".
- *The tier loses.* The run reports a short count that reads as a normal result: a perf run
  reporting **10/11 with 1 skipped** rather than an error.

**If a build fails with `NoSuchFileException` under `target/`, or a
tier returns a count one or two short, check for a concurrent Maven before believing either.**

Unlike "One session at a time", this is not enforced by a lock.

## Execution model

`inttest/plugin.py` collects each `test.yaml` (`pytest_collect_file` → `IntYamlFile`/`IntYamlItem`),
`mvn package`s the module jar if it is missing or built against a different Striim release,
provisions/resets any `requires:` services, then runs the shared Java harness
(`java/`, `com.striim.testing.inttest.IntegrationProcessor`) as a subprocess. The harness loads the jar
in a child classloader, reflectively constructs the op's `Processor` via its canonical
`OpenProcessorCommon` constructor — injecting `MockBuiltInFuncs`/`MockTypeResolver` by parameter
type — feeds it each input `WAEvent` through `EventProcessor.processEvent`, and serializes every
emitted event back to JSON for comparison against `expected/`. No live Striim server and no Striim
install on the classpath at run time (only to build the jar).

## Troubleshooting (engine)

**Services won't start:**
- Check Docker is running: `docker ps`
- Check ports are free: `lsof -i :15432` (Postgres), `lsof -i :11521` (Oracle)

**Tests hang on Oracle:**
- Oracle startup can take 1-2 minutes first run
- Check logs: `docker logs slt-oracle` (replace with `int-oracle` for integration)

**Token collision (parallel tests fail):**
- Ensure `SLT_PARALLEL=1` is set for parallel runs
- Without it, pytest will reject `-n` with an error

**Leftover tables after test failure:**
- Manual cleanup: `psql -h localhost -U qasource -d intdb -c "DROP SCHEMA slt_test_name CASCADE"`
- Or use `--slt-keep-resources` to keep schemas for manual inspection
