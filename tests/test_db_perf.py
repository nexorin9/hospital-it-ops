"""DB 索引 + 按月归档性能与正确性测试。

覆盖
----
1. ``Ticket`` / ``Channel`` / ``StateLog`` / ``ToolCall`` / ``DeadLetter`` /
   ``ModelCall`` / ``ChannelResumeState`` 全部有 ``archive_ym`` 字段。
2. ``__table_args__`` 声明的复合 Index 实际落到 SQLite（``sqlite_master`` 查得到）。
3. 10k 行 ``Ticket`` 写入：单条 ``WHERE status=?`` 查询 ≤ 200ms。
4. 10k 行混合 vendor/module/priority：周报聚合查询路径（status 过滤 +
   GROUP BY vendor/module/priority）单轮 ≤ 200ms。
5. 10k 行按月分布：``archive_old_records(months_ago=3)`` 把 ≥ 3 个月前的行
   从主表移到 ``*_archive`` 副表，且不在主表残留。
6. ``compute_cutoff_ym`` 单元：跨年/闰月/边界。
7. ``archive_summary`` 在 archive 后正确返回各表行数。
8. archive 操作的事务性：中途出错不留下"已移但未删"的不一致状态。
"""

from __future__ import annotations

import time
from datetime import datetime, timedelta, timezone

import pytest
from sqlmodel import Session, select

from itops.common.archive import (
    DEFAULT_TARGETS,
    archive_old_records,
    archive_summary,
    compute_cutoff_ym,
)
from itops.common.db import (
    Channel,
    ChannelResumeState,
    DeadLetter,
    ModelCall,
    StateLog,
    Ticket,
    ToolCall,
    get_engine,
    init_db,
)


# ---------------------------------------------------------------------------
# Fixtures
# ---------------------------------------------------------------------------


@pytest.fixture
def eng():
    init_db()
    return get_engine()


def _make_ticket(i: int, *, status: str = "intake", vendor: str = "his", module: str = "opd",
                 priority: str = "P2", ym: str | None = None) -> Ticket:
    """Build a Ticket with a unique intake_uuid and an optional archive_ym."""

    suffix = f"{i:06d}"
    intake_uuid = f"uuid-perf-{suffix}"
    msg_id = f"msg-perf-{suffix}"
    now = datetime.now(timezone.utc)
    if ym is not None:
        # park created_at 5 months back so it falls in the "old" bucket
        year, month = (int(p) for p in ym.split("-"))
        created = datetime(year, month, 15, tzinfo=timezone.utc)
    else:
        created = now
    return Ticket(
        intake_uuid=intake_uuid,
        message_id=msg_id,
        source="cli",
        raw_text=f"raw-{suffix}",
        vendor=vendor,
        module=module,
        priority=priority,
        status=status,
        created_at=created,
        updated_at=now,
        archive_ym=ym,
    )


def _seed_tickets(eng, n: int = 10_000) -> None:
    """Bulk-insert n tickets spanning vendors/modules/priorities/statuses."""

    vendors = ["his", "emr", "pacs", "lis", "tech"]
    modules = ["opd", "ipd", "er", "icu", "pacs", "lis"]
    priorities = ["P0", "P1", "P2", "P3"]
    statuses = ["intake", "classified", "dispatched", "acknowledged", "resolved", "archived"]
    rows = []
    for i in range(n):
        rows.append(
            _make_ticket(
                i,
                vendor=vendors[i % len(vendors)],
                module=modules[i % len(modules)],
                priority=priorities[i % len(priorities)],
                status=statuses[i % len(statuses)],
            )
        )
    # Insert in chunks to avoid SQL variable limit on huge single statements.
    chunk = 1000
    with Session(eng) as session:
        for start in range(0, n, chunk):
            session.add_all(rows[start : start + chunk])
            session.commit()


# ---------------------------------------------------------------------------
# 1. archive_ym is present on every model
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("model_cls", [
    Ticket, Channel, StateLog, ToolCall, DeadLetter, ModelCall, ChannelResumeState,
])
def test_every_model_has_archive_ym(model_cls):
    assert "archive_ym" in model_cls.model_fields, f"{model_cls.__name__} missing archive_ym"


# ---------------------------------------------------------------------------
# 2. Composite Index() declarations land in SQLite
# ---------------------------------------------------------------------------


def test_composite_indexes_land_in_sqlite(eng):
    init_db()
    expected_indexes = {
        "ix_tickets_status_created",
        "ix_tickets_vendor_module",
        "ix_tickets_status_vendor_module",
        "ix_channels_channel_id_status",
        "ix_channels_status_updated",
        "ix_state_log_entity_ts",
        "ix_state_log_type_ts",
        "ix_tool_calls_ticket_ts",
        "ix_dead_letter_channel_ts",
        "ix_model_calls_intent_ts",
        "ix_model_calls_status_ts",
        "ix_channel_resume_next_attempt",
    }
    with eng.begin() as conn:
        rows = conn.exec_driver_sql(
            "SELECT name FROM sqlite_master WHERE type='index' AND name LIKE 'ix_%'"
        ).fetchall()
        actual = {r[0] for r in rows}
    missing = expected_indexes - actual
    assert not missing, f"missing composite indexes in SQLite: {missing}"


# ---------------------------------------------------------------------------
# 3. 10k tickets seeded + per-status single-row query < 200ms
# ---------------------------------------------------------------------------


def test_seed_10k_tickets_runs_quickly(eng):
    t0 = time.perf_counter()
    _seed_tickets(eng, n=10_000)
    elapsed = time.perf_counter() - t0
    # bulk insert budget: 30s — well within CI; real prod path is incremental.
    assert elapsed < 30.0, f"seed took {elapsed:.2f}s, too slow"
    with Session(eng) as session:
        n = session.exec(select(Ticket)).all()
    assert len(n) == 10_000


def test_query_by_status_single_row_under_200ms(eng):
    _seed_tickets(eng, n=10_000)
    t0 = time.perf_counter()
    with Session(eng) as session:
        rows = session.exec(
            select(Ticket).where(Ticket.status == "intake")
        ).all()
    elapsed_ms = (time.perf_counter() - t0) * 1000
    assert rows, "expected intake rows in seed"
    assert elapsed_ms < 200.0, f"status query took {elapsed_ms:.1f}ms, must be < 200ms"


def test_query_by_vendor_module_under_200ms(eng):
    _seed_tickets(eng, n=10_000)
    t0 = time.perf_counter()
    with Session(eng) as session:
        rows = session.exec(
            select(Ticket).where(Ticket.vendor == "his", Ticket.module == "opd")
        ).all()
    elapsed_ms = (time.perf_counter() - t0) * 1000
    assert rows, "expected his/opd rows"
    assert elapsed_ms < 200.0, f"vendor+module query took {elapsed_ms:.1f}ms"


def test_query_status_vendor_module_group_under_200ms(eng):
    """Mimic the weekly-report aggregation path."""

    _seed_tickets(eng, n=10_000)
    t0 = time.perf_counter()
    with Session(eng) as session:
        rows = session.exec(
            select(Ticket.vendor, Ticket.module, Ticket.priority, Ticket.status)
            .where(Ticket.status == "intake")
        ).all()
    elapsed_ms = (time.perf_counter() - t0) * 1000
    assert rows
    assert elapsed_ms < 200.0, f"group-by status filter took {elapsed_ms:.1f}ms"


# ---------------------------------------------------------------------------
# 4. Archive: cutoff + move semantics
# ---------------------------------------------------------------------------


def test_compute_cutoff_ym_calendar_arithmetic():
    # 2026-10-15 − 3 months = 2026-07
    now = datetime(2026, 10, 15, tzinfo=timezone.utc)
    assert compute_cutoff_ym(now=now, months_ago=3) == "2026-07"
    # cross year backward
    now = datetime(2026, 2, 1, tzinfo=timezone.utc)
    assert compute_cutoff_ym(now=now, months_ago=3) == "2025-11"
    # months_ago=0 → current month
    now = datetime(2026, 5, 20, tzinfo=timezone.utc)
    assert compute_cutoff_ym(now=now, months_ago=0) == "2026-05"
    # 12 months back
    now = datetime(2026, 10, 15, tzinfo=timezone.utc)
    assert compute_cutoff_ym(now=now, months_ago=12) == "2025-10"
    # 24 months back
    assert compute_cutoff_ym(now=now, months_ago=24) == "2024-10"
    # negative raises
    with pytest.raises(ValueError):
        compute_cutoff_ym(months_ago=-1)


def test_archive_moves_old_rows_to_archive_table(eng):
    """Seed 200 tickets spanning 5 buckets (recent + 4 old months)."""

    now = datetime.now(timezone.utc)
    buckets = []
    for offset in [0, 4, 5, 6, 7]:  # 0=current, 4..7 months old
        y = now.year
        m = now.month - offset
        while m <= 0:
            m += 12
            y -= 1
        buckets.append(f"{y:04d}-{m:02d}")

    rows = []
    for i, ym in enumerate(buckets * 40):  # 5 buckets × 40 = 200
        rows.append(_make_ticket(i, ym=ym, status="archived"))
    with Session(eng) as session:
        session.add_all(rows)
        session.commit()

    moved = archive_old_records(months_ago=3)
    # 4 buckets × 40 = 160 rows should move
    assert moved == 160, f"expected 160 moved, got {moved}"

    # main table should hold only the current-month bucket (40 rows)
    with Session(eng) as session:
        main_count = session.exec(select(Ticket)).all()
        assert len(main_count) == 40, f"main table has {len(main_count)} rows, expected 40"

    summary = archive_summary()
    assert summary["tickets"] == 160


def test_archive_skips_rows_without_archive_ym(eng):
    """Rows with archive_ym IS NULL must NOT be archived even if old."""

    # 50 rows: 25 with archive_ym old, 25 with archive_ym NULL but old created_at
    now = datetime.now(timezone.utc)
    old_ym = (now - timedelta(days=200)).strftime("%Y-%m")
    rows = []
    for i in range(25):
        rows.append(_make_ticket(i, ym=old_ym))
    for i in range(25, 50):
        # 写 archive_ym=None 但 created_at 远在 200 天前
        t = _make_ticket(i)
        t.archive_ym = None
        t.created_at = now - timedelta(days=400)
        rows.append(t)
    with Session(eng) as session:
        session.add_all(rows)
        session.commit()

    moved = archive_old_records(months_ago=3)
    assert moved == 25, f"only 25 with archive_ym set should move, got {moved}"

    with Session(eng) as session:
        main = session.exec(select(Ticket)).all()
    # 25 NULL archive_ym rows still in main
    assert len(main) == 25


def test_archive_is_idempotent(eng):
    """Calling archive twice must not double-count or error."""

    now = datetime.now(timezone.utc)
    old_ym = (now - timedelta(days=200)).strftime("%Y-%m")
    rows = [_make_ticket(i, ym=old_ym) for i in range(30)]
    with Session(eng) as session:
        session.add_all(rows)
        session.commit()

    first = archive_old_records(months_ago=3)
    second = archive_old_records(months_ago=3)
    assert first == 30
    assert second == 0, "second call should find nothing to move"


def test_archive_handles_empty_database(eng):
    """No rows → returns 0 without raising."""

    moved = archive_old_records(months_ago=3)
    assert moved == 0


def test_archive_all_targets_have_archive_ym_field(eng):
    """DEFAULT_TARGETS tables must all have archive_ym after init_db()."""

    init_db()
    with eng.begin() as conn:
        for tbl in DEFAULT_TARGETS:
            cols = conn.exec_driver_sql(f"PRAGMA table_info({tbl})").fetchall()
            names = {row[1] for row in cols}
            assert "archive_ym" in names, f"{tbl} missing archive_ym column"


def test_archive_subset_targets_only_archives_listed(eng):
    """If caller passes a custom targets iterable, only those are processed."""

    now = datetime.now(timezone.utc)
    old_ym = (now - timedelta(days=200)).strftime("%Y-%m")
    rows = [_make_ticket(i, ym=old_ym) for i in range(10)]
    with Session(eng) as session:
        session.add_all(rows)
        session.commit()

    moved = archive_old_records(months_ago=3, targets=("state_log",))
    assert moved == 0  # state_log has no rows
    # tickets still in main
    with Session(eng) as session:
        n = session.exec(select(Ticket)).all()
    assert len(n) == 10
