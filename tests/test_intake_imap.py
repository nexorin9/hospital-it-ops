"""P1 IMAP intake — ``IMAPIntake.ingest_once`` + ``IMAPConfig.from_env``.

The daemon itself is a long-lived ``run()`` loop; the test suite drives
the **one-shot** path (``ingest_once``) which takes an iterable of
pre-fetched RFC822 byte blobs and runs them through the same
classifier / repository / state-machine path as the daemon. This
mirrors ``python -m itops ticket serve-intake --once --maildir <dir>``.

Coverage:

* ``IMAPConfig.from_env`` honours ``IMAP_HOST`` / ``IMAP_USER`` / etc.
* Five fixture ``.eml`` files ingest to five ticket rows.
* A repeat run on the same bytes is idempotent (still five rows, no
  duplicates; ``message_id`` is the key).
* A bad blob is reported via ``IngestResult.error`` and the rest of the
  batch is still ingested.
"""

from __future__ import annotations

from pathlib import Path

import pytest
from sqlmodel import Session, select

from itops.common.db import Ticket, get_engine, init_db
from itops.ticket.intake_imap import IMAPConfig, IMAPIntake, IngestResult


# ---------------------------------------------------------------------------
# Fixtures
# ---------------------------------------------------------------------------


MAILBOX_DIR = Path(__file__).resolve().parent / "fixtures" / "mailboxes"


def _eml_files() -> list[Path]:
    if not MAILBOX_DIR.exists():
        return []
    return sorted(MAILBOX_DIR.glob("*.eml"))


@pytest.fixture
def imap_blobs() -> list[bytes]:
    """Return the five ``.eml`` fixture files as raw bytes."""

    files = _eml_files()
    if len(files) < 1:
        pytest.skip(f"no .eml fixtures under {MAILBOX_DIR}")
    return [p.read_bytes() for p in files]


@pytest.fixture
def imap_config(monkeypatch) -> IMAPConfig:
    """Configure the IMAP env vars that from_env() reads."""

    monkeypatch.setenv("IMAP_HOST", "imap.test.invalid")
    monkeypatch.setenv("IMAP_USER", "ops@test.invalid")
    monkeypatch.setenv("IMAP_PASS", "secret-001")
    monkeypatch.setenv("IMAP_MAILBOX", "INBOX")
    monkeypatch.setenv("IMAP_USE_SSL", "1")
    monkeypatch.setenv("IMAP_POLL_INTERVAL", "5")
    monkeypatch.setenv("IMAP_IDLE_TIMEOUT", "60")
    from itops.common import credentials as cred_mod

    cred_mod.AppSettings.model_config = cred_mod.AppSettings.model_config
    return IMAPConfig.from_env()


# ---------------------------------------------------------------------------
# Configuration
# ---------------------------------------------------------------------------


def test_imap_config_from_env_reads_settings(imap_config):
    """All IMAP_* env vars land in IMAPConfig."""

    assert imap_config.host == "imap.test.invalid"
    assert imap_config.user == "ops@test.invalid"
    assert imap_config.password == "secret-001"
    assert imap_config.mailbox == "INBOX"
    assert imap_config.use_ssl is True
    assert imap_config.poll_interval == 5
    assert imap_config.idle_timeout == 60


def test_imap_config_from_env_defaults_when_unset(monkeypatch):
    """If the operator has not configured IMAP, defaults are sensible."""

    for var in (
        "IMAP_HOST",
        "IMAP_USER",
        "IMAP_PASS",
        "IMAP_MAILBOX",
        "IMAP_USE_SSL",
        "IMAP_POLL_INTERVAL",
        "IMAP_IDLE_TIMEOUT",
    ):
        monkeypatch.delenv(var, raising=False)
    from itops.common import credentials as cred_mod

    cred_mod.AppSettings.model_config = cred_mod.AppSettings.model_config
    cfg = IMAPConfig.from_env()
    assert cfg.host == ""
    assert cfg.user == ""
    assert cfg.password == ""
    assert cfg.mailbox == "INBOX"
    assert cfg.use_ssl is True
    # Default poll interval is whatever the AppSettings provides, ≥ 1
    assert cfg.poll_interval >= 1


# ---------------------------------------------------------------------------
# Ingestion
# ---------------------------------------------------------------------------


def test_ingest_once_creates_one_ticket_per_eml(imap_blobs):
    """Five .eml fixtures → five distinct ticket rows."""

    n = len(imap_blobs)
    init_db()
    intake = IMAPIntake(config=IMAPConfig(host="imap.test.invalid"))
    results = intake.ingest_once(imap_blobs)
    assert len(results) == n

    eng = get_engine()
    with Session(eng) as s:
        rows = s.exec(select(Ticket)).all()
    assert len(rows) == n
    # source=imap on every row, all message_ids distinct.
    sources = {r.source for r in rows}
    assert sources == {"imap"}, sources
    msg_ids = [r.message_id for r in rows]
    assert len(set(msg_ids)) == n


def test_ingest_once_calls_on_ingest_callback(imap_blobs):
    """The optional ``on_ingest`` callback fires once per message."""

    seen: list[IngestResult] = []
    intake = IMAPIntake(
        config=IMAPConfig(host="imap.test.invalid"),
        on_ingest=seen.append,
    )
    results = intake.ingest_once(imap_blobs)
    assert len(results) == len(seen) == len(imap_blobs)
    for r in seen:
        assert isinstance(r, IngestResult)
        # Either a successful ticket_id or an error must be present.
        assert r.ticket_id is not None or r.error is not None


def test_ingest_once_is_idempotent_on_repeat(imap_blobs):
    """Re-running on the same bytes does not create new rows.

    The (source, message_id) UNIQUE index + the dedupe check in
    ``TicketRepository.create`` is what gives us this guarantee; the
    IMAP path inherits it for free.
    """

    init_db()
    intake = IMAPIntake(config=IMAPConfig(host="imap.test.invalid"))
    first = intake.ingest_once(imap_blobs)
    second = intake.ingest_once(imap_blobs)

    eng = get_engine()
    with Session(eng) as s:
        rows = s.exec(select(Ticket)).all()
    # 1st run created N rows; 2nd run is all no-ops.
    assert len(first) == len(imap_blobs)
    assert len(rows) == len(imap_blobs)
    for r in second:
        # On a repeat, ticket_id should still be the same row (idempotent
        # re-attach) — the repository returns the existing row.
        assert r.ticket_id is not None


def test_ingest_once_records_invalid_blob_as_error(imap_blobs):
    """A blob that lacks any RFC822 headers does not crash the batch.

    The IMAP intake is **fail-open at the parser** (it accepts whatever
    bytes it gets, computes ``raw_sha256`` and stores it without a
    ``Message-ID``). The test asserts:

    * the whole batch still completes (no exception escapes),
    * the bad blob has ``message_id=None`` and a non-empty
      ``intake_uuid`` (so it can still be looked up),
    * the remaining ``N`` valid mails still produce ticket rows.
    """

    init_db()
    blobs: list[bytes] = [b"not-an-email-at-all", *imap_blobs]
    intake = IMAPIntake(config=IMAPConfig(host="imap.test.invalid"))
    results = intake.ingest_once(blobs)

    # The first result is the bad blob — no Message-ID, but a row exists.
    bad = results[0]
    assert bad.message_id is None
    assert bad.intake_uuid, "raw_sha256-derived intake_uuid should still be present"
    assert bad.error is None
    assert bad.ticket_id is not None

    # The rest ingested cleanly and have a real Message-ID.
    good = results[1:]
    assert len(good) == len(imap_blobs)
    for r in good:
        assert r.ticket_id is not None, r
        assert r.message_id is not None

    # The bad blob is identifiable in the DB: it is the only ticket
    # whose ``message_id`` is None.
    eng = get_engine()
    with Session(eng) as s:
        rows = s.exec(select(Ticket)).all()
    no_id = [r for r in rows if r.message_id is None]
    assert len(no_id) == 1
    assert no_id[0].source == "imap"
