"""P1 看板深度：工单详情面板 + 状态时间线 + 留痕折叠区 — 测试.

Task 19 验收契约：

1. ``GET /api/tickets/{id}`` 返回完整 ticket 字段：raw_text + tool_calls + state_log。
2. tool_calls 列表按 ``tool_call_id`` 升序排列（每条带 tool_call_id/name/args/content/latency_ms/status/ts）。
3. state_log 列表按 ``ts`` 升序（每次状态迁移一行）。
4. 看板首页 HTML 含三泳道 + drawer DOM（``#ticket-detail``）+ 时间线 / 留痕容器锚点。
5. drawer 抽屉宽 320px（CSS 锁定）。
6. 静态资源 HTML 注释中含折叠区（``data-detail="toolcalls"``）与时间线（``data-detail="state-log"``）锚点。
7. ``GET /api/tickets/999999`` 不存在时返回 404。
"""

from __future__ import annotations

import time
from datetime import datetime, timezone

import pytest
from fastapi.testclient import TestClient
from sqlmodel import Session, select

from itops.common.app import create_app
from itops.common.db import StateLog, Ticket, ToolCall, get_engine, init_db
from itops.ticket.ingest import Intake
from itops.ticket.machine import TicketStateMachine
from itops.ticket.store import TicketRepository


# ---------------------------------------------------------------------------
# Fixtures
# ---------------------------------------------------------------------------


def _make_intake(
    *, source: str = "http", message_id: str | None = None,
    raw_text: str = "LIS 标本条码扫不上 多窗口同时段",
) -> Intake:
    return Intake(
        intake_uuid=f"detail-{int(time.time() * 1000)}-{id(object())}",
        source=source,
        message_id=message_id,
        subject="LIS 扫码异常",
        raw_text=raw_text,
        raw_sha256="0" * 64,
        received_at=datetime.now(timezone.utc),
    )


@pytest.fixture
def client():
    return TestClient(create_app())


@pytest.fixture
def seeded_ticket():
    """创建一张 ticket，灌入多条 state_log（迁移 3 次）和 4 条 tool_calls 留痕。"""

    init_db()
    repo = TicketRepository(intake_dump_dir="/tmp/dash-detail-tests")
    machine = TicketStateMachine()

    ticket = repo.create(_make_intake(message_id="detail-seed"))
    # 走 3 次合法迁移
    machine.apply(ticket.id, "intake", "classified", actor="ingest", reason="classifier 命中")
    machine.apply(ticket.id, "classified", "dispatched", actor="operator", reason="分派给 LIS 工程师")
    machine.apply(ticket.id, "dispatched", "acknowledged", actor="engineer-1", reason="已接单")

    # 灌 4 条 tool_calls：编号 c1<c2<c3<c4
    eng = get_engine()
    with Session(eng) as session:
        # 先写入稍后让 ts 看起来无序：人为调换顺序
        for tc_id, name, args, content, latency, status, ts_offset in [
            ("c3-ocr", "ocr_extract", '{"file":"lab.jpg"}', "条码 L123 解析失败", 350, "ok", -2),
            ("c1-nlu", "nlu_classify", '{"text":"条码扫不上"}', '{"module":"LIS","priority":"P2"}', 120, "ok", -4),
            ("c4-priority", "priority_score", '{"severity":2}', "P2", 25, "ok", 0),
            ("c2-vendor", "vendor_route", '{"vendor":"LIS工程师"}', "已分派", 60, "ok", -3),
        ]:
            session.add(
                ToolCall(
                    ticket_id=ticket.id,
                    tool_call_id=tc_id,
                    name=name,
                    args=args,
                    content=content,
                    latency_ms=latency,
                    status=status,
                    ts=datetime.now(timezone.utc).timestamp() + ts_offset and
                       datetime.fromtimestamp(datetime.now(timezone.utc).timestamp() + ts_offset, tz=timezone.utc),
                )
            )
        session.commit()

    return ticket.id


# ---------------------------------------------------------------------------
# 1. API 端点合约
# ---------------------------------------------------------------------------


def test_api_ticket_detail_returns_full_structure(client, seeded_ticket):
    """``GET /api/tickets/{id}`` 返回 raw_text + tool_calls + state_log 全字段。"""

    tid = seeded_ticket
    resp = client.get(f"/api/tickets/{tid}")
    assert resp.status_code == 200, resp.text
    body = resp.json()

    # 顶层字段
    assert body["id"] == tid
    assert "raw_text" in body
    assert "LIS" in body["raw_text"]
    assert "tool_calls" in body and isinstance(body["tool_calls"], list)
    assert "state_log" in body and isinstance(body["state_log"], list)


def test_api_ticket_detail_tool_calls_sorted_by_tool_call_id(client, seeded_ticket):
    """tool_calls 按 ``tool_call_id`` 升序排列，**不是** ts。"""

    resp = client.get(f"/api/tickets/{seeded_ticket}")
    assert resp.status_code == 200
    tcs = resp.json()["tool_calls"]
    assert len(tcs) == 4, f"expected 4 tool_calls, got {len(tcs)}"
    # 每条都带 tool_call_id 字段
    for tc in tcs:
        assert "tool_call_id" in tc
        assert "name" in tc and "args" in tc and "content" in tc
        assert "latency_ms" in tc and "status" in tc and "ts" in tc
    # 顺序：c1 < c2 < c3 < c4
    ids = [tc["tool_call_id"] for tc in tcs]
    assert ids == sorted(ids), f"tool_calls not sorted by tool_call_id: {ids}"


def test_api_ticket_detail_state_log_sorted_by_ts(client, seeded_ticket):
    """state_log 按 ``ts`` 升序，且覆盖 3 次迁移。"""

    resp = client.get(f"/api/tickets/{seeded_ticket}")
    assert resp.status_code == 200
    log = resp.json()["state_log"]
    assert len(log) >= 3
    timestamps = [sl["ts"] for sl in log]
    assert timestamps == sorted(timestamps), f"state_log not sorted by ts: {timestamps}"
    # 必含 intake→classified、classified→dispatched、dispatched→acknowledged
    pairs = [(sl["from_state"], sl["to_state"]) for sl in log]
    assert ("intake", "classified") in pairs
    assert ("classified", "dispatched") in pairs
    assert ("dispatched", "acknowledged") in pairs


def test_api_ticket_detail_404_when_missing(client):
    """不存在 ticket id → 404，detail 含 not-found 语义。"""

    resp = client.get("/api/tickets/999999")
    assert resp.status_code == 404
    detail = resp.json().get("detail") or ""
    assert "999999" in str(detail)


# ---------------------------------------------------------------------------
# 2. 看板首页 DOM 锚点
# ---------------------------------------------------------------------------


_DASHBOARD_HTML = (
    r'(?s).*'  # DOTALL
    r'工单详情.*'  # drawer 标题
    r'#detail-close.*'  # 关闭按钮
    r'detail-body.*'  # 内容容器
    r'<aside\s+id="ticket-detail".*'  # 抽屉 DOM
    r'class="ticket-detail[^"]*".*'  # 抽屉样式
)


def test_dashboard_html_has_drawer_anchor(client, seeded_ticket):
    """首页 HTML 含 ``#ticket-detail`` 抽屉 DOM 与关闭按钮。"""

    resp = client.get("/")
    assert resp.status_code == 200
    body = resp.text
    assert 'id="ticket-detail"' in body
    assert 'id="detail-close"' in body
    assert 'id="detail-body"' in body
    # 三泳道标签
    assert "待分派" in body and "进行中" in body and "待复核" in body
    # 静态资源引用
    assert "/static/app.css" in body and "/static/app.js" in body


def test_dashboard_html_refs_foldout_and_timeline_in_js(client, seeded_ticket):
    """app.js 内含折叠区 + 时间线渲染函数。"""

    resp = client.get("/")
    assert resp.status_code == 200
    # 静态文件路径
    css_path = "D:/RUNS/Agent-CFRS3/projects/round_009_20261014_225652/hospital-it-ops/itops/dashboard/static/app.js"
    with open(css_path, "r", encoding="utf-8") as f:
        js = f.read()
    # 折叠区：details/summary + data-detail="toolcalls"
    assert "details" in js
    assert "data-detail=\"toolcalls\"" in js
    # 时间线锚点
    assert "data-detail=\"state-log\"" in js
    # 按 tool_call_id 排序
    assert "tool_call_id" in js
    # 按 ts 排序
    assert "ts" in js


# ---------------------------------------------------------------------------
# 3. CSS 抽屉宽 320px
# ---------------------------------------------------------------------------


def test_dashboard_css_drawer_is_320px(client, seeded_ticket):
    """CSS 中 ``.ticket-detail`` 宽度锁为 320px。"""

    css_path = "D:/RUNS/Agent-CFRS3/projects/round_009_20261014_225652/hospital-it-ops/itops/dashboard/static/app.css"
    with open(css_path, "r", encoding="utf-8") as f:
        css = f.read()
    # 抽取 .ticket-detail {...} 块，校验 width
    import re
    m = re.search(r"\.ticket-detail\s*\{([^}]+)\}", css, flags=re.S)
    assert m is not None, "missing .ticket-detail block"
    block = m.group(1)
    # 必须含 width: 320px
    assert re.search(r"width\s*:\s*320px", block), f"drawer width not 320px: {block}"


def test_dashboard_css_has_foldout_styles(client, seeded_ticket):
    """CSS 中含 ``.toolcalls`` + ``details/summary`` 折叠区样式。"""

    css_path = "D:/RUNS/Agent-CFRS3/projects/round_009_20261014_225652/hospital-it-ops/itops/dashboard/static/app.css"
    with open(css_path, "r", encoding="utf-8") as f:
        css = f.read()
    assert ".toolcalls" in css
    assert ".toolcalls details" in css
    assert ".toolcalls summary" in css
    assert ".toolcall-step" in css
    assert ".toolcall-status" in css
    assert ".toolcall-body" in css
