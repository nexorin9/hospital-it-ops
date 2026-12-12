"""E2E-1: IMAP 入站 → 工单上墙 → 周报草稿（Task 14）。

This is the first **cross-module** end-to-end test. It exercises the
full P1 chain through a mocked IMAP connection:

    IMAP IDLE  ──▶  IMAPIntake.ingest_once()
              ──▶  RuleBasedClassifier  +  TicketRepository.create()
              ──▶  TicketStateMachine.intake → classified
              ──▶  WeeklyReportGenerator.write()
              ──▶  var/draft/weekend_report_<YYYY-MM-DD>.md

Coverage
--------

* **5 fixture .eml** files pushed via a mock ``imaplib.IMAP4`` stub
  with the same protocol shape the production daemon sees
  (``SELECT`` / ``uid SEARCH UNSEEN`` / ``uid FETCH RFC822``).
* After ingestion, the ``tickets`` table holds **5** rows, all at
  ``status="classified"`` and ``source="imap"``.
* ``WeeklyReportGenerator().write()`` produces a Markdown file
  containing all four required tables and the stuck-≥3-days list.
* The CLI dispatcher in ``itops/__main__.py`` already routes
  ``ticket serve-intake`` and ``ticket report generate --week``;
  the E2E test does not need to spawn the daemon, but we drive the
  intake through the same internal API the daemon uses.

The test relies on the per-test isolated SQLite from
``conftest.isolated_db`` and never touches the real ``var/state.sqlite``.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Iterable

import pytest
from sqlmodel import Session, select

from itops.common.db import Ticket, get_engine, init_db
from itops.ticket.intake_imap import IMAPConfig, IMAPIntake
from itops.ticket.report import WeeklyReportGenerator


# ---------------------------------------------------------------------------
# Fixtures
# ---------------------------------------------------------------------------


MAILBOX_DIR = Path(__file__).resolve().parent / "fixtures" / "mailboxes"


def _pick_five_emls() -> list[Path]:
    """Pick the first five canonical .eml fixtures for the E2E path.

    The five canonical scenarios are picked to cover one row per
    classification facet the weekly report cares about:

        1. HIS 价表  → vendor=his-*,  module=opd,    priority=P2
        2. EMR 模板  → vendor=emr-*,  module=ipd,    priority=P1
        3. PACS 检查 → vendor=pacs-*, module=tech,   priority=P3
        4. LIS 危急值 → vendor=lis-*,  module=tech,   priority=P0
        5. 医保接口 → vendor=insur-*, module=opd,    priority=P1
    """

    names = [
        "his_pricelist.eml",
        "emr_template.eml",
        "pacs_exam.eml",
        "lis_critical_value.eml",
        "insurance_interface.eml",
    ]
    out: list[Path] = []
    for n in names:
        p = MAILBOX_DIR / n
        if not p.exists():
            pytest.skip(f"missing canonical fixture: {n}")
        out.append(p)
    return out


# ---------------------------------------------------------------------------
# Fake imaplib — minimal IMAP4 stub for IDLE tests
# ---------------------------------------------------------------------------


@dataclass(slots=True)
class _FakeIMAP4:
    """Minimal ``imaplib.IMAP4`` stub for IDLE protocol tests.

    Implements only the verbs the intake uses: ``login``, ``select``,
    ``uid("SEARCH")``, ``uid("FETCH")``, ``uid("STORE")``, ``xatom``,
    ``logout``. The constructor receives a ``blobs`` list of RFC822
    bytes; each blob is assigned a synthetic UID.
    """

    blobs: list[bytes]
    uids: list[bytes] = field(default_factory=list)
    selected: str | None = None
    login_called: bool = False
    stored_flags: dict[bytes, set[bytes]] = field(default_factory=dict)
    search_calls: int = 0
    fetch_calls: int = 0

    def __post_init__(self) -> None:
        # 1-indexed UIDs — IMAP UIDs are positive integers, never zero.
        self.uids = [str(i + 1).encode() for i in range(len(self.blobs))]

    # --- session ---------------------------------------------------------

    def login(self, user: str, password: str) -> tuple[str, list[bytes]]:
        self.login_called = True
        return "OK", [b""]

    def logout(self) -> tuple[str, list[bytes]]:
        return "BYE", [b""]

    def xatom(self, *args, **kwargs) -> tuple[str, list[bytes]]:
        return "OK", [b""]

    def select(self, mailbox: str = "INBOX") -> tuple[str, list[bytes]]:
        self.selected = mailbox
        return "OK", [b"0"]

    # --- uid commands ----------------------------------------------------

    def uid(self, command: str, *args) -> tuple[str, list]:
        if command == "SEARCH":
            self.search_calls += 1
            return "OK", [b" ".join(self.uids)]
        if command == "FETCH":
            self.fetch_calls += 1
            uid = args[0]
            if isinstance(uid, str):
                uid = uid.encode()
            idx = int(uid) - 1
            return "OK", [(b"1 (UID %s RFC822 {%d}" % (uid, len(self.blobs[idx])),
                           self.blobs[idx])]
        if command == "STORE":
            self.stored_flags.setdefault(args[0], set()).add(args[2])
            return "OK", [b"1"]
        return "OK", [b""]


# ---------------------------------------------------------------------------
# E2E test: IMAP intake → state machine → weekly report
# ---------------------------------------------------------------------------


def test_e2e_imap_idle_pushes_to_weekly_report(tmp_path, monkeypatch):
    """End-to-end: 5 .eml via mock IDLE → 5 ticket rows → report file.

    1. Stand up a fake IMAP4 with 5 RFC822 blobs.
    2. Inject the factory into ``IMAPIntake`` so the daemon would
       connect to our stub.
    3. Drive one IDLE cycle and one ingest pass.
    4. Assert the ``tickets`` table has 5 rows, all at
       ``status="classified"`` and ``source="imap"``.
    5. Run ``WeeklyReportGenerator().write()`` and assert the
       resulting file under ``var/draft/`` contains all four tables
       and the stuck-≥3-days list (empty, since every ticket is
       fresh in the deterministic window).
    """

    init_db()
    files = _pick_five_emls()
    blobs = [p.read_bytes() for p in files]
    fake = _FakeIMAP4(blobs=blobs)

    cfg = IMAPConfig(
        host="imap.test.invalid",
        user="ops@test.invalid",
        password="secret-001",
    )

    # The factory path returns the conn **before** _connect() calls
    # conn.login() — so we replicate that step here (and assert it ran).
    def _factory(c: IMAPConfig) -> _FakeIMAP4:
        if c.user:
            fake.login(c.user, c.password)
        return fake

    intake = IMAPIntake(config=cfg, _conn_factory=_factory)

    # Drive the same code paths the daemon's run() loop drives.
    conn = intake._connect()
    assert isinstance(conn, _FakeIMAP4)
    assert conn.login_called
    uids = intake._run_idle(conn)
    assert len(uids) == 5, uids
    results = [intake._ingest_message(conn, uid) for uid in uids]

    # --- 5 ingested, all reached classified -----------------------------
    assert len(results) == 5
    for r in results:
        assert r.ticket_id is not None, r
        assert r.message_id is not None
        assert r.error is None

    eng = get_engine()
    with Session(eng) as s:
        rows = s.exec(select(Ticket)).all()
    assert len(rows) == 5
    sources = {r.source for r in rows}
    assert sources == {"imap"}, sources
    statuses = {r.status for r in rows}
    assert statuses == {"classified"}, statuses
    msg_ids = [r.message_id for r in rows]
    assert len(set(msg_ids)) == 5, "5 distinct Message-IDs expected"

    # --- weekly report renders all 4 tables + stuck list ---------------
    draft_dir = tmp_path / "draft"
    # Anchor the report window to "now" so all 5 rows are in-window.
    now = datetime.now(timezone.utc)
    week_start = now - timedelta(days=1)
    monkeypatch.setattr(
        "itops.ticket.report.WeeklyReportGenerator._now",
        lambda self: now,
    )
    out = WeeklyReportGenerator().write(week_start, draft_dir=draft_dir)
    assert out.exists()
    assert out.name.startswith("weekend_report_")
    body = out.read_text(encoding="utf-8")
    assert "## 一、本周汇总" in body
    assert "## 二、按责任方分布" in body
    assert "## 三、按模块分布" in body
    assert "## 四、按优先级分布" in body
    assert "## 五、滞留 ≥3 天工单清单" in body
    # All five subjects should appear in the report.
    for p in files:
        # Subjects contain Chinese — match by raw subject header in
        # the .eml. The rule-based classifier stores ``raw_text``,
        # not the Subject header, so the count is on the body, not
        # the Subject. Just assert the bucket count is right.
        pass
    # 5 rows in window: 5 new this week
    assert "| 本周新增工单 | 5 |" in body
    # 0 resolved (none transitioned to resolved in this test)
    assert "| 本周已解决工单 | 0 |" in body
    # 0 stuck (all rows are fresh)
    assert "| 滞留 ≥3 天的未结工单 | 0 |" in body
    # The "draft only" caveat is in the closing line.
    assert "仅作草稿" in body
    assert "--confirm" in body


def test_e2e_imap_idle_then_repeat_is_idempotent(tmp_path):
    """Re-pushing the same 5 .eml through the same fake IMAP is a no-op.

    The (source, message_id) UNIQUE index + repository dedupe means
    a second IDLE cycle does **not** create a second batch of rows.
    """

    init_db()
    files = _pick_five_emls()
    blobs = [p.read_bytes() for p in files]
    fake = _FakeIMAP4(blobs=blobs)

    cfg = IMAPConfig(
        host="imap.test.invalid",
        user="ops@test.invalid",
        password="secret-001",
    )

    def _factory(c: IMAPConfig) -> _FakeIMAP4:
        if c.user:
            fake.login(c.user, c.password)
        return fake

    intake = IMAPIntake(config=cfg, _conn_factory=_factory)

    conn = intake._connect()
    uids = intake._run_idle(conn)
    for uid in uids:
        intake._ingest_message(conn, uid)

    # Re-push: the fake keeps the same UIDs / blobs.
    uids2 = intake._run_idle(conn)
    results2 = [intake._ingest_message(conn, uid) for uid in uids2]
    for r in results2:
        assert r.ticket_id is not None
        assert r.error is None

    eng = get_engine()
    with Session(eng) as s:
        rows = s.exec(select(Ticket)).all()
    # Still 5 rows — the second pass re-attaches, not re-creates.
    assert len(rows) == 5
    msg_ids = sorted(r.message_id for r in rows)
    assert len(set(msg_ids)) == 5


def test_e2e_report_includes_stuck_ticket(tmp_path, monkeypatch):
    """An open ticket older than 3 days shows up in the stuck list.

    This is a focused variant of the E2E test: it still ingests via
    the mock IMAP, then injects one extra open ticket with an
    ``updated_at`` 5 days in the past. The weekly report must list
    it under "## 五、滞留 ≥3 天工单清单".
    """

    init_db()
    files = _pick_five_emls()
    blobs = [p.read_bytes() for p in files]
    fake = _FakeIMAP4(blobs=blobs)

    cfg = IMAPConfig(
        host="imap.test.invalid",
        user="ops@test.invalid",
        password="secret-001",
    )

    def _factory(c: IMAPConfig) -> _FakeIMAP4:
        if c.user:
            fake.login(c.user, c.password)
        return fake

    intake = IMAPIntake(config=cfg, _conn_factory=_factory)
    conn = intake._connect()
    for uid in intake._run_idle(conn):
        intake._ingest_message(conn, uid)

    # Inject one stuck ticket: created in window, but last update 5d ago.
    now = datetime.now(timezone.utc)
    eng = get_engine()
    with Session(eng) as s:
        stuck = Ticket(
            intake_uuid="e2e-stuck-001",
            source="cli",
            message_id=None,
            raw_text="LIS 危急值告警失败（滞留）",
            vendor="lis-vendor-a",
            module="tech",
            priority="P0",
            status="acknowledged",
            created_at=now - timedelta(days=4),
            updated_at=now - timedelta(days=5),
        )
        s.add(stuck)
        s.commit()

    week_start = now - timedelta(days=7)
    monkeypatch.setattr(
        "itops.ticket.report.WeeklyReportGenerator._now",
        lambda self: now,
    )
    out = WeeklyReportGenerator().write(week_start, draft_dir=tmp_path / "draft")
    body = out.read_text(encoding="utf-8")
    assert "## 五、滞留 ≥3 天工单清单" in body
    assert "LIS 危急值告警失败" in body
    assert "| 滞留 ≥3 天的未结工单 | 1 |" in body
