"""Tests for the uniform CLI error-code system (E001–E099).

These two cases pin the two cross-cutting paths the operator sees most
often:

* **Missing ``.env``** — every `python -m itops …` invocation goes through
  the credential gate in :mod:`itops.__main__`. When any of the four
  critical keys (DB_PATH / MODEL_BASE_URL / MODEL_API_KEY / MODEL_NAME) is
  absent, the dispatcher must print an ``[E001 CONFIG_MISSING] …`` line
  to stderr and exit 2. We assert on the *return code* and on the
  *stderr substring* (not stdout) because monitoring pipelines and CI
  parse stderr.
* **Illegal state transition** — `python -m itops ticket dispatch <id>`
  requires the ticket to be in ``classified``. When it is still in
  ``intake``, :func:`itops.ticket.cli._transition` returns
  ``ExitCode.ILLEGAL_STATE`` (40) and the cmd handler writes the E040
  line to stderr.

Both tests are in-process (call :func:`itops.__main__.main` and
:func:`itops.ticket.cli.main` directly with a fake argv, capture stderr
via ``capsys``). This avoids the fragility of subprocess-based CLI
tests while still exercising the full dispatch path — including
argparse parsing, the credential gate, and the per-domain cmd handler.
"""

from __future__ import annotations

import os
from pathlib import Path

import pytest
from sqlmodel import Session, select

from itops.__main__ import main as top_main
from itops.common.db import Ticket, get_engine, init_db
from itops.common.errors import ExitCode
from itops.ticket.cli import main as ticket_main
from itops.ticket.ingest import normalize_intake
from itops.ticket.store import TicketRepository


# The four critical keys the credential gate checks. Defined here as a
# single source of truth so the two tests stay in sync with
# ``itops.common.credentials.CRITICAL_KEYS``.
_CRITICAL_KEYS = ("DB_PATH", "MODEL_BASE_URL", "MODEL_API_KEY", "MODEL_NAME")


@pytest.fixture
def _clean_credential_env(monkeypatch):
    """Clear all four critical credential keys for a single test.

    The autouse ``isolated_db`` fixture in conftest.py sets DB_PATH and
    TRACE_LOG_DIR to a tmp_path; for the missing-env test we want to wipe
    *all* critical keys so the gate fails cleanly. The model keys are
    never set by conftest, so they start at their host-default (usually
    empty / unset).
    """

    for k in _CRITICAL_KEYS:
        monkeypatch.delenv(k, raising=False)
    # Also clear any pydantic-settings-cached settings singleton.
    from itops.common import settings as settings_mod

    if hasattr(settings_mod, "_settings_cache"):
        try:
            settings_mod._settings_cache = None
        except Exception:  # pragma: no cover - defensive
            pass
    yield


@pytest.fixture
def _set_credential_env(monkeypatch):
    """Set placeholder values for the four critical keys.

    The credential gate only checks for *non-empty* values, so dummy
    strings are enough. We do not connect to a real LLM because
    ``cmd_dispatch`` exits at the state-guard before any LLM call.
    """

    db = Path(os.environ["DB_PATH"])  # set by isolated_db
    monkeypatch.setenv("DB_PATH", str(db))
    monkeypatch.setenv("MODEL_BASE_URL", "http://127.0.0.1:9999")
    monkeypatch.setenv("MODEL_API_KEY", "dummy-key-for-cli-error-test")
    monkeypatch.setenv("MODEL_NAME", "dummy-model")
    # Reset the pydantic-settings cache so a fresh AppSettings() reads
    # the new values. pydantic-settings does not cache by default but
    # the explicit reset is cheap and protects against future changes.
    from itops.common import settings as settings_mod

    if hasattr(settings_mod, "_settings_cache"):
        try:
            settings_mod._settings_cache = None
        except Exception:  # pragma: no cover - defensive
            pass
    yield


# ---------------------------------------------------------------------------
# 1. Missing .env → exit 2 + stderr contains E001
# ---------------------------------------------------------------------------


def test_missing_env_exits_2_with_E001(
    _clean_credential_env, capsys, monkeypatch
):
    """``python -m itops ticket ingest 'foo'`` with no .env at all.

    Expected behaviour (per :mod:`itops.__main__._gate_credentials`):

    * The credential gate runs *before* dispatch (since the subcommand
      is known, not ``--help``).
    * ``load_credentials(strict=True)`` raises
      :class:`MissingCredentialError` listing every missing key.
    * The handler writes ``[E001 CONFIG_MISSING] Missing critical
      credentials:`` plus the checklist to stderr and returns
      :attr:`ExitCode.CONFIG_MISSING` (== 2).
    * No ``cmd_ingest`` ever runs, so no DB writes happen.
    """

    rc = top_main(["ticket", "ingest", "his 收费系统卡死"])
    captured = capsys.readouterr()

    assert rc == int(ExitCode.CONFIG_MISSING), (
        f"expected exit 2 (CONFIG_MISSING), got {rc!r}\n"
        f"stderr: {captured.err!r}\nstdout: {captured.out!r}"
    )
    assert "E001" in captured.err, (
        "stderr should contain the E001 machine-readable error code\n"
        f"stderr: {captured.err!r}"
    )
    # Sanity: the human checklist is still there so the operator can
    # see which keys are missing without re-running with --help.
    assert "Missing critical credentials" in captured.err, (
        f"stderr should include the missing-keys checklist, got {captured.err!r}"
    )
    # And stdout stays quiet — the table is for success, not failure.
    assert "dispatch" not in captured.out
    assert "intake" not in captured.out


# ---------------------------------------------------------------------------
# 2. Illegal state transition → exit 40 + stderr contains E040
# ---------------------------------------------------------------------------


def test_illegal_state_dispatch_exits_40_with_E040(
    _set_credential_env, capsys, tmp_path
):
    """``python -m itops ticket dispatch <id>`` when the ticket is at ``intake``.

    Setup:

    * Initialise the DB schema (the autouse ``isolated_db`` fixture
      points DB_PATH at a tmp_path, but ``init_db()`` still has to run
      before the ticket row can be created).
    * Insert a Ticket row at ``status="intake"`` directly via the
      repository so we don't go through ``cmd_ingest`` (which would
      auto-transition to ``classified`` and defeat the test).

    Expected behaviour:

    * Credential gate passes (all four critical keys are set).
    * ``cmd_dispatch`` calls ``_transition`` with
      ``from_state="classified"``.
    * The state guard sees ``current == "intake" != "classified"`` and
      returns ``(40, "E040 状态机迁移非法: 工单 #N 当前 status=intake, …")``.
    * The handler writes the E040 line to stderr and returns 40.
    * The ticket row is **not** mutated (still ``intake``).
    """

    init_db()
    repo = TicketRepository()
    intake = normalize_intake(
        raw=f"unique-cli-error-test {os.urandom(8).hex()}",
        source="cli",
        message_id=None,
    )
    row = repo.create(intake, status="intake")
    ticket_id = int(row.id or 0)
    assert ticket_id > 0

    rc = ticket_main(["dispatch", str(ticket_id), "--actor", "operator-test"])
    captured = capsys.readouterr()

    assert rc == int(ExitCode.ILLEGAL_STATE), (
        f"expected exit 40 (ILLEGAL_STATE), got {rc!r}\n"
        f"stderr: {captured.err!r}\nstdout: {captured.out!r}"
    )
    assert "E040" in captured.err, (
        "stderr should contain the E040 machine-readable error code\n"
        f"stderr: {captured.err!r}"
    )
    # Confirm the failure message is also useful in human form.
    assert "状态机迁移非法" in captured.err, (
        f"stderr should include the human-readable reason, got {captured.err!r}"
    )
    # The ticket row must be untouched — illegal transitions must not
    # mutate state.
    eng = get_engine()
    with Session(eng) as s:
        again = s.get(Ticket, ticket_id)
        assert again is not None
        assert again.status == "intake", (
            f"illegal transition should leave status alone, got {again.status!r}"
        )
        # And no state_log row should have been written.
        logs = s.exec(
            select(__import__("itops.common.db", fromlist=["StateLog"]).StateLog)
            .where(
                __import__("itops.common.db", fromlist=["StateLog"]).StateLog.entity_type
                == "ticket"
            )
            .where(
                __import__("itops.common.db", fromlist=["StateLog"]).StateLog.entity_id
                == ticket_id
            )
        ).all()
        assert logs == [], (
            f"illegal transition must not write state_log rows, got {[l.id for l in logs]}"
        )
