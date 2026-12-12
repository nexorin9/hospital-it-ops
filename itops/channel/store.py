"""ChannelRepository — SQLite 仓库，封装 ``channels`` 表的 CRUD。

约束：

* ``channel_id`` 唯一（外发探活的标识，例如 ``pacs-his`` / ``emr-emr`` /
  ``lis-his``）。
* 状态字段 ``status`` 必须经过 :class:`ChannelStateMachine`，**禁止**绕过
  状态机直接写库。仓库的 :meth:`update_state` 在写 ``status`` 之前会
  调用 ``StateGuard.verify_transition``，非法迁移会抛
  :class:`StateTransitionError`，**不**写库。
* 每次成功迁移会附带在 ``state_log`` 留一条 ``entity_type='channel'``
  的审计行（由 :func:`apply_transition` 完成，仓库只需传入合法 from/to）。
"""

from __future__ import annotations

import json
import logging
import os
import time
from datetime import datetime, timezone
from pathlib import Path
from typing import Iterable

from sqlmodel import Session, select

from itops.common.db import Channel, ChannelResumeState, DeadLetter, ModelCall, get_engine
from itops.common.state import apply_transition

log = logging.getLogger("itops.channel.store")


class ChannelRepository:
    """对 :class:`itops.common.db.Channel` 的封装。

    Parameters
    ----------
    log_dir:
        探活心跳 JSONL 输出目录；默认 ``./logs/``，可由
        ``TRACE_LOG_DIR`` 环境变量覆盖。
    """

    def __init__(self, log_dir: str | Path | None = None) -> None:
        if log_dir is None:
            env = os.environ.get("TRACE_LOG_DIR")
            log_dir = Path(env) if env else Path("logs")
        self._log_dir = Path(log_dir)
        self._log_dir.mkdir(parents=True, exist_ok=True)

    # ----------------------------------------------------------------- writes

    def upsert(
        self,
        channel_id: str,
        *,
        vendor: str | None = None,
        address: str | None = None,
        status: str = "healthy",
    ) -> Channel:
        """新增或刷新通道元信息。

        ``channel_id`` 已存在时只更新 ``vendor`` / ``status``，并刷新
        ``updated_at``；不存在时插入一行。**不会**触发状态机迁移。
        """

        eng = get_engine()
        with Session(eng) as session:
            row = session.exec(
                select(Channel).where(Channel.channel_id == channel_id)
            ).first()
            if row is None:
                row = Channel(
                    channel_id=channel_id,
                    vendor=vendor,
                    status=status,
                )
                session.add(row)
            else:
                if vendor is not None:
                    row.vendor = vendor
                # status 不在这里强制写；只对全新行生效
                if row.status is None or row.status == "":
                    row.status = status
                row.updated_at = datetime.now(timezone.utc)
            session.commit()
            session.refresh(row)
            return row

    def update_state(
        self,
        channel_id: int | str,
        new_state: str,
        *,
        last_ack_message_id: str | None = None,
        actor: str = "probe",
        reason: str = "",
    ) -> Channel:
        """走状态机迁移到 ``new_state``。

        * ``channel_id`` 可以是 ``channels.id``（int）或 ``channel_id`` 字符串。
        * 非法迁移抛 :class:`StateTransitionError`，不写库。
        * 迁移成功后 :attr:`Channel.last_ack_message_id` 与
          :attr:`Channel.last_success_ts` 会被刷新（仅当 ``new_state``
          是 healthy/recovered 时记为最近成功时刻）。
        """

        from itops.channel.machine import ChannelStateMachine

        eng = get_engine()
        with Session(eng) as session:
            row = self._lookup(session, channel_id)
            if row is None:
                raise LookupError(f"channel {channel_id!r} not found")
            current = row.status or "healthy"
            if current == new_state:
                # 没变化：也算一次"心跳"留痕，但不写 state_log
                return row

        sm = ChannelStateMachine()
        sm.apply(
            entity_id=row.id or 0,  # type: ignore[arg-type]
            from_state=current,
            to_state=new_state,
            actor=actor,
            reason=reason,
        )

        # 写 last_ack_message_id / last_success_ts（只对成功态记）
        now = datetime.now(timezone.utc)
        with Session(eng) as session:
            row = self._lookup(session, channel_id)
            if row is None:
                raise LookupError(f"channel {channel_id!r} disappeared after transition")
            row.updated_at = now
            if new_state in ("healthy", "recovered"):
                row.last_success_ts = now
                if last_ack_message_id:
                    row.last_ack_message_id = last_ack_message_id
            session.add(row)
            session.commit()
            session.refresh(row)
            return row

    # ------------------------------------------------------------------ reads

    def get_by_id(self, channel_id: int) -> Channel | None:
        eng = get_engine()
        with Session(eng) as session:
            return session.get(Channel, channel_id)

    def get_by_channel_id(self, channel_id: str) -> Channel | None:
        eng = get_engine()
        with Session(eng) as session:
            return session.exec(
                select(Channel).where(Channel.channel_id == channel_id)
            ).first()

    def list_all(self) -> list[Channel]:
        eng = get_engine()
        with Session(eng) as session:
            return list(session.exec(select(Channel).order_by(Channel.id)).all())

    def list_by_status(self, status: str) -> list[Channel]:
        eng = get_engine()
        with Session(eng) as session:
            return list(
                session.exec(
                    select(Channel).where(Channel.status == status)
                ).all()
            )

    # -------------------------------------------------- channel_resume_state

    def get_resume_state(self, channel_id: str) -> ChannelResumeState | None:
        """读 ``channel_resume_state`` 一行；没有就返回 ``None``。"""

        eng = get_engine()
        with Session(eng) as session:
            return session.exec(
                select(ChannelResumeState).where(
                    ChannelResumeState.channel_id == channel_id
                )
            ).first()

    def upsert_resume_state(
        self,
        channel_id: str,
        *,
        attempt_count: int,
        backoff_seconds: int,
        last_attempt_at: datetime | None = None,
        next_attempt_at: datetime | None = None,
    ) -> ChannelResumeState:
        """新增或刷新一条 ``channel_resume_state`` 行。

        ``channel_id`` 唯一键。**不**在调用方判定「是否新建」——本方法
        在事务内先 ``SELECT`` 再决定 INSERT/UPDATE，避免并发场景下
        出现重复行（``channel_id`` 唯一约束也会兜底）。
        """

        from datetime import datetime, timezone  # noqa: WPS433

        now = last_attempt_at or datetime.now(timezone.utc)
        eng = get_engine()
        with Session(eng) as session:
            row = session.exec(
                select(ChannelResumeState).where(
                    ChannelResumeState.channel_id == channel_id
                )
            ).first()
            if row is None:
                row = ChannelResumeState(
                    channel_id=channel_id,
                    last_attempt_at=now,
                    backoff_seconds=int(backoff_seconds),
                    attempt_count=int(attempt_count),
                    next_attempt_at=next_attempt_at,
                )
                session.add(row)
            else:
                row.last_attempt_at = now
                row.backoff_seconds = int(backoff_seconds)
                row.attempt_count = int(attempt_count)
                row.next_attempt_at = next_attempt_at
            session.commit()
            session.refresh(row)
            return row

    def clear_resume_state(self, channel_id: str) -> bool:
        """清空某通道的退避状态。返回是否真的删除了行（已存在→True）。"""

        eng = get_engine()
        with Session(eng) as session:
            row = session.exec(
                select(ChannelResumeState).where(
                    ChannelResumeState.channel_id == channel_id
                )
            ).first()
            if row is None:
                return False
            session.delete(row)
            session.commit()
            return True

    def list_resume_states(
        self, *, only_due: bool = False, now: datetime | None = None
    ) -> list[ChannelResumeState]:
        """列出全部 ``channel_resume_state``；``only_due=True`` 时仅返回
        ``next_attempt_at <= now`` 的行（供 ResumeDaemon 过滤到期探活）。
        """

        from datetime import datetime, timezone  # noqa: WPS433

        eng = get_engine()
        with Session(eng) as session:
            q = select(ChannelResumeState)
            if only_due:
                cutoff = now or datetime.now(timezone.utc)
                q = q.where(
                    ChannelResumeState.next_attempt_at <= cutoff  # type: ignore[operator]
                )
            return list(session.exec(q).all())

    # --------------------------------------------------------- trace / heartbeat

    def set_consecutive_failures(
        self,
        channel_id: str,
        *,
        consecutive_failures: int,
    ) -> Channel | None:
        """直接把 ``consecutive_failures`` 写到 ``channels`` 行。

        这条字段是探活专用「连续失败计数」——独立于状态机迁移
        （``update_state`` 不会动它），所以这里给
        :class:`itops.channel.probe.Probe.apply_to_store` 提供一条
        单独的写路径。失败注入测试要靠这个字段验证「跨过阈值后能
        读到 3」。

        ``channel_id`` 不存在时返回 ``None``（不抛异常，便于探活在
        第一次见到通道时静默注册完成后再回头写）。
        """

        if consecutive_failures < 0:
            consecutive_failures = 0
        eng = get_engine()
        now = datetime.now(timezone.utc)
        with Session(eng) as session:
            row = self._lookup(session, channel_id)
            if row is None:
                return None
            row.consecutive_failures = int(consecutive_failures)
            row.updated_at = now
            session.add(row)
            session.commit()
            session.refresh(row)
            return row

    def write_heartbeat(
        self,
        *,
        channel_id: str,
        status: str,
        outcome: str,
        latency_ms: int,
        message_id: str | None,
        reason: str = "",
        actor: str = "probe",
    ) -> Path:
        """写一条 ``logs/channel_<id>_<YYYY-MM-DD>.jsonl`` 心跳行。

        每条记录的字段：

        * ``ts``         ISO 时间戳
        * ``channel_id`` 业务标识（字符串）
        * ``status``     迁移后的 5 态
        * ``outcome``    ``ProbeOutcome`` 字符串（healthy/ae/timeout/...）
        * ``latency_ms`` 探活往返时延
        * ``message_id`` 上游收到的 ACK 消息 id（无则 null）
        * ``actor``      触发主体（默认 ``probe``，CLI 手工探活时为 ``operator``）
        * ``reason``     可读说明（连接错误码、AE 原因等）
        """

        day = time.strftime("%Y-%m-%d", time.localtime())
        path = self._log_dir / f"channel_{channel_id}_{day}.jsonl"
        payload = {
            "ts": time.strftime("%Y-%m-%dT%H:%M:%S", time.localtime()),
            "channel_id": channel_id,
            "status": status,
            "outcome": outcome,
            "latency_ms": int(latency_ms),
            "message_id": message_id,
            "actor": actor,
            "reason": reason[:500] if reason else "",
        }
        with open(path, "a", encoding="utf-8") as fh:
            fh.write(json.dumps(payload, ensure_ascii=False) + "\n")
            fh.flush()
        return path

    # ----------------------------------------------------------------- helpers

    # ------------------------------------------------------- dead_letter writes

    def insert_dead_letter(
        self,
        *,
        channel_id: str,
        message_id: str | None,
        raw: str,
        error: str,
        retry_count: int = 0,
    ) -> int:
        """Insert a row into ``dead_letter`` (HL7 parse failure / NACK / timeout).

        Returns the new (or existing idempotent) ``dead_letter.id``.

        Idempotent on ``(channel_id, message_id)``: if a row with the same
        pair already exists, ``retry_count`` is incremented by 1 and
        ``last_retry_at`` is updated — the upstream retry of the *same*
        message must not fan out into dozens of dead-letter rows.

        ``retry_count`` is honored only on the **first** insert (i.e. when
        no existing row is found). For example, a one-shot timeout path
        may pass ``retry_count=1`` to record that the message has been
        retried once already. The incrementing path always adds 1.
        """

        from datetime import datetime, timezone  # noqa: WPS433

        eng = get_engine()
        with Session(eng) as session:
            existing = session.exec(
                select(DeadLetter).where(
                    DeadLetter.channel_id == channel_id,
                    DeadLetter.message_id == message_id,
                )
            ).first()
            if existing is not None:
                existing.retry_count = (existing.retry_count or 0) + 1
                existing.last_retry_at = datetime.now(timezone.utc)
                existing.parse_error = (error or "")[:512]
                session.add(existing)
                session.commit()
                session.refresh(existing)
                return int(existing.id or 0)
            row = DeadLetter(
                channel_id=channel_id,
                message_id=message_id,
                raw=(raw or "")[:65535],
                parse_error=(error or "")[:512],
                retry_count=int(retry_count or 0),
                last_retry_at=datetime.now(timezone.utc),
            )
            session.add(row)
            session.commit()
            session.refresh(row)
            return int(row.id or 0)

    def bump_retry(self, dead_letter_id: int) -> int:
        """Increment ``retry_count`` on an existing ``dead_letter`` row.

        Returns the new ``retry_count`` value (0 if the row does not
        exist). Idempotent on the row id, **not** on
        ``(channel_id, message_id)`` — call this from a retry scheduler
        after re-attempting a message, regardless of whether a prior
        ``insert_dead_letter`` happened in the same loop.
        """

        from datetime import datetime, timezone  # noqa: WPS433

        eng = get_engine()
        with Session(eng) as session:
            row = session.get(DeadLetter, dead_letter_id)
            if row is None:
                return 0
            row.retry_count = (row.retry_count or 0) + 1
            row.last_retry_at = datetime.now(timezone.utc)
            session.add(row)
            session.commit()
            session.refresh(row)
            return int(row.retry_count or 0)

    def list_dead_letters(
        self,
        channel_id: str | None = None,
        limit: int = 100,
    ) -> list[DeadLetter]:
        eng = get_engine()
        with Session(eng) as session:
            q = select(DeadLetter).order_by(DeadLetter.ts.desc())
            if channel_id:
                q = q.where(DeadLetter.channel_id == channel_id)
            return list(session.exec(q.limit(limit)).all())

    def _lookup(self, session: Session, channel_id: int | str) -> Channel | None:
        if isinstance(channel_id, int):
            return session.get(Channel, channel_id)
        return session.exec(
            select(Channel).where(Channel.channel_id == str(channel_id))
        ).first()

    # ---------------------------------------------------------------- model_calls

    def record_classifier_call(
        self,
        channel_id: str,
        *,
        prompt_hash: str,
        response: str,
        rationale: str = "",
        status: str = "ok",
        latency_ms: int = 0,
        cost_tokens: int = 0,
    ) -> int:
        """把 :class:`FailureClassifier` 调模型（或退规则）的结果记入 ``model_calls``。

        Parameters
        ----------
        channel_id:
            ``channels.channel_id`` 业务标识（与 ``int(row.id)`` 是两套主键；
            这里用业务键，便于跨工单 JOIN）。写入 ``ref_id`` 字段即可，
            配合 ``intent='classifier'`` 就能按 channel 检索。
        prompt_hash:
            ``ModelGateway._record`` 算出来的 SHA256(prompt 文本)。**不**把
            原始 prompt / 原始 HL7 Z 段写进库 — 防止 PHI 误入。
        response:
            模型的 JSON 返回（或规则兜底生成的 draft.to_dict() JSON）。
        rationale:
            归因理由（短文本，已 scrub）。
        status:
            ``ok | timeout | http_4xx | http_5xx | schema_failed |
            unreachable``（最后一种是规则兜底触发时使用）。
        latency_ms / cost_tokens:
            由调用方统计；规则兜底时填 0。

        Returns
        -------
        int
            ``model_calls.id`` 主键。
        """

        eng = get_engine()
        with Session(eng) as session:
            row = ModelCall(
                intent="classifier",
                ref_id=str(channel_id),
                prompt_hash=(prompt_hash or "")[:128],
                response=(response or "")[:65535],
                rationale=(rationale or "")[:512],
                latency_ms=int(latency_ms or 0),
                status=(status or "ok")[:32],
                cost_tokens=int(cost_tokens or 0),
            )
            session.add(row)
            session.commit()
            session.refresh(row)
            return int(row.id or 0)

    def list_classifier_calls(
        self,
        channel_id: str,
        *,
        limit: int = 50,
    ) -> list[ModelCall]:
        """按 ``ref_id=channel_id`` 拉最近 N 条 classifier 调用记录。"""

        eng = get_engine()
        with Session(eng) as session:
            q = (
                select(ModelCall)
                .where(ModelCall.intent == "classifier")
                .where(ModelCall.ref_id == str(channel_id))
                .order_by(ModelCall.ts.desc())
                .limit(limit)
            )
            return list(session.exec(q).all())


__all__ = ["ChannelRepository"]
