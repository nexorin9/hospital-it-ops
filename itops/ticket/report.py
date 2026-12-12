"""Weekly report generator — Markdown digest of P1 ticket pool over a 7-day window.

The generator is intentionally deterministic and read-only against the
``tickets`` table. It never sends, signs, or contacts any external service:
that is the *Mailer*'s job, and the Mailer requires an explicit
``--confirm`` flag from a human operator before any SMTP/Webhook call is
made. This separation is deliberate: the report is a draft until a human
says otherwise.

Scope
-----
* Window: ``[week_start, week_start + 7 days)`` in UTC.
* Counts: tickets *created* in the window (new), tickets *resolved* in
  the window (resolved — by ``updated_at`` landing on ``resolved`` status),
  and a "stuck ≥ 3 days" list of non-terminal tickets whose ``created_at``
  is older than 3 days.
* Facets (Task 21):
  - Per-vendor table: vendor × total × resolved × unresolved
  - Per-module table: module × total × average processing time
    (computed across resolved rows as ``updated_at - created_at``)
  - Per-priority distribution: priority × total
* Stuck list: ``status NOT IN (resolved, archived)`` AND
  ``created_at < now - 3d``, sorted by ``created_at`` ASC, top 20.
* Output: a Markdown document with five tables (header counts + 3 facets
  + stuck list). Tables are pipe-aligned so they render in GitHub /
  Lark / IM bots.

The Markdown text is the contract; tests assert on table presence and
row count, not on the prose. Operators are expected to skim the
document, add commentary, and pass the file path to the Mailer.
"""

from __future__ import annotations

from collections import Counter
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Iterable, Sequence

from sqlmodel import Session, select

from itops.common.db import Ticket, get_engine
from itops.ticket.machine import TICKET_TRANSITIONS

# Terminal states are excluded from the stuck ≥ 3 days list.
TERMINAL_STATES: frozenset[str] = frozenset(
    s for s, nxt in TICKET_TRANSITIONS.items() if not nxt
)

# A 3-day window expressed in seconds for cheap date arithmetic.
_STUCK_THRESHOLD = timedelta(days=3)

# Stuck list is capped at 20 rows so the Markdown stays scannable.
_STUCK_MAX_ROWS = 20


@dataclass(slots=True)
class ReportCounts:
    """Aggregated numbers for the report header.

    Attributes
    ----------
    new_in_window:
        Tickets whose ``created_at`` falls in the week window.
    resolved_in_window:
        Tickets whose status is ``resolved`` *and* whose ``updated_at``
        falls in the week window. The "resolved" status is checked rather
        than the literal "resolved" transition log so re-opens (which
        bounce back to ``acknowledged``) do not inflate the count.
    stuck_3d:
        Non-terminal tickets whose ``updated_at`` is older than 3 days
        *as of report generation time*, not as of week_start.
    total_open:
        Tickets in any non-terminal state (informational only).
    """

    new_in_window: int
    resolved_in_window: int
    stuck_3d: int
    total_open: int


@dataclass(slots=True)
class WeeklyReportGenerator:
    """Build a Markdown weekly digest from the ``tickets`` table.

    Parameters
    ----------
    repo:
        Optional :class:`itops.ticket.store.TicketRepository` used to fetch
        rows. The generator does not write; if ``repo`` is ``None`` a fresh
        repository is constructed but the read methods we use are
        SQLModel-level, so the dependency is advisory.
    now:
        Override for "report generation time" — only used for the stuck-≥3d
        list and the document timestamp. Defaults to
        ``datetime.now(timezone.utc)``. Tests pass a fixed time so the
        "stuck" decision is deterministic.
    """

    repo: object | None = None
    now: datetime | None = None

    # ----------------------------------------------------------------- public

    def generate(self, week_start: datetime) -> str:
        """Return the Markdown body for the given week.

        ``week_start`` is the inclusive lower bound of the window; the
        upper bound is ``week_start + 7 days``. The caller is responsible
        for supplying a tz-aware datetime; naive datetimes are treated as
        UTC (which matches the DB column convention).
        """

        ws = self._coerce_utc(week_start)
        we = ws + timedelta(days=7)
        rows = self._fetch_window(ws, we)
        now = self._now()

        # 滞留清单独立于窗口：status 非终结 且 created_at < now-3d
        stuck = self._stuck(rows, now=now)

        # 多维聚合 = 窗口内工单 + 滞留未结工单
        # 这样 5 天前开的 P0 在「按模块分布」里也参与计数
        facet_rows: list[Ticket] = list(rows) + list(stuck)

        counts = self._counts(rows, now=now, ws=ws, we=we, stuck=stuck)
        vendor_rows = self._facet_vendor(facet_rows)
        module_rows = self._facet_module(facet_rows)
        priority_rows = self._facet(facet_rows, "priority")

        return self._render(
            ws=ws,
            we=we,
            counts=counts,
            vendor_rows=vendor_rows,
            module_rows=module_rows,
            priority_rows=priority_rows,
            stuck=stuck,
        )

    def write(
        self,
        week_start: datetime,
        *,
        draft_dir: str | Path = "var/draft",
    ) -> Path:
        """Generate and write to ``{draft_dir}/weekend_report_{date}.md``.

        Returns the path of the written file. The file is created with
        ``parents=True`` so nested draft directories are fine; the parent
        is created on first run.
        """

        body = self.generate(week_start)
        ws = self._coerce_utc(week_start)
        # Filename uses the *Monday* date (week_start) so weekly reports
        # are stable across runs of the same week.
        fname = f"weekend_report_{ws.strftime('%Y-%m-%d')}.md"
        out = Path(draft_dir) / fname
        out.parent.mkdir(parents=True, exist_ok=True)
        out.write_text(body, encoding="utf-8")
        return out

    # ----------------------------------------------------------------- reads

    def _fetch_window(self, ws: datetime, we: datetime) -> list[Ticket]:
        """Return all tickets whose ``created_at`` falls in [ws, we).

        The window is *creation*-based: a ticket that was created last
        month and resolved this week counts toward *resolved_in_window*
        (driven by ``updated_at``) but not toward *new_in_window*. This
        matches the operator's mental model of "this week we took in N
        new tickets and resolved M".
        """

        eng = get_engine()
        with Session(eng) as session:
            stmt = (
                select(Ticket)
                .where(Ticket.created_at >= ws)
                .where(Ticket.created_at < we)
            )
            return list(session.exec(stmt).all())

    def _counts(
        self,
        rows: Sequence[Ticket],
        *,
        now: datetime,
        ws: datetime,
        we: datetime,
        stuck: Sequence[Ticket] | None = None,
    ) -> ReportCounts:
        new_count = len(rows)
        # For resolved_in_window we want tickets that *landed* on
        # resolved status this week, which we approximate by the
        # ``updated_at`` timestamp — not perfect (a state bounce would
        # also move updated_at) but good enough for a human-readable
        # weekly summary.
        resolved_in_window = sum(
            1
            for r in rows
            if r.status == "resolved"
            and r.updated_at is not None
            and ws <= r.updated_at < we
        )
        # 滞留数直接用 generate() 预计算的 stuck 列表（已按 created_at 升序）
        if stuck is None:
            stuck = self._stuck(rows, now=now)
        total_open = sum(
            1
            for r in rows
            if r.status is not None and r.status not in TERMINAL_STATES
        )
        return ReportCounts(
            new_in_window=new_count,
            resolved_in_window=resolved_in_window,
            stuck_3d=len(stuck),
            total_open=total_open,
        )

    def _facet_vendor(
        self, rows: Sequence[Ticket]
    ) -> list[tuple[str, int, int, int]]:
        """Group by ``vendor``; return (vendor, total, resolved, unresolved).

        ``resolved`` is the count of rows with status ``resolved``;
        ``unresolved`` is everything else. The four-tuple is what
        ``_render`` writes into the per-vendor table — operators scan
        it column-by-column (right-to-left for hot spots) so the four
        column structure matters more than fancy sort orders.
        """

        buckets: dict[str, list[Ticket]] = {}
        for r in rows:
            key = r.vendor or "(未分类)"
            buckets.setdefault(key, []).append(r)
        result: list[tuple[str, int, int, int]] = []
        for key, lst in buckets.items():
            resolved = sum(1 for r in lst if r.status == "resolved")
            total = len(lst)
            result.append((key, total, resolved, total - resolved))
        # 降序按工单数，并按厂商名字母序作 tie-break；同名字段稳定
        result.sort(key=lambda kv: (-kv[1], kv[0]))
        return result

    def _facet_module(
        self, rows: Sequence[Ticket]
    ) -> list[tuple[str, int, str]]:
        """Group by ``module``; return (module, total, avg_processing_time).

        ``avg_processing_time`` is computed across *resolved* rows as
        the mean of ``updated_at - created_at`` formatted as ``"X.Xh"``
        (or ``"h"`` if < 1 hour, ``"d"`` if ≥ 24h). Modules with no
        resolved tickets render as ``"—"`` rather than zero.
        """

        buckets: dict[str, list[Ticket]] = {}
        for r in rows:
            key = r.module or "(未分类)"
            buckets.setdefault(key, []).append(r)
        result: list[tuple[str, int, str]] = []
        for key, lst in buckets.items():
            total = len(lst)
            avg = self._avg_processing_time(lst)
            result.append((key, total, avg))
        # 降序按工单数；同数按模块名
        result.sort(key=lambda kv: (-kv[1], kv[0]))
        return result

    def _avg_processing_time(self, rows: Sequence[Ticket]) -> str:
        """Mean ``updated_at - created_at`` over resolved rows; ``"—"`` if none.

        Returned as a short, scannable string ("1.5h", "26h", "2d")
        so the Markdown table fits inside a terminal pane.
        """

        deltas: list[timedelta] = []
        for r in rows:
            if r.status != "resolved":
                continue
            if r.updated_at is None or r.created_at is None:
                continue
            ua = r.updated_at
            ca = r.created_at
            if ua.tzinfo is None:
                ua = ua.replace(tzinfo=timezone.utc)
            if ca.tzinfo is None:
                ca = ca.replace(tzinfo=timezone.utc)
            delta = ua - ca
            if delta.total_seconds() < 0:
                continue
            deltas.append(delta)
        if not deltas:
            return "—"
        mean = sum(deltas, timedelta(0)) / len(deltas)
        return self._format_duration(mean)

    @staticmethod
    def _format_duration(d: timedelta) -> str:
        seconds = d.total_seconds()
        if seconds >= 86400:
            return f"{seconds / 86400:.1f}d"
        if seconds >= 3600:
            return f"{seconds / 3600:.1f}h"
        if seconds >= 60:
            return f"{seconds / 60:.0f}m"
        return f"{seconds:.0f}s"

    def _facet(self, rows: Iterable[Ticket], field: str) -> list[tuple[str, int]]:
        """Return ``[(key, count), ...]`` sorted by count desc, key asc.

        Used by the per-priority facet. Per-vendor and per-module
        facets now live in their own methods because they need
        additional columns.
        """

        counter: Counter[str] = Counter()
        for r in rows:
            value = getattr(r, field, None) or "(未分类)"
            counter[value] += 1
        return sorted(
            counter.items(),
            key=lambda kv: (-kv[1], kv[0]),
        )

    def _stuck(self, rows: Sequence[Ticket] | None = None, *, now: datetime) -> list[Ticket]:
        """Return ALL non-terminal tickets whose ``created_at`` is ≥ 3d old.

        Filter: ``status NOT IN TERMINAL_STATES`` AND
        ``created_at < now - 3d``. Sorted by ``created_at`` ASC
        (oldest first). The list is **not capped** here — that
        responsibility belongs to :meth:`_render`, which slices the
        first ``_STUCK_MAX_ROWS`` for display. The uncapped length
        drives the report's header count, so operators can see that
        e.g. 53 tickets are stuck even when only the 20 oldest are
        rendered in the table.

        The query runs against the **whole** ``tickets`` table — not
        just the in-window rows — so a multi-week-old open P0 stays
        visible in the report even if the report's own window is
        shorter. The ``rows`` parameter is ignored (kept for
        backwards-compatible signatures).
        """

        # 1. 收集所有非终结状态工单
        # 2. 客户端过滤 created_at < now - 3d
        # 3. 升序排序，按 created_at；不过滤前 20
        eng = get_engine()
        with Session(eng) as session:
            # 列出来所有非终结状态工单；DB 端无 terminal_states 表，靠应用层过滤
            stmt = select(Ticket)
            all_rows = list(session.exec(stmt).all())
        open_rows = [r for r in all_rows if r.status not in TERMINAL_STATES]
        stuck: list[Ticket] = []
        for r in open_rows:
            if r.created_at is None:
                continue
            ts = r.created_at
            if ts.tzinfo is None:
                ts = ts.replace(tzinfo=timezone.utc)
            if (now - ts) >= _STUCK_THRESHOLD:
                stuck.append(r)
        # 按 created_at 升序：滞留越久越在前
        stuck.sort(key=lambda r: r.created_at or now)
        return stuck

    def _is_stuck(self, row: Ticket, now: datetime) -> bool:
        """Backwards-compatible single-row check used by tests and CLI."""

        if row.status in TERMINAL_STATES:
            return False
        if row.created_at is None:
            return False
        ts = row.created_at
        if ts.tzinfo is None:
            ts = ts.replace(tzinfo=timezone.utc)
        return (now - ts) >= _STUCK_THRESHOLD

    # ----------------------------------------------------------------- render

    def _render(
        self,
        *,
        ws: datetime,
        we: datetime,
        counts: ReportCounts,
        vendor_rows: list[tuple[str, int, int, int]],
        module_rows: list[tuple[str, int, str]],
        priority_rows: list[tuple[str, int]],
        stuck: list[Ticket],
    ) -> str:
        lines: list[str] = []
        lines.append(f"# 信息科工单池 · 周报（{ws.strftime('%Y-%m-%d')} ~ "
                     f"{(we - timedelta(days=1)).strftime('%Y-%m-%d')}）")
        lines.append("")
        lines.append(
            f"> 生成时间：{self._now().strftime('%Y-%m-%d %H:%M:%S UTC')} · "
            f"窗口：{ws.strftime('%Y-%m-%d')} (含) ~ {we.strftime('%Y-%m-%d')} (不含)"
        )
        lines.append("")

        # 头部计数
        lines.append("## 一、本周汇总")
        lines.append("")
        lines.append("| 指标 | 数量 |")
        lines.append("| --- | --- |")
        lines.append(f"| 本周新增工单 | {counts.new_in_window} |")
        lines.append(f"| 本周已解决工单 | {counts.resolved_in_window} |")
        lines.append(f"| 滞留 ≥3 天的未结工单 | {counts.stuck_3d} |")
        lines.append(f"| 窗口内仍处于开放状态 | {counts.total_open} |")
        lines.append("")

        # 厂商分布（4 列：vendor / 总数 / 已解决 / 未解决）
        lines.append("## 二、按责任方分布（vendor）")
        lines.append("")
        lines.append("| 责任方 | 工单数 | 已解决 | 未解决 |")
        lines.append("| --- | --- | --- | --- |")
        if vendor_rows:
            for k, total, resolved, unresolved in vendor_rows:
                lines.append(
                    f"| {k} | {total} | {resolved} | {unresolved} |"
                )
        else:
            lines.append("| _(无)_ | 0 | 0 | 0 |")
        lines.append("")

        # 模块分布（3 列：module / 总数 / 平均处理时长）
        lines.append("## 三、按模块分布（module）")
        lines.append("")
        lines.append("| 模块 | 工单数 | 平均处理时长 |")
        lines.append("| --- | --- | --- |")
        if module_rows:
            for k, total, avg in module_rows:
                lines.append(f"| {k} | {total} | {avg} |")
        else:
            lines.append("| _(无)_ | 0 | — |")
        lines.append("")

        # 优先级分布
        lines.append("## 四、按优先级分布（priority）")
        lines.append("")
        lines.append("| 优先级 | 工单数 |")
        lines.append("| --- | --- |")
        if priority_rows:
            for k, c in priority_rows:
                lines.append(f"| {k} | {c} |")
        else:
            lines.append("| _(无)_ | 0 |")
        lines.append("")

        # 滞留清单（按 created_at 升序，**最多显示前 _STUCK_MAX_ROWS**）；
        # 头表的「滞留 ≥3 天的未结工单」是全量（未截断），便于值守看到真实规模
        # 见 _STUCK_MAX_ROWS 说明
        stuck_to_render = stuck[:_STUCK_MAX_ROWS]
        lines.append("## 五、滞留 ≥3 天工单清单")
        lines.append("")
        if stuck_to_render:
            lines.append("| id | 状态 | 优先级 | 模块 | 厂商 | 创建时间 | 主题 |")
            lines.append("| --- | --- | --- | --- | --- | --- | --- |")
            for r in stuck_to_render:
                created = (
                    r.created_at.strftime("%Y-%m-%d %H:%M:%S")
                    if r.created_at is not None
                    else "-"
                )
                subject = (r.raw_text or "").splitlines()[0][:60] if r.raw_text else "(空)"
                lines.append(
                    f"| {r.id} | {r.status or '-'} | {r.priority or '-'} | "
                    f"{r.module or '-'} | {r.vendor or '-'} | {created} | {subject} |"
                )
        else:
            lines.append("_(本周无滞留 ≥3 天的未结工单)_")
        lines.append("")

        # 收尾
        lines.append("---")
        lines.append("")
        lines.append(
            "_本报告由 WeeklyReportGenerator 自动生成，**仅作草稿**。请工程师复核后"
            "通过 `python -m itops ticket report send --draft <path> --confirm`"
            "显式发送——任何情况下都不会自动签名外发。_"
        )
        lines.append("")
        return "\n".join(lines)

    # ----------------------------------------------------------------- utils

    def _now(self) -> datetime:
        if self.now is not None:
            return self.now
        return datetime.now(timezone.utc)

    @staticmethod
    def _coerce_utc(dt: datetime) -> datetime:
        if dt.tzinfo is None:
            return dt.replace(tzinfo=timezone.utc)
        return dt.astimezone(timezone.utc)


__all__ = [
    "ReportCounts",
    "WeeklyReportGenerator",
    "TERMINAL_STATES",
]
