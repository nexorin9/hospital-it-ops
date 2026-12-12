"""Shared pytest fixtures.

Each test gets an isolated SQLite file under ``var/test/`` so tests never
collide with the real ``var/state.sqlite`` or each other.
"""

from __future__ import annotations

import os
import sys
from pathlib import Path

import pytest

PROJECT_ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(PROJECT_ROOT))


@pytest.fixture(autouse=True)
def isolated_db(tmp_path, monkeypatch):
    """Point DB_PATH and TRACE_LOG_DIR at tmp_path for every test."""

    db = tmp_path / "state.sqlite"
    logs = tmp_path / "logs"
    monkeypatch.setenv("DB_PATH", str(db))
    monkeypatch.setenv("TRACE_LOG_DIR", str(logs))
    # also reset the cached engine
    from itops.common import db as db_mod

    db_mod._engine = None
    yield
    db_mod._engine = None
