"""TicketRepository — SQLite-backed CRUD over the ``tickets`` table.

The repository is the only place outside tests that should call
``Session.add(Ticket(...))``. It enforces:

- idempotency on ``intake_uuid`` and ``(source, message_id)`` (CLI paths may
  omit message_id; uniqueness still holds on intake_uuid);
- ``raw_text`` truncation to 8 KB before insert (very long IMAP bodies are
  preserved on disk under ``var/intake/`` and only the head is stored in DB);
- write-ahead of the normalized Intake to ``var/intake/<intake_uuid>.json``
  so dashboard reads can be redone after a schema migration.

Read paths return the :class:`itops.common.db.Ticket` ORM instance, not a
dict, so callers get lazy attribute access and SQLModel relationships for
free. The dashboard layer (task 27+) can adapt to a JSON-friendly view there.
"""

from __future__ import annotations

import json
import logging
import sqlite3
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Iterable

from sqlalchemy.exc import IntegrityError as SAIntegrityError
from sqlmodel import Session, select


# Concurrency: 100 线程同时 ingest 同一份 intake 时,SQLAlchemy 在不同
# 版本/驱动下可能直接抛 ``sqlite3.IntegrityError``(pysqlite 直通),也可能
# 包装成 ``sqlalchemy.exc.IntegrityError``(SA 1.4+ 默认)。两条都接住,
# race 路径都是先 ``session.rollback()`` 再重读一次,任一种 IntegrityError
# 都回到相同的幂等返回。``Tuple`` 形式允许 except 同时接住两类异常。
_RACE_INTEGRITY_ERRORS: tuple[type[Exception], ...] = (SAIntegrityError, sqlite3.IntegrityError)

from itops.common.db import ModelCall, StateLog, Ticket, get_engine
from itops.ticket.ingest import Intake

log = logging.getLogger("itops.ticket.store")

# Body length stored in DB. Excess is kept in ``var/intake/`` as JSON.
_MAX_RAW_TEXT = 8192


class DuplicateTicketError(RuntimeError):
    """Raised when an Intake would collide with an existing row.

    The repository is idempotent on the *first* insert of a given
    ``intake_uuid``; this exception is for the race where two coroutines
    ingest the same body simultaneously and both miss the existence check.
    """

    def __init__(self, intake_uuid: str, existing_id: int) -> None:
        super().__init__(
            f"duplicate ticket intake_uuid={intake_uuid} existing_id={existing_id}"
        )
        self.intake_uuid = intake_uuid
        self.existing_id = existing_id


class TicketRepository:
    """Repository over :class:`itops.common.db.Ticket` rows.

    Parameters
    ----------
    intake_dump_dir:
        Where the full Intake JSON is written for archive. Defaults to
        ``./var/intake/`` (relative to cwd, matching the existing var layout).
    """

    def __init__(self, intake_dump_dir: str | Path | None = None) -> None:
        if intake_dump_dir is None:
            intake_dump_dir = Path("var") / "intake"
        self._dump_dir = Path(intake_dump_dir)
        self._dump_dir.mkdir(parents=True, exist_ok=True)

    # ------------------------------------------------------------------ writes

    def create(self, intake: Intake, *, status: str = "intake") -> Ticket:
        """Insert a new ticket row, idempotently.

        ``status`` is normally ``"intake"`` (the very first state). The P1
        ingest CLI passes ``"classified"`` here when the rule-based classifier
        runs synchronously in the same call, so the row lands at
        ``classified`` and the state machine later promotes it to
        ``dispatched``/``acknowledged`` etc.

        Idempotency contract
        ---------------------
        The function is the *idempotent* P1 ingest chokepoint. When a row with
        the same ``intake_uuid`` **or** the same ``(source, message_id)`` pair
        already exists, the existing row is returned unchanged and **no new
        row is inserted**. The classifier / state-machine path is *not* run
        by this function — it is the caller's job to short-circuit before
        invoking the classifier chain (e.g. via the dedupe tool in
        :mod:`itops.ticket.cli`).

        ``DuplicateTicketError`` is reserved for the rare race where two
        coroutines both pass the existence check and only one survives the
        unique-index conflict at commit time. In normal flow it is **not**
        raised for re-ingest — callers see the existing row instead.

        Returns the persisted (or pre-existing) :class:`Ticket` row.
        """

        row = Ticket(
            intake_uuid=intake.intake_uuid,
            source=intake.source,
            message_id=intake.message_id,
            raw_text=intake.raw_text[:_MAX_RAW_TEXT],
            vendor=None,
            module=None,
            priority=None,
            status=status,
        )
        self._dump_intake(intake)
        eng = get_engine()
        with Session(eng) as session:
            existing = self._find_existing_in_session(session, intake)
            if existing is not None:
                # Idempotent re-ingest: return the existing row unchanged.
                return existing
            session.add(row)
            try:
                session.commit()
            except _RACE_INTEGRITY_ERRORS as exc:
                # race with another worker that inserted between our SELECT and
                # INSERT — re-read and surface the existing row if it landed
                # in the meantime; otherwise propagate the conflict.
                #
                # 关键不变量:无论 100 线程同时冲向同一份 intake 时 SQLAlchemy
                # 把 UNIQUE 冲突包成 ``sqlalchemy.exc.IntegrityError`` 还是
                # 直接透传 ``sqlite3.IntegrityError``,这里都必须
                # (1) 不抛 traceback 给调用方;
                # (2) 返回**已存在**的 ticket 行,所有 100 线程拿到的 id 一致;
                # (3) ``tickets`` 表始终只有 1 行。
                session.rollback()
                again = self._find_existing_in_session(
                    Session(eng), intake
                )
                if again is not None:
                    return again
                # 实在找不到(极端 race):仍然不要泄露 traceback 出去,
                # 改抛一个结构化的 ``DuplicateTicketError`` 让上层决定
                # 如何重试/记日志。
                raise DuplicateTicketError(intake.intake_uuid, 0) from exc
            session.refresh(row)
            return row

    def _find_existing_in_session(
        self, session: Session, intake: Intake
    ) -> Ticket | None:
        """Return the existing ticket row matching *intake*, or ``None``.

        Lookup order: (1) ``intake_uuid`` (covers CLI re-ingest of the same
        body), (2) ``(source, message_id)`` (covers IMAP/HTTP re-delivery of
        the same upstream message). Both lookups are needed because CLI
        ingest typically has ``message_id=None`` while IMAP ingest always
        has a Message-ID header.
        """

        stmt = select(Ticket).where(Ticket.intake_uuid == intake.intake_uuid)
        existing = session.exec(stmt).first()
        if existing is not None:
            return existing
        if intake.message_id:
            stmt2 = select(Ticket).where(
                Ticket.source == intake.source,
                Ticket.message_id == intake.message_id,
            )
            existing = session.exec(stmt2).first()
            if existing is not None:
                return existing
        return None

    def update_classification(
        self,
        ticket_id: int,
        *,
        vendor: str,
        module: str,
        priority: str,
    ) -> Ticket:
        """Stamp the classifier result onto a ticket row.

        Does not change ``status`` — the P1 ingest CLI handles the
        ``intake → classified`` transition via :class:`TicketStateMachine`
        after this update. Returns the refreshed row.
        """

        eng = get_engine()
        with Session(eng) as session:
            row = session.get(Ticket, ticket_id)
            if row is None:  # pragma: no cover - safety
                raise LookupError(f"ticket#{ticket_id} not found")
            row.vendor = vendor
            row.module = module
            row.priority = priority
            row.updated_at = datetime.now(timezone.utc)
            session.add(row)
            session.commit()
            session.refresh(row)
            return row

    def update_priority(
        self,
        ticket_id: int,
        new_priority: str,
        *,
        actor: str,
        reason: str,
    ) -> Ticket:
        """Override the priority on a ticket and record audit rows.

        The override path is reserved for *human* feedback (e.g. a clinician
        flags "this is actually P0, not P3" after seeing the auto-priority).
        The repository writes three rows in one transaction:

        1. ``tickets.priority`` / ``updated_at`` — the actual state change.
        2. ``state_log`` — from_state=old_priority, to_state=new_priority,
           actor=actor, reason=reason. This is the same audit table the
           state-machine transitions use, so the dashboard timeline shows
           the override alongside automatic transitions.
        3. ``model_calls`` — an audit row with intent
           ``"ticket.priority.override"`` and ``rationale=reason``. This
           piggybacks on the LLM audit table so the existing
           ``model_calls`` query in the dashboard and the operator report
           can show "为什么改成 P0" without adding a new table.

        ``actor`` is the operator id (e.g. "operator" or "zhangyy") and
        ``reason`` is the free-form note (e.g. "临床反馈，急诊叫号屏
        已停摆"). Both are written verbatim and must already be non-empty
        — callers should validate at the CLI level.

        Returns the refreshed :class:`Ticket` row.

        Raises ``LookupError`` when the ticket does not exist.
        """

        eng = get_engine()
        with Session(eng) as session:
            row = session.get(Ticket, ticket_id)
            if row is None:
                raise LookupError(f"ticket#{ticket_id} not found")
            old_priority = row.priority or ""
            now = datetime.now(timezone.utc)
            row.priority = new_priority
            row.updated_at = now
            session.add(row)
            # 1. state_log row — same shape the state machine uses.
            session.add(
                StateLog(
                    entity_type="ticket",
                    entity_id=int(ticket_id),
                    from_state=old_priority or "(none)",
                    to_state=new_priority,
                    actor=actor or "operator",
                    reason=(reason or "")[:512],
                )
            )
            # 2. model_calls audit row — uses the LLM audit table as the
            #    "human override" trail so dashboards don't need a new view.
            session.add(
                ModelCall(
                    intent="ticket.priority.override",
                    ref_id=str(ticket_id),
                    prompt_hash=__import__("hashlib").sha256(
                        f"override|{ticket_id}|{old_priority}|{new_priority}|{actor}|{reason}".encode("utf-8")
                    ).hexdigest()[:64],
                    response=f"{old_priority} -> {new_priority}",
                    rationale=(reason or "")[:512],
                    latency_ms=0,
                    status="ok",
                    cost_tokens=0,
                )
            )
            session.commit()
            session.refresh(row)
            return row

    # ------------------------------------------------------------------- reads

    def get_by_intake_uuid(self, intake_uuid: str) -> Ticket | None:
        eng = get_engine()
        with Session(eng) as session:
            return session.exec(
                select(Ticket).where(Ticket.intake_uuid == intake_uuid)
            ).first()

    def get_by_message_id(
        self, source: str, message_id: str
    ) -> Ticket | None:
        """Look up by ``(source, message_id)``.

        ``message_id`` may be ``None`` for CLI ingest — the query becomes
        ``IS NULL`` which is supported by SQLModel/SQLAlchemy.
        """

        eng = get_engine()
        with Session(eng) as session:
            stmt = select(Ticket).where(
                Ticket.source == source,
                Ticket.message_id == message_id,
            )
            return session.exec(stmt).first()

    def list_recent(
        self, limit: int = 50, statuses: Iterable[str] | None = None
    ) -> list[Ticket]:
        """Return the most-recently updated tickets (used by CLI ``list``)."""

        eng = get_engine()
        with Session(eng) as session:
            stmt = select(Ticket).order_by(Ticket.updated_at.desc()).limit(limit)
            if statuses:
                status_list = list(statuses)
                if status_list:
                    stmt = stmt.where(Ticket.status.in_(status_list))
            return list(session.exec(stmt).all())

    def list_by_status(self, status: str, *, limit: int = 200) -> list[Ticket]:
        """Return tickets in a single state, newest-updated first.

        Used by the dashboard's per-state columns and by ``cli ticket list
        --status`` filters.  ``limit`` caps the result so a runaway state
        (e.g. thousands of unresolved P1 incidents) cannot blow up the UI.
        """

        eng = get_engine()
        with Session(eng) as session:
            stmt = (
                select(Ticket)
                .where(Ticket.status == status)
                .order_by(Ticket.updated_at.desc())
                .limit(limit)
            )
            return list(session.exec(stmt).all())

    def list_by_vendor(
        self, vendor: str, *, limit: int = 200
    ) -> list[Ticket]:
        """Return tickets routed to a single vendor, newest-updated first.

        ``vendor`` matches the ``Ticket.vendor`` column exactly (case-sensitive
        — vendors are lowercased by the classifier rules, so this is the
        canonical form).  Used by the dashboard's vendor-facet view and by
        weekly reports.
        """

        eng = get_engine()
        with Session(eng) as session:
            stmt = (
                select(Ticket)
                .where(Ticket.vendor == vendor)
                .order_by(Ticket.updated_at.desc())
                .limit(limit)
            )
            return list(session.exec(stmt).all())

    def count_by_priority(self) -> dict[str, int]:
        """Return ``{priority: count}`` across all non-archived tickets.

        Aggregated in SQL so a 100k-ticket table stays snappy.  Keys with
        ``count == 0`` are omitted — callers can default-fill the canonical
        set (``P0``/``P1``/``P2``/``P3``/``None``) themselves.
        """

        eng = get_engine()
        with Session(eng) as session:
            stmt = (
                __import__("sqlmodel").select(  # avoid extra top-level import
                    Ticket.priority,
                    __import__("sqlalchemy").func.count(Ticket.id),
                )
                .where(Ticket.status != "archived")
                .group_by(Ticket.priority)
            )
            return {prio or "(unclassified)": int(c) for prio, c in session.exec(stmt).all()}

    def query(
        self,
        filters: dict | None = None,
        *,
        limit: int = 200,
    ) -> list[Ticket]:
        """组合筛选工单：vendor / module / priority / status / date_from / date_to。

        每个键都是可选的；值可以是标量（str/date）或列表（多选）。结果按
        ``updated_at`` 倒序、``limit`` 上限（默认 200，避免 P1 故障压垮 UI）。

        支持的键（不识别则忽略）：

        - ``vendor``：责任方，str 或 list[str]；精确匹配。
        - ``module``：子系统模块，str 或 list[str]；精确匹配。
        - ``priority``：优先级，list[str]（``P0``/``P1``/``P2``/``P3``）；
          传 str 也会被包成单元素列表。
        - ``status``：工单状态，list[str]（如
          ``["intake", "classified", "dispatched", "acknowledged", "resolved", "archived"]``）。
        - ``date_from`` / ``date_to``：按 ``updated_at`` 闭区间过滤；接受
          ``datetime`` 或 ``date``；无时区信息时按 UTC 处理。

        ``status`` 不在筛选里时，默认排除 ``archived``（避免归档工单污染看板）；
        显式传 ``status="archived"`` 或 ``status=["archived"]`` 则只查归档。
        """

        f = filters or {}
        eng = get_engine()
        with Session(eng) as session:
            stmt = select(Ticket)

            vendor = f.get("vendor")
            if vendor is not None and vendor != "":
                if isinstance(vendor, (list, tuple, set)):
                    vendor_list = [v for v in vendor if v]
                    if vendor_list:
                        stmt = stmt.where(Ticket.vendor.in_(vendor_list))
                else:
                    stmt = stmt.where(Ticket.vendor == vendor)

            module = f.get("module")
            if module is not None and module != "":
                if isinstance(module, (list, tuple, set)):
                    module_list = [m for m in module if m]
                    if module_list:
                        stmt = stmt.where(Ticket.module.in_(module_list))
                else:
                    stmt = stmt.where(Ticket.module == module)

            priority = f.get("priority")
            if priority is not None and priority != "":
                if not isinstance(priority, (list, tuple, set)):
                    priority = [priority]
                prio_list = [p for p in priority if p]
                if prio_list:
                    stmt = stmt.where(Ticket.priority.in_(prio_list))

            status = f.get("status")
            if status is not None and status != "":
                if not isinstance(status, (list, tuple, set)):
                    status = [status]
                status_list = [s for s in status if s]
                if status_list:
                    stmt = stmt.where(Ticket.status.in_(status_list))
            else:
                # 默认排除归档
                stmt = stmt.where(Ticket.status != "archived")

            df = f.get("date_from")
            if df is not None:
                if isinstance(df, datetime) and df.tzinfo is None:
                    df = df.replace(tzinfo=timezone.utc)
                stmt = stmt.where(Ticket.updated_at >= df)

            dt_to = f.get("date_to")
            if dt_to is not None:
                if isinstance(dt_to, datetime) and dt_to.tzinfo is None:
                    dt_to = dt_to.replace(tzinfo=timezone.utc)
                stmt = stmt.where(Ticket.updated_at <= dt_to)

            stmt = stmt.order_by(Ticket.updated_at.desc()).limit(int(limit))
            return list(session.exec(stmt).all())

    def count_by_module(
        self,
        filters: dict | None = None,
        *,
        limit: int = 50,
    ) -> list[dict[str, Any]]:
        """按 ``module`` 分组统计工单数（同样接受 vendor/priority/status/date_* 筛选）。

        返回 ``[{"module": "his-vendor-a", "count": 5}, ...]``，按 count 降序。
        适用于看板「按模块聚合」视图与 ``GET /api/aggregate/by_module``。
        ``module`` 为空（未分类）的工单合并到 ``"(unclassified)"`` 一行。
        """

        f = filters or {}
        eng = get_engine()
        from sqlalchemy import func as _sa_func

        with Session(eng) as session:
            stmt = select(Ticket.module, _sa_func.count(Ticket.id))

            vendor = f.get("vendor")
            if vendor is not None and vendor != "":
                if isinstance(vendor, (list, tuple, set)):
                    vendor_list = [v for v in vendor if v]
                    if vendor_list:
                        stmt = stmt.where(Ticket.vendor.in_(vendor_list))
                else:
                    stmt = stmt.where(Ticket.vendor == vendor)

            priority = f.get("priority")
            if priority is not None and priority != "":
                if not isinstance(priority, (list, tuple, set)):
                    priority = [priority]
                prio_list = [p for p in priority if p]
                if prio_list:
                    stmt = stmt.where(Ticket.priority.in_(prio_list))

            status = f.get("status")
            if status is not None and status != "":
                if not isinstance(status, (list, tuple, set)):
                    status = [status]
                status_list = [s for s in status if s]
                if status_list:
                    stmt = stmt.where(Ticket.status.in_(status_list))
            else:
                stmt = stmt.where(Ticket.status != "archived")

            df = f.get("date_from")
            if df is not None:
                if isinstance(df, datetime) and df.tzinfo is None:
                    df = df.replace(tzinfo=timezone.utc)
                stmt = stmt.where(Ticket.updated_at >= df)
            dt_to = f.get("date_to")
            if dt_to is not None:
                if isinstance(dt_to, datetime) and dt_to.tzinfo is None:
                    dt_to = dt_to.replace(tzinfo=timezone.utc)
                stmt = stmt.where(Ticket.updated_at <= dt_to)

            stmt = (
                stmt.group_by(Ticket.module)
                .order_by(_sa_func.count(Ticket.id).desc())
                .limit(int(limit))
            )
            rows = session.exec(stmt).all()

        out: list[dict[str, Any]] = []
        for module, cnt in rows:
            label = module or "(unclassified)"
            out.append({"module": label, "count": int(cnt)})
        return out

    def list_distinct_vendors(self) -> list[str]:
        """返回当前所有非空的责任方（用于筛选下拉选项）。"""

        eng = get_engine()
        with Session(eng) as session:
            stmt = (
                select(Ticket.vendor)
                .where(Ticket.vendor.is_not(None), Ticket.vendor != "")
                .distinct()
                .order_by(Ticket.vendor.asc())
            )
            return [v for v in session.exec(stmt).all() if v]

    def list_distinct_modules(self) -> list[str]:
        """返回当前所有非空的模块（用于筛选下拉选项）。"""

        eng = get_engine()
        with Session(eng) as session:
            stmt = (
                select(Ticket.module)
                .where(Ticket.module.is_not(None), Ticket.module != "")
                .distinct()
                .order_by(Ticket.module.asc())
            )
            return [m for m in session.exec(stmt).all() if m]

    # ----------------------------------------------------------------- internals

    # ----------------------------------------------------------------- helpers

    def record_model_call(
        self,
        *,
        intent: str,
        ref_id: str | None,
        prompt_hash: str,
        response: str = "",
        rationale: str = "",
        latency_ms: int = 0,
        status: str = "ok",
        cost_tokens: int = 0,
    ) -> int:
        """Insert a row into ``model_calls`` (LLM audit; P1 NLU/priority/...).

        Mirrors :meth:`ChannelRepository.record_classifier_call` for the
        ticket side. ``ref_id`` is typically ``intake_uuid`` (the row
        exists before the ticket has a numeric id when the model is
        called during ingest). ``status`` accepts the same enum used
        elsewhere: ``ok | timeout | http_4xx | http_5xx | schema_failed``.

        Returns the new ``model_calls.id`` primary key.
        """

        eng = get_engine()
        with Session(eng) as session:
            row = ModelCall(
                intent=(intent or "ticket.nlu")[:32],
                ref_id=(ref_id or "")[:64] or None,
                prompt_hash=(prompt_hash or "")[:64] or "",
                response=(response or "")[:65535],
                rationale=(rationale or "")[:512],
                latency_ms=int(latency_ms or 0),
                status=(status or "ok")[:16],
                cost_tokens=int(cost_tokens or 0),
            )
            session.add(row)
            session.commit()
            session.refresh(row)
            return int(row.id or 0)

    def _dump_intake(self, intake: Intake) -> Path:
        """Persist the full Intake JSON to ``var/intake/<uuid>.json``.

        Failure to dump must never break ingest — we log and continue. The DB
        row already has the truncated ``raw_text`` so the dashboard can render
        something even if the dump file is missing.
        """

        path = self._dump_dir / f"{intake.intake_uuid}.json"
        try:
            path.write_text(
                json.dumps(
                    {
                        "intake_uuid": intake.intake_uuid,
                        "source": intake.source,
                        "message_id": intake.message_id,
                        "subject": intake.subject,
                        "raw_text": intake.raw_text,
                        "raw_sha256": intake.raw_sha256,
                        "received_at": intake.received_at.isoformat(),
                        "fingerprint": intake.fingerprint(),
                        "extra": intake.extra,
                    },
                    ensure_ascii=False,
                    indent=2,
                ),
                encoding="utf-8",
            )
        except OSError as exc:  # pragma: no cover - filesystem only
            log.warning("intake dump failed: %s (path=%s)", exc, path)
        return path


__all__ = ["DuplicateTicketError", "TicketRepository"]
