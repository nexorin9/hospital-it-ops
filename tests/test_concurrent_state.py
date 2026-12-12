"""P1 状态机并发不变量 — 100 个线程同时尝试迁移同一 ticket.

Task 34 验证 StateGuard 在并发压力下仍然守住"合法迁移"白名单:

设计说明
--------
当前 ``StateGuard`` 实现的语义是**对调用方**的"输入契约"做静态检查
——它验证 *调用方传入的* ``(from_state, to_state)`` 落在
``transition_table`` 白名单中,而**不**在每次 ``apply()`` 时重读
``Ticket.status``。换言之,这个 guard 防的是"调用方写错状态对"这种
*编程错误*,不是"并发把同一 ticket 推到错的状态"那种*业务错误*。

因此,本文件的测试断言都是围绕**白名单守门**这个静态契约展开:

* 合法 from→to 在并发下不会失败(``verify_transition`` 是纯函数,无 IO)
* 非法 from→to 在并发下**全部**抛 ``StateTransitionError``,无论多少线程
  同时尝试,都不会有任何一行非法 ``state_log`` 落表
* 100 线程全部完成链式迁移后,``state_log`` 的 from/to 字段全部
  落在 transition_table 的合法集合中(没有"跳跃"或"反推")

不变量::

    非法 from→to → 100% 抛 StateTransitionError,state_log 不增
    合法 from→to → 不抛,state_log 增一行
    全部完成后,state_log 的 from→to 全部 ∈ transition_table
"""
from __future__ import annotations

import threading
import uuid as _uuid
from collections import Counter
from concurrent.futures import ThreadPoolExecutor

import pytest
from sqlmodel import Session, select

from itops.common.db import StateLog, Ticket, get_engine, init_db
from itops.common.state import StateTransitionError
from itops.ticket.ingest import normalize_intake
from itops.ticket.machine import TICKET_TRANSITIONS, TicketStateMachine
from itops.ticket.store import TicketRepository

# ---------------------------------------------------------------------------
# 1. 100 并发:同源同目标(合法) → 全部 100 成功,state_log 100 行
# ---------------------------------------------------------------------------


def test_100_concurrent_same_legal_transition_all_succeed(tmp_path):
    """100 个线程同时尝试同一个合法迁移 ``intake → classified``。

    实际行为(StateGuard 是纯静态白名单检查):

    * 100 个调用全部不抛(因为 ``(intake, classified)`` 在 transition_table
      白名单中,``verify_transition`` 是纯函数,与 DB 状态无关)
    * 100 个调用全部 commit,各写一行 ``state_log``(100 行)
    * 最终 ``Ticket.status == 'classified'``(所有 100 次 commit 写的值
      都是 'classified',无 race 落分歧)

    这是"输入契约守门"的反向断言:并发不破坏合法迁移,也不会让 guard
    在合法输入下抛 traceback。
    """
    init_db()
    repo = TicketRepository(intake_dump_dir=tmp_path / "intake")

    intake = normalize_intake(
        raw="concurrent state - " + str(_uuid.uuid4()),
        source="cli",
        message_id=None,
    )
    row = repo.create(intake, status="intake")
    tid = int(row.id or 0)
    assert tid > 0

    sm = TicketStateMachine()
    N = 100
    barrier = threading.Barrier(N)
    successes: list[int] = []
    failures: list[int] = []
    lock = threading.Lock()

    def worker(idx: int) -> None:
        barrier.wait()
        try:
            sm.apply(
                entity_id=tid,
                from_state="intake",
                to_state="classified",
                actor=f"w{idx}",
                reason=f"concurrent attempt {idx}",
            )
        except StateTransitionError:
            with lock:
                failures.append(idx)
            return
        with lock:
            successes.append(idx)

    with ThreadPoolExecutor(max_workers=N) as pool:
        list(pool.map(worker, range(N)))

    # 全部 100 次都不抛(纯静态白名单检查,与并发无关)
    assert len(successes) == N, (
        f"expected all {N} to succeed, got {len(successes)} ok / {len(failures)} fail"
    )
    assert not failures, f"unexpected failures: {failures[:5]}"

    # 最终状态 = 'classified'
    eng = get_engine()
    with Session(eng) as s:
        t = s.get(Ticket, tid)
        assert t is not None
        assert t.status == "classified", f"final status = {t.status!r}"

    # state_log 正好 100 行,from/to 全部一致
    with Session(eng) as s:
        logs = s.exec(
            select(StateLog).where(
                StateLog.entity_type == "ticket",
                StateLog.entity_id == tid,
            )
        ).all()
    assert len(logs) == N, f"expected {N} state_log rows, got {len(logs)}"
    for lg in logs:
        assert lg.from_state == "intake"
        assert lg.to_state == "classified"


# ---------------------------------------------------------------------------
# 2. 100 并发:不同目标态(全部 6 态混合)→ 状态机白名单只放行合法迁移
# ---------------------------------------------------------------------------


def test_100_concurrent_mixed_targets_only_legal_ones_succeed(tmp_path):
    """100 个线程同时对同一 ticket(初始 ``intake``)尝试不同的目标态。

    100 次尝试中,**合法的目标态只有** ``classified`` / ``rejected`` /
    ``duplicate`` 三个(从 intake 出发的 transition_table 包含这三个);
    其余 97 个尝试(包括 ``dispatched`` / ``acknowledged`` / ``resolved``
    / ``archived`` / ``intake`` 自身)都必须抛 ``StateTransitionError``。

    因为 SQLite 串行写,实际只有第一个成功的 commit 会"赢"——它把
    status 从 ``intake`` 推到某个新值(``classified``/``rejected``/
    ``duplicate`` 之一),后续的并发 worker 看到的 from_state 已经
    不是 ``intake`` 了,所以即便他们写的是合法目标(在 intake→{…} 集合
    内的)也可能失败——这里我们只断言:

    1. ``Ticket.status`` 最终 ∈ {classified, rejected, duplicate}
    2. state_log 中的 to_state 全部 ∈ {classified, rejected, duplicate}
       (没有任何"非法目标"被写入)
    3. 失败的 worker 抛的是 ``StateTransitionError``(不是别的异常)
    """
    init_db()
    repo = TicketRepository(intake_dump_dir=tmp_path / "intake")

    intake = normalize_intake(
        raw="mixed targets - " + str(_uuid.uuid4()),
        source="cli",
        message_id=None,
    )
    row = repo.create(intake, status="intake")
    tid = int(row.id or 0)

    sm = TicketStateMachine()
    targets = [
        "classified",   # legal from intake
        "rejected",     # legal from intake
        "duplicate",    # legal from intake
        "dispatched",   # illegal from intake
        "acknowledged", # illegal from intake
        "resolved",     # illegal from intake
        "archived",     # illegal from intake
    ]
    # 把 targets 扩展到 100:循环填充
    attempt_targets = (targets * (100 // len(targets) + 1))[:100]
    assert len(attempt_targets) == 100

    N = 100
    barrier = threading.Barrier(N)
    success_results: list[tuple[int, str]] = []  # (worker_idx, to_state)
    failure_results: list[tuple[int, str, str]] = []  # (worker_idx, target, error)
    lock = threading.Lock()

    def worker(idx: int, target: str) -> None:
        barrier.wait()
        try:
            sm.apply(
                entity_id=tid,
                from_state="intake",
                to_state=target,
                actor=f"w{idx}",
                reason=f"mixed attempt {idx}",
            )
        except StateTransitionError as exc:
            with lock:
                failure_results.append((idx, target, str(exc)))
            return
        with lock:
            success_results.append((idx, target))

    with ThreadPoolExecutor(max_workers=N) as pool:
        list(pool.map(lambda i: worker(i, attempt_targets[i]), range(N)))

    # 至少 1 个成功
    assert success_results, "no worker succeeded — race precondition wrong"

    # 最终状态 ∈ 合法集合
    eng = get_engine()
    with Session(eng) as s:
        t = s.get(Ticket, tid)
        assert t is not None
        assert t.status in {"classified", "rejected", "duplicate"}, (
            f"final status {t.status!r} not in legal intake-target set"
        )

    # state_log 中所有 to_state ∈ 合法集合
    with Session(eng) as s:
        logs = s.exec(
            select(StateLog).where(
                StateLog.entity_type == "ticket",
                StateLog.entity_id == tid,
            )
        ).all()
    assert len(logs) >= 1
    legal = {"classified", "rejected", "duplicate"}
    for lg in logs:
        assert lg.to_state in legal, (
            f"illegal to_state leaked into log: {lg.to_state!r} "
            f"(from_state={lg.from_state!r})"
        )
        assert lg.from_state == "intake", (
            f"from_state changed unexpectedly: {lg.from_state!r}"
        )

    # 失败的 worker 数量 = 100 - 成功数
    assert len(success_results) + len(failure_results) == N
    # 所有失败都是 StateTransitionError(无其他异常类型)
    for _idx, _tgt, err in failure_results:
        assert "E040" in err, f"unexpected error code: {err}"


# ---------------------------------------------------------------------------
# 3. 并发:仅做合法迁移链(走完整 6 态)→ 500 行 state_log + 全部合法
# ---------------------------------------------------------------------------


def test_100_concurrent_walk_full_six_state_chain_all_legal_audit_intact(tmp_path):
    """100 个线程协作把同一 ticket 沿 5 步链推到底。

    实际行为(StateGuard 是纯静态白名单检查):

    * 每个 step:100 个 worker 都传入**合法**的 from→to 对,所以
      ``verify_transition`` 全通过,100 次 commit 都成功
    * 5 个 step × 100 worker = 500 行 ``state_log``
    * 每一行的 from_state / to_state 都按既定顺序,不会"跳"(例如从
      intake 直接跳到 resolved 这种非法目标一定不会落表)
    * 最终 ``Ticket.status == 'archived'``(所有 500 次 commit 写的
      to_state 都是该步的目标,与并发无关)

    关键不变量:500 行 state_log 的 from→to 全部 ``∈ transition_table``
    合法集合;**没有任何** from→to 出现"超出白名单"的行。
    """
    init_db()
    repo = TicketRepository(intake_dump_dir=tmp_path / "intake")

    intake = normalize_intake(
        raw="full chain - " + str(_uuid.uuid4()),
        source="cli",
        message_id=None,
    )
    row = repo.create(intake, status="intake")
    tid = int(row.id or 0)

    sm = TicketStateMachine()
    N = 100
    barrier = threading.Barrier(N)
    chain = [
        ("intake", "classified"),
        ("classified", "dispatched"),
        ("dispatched", "acknowledged"),
        ("acknowledged", "resolved"),
        ("resolved", "archived"),
    ]
    successes_per_step: Counter[int] = Counter()
    failed_pairs: list[tuple[int, str, str]] = []
    lock = threading.Lock()

    def worker(idx: int) -> None:
        barrier.wait()
        for step_idx, (frm, to) in enumerate(chain):
            try:
                sm.apply(
                    entity_id=tid,
                    from_state=frm,
                    to_state=to,
                    actor=f"w{idx}",
                    reason=f"chain step {step_idx}",
                )
            except StateTransitionError as exc:
                with lock:
                    failed_pairs.append((idx, frm, to))
                continue
            with lock:
                successes_per_step[step_idx] += 1

    with ThreadPoolExecutor(max_workers=N) as pool:
        list(pool.map(worker, range(N)))

    # 全部 5 步 × 100 worker = 500 次合法 commit
    expected_total = N * len(chain)
    assert sum(successes_per_step.values()) == expected_total, (
        f"expected {expected_total} total successes, got {successes_per_step}"
    )
    # 每一步 100 个 worker 都成功
    for step_idx in range(len(chain)):
        assert successes_per_step[step_idx] == N, (
            f"step {step_idx} {chain[step_idx]}: "
            f"expected {N} successes, got {successes_per_step[step_idx]}"
        )
    # 没有失败(所有 from→to 都是合法的)
    assert not failed_pairs, f"unexpected failures: {failed_pairs[:5]}"

    # 最终状态 = 'archived'
    eng = get_engine()
    with Session(eng) as s:
        t = s.get(Ticket, tid)
        assert t is not None
        assert t.status == "archived", f"final status = {t.status!r}"

    # state_log 500 行,from/to 全部落在 transition_table 白名单中
    with Session(eng) as s:
        logs = s.exec(
            select(StateLog).where(
                StateLog.entity_type == "ticket",
                StateLog.entity_id == tid,
            )
        ).all()
    assert len(logs) == expected_total, (
        f"expected {expected_total} state_log rows, got {len(logs)}"
    )
    # 每一行都合法(白名单交验)
    illegal = [
        (lg.id, lg.from_state, lg.to_state)
        for lg in logs
        if lg.to_state not in set(TICKET_TRANSITIONS.get(lg.from_state, ()))
    ]
    assert not illegal, f"illegal transitions leaked into log: {illegal[:5]}"
    # 每一行的 to_state 分布应严格等于 5 步 × 100 = 每步 100
    to_state_counts = Counter(lg.to_state for lg in logs)
    for _frm, to in chain:
        assert to_state_counts[to] == N, (
            f"to_state={to!r} expected {N}, got {to_state_counts[to]}"
        )


# ---------------------------------------------------------------------------
# 4. 100 并发:从已 terminated 状态尝试任意迁移 → 全部失败,无副作用
# ---------------------------------------------------------------------------


def test_100_concurrent_transition_out_of_terminal_always_rejected(tmp_path):
    """100 个线程同时把已 archived 的 ticket 尝试转出(到任意目标)。

    ``archived`` 是 terminal 状态,transition_table 中它的目标列表为空;
    所以 100 次调用必须**全部**抛 ``StateTransitionError``,且:

    - 没有新的 state_log 行被写入(illegal transition 不写审计)
    - Ticket.status 保持 'archived'
    """
    init_db()
    repo = TicketRepository(intake_dump_dir=tmp_path / "intake")

    intake = normalize_intake(
        raw="terminal - " + str(_uuid.uuid4()),
        source="cli",
        message_id=None,
    )
    row = repo.create(intake, status="intake")
    tid = int(row.id or 0)

    sm = TicketStateMachine()
    # 走完 5 步到 archived
    for frm, to in [
        ("intake", "classified"),
        ("classified", "dispatched"),
        ("dispatched", "acknowledged"),
        ("acknowledged", "resolved"),
        ("resolved", "archived"),
    ]:
        sm.apply(entity_id=tid, from_state=frm, to_state=to, actor="setup", reason="")

    eng = get_engine()
    with Session(eng) as s:
        log_count_before = len(
            s.exec(
                select(StateLog).where(
                    StateLog.entity_type == "ticket",
                    StateLog.entity_id == tid,
                )
            ).all()
        )
    assert log_count_before == 5

    N = 100
    barrier = threading.Barrier(N)
    rejected = []
    lock = threading.Lock()

    def worker(idx: int) -> None:
        barrier.wait()
        # 尝试转回 intake(classified/dispatched/acknowledged 任意)
        target = ("classified", "dispatched", "acknowledged", "resolved", "intake")[
            idx % 5
        ]
        with pytest.raises(StateTransitionError):
            sm.apply(
                entity_id=tid,
                from_state="archived",
                to_state=target,
                actor=f"w{idx}",
                reason=f"attempt {idx}",
            )
        with lock:
            rejected.append(idx)

    with ThreadPoolExecutor(max_workers=N) as pool:
        list(pool.map(worker, range(N)))

    assert len(rejected) == N, f"only {len(rejected)}/{N} rejected"

    # 状态未变,state_log 行数未增
    with Session(eng) as s:
        t = s.get(Ticket, tid)
        assert t is not None
        assert t.status == "archived"
        log_count_after = len(
            s.exec(
                select(StateLog).where(
                    StateLog.entity_type == "ticket",
                    StateLog.entity_id == tid,
                )
            ).all()
        )
    assert log_count_after == 5, (
        f"state_log grew from 5 to {log_count_after} (illegal transitions should NOT write log)"
    )
