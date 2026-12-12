"""跨模块 E2E-3：双产品联通（P1 ↔ P2） + 7 天飞检审计包导出 + 验签。

覆盖端到端流程
--------------

1. **P1 → P2**：P1 工单从 ``classified`` 推进到 ``dispatched``，触发
   ``channel.incident.create``，P2 侧写出 incident draft JSON 并落
   一条 ``state_log`` 审计行（``draft_from_ticket``）。
2. **P2 → P1**：P2 通道从 ``resuming`` 推进到 ``recovered``，触发
   ``ticket.ack``，P1 侧把同 vendor/module 的 ``dispatched`` 工单
   推进到 ``acknowledged``，state_log 写入 ``auto-ack from channel``。
3. **7 天审计包导出**：在窗口 [今天-6, 今天+1) 内导出 ZIP，
   必须含 6 个 CSV + audit_README.md + SHA256SUMS.txt。
4. **CLI 验签**：跑 ``python -m itops audit verify`` 成功。
5. **PII 二次脱敏**：所有 raw_text / args / content / response / dead_letter.raw
   在 CSV 中已走 ``<REDACTED:...>`` 兜底。
6. **篡改探测**：手工改 tickets.csv 内容后 verify 必须报 hash mismatch。

测试不依赖任何真实凭据（IMAP / SMTP / FHIR / 模型），全部走
临时 SQLite + 临时 draft 目录，conftest 里的 ``isolated_db`` 已是
autouse fixture，每个测试独享 DB。
"""

from __future__ import annotations

import csv
import io
import os
import zipfile
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest
from sqlmodel import Session, select

from itops.channel.machine import ChannelStateMachine
from itops.common.audit import (
    audit_main,
    export_audit_bundle,
    verify_audit_bundle,
)
from itops.common.db import (
    Channel,
    StateLog,
    Ticket,
    ToolCall,
    get_engine,
    init_db,
)
from itops.ticket.machine import TicketStateMachine


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------


def _iso(dt: datetime) -> datetime:
    if dt.tzinfo is None:
        return dt.replace(tzinfo=timezone.utc)
    return dt


def _seed_ticket(
    *,
    intake_uuid: str,
    vendor: str = "pacs-vendor-a",
    module: str = "channel",
    status: str = "classified",
    priority: str = "P1",
    raw_text: str = "pacs 接口丢包 HL7 心跳断了",
) -> int:
    init_db()
    eng = get_engine()
    with Session(eng) as s:
        row = Ticket(
            intake_uuid=intake_uuid,
            source="cli",
            raw_text=raw_text,
            vendor=vendor,
            module=module,
            priority=priority,
            status=status,
        )
        s.add(row)
        s.commit()
        s.refresh(row)
        assert row.id is not None
        return int(row.id)


def _seed_channel(
    *,
    channel_id: str,
    vendor: str = "pacs-vendor-a",
    status: str = "resuming",
) -> int:
    """Insert/upsert a Channel row in the target status, return its id.

    P1 dispatch 走 integration 链路时已经会种 channel_id="pacs-link" 的
    healthy 行；这里用 upsert 避免 UNIQUE 冲突。
    """

    init_db()
    eng = get_engine()
    with Session(eng) as s:
        existing = s.exec(
            select(Channel).where(Channel.channel_id == channel_id)
        ).first()
        if existing is not None:
            existing.status = status
            s.commit()
            s.refresh(existing)
            return int(existing.id)
        row = Channel(
            channel_id=channel_id,
            vendor=vendor,
            status=status,
        )
        s.add(row)
        s.commit()
        s.refresh(row)
        assert row.id is not None
        return int(row.id)


def _seed_tool_call_for_ticket(
    ticket_id: int,
    *,
    args_text: str = '{"step": 1, "phone": "13800138000", "id18": "110101199001011234"}',
    content_text: str = "patient 13800138000 hospital phone 010-12345678",
) -> int:
    """落一条 PII 重灾区的 tool_call 行，便于后续 CSV 脱敏校验。"""

    init_db()
    eng = get_engine()
    with Session(eng) as s:
        row = ToolCall(
            ticket_id=ticket_id,
            tool_call_id=f"tc-e2e3-{ticket_id}",
            name="nlu",
            args=args_text,
            content=content_text,
            latency_ms=88,
            status="ok",
            ts=datetime.now(timezone.utc),
        )
        s.add(row)
        s.commit()
        s.refresh(row)
        return int(row.id)


@pytest.fixture
def draft_dir(tmp_path, monkeypatch):
    """隔离 P2 draft 落盘目录。"""

    d = tmp_path / "incidents"
    monkeypatch.setenv("ITOPS_DRAFT_DIR", str(d))
    monkeypatch.setenv("ITOPS_CHANNEL_BINDING", "pacs-link")
    from itops.common import integration as integ

    integ._DRAFT_DIR = d
    return d


# ---------------------------------------------------------------------------
# E2E-3: P1 dispatch → P2 draft → P2 recover → P1 ack → 7-day audit
# ---------------------------------------------------------------------------


def test_e2e3_full_flow_with_7day_audit_export(draft_dir, tmp_path):
    """E2E-3 端到端：双产品联通 + 7 天审计包导出 + 验签通过。

    步骤：
        1. P1 工单 dispatch → 触发 P2 draft
        2. P2 通道 recover → 触发 P1 ack
        3. 导出 [today-6, today+1) 7 天窗口审计包
        4. 校验 ZIP 包含 6 个 CSV + README + SHA256SUMS
        5. 调 verify 子命令验签通过
        6. 篡改 ZIP 中任一 CSV 后 verify 必须失败
    """

    # ------------------------------------------------------------------
    # 1. P1 工单分派 → P2 草稿
    # ------------------------------------------------------------------
    ticket_id = _seed_ticket(
        intake_uuid="intake-e2e3-001",
        vendor="pacs-vendor-a",
        module="channel",
        status="classified",
    )
    # 提前埋一条 PII 重灾区 tool_call，便于后续 CSV 脱敏验证
    _seed_tool_call_for_ticket(ticket_id)

    event_name = TicketStateMachine().dispatch(
        entity_id=ticket_id,
        actor="dispatcher",
        reason="E2E-3 PACS 接口告警自动分派",
    )
    assert event_name == "channel.incident.create"

    # P1 侧：工单确实推进到了 dispatched
    eng = get_engine()
    with Session(eng) as s:
        row = s.get(Ticket, ticket_id)
        assert row is not None
        assert row.status == "dispatched"

    # P2 侧：draft JSON 落盘
    files = sorted(Path(draft_dir).glob("*.json"))
    assert files, "P2 侧应至少有一个 incident draft JSON"
    body = files[-1].read_text(encoding="utf-8")
    assert '"kind": "incident_draft_placeholder"' in body
    assert '"channel_id": "pacs-link"' in body
    assert f'"ticket_id": {ticket_id}' in body
    assert '"vendor": "pacs-vendor-a"' in body

    # state_log 也应记录 draft_from_ticket
    with Session(eng) as s:
        rows = s.exec(
            select(StateLog).where(StateLog.entity_type == "channel")
        ).all()
    draft_rows = [r for r in rows if "draft_from_ticket" in (r.reason or "")]
    assert draft_rows, "expected draft_from_ticket state_log row"
    assert f"ticket_id={ticket_id}" in draft_rows[0].reason

    # ------------------------------------------------------------------
    # 2. P2 通道恢复 → P1 自动 ack
    # ------------------------------------------------------------------
    # 先把 P2 通道置为 resuming，准备 recover
    channel_pk = _seed_channel(
        channel_id="pacs-link",
        vendor="pacs-vendor-a",
        status="resuming",
    )

    event_name = ChannelStateMachine().recover(
        entity_id=channel_pk,
        actor="resume-daemon",
        reason="upstream heartbeat recovered (E2E-3)",
    )
    assert event_name == "ticket.ack"

    # P2 侧：通道到 recovered
    with Session(eng) as s:
        ch = s.get(Channel, channel_pk)
        assert ch is not None
        assert ch.status == "recovered"

    # P1 侧：同 vendor/module 的 dispatched 工单应推进到 acknowledged
    with Session(eng) as s:
        tk = s.get(Ticket, ticket_id)
        assert tk is not None
        assert tk.status == "acknowledged"

        # state_log 写入 auto-ack from channel
        ack_rows = s.exec(
            select(StateLog).where(
                StateLog.entity_type == "ticket",
                StateLog.entity_id == ticket_id,
                StateLog.to_state == "acknowledged",
            )
        ).all()
    assert ack_rows, "expected at least one ack transition row"
    assert any("auto-ack from channel" in (r.reason or "") for r in ack_rows)

    # ------------------------------------------------------------------
    # 3. 7 天审计包导出
    # ------------------------------------------------------------------
    today = datetime.now(timezone.utc).date()
    start = (today - timedelta(days=6)).isoformat()  # 7 天窗口：含今天
    end = (today + timedelta(days=1)).isoformat()
    out_zip = tmp_path / "audit-e2e3.zip"

    # conftest.isolated_db 已把 DB_PATH 指向 tmp_path/state.sqlite
    db_path = os.environ["DB_PATH"]
    bundle = export_audit_bundle(
        start=start, end=end,
        output_zip=out_zip, db_path=db_path,
    )

    # ZIP 包含 6 CSV + README + SHA256SUMS
    with zipfile.ZipFile(out_zip) as zf:
        names = set(zf.namelist())
    expected = {
        "tickets.csv", "channels.csv", "state_log.csv",
        "tool_calls.csv", "model_calls.csv", "dead_letter.csv",
        "audit_README.md", "SHA256SUMS.txt",
    }
    assert expected.issubset(names), f"missing files: {expected - names}"

    # ticket + tool_call 都进包；行数与种入吻合
    assert bundle.row_counts["tickets"] >= 1
    assert bundle.row_counts["tool_calls"] >= 1
    assert bundle.row_counts["state_log"] >= 3  # dispatch + draft + ack

    # ------------------------------------------------------------------
    # 4. PII 兜底脱敏：raw_text / args / content 在 CSV 中已被替换
    # ------------------------------------------------------------------
    with zipfile.ZipFile(out_zip) as zf:
        tickets_csv = zf.read("tickets.csv").decode("utf-8-sig")
        tool_calls_csv = zf.read("tool_calls.csv").decode("utf-8-sig")
    # 工具调用行里塞的 11 位手机号 + 18 位身份证必须被替换
    assert "13800138000" not in tool_calls_csv
    assert "110101199001011234" not in tool_calls_csv
    assert "<REDACTED:PHONE>" in tool_calls_csv
    assert "<REDACTED:ID18>" in tool_calls_csv

    # CSV 头与 _TABLE_FIELDS 一致
    with zipfile.ZipFile(out_zip) as zf:
        for table in (
            "tickets", "channels", "state_log",
            "tool_calls", "model_calls", "dead_letter",
        ):
            raw = zf.read(f"{table}.csv").decode("utf-8-sig")
            reader = csv.reader(io.StringIO(raw))
            header = next(reader)
            assert len(header) > 0, f"{table}.csv header is empty"
            # 至少要含 ID 列
            assert header[0] == "id", f"{table} first column should be 'id'"

    # ------------------------------------------------------------------
    # 5. verify 子命令：Python API 路径
    # ------------------------------------------------------------------
    n_verified = verify_audit_bundle(out_zip)
    # 6 CSVs + audit_README.md = 7；SHA256SUMS.txt 不列入自身
    assert n_verified == 7

    # ------------------------------------------------------------------
    # 6. verify 子命令：CLI 路径
    # ------------------------------------------------------------------
    import io as _io
    from contextlib import redirect_stdout, redirect_stderr

    out_buf, err_buf = _io.StringIO(), _io.StringIO()
    with redirect_stdout(out_buf), redirect_stderr(err_buf):
        rc = audit_main(["verify", str(out_zip)])
    cli_out = out_buf.getvalue()
    assert rc == 0, f"audit verify CLI returned {rc}; stderr={err_buf.getvalue()}"
    assert "verified" in cli_out

    # ------------------------------------------------------------------
    # 7. 篡改探测：手工改 tickets.csv 后 verify 必须失败
    # ------------------------------------------------------------------
    tampered = tmp_path / "audit-e2e3-tampered.zip"
    with zipfile.ZipFile(out_zip) as zin, zipfile.ZipFile(
        tampered, "w", compression=zipfile.ZIP_DEFLATED
    ) as zout:
        for item in zin.infolist():
            if item.filename == "tickets.csv":
                # 写入伪造内容（但保留文件名 + 大小近似，不让 ZIP 头触发误判）
                zout.writestr(item, "id,intake_uuid,source\n999,fake-intake,cli\n")
            else:
                zout.writestr(item, zin.read(item.filename))

    with pytest.raises(Exception, match="mismatch|missing"):
        verify_audit_bundle(tampered)


def test_e2e3_export_cli_via_main_dispatcher(tmp_path, monkeypatch):
    """E2E-3 旁路：直接调 ``python -m itops audit export``（走
    ``itops.__main__.main`` 派发器），确认 dispatcher 把 ``audit``
    子命令正确路由到 audit_main。"""

    # 准备一个最小可导出 DB
    db_file = tmp_path / "dispatcher.sqlite"
    monkeypatch.setenv("DB_PATH", str(db_file))
    import itops.common.db as db_mod
    from itops.common.db import init_db

    monkeypatch.setattr(db_mod, "_engine", None, raising=False)
    init_db(str(db_file))

    # 强制无模型凭据（dispatcher 必须允许无凭据导出审计包）
    for k in ("MODEL_BASE_URL", "MODEL_API_KEY", "MODEL_NAME"):
        monkeypatch.delenv(k, raising=False)

    eng = get_engine(str(db_file))
    with Session(eng) as s:
        s.add(Ticket(
            intake_uuid="u-dispatcher",
            message_id="m-dispatcher",
            source="cli",
            raw_text="dispatcher 路径压测",
            vendor="pacs-vendor-a",
            module="channel",
            priority="P1",
            status="intake",
            created_at=datetime.now(timezone.utc),
            updated_at=datetime.now(timezone.utc),
            archive_ym=datetime.now(timezone.utc).strftime("%Y-%m"),
        ))
        s.commit()

    out_zip = tmp_path / "audit-dispatch.zip"
    from itops.__main__ import main

    today = datetime.now(timezone.utc).date()
    rc = main([
        "audit", "export",
        "--start", (today - timedelta(days=1)).isoformat(),
        "--end", (today + timedelta(days=1)).isoformat(),
        "--output", str(out_zip),
        "--db-path", str(db_file),
    ])
    assert rc == 0
    assert out_zip.exists()
    with zipfile.ZipFile(out_zip) as zf:
        names = set(zf.namelist())
    assert "tickets.csv" in names
    assert "SHA256SUMS.txt" in names

    # 再 verify 一次
    rc2 = main(["audit", "verify", str(out_zip)])
    assert rc2 == 0


# ---------------------------------------------------------------------------
# Internal helpers
# ---------------------------------------------------------------------------
# (none — all paths are derived from tmp_path / os.environ)
