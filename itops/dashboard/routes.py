"""P1 Web 看板路由：Jinja2 三泳道 + SSE + JSON API + 状态机推进端点.

三泳道定义（按需求文档）：：

    待分派 = classified                       （已被规则分类，等分派工程师）
    进行中 = dispatched + acknowledged         （已派出 / 已接单，处理中）
    待复核 = resolved                          （工程师标注已解决，等 QA 复核）

入站路径：
- ``GET  /``                          → 渲染 ``dashboard.html``（完整三泳道页面）
- ``GET  /sse``                       → SSE 流（``text/event-stream``）；订阅
  :data:`itops.common.sse.broadcaster`，把 broadcaster 的字节帧原样转发给客户端。
- ``GET  /api/tickets``               → JSON 列表，字段为 ``{待分派, 进行中, 待复核}`` 三键
- ``GET  /api/tickets/{ticket_id}``   → JSON 详情（raw_text 头 + tool_calls + state_log）
- ``POST /api/tickets/{ticket_id}/transition`` → 状态机推进 + SSE 广播

数据来源：:class:`itops.ticket.store.TicketRepository` 与 :class:`itops.common.db`
SQLite；SSE 通过 :class:`itops.common.sse.SseBroadcaster.publish` 广播。
所有写操作经 :class:`itops.common.state.StateGuard`，绝不直接写 ``Ticket.status``。
"""

from __future__ import annotations

import asyncio
import json
import logging
import os
import socket
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from fastapi import APIRouter, HTTPException, Request
from fastapi.responses import HTMLResponse, JSONResponse, StreamingResponse
from fastapi.templating import Jinja2Templates
from pydantic import BaseModel, Field
from sqlmodel import Session, select, func

from itops.common.db import StateLog, Ticket, ToolCall, get_engine, init_db
from itops.common.sse import SseBroadcaster, broadcaster, sse_format, sse_stream
from itops.ticket.machine import TICKET_TRANSITIONS, STATUS_LABELS, TicketStateMachine
from itops.ticket.store import TicketRepository
from email import message_from_bytes as _msg_from_bytes

# P2 通道故障归因（lazy import，避免路由层把通道模块静态绑死）
def _channel_repo():
    from itops.channel.store import ChannelRepository
    return ChannelRepository()


def _channel_classifier():
    from itops.channel.classifier import FailureClassifier
    return FailureClassifier()


def _channel_mailer():
    """Return ``(ChannelMailer class, IncidentDraft class)`` for testability.

    Returns the class (not an instance) so that call sites can choose whether
    to ``ChannelMailer(...)`` themselves or substitute a fake. The original
    pair-tuple shape is preserved for backward compatibility with code that
    does ``_, IncidentDraft = _channel_mailer()``.
    """
    from itops.channel.mailer import ChannelMailer, IncidentDraft
    return ChannelMailer, IncidentDraft

log = logging.getLogger("itops.dashboard.routes")

router = APIRouter(prefix="", tags=["dashboard"])

# 三泳道分组定义（SSOT — 任何代码想再分泳道都必须读这里）。
LANE_GROUPS: dict[str, list[str]] = {
    "待分派": ["classified"],
    "进行中": ["dispatched", "acknowledged"],
    "待复核": ["resolved"],
}

# 配色（与 templates/dashboard.html CSS 同源，CSS 也再写一次避免引用链）
LANE_COLORS: dict[str, str] = {
    "待分派": "#1f4e79",
    "进行中": "#2e7d32",
    "待复核": "#c62828",
}

# P2 通道 5 态机泳道（SSOT — 与 itops.channel.machine.STATUS_LABELS 同源，
# 在 routes 层再写一次避免跨子包静态依赖）。
CHANNEL_LANES: list[str] = ["healthy", "degraded", "failed", "resuming", "recovered"]
CHANNEL_LANE_LABELS: dict[str, str] = {
    "healthy": "在线",
    "degraded": "降级",
    "failed": "失败",
    "resuming": "自愈中",
    "recovered": "已恢复",
}
CHANNEL_LANE_COLORS: dict[str, str] = {
    "healthy": "#2e7d32",
    "degraded": "#f9a825",
    "failed": "#c62828",
    "resuming": "#1565c0",
    "recovered": "#00838f",
}


# ---------------------------------------------------------------------------
# 模板与静态文件位置
# ---------------------------------------------------------------------------

_DASHBOARD_DIR = Path(__file__).resolve().parent
_TEMPLATES_DIR = _DASHBOARD_DIR / "templates"
_templates = Jinja2Templates(directory=str(_TEMPLATES_DIR))


def _format_dt(value: datetime | None) -> str:
    """把 ``datetime`` 渲染成 ``YYYY-MM-DD HH:MM``（UTC）；None 渲染为 ``—``。"""

    if value is None:
        return "—"
    if value.tzinfo is None:
        value = value.replace(tzinfo=timezone.utc)
    return value.astimezone(timezone.utc).strftime("%Y-%m-%d %H:%M")


# 让模板里直接用 {{ ticket.updated_at_str }} 而不是写 filter
_templates.env.filters["local_dt"] = _format_dt


# ---------------------------------------------------------------------------
# 数据库读取
# ---------------------------------------------------------------------------


def _load_tickets_by_lane() -> dict[str, list[dict[str, Any]]]:
    """返回 ``{lane: [ticket_dict, ...]}``，按 updated_at 倒序。"""

    repo = TicketRepository(intake_dump_dir=os.environ.get("INTAKE_DUMP_DIR", "var/intake"))
    out: dict[str, list[dict[str, Any]]] = {lane: [] for lane in LANE_GROUPS}
    for lane, statuses in LANE_GROUPS.items():
        seen: list[Ticket] = []
        for status in statuses:
            seen.extend(repo.list_by_status(status, limit=200))
        seen.sort(key=lambda r: r.updated_at, reverse=True)
        out[lane] = [_ticket_to_dict(r) for r in seen]
    return out


def _parse_filter_params(qp) -> dict[str, Any]:
    """从 ``request.query_params`` 解析出 ``TicketRepository.query`` 用的 filters。

    支持的 query 参数（均可省略；CSV 表示多选）：

    - ``vendor``：单个责任方，str。
    - ``module``：单个模块，str。
    - ``priority``：CSV → list[str]（P0/P1/P2/P3）。
    - ``status``：CSV → list[str]（intake/classified/dispatched/acknowledged/resolved/archived）。
    - ``date_from`` / ``date_to``：ISO 日期（YYYY-MM-DD）或 ISO datetime；按
      ``updated_at`` 闭区间过滤。

    返回 dict；不识别的键被忽略。
    """

    def _csv(name: str) -> list[str]:
        raw = qp.get(name)
        if not raw:
            return []
        return [v.strip() for v in raw.split(",") if v.strip()]

    def _date(name: str):
        raw = qp.get(name)
        if not raw:
            return None
        s = raw.strip()
        # 接受 YYYY-MM-DD 与 YYYY-MM-DDTHH:MM:SS
        try:
            if len(s) == 10 and s[4] == "-" and s[7] == "-":
                return datetime.fromisoformat(s + "T00:00:00+00:00")
            return datetime.fromisoformat(s.replace("Z", "+00:00"))
        except ValueError:
            return None

    filters: dict[str, Any] = {}
    vendor = qp.get("vendor")
    if vendor:
        filters["vendor"] = vendor
    module = qp.get("module")
    if module:
        filters["module"] = module
    prio = _csv("priority")
    if prio:
        filters["priority"] = prio
    status = _csv("status")
    if status:
        filters["status"] = status
    df = _date("date_from")
    if df is not None:
        filters["date_from"] = df
    dt_to = _date("date_to")
    if dt_to is not None:
        filters["date_to"] = dt_to
    return filters


def _load_tickets_by_filters(
    filters: dict[str, Any] | None,
) -> dict[str, list[dict[str, Any]]]:
    """按 ``filters`` 拉工单，再按 LANE_GROUPS 分桶。

    与 :func:`_load_tickets_by_lane` 的区别：本函数支持任意组合筛选
    （vendor / module / priority / status / date_*），但单 ticket 只放进一个
    泳道（按其当前 status 落桶；不在 LANE_GROUPS 内的 status 工单被丢弃，
    典型如 ``intake`` 还在预处理中、``archived`` 已归档）。
    """

    repo = TicketRepository(intake_dump_dir=os.environ.get("INTAKE_DUMP_DIR", "var/intake"))
    rows = repo.query(filters or {}, limit=400)
    out: dict[str, list[dict[str, Any]]] = {lane: [] for lane in LANE_GROUPS}
    status_to_lane: dict[str, str] = {}
    for lane, statuses in LANE_GROUPS.items():
        for s in statuses:
            status_to_lane[s] = lane
    for r in rows:
        lane = status_to_lane.get(r.status)
        if lane is None:
            continue
        out[lane].append(_ticket_to_dict(r))
    return out


def _ticket_to_dict(row: Ticket) -> dict[str, Any]:
    """把 ORM Ticket 转成模板 / JSON 都吃的 dict。"""

    return {
        "id": row.id,
        "intake_uuid": row.intake_uuid,
        "source": row.source,
        "vendor": row.vendor or "—",
        "module": row.module or "—",
        "priority": row.priority or "P3",
        "status": row.status,
        "status_label": STATUS_LABELS.get(row.status, row.status),
        "raw_excerpt": (row.raw_text or "")[:200],
        "updated_at": row.updated_at.isoformat() if row.updated_at else "",
        "updated_at_str": _format_dt(row.updated_at),
        "created_at_str": _format_dt(row.created_at),
        "message_id": row.message_id or "",
    }


def _load_ticket_detail(ticket_id: int) -> dict[str, Any] | None:
    """返回 ticket + tool_calls + state_log；用于详情面板。"""

    eng = get_engine()
    with Session(eng) as session:
        row = session.get(Ticket, ticket_id)
        if row is None:
            return None
        ticket = _ticket_to_dict(row)
        ticket["raw_text"] = row.raw_text

        tool_rows = session.exec(
            select(ToolCall)
            .where(ToolCall.ticket_id == ticket_id)
            .order_by(ToolCall.tool_call_id.asc(), ToolCall.ts.asc())
        ).all()
        ticket["tool_calls"] = [
            {
                "id": tc.id,
                "tool_call_id": tc.tool_call_id,
                "name": tc.name,
                "args": tc.args,
                "content": tc.content,
                "latency_ms": tc.latency_ms,
                "status": tc.status,
                "ts": _format_dt(tc.ts),
            }
            for tc in tool_rows
        ]

        log_rows = session.exec(
            select(StateLog)
            .where(StateLog.entity_type == "ticket", StateLog.entity_id == ticket_id)
            .order_by(StateLog.ts.asc())
        ).all()
        ticket["state_log"] = [
            {
                "id": sl.id,
                "from_state": sl.from_state,
                "to_state": sl.to_state,
                "actor": sl.actor,
                "reason": sl.reason,
                "ts": _format_dt(sl.ts),
            }
            for sl in log_rows
        ]
    return ticket


# ---------------------------------------------------------------------------
# P2 通道 5 态加载 + 故障归因草稿
# ---------------------------------------------------------------------------


def _load_channel_lane_summary() -> dict[str, list[dict[str, Any]]]:
    """返回 ``{state: [channel_dict, ...]}``。"""

    repo = _channel_repo()
    out: dict[str, list[dict[str, Any]]] = {s: [] for s in CHANNEL_LANES}
    for state in CHANNEL_LANES:
        rows = repo.list_by_status(state)
        for r in rows:
            out[state].append(
                {
                    "id": r.id,
                    "channel_id": r.channel_id,
                    "vendor": r.vendor or "—",
                    "status": r.status,
                    "status_label": CHANNEL_LANE_LABELS.get(r.status, r.status),
                    "last_success_ts": _format_dt(r.last_success_ts),
                    "last_ack_message_id": r.last_ack_message_id or "—",
                    "consecutive_failures": int(r.consecutive_failures or 0),
                    "updated_at": _format_dt(r.updated_at),
                }
            )
    return out


def _load_incident_detail(channel_id: str) -> dict[str, Any] | None:
    """返回单通道事件详情：通道元信息 + state_log 时间线 + 当前 draft 路径。

    与 :func:`_load_ticket_detail` 同源：拉取 channels 行 + state_log（按
    ``entity_type='channel'`` 过滤），并探测 ``var/draft/`` 中最近一份
    ``incident_<channel>_<ts>.eml`` 草稿（**不**重新生成；只是把已存在
    的路径带回前端，避免点击抽屉就触达文件系统写入）。

    返回 ``None`` 当 channel 不存在。
    """

    from itops.common.db import Channel as ChannelRow

    repo = _channel_repo()
    row = repo.get_by_channel_id(channel_id)
    if row is None:
        return None

    eng = get_engine()
    with Session(eng) as session:
        ch = session.get(ChannelRow, row.id)
        channel = {
            "id": ch.id,
            "channel_id": ch.channel_id,
            "vendor": ch.vendor or "—",
            "status": ch.status,
            "status_label": CHANNEL_LANE_LABELS.get(ch.status, ch.status),
            "consecutive_failures": int(ch.consecutive_failures or 0),
            "last_success_ts": _format_dt(ch.last_success_ts),
            "last_ack_message_id": ch.last_ack_message_id or "—",
            "updated_at": _format_dt(ch.updated_at),
        }
        log_rows = session.exec(
            select(StateLog)
            .where(StateLog.entity_type == "channel", StateLog.entity_id == int(ch.id or 0))
            .order_by(StateLog.ts.asc())
        ).all()
        timeline = [
            {
                "id": sl.id,
                "from_state": sl.from_state,
                "to_state": sl.to_state,
                "actor": sl.actor,
                "reason": sl.reason,
                "ts": _format_dt(sl.ts),
            }
            for sl in log_rows
        ]

    # 探测最近一份 .eml 草稿路径（仅返回字符串；不读、不解析）
    draft_dir = Path(os.environ.get("CHANNEL_DRAFT_DIR", "var/draft"))
    draft_path: str | None = None
    if draft_dir.exists():
        safe = _safe_filename(channel_id)
        candidates = sorted(
            draft_dir.glob(f"incident_{safe}_*.eml"),
            key=lambda p: p.stat().st_mtime,
            reverse=True,
        )
        if candidates:
            draft_path = str(candidates[0])

    return {
        "channel": channel,
        "timeline": timeline,
        "draft_path": draft_path,
    }


def _safe_filename(name: str) -> str:
    """与 :mod:`itops.channel.mailer` 同名同语义的内部 helper。"""

    out: list[str] = []
    for ch in name:
        if ch.isalnum() or ch in ("-", "_", "."):
            out.append(ch)
        else:
            out.append("-")
    return "".join(out) or "channel"


def _build_incident_draft(channel_id: int | str) -> "object":
    """从 channels 表 + 最近 classifier 调取构建 ``IncidentDraft``。

    若 ``consecutive_failures`` 等字段缺失，退化为「未提供」。
    """

    repo = _channel_repo()
    row = repo.get_by_id(int(channel_id)) if isinstance(channel_id, int) else repo.get_by_channel_id(str(channel_id))
    if row is None:
        return None

    # 拉最近一次分类结果
    cls_calls = repo.list_classifier_calls(row.channel_id, limit=1)
    failure_class = ""
    failure_reason = ""
    if cls_calls:
        latest = cls_calls[0]
        failure_class = (latest.rationale or "").split("|")[0].strip()[:64]
        try:
            import json as _json
            payload = _json.loads(latest.response or "{}")
        except Exception:  # noqa: BLE001
            payload = {}
        if isinstance(payload, dict):
            failure_class = failure_class or str(payload.get("class") or payload.get("failure_class") or "")
            failure_reason = (
                failure_reason
                or str(payload.get("reason") or payload.get("summary") or "")
            )[:512]
    if not failure_class:
        failure_class = "unknown"

    suggested = "联系厂商" if failure_class in ("ae", "connection") else "等待 ACK"

    _, IncidentDraft = _channel_mailer()
    return IncidentDraft(
        channel_id=row.channel_id,
        channel_pk=int(row.id or 0),
        current_state=row.status or "failed",
        consecutive_failures=int(row.consecutive_failures or 0),
        last_success_ts=_format_dt(row.last_success_ts),
        last_ack_message_id=row.last_ack_message_id or "",
        failure_class=failure_class,
        failure_reason=failure_reason,
        suggested_action=suggested,
        vendor=row.vendor or "",
    )





async def publish_ticket_event(
    broadcaster,
    event: str,
    entity_id: int | str,
    payload: dict[str, Any],
) -> bool:
    """统一入口：调用 ``SseBroadcaster.publish`` 正确三参形式。"""

    if broadcaster is None:
        return False
    if not hasattr(broadcaster, "publish"):
        return False
    try:
        # broadcaster.publish is async; 在已运行的 loop 内直接 await
        result = broadcaster.publish(event, str(entity_id), payload)
        if asyncio.iscoroutine(result):
            return await result
        return bool(result)
    except Exception:  # noqa: BLE001
        log.debug("sse publish failed", exc_info=True)
        return False


# ---------------------------------------------------------------------------
# Routes — 页面
# ---------------------------------------------------------------------------


@router.get("/", response_class=HTMLResponse)
def dashboard_index(request: Request) -> HTMLResponse:
    """渲染三泳道看板首页（首次加载含全部 ticket 摘要）。

    支持 query 参数组合筛选（见 :func:`_parse_filter_params`）：
    ``?vendor=X&priority=P1,P2&status=classified&module=his&date_from=2026-10-01&date_to=2026-10-15``。

    当任意筛选条件给出时，走 :func:`_load_tickets_by_filters`；否则走
    全量 :func:`_load_tickets_by_lane`（保持首页秒开的旧行为）。
    """

    init_db()
    filters = _parse_filter_params(request.query_params)
    has_filter = bool(filters)
    if has_filter:
        lanes = _load_tickets_by_filters(filters)
    else:
        lanes = _load_tickets_by_lane()
    counts = {lane: len(items) for lane, items in lanes.items()}
    # 顶部计数：待分派 / 进行中 / 待复核 + 全部非终态
    total_active = sum(
        len(items) for lane, items in lanes.items()
    )
    # P2 通道 5 态摘要（不受工单筛选影响 — 通道独立）
    channel_lanes = _load_channel_lane_summary()
    channel_counts = {state: len(items) for state, items in channel_lanes.items()}

    # 模块聚合（仅在筛选或全量都给出，便于顶部右侧"按模块聚合"视图渲染）
    repo = TicketRepository(intake_dump_dir=os.environ.get("INTAKE_DUMP_DIR", "var/intake"))
    module_aggregate = repo.count_by_module(filters or {}, limit=12)
    module_aggregate_total = sum(m["count"] for m in module_aggregate)
    # 供下拉选项（去重后排序）
    vendor_options = repo.list_distinct_vendors()
    module_options = repo.list_distinct_modules()

    return _templates.TemplateResponse(
        request,
        "dashboard.html",
        {
            "lanes": lanes,
            "counts": counts,
            "total_active": total_active,
            "lane_colors": LANE_COLORS,
            "lane_groups": LANE_GROUPS,
            "status_labels": STATUS_LABELS,
            "transitions": TICKET_TRANSITIONS,
            "channel_lanes": channel_lanes,
            "channel_lane_labels": CHANNEL_LANE_LABELS,
            "channel_lane_colors": CHANNEL_LANE_COLORS,
            "channel_lane_order": CHANNEL_LANES,
            "channel_counts": channel_counts,
            "filters": filters,
            "has_filter": has_filter,
            "module_aggregate": module_aggregate,
            "module_aggregate_total": module_aggregate_total,
            "vendor_options": vendor_options,
            "module_options": module_options,
        },
    )


# ---------------------------------------------------------------------------
# Routes — SSE
# ---------------------------------------------------------------------------


@router.get("/sse")
async def sse_endpoint(request: Request):
    """SSE 流：订阅 broadcaster，把字节帧原样转发给客户端。

    客户端通过 ``EventSource('/sse')`` 连接，连接断开时清理订阅。
    15 秒空闲发送 ``: keepalive`` SSE 注释帧（避免反向代理 60s 超时）。

    测试可通过 ``?keepalive=0.1`` 缩短空闲超时，以便立即收到一帧。

    续接支持：``?last_event_id=<int>`` 让客户端在 EventSource 重连时把
    最后一次收到的 ``event_id`` 回带，路由从 :data:`SseBroadcaster.replay_since`
    拉取漏掉的事件并直接 yield 给客户端；之后才进入 live 流。这样即使
    30 秒去重窗口吞掉中间帧，断线重连仍可拉回关键事件。
    """

    broadcaster = getattr(request.app.state, "broadcaster", None)
    keepalive_s = 15.0
    try:
        kv = request.query_params.get("keepalive")
        if kv is not None:
            keepalive_s = max(0.05, min(60.0, float(kv)))
    except (TypeError, ValueError):
        keepalive_s = 15.0

    # Replay support: ?last_event_id=<int> 续接断线期间漏掉的事件
    last_event_id: int | None = None
    try:
        kv = request.query_params.get("last_event_id")
        if kv is not None and kv.strip():
            last_event_id = int(kv)
    except (TypeError, ValueError):
        last_event_id = None

    if broadcaster is None:
        # 退化：仅发送 keepalive，保证前端 EventSource 不报错
        async def _noop():
            while True:
                if await request.is_disconnected():
                    return
                yield b": no-broadcaster\n\n"
                await asyncio.sleep(keepalive_s)

        return StreamingResponse(_noop(), media_type="text/event-stream")

    # 在 subscribe 之前先把 replay 帧准备好；这样 subscribe 之后 live 流
    # 也能被新事件自然推进，不会被 replay 旧帧挤掉
    replay_frames: list[bytes] = []
    if last_event_id is not None:
        try:
            for _event_name, _event_id, frame in broadcaster.replay_since(last_event_id):
                replay_frames.append(frame)
        except Exception:  # pragma: no cover - replay 失败不影响主路径
            replay_frames = []

    queue = broadcaster.subscribe()

    async def _stream():
        try:
            # 1) 先把漏掉的事件吐回给客户端
            for frame in replay_frames:
                if await request.is_disconnected():
                    return
                yield frame
            # 2) 之后进入 live 流（sse_stream 自动处理 entity_id→frame 解析）
            # live 流无新事件时由 keepalive 兜底
            while True:
                if await request.is_disconnected():
                    return
                # 这里必须直接拿 entity_id 然后查 cache，因为 queue 现在
                # 装载的是 entity_id 而不是 frame。
                try:
                    # 短暂等待实体信号；超时则发 keepalive
                    entity_id = await asyncio.wait_for(queue.get(), timeout=keepalive_s)
                except asyncio.TimeoutError:
                    yield b": keepalive\n\n"
                    continue
                # 拿到 entity_id，去 broadcaster 拿最新 frame
                broadcaster.consume_pending(queue, entity_id)
                frame = broadcaster.cached_frame_for(entity_id)
                if frame is not None:
                    yield frame
        finally:
            broadcaster.unsubscribe(queue)

    return StreamingResponse(_stream(), media_type="text/event-stream")


# ---------------------------------------------------------------------------
# Routes — JSON API
# ---------------------------------------------------------------------------


@router.get("/api/tickets")
def api_tickets() -> JSONResponse:
    """返回三泳道分组 JSON（供外部脚本 / 测试使用）。"""

    init_db()
    return JSONResponse(_load_tickets_by_lane())


@router.get("/api/tickets/{ticket_id}")
def api_ticket_detail(ticket_id: int) -> JSONResponse:
    """单 ticket 详情：raw_text 头 + tool_calls + state_log 时间线。"""

    init_db()
    detail = _load_ticket_detail(ticket_id)
    if detail is None:
        raise HTTPException(status_code=404, detail=f"ticket#{ticket_id} not found")
    return JSONResponse(detail)


# ---------------------------------------------------------------------------
# Routes — 状态机推进
# ---------------------------------------------------------------------------


class TransitionRequest(BaseModel):
    to_state: str = Field(..., description="目标状态（必须符合 TICKET_TRANSITIONS 白名单）")
    actor: str = Field(default="operator-dashboard", max_length=64)
    reason: str = Field(default="", max_length=500)


@router.post("/api/tickets/{ticket_id}/transition")
def api_ticket_transition(
    ticket_id: int, body: TransitionRequest, request: Request
) -> JSONResponse:
    """对单个 ticket 执行状态机推进；成功后 SSE 广播 ``ticket.transitioned``。"""

    init_db()
    eng = get_engine()
    with Session(eng) as session:
        row = session.get(Ticket, ticket_id)
        if row is None:
            raise HTTPException(status_code=404, detail=f"ticket#{ticket_id} not found")
        from_state = row.status
        if not TicketStateMachine().can_transition(from_state, body.to_state):
            allowed = TICKET_TRANSITIONS.get(from_state, [])
            raise HTTPException(
                status_code=409,
                detail={
                    "error": "illegal_transition",
                    "from": from_state,
                    "to": body.to_state,
                    "allowed": allowed,
                },
            )

    # 真正的迁移（apply_transition 内部走 StateGuard）
    try:
        TicketStateMachine().apply(
            ticket_id, from_state, body.to_state,
            actor=body.actor, reason=body.reason,
        )
    except Exception as exc:  # noqa: BLE001
        raise HTTPException(status_code=400, detail=str(exc)) from exc

    # 广播
    broadcaster = getattr(request.app.state, "broadcaster", None)
    payload = {
        "ticket_id": ticket_id,
        "from": from_state,
        "to": body.to_state,
        "actor": body.actor,
        "reason": body.reason,
    }
    # Event loop 内的 publish：在同步路由里 schedule
    try:
        loop = asyncio.get_event_loop()
        if loop.is_running():
            asyncio.ensure_future(
                publish_ticket_event(broadcaster, "ticket.transitioned", ticket_id, payload)
            )
        else:
            loop.run_until_complete(
                publish_ticket_event(broadcaster, "ticket.transitioned", ticket_id, payload)
            )
    except RuntimeError:
        # 没有 running loop（TestClient 等）：直接走同步 publish_ticket_event 兜底
        try:
            asyncio.run(
                publish_ticket_event(broadcaster, "ticket.transitioned", ticket_id, payload)
            )
        except Exception:  # noqa: BLE001
            log.debug("sse broadcast fallback failed", exc_info=True)

    # 重读一遍返回最新行
    detail = _load_ticket_detail(ticket_id) or {}
    return JSONResponse({"ok": True, "ticket": detail})


# ---------------------------------------------------------------------------
# Routes — 健康探测
# ---------------------------------------------------------------------------


@router.get("/api/lane_summary")
def api_lane_summary() -> JSONResponse:
    """返回每个泳道当前计数（轻量探测）。"""

    init_db()
    lanes = _load_tickets_by_lane()
    return JSONResponse(
        {
            "lanes": {lane: len(items) for lane, items in lanes.items()},
            "total_active": sum(len(items) for items in lanes.values()),
            "ts": datetime.now(timezone.utc).isoformat(),
        }
    )


@router.get("/api/aggregate/by_module")
def api_aggregate_by_module(request: Request) -> JSONResponse:
    """按 module 分组聚合工单数（支持与首页相同的 query 组合筛选）。

    返回::

        {
          "modules": [{"module": "his-vendor-a", "count": 5}, ...],
          "total": 23,
          "filters": {...},  // 回显，便于前端校验
          "ts": "2026-10-15T..."
        }

    适用于"信息科主任巡检"场景：只看哪个模块堆得最多，不关心单条工单。
    与 HTML5 ``<progress>`` 一起用，无需引入图表库。
    """

    init_db()
    filters = _parse_filter_params(request.query_params)
    repo = TicketRepository(intake_dump_dir=os.environ.get("INTAKE_DUMP_DIR", "var/intake"))
    rows = repo.count_by_module(filters, limit=20)
    total = sum(r["count"] for r in rows)
    return JSONResponse(
        {
            "modules": rows,
            "total": total,
            "filters": filters,
            "ts": datetime.now(timezone.utc).isoformat(),
        }
    )


# ---------------------------------------------------------------------------
# Routes — P2 通道 5 态泳道 + 故障草稿邮件
# ---------------------------------------------------------------------------


@router.get("/api/channel_summary")
def api_channel_summary() -> JSONResponse:
    """返回 P2 通道 5 态泳道当前计数与原始列表（前端 SSE 失败时兜底轮询）。"""

    init_db()
    lanes = _load_channel_lane_summary()
    return JSONResponse(
        {
            "lanes": {state: len(items) for state, items in lanes.items()},
            "total": sum(len(items) for items in lanes.values()),
            "labels": CHANNEL_LANE_LABELS,
            "ts": datetime.now(timezone.utc).isoformat(),
        }
    )


@router.get("/api/incidents/{channel_id}/draft")
def api_incident_draft(channel_id: str) -> JSONResponse:
    """为单条通道生成 ``IncidentDraft`` 并落 ``.eml`` 草稿，**不**触达网络。

    返回::

        {
          "channel_id": "pacs-his",
          "current_state": "failed",
          "subject": "[通道故障归因草稿] pacs-his failed (ae)",
          "body": "# 通道故障归因草稿 ...",
          "draft_path": "var/draft/incident_pacs-his_20261015T....eml",
          "draft_size": 1024,
          "ts": "2026-10-15T..."
        }
    """

    init_db()
    draft = _build_incident_draft(channel_id)
    if draft is None:
        raise HTTPException(status_code=404, detail=f"channel#{channel_id} not found")

    ChannelMailer, _ = _channel_mailer()
    mailer = ChannelMailer()
    res = mailer.send_draft(channel_id, draft)  # confirm=False
    if res.status != "draft":
        # 理论不会发生；defensive
        raise HTTPException(status_code=500, detail="mailer returned non-draft for confirm=False")
    return JSONResponse(
        {
            "channel_id": channel_id,
            "current_state": draft.current_state,
            "subject": draft.render_subject(),
            "body": draft.render_body(),
            "draft_path": str(res.path),
            "draft_size": res.size_bytes,
            "ts": datetime.now(timezone.utc).isoformat(),
        }
    )


class IncidentConfirmBody(BaseModel):
    draft_path: str = Field(..., description="上一步 /api/incidents/{id}/draft 返回的 draft_path")
    actor: str = Field(default="operator-dashboard", max_length=64)


@router.post("/api/incidents/{channel_id}/confirm")
def api_incident_confirm(
    channel_id: str, body: IncidentConfirmBody, request: Request
) -> JSONResponse:
    """人工确认门控：复用已有 ``.eml`` 草稿正文并调 SMTP 发送。

    仅在 ``SMTP_HOST`` / ``SMTP_TO`` 配齐时返回 ``sent``；否则抛
    :class:`ChannelMailerConfigError` 的 409。SSE 广播 ``incident.sent``。
    """

    init_db()
    draft = _build_incident_draft(channel_id)
    if draft is None:
        raise HTTPException(status_code=404, detail=f"channel#{channel_id} not found")
    ChannelMailer, _ = _channel_mailer()
    mailer = ChannelMailer()
    try:
        res = mailer.send_draft(
            channel_id, draft, draft_path=body.draft_path, confirm=True
        )
    except Exception as exc:  # noqa: BLE001
        # 凭据缺失、文件未找到、SMTP 异常等统一打回 4xx/5xx
        from itops.channel.mailer import (
            ChannelMailerConfigError,
            ChannelMailerSendError,
        )

        if isinstance(exc, ChannelMailerConfigError):
            raise HTTPException(status_code=409, detail=str(exc)) from exc
        if isinstance(exc, ChannelMailerSendError):
            raise HTTPException(status_code=502, detail=str(exc)) from exc
        raise HTTPException(status_code=500, detail=str(exc)) from exc

    # 广播
    broadcaster = getattr(request.app.state, "broadcaster", None)
    payload = {
        "channel_id": channel_id,
        "subject": draft.render_subject(),
        "recipient": res.recipient,
        "sent_at": res.sent_at,
        "actor": body.actor,
    }
    try:
        loop = asyncio.get_event_loop()
        if loop.is_running():
            asyncio.ensure_future(
                publish_ticket_event(broadcaster, "incident.sent", channel_id, payload)
            )
        else:
            loop.run_until_complete(
                publish_ticket_event(broadcaster, "incident.sent", channel_id, payload)
            )
    except RuntimeError:
        try:
            asyncio.run(
                publish_ticket_event(broadcaster, "incident.sent", channel_id, payload)
            )
        except Exception:  # noqa: BLE001
            log.debug("sse broadcast fallback failed", exc_info=True)

    return JSONResponse(
        {
            "ok": True,
            "status": res.status,
            "channel": res.channel,
            "recipient": res.recipient,
            "path": str(res.path),
            "sent_at": res.sent_at,
        }
    )


# ---------------------------------------------------------------------------
# Routes — P2 故障事件抽屉（时间线 + 草稿邮件预览 iframe）
# ---------------------------------------------------------------------------


@router.get("/api/incidents/{channel_id}/detail")
def api_incident_detail(channel_id: str) -> JSONResponse:
    """抽屉用：通道元信息 + state_log 时间线 + 最近一份草稿路径。

    详情面板点开时拉一次；抽屉 iframe 单独再拉 ``/draft-preview`` 渲染邮件
    头。本端点**不**重新生成草稿，避免抽屉点开就有写盘副作用。
    """

    init_db()
    detail = _load_incident_detail(channel_id)
    if detail is None:
        raise HTTPException(status_code=404, detail=f"channel#{channel_id} not found")
    return JSONResponse(detail)


@router.get("/draft-preview", response_class=HTMLResponse)
def draft_preview(path: str) -> HTMLResponse:
    """渲染 ``var/draft/incident_*.eml`` 邮件头 + 正文，**沙箱样式**输出。

    沙箱安全约束（与渲染层无关，路由层就拦截）：

    * ``path`` 必须落在 ``CHANNEL_DRAFT_DIR`` 目录内（解析为绝对路径后
      :meth:`Path.is_relative_to` 校验），防止 ``?path=../../etc/passwd`` 逃逸。
    * ``path`` 必须以 ``.eml`` 结尾。
    * ``.eml`` 内容**只**显示头（``Subject/From/To/X-*``）+ 纯文本正文；
      HTML 邮件会被剥成 ``&lt;…&gt;`` 防止 XSS（即便 ``.eml`` 内嵌了
      ``<script>``，也会被显示成纯文本）。
    * 不返回 ``X-Draft: false`` 标记的"已发出"邮件正文以外的元信息（避免
      把 SMTP 凭据位 leak 到前端 iframe）。
    """

    if not path or not path.endswith(".eml"):
        raise HTTPException(status_code=400, detail="path must end with .eml")
    base_dir = Path(os.environ.get("CHANNEL_DRAFT_DIR", "var/draft")).resolve()
    target = Path(path).resolve()
    try:
        target.relative_to(base_dir)
    except ValueError as exc:
        raise HTTPException(
            status_code=400, detail=f"path escapes draft_dir: {path}"
        ) from exc
    if not target.exists():
        raise HTTPException(status_code=404, detail=f"draft not found: {path}")
    raw = target.read_bytes()
    try:
        msg = _msg_from_bytes(raw)
    except Exception as exc:  # noqa: BLE001
        raise HTTPException(status_code=500, detail=f"eml parse failed: {exc}") from exc

    headers = []
    for k in (
        "Subject",
        "From",
        "To",
        "X-Channel-Id",
        "X-Draft",
        "X-Channel-State",
        "X-Failure-Class",
    ):
        v = msg.get(k)
        if v is not None:
            headers.append((k, str(v)))

    # 解析正文：只取 text/plain，剥 HTML（防御性，避免脚本注入）
    payload = msg.get_payload(decode=True) or b""
    charset = msg.get_content_charset() or "utf-8"
    try:
        body_text = payload.decode(charset, errors="replace")
    except (LookupError, UnicodeDecodeError):
        body_text = payload.decode("utf-8", errors="replace")
    if msg.get_content_type() == "text/html":
        # 极简剥标签：保留可见文本；不要引入 bleach 等依赖
        import re as _re

        body_text = _re.sub(r"<[^>]+>", "", body_text)
    # 二次转义，避免在 HTMLResponse 里被解释
    import html as _html

    body_escaped = _html.escape(body_text)
    headers_rows = "".join(
        f"<tr><th>{_html.escape(k)}</th><td>{_html.escape(v)}</td></tr>"
        for k, v in headers
    )
    x_draft = msg.get("X-Draft") or "?"
    # draft=true 时 confirm 按钮置灰；draft=false 时 enabled
    confirm_disabled_attr = "disabled" if x_draft.strip().lower() != "true" else ""
    # X-Draft: true 时尚未真正发出，confirm 按钮置灰是反直觉的——这里按
    # 「draft=true 草稿可继续点确认发出」处理；草稿已被 consumed 后
    # （X-Draft: false）按钮置灰。
    # 上面的 if 反了，重写：draft=true（可继续确认）→ enabled；
    # draft=false（已发出）→ disabled。
    confirm_disabled_attr = "disabled" if x_draft.strip().lower() == "true" else ""

    html = (
        "<!doctype html><html><head><meta charset='utf-8'>"
        "<style>"
        "body{font-family:-apple-system,Segoe UI,Roboto,sans-serif;"
        "margin:0;padding:12px 16px;color:#222;background:#fafbfc;}"
        "h1{font-size:14px;margin:0 0 8px 0;color:#1f4e79;}"
        "table.headers{border-collapse:collapse;width:100%;margin-bottom:12px;}"
        "table.headers th{text-align:left;background:#eef3f8;color:#345;"
        "padding:4px 8px;font-size:12px;width:110px;border-bottom:1px solid #dfe6ef;}"
        "table.headers td{padding:4px 8px;font-size:12px;"
        "font-family:ui-monospace,Consolas,monospace;"
        "border-bottom:1px solid #eef0f3;}"
        "pre.body{margin:0;padding:8px 10px;background:#fff;border:1px solid #e0e3e8;"
        "border-radius:4px;font-family:ui-monospace,Consolas,monospace;"
        "font-size:12px;line-height:1.55;white-space:pre-wrap;color:#1c1c1c;}"
        ".sandbox-banner{font-size:11px;color:#666;margin-bottom:8px;}"
        "</style></head><body>"
        "<div class='sandbox-banner'>沙箱预览（不会触发任何外发）</div>"
        f"<h1>邮件草稿预览 · {_html.escape(target.name)}</h1>"
        f"<table class='headers'>{headers_rows}</table>"
        f"<pre class='body'>{body_escaped}</pre>"
        # 暴露给父页面读 X-Draft 状态
        f"<div id='x-draft' data-value='{_html.escape(x_draft)}'"
        f" data-confirm-disabled='{confirm_disabled_attr or ''}'></div>"
        "</body></html>"
    )
    return HTMLResponse(html)


__all__ = [
    "router",
    "LANE_GROUPS",
    "LANE_COLORS",
    "publish_ticket_event",
    "check_health",
    "check_ready",
    "probe_tcp_connect",
    "probe_model_gateway",
]


# ---------------------------------------------------------------------------
# Routes — 服务可观测性（健康检查 + 心跳）
# ---------------------------------------------------------------------------


def _now_iso() -> str:
    return datetime.now(timezone.utc).isoformat()


def _json_health(payload: dict[str, Any], *, ok: bool) -> JSONResponse:
    """封装健康探测 JSON 响应：200 表示存活/就绪，503 表示异常。"""
    return JSONResponse(
        payload,
        status_code=200 if ok else 503,
    )


def _check_db_path() -> tuple[bool, dict[str, Any]]:
    """DB_PATH 是否存在 + 是否能 SELECT 1 + tickets 表 max(id) 不为负。"""
    db_path = os.environ.get("DB_PATH", "")
    if not db_path:
        return False, {"db_path": "missing", "select1": "skipped", "last_uid": None}
    p = Path(db_path)
    if not p.exists():
        return False, {"db_path": "missing", "select1": "skipped", "last_uid": None}
    try:
        eng = get_engine()
        with eng.connect() as conn:
            conn.exec_driver_sql("SELECT 1")
        # 取 tickets.max(id) 作为 last_uid，负数视为异常
        with Session(eng) as session:
            last_uid_row = session.exec(select(func.max(Ticket.id))).one()
        last_uid = int(last_uid_row) if last_uid_row is not None else 0
        if last_uid < 0:
            return False, {"db_path": "ok", "select1": "ok", "last_uid": last_uid}
        return True, {"db_path": "ok", "select1": "ok", "last_uid": last_uid}
    except Exception as exc:  # noqa: BLE001
        return False, {
            "db_path": "ok",
            "select1": f"error: {type(exc).__name__}",
            "last_uid": None,
        }


def probe_tcp_connect(host: str, port: int, timeout: float = 2.0) -> tuple[bool, str]:
    """TCP 探活：返回 (ok, info)。"""
    if not host or not port:
        return False, "missing_host_or_port"
    try:
        with socket.create_connection((host, int(port)), timeout=timeout):
            return True, f"{host}:{port}"
    except Exception as exc:  # noqa: BLE001
        return False, f"{type(exc).__name__}: {exc}"


def probe_model_gateway(base_url: str, timeout: float = 2.0) -> tuple[bool, str]:
    """MODEL_BASE_URL 探活：GET base_url（OpenAI-compatible 通常支持 /models）。"""
    if not base_url:
        return False, "missing_base_url"
    try:
        import httpx  # local import 避免路由层静态绑死
        target = base_url.rstrip("/")
        # OpenAI-compatible 通常 /v1/models；若 base_url 已含 /v1，依次尝试
        candidates = [target + "/models", target]
        last_err: str = ""
        with httpx.Client(timeout=timeout) as c:
            for url in candidates:
                try:
                    r = c.get(url)
                    if 200 <= r.status_code < 500:
                        return True, f"{url} → {r.status_code}"
                    last_err = f"{url} → {r.status_code}"
                except Exception as exc:  # noqa: BLE001
                    last_err = f"{url} → {type(exc).__name__}: {exc}"
        return False, last_err or "no_candidate"
    except Exception as exc:  # noqa: BLE001
        return False, f"client_error: {type(exc).__name__}: {exc}"


def check_health() -> tuple[bool, dict[str, Any]]:
    """liveness：DB_PATH 存在 + SQLite 可 SELECT 1 + last_uid 不为负。"""
    ok, db_info = _check_db_path()
    return ok, {
        "status": "ok" if ok else "down",
        "ts": _now_iso(),
        "checks": {
            "db_path": db_info["db_path"],
            "sqlite": db_info["select1"],
            "last_uid": db_info["last_uid"],
        },
    }


def check_ready() -> tuple[bool, dict[str, Any]]:
    """readiness：MODEL_BASE_URL + IMAP + SMTP 全部可达。"""
    model_base = os.environ.get("MODEL_BASE_URL", "")
    imap_host = os.environ.get("IMAP_HOST", "")
    imap_port = int(os.environ.get("IMAP_PORT") or 993)
    smtp_host = os.environ.get("SMTP_HOST", "")
    smtp_port = int(os.environ.get("SMTP_PORT") or 465)

    model_ok, model_info = probe_model_gateway(model_base)
    imap_ok, imap_info = probe_tcp_connect(imap_host, imap_port)
    smtp_ok, smtp_info = probe_tcp_connect(smtp_host, smtp_port)

    overall = model_ok and imap_ok and smtp_ok
    return overall, {
        "status": "ok" if overall else "down",
        "ts": _now_iso(),
        "checks": {
            "model": {"ok": model_ok, "info": model_info},
            "imap": {"ok": imap_ok, "info": imap_info},
            "smtp": {"ok": smtp_ok, "info": smtp_info},
        },
    }


@router.get("/healthz")
def healthz() -> JSONResponse:
    """Liveness 探针：DB_PATH 存在 + SQLite 可 SELECT 1 + last_uid 不为负。"""
    ok, payload = check_health()
    return _json_health(payload, ok=ok)


@router.get("/readyz")
def readyz() -> JSONResponse:
    """Readiness 探针：MODEL_BASE_URL + IMAP + SMTP 全部可达。"""
    ok, payload = check_ready()
    return _json_health(payload, ok=ok)
