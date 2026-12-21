# striim-testing-framework-utility

Test your Striim apps against a real Striim. You write a test as a folder: the app's TQL, the DDL
and seed data, the rows you expect, and a `test.yaml` that ties them together. `striim-test` creates
the tables, deploys and starts the app, waits until it has finished, compares the target with your
expected rows exactly, and cleans up. It runs against your own Striim server, or against a Striim
cluster it builds and starts in Docker.

It is for teams who build Striim apps, Open Processors or UDFs and want checks they can repeat on
every change and run in their own CI ([docs/SET-UP-YOUR-OWN-REPO.md](docs/SET-UP-YOUR-OWN-REPO.md#run-it-in-ci)).
The framework's own hermetic tests, which need no Striim or Docker, run on every pull request to it.

## Run your first test

You need Python 3.12 or later, git and Docker, plus either a Striim server of your own or your own
Striim license for the Docker one. The Docker one runs three Striim JVMs with a 16 GB heap each by
default; on a machine with less memory, lower `SLT_STRIIM_MEM_MAX`
([step 3b](docs/RUN-YOUR-FIRST-TEST.md#3b-docker-mode)). `python3 -V` shows which Python `python3` is; if it is older than 3.12
(as it often is on a Mac), use `python3.12` or newer in its place below. `.env.example` starts with a
dot, so `ls` hides it; `ls -a` shows it.

```
git clone https://github.com/striim/striim-testing-framework-utility.git striim-testing-framework-utility
cd striim-testing-framework-utility
python3 -m venv .venv && .venv/bin/pip install -e .     # python3 must be 3.12 or later
. .venv/bin/activate
cp .env.example .env
```

In `.env`, set `STRIIM_URL`, `STRIIM_USER` and `STRIIM_PASS` for your own Striim server, or leave
them unset for Docker mode and export a license in your shell
([RUN-YOUR-FIRST-TEST.md](docs/RUN-YOUR-FIRST-TEST.md), "Docker mode"). Then:

```
striim-test doctor --case samples/live/01-plain-replication
striim-test run samples/live/01-plain-replication
```

Exit code 0 means it passed. [docs/RUN-YOUR-FIRST-TEST.md](docs/RUN-YOUR-FIRST-TEST.md) has every
step in detail, with the output to expect and what to do when something fails.

## Install with pip (your own test repo)

If your tests live in your own repository (with a `gold-targets.yaml` manifest setting
`stateDir: .state`), you can install the `striim-test` CLI from a released wheel instead of
maintaining a framework checkout alongside your repo:

```
python3 -m venv .venv && . .venv/bin/activate     # python3 must be 3.12 or later
pip install "striim-testing-framework-utility==<version>"
test -f .env || cp .env.example .env              # initialize .env without overwriting an existing one
```

In `.env`, keep the live ownership settings for a shared stack (`SLT_INFRA_OWNERSHIP=shared` and
`SLT_KEEP_SERVICES=1`), and supply Striim (no Striim software is bundled in the wheel):

- **Native mode (your own Striim server):** set `STRIIM_URL`, `STRIIM_USER` and `STRIIM_PASS` in
  your project's `.env` alongside `SLT_INFRA_OWNERSHIP=shared` and `SLT_KEEP_SERVICES=1`.
- **Docker mode:** keep `SLT_INFRA_OWNERSHIP=shared` and `SLT_KEEP_SERVICES=1` in `.env`, and
  export `SLT_STRIIM_DEPS_MANIFEST=/path/to/deps-manifest.json` **in your shell** (not in `.env`),
  together with your Striim license settings (`COMPANY_NAME`, `CLUSTER_NAME`, `PRODUCT_KEY`,
  `LICENCE_KEY`) in your shell or `machine.env`
  ([docs/RUN-YOUR-FIRST-TEST.md](docs/RUN-YOUR-FIRST-TEST.md#3b-docker-mode)).

Then check and run your suite:

```
striim-test doctor --targets gold-targets.yaml
striim-test run --targets gold-targets.yaml
```

The first launch unpacks the verified framework payload into a per-project working copy under
`${XDG_DATA_HOME:-~/.local/share}/striim-test/<version>+<digest>/` on Linux
(`~/Library/Application Support/striim-test/...` on macOS). Later launches reuse that working copy
after re-verifying every shipped file and revalidating generated outputs:

- **Repair an altered working copy:** `striim-test repair --targets gold-targets.yaml` (or
  `striim-test repair --fetch` for the `fetch` working copy) builds a fresh generation beside the
  old one without editing in place or touching `.state/`.
- **Upgrade side by side:** each release gets its own versioned directory; installing, upgrading or
  uninstalling never removes an older working copy (running or stopped containers may still
  bind-mount it).
- **Inventory the launcher data directory (`striim-test cleanup`):** `striim-test cleanup` is a
  **report-only** inventory in this release (never deletes or modifies files; `--dry-run` is an
  accepted no-op alias). It separates proven retired generations of the invoking release from
  entries to preserve or verify before removing (other releases, unrecognized paths, staging
  directories, uncertain metadata, leased trees, and container-referenced or unknown Docker state).
  Before removing any directory by hand, verify ownership of its contents, retire that framework
  version across all virtual environments, remove stopped containers referencing it (`docker rm` or
  `docker compose down`), and recheck live use.

**Need to import `livetest`/`inttest` from Python or edit the framework?** Use an editable git
install instead:

```
pip install -e "git+https://github.com/striim/striim-testing-framework-utility.git@<tag>#egg=striim-testing-framework-utility"
```

**Known limits (pip wheel mode):** CLI-only scope (direct `import livetest`/`inttest` is not
supported); `--targets` or `GOLD_TARGETS` with literal `stateDir: .state` is required; one active
run per project working copy (exclusive lease covering the CLI and spawned pytest/runner children;
a user runner that closes inherited descriptors or spawns a detached descendant that outlives the
runner releases the lease when the runner exits — use separate project directories for parallel
runs of the same project); Docker mode uses a shell-exported `SLT_STRIIM_DEPS_MANIFEST` (and an
unmanaged Striim already answering at the default endpoint is reused as native, as in a clone);
external path overrides (`SLT_SERVICES_DIR`, `servicesRoots`) are caller-owned; native Windows is
unsupported (exits 2 — use Linux, WSL2 or macOS). See
[docs/SET-UP-YOUR-OWN-REPO.md](docs/SET-UP-YOUR-OWN-REPO.md#install-with-pip) for the full guide.

## The samples

| Sample | Shows | Prerequisites |
|---|---|---|
| `01-plain-replication` | an initial load, compared exactly with a hand-written golden | Postgres |
| `02-transform` | a CQ that changes each event before it is written | Postgres |
| `03-file-output` | an app that writes a file, and checking the file's contents (Docker mode only) | Postgres; Docker file access |
| `04-lifecycle-check` | a CDC app whose correct result is an empty target, and how `lifecycle:` proves it ran | Postgres CDC |
| `05-mysql-initial-load` | an initial load on MySQL | MySQL |
| `06-mysql-cdc` | binlog CDC on MySQL: inserts, an update and a delete | MySQL binlog CDC |
| `07-spanner-exact` | typed and counted Spanner rows; requires the Spanner service | Spanner service |
| `08-strict-json` | preserve JSON token types and reject undeclared fields; Docker file access | Postgres; Docker file access |
| `09-raw-file` | byte hashes, lengths and an exact file inventory; Docker file access | Postgres; Docker file access |
| `10-bounded-nothing` | no output in a bounded window after a file sentinel | Postgres CDC; Docker file access |
| `11-transaction-seeds` | overlapping sessions, savepoints and a transaction across recovery | Postgres CDC; STOP/restore |
| `12-snapshot-observer` | consistent snapshots of related target tables | Postgres CDC; transaction preservation; STOP/restore |
| `13-append-only-audit` | immutable delivery rows with counted multiset comparison | Postgres |
| `14-progress-recovery` | interrupt CDC inside a declared target progress window, with the fault-time evidence and the missed-window failure | Postgres CDC; STOP/restore |
| `16-recovery-sentinel` | fresh route proof after recovery and before assertions | Postgres CDC; STOP/restore |
| `17-one-node-failover` | kill one flow owner and prove survivor placement and complete data | Postgres CDC; Docker cluster, two app nodes and agent; `SLT_ENABLE_NODE_FAULTS=1`, set only on a dedicated disposable stack; **kills one app node** |
| `18-kafka-nothing` | no output in a bounded window after a Kafka sentinel; fresh owned topics | Postgres CDC; Kafka |
| `19-expect-halt` | a case that passes because the app halts, for the reason it names | Postgres |
| `20-spanner-json` | a Spanner JSON column copied with every member, type and array order, checked by `assert.json` | Spanner service |
| `bigquery-legacy-append` | finite legacy REST streaming into the local BigQuery emulator, with exact values and multiplicity | Postgres; a BigQuery emulator image you supply in `SLT_BIGQUERY_IMAGE` |
| `bigquery-batch-load` | finite direct CSV batch loads with default writer settings and typed exact rows; installed-client exact-boundary exclusion applies | Postgres; a BigQuery emulator image you supply in `SLT_BIGQUERY_IMAGE` |
| `bigquery-batch-merge` | bounded batch CDC MERGE with same-writer insert/delete witnesses and owned staging dataset | Postgres; a BigQuery emulator image you supply in `SLT_BIGQUERY_IMAGE` |

They are in `samples/live/`, each with a README. `samples/code/` holds two more that build and load
your own Java: an Open Processor and a UDF.

The framework does not build the BigQuery emulator image; supply one that meets
[scripts/live/services/bigquery/README.md](scripts/live/services/bigquery/README.md). Without
`SLT_BIGQUERY_IMAGE` the BigQuery samples are skipped (exit 3), and so is sample 17 without
`SLT_ENABLE_NODE_FAULTS=1`. `striim-test run samples/live` exits 0 only when every prerequisite in
the table is in place.

## A real-world example

[Striim-InitialLoad-ParallelLoader](https://github.com/striim/Striim-InitialLoad-ParallelLoader)
splits a large initial load into slices and runs each slice as its own Striim app. Its Postgres
quick start uses this framework: one `striim-test` case, `loader-slice`, starts Postgres and Striim
in Docker, deploys one slice app built from the loader's TQL template and compares its target rows
exactly. Only then does the full parallel load run. Clone the two repos side by side and run
`./quickstart.sh all --step` from the loader's `quickstart/postgres/` folder. That folder's README
also covers running against your own Striim server.

## Where to go next

[Visual reference](docs/reference.html): how the framework works, the Acme Retail walkthrough, and the documentation library (open in a browser).

[Documentation catalog](docs/CATALOG.md): every guide, grouped by audience.

**Start**
- [docs/START-HERE.md](docs/START-HERE.md): the ideas, in one page, and which doc to read for what.
- [docs/RUN-YOUR-FIRST-TEST.md](docs/RUN-YOUR-FIRST-TEST.md): from nothing to a passing sample.

**Write tests**
- [docs/WRITING-TESTS.md](docs/WRITING-TESTS.md): one test for your own app, step by step.
- [docs/TEST-YAML.md](docs/TEST-YAML.md): every `test.yaml` key.
- [docs/TESTING-YOUR-JAVA.md](docs/TESTING-YOUR-JAVA.md): tests that build and load an Open Processor or UDF.
- [docs/INTEGRATION-TESTS.md](docs/INTEGRATION-TESTS.md): an Open Processor or UDF tested without a Striim app.
- [docs/USING-AI.md](docs/USING-AI.md): working with any AI coding agent, with fill-in-the-blank prompt templates.

**Your setup**
- [docs/SET-UP-YOUR-OWN-REPO.md](docs/SET-UP-YOUR-OWN-REPO.md): your tests in your own repo, on a pinned framework version.
- [docs/SERVICES.md](docs/SERVICES.md): every database and emulator, how to reach it, and how to use your own.
- [docs/YOUR-OWN-SERVICES.md](docs/YOUR-OWN-SERVICES.md): adding a service, or your own image of a shipped one.
- [docs/SERVICENOW.md](docs/SERVICENOW.md): testing against your own ServiceNow instance.
- [docs/RUN-A-DOWNLOADED-EXAMPLE.md](docs/RUN-A-DOWNLOADED-EXAMPLE.md): running a component's published example.

**Reference**
- [docs/WHAT-IS-SUPPORTED.md](docs/WHAT-IS-SUPPORTED.md): run modes, platforms, releases, services and features, and what has been tested.
- [docs/TROUBLESHOOTING.md](docs/TROUBLESHOOTING.md): what you see, why, and the fix.

**Working on the framework itself:** [CONTRIBUTING.md](CONTRIBUTING.md) and [docs/internals/](docs/internals/ENGINE.md).

## What is in this repo

- `samples/`: the samples above.
- `templates/consumer-repo/`: a starter for your own test repo.
- `scripts/cli`: the `striim-test` command (`run`, `list`, `doctor`, `fetch`).
- `scripts/live`: the live test engine (`livetest`), its services and its own regression tests.
- `scripts/integration`: the integration test engine (`inttest`).
- `launcher/`: the pip-installed CLI launcher package.
- `tools/python/striim_api.py`: the Striim REST client both engines use.
- `docs/`: these docs.
- `examples/`: a worked example of a consumer repo (Acme Retail).
- `skills/`: the TQL authoring skill, for AI coding assistants that load skills.

The optional Teradata driver is Teradata's own, under Teradata's licence: see
[docs/SERVICES.md](docs/SERVICES.md), "Teradata". The drivers that Docker mode downloads are
likewise under their vendors' licenses.

## License

The [LICENSE](LICENSE) contains two parts: Striim software is subject to Striim's End User
License Agreement or Striim Cloud's Terms of Service, depending on deployment; code provided
in this repository falls under Elastic License 2.0 (ELv2).
