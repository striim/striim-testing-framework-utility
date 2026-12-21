# Live engine (`scripts/live/`, `livetest`)

How the live tier works inside. It is a pytest plugin (`pyproject.toml` loads `livetest.plugin`) that
`striim-test run` drives; this page is for people changing the engine or running it with pytest
directly. Writing tests is covered in [../WRITING-TESTS.md](../WRITING-TESTS.md) and
[../TEST-YAML.md](../TEST-YAML.md).

## Running it with pytest

For hermetic engine development, first create and activate the pinned `.venv-test` environment
as described in [../../CONTRIBUTING.md](../../CONTRIBUTING.md#tests). Its commands keep Docker
unavailable and external Python packages off the path.

`striim-test run` builds the pytest command line, passes `.env` values to it and records the run
directory. A direct pytest run reads **only its environment**, never `.env`, and a live run with
`SLT_INFRA_OWNERSHIP` unset is refused before it starts anything. Export the ownership first:

```bash
export SLT_INFRA_OWNERSHIP=shared SLT_KEEP_SERVICES=1   # reuse and keep the stack; never tears it down
export SLT_INFRA_OWNERSHIP=exclusive                    # a fresh stack of its own, torn down at the end
```

```bash
cd scripts/live
python -m pytest -q -m 'not live' tests                  # the engine's hermetic tests (no Docker, no Striim)
python -m pytest -m live regression                      # the framework's own live cases
python -m pytest -m live -k hello-single                 # one live case by name
python -m pytest -m live --collect-only -q               # list them
python -m pytest -m 'live and depth_smoke'               # by depth
python -m pytest -m 'live and not spanner'               # by service: every live item is marked
                                                         # with the services its manifest requires
```

Use `-m` (markers), not `-k`, to select by service: `-k "not spanner"` matches names, paths and tags,
and misses a test that reaches Spanner from a folder not named after it.

## A skipped run

Every live case skips when the cluster is not fully formed. Plain pytest would report that as
`N skipped` with exit status 0; the live tier instead exits 1 when every live case skipped for
missing infrastructure and none executed, unless `SLT_ALLOW_NO_CLUSTER=1` is set (which never
excuses a build failure). `striim-test run` reports a selection where nothing executed as exit 3.
A run where some cases executed keeps pytest's exit status, so with direct pytest read the
executed count from the JUnit XML, not the exit code.

The live tier also fails a run in which any case skipped because a module it loads could not be
built (no `mvn`, no JDK for the release, no `STRIIM_HOME`), even when other cases passed: those
cases were never tested. `SLT_ALLOW_NO_CLUSTER=1` does not cover that skip. A required service that
is unavailable here (a missing prerequisite or driver jar) counts as missing infrastructure, like
Docker. A live case fails rather than skips when the jar the run builds is still stamped for
another release or Java level, or when a jar named by `SLT_PREBUILT_*` cannot be used.

A container that is up is not a server that is up: a Striim node can shut itself down (its log ends
`Striim Server Beginning Shutdown`) while `docker ps` still shows the container running. When a run
skips everything:

```bash
docker logs --tail 20 ${SLT_STACK_PREFIX:+$SLT_STACK_PREFIX-}slt-node   # look for "Beginning Shutdown"
python -m livetest.cli stop striim && python -m livetest.cli start striim
```

`SLT_KEEP_SERVICES=1` is what lets a cluster be reused across runs, and also what lets a node lost
in an earlier run go unnoticed.

## How Striim is resolved

`STRIIM_URL` (default `http://localhost:9080`) is probed:

- **Reachable**: reuse it. The mode is `docker` if the framework's `slt-striim` container runs, else
  `native`. Topology is read from `LIST DEPLOYMENTGROUPS;`.
  - In docker mode a reused cluster must be the release detected from `STRIIM_HOME` (or 5.4.2). A
    cluster of another release, read from its `slt-striim:<version>` image tag, is redeployed at
    the right one (exclusive ownership only; a shared run refuses to redeploy).
- **Not reachable** (and the port free): provision the Docker cluster. Download the Striim packages
  if missing, build the image if missing, `docker compose up slt-striim slt-node slt-agent`, and
  wait for the agent to register.

A test's `topology:` is matched against what is available; a mismatch skips:

- `single`: always runs.
- `cluster` (`agent` is an alias): needs at least two nodes in `default` and a registered agent in
  `Agents`. The Docker cluster has both; a native single-node server does not.

Placement uses tokens: `${APP_GROUP}` is `default`, `${SOURCE_GROUP}` is `Agents`, as in
`DEPLOY APPLICATION x WITH SourceFlow IN ${SOURCE_GROUP}, AppFlow IN ${APP_GROUP};`
(`regression/hello/hello-cluster/`).

Database tokens resolve to the host Striim reaches a service by: `localhost` for a native Striim,
`host.docker.internal` for the Docker cluster, or `SLT_STRIIM_VIEW_HOST` /
`SLT_<SERVICE>_VIEW_HOST`. The framework's own connections always use `localhost`.

## Environment variables

Server settings are `STRIIM_*`; framework settings are `SLT_*` (integration: `INT_*`).
[SETTINGS.md](../SETTINGS.md) lists every one, where it can be set and its default.

A `=1` below is a switch: `1` is on, `0` or unset is off, and any other value stops the run with
exit 2 (`livetest.paths.flag`, shared with the integration engine).

| Variable | Purpose |
|---|---|
| `STRIIM_URL`, `STRIIM_USER`, `STRIIM_PASS` (alias `STRIIM_PASSWORD`) | the Striim to test. Default `http://localhost:9080`, `admin`; the Docker cluster's password is `striim` |
| `STRIIM_API_TIMEOUT` | default timeout on Striim REST calls, seconds: `600` (read), `10,600` (connect,read) or `0` for none; default `10,600`. The login and read-only polls (status, `MON`, `DESCRIBE`, `SHOW … CHECKPOINT HISTORY`, `LIST LIBRARIES`, `LIST DEPLOYMENTGROUPS`) use `10,120`, re-login the rest of its deadline; `0` also turns these off; jar LOAD/UNLOAD use none. Also read from `machine.env` |
| `STRIIM_HOME` | a Striim install: the release the image is built from and jars are compiled against, and the license source |
| `SLT_INFRA_OWNERSHIP` | `shared` or `exclusive`; required for a live run ([design/lifecycle.md](design/lifecycle.md)) |
| `SLT_KEEP_SERVICES=1` | keep the cluster and service containers after the run; required with `shared` |
| `SLT_KEEP_RESOURCES=1` | keep the app, its tables and slots whatever the result; `--keep-resources` sets it |
| `SLT_KEEP_RESOURCES_ON_ERROR=1` | the same, for failed tests only. Replication slots are dropped; the teardown prints the SQL that recreates them |
| `SLT_SKIP_VERIFY=1` | run a test to RUNNING with its data flowed, then skip every assertion and the `recover:` phase and report it skipped. For debugging by hand, with `SLT_KEEP_RESOURCES=1` |
| `SLT_RUN_DISABLED=1` | run tests marked `disabled:` or `disabled_parallel:` |
| `SLT_ALLOW_NO_CLUSTER=1` | do not fail a run in which every case skipped for missing infrastructure |
| `SLT_EMULATORS=1` | opt in to every service that declares `opt_in_env` (none of the shipped ones do) |
| `SLT_STRIIM_VIEW_HOST`, `SLT_<SERVICE>_VIEW_HOST` | the host Striim reaches services by |
| `SLT_CLUSTER_SETTLE` | seconds to let a just-formed cluster settle before the first deploy (default 20) |
| `SLT_<SERVICE>_HOST` and the other `live_env` keys | use an existing instance instead of the container (`scripts/live/services/<name>/service.yaml`) |
| `SLT_<SERVICE>_HOST_PORT` | the host port a service container publishes on |
| `SLT_PARALLEL=1` | allow `pytest-xdist` (`-n`) and turn on per-test name tokens |
| `SLT_STACK_PREFIX` | run a second, independent stack on the same host |
| `SLT_LOCK_DIR` | the machine-wide coordination directory (default `/tmp/slt-locks`, mode 1777) |
| `SLT_STRIIM_PRIMARY_CPUS`, `SLT_STRIIM_NODE_CPUS`, `SLT_STRIIM_MEM_MAX`, `SLT_STRIIM_MEM_LIMIT` | CPU and memory caps for the Docker cluster |
| `SLT_STRIIM_DEPS_MANIFEST` | installers you already have, instead of the download |
| `SLT_STRIIM_MIN_FREE_GB` | the free Docker disk a first image build requires |

## Path and connection settings

Nothing needs setting inside a framework clone: every key defaults to the clone's layout. The keys
let a test repo drive the engine.

| Key | Default | What it points at |
|---|---|---|
| `SLT_PROJECT_ROOT` | the clone root | the project: `example:` and `jar:` paths, and its `.env` |
| `SLT_FRAMEWORK_HOME` | the clone's `scripts/` | the framework checkout |
| `SLT_LIVE_CASES` | `scripts/live/regression` (`.env.example` sets `samples`) | the live case root, or several (below) |
| `SLT_SERVICES_DIR` | `scripts/live/services` | live service definitions |
| `SLT_STATE_DIR` | `scripts/live` | run directories and coordination files |
| `SLT_INT_CASES`, `SLT_INT_SERVICES_DIR` | `scripts/integration/...` | the integration tier's ([INTEGRATION-ENGINE.md](INTEGRATION-ENGINE.md)) |

**Precedence, per key:** the process environment, then `<project root>/.env`, then the clone's
`.env`, then the machine file (`${XDG_CONFIG_HOME:-$HOME/.config}/striim-test/machine.env`, or
`SLT_MACHINE_ENV`), then the default (`livetest/service_env.py`, `values`). Without
`SLT_PROJECT_ROOT` the project root is the clone, so the two `.env` layers are one file.

**`.env` rules:**
- The project's `.env` is read from `SLT_PROJECT_ROOT` as set in the environment, else from the
  clone. An `SLT_PROJECT_ROOT` line inside `.env` moves modules but not the `.env` itself.
- The clone's `.env` is read under a project root too, below the project's: a value left in the
  framework checkout's `.env`, such as `SLT_PG_HOST`, reaches a consumer's run unless the project's
  `.env` or the environment sets it.
- The clone's `.env` is the file `SLT_FRAMEWORK_DOTENV` names, when that is set in the
  environment (never from a `.env` or the machine file); otherwise the framework checkout's own.
  A file that does not exist reads as empty, as for `SLT_MACHINE_ENV`, so a mistyped path
  silently drops that layer. Tests use it to keep a developer's `.env` from their child runs
  (`scripts/live/tests/_hermetic_child.py`).
- Only known keys are read; other lines are ignored, and nothing is exported.
- `KEY=VALUE`, with comments, blank lines, an `export` prefix, one level of quotes, CRLF and a BOM
  accepted. No interpolation. An empty value means unset at that layer.
- A relative path resolves against the `.env` file's directory; in the environment, against the
  current directory. `~` is expanded.
- The live engine's pytest header names every key taken from `.env`, never its value.
- A key that is set but names a missing path stops the run with `PathConfigError`, naming the key
  and where it was set.

**Several live case roots.** `SLT_LIVE_CASES` may list several case trees, separated by the
platform's path separator (`:` on Linux and macOS, `;` on Windows); a project manifest may list them
as `suites.live` ([../SET-UP-YOUR-OWN-REPO.md](../SET-UP-YOUR-OWN-REPO.md)). One root behaves
exactly as before.
- The first root is the primary root: the default collection path, and what a single-root caller sees.
- A run that collects the whole primary root (pytest's `regression`, `striim-test run` or `list` with
  no path, `-k <name>`) collects every root. A run naming a case or folder collects only that.
- Depth and service markers, `-m` filtering, pre-flight's service and OP/UDF unions and
  `known_test_ids` cover every root.
- Ids stay unambiguous: a manifest `name:` must be unique across all roots (collection refuses a
  duplicate, as within one root). A case under the project root keeps its project-relative
  `striim-test` id; with several roots, a case in a root outside the project is
  `<root directory name>/<path in the root>`, e.g. `live:services/kafka/kafka-diff::kafka-diff`, the
  same whether the run lists everything or narrows with `--suite` or a path (one root keeps its
  absolute id). So two roots may not share a directory name, and a root may not lie inside
  another; either stops the run with `PathConfigError`.
- A relative entry resolves like a single value: against the current directory, or the `.env`'s.
  Empty entries are ignored, so `root:` is the same as `root`.

## Depth

Every case may carry `depth:`, one of `smoke`, `gate`, `regression` (the default), `fault`,
`customer`, `measure`, `canary`. It becomes the pytest marker `depth_<value>`, so a direct pytest
run selects with `-m 'live and depth_smoke'`. `striim-test run` has no marker option; select with a
path or `--case` there.

## Parallel runs (`SLT_PARALLEL=1`)

The suite runs serially by default: it shares one Striim cluster and one set of service
containers. `striim-test run --parallel` (or `SLT_PARALLEL=1 python -m pytest -n N`) runs tests at
once:

- **Names.** `${TID}` and `${TID_ORACLE}` are never empty, serial runs included: `"t"` plus 9 hex
  digits of a sha256 of the run id, the worker and the case name, with a trailing underscore
  (`t1a2b3c4d_users`, `T1A2B3C4D_USERS`), so neither a parallel worker nor a second run shares a
  name. Templates carry no separator of their own. Integration cases get a random id of the same
  shape per case ([TEST-YAML.md](../TEST-YAML.md), "Parallel-safety rules").
- **Provisioning happens once.** The first worker to need the cluster or a service provisions it
  under a lock while the others wait, then reuse it. The record of what was provisioned lives in
  the state directory and is cleared when a session starts. The engine's own hermetic suite (a `-m`
  expression that can select no `live` item, such as `-m 'not live'`) leaves it alone:
  `scripts/live/conftest.py` gives that session a temporary state directory and drops
  `SLT_FRAMEWORK_HOME` and `SLT_STACK_PREFIX` before the plugin's `pytest_configure` runs.
- **Open Processor and UDF jars load once** per cluster, across workers, checkouts and worktrees:
  the record lives in the machine-wide lock directory, keyed by the cluster, and is checked against
  `LIST LIBRARIES`. A jar whose contents did not change is not reloaded; in docker mode a changed
  jar set is staged, the app nodes restart once, and the set is registered again. A load that fails
  twice at the same bytes is not retried for the rest of the run (`SLT_OP_RETRY_FAILED=1` retries).
- **No teardown.** No worker tears down the shared cluster or services at the end; always run
  parallel with `SLT_KEEP_SERVICES=1`.
- **Spanner** serializes read-write transactions in its emulator. Run it apart:
  `-m "live and not spanner"` in parallel, then `-m "live and spanner"` serially.
- **Per-worker Spanner emulators** (`spanner_emulator: per_worker`; the integration engine's are in
  [INTEGRATION-ENGINE.md](INTEGRATION-ENGINE.md#per-worker-spanner-emulators-spanner_emulator-per_worker)). A case whose
  app reaches Spanner only through the JDBC URL tokens can opt in; it then carries the
  `spanner_per_worker` marker beside `spanner`, and the split becomes
  `-m "live and (not spanner or spanner_per_worker)"` in parallel, then
  `-m "live and spanner and not spanner_per_worker"` serially. Under `SLT_PARALLEL=1` in xdist
  worker `gw<N>`, such a case gets that worker's own emulator: the stack's
  `services/spanner/compose.yaml` brought up as project and container `<prefix->slt-spanner-gw<N>`,
  gRPC on `SLT_SPANNER_WORKER_GRPC_BASE_PORT` + N (9310) and REST on
  `SLT_SPANNER_WORKER_REST_BASE_PORT` + N (9410), with its own instance and `gsql`/`pgdb`
  databases. `${SPANNER_*_URL}` and the framework's Spanner admin clients follow those ports. In
  any other run (serial, console subprocesses without xdist, xdist without `SLT_PARALLEL`) the
  case uses the stack's emulator as before; with `SLT_SPANNER_HOST` set it fails, naming the
  serial pass. Cases on Google's client (SpannerWriter, SpannerCDCReader and the other Spanner
  adapters) cannot opt in: the cluster's `SPANNER_EMULATOR_HOST` names one emulator for the whole
  JVM, while a JDBC URL with `autoConfigEmulator=true` dials the host and port it names.
  - **Ownership.** A worker's emulator is run-owned and throwaway, under `SLT_INFRA_OWNERSHIP=shared`
    as well (evidence records it `run-owned`): it is named for one worker, a machine-wide lock on
    its gRPC port (`.slt-spanner-worker-port-<port>.lock`, held until the worker's session ends)
    keeps any other run off it, and the stack's shared `slt-spanner` is not started, stopped or
    recreated for it. `SLT_SHARED_PROVISION=0` does not apply to it. A second run on the machine
    that wants per-worker emulators at the same time needs its own base ports; otherwise its cases
    fail naming the lock.
  - **Teardown.** The worker removes its emulator (`docker compose down -v` of that project only)
    when its session finishes, whatever `SLT_KEEP_SERVICES` says. A worker that dies leaves it;
    the next bring-up on that port removes it first, under the lock.

## Parallel stacks (`SLT_STACK_PREFIX`)

`SLT_STACK_PREFIX` stands up a second, independent stack (cluster and services) beside the default
one, for example to compare two Striim releases. Export it (lowercase letters, digits, dashes) for
every command that touches that stack.

```bash
export SLT_STACK_PREFIX=alt
python -m pytest -m live -k hello             # provisions and uses alt-slt-striim and the rest
python -m livetest.cli stop all               # stops the alt-* stack only
```

The prefix scopes container names (`<prefix>-slt-*`), compose projects (and so networks and
volumes), coordination files, and the Striim image tag (`<prefix>-slt-striim:<version>`). Compose
service names and in-network host names stay unprefixed; each stack has its own network.

**Ports.** Two stacks running at once must not publish the same host ports: give the second its own
`SLT_*_HOST_PORT` values and point `STRIIM_URL` at its Striim port. Kafka's ZooKeeper publishes
2181; move it with `SLT_ZOOKEEPER_CLIENT_PORT`.

**Memory and CPUs.** Two clusters are twice the JVM heaps; set `SLT_STRIIM_MEM_MAX` per stack, and
`SLT_STRIIM_NODE_CPUS` so each cluster stays within the license's CPU count.

## Resource sampling

`SLT_RESOURCE_SAMPLING=1` records container CPU and memory, and the Striim JVMs' heap, GC and CPU, per
case, for A/B comparisons of two runs (`livetest/resources.py`). Off by default; unset, nothing runs and
the sidecar is unchanged. A sampling error is recorded in the block and never fails a case.

- **Refused** with a usage error in a parallel run (`SLT_PARALLEL=1`, `--parallel`, pytest-xdist): cases
  overlap on the same containers. Refused with `SLT_SERVICES_HOST` set: the daemon and the exporters are
  on another host.
- **Sources.** One `docker stats --format '{{json .}}'` child for the session, every running container.
  The CLI repaints every 0.5 s from the daemon's 1 s stream; repeated rows and each container's first row
  (no CPU delta yet) are dropped. `CPUPerc` is percent of one core; memory is `MemUsage` (usage less
  inactive file cache, three significant figures). The Striim JVMs' JMX exporters (`SLT_STRIIM_JMX_HOST_PORT`,
  `SLT_STRIIM_NODE_JMX_HOST_PORT`, `SLT_STRIIM_AGENT_JMX_HOST_PORT`) are scraped every 5 s on the
  sampler's thread, plus once at each window start; the harness never waits for a scrape.
- **Windows** per case, from monotonic stamps: `deploy` (TQL import start to its return; after an
  OP-loader recovery, to the redeploy's return), `run` (that
  return to `done`), `work` (`deploy` plus `run`), `case` (the call phase). `done` is the latest `done_s`
  of the case's data and diff assertions: when the first passing poll observed the target, before any
  `stable_seconds`, in seconds after the deploy started. With none declared or one not passed, `done` is
  the end of the assertion phase and `run`/`work` carry `run_incomplete: true`. A passing assertion with
  no `done_s` (a typed `exact:` or `nothing:` spec) also moves `done` to the phase end; `done_from` says
  which (`assertions` or `assertion_phase_end`).
- **Rules.** Only samples inside a window count; fewer than 3 reports `insufficient_samples`. Docker CPU
  is the average and peak of the in-window figures. JVM CPU and GC are the delta between the first and
  last in-window scrapes over the time between them (`counter_span_s`, `counter_coverage`); a counter that
  goes down (a JVM restart) starts a new series (`counter_resets`). The `deploy` window usually has too
  few scrapes for JMX figures; Docker covers it.

The block, on the case's record in `<junit stem>.slt.json`:

```json
"resources": {
  "sampler": {"docker": "docker stats (CLI stream)", "jmx_interval_s": 5.0, "min_samples": 3,
              "stack_prefix": "", "host": {"ncpu": 16, "mem_total_bytes": 50425081856,
              "cgroup_version": "2"}, "errors": []},
  "done_from": "assertions",
  "windows": {
    "work": {"start_s": 4.1, "length_s": 15.2,
             "containers": {
               "slt-striim": {
                 "docker": {"sample_count": 15, "cpu_percent_avg": 168.2, "cpu_percent_peak": 310.5,
                            "cpu_percent_avg_normalized": 10.51, "cpu_percent_peak_normalized": 19.41,
                            "memory_peak_bytes": 4235911495, "span_s": 14.0, "coverage": 0.921},
                 "jmx": {"sample_count": 4, "memory_rss_peak_bytes": 3790090240,
                         "heap_used_peak_bytes": 898306624, "heap_committed_peak_bytes": 1484783616,
                         "nonheap_used_peak_bytes": 338800000, "threads_peak": 231,
                         "jvm_cpu_percent_avg": 151.3, "gc_seconds": 0.412, "gc_count": 14,
                         "gc": {"G1 Old Generation": {"seconds": 0.0, "count": 0},
                                "G1 Young Generation": {"seconds": 0.412, "count": 14}},
                         "counter_span_s": 15.0, "counter_coverage": 0.987}},
               "slt-postgres": {"docker": {"...": "..."}}},
             "foreign_sample_count": 30, "foreign_cpu_percent_avg": 2.1, "foreign_cpu_percent_peak": 9.8},
    "deploy": {"...": "..."}, "run": {"...": "..."}, "case": {"...": "..."}
  }
}
```

`start_s` is from the start of the call phase. Containers named `<prefix->slt-*` are the stack under
test; every other running container (another stack, `int-*`, anything else) is summed into
`foreign_cpu_percent`. The framework records it and withholds nothing: a verdict policy on it belongs to
the A/B script reading the sidecar. On Docker Desktop the figures are relative to the VM (`host`), not the
Mac. `run` and `work` include the harness's own polling reads of the target.

Not recorded: the Striim release and image ids (the run's other records carry them).

## Services

A test declares what it needs with `requires:`. Each service resolves once per session: an existing
instance when its `live_override_env` variable is set, else its compose file is brought up, or the
running container is reused. Service definitions are `scripts/live/services/<name>/service.yaml`;
the keys are documented in [../YOUR-OWN-SERVICES.md](../YOUR-OWN-SERVICES.md). The schemas are fixed
(`qasource`, `qatarget`) and shared, so tests keep apart by `${TID}` in object names; the framework
creates missing roles and schemas, and each run drops only the objects its ownership ledger
recorded ([design/lifecycle.md](design/lifecycle.md)).

Before a test resets Postgres it terminates any backend that is idle in a transaction holding a
lock on the objects it is about to drop (a writer whose last batch never reached its commit
policy), and prints one line per backend. A backend that is mid-statement is never killed; the DDL
waits 60 s and then fails naming the open transactions.

## Design notes

- [design/lifecycle.md](design/lifecycle.md): infrastructure ownership, run identity, the
  `lifecycle:` block, the ownership ledger.
- [design/c8-exact-data.md](design/c8-exact-data.md): exact comparison.
- [PERF_SPEC.md](PERF_SPEC.md): the integration tier's performance extension.
- [RELEASING.md](RELEASING.md): cutting a tagged release.

### Check typed, counted Spanner rows

The live engine modules `exactdata`, `canon` implement this check. Manifest loading validates the declared shape before runtime; ownership checks bind reads to the current attempt. See [TEST-YAML.md](../TEST-YAML.md) and the [07-spanner-exact fixture](../../samples/live/07-spanner-exact/README.md).

### Keep JSON token types in payload comparisons

The live engine modules `strictjson` implement this check. Manifest loading validates the declared shape before runtime; ownership checks bind reads to the current attempt. See [TEST-YAML.md](../TEST-YAML.md) and the [08-strict-json fixture](../../samples/live/08-strict-json/README.md).

### Check file bytes, hashes and the exact rolled inventory

The live engine modules `rawfile` implement this check. Manifest loading validates the declared shape before runtime; ownership checks bind reads to the current attempt. See [TEST-YAML.md](../TEST-YAML.md) and the [09-raw-file fixture](../../samples/live/09-raw-file/README.md).

### Prove no matching data arrived after a sentinel

The live engine modules `sinkprobe`, `nothing` implement this check. Manifest loading validates the declared shape before runtime; ownership checks bind reads to the current attempt. See [TEST-YAML.md](../TEST-YAML.md) and the [10-bounded-nothing fixture](../../samples/live/10-bounded-nothing/README.md).

### Control overlapping seed transactions and recovery commits

The live engine modules `transactions`, `diagnostics` implement this check. Manifest loading validates the declared shape before runtime; ownership checks bind reads to the current attempt. See [TEST-YAML.md](../TEST-YAML.md) and the [11-transaction-seeds fixture](../../samples/live/11-transaction-seeds/README.md).

### Check consistent target snapshots against committed prefixes

The live engine modules `snapshot_observer` implement this check. Manifest loading validates the declared shape before runtime; ownership checks bind reads to the current attempt. See [TEST-YAML.md](../TEST-YAML.md) and the [12-snapshot-observer fixture](../../samples/live/12-snapshot-observer/README.md).

### Reject replay duplicates with an append-only audit

The live engine modules `audit` implement this check. Manifest loading validates the declared shape before runtime; ownership checks bind reads to the current attempt. See [TEST-YAML.md](../TEST-YAML.md) and the [13-append-only-audit fixture](../../samples/live/13-append-only-audit/README.md).

### Interrupt inside an observed progress window

The live engine modules `progress` implement this check. Manifest loading validates the declared shape before runtime; ownership checks bind reads to the current attempt. See [TEST-YAML.md](../TEST-YAML.md) and the [14-progress-recovery fixture](../../samples/live/14-progress-recovery/README.md).

### Prove the fault was issued while its precondition held

The live engine modules `progress` implement this check. Manifest loading validates the declared shape before runtime; ownership checks bind reads to the current attempt. See [TEST-YAML.md](../TEST-YAML.md) and the [14-progress-recovery fixture](../../samples/live/14-progress-recovery/README.md).

### Prove the route transports a fresh marker after recovery

The live engine modules `recovery_sentinel` implement this check. Manifest loading validates the declared shape before runtime; ownership checks bind reads to the current attempt. See [TEST-YAML.md](../TEST-YAML.md) and the [16-recovery-sentinel fixture](../../samples/live/16-recovery-sentinel/README.md).

### Interrupt one named node and check flow placement

The live engine modules `node_fault` implement this check. Manifest loading validates the declared shape before runtime; ownership checks bind reads to the current attempt. See [TEST-YAML.md](../TEST-YAML.md) and the [17-one-node-failover fixture](../../samples/live/17-one-node-failover/README.md).
