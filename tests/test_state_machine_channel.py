"""Channel 5 态机状态迁移合法性测试。

覆盖：

* 全部合法迁移（共 9 条：healthy→{degraded,failed}、degraded→{healthy,failed}、
  failed→{resuming}、resuming→{recovered,failed}、recovered→{healthy,degraded,failed}）
* 非法迁移抛 :class:`StateTransitionError`
* 状态机 apply 走 ``state_log`` 留痕
"""

from __future__ import annotations

import pytest

from itops.channel.machine import (
    CHANNEL_TRANSITIONS,
    ChannelStateMachine,
)
from itops.common.db import init_db
from itops.common.state import StateTransitionError


# ---------------------------------------------------------------------------
# 合法迁移穷举
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("from_state", "to_state"),
    [
        ("healthy", "degraded"),
        ("healthy", "failed"),
        ("degraded", "healthy"),
        ("degraded", "failed"),
        ("failed", "resuming"),
        ("resuming", "recovered"),
        ("resuming", "failed"),
        ("recovered", "healthy"),
        ("recovered", "degraded"),
        ("recovered", "failed"),
    ],
)
def test_legal_transitions(from_state, to_state):
    sm = ChannelStateMachine()
    assert sm.can_transition(from_state, to_state) is True
    sm.require_transition(from_state, to_state)  # 不应抛


# ---------------------------------------------------------------------------
# 非法迁移（覆盖典型错位）
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("from_state", "to_state"),
    [
        ("healthy", "resuming"),      # 跳级
        ("healthy", "recovered"),     # 跳级
        ("degraded", "resuming"),     # 跳级
        ("degraded", "recovered"),    # 跳级
        ("failed", "healthy"),        # 必须经 resuming → recovered → healthy
        ("failed", "degraded"),       # 同上
        ("resuming", "healthy"),      # 必须先 recovered
        ("recovered", "resuming"),    # recovered 走主循环
        ("healthy", "healthy"),       # 自环
        ("failed", "failed"),         # 自环（应在 repo 层短路）
    ],
)
def test_illegal_transitions(from_state, to_state):
    sm = ChannelStateMachine()
    assert sm.can_transition(from_state, to_state) is False
    with pytest.raises(StateTransitionError):
        sm.require_transition(from_state, to_state)


# ---------------------------------------------------------------------------
# 全迁移表完整性
# ---------------------------------------------------------------------------


def test_transition_table_is_complete():
    """5 态机的迁移表必须 5 状态齐全。"""

    assert set(CHANNEL_TRANSITIONS.keys()) == {
        "healthy",
        "degraded",
        "failed",
        "resuming",
        "recovered",
    }


def test_no_self_loops_in_table():
    """白名单不能含自环（自环在 store 层短路，但表里不应声明）。"""

    for src, dsts in CHANNEL_TRANSITIONS.items():
        assert src not in dsts, f"self-loop detected: {src} -> {src}"


# ---------------------------------------------------------------------------
# apply：实际写库 + 留痕
# ---------------------------------------------------------------------------


def test_apply_writes_state_log(isolated_db):
    init_db()
    from itops.channel.store import ChannelRepository

    repo = ChannelRepository()
    row = repo.upsert("pacs-his", status="healthy")

    sm = ChannelStateMachine()
    sm.apply(
        entity_id=row.id,
        from_state="healthy",
        to_state="degraded",
        actor="probe",
        reason="test single AE",
    )

    # 重新读
    row2 = repo.get_by_id(row.id)
    assert row2.status == "degraded"

    # state_log 至少一条迁移
    from itops.common.db import StateLog, get_engine
    from sqlmodel import Session, select

    eng = get_engine()
    with Session(eng) as session:
        logs = list(
            session.exec(
                select(StateLog).where(
                    StateLog.entity_type == "channel",
                    StateLog.entity_id == row.id,
                )
            ).all()
        )
    assert len(logs) == 1
    assert logs[0].from_state == "healthy"
    assert logs[0].to_state == "degraded"
    assert logs[0].actor == "probe"


def test_apply_rejects_illegal(isolated_db):
    init_db()
    from itops.channel.store import ChannelRepository

    repo = ChannelRepository()
    row = repo.upsert("emr-emr", status="failed")
    sm = ChannelStateMachine()
    with pytest.raises(StateTransitionError):
        sm.apply(
            entity_id=row.id,
            from_state="failed",
            to_state="healthy",  # 非法跳级
            actor="probe",
            reason="test illegal",
        )

    # 状态未变
    row2 = repo.get_by_id(row.id)
    assert row2.status == "failed"
