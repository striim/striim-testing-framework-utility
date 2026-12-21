"""Pip-installed launcher for the Striim testing framework.

Unpacks the bundled framework payload into a verified, per-project working copy
and launches the framework's own CLI and maintenance entry points inside it.
"""
from __future__ import annotations

import importlib.metadata
import json
from pathlib import Path

DIST_NAME = "striim-testing-framework-utility"


def package_root() -> Path:
    """Absolute directory containing the installed launcher package."""
    return Path(__file__).resolve().parent


def data_dir() -> Path:
    """Directory holding the immutable bundled payload, inventory, and release metadata."""
    return package_root() / "_data"


def release_version() -> str:
    """Version of the bundled release, falling back to installed distribution metadata."""
    meta = data_dir() / "release.json"
    if meta.is_file():
        try:
            doc = json.loads(meta.read_text(encoding="utf-8"))
            if isinstance(doc, dict) and isinstance(doc.get("version"), str) and doc["version"]:
                return doc["version"]
        except (OSError, ValueError):
            pass
    try:
        return importlib.metadata.version(DIST_NAME)
    except importlib.metadata.PackageNotFoundError:
        return "0.0.0"
