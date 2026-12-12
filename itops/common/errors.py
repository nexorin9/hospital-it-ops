"""Uniform CLI error codes (E001-E099)."""

from __future__ import annotations

import sys
from enum import IntEnum


class ExitCode(IntEnum):
    OK = 0
    CONFIG_MISSING = 2
    BAD_USAGE = 3
    NETWORK = 10
    PARSE = 20
    MODEL_UNREACHABLE = 30
    ILLEGAL_STATE = 40
    DATABASE = 50
    UNKNOWN = 99


# Error-code registry. Codes are stable; do not renumber.
_ERROR_REGISTRY: dict[str, dict[str, str]] = {
    "E001": {"name": "CONFIG_MISSING", "exit": "2", "trigger": "Required .env variable missing"},
    "E002": {"name": "BAD_CREDENTIAL", "exit": "2", "trigger": "Credential value invalid or refused"},
    "E010": {"name": "NETWORK_UNREACHABLE", "exit": "10", "trigger": "3rd-party service did not respond"},
    "E020": {"name": "PARSE_FAILED", "exit": "20", "trigger": "HL7 / FHIR / JSON parse failure"},
    "E030": {"name": "MODEL_UNREACHABLE", "exit": "30", "trigger": "OpenAI-compatible endpoint unreachable or schema invalid"},
    "E040": {"name": "ILLEGAL_STATE", "exit": "40", "trigger": "State machine transition not allowed"},
    "E050": {"name": "DATABASE_ERROR", "exit": "50", "trigger": "SQLite / SQLModel failure"},
    "E099": {"name": "UNKNOWN", "exit": "99", "trigger": "Unhandled exception"},
}


def format_error(code: str, message: str) -> str:
    """Format a code-prefixed error message for stderr."""

    info = _ERROR_REGISTRY.get(code, _ERROR_REGISTRY["E099"])
    return f"[{code} {info['name']}] {message}"


def exit_for(code: str) -> int:
    """Return the integer exit code for a given error code."""
    info = _ERROR_REGISTRY.get(code, _ERROR_REGISTRY["E099"])
    return int(info["exit"])


def raise_sys(code: str, message: str) -> None:
    """Print error to stderr and exit."""

    sys.stderr.write(format_error(code, message) + "\n")
    sys.exit(exit_for(code))


__all__ = ["ExitCode", "format_error", "exit_for", "raise_sys"]
