"""SQLModel + SQLite engine + 7-table schema.

Tables
------
- tickets               : P1 intake + classification + state
- channels              : P2 channel heartbeat + state
- state_log             : state machine history (immutable)
- tool_calls            : P1 tool call traces (OCR/NLU/Vendor/Priority/Dedupe)
- dead_letter           : P2 HL7/FHIR parse failures
- model_calls           : LLM gateway call audit
- channel_resume_state  : ResumeDaemon 退避表

Indexes (composite, declared via ``__table_args__``)
---------------------------------------------------
- tickets       (status, created_at)         -- weekly report open/closed
- tickets       (vendor, module)              -- 周报责任方/模块分组
- tickets       (status, vendor, module)      -- 三轴同查
- channels      (channel_id, status)          -- 通道 + 健康态复合
- state_log     (entity_id, ts)               -- 通道/工单时间线
- state_log     (entity_type, ts)             -- 全局历史 dump
- tool_calls    (ticket_id, ts)               -- 工单工具调用链
- dead_letter   (channel_id, ts)              -- 通道失败回查
- model_calls   (intent, ts)                  -- LLM 调用按意图
- model_calls   (status, ts)                  -- 异常/超时统计
- channel_resume_state (next_attempt_at)      -- 到期探活扫描

``archive_ym`` is a YYYY-MM string column on every table. ``archive_old_records``
moves rows with ``archive_ym < cutoff`` from main tables to ``*_archive`` siblings
(both copy + delete) to keep operational tables hot.
"""

from __future__ import annotations

import os
from datetime import datetime, timezone
from pathlib import Path
from typing import Iterator

from sqlmodel import Field, Index, Session, SQLModel, create_engine, select


# ---------------------------------------------------------------------------
# Table models
# ---------------------------------------------------------------------------


class Ticket(SQLModel, table=True):
    """One informator ticket row."""

    __tablename__ = "tickets"
    __table_args__ = (
        Index("ix_tickets_status_created", "status", "created_at"),
        Index("ix_tickets_vendor_module", "vendor", "module"),
        Index("ix_tickets_status_vendor_module", "status", "vendor", "module"),
    )

    id: int | None = Field(default=None, primary_key=True)
    intake_uuid: str = Field(unique=True, index=True, max_length=64)
    message_id: str | None = Field(default=None, unique=True, index=True, max_length=255)
    source: str = Field(max_length=16)  # cli | imap | http | webhook
    raw_text: str = Field(default="")
    vendor: str | None = Field(default=None, max_length=64, index=True)
    module: str | None = Field(default=None, max_length=64, index=True)
    priority: str | None = Field(default=None, max_length=8, index=True)
    status: str = Field(default="intake", max_length=16, index=True)
    created_at: datetime = Field(default_factory=lambda: datetime.now(timezone.utc), index=True)
    updated_at: datetime = Field(default_factory=lambda: datetime.now(timezone.utc))
    archive_ym: str | None = Field(default=None, max_length=8, index=True)


class Channel(SQLModel, table=True):
    """One channel end-point row (PACS-HIS, EMR-EMR, etc.)."""

    __tablename__ = "channels"
    __table_args__ = (
        Index("ix_channels_channel_id_status", "channel_id", "status"),
        Index("ix_channels_status_updated", "status", "updated_at"),
    )

    id: int | None = Field(default=None, primary_key=True)
    channel_id: str = Field(unique=True, index=True, max_length=64)
    vendor: str | None = Field(default=None, max_length=64)
    status: str = Field(default="healthy", max_length=16, index=True)
    last_ack_message_id: str | None = Field(default=None, max_length=128, index=True)
    last_success_ts: datetime | None = Field(default=None)
    consecutive_failures: int = Field(default=0)
    updated_at: datetime = Field(default_factory=lambda: datetime.now(timezone.utc))
    archive_ym: str | None = Field(default=None, max_length=8, index=True)


class StateLog(SQLModel, table=True):
    """Immutable state-machine history."""

    __tablename__ = "state_log"
    __table_args__ = (
        Index("ix_state_log_entity_ts", "entity_id", "ts"),
        Index("ix_state_log_type_ts", "entity_type", "ts"),
    )

    id: int | None = Field(default=None, primary_key=True)
    entity_type: str = Field(max_length=16, index=True)  # ticket | channel
    entity_id: int = Field(index=True)
    from_state: str = Field(max_length=16)
    to_state: str = Field(max_length=16)
    actor: str = Field(max_length=64)
    reason: str = Field(default="", max_length=512)
    ts: datetime = Field(default_factory=lambda: datetime.now(timezone.utc), index=True)
    archive_ym: str | None = Field(default=None, max_length=8, index=True)


class ToolCall(SQLModel, table=True):
    """P1 tool invocation log (OCR / NLU / Vendor / Priority / Dedupe)."""

    __tablename__ = "tool_calls"
    __table_args__ = (
        Index("ix_tool_calls_ticket_ts", "ticket_id", "ts"),
    )

    id: int | None = Field(default=None, primary_key=True)
    ticket_id: int = Field(index=True)
    tool_call_id: str = Field(unique=True, max_length=64, index=True)
    name: str = Field(max_length=64)
    args: str = Field(default="")
    content: str = Field(default="")
    latency_ms: int = Field(default=0)
    status: str = Field(default="ok", max_length=16, index=True)
    ts: datetime = Field(default_factory=lambda: datetime.now(timezone.utc), index=True)
    archive_ym: str | None = Field(default=None, max_length=8, index=True)


class DeadLetter(SQLModel, table=True):
    """HL7 parse failures / NACK / timeout messages."""

    __tablename__ = "dead_letter"
    __table_args__ = (
        Index("ix_dead_letter_channel_ts", "channel_id", "ts"),
    )

    id: int | None = Field(default=None, primary_key=True)
    channel_id: str = Field(max_length=64, index=True)
    message_id: str | None = Field(default=None, max_length=128, index=True)
    raw: str = Field(default="")
    parse_error: str | None = Field(default=None, max_length=512)
    retry_count: int = Field(default=0)
    last_retry_at: datetime | None = Field(default=None)
    ts: datetime = Field(default_factory=lambda: datetime.now(timezone.utc), index=True)
    archive_ym: str | None = Field(default=None, max_length=8, index=True)


class ModelCall(SQLModel, table=True):
    """LLM gateway audit; never stores PHI."""

    __tablename__ = "model_calls"
    __table_args__ = (
        Index("ix_model_calls_intent_ts", "intent", "ts"),
        Index("ix_model_calls_status_ts", "status", "ts"),
    )

    id: int | None = Field(default=None, primary_key=True)
    intent: str = Field(max_length=32, index=True)  # intake | channel | report | classifier
    ref_id: str | None = Field(default=None, max_length=64, index=True)  # ticket_id / channel_id
    prompt_hash: str = Field(max_length=64, index=True)
    response: str = Field(default="")
    rationale: str = Field(default="", max_length=512)
    latency_ms: int = Field(default=0)
    status: str = Field(default="ok", max_length=16, index=True)  # ok | timeout | http_4xx | http_5xx | schema_failed
    cost_tokens: int = Field(default=0)
    ts: datetime = Field(default_factory=lambda: datetime.now(timezone.utc), index=True)
    archive_ym: str | None = Field(default=None, max_length=8, index=True)


class Alert(SQLModel, table=True):
    """安全审计：状态非法迁移告警表。

    每次 :class:`itops.common.state.StateGuard` 拦截到非法迁移时落一行；
    不论 actor 是 system / operator / 自动化接口，**只要状态机拒绝**就
    留痕，用于：

    - 事后追查「是谁在什么时刻尝试越权推进 ticket/channel」
    - 聚合：``count_last_hour()`` 超过阈值时通过 ``NOTIFY_WEBHOOK_URL``
      推一条提醒到群里（信息科值班 / 群机器人）
    - 飞检审计：导出审计包时随 ``state_log`` 一并带走

    Schema 选择 ``(entity_type, entity_id, ts)`` 单列索引 + ``(ts)``
    索引：前者用于按实体回溯，后者用于窗口聚合。``reason`` 字段
    保留 :class:`StateTransitionError` 的完整 ``[E040 ...]`` 文本
    以便 grep 复用，**不**单独切分 ``error_code`` 列（避免规范化
    责任归属失误）。
    """

    __tablename__ = "alerts"
    # ``ts`` 已经由下方 ``index=True`` 创建 ``ix_alerts_ts``，这里不再重复声明。
    __table_args__ = (
        Index("ix_alerts_entity_ts", "entity_type", "entity_id", "ts"),
    )

    id: int | None = Field(default=None, primary_key=True)
    entity_type: str = Field(max_length=16, index=True)  # ticket | channel
    entity_id: int = Field(index=True)
    from_state: str = Field(max_length=16)
    to_state: str = Field(max_length=16)
    actor: str = Field(max_length=64)
    reason: str = Field(default="", max_length=512)
    ts: datetime = Field(default_factory=lambda: datetime.now(timezone.utc), index=True)
    archive_ym: str | None = Field(default=None, max_length=8, index=True)


class ChannelResumeState(SQLModel, table=True):
    """ResumeDaemon 退避状态表（对应 ``channels.yaml`` 的 ``channel_resume_state``）。

    每条记录代表**一个**通道当前的退避状态。``attempt_count`` 累计**连续**
    自愈失败次数；``backoff_seconds`` 按 60→120→300s 升级；``last_attempt_at``
    用于在重启/重启 daemon 后正确判断下一次最早允许的探活时间。成功恢复
    时（``failed → resuming → recovered``）整行清零，让下一次失败从头
    累计 60s 起步——避免一次成功永久消除「之前的频繁失败」信号。
    """

    __tablename__ = "channel_resume_state"
    __table_args__ = (
        Index("ix_channel_resume_next_attempt", "next_attempt_at"),
    )

    id: int | None = Field(default=None, primary_key=True)
    channel_id: str = Field(unique=True, index=True, max_length=64)
    last_attempt_at: datetime = Field(default_factory=lambda: datetime.now(timezone.utc), index=True)
    backoff_seconds: int = Field(default=60)  # 60 → 120 → 300
    attempt_count: int = Field(default=0)
    next_attempt_at: datetime | None = Field(default=None, index=True)
    archive_ym: str | None = Field(default=None, max_length=8, index=True)


# ---------------------------------------------------------------------------
# Engine + session + lifecycle
# ---------------------------------------------------------------------------


_engine = None


def get_engine(db_path: str | None = None):
    """Return singleton SQLite engine. Path defaults to ``./var/state.sqlite``."""

    global _engine
    if _engine is not None:
        return _engine
    path = db_path or os.environ.get("DB_PATH") or str(Path(__file__).resolve().parents[2] / "var" / "state.sqlite")
    Path(path).parent.mkdir(parents=True, exist_ok=True)
    url = f"sqlite:///{path}"
    _engine = create_engine(url, echo=False, connect_args={"check_same_thread": False, "timeout": 30})
    return _engine


def init_db(db_path: str | None = None) -> None:
    """Create all tables and indexes (idempotent)."""

    eng = get_engine(db_path)
    # Single-column + composite indexes declared in each model's __table_args__
    # are emitted by SQLModel.metadata.create_all; no need to repeat them here.
    SQLModel.metadata.create_all(eng)
    # Keep one non-declared composite that predates __table_args__ migration.
    with eng.begin() as conn:
        conn.exec_driver_sql(
            "CREATE INDEX IF NOT EXISTS ix_channels_channel_message "
            "ON channels (channel_id, last_ack_message_id)"
        )


def get_session() -> Iterator[Session]:
    """FastAPI dependency-style session iterator."""

    eng = get_engine()
    with Session(eng) as session:
        yield session


# ---------------------------------------------------------------------------
# Archive helper (kept here for backward compat; real work lives in archive.py)
# ---------------------------------------------------------------------------


def archive_old_records(months_ago: int = 3, db_path: str | None = None) -> int:
    """Move rows whose ``archive_ym < cutoff`` from main tables to ``*_archive``.

    Thin facade over :func:`itops.common.archive.archive_old_records` so callers
    can keep using ``from itops.common.db import archive_old_records``.
    Returns total rows moved across all tables.
    """

    # Local import to avoid circular import at module load (archive.py imports db).
    from itops.common.archive import archive_old_records as _impl

    return _impl(months_ago=months_ago, db_path=db_path)


__all__ = [
    "Ticket",
    "Channel",
    "StateLog",
    "ToolCall",
    "DeadLetter",
    "ModelCall",
    "Alert",
    "ChannelResumeState",
    "get_engine",
    "init_db",
    "get_session",
    "archive_old_records",
]
