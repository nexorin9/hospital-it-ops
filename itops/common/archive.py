"""按月归档工具：把主表中 ``archive_ym < cutoff`` 的行复制到 ``*_archive`` 副表并从主表删除。

设计要点
--------
1. **真源是主表**：``*_archive`` 仅作冷存。归归档时**先复制**到 archive 表，**再删除**主表行，
   不在两者间出现行丢失（INSERT → DELETE 单事务内完成）。
2. **不动空 archive_ym**：未填 ``archive_ym`` 的行视为"当前活跃"——这覆盖了**冷启动期**和
   **早于本字段引入的旧行**两种场景，避免误归档。
3. **cutoff = "now YYYY-MM" - months_ago**：例如 2026-10-15 + months_ago=3 → cutoff="2026-07"。
   ``archive_ym`` 为字符串"2026-06"或更早的行被移走。
4. **不写新行时也写入 archive_ym**：本模块不主动 backfill 历史行的 ``archive_ym``；该列由
   写入路径（如 ``init_db`` 之外的其他代码）按需回填。如果 ``archive_ym IS NULL`` 的
   旧行需要归档，由调用方决定是否在移库前一次性 backfill。
5. **保留 archive 副表结构**：每个目标表对应一个 ``<tbl>_archive`` 副表，结构与主表一致
   （首建时 ``CREATE TABLE ... AS SELECT * FROM <tbl> WHERE 0`` 复制 schema）。
6. **不删 archive 副表**：本函数只追加不裁剪；冷存裁剪由人工或更上层运维决定。

调用方式
--------

```python
from itops.common.archive import archive_old_records

moved = archive_old_records(months_ago=3)  # 把 archive_ym < 3 个月前的行移走
print(f"moved {moved} rows")
```
"""

from __future__ import annotations

from datetime import datetime, timezone
from typing import Iterable, List

from sqlalchemy.engine import Engine

from itops.common.db import get_engine

# All main tables that carry an ``archive_ym`` column and have a corresponding
# ``*_archive`` sibling. Keep this list in sync with the SQLModel classes in
# :mod:`itops.common.db`.
DEFAULT_TARGETS: tuple[str, ...] = (
    "tickets",
    "channels",
    "state_log",
    "tool_calls",
    "dead_letter",
    "model_calls",
    "channel_resume_state",
)


def compute_cutoff_ym(now: datetime | None = None, months_ago: int = 3) -> str:
    """Return the YYYY-MM string ``months_ago`` calendar months before ``now``.

    Calendar arithmetic (not ``30 * months_ago`` days): 2026-10-15 with months_ago=3 → "2026-07".
    """

    if months_ago < 0:
        raise ValueError("months_ago must be >= 0")
    if now is None:
        now = datetime.now(timezone.utc)
    year = now.year
    month = now.month - months_ago
    while month <= 0:
        month += 12
        year -= 1
    return f"{year:04d}-{month:02d}"


def _ensure_archive_table(eng: Engine, tbl: str) -> None:
    """Create ``<tbl>_archive`` as a schema-only clone of ``<tbl>`` if missing."""

    with eng.begin() as conn:
        # ``WHERE 0`` ensures we copy the schema, not the data.
        conn.exec_driver_sql(
            f"CREATE TABLE IF NOT EXISTS {tbl}_archive AS SELECT * FROM {tbl} WHERE 0"
        )


def _archive_one_table(eng: Engine, tbl: str, cutoff_ym: str) -> int:
    """Move rows with ``archive_ym < cutoff_ym`` from ``<tbl>`` to ``<tbl>_archive``.

    Done in a single transaction:
        1. ``INSERT INTO <tbl>_archive SELECT * FROM <tbl> WHERE archive_ym < cutoff_ym``
        2. ``DELETE FROM <tbl> WHERE archive_ym < cutoff_ym``
    Returns rowcount moved.
    """

    _ensure_archive_table(eng, tbl)
    with eng.begin() as conn:
        # INSERT first, then DELETE — same transaction so no row is lost on failure.
        ins = conn.exec_driver_sql(
            f"INSERT INTO {tbl}_archive "
            f"SELECT * FROM {tbl} "
            f"WHERE archive_ym IS NOT NULL AND archive_ym < '{cutoff_ym}'"
        )
        moved = ins.rowcount or 0
        if moved:
            conn.exec_driver_sql(
                f"DELETE FROM {tbl} "
                f"WHERE archive_ym IS NOT NULL AND archive_ym < '{cutoff_ym}'"
            )
    return int(moved)


def archive_old_records(
    months_ago: int = 3,
    db_path: str | None = None,
    targets: Iterable[str] | None = None,
) -> int:
    """Move rows whose ``archive_ym < cutoff`` from main tables to ``*_archive`` siblings.

    Parameters
    ----------
    months_ago
        Calendar months back from now; rows with ``archive_ym`` strictly less
        than ``YYYY-MM(now - months_ago)`` are moved.
    db_path
        Optional SQLite path override. Defaults to ``DB_PATH`` env or ``var/state.sqlite``.
    targets
        Iterable of base table names to process. Defaults to :data:`DEFAULT_TARGETS`.

    Returns
    -------
    int
        Total rows moved across all target tables.
    """

    if months_ago < 0:
        raise ValueError("months_ago must be >= 0")
    cutoff_ym = compute_cutoff_ym(months_ago=months_ago)
    tbl_list: List[str] = list(targets) if targets is not None else list(DEFAULT_TARGETS)
    eng = get_engine(db_path)
    total = 0
    for tbl in tbl_list:
        total += _archive_one_table(eng, tbl, cutoff_ym)
    return total


def archive_summary(db_path: str | None = None) -> dict[str, int]:
    """Return ``{table: count_in_archive}`` for all default targets.

    Useful for ops dashboards and for tests to assert the archive split.
    """

    eng = get_engine(db_path)
    summary: dict[str, int] = {}
    with eng.begin() as conn:
        for tbl in DEFAULT_TARGETS:
            row = conn.exec_driver_sql(f"SELECT COUNT(*) AS c FROM {tbl}_archive").first()
            summary[tbl] = int(row[0]) if row else 0
    return summary


__all__ = [
    "DEFAULT_TARGETS",
    "archive_old_records",
    "archive_summary",
    "compute_cutoff_ym",
]
