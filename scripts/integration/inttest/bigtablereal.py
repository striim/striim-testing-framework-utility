"""Real Cloud Bigtable settings for the INTEGRATION tier (INT_BIGTABLE_CREDENTIALS).

Same contract as INT_SPANNER_CREDENTIALS (`inttest/spanneradmin.py`), so a developer sets the key
the same way for both products:

- INT_BIGTABLE_CREDENTIALS, a service-account key file path, is set in the shell or the root `.env`
  (a relative path resolves against the `.env`'s folder, as `paths.py` does). Unset, the Bigtable
  service stays the emulator.
- Set, the settings below must describe a real instance that the developer owns. Nothing is
  defaulted: the emulator's `test-project` / `test-instance` defaults would name no real instance.
- The emulator settings cannot be mixed in. `INT_BIGTABLE_HOST`/`PORT` would name an emulator, and
  `BIGTABLE_EMULATOR_HOST` silently sends the Google client to an emulator with no credentials. The
  Striim node reads that variable too, so a stray one there would do the same to production reads.

This module validates only. It does not create, change or delete anything in Bigtable, and it never
opens the key file. The integration and live services still run on the emulator until a consumer
reads `real_config`.
"""

from __future__ import annotations

import os

#: Mapped to the key name each field's error message uses.
_REAL_SETTINGS = (("project", "INT_BIGTABLE_PROJECT"), ("instance", "INT_BIGTABLE_INSTANCE"))
#: The settings that name an emulator. Any of them set alongside real credentials is refused.
_EMULATOR_SETTINGS = ("INT_BIGTABLE_HOST", "INT_BIGTABLE_PORT", "BIGTABLE_EMULATOR_HOST")


class RealBigtableError(RuntimeError):
    """A real-Bigtable setting or guard refused; the message names what to fix."""


def real_config(env) -> dict | None:
    """The real-Bigtable settings from `env`, or None in emulator mode (INT_BIGTABLE_CREDENTIALS
    unset or blank). Raises RealBigtableError naming every problem at once. The key file is checked
    to exist and is never opened here."""
    key = (env.get("INT_BIGTABLE_CREDENTIALS") or "").strip()
    if not key:
        return None
    problems = []
    mixed = [name for name in _EMULATOR_SETTINGS if (env.get(name) or "").strip()]
    if mixed:
        problems.append(f"unset the emulator setting(s) {', '.join(mixed)}")
    # Absolute, since the module under test runs in a JVM whose working directory is the case's.
    cfg = {"credentials": os.path.abspath(os.path.expanduser(key))}
    missing = []
    for field, name in _REAL_SETTINGS:
        cfg[field] = (env.get(name) or "").strip()
        if not cfg[field]:
            missing.append(name)
    if missing:
        problems.append(f"set {', '.join(missing)} (no defaults apply to a real instance)")
    if not os.path.isfile(cfg["credentials"]):
        problems.append(f"INT_BIGTABLE_CREDENTIALS names {key}, which is not a file")
    if problems:
        raise RealBigtableError("real Bigtable (INT_BIGTABLE_CREDENTIALS is set): " + "; ".join(problems))
    return cfg
