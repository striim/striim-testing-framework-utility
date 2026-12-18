#!/usr/bin/env python3
"""Write docs/SETTINGS.md: every setting the framework reads, where it may be set, and what it does.

Run it with the test environment: `.venv-test/bin/python tools/settings_reference.py`. `--check`
changes nothing and exits 1 when docs/SETTINGS.md is out of date. Which files may hold a setting
comes from livetest.paths and the service definitions. Each service's settings and Docker defaults
come from its service.yaml and compose file. Every other setting is described below; one with no
description stops the build, naming it.
"""
from __future__ import annotations

import argparse
import os
from pathlib import Path
import re
import sys

import yaml

ROOT = Path(__file__).resolve().parents[1]
OUTPUT = Path("docs/SETTINGS.md")
for _sub in ("scripts/cli", "scripts/integration", "scripts/live"):
    sys.path.insert(0, str(ROOT / _sub))
from livetest import paths  # noqa: E402

# Core settings: (name, default, what it does). A default of None is read from a compose file.
SECTIONS = (
    ("Striim", (
        ("STRIIM_URL", "unset: Docker mode",
         "Root URL of your own Striim server, with no path. Unset, a run builds and starts a Striim "
         "cluster in Docker."),
        ("STRIIM_USER", "`admin`", "A Striim user allowed to create and drop apps."),
        ("STRIIM_PASS", "the Docker cluster's, `striim`", "That user's password."),
        ("STRIIM_PASSWORD", "", "Another name for `STRIIM_PASS`."),
        ("STRIIM_API_TIMEOUT", "`10,600`",
         "Timeout on Striim REST calls, in seconds: `600` (read), `10,600` (connect,read), or `0` for "
         "none. Login and read-only polls use `10,120`; jar LOAD and UNLOAD use none."),
        ("STRIIM_HOME", "unset: Striim 5.4.2",
         "A Striim install. Docker mode builds its image from this install's release and reads the "
         "license from its `conf/startUp.properties`; Open Processor and UDF jars compile against it."),
        ("COMPANY_NAME", "", "Docker mode's license, with the next three, when `STRIIM_HOME` is unset or "
                             "has no license: `CompanyName` in `startUp.properties`."),
        ("CLUSTER_NAME", "", "License: `WAClusterName`."),
        ("PRODUCT_KEY", "", "License: `ProductKey`."),
        ("LICENCE_KEY", "", "License: `LicenceKey`."),
        ("SLT_STRIIM_VIEW_HOST", "`localhost`; `host.docker.internal` for the Docker cluster",
         "The host Striim reaches every service by. Set it when your Striim reaches them under "
         "another name, such as a Striim in a Docker container of your own."),
        ("SLT_SERVICES_HOST", "`localhost`",
         "The host the Docker cluster is reached on. With `STRIIM_URL` unset, Striim's URL is "
         "`http://<this host>:9080`."),
        ("SLT_STRIIM_NATIVE_ONLY", "unset", "`1`: use only the Striim at `STRIIM_URL`; fail rather than "
                                            "start a Striim in Docker."),
        ("SLT_STRIIM_BOOT_WAIT", "`300`", "Seconds to wait for a starting Docker cluster to accept a "
                                          "login."),
        ("SLT_CLUSTER_SETTLE", "`20`", "Seconds to let a just-formed Docker cluster settle before the "
                                       "first deploy."),
    )),
    ("Ownership and cleanup", (
        ("SLT_INFRA_OWNERSHIP", "unset: a run refuses to start",
         "`shared`: reuse what is running, start what is missing, never tear it down (needs "
         "`SLT_KEEP_SERVICES=1`). `exclusive`: take a fresh stack, refuse if a Striim already answers, "
         "and tear everything down at the end, `--parallel` included."),
        ("SLT_KEEP_SERVICES", "unset", "`1`: keep the cluster and service containers after the run. "
                                       "Required with `shared`."),
        ("SLT_SHARED_PROVISION", "unset (`1`)",
         "Under `shared`, `0`: never start a missing service; the case fails and names "
         "`SLT_SHARED_PROVISION=1 python -m livetest.cli start <service>` (`livetest.cli start` reads this "
         "setting too). For a lane that must not start shared services. Any value other than `1` or `0` is "
         "refused."),
        ("SLT_KEEP_RESOURCES", "unset", "`1`: keep each test's app, tables and slots whatever the result "
                                        "(`--keep-resources`)."),
        ("SLT_KEEP_RESOURCES_ON_ERROR", "unset",
         "`1`: the same, for failed tests only. Replication slots are dropped; the teardown prints the "
         "SQL that recreates them."),
        ("SLT_ALLOW_NO_CLUSTER", "unset", "`1`: do not fail a run in which every case skipped for missing "
                                          "infrastructure."),
    )),
    ("Where things are", (
        ("GOLD_TARGETS", "unset: the framework clone's own cases",
         "Your project manifest, `gold-targets.yaml`; the same as `--targets`."),
        ("SLT_PROJECT_ROOT", "the clone root",
         "The project: case ids, `example:` and `jar:` paths are relative to it, and its `.env` is "
         "the one read. Only the shell's value says where that `.env` is."),
        ("SLT_FRAMEWORK_HOME", "the clone's `scripts/`", "The framework checkout."),
        ("SLT_LIVE_CASES", "`scripts/live/regression`",
         "The live case root, or several separated by `:` (`;` on Windows). `striim-test run PATH` "
         "runs only cases under it."),
        ("SLT_INT_CASES", "`scripts/integration/regression`",
         "The integration case root. The framework ships one sample case there "
         "(`op/referenceop/referenceop-adds-processed`); set it to your own cases."),
        ("SLT_SERVICES_DIR", "`scripts/live/services`", "Live service definitions."),
        ("SLT_INT_SERVICES_DIR", "`scripts/integration/services`", "Integration service definitions."),
        ("SLT_STATE_DIR", "`scripts/live`", "Run directories and coordination files."),
        ("SLT_CASE_RECORDS", "`<project>/.local-evidence/case-records`",
         "Per-case run records (`livetest/caserecord.py`), written by every live and integration run "
         "for a consumer's incremental certification; `off` writes none."),
        ("SLT_MACHINE_ENV", "`${XDG_CONFIG_HOME:-$HOME/.config}/striim-test/machine.env`",
         "The machine-wide settings file."),
        ("SLT_FRAMEWORK_DOTENV", "the clone's `.env`",
         "A file to read in place of the framework clone's `.env`. That layer is read whether or not "
         "`SLT_PROJECT_ROOT` is set, below the project's `.env`; a file that does not exist reads as empty."),
        ("SLT_LOCK_DIR", "`/tmp/slt-locks`",
         "The coordination directory every run on the machine shares (mode 1777)."),
    )),
    ("Running", (
        ("SLT_PARALLEL", "unset", "`1`: allow pytest-xdist (`-n`) and give each test its own name tokens. "
                                  "`striim-test run --parallel` sets it."),
        ("SLT_RUN_DISABLED", "unset", "`1`: run tests marked `disabled:` or `disabled_parallel:`."),
        ("SLT_SPANNER_WORKER_GRPC_BASE_PORT", "`9310`",
         "A parallel run's per-worker Spanner emulators (`spanner_emulator: per_worker`): worker `gw<N>` "
         "publishes gRPC on this port plus N. Give a second run on the machine its own."),
        ("SLT_SPANNER_WORKER_REST_BASE_PORT", "`9410`", "The same, for the emulators' REST port."),
        ("SLT_UI_FORM", "unset",
         "Save every component of each case's app as the Flow Designer would, between the TQL's "
         "`CREATE`s and its first `DEPLOY`/`START APPLICATION`, so a value only the UI sends reaches "
         "the adapter. `replay`: re-save over the UI's websocket call, one `[slt] ui-form` line per value "
         "it changes. `browser`: re-save in the Flow Designer with headless Chromium; the case fails if "
         "the UI or the server refuses Save or the UI sends a different form from `replay`. Needs the "
         "`ui` extra (`pip install -e '.[ui]'`; `browser` also `playwright install chromium`). "
         "`drop_recreate_app` and `alter_recompile` actions deploy as written."),
        ("SLT_SKIP_VERIFY", "unset",
         "`1`: run each test until it is RUNNING with its data flowed, then skip every assertion and "
         "the `recover:` phase and report it skipped. For debugging by hand, with "
         "`SLT_KEEP_RESOURCES=1`."),
        ("SLT_EMULATORS", "unset", "`1`: opt in to every service that declares `opt_in_env`."),
        ("SLT_PRE_UP", "unset", "`0`: turn off every service's `pre_up` hook."),
        ("SLT_OP_RETRY_FAILED", "unset", "`1`: retry loading an Open Processor jar that already failed "
                                         "twice at the same bytes in this run."),
        ("SLT_RECOVER_RESTORE_TIMEOUT", "`600`", "Seconds a `recover:` phase allows for its restore."),
        ("SLT_RESOURCE_SAMPLING", "unset (off)",
         "`1`: sample container CPU and memory (`docker stats`, every container) and the Striim JVMs' heap, "
         "GC and CPU (their JMX exporters, every 5 s) for the whole run, and add each case's figures per "
         "window to its record in the `.slt.json` sidecar as `resources` "
         "([ENGINE.md](internals/ENGINE.md#resource-sampling)). Refused in a parallel run and with "
         "`SLT_SERVICES_HOST` set. A sampling error is recorded, never fails a case."),
        ("SLT_STACK_PREFIX", "unset", "Run a second, independent stack on the same machine: its "
                                      "containers and cleanup carry this prefix. Lowercase letters, digits and dashes, starting "
                                      "with a letter or digit."),
        ("SLT_JDK<release>_HOME", "on macOS, the JDK `java_home` finds",
         "The JDK that builds Open Processor and UDF jars for that Java release, for example "
         "`SLT_JDK17_HOME`. Off macOS the JDK comes only from here."),
        ("SLT_PREBUILT_JAR_<MODULE>", "unset: build the module",
         "A jar to test in place of building that module, for example `SLT_PREBUILT_JAR_REFERENCEOP` "
         "for `ReferenceOp`; a folder is searched for the module's jar. Wins over the next two "
         "([TESTING-YOUR-JAVA.md](TESTING-YOUR-JAVA.md))."),
        ("SLT_PREBUILT_JAR", "unset", "A jar, or a folder, for every module the run builds."),
        ("SLT_PREBUILT_DIR", "unset", "A folder holding one jar per module and series."),
        ("STRIIM_BUILD_<version>", "unset",
         "The build matrix: one line per Striim release you build for, the version with `_` for "
         "`.` and an install path as the value, for example `STRIIM_BUILD_5_4_2=/opt/striim-5.4.2`. "
         "A relative path is taken from the matrix file's folder. The releases it names, with "
         "`STRIIM_HOME`'s, decide the version suffix of every jar's file name "
         "([TESTING-YOUR-JAVA.md](TESTING-YOUR-JAVA.md))."),
        ("SLT_BUILD_MATRIX_ENV", "`.env` in the project root",
         "The file the build matrix is read from; a relative path is taken from the project root."),
        ("FTC_PUBLISHER_RELEASES_ENV", "unset",
         "Deprecated older name for `SLT_BUILD_MATRIX_ENV`, read only when that is unset; it will "
         "be removed in a later release."),
        ("SLT_BIND_ADDRESS", "unset: this machine and its containers",
         "The host address every service port the framework starts is published on, for example "
         "`0.0.0.0` for every interface. Unset, a framework run publishes on `127.0.0.1` and, on a "
         "Linux engine, the Docker bridge gateway that containers reach the host on; nothing is "
         "reachable from another machine, so forward a port over SSH. A plain `docker compose up` "
         "with it unset publishes on every interface, as before ([SERVICES.md](SERVICES.md))."),
    )),
    ("The Docker Striim cluster", (
        ("SLT_STRIIM_PRIMARY_CPUS", None,
         "CPUs the primary node may use; `0` is no limit. The license caps the CPUs a cluster counts "
         "(24 in the tested licenses), and each node counts every CPU it sees, so on a machine with "
         "more than 12 CPUs cap both nodes, for example 12 each."),
        ("SLT_STRIIM_NODE_CPUS", None, "CPUs the second node may use; `0` is no limit."),
        ("SLT_STRIIM_MEM_MAX", None, "Java heap of each node. Lower it on a modest machine or before "
                                     "running several stacks."),
        ("SLT_STRIIM_MEM_LIMIT", None, "Memory limit of each node's container; `0` is no limit."),
        ("SLT_STRIIM_JAVA_SYSTEM_PROPERTIES", None,
         "Extra Java system properties for the nodes, for example `-Djava.awt.headless=true`."),
        ("SLT_STRIIM_DEPS_MANIFEST", "unset",
         "A manifest of the Striim installers you already have, to skip the 6.3 GB download "
         "([RUN-YOUR-FIRST-TEST.md](RUN-YOUR-FIRST-TEST.md) has the format)."),
        ("SLT_STRIIM_MIN_FREE_GB", "`35`", "Free Docker disk, in GB, a first image build requires."),
        ("SLT_TERADATA_JDBC", "unset",
         "`1`: fetch Teradata's JDBC driver from Maven Central and build it into the Striim image, for "
         "the `teradata` service. Teradata's licence for the driver applies "
         "([SERVICES.md](SERVICES.md), Teradata)."),
        ("SLT_STRIIM_TRYOUT_JARS", "unset: the stock image",
         "Patched product jars to run the cluster with, each `server:`, `agent:` or `both:` and an absolute "
         "path, comma-separated; `=<jar>` names the jar it replaces. Docker mode only "
         "([TRYOUT-JARS.md](TRYOUT-JARS.md))."),
        ("SLT_STRIIM_HTTP_HOST_PORT", None, "Host port of the console and REST API."),
        ("SLT_ENABLE_NODE_FAULTS", "unset (disabled)",
         "Set to `1` only on a dedicated disposable stack to permit node faults and publish the secondary API."),
        ("SLT_STRIIM_NODE_HTTP_HOST_PORT", "`9082` when enabled",
         "Host port of the second node's REST API; published only with `SLT_ENABLE_NODE_FAULTS=1`."),
        ("SLT_STRIIM_HTTPS_HOST_PORT", None, "Host port of HTTPS."),
        ("SLT_STRIIM_JMX_HOST_PORT", None, "Host port of the primary's JMX Prometheus exporter."),
        ("SLT_STRIIM_NODE_JMX_HOST_PORT", None, "Host port of the second node's JMX exporter."),
        ("SLT_STRIIM_AGENT_JMX_HOST_PORT", None, "Host port of the agent's JMX exporter."),
        ("SLT_STRIIM_DEBUG", "unset (off)",
         "`1`: run the primary's JDWP remote debugger, published on `127.0.0.1` only. JDWP has no "
         "authentication; from another machine, forward the port over SSH."),
        ("SLT_STRIIM_DEBUG_HOST_PORT", "`8787` when enabled",
         "Host port of the primary's JDWP remote debugger; published only with `SLT_STRIIM_DEBUG=1`."),
    )),
    ("Integration tier", (
        ("INT_STACK_PREFIX", "unset", "Run a second integration stack on the same machine, with its own "
                                      "containers and state. Lowercase letters, digits and dashes, starting with a letter or "
                                      "digit."),
        ("INT_KEEP_SERVICES", "unset", "`1`: leave the service containers running after the session, for "
                                       "fast local iteration."),
        ("INT_KEEP_RESOURCES", "unset", "`1`: keep each case's resources after it runs."),
        ("INT_EMULATORS", "unset", "`1`: opt in to every integration service that declares "
                                   "`opt_in_env`."),
        ("INT_VARIANT", "unset: every variant",
         "Run only this variant of each case, to iterate on one engine without starting every "
         "database. A name that matches no variant of any collected case is a usage error; "
         "otherwise the run prints the narrowing."),
        ("INT_EMPTY_SELECTION_OK", "unset",
         "`1`: a run whose `-m` deselects every item exits 0, not 5 (for a runner's marker-split "
         "passes)."),
        ("INT_VARIANT_ITEMS", "unset: `1`",
         "`1`: each variant group of a case is its own item (`case[variant]`), marked and "
         "provisioned for its services only. `0`: the whole case is one item."),
        ("INT_VARIANT_WORKERS", "unset: `1`, serial",
         "With `INT_VARIANT_ITEMS=0`: how many of a case's variants drive at once. Variants on one "
         "service share a worker; Spanner variants run alone, after the others."),
        ("INT_EXTRA_CLASSPATH", "unset", "Jars added to the harness classpath, such as a JDBC driver kept "
                                         "elsewhere."),
        ("INT_PG_ALLOW_DESTRUCTIVE_RESET", "unset",
         "`1`: allow the Postgres reset, a cascading drop of the test schemas, on a database other than "
         "the sandbox `intdb`."),
        ("INT_ALLOW_CONCURRENT_SESSIONS", "unset", "`1`: allow a second integration session on the same "
                                                   "stack at the same time."),
        ("INT_ALLOW_ALL_SKIPPED", "unset", "`1`: do not fail a run in which every case skipped because a "
                                           "service or Docker was missing. A case skipped because its "
                                           "module could not be built (no `STRIIM_HOME`, `mvn` or JDK) "
                                           "still fails the run, even when other cases passed."),
    )),
)
# Service settings no service.yaml field explains.
SERVICE_EXTRAS = {
    "SLT_VERTICA_EON_BASE": (None, "Base image the nodes are built from: a local image built from the default, "
                             "for a build without network access."),
    "SLT_VERTICA_EON_SUBNET": ("`172.16.250`", "First three octets of the /24 the two nodes get static IPs in (`.11`, `.12`). "
                               "Give each stack running at once its own."),
    "INT_VERTICA_EON_BASE": (None, "Base image the nodes are built from: a local image built from the default, "
                             "for a build without network access."),
    "INT_VERTICA_EON_SUBNET": ("`172.16.240`", "First three octets of the /24 the two nodes get static IPs in (`.11`, `.12`). "
                               "Give each stack running at once its own."),
    "SLT_BIGQUERY_WRITER_ENDPOINT": (None, "Local IPv4 HTTP endpoint for the writer's documented PSC property."),
    "SLT_BIGQUERY_TOKEN_URI": (None, "Dedicated local fake OAuth endpoint ending in `/token`."),
    "SLT_BIGQUERY_IMAGE": (None, "Required user-supplied qualified emulator image, already present locally; the framework does not build it. Retain its digest in qualification evidence."),
    "SLT_BIGQUERY_TOKEN_IMAGE": (None, "Override the dedicated fake token server image; use a pinned digest."),
    "SLT_PG_FIXTURE_TIMEOUT": (None,
        "Optional live-engine Postgres fixture statement deadline in positive finite seconds, at most "
        "2147483.647. Also opts into a lock deadline of min(15 seconds, half the statement budget). "
        "Manifest fixture_timeout takes precedence. Unset: no new statement/lock policy for DDL or seed; "
        "existing bulk-load fixtures retain server defaults. Passive diagnostics stay enabled."),
    "SLT_PG_IDLE_TRANSACTION_TIMEOUT_MS": (None,
        "Optional disposable Postgres idle-transaction deadline for qasource/qatarget in sltdb, "
        "including Striim sessions. Positive integer milliseconds, at most 2147483647; unset removes "
        "the policy. Validated before compose; reapplied on every bring-up, including reuse, for new connections. External databases are unchanged."),
    "INT_PG_IDLE_TRANSACTION_TIMEOUT_MS": (None,
        "Optional disposable integration Postgres idle-transaction deadline for qasource/qatarget in intdb. "
        "Positive integer milliseconds, at most 2147483647; unset removes the policy. Validated before "
        "compose; reapplied on every bring-up, including reuse, for new connections. External databases are unchanged."),
    "SLT_MSSQL_BOOTSTRAP_PASSWORD": ("`QAtestuser1`",
                                     "The strong `sa` password the container boots with; the setup then "
                                     "sets the test password."),
    "SLT_GCS_EXTERNAL_URL": (None, "The URL the emulator gives out for its own objects."),
    "INT_GCS_EXTERNAL_URL": (None, "The URL the emulator gives out for its own objects."),
    "SLT_GCS_PUBLIC_HOST": (None, "The host name the emulator gives out for its own objects."),
    "INT_BIGTABLE_CREDENTIALS": (None,
        "Your own instance: path of a service-account key file (in `.env`, relative to its folder). Set, "
        "the settings are validated as real Cloud Bigtable (`INT_BIGTABLE_PROJECT` and "
        "`INT_BIGTABLE_INSTANCE` required, no default; `INT_BIGTABLE_HOST`/`PORT` and "
        "`BIGTABLE_EMULATOR_HOST` must be unset). Validation only for now: the services still run the "
        "emulator (`inttest/bigtablereal.py`)."),
}
# Set by the framework for its own processes: (names, what they carry).
FRAMEWORK_SET = (
    (("SLT_BIGQUERY_GOMEMLIMIT",), "BigQuery Go memory budget, derived as 5/8 of SLT_BIGQUERY_MEM_LIMIT before Compose starts"),
    (("SLT_FRAMEWORK_MODE",), "how `striim-test` started the engine"),
    (("SLT_RUN_EPOCH", "SLT_RUN_IDENTITY"), "the run's id and its `identity.json`, shared by every engine "
                                            "process of one run"),
    (("SLT_INVOCATION_ID",), "the id of one engine process, recorded in its evidence"),
    (("STRIIM_TEST_GUARD",), "marks a pytest that `striim-test` started"),
    (("SLT_OPS_PRELOADED", "SLT_PREFLIGHT_ATTEMPT", "SLT_PREFLIGHT_CLEANUP_SERVICES",
      "SLT_PREFLIGHT_OUTCOMES_PATH"), "the pre-flight that loads shared Open Processors once before "
                                      "parallel runs"),
    (("SLT_SERVICE_DIR", "SLT_LIVE_SERVICE_DIR", "SLT_FRAMEWORK_PYTHON"),
     "given to a service's `pre_up` hook ([YOUR-OWN-SERVICES.md](YOUR-OWN-SERVICES.md))"),
    (("SLT_LIFECYCLE_FAULT",), "fault injection for the framework's own lifecycle tests"),
)
RETIRED = {"SLT_MODE": "SLT_FRAMEWORK_MODE", "SLT_FRAMEWORK": "SLT_FRAMEWORK_HOME"}
# Names the code holds that are not settings: tokens it fills in itself, and variables other
# programs define (pytest-xdist's worker id, the JDK's JAVA_HOME, the Spanner and Bigtable
# clients' emulator hosts, a Kafka container's own environment).
NOT_SETTINGS = {"SLT_BIGQUERY_GOMEMLIMIT", "STRIIM_RELEASE", "STRIIM_VERSION", "STRIIM_SERIES", "STRIIM_WEB_URL", "TID",
                "STRIIM_PRIMARY_SERVER", "STRIIM_SECONDARY_SERVER", "STRIIM_AGENT_SERVER",
                "PYTEST_XDIST_WORKER", "JAVA_HOME", "SPANNER_EMULATOR_HOST", "KAFKA_BROKER_ID",
                "KAFKA_ZOOKEEPER_CONNECT", "BIGTABLE_EMULATOR_HOST",
                "SLT_BIND_GATEWAY", "SLT_SPANNER_WORKER_SUFFIX"}

NAMES = {"postgres": "PostgreSQL", "oracle": "Oracle", "mssql": "SQL Server", "sqlserver": "SQL Server",
         "mysql": "MySQL", "mariadb": "MariaDB", "vertica": "Vertica", "vertica-eon": "Vertica Eon mode",
         "minio": "MinIO", "kafka": "Kafka", "spanner": "Spanner emulator",
         "gcs": "GCS emulator", "bigquery": "BigQuery emulator", "bigtable": "Bigtable emulator", "teradata": "Teradata", "servicenow": "ServiceNow"}
FIELDS = {
    "writer_endpoint": "the writer's local IPv4 HTTP PSC endpoint",
    "token_uri": "the dedicated local fake OAuth /token URI",
    "host": "your own instance's host: set it to use that instead of the container",
    "port": "its port", "dbname": "the database", "database": "the database", "bucket": "the bucket",
    "admin_user": "the admin account, which makes the test accounts and schemas and cleans up",
    "admin_password": "the admin account's password",
    "user": "the account the tests connect as", "password": "that account's password",
    "source_user": "the account a test's source side uses", "source_password": "its password",
    "source_schema": "the schema source tables are made in",
    "target_user": "the account a test's target side uses", "target_password": "its password",
    "target_schema": "the schema target tables are made in",
    "cdc_user": "the account CDC reads with", "cdc_password": "its password",
    "service": "service name of the pluggable database", "cdb_service": "service name of the container "
                                                                          "database",
    "project": "the project id", "instance": "the instance", "gsql_db": "GoogleSQL-dialect database",
    "pg_db": "PostgreSQL-dialect database", "admin_port": "its REST admin port",
    "secondary_port": "the port of the node in the secondary subcluster",
    "credentials": "path of a service-account key file (in `.env`, relative to its folder); set, the "
                   "tests use real Cloud Spanner, not the "
                   "emulator ([SERVICES.md](SERVICES.md#real-cloud-spanner))",
    "src_bucket": "the bucket source objects go in", "tgt_bucket": "the bucket target objects go in",
    "src_topic": "the source topic", "tgt_topic": "the target topic",
    "broker_port": "the broker port Striim connects to", "registry_port": "schema registry port",
    "zookeeper_port": "ZooKeeper client port", "token_port": "the fake OAuth token server's port",
    "scheme": "`http` or `https`", "client_id": "OAuth client id", "client_secret": "OAuth client secret",
}
SUFFIXES = (
    ("_VIEW_HOST", "The host Striim reaches it by, when that differs from this machine's."),
    ("_HOST_PORT", "Host port the container publishes; change it when the port is in use."),
    ("_CLIENT_PORT", "Host port the container publishes; change it when the port is in use."),
    ("_CPUS", "CPUs the container may use."),
    ("_MEM_LIMIT", "Memory limit of the container."),
)
LANES = "Paths, ports, the stack prefix and `STRIIM_URL`"
CORE = {name for _, rows in SECTIONS for name, _, _ in rows}


def compose_defaults(text: str) -> dict:
    """NAME -> default for each ``${NAME:-default}`` or ``${NAME-default}``; a default may hold
    another ``${...}``."""
    out = {}
    for m in re.finditer(r"\$\{([A-Z][A-Z0-9_]*):?-", text):
        depth, i = 1, m.end()
        while i < len(text) and depth:
            depth += {"{": 1, "}": -1}.get(text[i], 0)
            i += 1
        out.setdefault(m.group(1), text[m.end():i - 1])
    return out


def code(value) -> str:
    """A value read from a service or compose file, as code; nothing for no value."""
    return "" if value is None or str(value) == "" else f"`{value}`"


def service_settings(services: Path) -> list:
    """[(title, [(name, default, text)])] for every service folder under ``services``."""
    from livetest.service_env import compose_keys
    out = []
    for file in sorted(services.glob("*/service.yaml")):
        raw = yaml.safe_load(file.read_text()) or {}
        compose = file.parent / raw["compose"] if raw.get("compose") else None
        text = compose.read_text() if compose and compose.is_file() else ""
        defaults, compose_vals = raw.get("docker_defaults") or {}, compose_defaults(text)
        required = set(raw.get("required_env") or ())
        rows, seen = [], set()
        # A dependency's own settings (vertica-eon's compose reads SLT_MINIO_HOST_PORT) stay under it.
        theirs = set()
        for dep in raw.get("depends_on") or ():
            dep_file = services / dep / "service.yaml"
            if not dep_file.is_file():
                continue
            dep_raw = yaml.safe_load(dep_file.read_text()) or {}
            dep_compose = services / dep / dep_raw["compose"] if dep_raw.get("compose") else None
            theirs |= set((dep_raw.get("docker_env") or {}).values()) | set((dep_raw.get("live_env") or {}).values())
            if dep_compose and dep_compose.is_file():
                theirs |= set(compose_keys(dep_compose.read_text()))

        def add(name, default, what):
            if name and name not in seen and name not in CORE:
                seen.add(name)
                rows.append((name, default, what))
        for field, name in (raw.get("live_env") or {}).items():
            what = FIELDS.get(field) or field.replace("_", " ")
            if file.parent.name == "oracle" and field == "admin_user":
                what = "the optional observer admin account, owning database logon triggers in the data PDB"
            if name == "SLT_MYSQL_ADMIN_USER":
                what = "the admin account, which makes missing schemas and cleans up; it never creates or changes an account"
            if file.parent.name == "teradata" and field in ("user", "password"):
                what = FIELDS["admin_" + field]
            if field == "host" and compose is None:
                what = ("your own instance's host. The framework ships no container for this service: with "
                        "this unset, its tests skip")
            add(name, code(defaults.get(field)), ("**Required.** " if name in required else "")
                + ("Your own instance: " + what + "." if field != "host" else what[0].upper() + what[1:] + "."))
        for field, name in (raw.get("docker_env") or {}).items():
            add(name, code(compose_vals.get(name, defaults.get(field))),
                "Host port the container publishes" + ("" if field == "port" else " for "
                + (FIELDS.get(field) or field).removeprefix("its ")) + "; change it when the port is in use.")
        for name in (raw.get("opt_in_env"), *sorted(compose_keys(text))):
            if (name and name not in seen and name not in CORE and name not in NOT_SETTINGS
                    and name not in theirs and file.parent.name != "striim"):
                add(name, code(compose_vals.get(name)), describe(name)[1])
        rows.sort(key=lambda row: row[0] != raw.get("live_env", {}).get("host"))   # the host row first
        out.append((file.parent.name, rows, compose is None))
    return out


def describe(name: str) -> tuple:
    if name in SERVICE_EXTRAS:
        return SERVICE_EXTRAS[name]
    for suffix, what in SUFFIXES:
        if name.endswith(suffix):
            return None, what
    raise SystemExit(f"settings_reference: no description for {name}; add one to tools/settings_reference.py")


# Read outside the settings files' layers, from a file of its own.
MATRIX = "STRIIM_BUILD_<version>"


def where(name: str, allowed: set) -> str:
    if name == MATRIX:
        return "shell, matrix file"
    if name not in allowed:
        return "shell"
    if name in paths.LICENCE_KEYS:
        return "shell, machine"
    return "shell, `.env`" + ("" if paths.lane_key(name) else ", machine")


def cell(value) -> str:
    return "" if value is None else str(value)


def table(rows, allowed, header="Default") -> list:
    lines = [f"| Setting | Where | {header} | What it does |", "|---|---|---|---|"]
    for name, default, what in rows:
        lines.append(f"| `{name}` | {where(name, allowed)} | {cell(default)} | {what} |")
    return lines


def build() -> str:
    from livetest.service_env import declarations
    declared = {k for k in declarations({"SLT_FRAMEWORK_DOTENV": os.devnull}) if k not in NOT_SETTINGS}
    allowed = set(paths.KEYS) | set(paths.SERVICE_KEYS) | set(paths.LICENCE_KEYS) | declared
    striim = compose_defaults((ROOT / "scripts/live/services/striim/compose.yaml").read_text())
    live = [s for s in service_settings(ROOT / "scripts/live/services") if s[0] != "striim"]
    integration = service_settings(ROOT / "scripts/integration/services")
    listed = {n for _, rows in SECTIONS for n, _, _ in rows}
    listed |= {n for _, rows, _ in live + integration for n, _, _ in rows}
    # Service settings no service file names (view hosts, extras): file them under their service.
    prefixes = {"PG": "postgres", "POSTGRES": "postgres", "ORA": "oracle", "ORACLE": "oracle",
                "MSSQL": "mssql", "MYSQL": "mysql", "MARIADB": "mariadb", "VERTICA": "vertica", "VERTICA_EON": "vertica-eon",
                "MINIO": "minio", "KAFKA": "kafka",
                "SCHEMA": "kafka", "ZOOKEEPER": "kafka", "SPANNER": "spanner", "GCS": "gcs",
                "TOKEN": "gcs", "BIGQUERY": "bigquery", "BIGTABLE": "bigtable", "TERADATA": "teradata", "SERVICENOW": "servicenow"}
    for name in sorted((allowed | set(SERVICE_EXTRAS)) - listed - set(paths.LICENCE_KEYS)):
        tier, _, rest = name.partition("_")
        service = prefixes.get("_".join(rest.split("_")[:2])) or prefixes.get(rest.split("_")[0])
        group = live if tier == "SLT" else integration
        match = [rows for svc, rows, _ in group if svc == service or (svc, service) == ("sqlserver", "mssql")]
        if not service or not match:
            raise SystemExit(f"settings_reference: {name} belongs to no section; describe it in "
                             "tools/settings_reference.py")
        default, what = describe(name)
        match[0].append((name, default or "", what))
    out = [
        "# Settings", "",
        "<!-- Generated by tools/settings_reference.py; edit that file, not this one. -->", "",
        "Every setting the framework reads: where you can set it, its default, and what it does.",
        "`tests/test_settings_reference.py` fails when the code reads a setting this page does not list.", "",
        "## Where settings come from", "",
        "Highest first: your shell's environment, then `.env` in your project root (`SLT_PROJECT_ROOT`), "
        "then the framework clone's own `.env` (or the file `SLT_FRAMEWORK_DOTENV` names), then the machine "
        "file `${XDG_CONFIG_HOME:-$HOME/.config}/striim-test/machine.env` (or the file `SLT_MACHINE_ENV` "
        "names). Without `SLT_PROJECT_ROOT` the project is the clone, and its `.env` is read once. The clone's "
        "`.env` is read under a project root too, so a value left in it, such as `SLT_PG_HOST`, reaches your "
        "project's runs unless your project's `.env` or your shell sets it. "
        "The **Where** column says which of them a setting is read from:", "",
        "- **shell**: only from the environment. In `.env` it is not read.",
        "- **`.env`**: from the environment, the project's `.env` or the clone's `.env`.",
        "- **machine**: from the machine file too. " + LANES + " are never read from it, so two "
        "checkouts on one machine stay apart; license keys are read from the shell or the machine file "
        "only, never `.env`.",
        f"- **matrix file**: `{MATRIX}` only, from the environment or the build matrix file: `.env` in "
        "your project root, or the file `SLT_BUILD_MATRIX_ENV` names. Only `STRIIM_BUILD_` lines are "
        "read from it, so the matrix can share your `.env`.", "",
        "Start from your repository's `.env.example`. `striim-test doctor` lists the settings that are "
        "set and where each came from.", "",
        "**Switches.** A setting described below as `` `1`: ... `` or `` `0`: ... ``, `SLT_ENABLE_NODE_FAULTS` "
        "and a service's `opt_in_env` are switches: `1` is on and `0` is off. Unset is off, except "
        "`SLT_PRE_UP` and `INT_VARIANT_ITEMS`, which are on. Any other value, `true` and `yes` included, "
        "is a settings mistake: the run stops with exit 2 before any test, and `striim-test doctor` "
        "names it.", "",
    ]
    for title, rows in SECTIONS:
        if title == "Integration tier":
            continue
        out += [f"## {title}", ""]
        out += table([(n, code(striim.get(n)) if d is None else d, w) for n, d, w in rows], allowed)
        out.append("")
    out += ["## Services", "",
            "To use your own database instead of the container the framework starts, set its host (the "
            "first row); the other settings default to the container's values, shown here. Teradata and "
            "ServiceNow have no container: their tests run only against your own instance, and skip while "
            "its host is unset. A setting marked **Required** must be set before such a test can connect. "
            "[SERVICES.md](SERVICES.md) has each service's accounts, tokens and routes.", ""]
    for svc, rows, external in live:
        out += [f"### {NAMES.get(svc, svc)} (`{svc}`)", ""]
        out += table(rows, allowed, "Default" if external else "Docker default") + [""]
    title, rows = next(s for s in SECTIONS if s[0] == "Integration tier")
    out += [f"## {title}", "", "The integration engine's own settings "
            "([INTEGRATION-TESTS.md](INTEGRATION-TESTS.md)), then its services'.", ""]
    out += table(rows, allowed) + [""]
    for svc, rows, external in integration:
        out += [f"### {NAMES.get(svc, svc)}, integration (`{svc}`)", ""]
        out += table(rows, allowed, "Default" if external else "Docker default") + [""]
    out += ["## Set by the framework", "",
            "The framework sets these for its own processes. Do not set them.", "",
            "| Names | What they carry |", "|---|---|"]
    out += [f"| {', '.join(f'`{n}`' for n in names)} | {what} |" for names, what in FRAMEWORK_SET]
    out += ["", "## Retired names", "",
            "A run refuses these and names the setting that replaced them.", "",
            "| Retired | Use |", "|---|---|"]
    out += [f"| `{old}` | `{new}` |" for old, new in sorted(RETIRED.items())]
    return "\n".join(out) + "\n"


def main(argv=None) -> int:
    p = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    p.add_argument("--check", action="store_true", help="exit 1 when docs/SETTINGS.md is out of date")
    args = p.parse_args(argv)
    text, target = build(), ROOT / OUTPUT
    if args.check:
        if not target.is_file() or target.read_text() != text:
            print(f"{OUTPUT} is out of date: run tools/settings_reference.py", file=sys.stderr)
            return 1
        return 0
    target.write_text(text)
    print(f"wrote {OUTPUT}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
