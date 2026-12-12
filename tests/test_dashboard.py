"""P1 Web 看板三泳道 + SSE + 状态机推进 — 测试.

覆盖需求：

1. ``GET /`` 渲染三泳道页面（HTML 含三泳道标签 + 配色变量）。
2. ``GET /sse`` 返回 ``text/event-stream``，广播 ``ticket.transitioned`` 事件。
3. ``GET /api/tickets`` 返回三泳道 JSON。
4. ``GET /api/tickets/{id}`` 返回 ticket 详情（raw_text + tool_calls + state_log）。
5. ``POST /api/tickets/{id}/transition`` 推进状态机；非法迁移返回 409。
6. ``GET /api/lane_summary`` 轻量计数。
"""

from __future__ import annotations

import asyncio
import threading
import time
from datetime import datetime, timezone

import pytest
from fastapi.testclient import TestClient
from sqlmodel import Session, select

from itops.common.app import create_app
from itops.common.db import StateLog, Ticket, ToolCall, get_engine, init_db
from itops.common.sse import broadcaster
from itops.dashboard.routes import LANE_GROUPS
from itops.ticket.ingest import Intake
from itops.ticket.machine import TicketStateMachine
from itops.ticket.store import TicketRepository


# ---------------------------------------------------------------------------
# Fixtures
# ---------------------------------------------------------------------------


def _make_intake(
    *, source: str = "http", message_id: str | None = None,
    raw_text: str = "门诊收费异常 多窗口报错",
) -> Intake:
    return Intake(
        intake_uuid=f"dash-{int(time.time() * 1000)}-{id(object())}",
        source=source,
        message_id=message_id,
        subject="收费异常",
        raw_text=raw_text,
        raw_sha256="0" * 64,
        received_at=datetime.now(timezone.utc),
    )


@pytest.fixture
def client():
    """Build a TestClient; the conftest isolated_db fixture already points
    DB_PATH at a tmp_path SQLite file."""

    return TestClient(create_app())


@pytest.fixture
def seeded_tickets():
    """Create three tickets and run them through the state machine so each
    lane has at least one card. Returns ``{lane: ticket_id}``."""

    init_db()
    repo = TicketRepository(intake_dump_dir="/tmp/dash-intake-tests")
    machine = TicketStateMachine()

    seeds: dict[str, int] = {}

    # 待分派 = classified
    a = repo.create(_make_intake(message_id="dash-a"))
    machine.apply(a.id, "intake", "classified", actor="test", reason="seed")
    machine.apply(a.id, "classified", "dispatched", actor="test", reason="seed")
    # 然后在 dispatched 上给它放回去 classified 来塞 待分派 泳道：
    machine.apply(a.id, "dispatched", "classified", actor="test", reason="seed")
    seeds["待分派"] = a.id

    # 进行中 = dispatched + acknowledged
    b = repo.create(_make_intake(message_id="dash-b"))
    machine.apply(b.id, "intake", "classified", actor="test", reason="seed")
    machine.apply(b.id, "classified", "dispatched", actor="test", reason="seed")
    seeds["进行中"] = b.id

    # 待复核 = resolved
    c = repo.create(_make_intake(message_id="dash-c"))
    machine.apply(c.id, "intake", "classified", actor="test", reason="seed")
    machine.apply(c.id, "classified", "dispatched", actor="test", reason="seed")
    machine.apply(c.id, "dispatched", "acknowledged", actor="test", reason="seed")
    machine.apply(c.id, "acknowledged", "resolved", actor="test", reason="seed")
    seeds["待复核"] = c.id

    return seeds


# ---------------------------------------------------------------------------
# 1. GET / 渲染
# ---------------------------------------------------------------------------


def test_dashboard_index_renders_three_lanes(client, seeded_tickets):
    """首页返回 200，HTML 含三泳道标签与配色变量。"""

    resp = client.get("/")
    assert resp.status_code == 200, resp.text
    body = resp.text
    # 三泳道标签
    for lane in LANE_GROUPS:
        assert lane in body, f"missing lane label: {lane}"
    # 配色（CSS 变量形式也在 HTML 内）
    for color in ("#1f4e79", "#2e7d32", "#c62828"):
        assert color in body, f"missing color hint: {color}"
    # 静态资源引用
    assert "/static/app.css" in body
    assert "/static/app.js" in body
    # 至少一个 ticket id 出现在列表（classified 的 ticket）
    tid = seeded_tickets["待分派"]
    assert f"#{tid}" in body


def test_dashboard_index_empty_db(client):
    """空 DB 时三泳道渲染空列表。"""

    resp = client.get("/")
    assert resp.status_code == 200
    body = resp.text
    for lane in LANE_GROUPS:
        assert lane in body


# ---------------------------------------------------------------------------
# 2. SSE
# ---------------------------------------------------------------------------


def test_sse_endpoint_returns_event_stream_content_type(client):
    """``GET /sse`` 路由返回 ``StreamingResponse(media_type='text/event-stream')``。

    TestClient 在 ``client.stream`` / ``client.get`` 下都会缓冲整个流
    （infinite keepalive 循环会让它永远不返回），所以这里改成直接调用
    路由函数并校验返回的响应对象的 media_type。
    """

    from fastapi import Request
    from fastapi.responses import StreamingResponse

    from itops.dashboard.routes import sse_endpoint

    # 构造一个最小的 Request 替身 — 路由只用 request.app.state 与 query_params
    class _State:
        broadcaster = None  # 让走 noop 分支即可

    class _App:
        state = _State()

    class _Req:
        app = _App()
        query_params = {}  # 默认 15s keepalive

        async def is_disconnected(self):  # noqa: D401
            return False

    resp = asyncio.run(sse_endpoint(_Req()))  # type: ignore[arg-type]
    assert isinstance(resp, StreamingResponse)
    assert "text/event-stream" in resp.media_type


def test_sse_broadcasts_ticket_transitioned(client, seeded_tickets):
    """验证 SSE 路由的合约：broadcaster 推送一帧后，订阅者能拿到对应字节。

    TestClient 无法在 ``client.stream`` 里逐 chunk 拿到字节（它会缓冲整个
    流直到连接关闭或生成器结束），所以这里直接验证 broadcaster 的合约：
    模拟 SSE 路由做 ``subscribe() + queue.get()``，从另一侧 publish，看
    订阅者拿到的字节里是否含 event/ticket_id。
    """

    tid = seeded_tickets["待分派"]
    payload = {"ticket_id": tid, "from": "classified", "to": "dispatched", "actor": "test"}

    queue = broadcaster.subscribe()
    try:
        # 模拟路由的 _stream() 内部循环 — 拿 entity_id 后查 latest frame
        async def _wait_one():
            entity_id = await asyncio.wait_for(queue.get(), timeout=2.0)
            broadcaster.consume_pending(queue, entity_id)
            return broadcaster.cached_frame_for(entity_id)

        async def _publish():
            await broadcaster.publish("ticket.transitioned", str(tid), payload)

        async def _runner():
            # 并行：等订阅队列 + 推一帧
            waiter = asyncio.create_task(_wait_one())
            await asyncio.sleep(0.05)  # 让订阅先就位
            await _publish()
            return await waiter

        msg = asyncio.run(_runner())
        assert msg is not None, "expected a frame from cached_frame_for"
        assert b"ticket.transitioned" in msg, msg[:200]
        assert str(tid).encode() in msg
    finally:
        broadcaster.unsubscribe(queue)


# ---------------------------------------------------------------------------
# 3. JSON API
# ---------------------------------------------------------------------------


def test_api_tickets_returns_three_lane_groups(client, seeded_tickets):
    """``GET /api/tickets`` 返回 ``{待分派, 进行中, 待复核}`` 三键。"""

    resp = client.get("/api/tickets")
    assert resp.status_code == 200, resp.text
    data = resp.json()
    assert set(data.keys()) == set(LANE_GROUPS.keys())
    counts = {lane: len(items) for lane, items in data.items()}
    assert counts["待分派"] >= 1
    assert counts["进行中"] >= 1
    assert counts["待复核"] >= 1
    # 至少一个 ticket id 能在响应里找到
    found = any(
        any(t["id"] == seeded_tickets[lane] for t in data[lane])
        for lane in LANE_GROUPS
    )
    assert found


def test_api_lane_summary(client, seeded_tickets):
    """``GET /api/lane_summary`` 返回各泳道计数。"""

    resp = client.get("/api/lane_summary")
    assert resp.status_code == 200
    body = resp.json()
    assert "lanes" in body
    assert set(body["lanes"].keys()) == set(LANE_GROUPS.keys())
    for lane, count in body["lanes"].items():
        assert count >= 1, lane


def test_api_ticket_detail_returns_raw_text_and_timelines(client, seeded_tickets):
    """``GET /api/tickets/{id}`` 返回 raw_text + tool_calls + state_log。"""

    tid = seeded_tickets["待分派"]
    resp = client.get(f"/api/tickets/{tid}")
    assert resp.status_code == 200, resp.text
    body = resp.json()
    assert body["id"] == tid
    assert "raw_text" in body
    assert "tool_calls" in body
    assert "state_log" in body
    # state_log 至少含一次迁移（intake→classified 等）
    assert len(body["state_log"]) >= 1
    transitions = [(s["from_state"], s["to_state"]) for s in body["state_log"]]
    assert ("intake", "classified") in transitions


def test_api_ticket_detail_404_when_missing(client):
    """不存在的 ticket id 返回 404。"""

    resp = client.get("/api/tickets/999999")
    assert resp.status_code == 404


# ---------------------------------------------------------------------------
# 4. 状态机推进
# ---------------------------------------------------------------------------


def test_transition_endpoint_moves_ticket_through_machine(client, seeded_tickets):
    """``POST /api/tickets/{id}/transition`` 合法迁移 → 200；非法 → 409。"""

    tid = seeded_tickets["待分派"]
    # 当前是 classified；classified → dispatched 合法
    resp = client.post(
        f"/api/tickets/{tid}/transition",
        json={"to_state": "dispatched", "actor": "tester", "reason": "go"},
    )
    assert resp.status_code == 200, resp.text
    body = resp.json()
    assert body["ok"] is True
    assert body["ticket"]["status"] == "dispatched"

    # DB 端：state_log 末尾应是 dispatched
    init_db()
    eng = get_engine()
    with Session(eng) as session:
        logs = session.exec(
            select(StateLog)
            .where(StateLog.entity_type == "ticket", StateLog.entity_id == tid)
            .order_by(StateLog.ts.asc())
        ).all()
    assert logs[-1].to_state == "dispatched"
    assert logs[-1].actor == "tester"
    assert logs[-1].reason == "go"


def test_transition_endpoint_rejects_illegal_state(client, seeded_tickets):
    """非法迁移（如 classified → resolved）→ 409，状态不变。"""

    tid = seeded_tickets["待分派"]
    before = client.get(f"/api/tickets/{tid}").json()["status"]
    assert before == "classified"

    resp = client.post(
        f"/api/tickets/{tid}/transition",
        json={"to_state": "resolved", "actor": "tester"},
    )
    assert resp.status_code == 409, resp.text
    detail = resp.json()["detail"]
    assert detail["from"] == "classified"
    assert detail["to"] == "resolved"
    assert "dispatched" in detail["allowed"] or "intake" in detail["allowed"]

    # 状态真的没变
    after = client.get(f"/api/tickets/{tid}").json()["status"]
    assert after == "classified"


def test_transition_endpoint_404_when_ticket_missing(client):
    resp = client.post(
        "/api/tickets/999999/transition",
        json={"to_state": "dispatched"},
    )
    assert resp.status_code == 404


# ---------------------------------------------------------------------------
# 5. CLI 子命令
# ---------------------------------------------------------------------------


def test_cli_status_subcommand_runs():
    """``python -m itops dashboard status`` 不抛异常，输出三泳道行。"""

    import subprocess
    import sys
    from pathlib import Path

    project_root = Path(__file__).resolve().parents[1]
    env = {
        **__import__("os").environ,
        "PYTHONPATH": str(project_root),
        "DB_PATH": str(project_root / "var" / "test-state.sqlite"),
        # Credential gate requires all four critical keys; status is a
        # read-only command but still goes through __main__.main().
        "MODEL_BASE_URL": "https://api.openai.com/v1",
        "MODEL_API_KEY": "sk-test-status-only",
        "MODEL_NAME": "gpt-4o-mini",
    }
    proc = subprocess.run(
        [sys.executable, "-m", "itops", "dashboard", "status"],
        capture_output=True, text=True, timeout=15,
        cwd=str(project_root),
        env=env,
    )
    # status 子命令不应抛非零退出
    assert proc.returncode == 0, proc.stderr
    # 输出含三泳道
    for lane in LANE_GROUPS:
        assert lane in proc.stdout
