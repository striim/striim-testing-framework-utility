"""Launcher error types and exit codes."""
from __future__ import annotations

OK = 0
CONFIG = 2


class LauncherError(Exception):
    """Configuration, integrity, lease, or environment failure in the launcher (exit 2)."""

    def __init__(self, message: str, code: int = CONFIG):
        super().__init__(message)
        self.message = message
        self.code = code
