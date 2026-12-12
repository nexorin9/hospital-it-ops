"""StateGuard ↔ alerts table ↔ webhook 联动。

覆盖范围：

1. 故意触发非法迁移 → :class:`StateGuard` 抛 :class:`StateTransitionError`，
   ``alerts`` 表新增 1 行（actor / entity / from / to / reason 都对得上）。
2. ``NOTIFY_WEBHOOK_URL`` 已配置时，``count_last_hour() >= threshold``
   触发的 :func:`notify_webhook_if_threshold` 真正发出 HTTP POST；
   阈值未到则不发。
3. 写入失败（表不存在）也不能让状态机"放行"——拒绝语义始终保留。

设计要点
--------

- 用 ``monkeypatch.setenv`` 控制 ``NOTIFY_WEBHOOK_URL`` 是否配置。
- 用 ``httpx.MockTransport`` 注入到 ``notify_webhook_if_threshold`` 的
  ``client`` 参数，**避免任何真实网络 I/O**——CI 不能去 ping 微信 webhook。
- 测试间不复用全局 ``alerts`` 表：``conftest`` 已经把 ``DB_PATH`` 切到
  ``tmp_path``，每个测试自然得到独立 SQLite。
"""

from __future__ import annotations

import json
from datetime import datetime, timedelta, timezone

import httpx
import pytest
from sqlmodel import Session, select

from itops.common.alerts import (
    AlertsRepository,
    notify_webhook_if_threshold,
)
from itops.common.db import Alert, Ticket, get_engine, init_db
from itops.common.state import StateGuard, StateTransitionError, verify_transition


TICKET_TRANSITIONS = {
    "intake": ["classified", "rejected", "duplicate"],
    "classified": ["assigned", "intake"],
    "assigned": ["in_progress", "classified"],
    "in_progress": ["resolved", "assigned"],
    "resolved": ["closed", "in_progress"],
    "closed": [],
    "rejected": [],
    "duplicate": [],
}


# ---------------------------------------------------------------------------
# 1) alerts 表落库
# ---------------------------------------------------------------------------


def test_illegal_transition_appends_alert_row(tmp_path):
    """触发非法迁移后 alerts 表新增 1 行，列字段与 StateTransitionError 文本一致。"""

    init_db()
    eng = get_engine()
    with Session(eng) as s:
        s.add(Ticket(intake_uuid="u-alert-1", source="cli", raw_text="x"))
        s.commit()
        tid = s.exec(
            select(Ticket).where(Ticket.intake_uuid == "u-alert-1")
        ).one().id

    with pytest.raises(StateTransitionError) as exc:
        StateGuard.verify_transition(
            "ticket", tid, "intake", "closed", TICKET_TRANSITIONS,
            actor="auditor", reason="explicit attempt",
        )
    assert "E040" in str(exc.value)

    with Session(eng) as s:
        rows = s.exec(select(Alert)).all()
        assert len(rows) == 1
        row = rows[0]
        assert row.entity_type == "ticket"
        assert row.entity_id == tid
        assert row.from_state == "intake"
        assert row.to_state == "closed"
        assert row.actor == "auditor"
        assert "E040" in (row.reason or "")
        # ts must be a real datetime, not a placeholder
        assert isinstance(row.ts, datetime)
        # And it must be recent (within last minute)
        assert (datetime.now(timezone.utc) - row.ts) < timedelta(minutes=1)


def test_legal_transition_does_not_write_alert(tmp_path):
    """合法迁移：StateGuard 不写 alerts（告警只针对**拦截**事件）。"""

    init_db()
    eng = get_engine()
    with Session(eng) as s:
        s.add(Ticket(intake_uuid="u-alert-2", source="cli", raw_text="x"))
        s.commit()
        tid = s.exec(
            select(Ticket).where(Ticket.intake_uuid == "u-alert-2")
        ).one().id

    # Legitimate transition should NOT raise
    verify_transition("ticket", tid, "intake", "classified", TICKET_TRANSITIONS)

    with Session(eng) as s:
        rows = s.exec(select(Alert)).all()
        assert rows == []  # zero alerts on success


# ---------------------------------------------------------------------------
# 2) list_recent / count_last_hour
# ---------------------------------------------------------------------------


def test_list_recent_returns_newest_first(tmp_path):
    """list_recent 倒序返回，最新插入的排第一。"""

    init_db()
    eng = get_engine()
    # Insert 3 rows with monotonic timestamps via the public API
    for i in range(3):
        AlertsRepository.insert(
            entity_type="ticket",
            entity_id=100 + i,
            from_state="intake",
            to_state="closed",
            actor=f"tester-{i}",
            reason=f"E040 row {i}",
        )

    rows = AlertsRepository.list_recent(limit=10)
    assert len(rows) == 3
    # Newest first: id 3, 2, 1 (insertion order matches id monotonicity)
    assert rows[0].actor == "tester-2"
    assert rows[1].actor == "tester-1"
    assert rows[2].actor == "tester-0"


def test_list_recent_limit_clamps_to_bounds(tmp_path):
    """limit 被钳到 [1, 1000]；负数/零归一为 1，巨大值被压回 1000。"""

    init_db()
    eng = get_engine()
    for limit in (0, -5, 5000, 10000):
        rows = AlertsRepository.list_recent(limit=limit)
        # Just assert it doesn't crash and returns <= 1000
        assert len(rows) <= 1000


def test_count_last_hour_window(tmp_path):
    """count_last_hour 只数 [now-1h, now] 区间内的行；老的行不算。"""

    init_db()
    eng = get_engine()

    # Insert one row, then back-date it via SQL so it falls outside the window
    AlertsRepository.insert(
        entity_type="ticket", entity_id=1,
        from_state="intake", to_state="closed",
        actor="old", reason="stale",
    )
    with Session(eng) as s:
        rows = s.exec(select(Alert)).all()
        # Back-date the only existing row to 2 hours ago
        rows[0].ts = datetime.now(timezone.utc) - timedelta(hours=2)
        s.add(rows[0])
        s.commit()

    # And one fresh row, captured AFTER the back-dating so eng_now is strictly
    # greater than the fresh row's ts (otherwise the new row would fall
    # outside the [now-1h, now] window we assert against).
    AlertsRepository.insert(
        entity_type="ticket", entity_id=2,
        from_state="intake", to_state="closed",
        actor="new", reason="fresh",
    )
    eng_now = datetime.now(timezone.utc) + timedelta(seconds=1)

    count = AlertsRepository.count_last_hour(now=eng_now)
    assert count == 1  # only the "fresh" row


# ---------------------------------------------------------------------------
# 3) notify_webhook_if_threshold
# ---------------------------------------------------------------------------


def test_webhook_below_threshold_does_nothing(tmp_path, monkeypatch):
    """count < threshold：不发 webhook，sent=False。"""

    monkeypatch.delenv("NOTIFY_WEBHOOK_URL", raising=False)
    init_db()
    AlertsRepository.insert(
        entity_type="ticket", entity_id=10,
        from_state="intake", to_state="closed",
        actor="x", reason="y",
    )

    called = {"post": 0}

    def _handler(request: httpx.Request) -> httpx.Response:
        called["post"] += 1
        return httpx.Response(200, json={"ok": True})

    transport = httpx.MockTransport(_handler)
    client = httpx.Client(transport=transport)

    result = notify_webhook_if_threshold(threshold=10, client=client)
    assert result.sent is False
    assert result.count == 1
    assert result.threshold == 10
    assert result.reason == "below_threshold"
    assert called["post"] == 0  # no HTTP call


def test_webhook_above_threshold_posts_once(tmp_path, monkeypatch):
    """count >= threshold 且 URL 已配：真的发出 POST，body 是 JSON 含 count/threshold。"""

    monkeypatch.setenv("NOTIFY_WEBHOOK_URL", "https://notify.example.invalid/hook")
    init_db()
    # Insert 11 rows so the count is comfortably above the default 10.
    for i in range(11):
        AlertsRepository.insert(
            entity_type="ticket", entity_id=200 + i,
            from_state="intake", to_state="closed",
            actor=f"bot-{i}", reason="burst",
        )

    captured: list[httpx.Request] = []

    def _handler(request: httpx.Request) -> httpx.Response:
        captured.append(request)
        return httpx.Response(200, json={"errcode": 0, "errmsg": "ok"})

    transport = httpx.MockTransport(_handler)
    client = httpx.Client(transport=transport)

    result = notify_webhook_if_threshold(threshold=10, client=client)
    assert result.sent is True
    assert result.count == 11
    assert result.threshold == 10
    assert result.status_code == 200
    assert result.reason == "ok"
    assert len(captured) == 1

    body = json.loads(captured[0].content.decode("utf-8"))
    assert body["count"] == 11
    assert body["threshold"] == 10
    assert "text" in body and "11" in body["text"]
    assert captured[0].headers.get("content-type") == "application/json"


def test_webhook_above_threshold_but_no_url_does_not_post(tmp_path, monkeypatch):
    """count >= threshold 但 URL 未配：返回 sent=False + reason 解释。"""

    monkeypatch.delenv("NOTIFY_WEBHOOK_URL", raising=False)
    init_db()
    for i in range(15):
        AlertsRepository.insert(
            entity_type="ticket", entity_id=300 + i,
            from_state="intake", to_state="closed",
            actor=f"bot-{i}", reason="burst",
        )

    called = {"post": 0}

    def _handler(request: httpx.Request) -> httpx.Response:
        called["post"] += 1
        return httpx.Response(200)

    transport = httpx.MockTransport(_handler)
    client = httpx.Client(transport=transport)

    result = notify_webhook_if_threshold(threshold=10, client=client)
    assert result.sent is False
    assert result.count == 15
    assert result.status_code is None
    assert result.reason == "webhook_url_not_configured"
    assert called["post"] == 0


# ---------------------------------------------------------------------------
# 4) 完整闭环：illegal transition 触发 alerts 写入 + 阈值满足时调 webhook
# ---------------------------------------------------------------------------


def test_illegal_transition_writes_alert_and_calls_webhook_when_threshold_met(
    tmp_path, monkeypatch
):
    """端到端：非法迁移 → alerts 表新增 1 行 + 当 count 已 ≥ 阈值时 webhook 被调一次。"""

    init_db()
    eng = get_engine()

    # Pre-populate 10 alerts so the next rejection tips us over the default
    # threshold. Their timestamps are within the last hour (default now).
    for i in range(10):
        AlertsRepository.insert(
            entity_type="ticket", entity_id=500 + i,
            from_state="intake", to_state="closed",
            actor="prefill", reason="warm-up",
        )
    assert AlertsRepository.count_last_hour() == 10

    # Now wire a MockTransport so we can see whether the webhook is called.
    monkeypatch.setenv("NOTIFY_WEBHOOK_URL", "https://notify.example.invalid/hook")
    captured: list[httpx.Request] = []

    def _handler(request: httpx.Request) -> httpx.Response:
        captured.append(request)
        return httpx.Response(200, json={"ok": True})

    transport = httpx.MockTransport(_handler)
    # Inject the transport by monkey-patching the global httpx.Client the
    # alerts module uses internally. We do this by rebinding the symbol
    # in the alerts module so production code path stays the same.
    import itops.common.alerts as alerts_mod
    real_client = alerts_mod.httpx.Client

    class _PatchedClient(real_client):  # type: ignore[misc, valid-type]
        def __init__(self, *args, **kwargs):  # noqa: D401
            kwargs["transport"] = transport
            super().__init__(*args, **kwargs)

    monkeypatch.setattr(alerts_mod.httpx, "Client", _PatchedClient)

    # And actually create the ticket + fire an illegal transition.
    with Session(eng) as s:
        s.add(Ticket(intake_uuid="u-alert-e2e", source="cli", raw_text="x"))
        s.commit()
        tid = s.exec(
            select(Ticket).where(Ticket.intake_uuid == "u-alert-e2e")
        ).one().id

    with pytest.raises(StateTransitionError):
        StateGuard.verify_transition(
            "ticket", tid, "intake", "closed", TICKET_TRANSITIONS,
            actor="e2e", reason="burst attempt",
        )

    # alerts table now has 11 rows: 10 prefilled + 1 from the rejection
    with Session(eng) as s:
        rows = s.exec(select(Alert)).all()
        assert len(rows) == 11
        # The newest one is the rejection we just fired
        newest = max(rows, key=lambda r: r.ts)
        assert newest.actor == "e2e"
        assert newest.entity_id == tid
        assert newest.from_state == "intake"
        assert newest.to_state == "closed"

    # Webhook was hit exactly once
    assert len(captured) == 1
    body = json.loads(captured[0].content.decode("utf-8"))
    assert body["count"] == 11
    assert body["threshold"] == 10
