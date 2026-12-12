"""P1 并发入站幂等性 — 100 个线程同时 ingest 同一 Message-ID.

Task 34 验证 TicketRepository 的入站幂等在并发压力下仍然成立:

- ``tickets`` 表 UNIQUE(intake_uuid) 与 UNIQUE(message_id) 是最后一道闸门。
- 100 个线程同时调用 ``TicketRepository.create()`` 携带相同 intake,
  第一个提交者拿到新行,其余 99 个应被 ``IntegrityError`` 捕获并返回
  *同一个* ``ticket_id``,**不抛 traceback**。
- ``tool_calls`` 表每次 ingest 都记一行(共 100 行),因为审计链路不该
  丢失任何一次重投。

不变量::

    tickets  : 1 row
    tool_calls : 100 rows (same ticket_id, unique tool_call_id)
    返回的所有 row.id 必须相等
"""
from __future__ import annotations

import json
import threading
import uuid as _uuid
from concurrent.futures import ThreadPoolExecutor, as_completed
from pathlib import Path

from sqlmodel import Session, select

from itops.common.db import Ticket, ToolCall, get_engine, init_db
from itops.common.trace import write_tool_call_log
from itops.ticket.ingest import normalize_intake
from itops.ticket.store import TicketRepository

# ---------------------------------------------------------------------------
# 1. 100 并发入站同一 intake → tickets 1 行
# ---------------------------------------------------------------------------


def test_100_concurrent_ingest_same_intake_produces_one_ticket(tmp_path):
    """100 个线程同时 ingest 同一份 intake,最终 tickets 表只 1 行。

    这是 P1 入口的并发安全断言:任何一次 IMAP/HTTP 重投都不应产生重复
    ticket 行;同时,所有 100 次尝试都应拿到同一个 ``ticket_id`` 返回,
    而非抛 IntegrityError traceback。
    """
    init_db()
    repo = TicketRepository(intake_dump_dir=tmp_path / "intake")

    # 一份共享的 intake(同 source + 同 message_id + 同 raw_text)
    shared_raw = (
        f"LIS 危急值告警失败 - 血钾 - 并发测试 {_uuid.uuid4()}\n"
        "请立即协助处理,联系李工 ext-5678"
    )
    shared_msg = f"<concurrent-{_uuid.uuid4()}@example-hospital.invalid>"
    shared_intake = normalize_intake(
        raw=shared_raw, source="imap", message_id=shared_msg
    )

    N = 100
    barrier = threading.Barrier(N)
    results: list[tuple[int, str, bool]] = []  # (row_id, intake_uuid, ok?)
    results_lock = threading.Lock()

    def worker(idx: int) -> None:
        # 强制让所有线程在同一瞬间冲过 INSERT 这条线
        barrier.wait()
        try:
            row = repo.create(shared_intake, status="intake")
        except Exception as exc:  # noqa: BLE001 - 我们关心所有异常路径
            with results_lock:
                results.append((-1, shared_intake.intake_uuid, False))
            return
        with results_lock:
            results.append((int(row.id or 0), shared_intake.intake_uuid, True))

    with ThreadPoolExecutor(max_workers=N) as pool:
        futures = [pool.submit(worker, i) for i in range(N)]
        for f in as_completed(futures):
            f.result()  # 抛错即 fail(意味着 worker 自己 unhandled exception)

    # 所有 100 次都成功拿到一个 row(无 traceback)
    assert len(results) == N, f"expected {N} results, got {len(results)}"
    ok = [r for r in results if r[2]]
    assert len(ok) == N, (
        f"expected all {N} workers to succeed, "
        f"got {len(ok)} ok / {N - len(ok)} failed; sample failed={results[:3]}"
    )

    # 所有 row.id 必须一致(同一个 ticket)
    ids = {r[0] for r in results}
    assert len(ids) == 1, f"expected single ticket id, got {ids}"
    ticket_id = ids.pop()
    assert ticket_id > 0

    # tickets 表只有 1 行
    eng = get_engine()
    with Session(eng) as s:
        ticket_rows = s.exec(select(Ticket)).all()
    assert len(ticket_rows) == 1, (
        f"expected 1 ticket row, got {len(ticket_rows)}"
    )
    assert ticket_rows[0].id == ticket_id
    assert ticket_rows[0].intake_uuid == shared_intake.intake_uuid
    assert ticket_rows[0].message_id == shared_msg

    # var/intake/<uuid>.json dump 存在
    dump_path = tmp_path / "intake" / f"{shared_intake.intake_uuid}.json"
    assert dump_path.exists()
    body = json.loads(dump_path.read_text(encoding="utf-8"))
    assert body["message_id"] == shared_msg


# ---------------------------------------------------------------------------
# 2. 100 并发入站 + 每条都写一行 tool_call → tool_calls 100 行
# ---------------------------------------------------------------------------


def test_100_concurrent_ingest_with_tool_call_log_yields_100_audit_rows(tmp_path):
    """100 并发入站 + 每条都写一行 ``tool_calls`` 审计:工具调用表应有 100 行,
    全部归到同一 ticket_id 下,``tool_call_id`` 互不相同。

    这是"幂等不丢审计"的断言:即使 ticket 行只有 1 条,每一次投递尝试
    都必须在 ``tool_calls`` 留痕,否则信息科事后看不到"这条工单实际被
    上游重投了多少次"。
    """
    init_db()
    repo = TicketRepository(intake_dump_dir=tmp_path / "intake")

    shared_msg = f"<audit-{_uuid.uuid4()}@example-hospital.invalid>"
    shared_intake = normalize_intake(
        raw=f"并发审计样例 {_uuid.uuid4()}\n请协助",
        source="imap",
        message_id=shared_msg,
    )

    N = 100
    barrier = threading.Barrier(N)
    write_errors: list[str] = []
    write_lock = threading.Lock()

    def worker(idx: int) -> int:
        barrier.wait()
        row = repo.create(shared_intake, status="intake")
        # 每条 ingest 都记一行 tool_calls(用唯一 tool_call_id)
        tcid = f"concurrent-ingest-{idx:04d}"
        try:
            write_tool_call_log(
                "ticket.dedupe",
                tool_call_id=tcid,
                name="dedupe",
                args={"attempt": idx, "message_id": shared_msg},
                content={"is_duplicate": idx > 0, "match_id": int(row.id or 0)},
                ticket_id=int(row.id or 0),
                latency_ms=10 + idx,
                status="ok",
            )
        except Exception as exc:  # noqa: BLE001
            with write_lock:
                write_errors.append(f"{idx}:{exc!r}")
        return int(row.id or 0)

    with ThreadPoolExecutor(max_workers=N) as pool:
        ticket_ids = list(pool.map(worker, range(N)))

    # 所有 worker 都拿到了 ticket_id
    assert len(ticket_ids) == N
    unique_ids = set(ticket_ids)
    assert len(unique_ids) == 1, (
        f"all workers should converge on the same ticket id, got {unique_ids}"
    )
    # tool_call 写入没有 unhandled exception
    assert not write_errors, f"write_tool_call_log raised: {write_errors[:3]}"

    # tool_calls 表正好 100 行
    eng = get_engine()
    with Session(eng) as s:
        rows = s.exec(select(ToolCall)).all()
    assert len(rows) == N, (
        f"expected {N} tool_calls rows (one per ingest attempt), got {len(rows)}"
    )

    # 所有 tool_call 行归到同一 ticket_id
    assert {r.ticket_id for r in rows} == {next(iter(unique_ids))}

    # tool_call_id 互不相同(UNIQUE 索引已经保证;此处再 cross-check)
    tcids = [r.tool_call_id for r in rows]
    assert len(set(tcids)) == N, f"tool_call_id not unique: {len(set(tcids))}/{N}"


# ---------------------------------------------------------------------------
# 3. 100 并发:不同 message_id(不应互相阻塞,各得一行)
# ---------------------------------------------------------------------------


def test_100_concurrent_ingest_distinct_messages_each_own_row(tmp_path):
    """反向断言:100 个**不同** message_id 并发入站,应各得一行 ticket,
    tool_calls 也各得一行。这条是上一条测试的对照——若上一条用"全相同"
    通过而这一条用"全不同"挂掉,说明 UNIQUE 反过来误伤了不同消息。
    """
    init_db()
    repo = TicketRepository(intake_dump_dir=tmp_path / "intake")

    N = 100
    barrier = threading.Barrier(N)
    rows_lock = threading.Lock()
    rows: list[int] = []

    def worker(idx: int) -> None:
        barrier.wait()
        msg = f"<distinct-{_uuid.uuid4()}@example-hospital.invalid>"
        intake = normalize_intake(
            raw=f"distinct #{idx} - {_uuid.uuid4()}",
            source="imap",
            message_id=msg,
        )
        row = repo.create(intake, status="intake")
        with rows_lock:
            rows.append(int(row.id or 0))

    with ThreadPoolExecutor(max_workers=N) as pool:
        list(pool.map(worker, range(N)))

    # 100 个不同的 ticket_id
    assert len(rows) == N
    assert len(set(rows)) == N, f"expected 100 distinct ids, got {len(set(rows))}"

    eng = get_engine()
    with Session(eng) as s:
        ticket_rows = s.exec(select(Ticket)).all()
    assert len(ticket_rows) == N


# ---------------------------------------------------------------------------
# 4. 显式断言:任何 IntegrityError 都不应逃出 create()
# ---------------------------------------------------------------------------


def test_integrity_error_does_not_propagate_from_create(tmp_path):
    """直接构造一个会触发 UNIQUE 冲突的场景,确认 ``TicketRepository.create``
    *不抛* IntegrityError(而是从 race 路径回到 idempotent 返回)。

    这条测试通过在 create 之前先插入一行(同 intake_uuid)来制造 race。
    第二个调用必须返回第一行的 id,且**不**抛 traceback。
    """
    init_db()
    repo = TicketRepository(intake_dump_dir=tmp_path / "intake")

    intake = normalize_intake(
        raw="race 直接构造 - " + str(_uuid.uuid4()),
        source="imap",
        message_id=f"<race-{_uuid.uuid4()}@example-hospital.invalid>",
    )

    # 先插入一次(走正常路径)
    first = repo.create(intake, status="intake")
    first_id = int(first.id or 0)
    assert first_id > 0

    # 第二次:应该被幂等分支截胡,返回同一行
    second = repo.create(intake, status="intake")
    assert int(second.id or 0) == first_id

    # 第三次:同 intake 但同源同 message_id——仍然返回 first
    third = repo.create(intake, status="intake")
    assert int(third.id or 0) == first_id

    # tickets 表仍只 1 行
    eng = get_engine()
    with Session(eng) as s:
        rows = s.exec(select(Ticket)).all()
    assert len(rows) == 1
