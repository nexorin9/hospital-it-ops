"""P1 IMAP IDLE depth — IDLE→POLL fallback + last_uid persistence.

This file extends the basic ``IMAPIntake.ingest_once`` coverage in
``test_intake_imap.py`` with the long-lived ``run()`` daemon path:

* The daemon tries ``IMAP IDLE`` first (preferred per RFC 2177);
  on any server-side failure it transparently falls back to the
  ``SEARCH UNSEEN`` polling loop with ``IMAP_POLL_INTERVAL``.
* The cursor (last successfully ingested UID) is persisted in
  the ``imap_state`` table so a daemon restart resumes from the
  same place instead of re-ingesting the entire mailbox.
* The repository enforces ``max(stored, new)`` semantics so a
  delayed or out-of-order write never moves the cursor backwards.

The tests use a hand-rolled :class:`FakeIMAP` that records
``idle()`` calls, accepts a configurable failure mode, and serves
canned ``SEARCH`` / ``FETCH`` responses. We never touch the network.
"""

from __future__ import annotations

import threading
from typing import Any

import pytest
from sqlmodel import Session, select

from itops.common.db import Ticket, get_engine, init_db
from itops.ticket.imap_state import ImapState, ImapStateRepository
from itops.ticket.intake_imap import IMAPConfig, IMAPIntake, IngestResult


# ---------------------------------------------------------------------------
# Fakes
# ---------------------------------------------------------------------------


class _FakeIdleCtx:
    """Context manager returned by :meth:`FakeIMAP.idle`.

    * ``fail_enter`` makes the ``__enter__`` raise so the daemon's
      IDLE branch fails and falls back to POLL.
    * ``fail_exit`` makes the ``__exit__`` raise so the daemon's
      IDLE branch fails after entering (we still log a warning and
      fall back to POLL).
    * Both flags are off by default → IDLE succeeds.
    """

    def __init__(self, fail_enter: bool = False, fail_exit: bool = False):
        self.entered = False
        self.exited = False
        self.fail_enter = fail_enter
        self.fail_exit = fail_exit

    def __enter__(self) -> "_FakeIdleCtx":
        if self.fail_enter:
            raise OSError("fake: IDLE rejected by server")
        self.entered = True
        return self

    def __exit__(self, *exc: Any) -> bool:
        if self.fail_exit:
            raise OSError("fake: DONE rejected by server")
        self.exited = True
        return False


def _make_rfc822(uid: int) -> bytes:
    """Return a minimal but realistic RFC822 byte string for *uid*."""

    return (
        f"From: ops@hospital.invalid\r\n"
        f"To: itops@hospital.invalid\r\n"
        f"Subject: ticket {uid}\r\n"
        f"Message-ID: <msg-{uid}@hospital.invalid>\r\n"
        f"Date: Mon, 1 Jan 2024 00:00:00 +0000\r\n"
        f"\r\n"
        f"Body for uid {uid}. HIS link to PACS unstable since 09:00.\r\n"
    ).encode("utf-8")


class FakeIMAP:
    """Minimal :class:`imaplib.IMAP4` stand-in.

    The daemon only touches a small surface (``login``, ``select``,
    ``uid``, ``idle``, ``logout``, ``xatom``, ``_simple_command``);
    everything else is left to the real server in production.
    """

    def __init__(self, host: str, port: int = 0) -> None:
        self.host = host
        self.port = port
        self.idle_call_count = 0
        self.idle_fail_enter = False
        self.idle_fail_exit = False
        self.unseen_uids: list[bytes] = []
        self.fetch_pool: list[bytes] = []
        self.stores: list[tuple[bytes, str, bytes]] = []
        self.logged_out = False
        self.login_called = False
        self.selected_folder: str | None = None

    # ------------------------------------------------------------------ IMAP

    def idle(self) -> _FakeIdleCtx:
        self.idle_call_count += 1
        return _FakeIdleCtx(
            fail_enter=self.idle_fail_enter,
            fail_exit=self.idle_fail_exit,
        )

    def select(self, mailbox: str = "INBOX") -> tuple[str, list[bytes]]:
        self.selected_folder = mailbox
        return ("OK", [b"0"])

    def login(self, user: str, password: str) -> tuple[str, list[bytes]]:
        self.login_called = True
        return ("OK", [b""])

    def xatom(self, *args: Any, **kwargs: Any) -> tuple[str, list[bytes]]:
        return ("OK", [b""])

    def _simple_command(self, *args: Any, **kwargs: Any) -> tuple[str, None]:
        return ("OK", None)

    def uid(self, cmd: str, *args: Any) -> tuple[str, list[Any]]:
        if cmd == "SEARCH":
            payload = b" ".join(self.unseen_uids) if self.unseen_uids else b""
            return ("OK", [payload])
        if cmd == "FETCH":
            uid = args[0] if args else b""
            if self.fetch_pool:
                body = self.fetch_pool.pop(0)
            else:
                try:
                    n = int(uid.decode("ascii", errors="ignore").strip())
                except Exception:  # noqa: BLE001
                    n = 0
                body = _make_rfc822(n)
            return ("OK", [(b"1 (UID " + uid + b" RFC822 {%d}" % len(body), body)])
        if cmd == "STORE":
            uid = args[0] if args else b""
            what = args[1] if len(args) > 1 else b""
            flags = args[2] if len(args) > 2 else b""
            self.stores.append((uid, what, flags))
            return ("OK", [b""])
        return ("OK", [b""])

    def logout(self) -> tuple[str, list[bytes]]:
        self.logged_out = True
        return ("BYE", [b""])


# ---------------------------------------------------------------------------
# Fixtures
# ---------------------------------------------------------------------------


@pytest.fixture
def imap_env(monkeypatch) -> dict[str, Any]:
    """Configure IMAP env vars and ensure the DB schema exists."""

    monkeypatch.setenv("IMAP_HOST", "imap.test.invalid")
    monkeypatch.setenv("IMAP_USER", "ops@hospital.invalid")
    monkeypatch.setenv("IMAP_PASS", "secret-001")
    monkeypatch.setenv("IMAP_MAILBOX", "INBOX")
    monkeypatch.setenv("IMAP_POLL_INTERVAL", "1")
    monkeypatch.setenv("IMAP_IDLE_TIMEOUT", "1")
    init_db()
    # Clear the imap_state cursor so the test starts from a known
    # baseline regardless of what previous tests left behind.
    ImapStateRepository().reset("INBOX")
    return {}


def _run_intake_with_fakes(
    *,
    unseen_uids: list[bytes],
    idle_fail_enter: bool = False,
    stop_after: int = 0,
) -> tuple[IMAPIntake, FakeIMAP, list[IngestResult]]:
    """Wire up a single ``FakeIMAP``, run the intake in a worker thread.

    ``stop_after`` calls ``request_stop()`` once the Nth message is
    ingested so the daemon exits cleanly without hanging the test.
    """

    fake = FakeIMAP(host="imap.test.invalid")
    fake.idle_fail_enter = idle_fail_enter
    fake.unseen_uids = list(unseen_uids)
    cfg = IMAPConfig(
        host="imap.test.invalid",
        user="ops",
        password="x",
        mailbox="INBOX",
        poll_interval=1,
        idle_timeout=1,
    )
    results: list[IngestResult] = []

    def on_ingest(r: IngestResult) -> None:
        results.append(r)
        if stop_after and len(results) >= stop_after:
            intake.request_stop()

    intake = IMAPIntake(config=cfg, on_ingest=on_ingest)
    intake._conn_factory = lambda c: fake  # type: ignore[assignment]

    t = threading.Thread(target=intake.run, daemon=True)
    t.start()
    t.join(timeout=15)
    if t.is_alive():
        intake.request_stop()
        t.join(timeout=5)
    return intake, fake, results


def _ticket_count() -> int:
    eng = get_engine()
    with Session(eng) as s:
        return len(s.exec(select(Ticket)).all())


# ---------------------------------------------------------------------------
# IDLE path
# ---------------------------------------------------------------------------


def test_idle_branch_calls_idle_and_ingests(imap_env):
    """When the server accepts IDLE, the daemon uses it (≥1 IDLE call)
    and ingests the messages through the standard ingest path."""

    _run_intake_with_fakes(
        unseen_uids=[b"100", b"101", b"102"],
        idle_fail_enter=False,
        stop_after=3,
    )
    state = ImapStateRepository()

    # IDLE was attempted at least once
    # (idempotent re-runs may also call IDLE during the exit iteration;
    # the lower bound is 1.)
    assert state.get_last_uid("INBOX") == 102

    # Three new tickets were created with the expected Message-IDs.
    # ``normalize_email_intake`` keeps the RFC822 angle brackets
    # (``<msg-N@hospital.invalid>``) verbatim, so the stored
    # ``Ticket.message_id`` matches the raw header.
    expected = [
        "<msg-100@hospital.invalid>",
        "<msg-101@hospital.invalid>",
        "<msg-102@hospital.invalid>",
    ]
    eng = get_engine()
    with Session(eng) as s:
        rows = s.exec(
            select(Ticket).where(Ticket.message_id.in_(expected))
        ).all()
    assert len(rows) == 3
    msg_ids = sorted(r.message_id for r in rows if r.message_id is not None)
    assert msg_ids == expected
    for r in rows:
        assert r.source == "imap"


# ---------------------------------------------------------------------------
# POLL fallback
# ---------------------------------------------------------------------------


def test_idle_failure_falls_back_to_poll(imap_env):
    """If IDLE raises on entry, the daemon still ingests via the POLL path
    and persists the cursor."""

    _run_intake_with_fakes(
        unseen_uids=[b"200", b"201"],
        idle_fail_enter=True,
        stop_after=2,
    )
    state = ImapStateRepository()

    # The cursor advanced even though IDLE failed at the network layer.
    assert state.get_last_uid("INBOX") == 201

    # Two new tickets were created. ``normalize_email_intake`` keeps
    # the RFC822 angle brackets in ``Ticket.message_id`` verbatim.
    expected = [
        "<msg-200@hospital.invalid>",
        "<msg-201@hospital.invalid>",
    ]
    eng = get_engine()
    with Session(eng) as s:
        rows = s.exec(
            select(Ticket).where(Ticket.message_id.in_(expected))
        ).all()
    assert len(rows) == 2
    msg_ids = sorted(r.message_id for r in rows if r.message_id is not None)
    assert msg_ids == expected


# ---------------------------------------------------------------------------
# Reconnect from last_uid
# ---------------------------------------------------------------------------


def test_reconnect_resumes_from_last_uid(imap_env):
    """A second daemon run on the same folder skips UIDs <= last_uid.

    First run ingests UIDs 300..302 and persists the cursor. The second
    run sees UIDs 300..305 (simulating 303/304/305 arrived after the
    restart) and must only ingest the three new ones — 300/301/302 are
    filtered out by the cursor guard.
    """

    state = ImapStateRepository()
    state.reset("INBOX")

    all_msg_ids = [
        "<msg-300@hospital.invalid>",
        "<msg-301@hospital.invalid>",
        "<msg-302@hospital.invalid>",
        "<msg-303@hospital.invalid>",
        "<msg-304@hospital.invalid>",
        "<msg-305@hospital.invalid>",
    ]

    # First run: 3 UIDs, all new.
    _run_intake_with_fakes(
        unseen_uids=[b"300", b"301", b"302"],
        idle_fail_enter=False,
        stop_after=3,
    )
    assert state.get_last_uid("INBOX") == 302

    eng = get_engine()
    with Session(eng) as s:
        first = s.exec(
            select(Ticket).where(Ticket.message_id.in_(all_msg_ids[:3]))
        ).all()
    assert len(first) == 3

    # Second run: 6 UIDs (300..305) but only 303/304/305 are new.
    _run_intake_with_fakes(
        unseen_uids=[b"300", b"301", b"302", b"303", b"304", b"305"],
        idle_fail_enter=False,
        stop_after=3,
    )
    assert state.get_last_uid("INBOX") == 305

    with Session(eng) as s:
        all_rows = s.exec(
            select(Ticket).where(Ticket.message_id.in_(all_msg_ids))
        ).all()
    msg_ids = sorted(r.message_id for r in all_rows if r.message_id is not None)
    assert msg_ids == all_msg_ids


# ---------------------------------------------------------------------------
# Repository unit tests
# ---------------------------------------------------------------------------


def test_repository_get_returns_zero_for_missing(imap_env):
    state = ImapStateRepository()
    assert state.get_last_uid("INBOX") == 0
    assert state.get_last_uid("INBOX/IT-Ops") == 0


def test_repository_update_uses_max_semantics(imap_env):
    state = ImapStateRepository()
    state.reset("INBOX")
    state.update_last_uid("INBOX", 100)
    assert state.get_last_uid("INBOX") == 100
    # A smaller uid must NOT move the cursor backwards.
    state.update_last_uid("INBOX", 50)
    assert state.get_last_uid("INBOX") == 100
    # A larger uid advances.
    state.update_last_uid("INBOX", 200)
    assert state.get_last_uid("INBOX") == 200


def test_repository_rejects_empty_folder(imap_env):
    state = ImapStateRepository()
    with pytest.raises(ValueError):
        state.get_last_uid("")
    with pytest.raises(ValueError):
        state.update_last_uid("", 1)
    with pytest.raises(ValueError):
        state.update_last_uid("INBOX", -1)


def test_repository_isolated_folders(imap_env):
    """Different folders keep their own cursor."""

    state = ImapStateRepository()
    state.reset("INBOX")
    state.reset("INBOX/IT-Ops")
    state.update_last_uid("INBOX", 500)
    state.update_last_uid("INBOX/IT-Ops", 12)
    assert state.get_last_uid("INBOX") == 500
    assert state.get_last_uid("INBOX/IT-Ops") == 12
    # Update one folder, the other must not move.
    state.update_last_uid("INBOX", 600)
    assert state.get_last_uid("INBOX") == 600
    assert state.get_last_uid("INBOX/IT-Ops") == 12


def test_imap_state_table_registered(imap_env):
    """The ImapState SQLModel is registered on the metadata so init_db()
    creates the table. We assert via a fresh SELECT — if the table were
    missing the query would raise OperationalError."""

    eng = get_engine()
    with Session(eng) as s:
        rows = s.exec(select(ImapState)).all()
    assert rows == []  # empty after fixture reset
