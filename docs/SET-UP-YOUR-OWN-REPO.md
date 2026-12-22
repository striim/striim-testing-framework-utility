# Set up your own test repo

Keep your tests in a repo of your own, next to your apps, and run them with the framework at one
version you choose. At the end of this page you have:

- a repo holding your tests, a `framework.pin` naming the framework version, and a script that
  puts the framework at that version;
- one command that sets the framework up the same way on any machine or CI runner;
- a working test to start from.

There are two ways to get the framework: a checkout next to your repo (steps 1 to 6), or a wheel that
you install with pip ([Install with pip](#install-with-pip)). The wheel needs no checkout; the
checkout also lets your own Python import the framework.

You use the framework as it is: you never change its code. If you find a bug in it, report it as
an issue on the framework's repository.

## How it fits together

```
work/
  my-striim-tests/                     your repo
    framework.pin                      the framework version: a tag or a commit
    scripts/sync-framework.py          puts the checkout below at that version, makes .venv and .env
    gold-targets.yaml                  where your tests are
    .env                               your settings (not in git)
    .venv/                             Python, with the framework installed (not in git)
    tests/live/<case>/                 your tests
  striim-testing-framework-utility/    the framework, at the pinned version, read-only
```

The framework checkout sits next to your repo by default (`--home` puts it elsewhere). Your venv
has the framework installed from it, so `striim-test` runs from your repo and finds your tests
through `gold-targets.yaml`.

## 1. Start from the template

Copy `templates/consumer-repo/` from a framework clone (or from the framework's repository page)
into a new folder, and make it a repo:

```
cp -r striim-testing-framework-utility/templates/consumer-repo my-striim-tests
cd my-striim-tests
git init
```

| File | What it is |
|---|---|
| `framework.pin` | the framework version |
| `AGENTS.md` | instructions for AI coding assistants working in your repo |
| `scripts/sync-framework.py` | the sync script; standard library only |
| `gold-targets.yaml` | your project manifest: `suites.live: tests/live` |
| `.env.example` | your settings; the sync script copies it to `.env` when there is none |
| `.gitignore` | keeps `.env`, `.venv/` and run state out of git |
| `tests/live/orders-cdc/` | a working CDC test, the one [WRITING-TESTS.md](WRITING-TESTS.md) builds |
| `README.md` | the commands below, for the next person |

## 2. Choose the framework version

`framework.pin` holds one line: a **release tag** (preferred), or a **full 40-character commit**:

```
v0.1.0
```

- A tag names a release, so the pin says something a person can read and compare.
- Pinning to tags assumes the framework's maintainers tag releases. If the repository you use has
  no release tags yet, pin a commit from its default branch.
- Never a branch name: a branch moves, so two machines could run different code under the same pin.
  The script refuses one.

The template ships pinned to the framework's latest release tag, the `version` in the framework's
`pyproject.toml`. A clone of the default branch can be ahead of that release; to run exactly the
code you cloned, pin its full commit instead.

## 3. Set up the framework

```
python3 scripts/sync-framework.py
```

Any `python3` can run it: the script uses the standard library only. It:

1. clones the framework next to your repo, if it is not there yet;
2. fetches the pinned tag or commit, if the checkout does not have it;
3. checks it out as a **detached HEAD**, so no branch is created or moved (a checkout found on a
   branch is detached too);
4. makes `.venv` in your repo if there is none, with a Python the pinned framework supports (the
   `requires-python` in its `pyproject.toml`, 3.12 or later). It uses the Python running the
   script when that is new enough, else the first `python3.12`, `python3.13`, ... on your `PATH`,
   else one `uv` finds; `--python PATH` chooses one yourself. Run from inside a venv (activated,
   or as `.venv/bin/python scripts/sync-framework.py`), it uses that venv instead;
5. installs the framework into the venv (`pip install -e`), unless the venv records that commit as
   installed and its `striim-test` is there. The record lives in the venv, so a recreated venv is
   installed again;
6. copies `.env.example` to `.env`, readable only by you, if there is no `.env` yet. It never
   changes an existing `.env`;
7. prints what it did:

```
python: made /path/to/work/my-striim-tests/.venv with /usr/bin/python3.12 (Python 3.12.3)
framework: /path/to/work/striim-testing-framework-utility at v0.1.0 (0123456789ab), installed into /path/to/work/my-striim-tests/.venv
settings: made /path/to/work/my-striim-tests/.env from .env.example. Open it and set where Striim comes from before you run a test (`ls -a` shows these dot files)
```

It stops after the checkout, before installing anything (exit 2), when:

- the venv's Python is older than the framework needs. For your repo's `.venv`, delete it
  (`rm -rf .venv`) and run the script again: it makes a new one with a Python that qualifies;
- no Python new enough is installed: install Python 3.12 or later (python.org, Homebrew, your
  package manager, or `uv python install 3.12`), or pass `--python` with the path of one.

It refuses, and changes nothing, when:

- the framework folder exists but is not a git checkout (exit 3);
- the checkout has local changes: a changed file, or a file git does not ignore that is not part of
  the framework (exit 3). It is a read-only copy: move or discard the changes, and report the bug
  they were fixing as an issue;
- the pin is a branch, a short commit, or a tag the repository does not have (exit 2);
- your repo is still inside the framework checkout (the template or the example, run where it
  ships) and neither `--home` nor `FRAMEWORK_CHECKOUT` names a framework checkout (exit 2): copy the
  folder out of the framework first.

Exit 4 is a git or network failure, 5 a failed install. Options:

| Option | Does |
|---|---|
| `--pin FILE` | read the pin from this file instead of the repo's `framework.pin` |
| `--home DIR` (or `FRAMEWORK_CHECKOUT`) | put the checkout somewhere else |
| `--remote URL` (or `FRAMEWORK_REMOTE`) | clone from another URL, such as a mirror |
| `--check` | change nothing; exit 0 only when the checkout is at the pin, detached, with no local changes |
| `--dry-run` | change nothing; say what it would do |
| `--no-install` | do not make a venv or install into one |
| `--python PATH` | make `.venv` with this Python, when there is no venv yet |
| `--find-links DIR` | install from a folder of wheels, with no package index (below) |
| `--offline` | install with no package index, using only what the venv already has |

Run the script again whenever `framework.pin` changes (after a `git pull`, for example). When
nothing changed it does nothing.

**What it downloads.** Besides cloning the framework, the install step downloads the framework's
Python dependencies (database drivers, Google Cloud and Kafka clients, pytest) and its build backend
(`setuptools`) from your package index, as any `pip install` does. On a machine without access to
a package index, build a folder of wheels once on a machine that has it, copy it over, and install
from it:

```
# on a connected machine, next to a framework checkout at the same pin, with the same Python
# version as the offline machine's .venv
python3.12 -m pip download -d wheelhouse "setuptools>=68" ./striim-testing-framework-utility

# on the offline machine
python3 scripts/sync-framework.py --remote <a reachable clone or mirror> --find-links wheelhouse
```

Use `--offline` instead when the venv already holds every dependency and `setuptools` (for example,
a prepared image). Running tests later downloads more: Docker images for the services a test
requires and, in Docker mode, the Striim packages ([RUN-YOUR-FIRST-TEST.md](RUN-YOUR-FIRST-TEST.md)).

## 4. Your settings

The sync script made `.env` from `.env.example`. Both start with a dot, so `ls` and Finder hide
them; `ls -a` shows them. Open `.env` and choose where Striim comes from, exactly as in [RUN-YOUR-FIRST-TEST.md](RUN-YOUR-FIRST-TEST.md),
step 3: your own Striim server in `.env`, or Docker mode with your own license in your shell. The `.env` in
your repo's root is the one that is read. Keep license keys and passwords out of git: in `.env`
(which `.gitignore` excludes), your shell, or a machine-wide settings file (below).

## 5. Check and run

```
.venv/bin/striim-test doctor --targets gold-targets.yaml --case tests/live/orders-cdc
.venv/bin/striim-test list --targets gold-targets.yaml
.venv/bin/striim-test run --targets gold-targets.yaml
```

`list` prints `live:tests/live/orders-cdc::orders-cdc`. Run directories go to `.state/runs/`
(`stateDir:` in `gold-targets.yaml`). With the venv activated, `striim-test` alone is enough.

## 6. Add your tests

One folder per test under `tests/live/`. [WRITING-TESTS.md](WRITING-TESTS.md) walks through one;
[TEST-YAML.md](TEST-YAML.md) is the reference. In your repo:

- `example:` and `jar:` paths are relative to your repo's root, so your Open Processor and UDF
  modules live here too ([TESTING-YOUR-JAVA.md](TESTING-YOUR-JAVA.md)).
- Integration cases go under a second suite, `suites.integration: tests/integration`
  ([INTEGRATION-TESTS.md](INTEGRATION-TESTS.md)).
- Services the framework does not ship go under `services/`, listed in `servicesRoots:`
  ([YOUR-OWN-SERVICES.md](YOUR-OWN-SERVICES.md)).

**Several case roots.** To run another tree's cases alongside your own (for example the framework's
stock service cases), give `suites.live` a list. The first entry is your own case root, relative to
the manifest; further entries may be relative or absolute and may use `$VAR`/`${VAR}`, and an entry
whose variable is unset is left out. `SLT_FRAMEWORK_HOME` is the exception: when it is not set at all, it names
the framework checkout `striim-test` runs from, so the example below works without setting it (set
to an empty value, it leaves the entry out):

<!-- snippet: shape a suites.live list, not a whole gold-targets.yaml -->
```yaml
suites:
  live:
    - tests/live
    - ${SLT_FRAMEWORK_HOME}/scripts/live/regression/services
```

With path settings instead of a manifest, list the roots in `SLT_LIVE_CASES`, separated by `:` (`;`
on Windows). Case names must be unique across the roots, two roots may not share a folder name, and
a root may not lie inside another; [internals/ENGINE.md](internals/ENGINE.md), "Several live case
roots", has the rules.

## Change the framework version

```
echo v0.2.0 > framework.pin
python3 scripts/sync-framework.py
.venv/bin/striim-test run --targets gold-targets.yaml
git commit -am "Framework v0.2.0"
```

Everyone who pulls that commit runs the sync script once.

## Found a framework bug?

Report it as an issue on the framework's repository, with:

- your `framework.pin`;
- the output of `striim-test doctor --targets gold-targets.yaml --case <the case>`;
- the failing run's `evidence.json` and `stdout.log` from its run directory, with anything you
  cannot share (host names, data) removed.

Do not patch the framework checkout: the next sync refuses to touch a changed checkout, and your
tests would be running code nobody else has.

## Run it in CI

```
python3 scripts/sync-framework.py
.venv/bin/striim-test run --targets gold-targets.yaml
```

- The runner needs Python 3.12 or later installed; the sync script finds it and makes `.venv`.
  When the runner has no `.env`, the script makes one from `.env.example`. Settings the CI system
  sets as environment variables win over it.
- Run the sync script, or `sync-framework.py --check` on a runner that keeps the checkout; either
  fails when the checkout is not exactly the pin.
- **Fail the job on any exit code but 0.** Exit 3 means tests were skipped because something they
  needed was missing: nothing was checked.
- Keep the run directory (`.state/runs/<time>-<id>/`) as a build artifact: `live/junit.xml` for the
  CI's test report, `evidence.json` for failures.
- License keys and passwords come from the CI system's secret store, as environment variables.
- Keep `SLT_INFRA_OWNERSHIP=shared` on a runner other jobs use.
- Docker mode builds a 22 GB Striim image on first use. On a runner that starts empty, keep the
  installers somewhere and use `SLT_STRIIM_DEPS_MANIFEST` to skip the 6.3 GB download, or run
  against a Striim server of your own.
- `--parallel` runs three tests at a time.

## Several checkouts or people on one machine

Settings come from four layers, highest first: your shell, your repo's `.env`, the framework clone's
`.env`, then a machine-wide file, `${XDG_CONFIG_HOME:-$HOME/.config}/striim-test/machine.env` (or the
path in `SLT_MACHINE_ENV`). A value left in the framework clone's `.env` reaches your runs unless your
repo's `.env` or your shell sets it.
The machine file uses the same `KEY=VALUE` format. Put shared things there, and protect it with
`chmod 600`:

```
# machine.env
SLT_STRIIM_PRIMARY_CPUS=4
SLT_STRIIM_NODE_CPUS=4
SLT_STRIIM_MEM_MAX=3072m
SLT_STRIIM_MEM_LIMIT=5g
```

License keys (`COMPANY_NAME`, `CLUSTER_NAME`, `PRODUCT_KEY`, `LICENCE_KEY`) belong only in the
machine file or your shell; their values are never printed. Settings that tell one checkout from
another are refused in the machine file and belong in each checkout's `.env`: stack prefixes,
`*_HOST_PORT` ports, `STRIIM_URL` and paths. For a second, independent stack on the same machine:

```
SLT_STACK_PREFIX=checkout-a
INT_STACK_PREFIX=checkout-a
SLT_STRIIM_HTTP_HOST_PORT=30023
STRIIM_URL=http://localhost:30023
```

Every command run from that checkout then uses that stack: `striim-test`, and the
`livetest.cli start`/`stop` commands, which stop only the containers of the prefix they are given.

Size the CPU caps so every concurrent node fits the license's CPU count (three two-node clusters at
four CPUs per node request 24), and leave memory for every node, the service containers and the
host; the heap (`MEM_MAX`) must fit below the container limit (`MEM_LIMIT`).

## Install with pip

Instead of keeping a framework checkout next to your repo with `scripts/sync-framework.py`, you can
install the `striim-test` command from a wheel: one file that carries the framework. Use one route
per repo. With this one, `framework.pin` and `scripts/sync-framework.py` have no effect, so delete
them from your copy of the template.

**What you need:** Linux or macOS (Windows only through WSL 2), Python 3.12 or later, Docker for the
services your tests require, and Striim: your own server, or its installers and your license for
Docker mode. The wheel contains no Striim software and no samples.

### Get the wheel

**The package is not on PyPI.** `pip install striim-testing-framework-utility` finds nothing today, and
would install somebody else's code if that name were ever taken there. Install the wheel file itself:
the framework's maintainers give it to you, or you build it from a framework checkout that has a
`launcher/` folder. v0.3.2 and earlier do not have one. If your checkout has none, ask the maintainers
for the wheel. In the checkout:

```
python3.12 -m venv .venv
.venv/bin/pip install "setuptools>=68" wheel packaging pyyaml
.venv/bin/python tools/release.py --build-wheel --ref HEAD --out-dir dist
```

The last line it prints is the wheel's path,
`dist/striim_testing_framework_utility-<version>-py3-none-any.whl`. `--ref` takes a tag or a commit
and builds exactly that, never uncommitted changes.

### Install it

In your own repo, started from the template (step 1 above):

```
python3.12 -m venv .venv
. .venv/bin/activate
pip install /path/to/striim_testing_framework_utility-<version>-py3-none-any.whl
striim-test --version
test -f .env || cp .env.example .env   # keeps a .env you already have
```

Use a new venv, not one that already has the framework installed with `pip install -e`: both are the
same package to pip, so one replaces the other. pip downloads the Python dependencies (database
drivers, Google Cloud and Kafka clients, pytest) from your package index. For the optional extras, add
them after the file name: `pip install "/path/to/<wheel>.whl[teradata]"` or `[ui]`.

Keep the wheel, or its exact version and where it came from, with your repo, so every machine and CI
runner installs the same one.

**Without internet access,** collect the wheel and its dependencies once on a connected machine with
the same operating system, processor type and Python version, copy the folder over and install from it:

```
# connected machine
python3.12 -m pip download -d wheelhouse /path/to/striim_testing_framework_utility-<version>-py3-none-any.whl

# offline machine, in your repo, with its venv active
pip install --no-index --find-links wheelhouse striim-testing-framework-utility
```

**From a private package index,** upload the wheel there and name only that index. It must also serve
the dependencies:

```
pip install --index-url https://<your-index>/simple "striim-testing-framework-utility==<version>"
```

Do not use `--extra-index-url` for this: pip then also looks on PyPI and takes whichever has the
higher version.

### Configure `.env` and Striim

Live runs require the ownership settings, which the template's `.env.example` already has:

```
SLT_INFRA_OWNERSHIP=shared
SLT_KEEP_SERVICES=1
```

Then choose one source for Striim:

- **Native mode (your own Striim server):** set `STRIIM_URL`, `STRIIM_USER` and `STRIIM_PASS` in
  your repo's `.env`.
- **Docker mode:** export the path of a manifest of the Striim installers **in your shell** (it is
  refused in `.env`), and your license settings (`COMPANY_NAME`, `CLUSTER_NAME`, `PRODUCT_KEY`,
  `LICENCE_KEY`) in your shell or `machine.env`
  ([RUN-YOUR-FIRST-TEST.md](RUN-YOUR-FIRST-TEST.md#3b-docker-mode)):

  ```bash
  export SLT_STRIIM_DEPS_MANIFEST=/path/to/deps-manifest.json
  ```

A pip-installed `striim-test` never downloads the Striim installers; a clone does. The manifest names
nine files: the four `striim-*` packages of your release and five drivers. If you do not have them,
`scripts/live/services/striim/download-dependencies.sh` in a framework clone downloads all nine (about
6.3 GB) into `images/striim/deps/` beside it. This writes the manifest into the folder that holds them.
Run it from your repo and give it that folder:

```
python3 - /path/to/installers <<'PY'
import hashlib, json, pathlib, sys
folder = pathlib.Path(sys.argv[1]).resolve()
names = [p for p in folder.iterdir() if p.name.endswith((".deb", ".gz", ".zip", ".jar"))]
def sha256(path):
    with path.open("rb") as f:
        return hashlib.file_digest(f, "sha256").hexdigest()
doc = {"schemaVersion": 1, "directory": ".", "sha256": {p.name: sha256(p) for p in sorted(names)}}
manifest = folder / "deps-manifest.json"
manifest.write_text(json.dumps(doc, indent=2) + "\n")
print(f"export SLT_STRIIM_DEPS_MANIFEST='{manifest}'")
PY
```

It prints the `export` line to run next. The snippet needs Python 3.11 or later. The first Docker run
copies the files (about 5.2 GB) into the working copy described below, once per project, framework version
and manifest.

### Check and run

Every project command needs `--targets` (or `GOLD_TARGETS`) naming your `gold-targets.yaml`, which must
contain the line `stateDir: .state` exactly, as the template's does:

```
striim-test doctor --targets gold-targets.yaml
striim-test list --targets gold-targets.yaml
striim-test run --targets gold-targets.yaml
```

The first launch unpacks the framework into a working copy for this project, checks every file, and
runs the framework from there exactly as a clone would run. Later launches check it again and reuse it.
Working copies live under:

- Linux: `${XDG_DATA_HOME:-~/.local/share}/striim-test/<version>+<digest>/work/`
- macOS: `~/Library/Application Support/striim-test/<version>+<digest>/work/`

Your tests, settings, run directories (`.state/`) and case records (`.local-evidence/`) stay in your
repo.

Where these docs or a message give a `python -m` command for a clone, use the pip form. A setting in
front of the command, such as `SLT_STACK_PREFIX=a`, stays in front:

| In a clone | With pip |
|---|---|
| `python -m livetest.cli start postgres` | `striim-test service live --targets gold-targets.yaml start postgres` |
| `python -m inttest.cli stop postgres` | `striim-test service integration --targets gold-targets.yaml stop postgres` |
| `python -m livetest.ownership replay <ledger>` | `striim-test ledger replay --targets gold-targets.yaml <ledger>` |
| `python -m livetest.preflight --restart-app-nodes` | `striim-test preflight --targets gold-targets.yaml --restart-app-nodes` |

`service live` and `preflight` refuse (exit 2) when no Striim source is set, because they find out who is
using the shared containers by the Striim address. Use the same setting as your runs; in Docker mode, export
`SLT_STRIIM_DEPS_MANIFEST` in the shell you stop services from too. `service live ... start` and `preflight`
also read the ownership settings from your shell, not from `.env`, as the clone's commands do. Export them
first:

```
export SLT_INFRA_OWNERSHIP=shared SLT_KEEP_SERVICES=1
```

`striim-test --help` lists the commands and `striim-test <command> --help` explains one.

**In CI,** install the wheel instead of running the sync script; the rest of
[Run it in CI](#run-it-in-ci) applies as it is:

```
python3.12 -m venv .venv
.venv/bin/pip install /path/to/striim_testing_framework_utility-<version>-py3-none-any.whl
test -f .env || cp .env.example .env
.venv/bin/striim-test run --targets gold-targets.yaml
```

### Upgrade

```
pip install /path/to/striim_testing_framework_utility-<new version>-py3-none-any.whl
striim-test doctor --targets gold-targets.yaml
striim-test run --targets gold-targets.yaml
```

Read [UPGRADING.md](UPGRADING.md) first. Two builds from different commits can carry the same version
number, and pip then keeps the one you have; add `--force-reinstall --no-deps` to replace it.

Each release unpacks beside the older ones, so going back is installing the older wheel again. Your
repo is not touched. Docker mode copies the Striim installers again for the new release.

### Repair

If a file in the working copy was edited or lost, `striim-test` refuses to run (exit 2) and names this
command:

```
striim-test repair --targets gold-targets.yaml
striim-test repair --fetch            # for the working copy `striim-test fetch` uses
```

It builds a fresh copy beside the old one and uses it from then on. It never edits the old copy, and
never touches `.state/` or `.local-evidence/`. If the message says the *installed* package does not
match, reinstall the wheel with `--force-reinstall --no-deps`.

### Clean up and uninstall

`striim-test cleanup` is a **report-only** inventory: it lists directories in the data directory that may
be left over, with sizes, and deletes nothing. The first group holds older repaired copies of the release
you run that it found free and without a container. The second group is what you have to judge yourself:
other releases, folders it does not recognise, and anything in use, or that a container refers to, or
that it could not check.

**It does not list the copies your installed release uses now,** nor files and folders directly in the
data directory that are not releases. So an empty report does not mean the data directory can go.

**Before you delete anything by hand,** the directory must pass all of these checks. Repeat them right
before you delete:

1. No `striim-test` command is running from it (`lease: free` in the report; for a copy the report does
   not list, no `striim-test` command is running for any project).
2. No virtual environment, of yours or of anyone else using this data directory, still has that
   framework version.
3. Nothing in it is yours: no state, results or files you put there.
4. No container refers to it, running or stopped. This lists every container's name, state, mounted
   folders and compose files; look for the directory's path:

   ```
   docker inspect $(docker ps -aq) --format '{{.Name}} {{.State.Status}} {{range .Mounts}}{{.Source}} {{end}}{{index .Config.Labels "com.docker.compose.project.config_files"}}'
   ```

If a container does refer to it, find out who uses that service before you touch it. Services are shared:
a database or Striim that an older version started keeps serving the runs of a newer one, so stopping it
can break a run that has nothing to do with the old version. When in doubt, keep the directory. Only when
nobody uses the container, and its data can go, remove it (`docker rm`, or `striim-test service` below).

**To remove the framework completely,** first stop the services your runs started, since uninstalling
removes neither containers nor working copies. Everyone who runs this framework on the machine shares
these containers, and a stop deletes the service's data, so do this only when nobody else uses them. Use
the Striim settings your runs use, and name each service (`docker ps` shows them as `slt-<name>` and
`int-<name>`):

```
striim-test service live --targets gold-targets.yaml stop striim postgres
striim-test service integration --targets gold-targets.yaml stop postgres
striim-test cleanup
pip uninstall striim-testing-framework-utility
```

Do not use `stop all` on a shared machine: it stops every service, those that other people or other
checkouts started included. Then delete the `striim-test` data directory named above, once every directory
in it has passed the four checks. The Striim Docker image stays until you remove it (`docker image ls`).

### Need to import or edit the framework?

The wheel gives you the command, not the Python packages: `import livetest` or `import inttest` fails
in your own scripts. They can be imported only in what `striim-test` itself starts, such as a pytest
file in your integration suite. For anything else, or to edit the framework, use the editable install
in a separate venv:

```
pip install -e "git+https://github.com/striim/striim-testing-framework-utility.git@<tag>#egg=striim-testing-framework-utility"
```

### Known limits (pip wheel mode)

- **One run at a time per working copy.** A second command for the same project waits 30 seconds for the
  first to end, then exits 2 and names its process, even when it needs no service.
  `STRIIM_TEST_LEASE_TIMEOUT=<seconds>` changes the wait. A working copy belongs to one project folder,
  framework release, installer manifest and `SLT_TERADATA_JDBC` value. Two commands that differ in one of
  these get two working copies and do **not** wait for each other, although both write to the project's
  `.state/`: do not run them at the same time. For runs side by side, use separate copies of your repo. A
  runner of yours that closes file descriptors it did not open, or leaves a detached process behind, ends
  this protection when the runner exits.
- **Docker mode needs the manifest.** As in a clone, a Striim that already answers at the default
  address is used as it is, and a `STRIIM_URL` added to `.env` during a run can redirect that run.
- **State stays in the project.** `stateDir` must be `.state`, and no state, record or lock path may
  lie inside the launcher's data directory.
- **Paths outside the working copy are yours.** `SLT_SERVICES_DIR` and `servicesRoots` behave as in a
  clone.
- **What has been tested.** Installing, unpacking, `list`, `doctor`, dry runs, repair and cleanup, on Linux
  and on a Mac (Apple Silicon); integration runs without a service, on Linux. Two live cases, a Postgres
  initial load and a Postgres CDC case, on the Mac only: in Docker mode, including the first image build and
  cluster start, and through `STRIIM_URL` against a Striim 5.4.2 cluster that was already running. No live
  case has been run from the wheel on Linux yet, or against a Striim installed outside Docker. Windows is
  refused (exit 2); use WSL 2, which is untested.

Error messages and their fixes are in
[TROUBLESHOOTING.md](TROUBLESHOOTING.md#pip-installed-striim-test).

## Without the template

**A worked consumer repo inside this checkout:** [examples/acme-retail](../examples/acme-retail/README.md)
keeps its own `gold-targets.yaml`, apps and tests. Run the installed `striim-test` from the framework
root with `--targets examples/acme-retail/gold-targets.yaml`; paths in that manifest resolve from
the example directory. Do not run its sync script here: its default destination would clone a second framework
checkout into `examples/`. Only an explicit `--home` or `FRAMEWORK_CHECKOUT` pointing at the
enclosing checkout would detach it at the pin (or refuse local changes). Use sync after copying
the example out into a separate repo, with its own framework checkout next to it.

To try the framework against your tests quickly, without a repo of your own:

- **From a framework clone**, set `SLT_PROJECT_ROOT=/path/to/your-repo` and
  `SLT_LIVE_CASES=/path/to/your-repo/tests/live` in the clone's `.env`, and run
  `striim-test run /path/to/your-repo/tests/live/<case>`. When you export `SLT_PROJECT_ROOT` in your
  shell, the `.env` is read from that folder instead of the clone.
- **At a tag, by hand:**
  `git clone --depth 1 --branch <tag> https://github.com/striim/striim-testing-framework-utility.git`
  next to your repo, then `pip install -e` it into your venv (or use the editable git one-liner
  above). `pip install` of the source tree without `-e` is not enough: it leaves out the services,
  compose files and Java harness. The [wheel](#install-with-pip) carries them.
