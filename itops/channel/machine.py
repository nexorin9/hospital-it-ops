"""Channel state machine — 5 态机（healthy / degraded / failed / resuming / recovered）。

状态图（取自 ``config/fields.yaml#channel.status``）::

                       ┌──── healthy ◀──── recovered
                       │       │   ▲          │
                  AE/  │       │   │ 恢复成功  │
                  超时  │       │   └──── resuming
                       ▼       │              │
                    degraded ──▶│   自愈失败  │
                       │       └──── failed ◀─┤
                  连续 3 次  ▲                ▲
                  超时/AE   │ 操作员触发      │ 探活
                              │ 自愈           │ 直接失败
                              └──── resuming

合法迁移（白名单）：

* ``healthy  → degraded | failed``
* ``degraded → healthy | failed``   （恢复一次即回 healthy；连续失败即 failed）
* ``failed   → resuming``           （人工/系统触发自愈动作）
* ``resuming → recovered | failed`` （自愈成功 / 失败）
* ``recovered → healthy | degraded | failed``  （下一次探活回到主循环）

所有迁移通过 :class:`itops.common.state.StateGuard`，**禁止**直接写
``Channel.status``。每次合法迁移会落一条 ``state_log``，包含
``entity_type='channel'``、actor、reason。
"""

from __future__ import annotations

from typing import Mapping

# ---------------------------------------------------------------------------
# 5 态机迁移表（SSOT）
# ---------------------------------------------------------------------------

CHANNEL_TRANSITIONS: dict[str, list[str]] = {
    "healthy": ["degraded", "failed"],
    "degraded": ["healthy", "failed"],
    "failed": ["resuming"],
    "resuming": ["recovered", "failed"],
    "recovered": ["healthy", "degraded", "failed"],
}

STATUS_LABELS: dict[str, str] = {
    "healthy": "在线",
    "degraded": "降级",
    "failed": "失败",
    "resuming": "自愈中",
    "recovered": "已恢复",
}


class ChannelStateMachine:
    """通道 5 态机的薄包装。所有真正的迁移都走
    :func:`itops.common.state.apply_transition`，确保 ``channels.status``
    与 ``state_log`` 强一致。
    """

    def __init__(
        self, transition_table: Mapping[str, list[str]] | None = None
    ) -> None:
        self._table: Mapping[str, list[str]] = (
            transition_table if transition_table is not None else CHANNEL_TRANSITIONS
        )

    @property
    def table(self) -> Mapping[str, list[str]]:
        return self._table

    def can_transition(self, from_state: str, to_state: str) -> bool:
        return to_state in self._table.get(from_state, ())

    def require_transition(self, from_state: str, to_state: str) -> None:
        """非法迁移抛 :class:`StateTransitionError`（不写库）。"""

        from itops.common.state import StateGuard  # noqa: WPS433

        StateGuard.verify_transition(
            entity="channel",
            entity_id=0,  # placeholder; apply_transition re-checks real id
            from_state=from_state,
            to_state=to_state,
            transition_table=self._table,
        )

    def apply(
        self,
        entity_id: int,
        from_state: str,
        to_state: str,
        actor: str = "probe",
        reason: str = "",
    ) -> None:
        """校验 + 落库（``channels.status`` + ``state_log``）。"""

        from itops.common.state import apply_transition  # noqa: WPS433

        apply_transition(
            entity="channel",
            entity_id=entity_id,
            from_state=from_state,
            to_state=to_state,
            transition_table=self._table,
            actor=actor,
            reason=reason,
        )

    def recover(
        self,
        entity_id: int,
        actor: str = "resume",
        reason: str = "",
    ) -> str | None:
        """Specialised ``resuming → recovered`` transition that publishes
        a cross-product ``ticket.ack`` event so the P1 ticket state
        machine can advance any related ticket to ``acknowledged``.

        Returns the published event name (``"ticket.ack"``) on success,
        or ``None`` if the channel row could not be read (rare — the
        state machine has already validated the id by the time we
        reach this branch).
        """

        self.apply(
            entity_id=entity_id,
            from_state="resuming",
            to_state="recovered",
            actor=actor,
            reason=reason,
        )

        from sqlmodel import Session

        from itops.common.db import Channel, get_engine
        from itops.common.events import event_bus

        eng = get_engine()
        with Session(eng) as session:
            row = session.get(Channel, entity_id)
            if row is None:
                return None
            channel_id = row.channel_id
            vendor = row.vendor

        payload = {
            "channel_pk": entity_id,
            "channel_id": channel_id,
            "vendor": vendor,
            "actor": actor,
            "reason": reason,
        }
        event_bus.publish("ticket.ack", payload)
        return "ticket.ack"


__all__ = ["CHANNEL_TRANSITIONS", "STATUS_LABELS", "ChannelStateMachine"]
