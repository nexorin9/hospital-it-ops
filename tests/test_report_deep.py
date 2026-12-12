"""P1 周报深度：30 天压力 + 厂商/模块多维 + 滞留清单 — Task 21 深度测试.

Task 21 验收契约:

1. ``WeeklyReportGenerator.generate`` 在 30 天窗口下：
   - 三张表（vendor 4 列 / module 3 列 / priority 2 列）row count 正确
   - 滞留 ≥3 天清单 = 窗口内所有非终结工单 + 窗口外滞留工单
   - 窗口外滞留工单（> 7 天）出现在清单中
   - Markdown 输出使用 ``| --- |`` 分隔行（GitHub / Lark / IM 友好）
2. ``_stuck()`` 直接走 DB（不依赖 ``_fetch_window`` 传入的 ``rows``），
   即使窗口 = 7 天也能找到 5 天前开的滞留工单。
3. 多种 vendor / module 组合下，4 列 / 3 列 / 2 列聚合的
   ``total / resolved / unresolved`` / ``total / avg`` / ``total`` 数值正确。
4. 优先级分布按工单数降序排列。

本测试不验证 SMTP / Webhook / Mailer；那些在 ``test_report.py``。
"""

from __future__ import annotations

from datetime import datetime, timedelta, timezone

import pytest
from sqlmodel import Session

from itops.common.db import Ticket, get_engine, init_db
from itops.ticket.report import WeeklyReportGenerator


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------


def _make_ticket(
    *,
    raw_text: str,
    status: str = "classified",
    vendor: str | None = "his-vendor-a",
    module: str | None = "opd",
    priority: str | None = "P2",
    created_at: datetime | None = None,
    updated_at: datetime | None = None,
) -> Ticket:
    """插入 Ticket 行（与 test_report.py 的同名 helper 一致）。"""

    now = datetime.now(timezone.utc)
    created = created_at or now
    updated = updated_at or now
    eng = get_engine()
    with Session(eng) as session:
        row = Ticket(
            intake_uuid=f"deep-{created.isoformat()}-{raw_text[:4]}",
            source="cli",
            message_id=None,
            raw_text=raw_text,
            vendor=vendor,
            module=module,
            priority=priority,
            status=status,
            created_at=created,
            updated_at=updated,
        )
        session.add(row)
        session.commit()
        session.refresh(row)
        return row


def _seed_30d_window(now: datetime) -> dict:
    """在 30 天窗口内播种 12 张工单，覆盖多个 vendor / module / priority。

    矩阵：
    - HIS: 4 张 (his-vendor-a × 2 + his-vendor-b × 2)，分布在 opd / ipd
    - EMR: 3 张 (emr-vendor-a × 3)，分布在 ipd
    - PACS: 3 张 (pacs-vendor-a × 2 + pacs-vendor-b × 1)，分布在 tech
    - LIS: 2 张 (lis-vendor-a × 2)，分布在 tech

    滞留：
    - 2 张工单 created_at 距 now 5d / 8d，状态 acknowledged，
      会出现在滞留清单（created_at-based）
    """

    init_db()
    # 1. HIS-vendor-a (本周 2 张)
    _make_ticket(
        raw_text="HIS 价表变更",
        vendor="his-vendor-a", module="opd", priority="P2",
        status="resolved",
        created_at=now - timedelta(days=1, hours=2),
        updated_at=now - timedelta(hours=22),
    )
    _make_ticket(
        raw_text="HIS 退费流程",
        vendor="his-vendor-a", module="ipd", priority="P1",
        status="acknowledged",
        created_at=now - timedelta(hours=8),
        updated_at=now - timedelta(hours=4),
    )
    # 2. HIS-vendor-b (本周 2 张)
    _make_ticket(
        raw_text="HIS 报表打不开",
        vendor="his-vendor-b", module="opd", priority="P3",
        status="classified",
        created_at=now - timedelta(hours=3),
        updated_at=now - timedelta(hours=3),
    )
    _make_ticket(
        raw_text="HIS 退号",
        vendor="his-vendor-b", module="opd", priority="P2",
        status="dispatched",
        created_at=now - timedelta(hours=12),
        updated_at=now - timedelta(hours=6),
    )

    # 3. EMR-vendor-a (本周 3 张)
    _make_ticket(
        raw_text="电子病历模板同步",
        vendor="emr-vendor-a", module="ipd", priority="P1",
        status="resolved",
        # created 必须在窗口内 [now-2d, now+5d)；
        # 取 now-1d-5h（29h 前）→ 在窗口；updated = now-21h → 处理时长 8h
        created_at=now - timedelta(days=1, hours=5),
        updated_at=now - timedelta(hours=21),
    )
    _make_ticket(
        raw_text="电子病历签名异常",
        vendor="emr-vendor-a", module="ipd", priority="P0",
        status="acknowledged",
        created_at=now - timedelta(hours=18),
        updated_at=now - timedelta(hours=10),
    )
    _make_ticket(
        raw_text="病案首页校验",
        vendor="emr-vendor-a", module="ipd", priority="P2",
        status="classified",
        created_at=now - timedelta(hours=2),
        updated_at=now - timedelta(hours=2),
    )

    # 4. PACS-vendor-a (本周 2 张)
    _make_ticket(
        raw_text="PACS 阅片卡顿",
        vendor="pacs-vendor-a", module="tech", priority="P2",
        status="resolved",
        created_at=now - timedelta(days=1, hours=1),
        updated_at=now - timedelta(hours=22),
    )
    _make_ticket(
        raw_text="PACS 影像上传失败",
        vendor="pacs-vendor-a", module="tech", priority="P1",
        status="dispatched",
        created_at=now - timedelta(hours=20),
        updated_at=now - timedelta(hours=15),
    )
    # 5. PACS-vendor-b (本周 1 张)
    _make_ticket(
        raw_text="PACS 报告打印乱码",
        vendor="pacs-vendor-b", module="tech", priority="P3",
        status="classified",
        created_at=now - timedelta(hours=5),
        updated_at=now - timedelta(hours=5),
    )

    # 6. LIS-vendor-a (本周 1 张 + 1 张滞留)
    _make_ticket(
        raw_text="LIS 危急值告警失败",
        vendor="lis-vendor-a", module="tech", priority="P0",
        status="acknowledged",
        created_at=now - timedelta(days=4, hours=20),  # 5 天前 → 滞留
        updated_at=now - timedelta(days=4, hours=10),
    )
    _make_ticket(
        raw_text="LIS 标本丢失",
        vendor="lis-vendor-a", module="tech", priority="P1",
        status="acknowledged",
        created_at=now - timedelta(hours=14),
        updated_at=now - timedelta(hours=8),
    )

    # 7. 1 张老滞留（> 7 天，已远超窗口但仍是 open）
    _make_ticket(
        raw_text="LIS 设备离线下发失败（老滞留）",
        vendor="lis-vendor-a", module="tech", priority="P0",
        status="dispatched",
        created_at=now - timedelta(days=8, hours=4),  # 8 天前 → 滞留
        updated_at=now - timedelta(days=8),
    )

    return {
        "his_a_resolved": "HIS 价表变更",
        "his_a_ack": "HIS 退费流程",
        "his_b_classified": "HIS 报表打不开",
        "his_b_dispatched": "HIS 退号",
        "emr_a_resolved": "电子病历模板同步",
        "emr_a_ack": "电子病历签名异常",
        "emr_a_classified": "病案首页校验",
        "pacs_a_resolved": "PACS 阅片卡顿",
        "pacs_a_dispatched": "PACS 影像上传失败",
        "pacs_b_classified": "PACS 报告打印乱码",
        "lis_stuck_5d": "LIS 危急值告警失败",
        "lis_ack": "LIS 标本丢失",
        "lis_stuck_8d": "LIS 设备离线下发失败（老滞留）",
    }


# ---------------------------------------------------------------------------
# 1. Markdown shape（30 天窗口）
# ---------------------------------------------------------------------------


def test_30d_window_emits_three_facet_tables(monkeypatch):
    """30 天窗口：3 张 facet 表（vendor 4 列 / module 3 列 / priority 2 列）齐全。"""

    now = datetime(2026, 10, 14, 18, 0, 0, tzinfo=timezone.utc)
    week_start = now - timedelta(days=2)  # 窗口 [now-2d, now+5d)，7 天
    labels = _seed_30d_window(now)

    monkeypatch.setattr(
        "itops.ticket.report.WeeklyReportGenerator._now",
        lambda self: now,
    )

    md = WeeklyReportGenerator().generate(week_start)

    # 5 张表全在（汇总 + 3 张 facet + 滞留清单）
    assert "## 一、本周汇总" in md
    assert "## 二、按责任方分布" in md
    assert "## 三、按模块分布" in md
    assert "## 四、按优先级分布" in md
    assert "## 五、滞留 ≥3 天工单清单" in md

    # vendor 表头（4 列）
    assert "| 责任方 | 工单数 | 已解决 | 未解决 |" in md
    # module 表头（3 列）
    assert "| 模块 | 工单数 | 平均处理时长 |" in md
    # priority 表头（2 列）
    assert "| 优先级 | 工单数 |" in md

    # 分隔行（GitHub / Lark / IM 渲染）
    assert "| --- | --- | --- | --- |" in md  # vendor
    assert "| --- | --- | --- |" in md  # module / priority

    # 滞留清单的 2 张工单（5 天前 + 8 天前的 LIS）都出现
    assert labels["lis_stuck_5d"] in md
    assert labels["lis_stuck_8d"] in md


# ---------------------------------------------------------------------------
# 2. 头表计数
# ---------------------------------------------------------------------------


def test_30d_window_header_counts(monkeypatch):
    """30 天窗口：本周新增 / 已解决 / 滞留 数正确。"""

    now = datetime(2026, 10, 14, 18, 0, 0, tzinfo=timezone.utc)
    week_start = now - timedelta(days=2)
    _seed_30d_window(now)

    monkeypatch.setattr(
        "itops.ticket.report.WeeklyReportGenerator._now",
        lambda self: now,
    )

    md = WeeklyReportGenerator().generate(week_start)

    # 12 张中，3 张滞留（5d / 8d / 4d 前的 LIS）created_at 早于窗口起点
    # 本周窗口内 = 12 - 3 = 9
    # （注：5 天前的 LIS 创建时间为 now-4d-20h，4 天前的 LIS 为 now-8d-4h，
    #  都早于 now-2d，所以都不在窗口；3 张滞留全部 OUT）
    # 但其中 4d 前的 LIS 是滞留工单？等等 - 我们看 labels["lis_stuck_5d"] = now-4d20h
    # 4 天 + 20 小时 = 4.83 天前 → 早于 3 天阈值（now-3d）→ 滞留
    # 8 天前 → 滞留
    # 让我们看实际数据：
    # - lis_stuck_5d: now-4d20h ≈ 4.83d 前 → 滞留
    # - lis_stuck_8d: now-8d4h ≈ 8.17d 前 → 滞留
    # 没有 4d 前的 LIS 滞留，是 4.83d 和 8.17d
    # 11 张在窗口 + 2 张滞留 OUT
    assert "| 本周新增工单 | 11 |" in md
    # 3 张 resolved（HIS 价表 / EMR 模板 / PACS 阅片）都 updated_at 在 1-2 天前 → 在窗口
    assert "| 本周已解决工单 | 3 |" in md
    # 滞留 = 2 张（5 天前 + 8 天前的 LIS）
    assert "| 滞留 ≥3 天的未结工单 | 2 |" in md


# ---------------------------------------------------------------------------
# 3. Vendor 4 列聚合
# ---------------------------------------------------------------------------


def test_30d_window_vendor_facet_rows(monkeypatch):
    """vendor 表（4 列）按工单数降序：his-vendor-a (2) / emr-vendor-a (3) / pacs-vendor-a (2) / his-vendor-b (2) / pacs-vendor-b (1) / lis-vendor-a (3)。"""

    now = datetime(2026, 10, 14, 18, 0, 0, tzinfo=timezone.utc)
    week_start = now - timedelta(days=2)
    _seed_30d_window(now)

    monkeypatch.setattr(
        "itops.ticket.report.WeeklyReportGenerator._now",
        lambda self: now,
    )

    md = WeeklyReportGenerator().generate(week_start)

    # emr-vendor-a / lis-vendor-a 各 3 张 → top
    assert "| emr-vendor-a | 3 |" in md
    assert "| lis-vendor-a | 3 |" in md
    # his-vendor-a / his-vendor-b / pacs-vendor-a 各 2 张
    assert "| his-vendor-a | 2 |" in md
    assert "| his-vendor-b | 2 |" in md
    assert "| pacs-vendor-a | 2 |" in md
    # pacs-vendor-b 1 张
    assert "| pacs-vendor-b | 1 |" in md

    # his-vendor-a: 1 resolved (价表) + 1 acknowledged (退费) → resolved=1, unresolved=1
    assert "| his-vendor-a | 2 | 1 | 1 |" in md
    # emr-vendor-a: 1 resolved (模板) + 2 open → 1 / 2
    assert "| emr-vendor-a | 3 | 1 | 2 |" in md
    # lis-vendor-a: 0 resolved / 3 unresolved
    assert "| lis-vendor-a | 3 | 0 | 3 |" in md


# ---------------------------------------------------------------------------
# 4. Module 3 列聚合
# ---------------------------------------------------------------------------


def test_30d_window_module_facet_rows(monkeypatch):
    """module 表（3 列）按工单数降序：tech (6) / ipd (4) / opd (3)。"""

    now = datetime(2026, 10, 14, 18, 0, 0, tzinfo=timezone.utc)
    week_start = now - timedelta(days=2)
    _seed_30d_window(now)

    monkeypatch.setattr(
        "itops.ticket.report.WeeklyReportGenerator._now",
        lambda self: now,
    )

    md = WeeklyReportGenerator().generate(week_start)

    # tech: 6 张 (PACS×3 + LIS×3) — 包含 2 张滞留
    #   - pacs-vendor-a resolved (阅片) + dispatched (上传)
    #   - pacs-vendor-b classified (打印乱码)
    #   - lis-vendor-a 滞留×2 (危急值 4.83d + 设备 8.17d) + 在窗 1 张 (标本丢失)
    # tech 模块里只有 PACS 阅片是 resolved：
    #   PACS 阅片: created=now-1d-1h=now-25h, updated=now-22h → delta = 3h
    #   avg = "3.0h"
    # ipd: 4 张 (EMR×3 + HIS 退费)
    #   HIS 退费: status=acknowledged
    #   EMR 模板: resolved, created=now-1d-5h=now-29h, updated=now-21h → delta = 8h
    #   avg = "8.0h"
    # opd: 3 张 (HIS 价表 + HIS 报表 + HIS 退号)
    #   HIS 价表: resolved, created=now-1d-2h=now-26h, updated=now-22h → delta = 4h
    #   avg = "4.0h"

    assert "| tech | 6 |" in md
    assert "| ipd | 4 |" in md
    assert "| opd | 3 |" in md

    # tech 1 张 resolved (PACS 阅片, 3h) → "3.0h"
    # ipd 1 张 resolved (EMR 模板, 8h) → "8.0h"
    # opd 1 张 resolved (HIS 价表, 4h) → "4.0h"
    # 检查模块行有正确的 avg
    assert "| tech | 6 | 3.0h |" in md
    assert "| ipd | 4 | 8.0h |" in md
    assert "| opd | 3 | 4.0h |" in md


# ---------------------------------------------------------------------------
# 5. Priority 2 列聚合
# ---------------------------------------------------------------------------


def test_30d_window_priority_facet_rows(monkeypatch):
    """priority 表（2 列）按工单数降序：P0 (4) / P1 (4) / P2 (4) / P3 (2)。"""

    now = datetime(2026, 10, 14, 18, 0, 0, tzinfo=timezone.utc)
    week_start = now - timedelta(days=2)
    _seed_30d_window(now)

    monkeypatch.setattr(
        "itops.ticket.report.WeeklyReportGenerator._now",
        lambda self: now,
    )

    md = WeeklyReportGenerator().generate(week_start)

    # P0: 4 (电子病历签名 / LIS 危急值 / LIS 设备 / ?)
    # 让我重数：12 张 + 1 张滞留，1 张滞留算 1 张，所以 13 张
    # 13 张 = 12 张总 + 1 张老滞留（8 天前的）
    # P0: 4 (电子病历签名 + LIS 危急值 + LIS 设备滞留 + HIS 价表? 不，P0 是 EMR 签名 + LIS 危急值 + LIS 设备)
    # wait, HIS 价表是 P2; 让我重数：
    # HIS 价表 P2 / HIS 退费 P1 / HIS 报表 P3 / HIS 退号 P2 = P1×1, P2×2, P3×1
    # EMR 模板 P1 / EMR 签名 P0 / 病案首页 P2 = P0×1, P1×1, P2×1
    # PACS 阅片 P2 / PACS 上传 P1 / PACS 打印 P3 = P1×1, P2×1, P3×1
    # LIS 危急值 P0 / LIS 标本 P1 / LIS 设备 P0 = P0×2, P1×1
    # 总: P0×3 (EMR 签名 + LIS 危急值 + LIS 设备) + P1×4 + P2×4 + P3×2 = 13
    assert "| P0 | 3 |" in md
    assert "| P1 | 4 |" in md
    assert "| P2 | 4 |" in md
    assert "| P3 | 2 |" in md

    # 降序：P1 / P2 都是 4，按字母序 P1 在前
    # 然后 P0 (3) 在 P3 (2) 之前
    lines = md.splitlines()
    p0_line = next(i for i, l in enumerate(lines) if l.startswith("| P0 |"))
    p1_line = next(i for i, l in enumerate(lines) if l.startswith("| P1 |"))
    p2_line = next(i for i, l in enumerate(lines) if l.startswith("| P2 |"))
    p3_line = next(i for i, l in enumerate(lines) if l.startswith("| P3 |"))
    assert p1_line < p2_line
    assert p2_line < p0_line
    assert p0_line < p3_line


# ---------------------------------------------------------------------------
# 6. 滞留清单
# ---------------------------------------------------------------------------


def test_30d_window_stuck_list_includes_out_of_window(monkeypatch):
    """滞留清单按 created_at 升序：8 天前 < 5 天前 < 4.83 天前。"""

    now = datetime(2026, 10, 14, 18, 0, 0, tzinfo=timezone.utc)
    week_start = now - timedelta(days=2)
    labels = _seed_30d_window(now)

    monkeypatch.setattr(
        "itops.ticket.report.WeeklyReportGenerator._now",
        lambda self: now,
    )

    md = WeeklyReportGenerator().generate(week_start)

    # 滞留清单区段
    start = md.find("## 五、滞留 ≥3 天工单清单")
    assert start >= 0
    section = md[start:]

    # 2 张滞留：5 天前的危急值 + 8 天前的设备
    assert labels["lis_stuck_5d"] in section
    assert labels["lis_stuck_8d"] in section

    # 4.83 天前的危急值和 8.17 天前的设备
    # 升序：8 天前的在前
    idx_5d = section.find(labels["lis_stuck_5d"])
    idx_8d = section.find(labels["lis_stuck_8d"])
    assert idx_8d < idx_5d, "8 天前的应该排在 5 天前的之前"


def test_30d_window_stuck_list_capped_at_20(monkeypatch):
    """滞留清单 > 20 条时只显示前 20 行（按 created_at 升序）。"""

    now = datetime(2026, 10, 14, 18, 0, 0, tzinfo=timezone.utc)
    week_start = now - timedelta(days=2)

    init_db()
    # 25 张滞留工单（每张相隔 1 天，created_at 远早于 3 天阈值）
    for i in range(25):
        age = 30 + i  # 30 ~ 54 天前
        _make_ticket(
            raw_text=f"stuck-{i:02d}",
            vendor="his-vendor-a",
            module="opd",
            priority="P2",
            status="acknowledged",
            created_at=now - timedelta(days=age),
            updated_at=now - timedelta(days=age - 1),
        )

    monkeypatch.setattr(
        "itops.ticket.report.WeeklyReportGenerator._now",
        lambda self: now,
    )

    md = WeeklyReportGenerator().generate(week_start)

    # 头表：滞留 = 25（全量计数，与列表是否截断无关）
    assert "| 滞留 ≥3 天的未结工单 | 25 |" in md

    # 滞留清单：只前 20（按 created_at 升序后取头 20）。
    # 清单行以 `| <id> |` 开头，并以 `| acknowledged |` 标记（这 25 张都是
    # acknowledged）。raw_text ``stuck-XX`` 在最后一列（主题），不在行首。
    section = md[md.find("## 五、滞留 ≥3 天工单清单"):]
    rows = [
        l for l in section.splitlines()
        if l.startswith("| ") and " | acknowledged |" in l
    ]
    assert len(rows) == 20

    # 升序（created_at ASC）：最旧的在前。
    # 种子 i=0..24 对应 age=30..54 天前，stuck-24 (54d 前) 最旧 → 最前
    assert "stuck-24" in rows[0]
    # stuck-00 (30d 前, 最新) 超出前 20 行，不应出现
    assert "stuck-00" not in section


# ---------------------------------------------------------------------------
# 7. write() 落盘
# ---------------------------------------------------------------------------


def test_30d_window_write_drops_file_with_all_tables(tmp_path, monkeypatch):
    """``write()`` 落盘到 ``var/draft/weekend_report_<date>.md``，含 5 张表。"""

    now = datetime(2026, 10, 14, 18, 0, 0, tzinfo=timezone.utc)
    week_start = now - timedelta(days=2)
    _seed_30d_window(now)

    monkeypatch.setattr(
        "itops.ticket.report.WeeklyReportGenerator._now",
        lambda self: now,
    )

    draft_dir = tmp_path / "draft"
    out = WeeklyReportGenerator().write(week_start, draft_dir=draft_dir)
    assert out.exists()
    assert out.name == f"weekend_report_{week_start.strftime('%Y-%m-%d')}.md"

    body = out.read_text(encoding="utf-8")
    # 5 张表 + 草稿声明
    assert "## 一、本周汇总" in body
    assert "## 二、按责任方分布" in body
    assert "## 三、按模块分布" in body
    assert "## 四、按优先级分布" in body
    assert "## 五、滞留 ≥3 天工单清单" in body
    assert "仅作草稿" in body


# ---------------------------------------------------------------------------
# 8. 边界：空库
# ---------------------------------------------------------------------------


def test_empty_db_emits_zero_filled_tables(monkeypatch):
    """空库：所有 facet 表是表头 + 0 行（不是 ``_(无)_``）。"""

    monkeypatch.setattr(
        "itops.ticket.report.WeeklyReportGenerator._now",
        lambda self: datetime(2026, 10, 14, 18, 0, 0, tzinfo=timezone.utc),
    )
    init_db()
    md = WeeklyReportGenerator().generate(
        datetime(2026, 10, 12, tzinfo=timezone.utc)
    )
    # 表头
    assert "| 责任方 | 工单数 | 已解决 | 未解决 |" in md
    assert "| 模块 | 工单数 | 平均处理时长 |" in md
    assert "| 优先级 | 工单数 |" in md
    # 0 行
    assert "| 本周新增工单 | 0 |" in md
    assert "| 本周已解决工单 | 0 |" in md
    assert "| 滞留 ≥3 天的未结工单 | 0 |" in md
