"""``python -m itops ticket …`` subcommand.

Subcommands
-----------
- ``ingest <text-or-file>`` — run the end-to-end P1 ingest pipeline
  (normalize → classify → store → transition intake→classified) and print
  a structured summary table.
- ``list [--status …]``    — list recent tickets (used by operators to verify
  what just landed in the queue).
- ``show <intake_uuid>``   — full Intake JSON for one ticket (audit path).

All subcommands return :class:`ExitCode` integers; the parent ``itops`` CLI
package exits with that value.
"""

from __future__ import annotations

import argparse
import json
import sys
from datetime import datetime
from pathlib import Path
from typing import Sequence

from rich.console import Console
from rich.table import Table

from itops.common.db import init_db
from itops.common.errors import ExitCode
from itops.common.state import StateTransitionError
from itops.common.trace import write_tool_call_log
from itops.ticket.ingest import Intake, normalize_intake
from itops.ticket.machine import TICKET_TRANSITIONS, TicketStateMachine
from itops.ticket.tools.schemas import SchemaValidationError
from itops.ticket.mailer import (
    DraftResult,
    Mailer,
    MailerConfigError,
    MailerSendError,
    RequireConfirmError,
    SendResult,
)
from itops.ticket.report import WeeklyReportGenerator
from itops.ticket.rules import RuleBasedClassifier
from itops.ticket.store import DuplicateTicketError, TicketRepository
from itops.ticket.tools import get_tools

_console = Console()


def build_parser() -> argparse.ArgumentParser:
    """Construct the top-level parser for ``python -m itops ticket …``."""

    parser = argparse.ArgumentParser(
        prog="itops ticket",
        description="P1 需求工单池子命令（CLI ingest / list / show）。",
    )
    sub = parser.add_subparsers(dest="command", required=True)

    # ---- ingest -----------------------------------------------------------
    p_ingest = sub.add_parser(
        "ingest",
        help="把一段文字或文件送入工单池，规则分类后落库。",
        description=(
            "执行 P1 端到端最小主路径：\n"
            "  1) normalize_intake（CLI 入口，source=cli）\n"
            "  2) RuleBasedClassifier 分类（无 LLM）\n"
            "  3) 写入 var/state.sqlite 的 tickets 表\n"
            "  4) 状态机迁移 intake -> classified\n"
            "  5) 在控制台输出结构化表格"
        ),
    )
    p_ingest.add_argument(
        "text",
        nargs="?",
        default=None,
        help="工单正文文本；若省略则从 stdin 读取",
    )
    p_ingest.add_argument(
        "-f",
        "--file",
        type=Path,
        default=None,
        help="从文件读取工单正文（与 text 二选一）",
    )
    p_ingest.add_argument(
        "-m",
        "--message-id",
        default=None,
        help="上游 Message-ID；CLI 通常省略",
    )
    p_ingest.add_argument(
        "--no-transition",
        action="store_true",
        help="仅落库，状态保持 intake（不迁移到 classified）",
    )
    p_ingest.add_argument(
        "--json",
        action="store_true",
        help="以 JSON 形式输出分类结果，便于脚本消费",
    )
    p_ingest.add_argument(
        "--ocr",
        type=Path,
        default=None,
        help="附带的截图路径（启用 OCR 工具提取正文后并入工单）",
    )
    p_ingest.add_argument(
        "--no-dedupe",
        action="store_true",
        help="跳过去重工具（强制落库）",
    )

    # ---- list -------------------------------------------------------------
    p_list = sub.add_parser(
        "list",
        help="列出最近 N 条工单（默认 20）。",
    )
    p_list.add_argument(
        "-n",
        "--limit",
        type=int,
        default=20,
        help="最多返回多少行（默认 20）",
    )
    p_list.add_argument(
        "--status",
        action="append",
        default=None,
        help="按状态过滤（可多次指定，如 --status intake --status classified）",
    )

    # ---- show -------------------------------------------------------------
    p_show = sub.add_parser(
        "show",
        help="按 intake_uuid 显示一条工单的完整 Intake JSON。",
    )
    p_show.add_argument("intake_uuid", help="12-task ingest 时生成的 UUIDv4")
    p_show.add_argument(
        "--from-disk",
        action="store_true",
        help="从 var/intake/<uuid>.json 读（包含 raw_text 全文）",
    )
    p_show.add_argument(
        "--dump-dir",
        type=Path,
        default=None,
        help="覆盖默认的 Intake dump 目录（默认 var/intake/）",
    )

    # ---- dispatch ---------------------------------------------------------
    p_dispatch = sub.add_parser(
        "dispatch",
        help="把工单从 classified 推进到 dispatched（已通知厂商）。",
        description="仅当工单处于 classified 时合法；非法迁移抛 E040。",
    )
    p_dispatch.add_argument("ticket_id", type=int, help="tickets.id 主键")
    p_dispatch.add_argument(
        "--actor",
        default="operator",
        help="操作者标识（写入 state_log.actor，默认 operator）",
    )
    p_dispatch.add_argument(
        "--reason",
        default="",
        help="迁移原因/备注（写入 state_log.reason，最长 500 字符）",
    )

    # ---- acknowledge ------------------------------------------------------
    p_ack = sub.add_parser(
        "acknowledge",
        help="把工单从 dispatched 推进到 acknowledged（厂商已接单）。",
        description="仅当工单处于 dispatched 时合法。",
    )
    p_ack.add_argument("ticket_id", type=int, help="tickets.id 主键")
    p_ack.add_argument(
        "--actor", default="vendor", help="操作者标识（默认 vendor）"
    )
    p_ack.add_argument(
        "--reason", default="", help="迁移原因/备注（写入 state_log.reason）"
    )

    # ---- resolve ----------------------------------------------------------
    p_resolve = sub.add_parser(
        "resolve",
        help="把工单从 acknowledged 推进到 resolved（厂商已修复）。",
        description="仅当工单处于 acknowledged 时合法。",
    )
    p_resolve.add_argument("ticket_id", type=int, help="tickets.id 主键")
    p_resolve.add_argument(
        "--actor", default="vendor", help="操作者标识（默认 vendor）"
    )
    p_resolve.add_argument(
        "--reason", default="", help="迁移原因/备注（写入 state_log.reason）"
    )

    # ---- archive ----------------------------------------------------------
    p_archive = sub.add_parser(
        "archive",
        help="把工单从 resolved 推进到 archived（已归档，终止态）。",
        description="仅当工单处于 resolved 时合法；archived 是终止态。",
    )
    p_archive.add_argument("ticket_id", type=int, help="tickets.id 主键")
    p_archive.add_argument(
        "--actor", default="qa", help="操作者标识（默认 qa）"
    )
    p_archive.add_argument(
        "--reason", default="", help="迁移原因/备注（写入 state_log.reason）"
    )

    # ---- priority override (parent) --------------------------------------
    p_priority = sub.add_parser(
        "priority",
        help="工单优先级人工覆写（落 audit + state_log）。",
        description=(
            "P1 优先级反馈回路：\n"
            "  当规则+LLM 的判定与现场实际不符（如规则给了 P3 但实际是 P0）\n"
            "  时，由信息科 / 临床科室一线人员通过本子命令覆写。覆写会同时\n"
            "  写入 state_log（用于状态机时间线）和 model_calls（intent=\n"
            "  ticket.priority.override，用于 LLM 审计与运营周报），便于\n"
            "  后续训练/规则调优闭环。\n"
            "  这是**有副作用**的操作：调用后 tickets.priority 即变更。\n"
            "  自动化脚本请勿调用本子命令。"
        ),
    )
    p_priority_sub = p_priority.add_subparsers(dest="priority_command", required=True)

    # priority override
    p_po = p_priority_sub.add_parser(
        "override",
        help="把工单优先级覆写为指定档位（必须给 --reason）。",
        description=(
            "把 tickets.priority 改成 --new 指定的 P0/P1/P2/P3；\n"
            "  旧值会落到 state_log.from_state，--reason 落到 reason 列；\n"
            "  同样写一条 model_calls 行（intent=ticket.priority.override），\n"
            "  rationale 字段写入 --reason。\n"
            "  工单状态（status）不变 — 本子命令只改 priority。"
        ),
    )
    p_po.add_argument("ticket_id", type=int, help="tickets.id 主键")
    p_po.add_argument(
        "--new",
        dest="new_priority",
        required=True,
        choices=("P0", "P1", "P2", "P3"),
        help="覆写后的目标优先级（P0=最高，P3=最低）",
    )
    p_po.add_argument(
        "--reason",
        required=True,
        help=(
            "覆写原因（写入 state_log.reason 和 model_calls.rationale；"
            "至少一句话，含判定错误的依据或临床反馈）"
        ),
    )
    p_po.add_argument(
        "--actor",
        default="operator",
        help="操作者标识（写入 state_log.actor，默认 operator）",
    )

    # ---- serve-intake ----------------------------------------------------
    p_serve = sub.add_parser(
        "serve-intake",
        help="启动 IMAP IDLE 后台入站守护进程（常驻）。",
        description=(
            "P1 多入口入站 — IMAP 守护进程。读取 IMAP_HOST/IMAP_USER/IMAP_PASS\n"
            "等环境变量，连上企业邮箱后用 search-poll 方式把每封新邮件送进与\n"
            "CLI / HTTP / Webhook 完全同一份的规则分类 + 状态机主路径。\n"
            "信号 SIGINT / SIGTERM 触发优雅退出。"
        ),
    )
    p_serve.add_argument(
        "--once",
        action="store_true",
        help="只跑一轮（不进入守护循环；用于 systemd timer / 手动触发）",
    )
    p_serve.add_argument(
        "--maildir",
        type=Path,
        default=None,
        help="（仅 --once）从该目录下所有 .eml 文件入站，模拟一封封邮件",
    )

    # ---- report (parent) -------------------------------------------------
    p_report = sub.add_parser(
        "report",
        help="周报生成与人工确认发送（**不点确认不会发**）。",
        description=(
            "P1 周报子命令：先生成 Markdown 草稿到 var/draft/，\n"
            "再由人工点 --confirm 才通过 SMTP / NOTIFY_WEBHOOK_URL 群发。\n"
            "默认绝不自动签名外发。"
        ),
    )
    p_report_sub = p_report.add_subparsers(dest="report_command", required=True)

    # report generate
    p_rg = p_report_sub.add_parser(
        "generate",
        help="按 --week 指定的周一生成本周 Markdown 草稿，落到 var/draft/。",
        description=(
            "参数 --week 取 ISO 周编号，格式 YYYY-Www（如 2026-W41）。\n"
            "若省略，则使用上周一（最近一个已结束的自然周）。\n"
            "生成的草稿永远是 Markdown 文件，不会自动发送。"
        ),
    )
    p_rg.add_argument(
        "--week",
        default=None,
        help="ISO 周编号 YYYY-Www；省略时用上周一",
    )
    p_rg.add_argument(
        "--draft-dir",
        type=Path,
        default=Path("var/draft"),
        help="草稿输出目录（默认 var/draft/）",
    )

    # report send
    p_rs = p_report_sub.add_parser(
        "send",
        help="把指定草稿文件通过 SMTP 或 webhook 群发（**必须 --confirm**）。",
        description=(
            "人工确认子命令。**不**带 --confirm 时只校验文件存在并返回 0，\n"
            "不会发任何网络请求。带 --confirm 后才真正发；发送失败返回非零退出码。"
        ),
    )
    p_rs.add_argument(
        "--draft",
        type=Path,
        required=True,
        help="report generate 产出的 Markdown 草稿路径",
    )
    p_rs.add_argument(
        "--channel",
        choices=("smtp", "webhook"),
        default="smtp",
        help="发送通道（默认 smtp；也可走 NOTIFY_WEBHOOK_URL）",
    )
    p_rs.add_argument(
        "--confirm",
        action="store_true",
        help="**必须显式声明**才会真正发送；不带则只校验文件存在并退出 0",
    )

    return parser


# ---------------------------------------------------------------------------
# Subcommand dispatchers
# ---------------------------------------------------------------------------


def cmd_ingest(args: argparse.Namespace) -> int:
    """Run the P1 ingest pipeline for one raw input."""

    init_db()
    if args.text is None and args.file is None:
        # Read from stdin; only safe in a TTY-less shell.
        raw_text = sys.stdin.read()
    elif args.file is not None:
        if not args.file.exists():
            _console.print(f"[red]文件不存在:[/red] {args.file}")
            return int(ExitCode.BAD_USAGE)
        raw_text = args.file.read_text(encoding="utf-8", errors="replace")
    else:
        raw_text = args.text

    if not raw_text or not raw_text.strip():
        _console.print("[red]工单正文为空[/red]；请提供 text 或 --file。")
        return int(ExitCode.BAD_USAGE)

    intake = normalize_intake(
        raw=raw_text,
        source="cli",
        message_id=args.message_id,
    )

    # Optional OCR pre-step: if --ocr is given, run OcrTool first and append
    # the recognized text to the raw body before re-normalising.
    tool_traces: list[dict] = []
    if args.ocr is not None:
        from itops.ticket.tools.ocr import OcrTool

        ocr_result, ocr_meta = OcrTool().run(args.ocr)
        tool_traces.append(ocr_meta.as_dict())
        write_tool_call_log(
            "ticket.ocr",
            tool_call_id=ocr_meta.tool_call_id,
            name="ocr",
            args={"path": str(args.ocr)},
            content=ocr_result,
            extra=ocr_meta.as_dict(),
        )
        if ocr_result.get("text"):
            intake = normalize_intake(
                raw=(intake.raw_text + "\n" + ocr_result["text"]),
                source=intake.source,
                message_id=intake.message_id,
            )

    # Step 1: rule-based classification is the always-on baseline. The
    # LLM tools may *override* its labels but the rule result stays in
    # the audit trail.
    rule = RuleBasedClassifier().classify(intake)
    classification = {
        "vendor": rule.vendor,
        "module": rule.module,
        "priority": rule.priority,
        "rationale": "",
        "source_text": "rule_based",
        "rule_hits": rule.hits,
    }

    # Step 2: build the P1 tool chain. ``get_tools`` honours
    # ITOOLS_DRAFT_MODE / ITOOLS_SUBSET env vars; in the absence of a
    # model it auto-picks ``draft_mode`` (dedupe + rule only).
    repo = TicketRepository()
    tools = get_tools(gateway=None, repo=repo)

    # Step 3: dedupe is a *gate* — if the body is near-duplicate of a
    # recent ticket, we stop the chain and treat it as draft.
    dedupe_result: dict | None = None
    dedupe_meta = None  # ToolMetadata; assigned only when dedupe runs
    if not args.no_dedupe:
        from itops.ticket.tools.dedupe import Dedupe

        dedupe = next((t for t in tools if t.name == "dedupe"), None)
        if dedupe is None:
            dedupe = Dedupe(repo=repo)
        dedupe_result, dedupe_meta = dedupe.run(intake)
        tool_traces.append(dedupe_meta.as_dict())
        if dedupe_result.get("is_duplicate"):
            # Reuse the existing ticket — the repo will raise
            # DuplicateTicketError on create() (same fingerprint), so
            # report the match and exit cleanly. Skip insert.
            match_id = dedupe_result.get("match_id")
            # Attribute the dedupe tool-call row to the existing ticket id
            # so the audit history stays attached to the row that
            # originally ingested the body.
            write_tool_call_log(
                "ticket.dedupe",
                tool_call_id=dedupe_meta.tool_call_id,
                name="dedupe",
                args={"intake_uuid": intake.intake_uuid},
                content=dedupe_result,
                extra=dedupe_meta.as_dict(),
                ticket_id=int(match_id) if match_id else None,
                latency_ms=dedupe_meta.latency_ms,
                status=dedupe_meta.status,
            )
            _console.print(
                f"[yellow]去重命中[/yellow] score={dedupe_result['score']:.3f} "
                f"match_id={match_id} intake_uuid={intake.intake_uuid}；"
                f"未落库。"
            )
            if args.json:
                _console.print_json(json.dumps(
                    {"deduplicated": True, "dedupe": dedupe_result,
                     "rule": {"vendor": rule.vendor, "module": rule.module,
                              "priority": rule.priority}},
                    ensure_ascii=False,
                ))
            return int(ExitCode.OK)
        # Not a duplicate — JSONL only for now; the tool_calls table row
        # is written after create() succeeds and we know the new ticket id.
        write_tool_call_log(
            "ticket.dedupe",
            tool_call_id=dedupe_meta.tool_call_id,
            name="dedupe",
            args={"intake_uuid": intake.intake_uuid},
            content=dedupe_result,
            extra=dedupe_meta.as_dict(),
        )

    # Step 4: LLM enrichment (only when the gateway is reachable and the
    # chain has not degraded to draft_mode). Each tool degrades to its
    # rule-based counterpart on failure, so the classification dict is
    # always populated.
    from itops.ticket.tools.nlu import NluClassifier
    from itops.ticket.tools.vendor_infer import VendorInfer
    from itops.ticket.tools.priority import PriorityScorer

    # Tracks a NLU schema_failed event so the state machine can stay at
    # ``intake`` (spec.md §6 draft mode). The audit row in ``model_calls``
    # is already written by ``NluClassifier`` itself before the exception
    # propagates; we only need to honour the gate here.
    nlu_schema_failed = False

    nlu = next((t for t in tools if t.name == "nlu"), None)
    if nlu is not None and nlu.is_enabled():
        try:
            nlu_result, nlu_meta = nlu.run(intake)
        except SchemaValidationError as exc:
            # Draft mode per spec.md §6: the LLM produced JSON that
            # failed the strict NluOutput gate. We do NOT overwrite the
            # rule-based classification with bogus model output; the
            # ticket is created at ``intake`` and stays there until a
            # human or a fresh LLM run re-classifies it.
            nlu_schema_failed = True
            tool_traces.append(
                {
                    "name": "nlu",
                    "status": "schema_failed",
                    "error": str(exc),
                    "payload_keys": list(exc.payload.keys())
                    if isinstance(exc.payload, dict)
                    else None,
                }
            )
            _console.print(
                f"[yellow]LLM 输出不合规，已落草稿[/yellow] "
                f"intake_uuid={intake.intake_uuid} "
                f"error={type(exc).__name__}: {str(exc)[:120]}"
            )
        else:
            tool_traces.append(nlu_meta.as_dict())
            write_tool_call_log(
                "ticket.nlu",
                tool_call_id=nlu_meta.tool_call_id,
                name="nlu",
                args={"intake_uuid": intake.intake_uuid},
                content=nlu_result,
                extra=nlu_meta.as_dict(),
            )
            classification["vendor"] = nlu_result.get("vendor", classification["vendor"])
            classification["module"] = nlu_result.get("module", classification["module"])
            classification["priority"] = nlu_result.get("priority", classification["priority"])
            classification["rationale"] = nlu_result.get("rationale", "")
            classification["source_text"] = nlu_result.get("source_text", "model")

    vendor = next((t for t in tools if t.name == "vendor_infer"), None)
    if vendor is not None and vendor.is_enabled():
        v_result, v_meta = vendor.run(intake)
        tool_traces.append(v_meta.as_dict())
        write_tool_call_log(
            "ticket.vendor_infer",
            tool_call_id=v_meta.tool_call_id,
            name="vendor_infer",
            args={"intake_uuid": intake.intake_uuid},
            content=v_result,
            extra=v_meta.as_dict(),
        )
        classification["vendor"] = v_result.get("vendor", classification["vendor"])

    prio = next((t for t in tools if t.name == "priority"), None)
    if prio is not None and prio.is_enabled():
        p_result, p_meta = prio.run(intake)
        tool_traces.append(p_meta.as_dict())
        write_tool_call_log(
            "ticket.priority",
            tool_call_id=p_meta.tool_call_id,
            name="priority",
            args={"intake_uuid": intake.intake_uuid},
            content=p_result,
            extra=p_meta.as_dict(),
        )
        classification["priority"] = p_result.get("priority", classification["priority"])
        if p_result.get("rationale"):
            classification["rationale"] = p_result["rationale"]

    # Step 5: persist.
    try:
        row = repo.create(intake, status="intake")
    except DuplicateTicketError as exc:
        # Idempotent re-ingest: report the existing row instead of erroring.
        existing = repo.get_by_intake_uuid(exc.intake_uuid)
        if existing is not None:
            _console.print(
                f"[yellow]重复工单[/yellow] intake_uuid={exc.intake_uuid} "
                f"已存在（id={existing.id}，status={existing.status}），跳过新插入。"
            )
            return int(ExitCode.OK)
        # Extremely rare race; treat as DB error.
        _console.print(f"[red]E050 重复工单但查不到原行[/red] {exc}")
        return int(ExitCode.DATABASE)

    # Now that we have a ticket id, attribute the dedupe tool-call row
    # to the freshly inserted ticket so the audit history is complete.
    if dedupe_result is not None and dedupe_meta is not None:
        # Note: this inserts an additional row in tool_calls; the JSONL
        # log already has the original line. A future refactor can move
        # the JSONL write here too, but the JSONL stream must be
        # append-only and back-dated entries are not legal there.
        write_tool_call_log(
            "ticket.dedupe",
            tool_call_id=dedupe_meta.tool_call_id + "-linked",
            name="dedupe",
            args={"intake_uuid": intake.intake_uuid, "phase": "post-create"},
            content=dedupe_result,
            extra=dedupe_meta.as_dict(),
            ticket_id=row.id,
            latency_ms=dedupe_meta.latency_ms,
            status=dedupe_meta.status,
        )

    repo.update_classification(
        row.id or 0,  # type: ignore[arg-type]
        vendor=classification["vendor"],
        module=classification["module"],
        priority=classification["priority"],
    )

    if nlu_schema_failed:
        # Draft mode per spec.md §6: NLU returned a payload that failed
        # the strict gate. The ticket row is already created at
        # ``intake`` and the rule-based classification has been stamped
        # onto it; we **do not** promote it to ``classified`` because the
        # rationale no longer matches the model output (it is
        # rule-based + a schema-failed LLM trace). A human (or a fresh
        # LLM run) must reclassify before the next transition. The
        # ``tool_traces`` already carry the schema_failed entry for the
        # audit log.
        if not args.no_transition:
            _console.print(
                "[yellow]草稿模式[/yellow] 保持 status=intake，"
                "等待人工或重新跑 NLU 后再升级。"
            )
    elif not args.no_transition:
        sm = TicketStateMachine()
        try:
            sm.apply(
                entity_id=row.id or 0,  # type: ignore[arg-type]
                from_state="intake",
                to_state="classified",
                actor="cli-ingest",
                reason=(
                    f"tools={classification['source_text']}; "
                    f"vendor={classification['vendor']}; "
                    f"priority={classification['priority']}"
                ),
            )
        except StateTransitionError as exc:
            # 错误码走 stderr，rich 提示保留在 stdout。
            sys.stderr.write(f"E040 状态机迁移失败: {exc}\n")
            _console.print(f"[red]E040 状态机迁移失败[/red] {exc}")
            return int(ExitCode.ILLEGAL_STATE)

    final = repo.get_by_intake_uuid(intake.intake_uuid)

    if args.json:
        payload = {
            "ticket": {
                "id": final.id if final else None,
                "intake_uuid": intake.intake_uuid,
                "source": intake.source,
                "message_id": intake.message_id,
                "subject": intake.subject,
                "vendor": classification["vendor"],
                "module": classification["module"],
                "priority": classification["priority"],
                "status": (final.status if final else "intake"),
                "raw_sha256": intake.raw_sha256,
                "fingerprint": intake.fingerprint(),
            },
            "classifier": {
                "engine": classification["source_text"],
                "rationale": classification["rationale"],
                "rule_hits": classification["rule_hits"],
            },
            "tools": [
                {k: v for k, v in t.items() if k in (
                    "tool_call_id", "latency_ms", "model_name", "status",
                    "degraded", "fallback_chain", "intent", "ts",
                )}
                for t in tool_traces
            ],
        }
        if dedupe_result is not None:
            payload["dedupe"] = dedupe_result
        _console.print_json(json.dumps(payload, ensure_ascii=False))
    else:
        _print_summary_table(
            ticket_id=final.id if final else None,  # type: ignore[arg-type]
            intake=intake,
            classification=classification,
            status=(final.status if final else "intake"),
            dedupe=dedupe_result,
            tool_traces=tool_traces,
        )

    return int(ExitCode.OK)


def cmd_list(args: argparse.Namespace) -> int:
    init_db()
    repo = TicketRepository()
    rows = repo.list_recent(limit=max(1, args.limit), statuses=args.status)
    if not rows:
        _console.print("(暂无工单)")
        return int(ExitCode.OK)
    table = Table(title=f"最近 {len(rows)} 条工单", show_lines=False)
    table.add_column("id", justify="right")
    table.add_column("status")
    table.add_column("priority")
    table.add_column("module")
    table.add_column("vendor")
    table.add_column("subject", overflow="fold")
    table.add_column("updated_at")
    for r in rows:
        table.add_row(
            str(r.id),
            r.status or "-",
            r.priority or "-",
            r.module or "-",
            r.vendor or "-",
            r.raw_text.splitlines()[0][:80] if r.raw_text else "(空)",
            r.updated_at.strftime("%Y-%m-%d %H:%M:%S") if r.updated_at else "-",
        )
    _console.print(table)
    return int(ExitCode.OK)


def cmd_show(args: argparse.Namespace) -> int:
    init_db()
    repo = TicketRepository(intake_dump_dir=args.dump_dir)
    row = repo.get_by_intake_uuid(args.intake_uuid)
    if row is None:
        _console.print(f"[red]未找到工单[/red] intake_uuid={args.intake_uuid}")
        return int(ExitCode.DATABASE)
    if args.from_disk:
        # Read from the repository's configured dump dir. ``--dump-dir`` lets
        # tests and integrators point at a non-default location.
        path = Path(repo._dump_dir) / f"{args.intake_uuid}.json"
        if not path.exists():
            _console.print(f"[red]intake dump 文件不存在[/red] {path}")
            return int(ExitCode.DATABASE)
        _console.print_json(path.read_text(encoding="utf-8"))
        return int(ExitCode.OK)
    payload = {
        "id": row.id,
        "intake_uuid": row.intake_uuid,
        "source": row.source,
        "message_id": row.message_id,
        "status": row.status,
        "vendor": row.vendor,
        "module": row.module,
        "priority": row.priority,
        "raw_sha256": row.raw_text[:0] or "",  # placeholder; real hash in dump
        "raw_text_head": row.raw_text[:512],
        "created_at": row.created_at.isoformat() if row.created_at else None,
        "updated_at": row.updated_at.isoformat() if row.updated_at else None,
    }
    _console.print_json(json.dumps(payload, ensure_ascii=False, indent=2))
    return int(ExitCode.OK)


# ---------------------------------------------------------------------------
# State machine subcommands (dispatch / acknowledge / resolve / archive)
# ---------------------------------------------------------------------------


def _transition(
    *,
    ticket_id: int,
    from_state: str,
    to_state: str,
    actor: str,
    reason: str,
) -> tuple[int, str]:
    """Run a single state-machine transition for a known ticket.

    Shared by cmd_dispatch / cmd_acknowledge / cmd_resolve / cmd_archive.
    Returns ``(exit_code, message)`` so the CLI helpers can render a
    consistent summary table on success and a clear error on rejection.
    """

    from itops.common.db import StateLog, Ticket, get_engine
    from sqlmodel import Session, select

    eng = get_engine()
    with Session(eng) as session:
        row = session.get(Ticket, ticket_id)
        if row is None:
            return int(ExitCode.DATABASE), f"工单 #{ticket_id} 不存在"
        current = row.status or "intake"
        if current != from_state:
            return (
                int(ExitCode.ILLEGAL_STATE),
                f"E040 状态机迁移非法: 工单 #{ticket_id} 当前 status={current}，"
                f"无法执行 {from_state} -> {to_state}",
            )

    sm = TicketStateMachine()
    try:
        sm.apply(
            entity_id=ticket_id,
            from_state=from_state,
            to_state=to_state,
            actor=actor,
            reason=reason,
        )
    except StateTransitionError as exc:
        return int(ExitCode.ILLEGAL_STATE), f"E040 状态机迁移失败: {exc}"

    # Read back the audit log so the operator sees exactly which row landed.
    with Session(eng) as session:
        logs = session.exec(
            select(StateLog)
            .where(StateLog.entity_type == "ticket", StateLog.entity_id == ticket_id)
            .order_by(StateLog.id.desc())
            .limit(1)
        ).all()
        new_log = logs[0] if logs else None
        new_row = session.get(Ticket, ticket_id)
        new_status = new_row.status if new_row else to_state

    payload = {
        "ticket_id": ticket_id,
        "from_state": from_state,
        "to_state": to_state,
        "new_status": new_status,
        "actor": actor,
        "state_log_id": new_log.id if new_log else None,
    }
    return int(ExitCode.OK), json.dumps(payload, ensure_ascii=False)


def cmd_dispatch(args: argparse.Namespace) -> int:
    init_db()
    code, msg = _transition(
        ticket_id=args.ticket_id,
        from_state="classified",
        to_state="dispatched",
        actor=args.actor,
        reason=args.reason,
    )
    if code == ExitCode.OK:
        _console.print(f"[green]dispatched[/green] {msg}")
    else:
        # 错误码走 stderr（监控 / CI 才能 grep 住），并附运行提示到 stdout。
        sys.stderr.write(f"{msg}\n")
        _console.print(f"[red]dispatch 失败[/red] {msg}")
    return int(code)


def cmd_acknowledge(args: argparse.Namespace) -> int:
    init_db()
    code, msg = _transition(
        ticket_id=args.ticket_id,
        from_state="dispatched",
        to_state="acknowledged",
        actor=args.actor,
        reason=args.reason,
    )
    if code == ExitCode.OK:
        _console.print(f"[green]acknowledged[/green] {msg}")
    else:
        sys.stderr.write(f"{msg}\n")
        _console.print(f"[red]acknowledge 失败[/red] {msg}")
    return int(code)


def cmd_resolve(args: argparse.Namespace) -> int:
    init_db()
    code, msg = _transition(
        ticket_id=args.ticket_id,
        from_state="acknowledged",
        to_state="resolved",
        actor=args.actor,
        reason=args.reason,
    )
    if code == ExitCode.OK:
        _console.print(f"[green]resolved[/green] {msg}")
    else:
        sys.stderr.write(f"{msg}\n")
        _console.print(f"[red]resolve 失败[/red] {msg}")
    return int(code)


def cmd_archive(args: argparse.Namespace) -> int:
    init_db()
    code, msg = _transition(
        ticket_id=args.ticket_id,
        from_state="resolved",
        to_state="archived",
        actor=args.actor,
        reason=args.reason,
    )
    if code == ExitCode.OK:
        _console.print(f"[green]archived[/green] {msg}")
    else:
        sys.stderr.write(f"{msg}\n")
        _console.print(f"[red]archive 失败[/red] {msg}")
    return int(code)


def cmd_priority_override(args: argparse.Namespace) -> int:
    """Override the priority of a ticket and write audit + state_log rows.

    The handler is the operator-facing wrapper around
    :meth:`TicketRepository.update_priority`. It:

    1. Validates ``--reason`` is non-empty (argparse already enforces
       ``required=True`` but we trim whitespace and re-check).
    2. Calls the repository, which writes ``state_log`` and ``model_calls``
       in one transaction.
    3. Prints a one-line confirmation with the from→to transition so
       operators see the audit trail in their terminal.
    """

    init_db()
    reason = (args.reason or "").strip()
    if not reason:
        _console.print("[red]--reason 不能为空[/red]；请说明覆写原因。")
        return int(ExitCode.BAD_USAGE)
    actor = (args.actor or "operator").strip() or "operator"
    repo = TicketRepository()
    try:
        row = repo.update_priority(
            args.ticket_id,
            args.new_priority,
            actor=actor,
            reason=reason,
        )
    except LookupError as exc:
        _console.print(f"[red]工单不存在[/red] {exc}")
        return int(ExitCode.DATABASE)
    _console.print(
        f"[green]priority overridden[/green] ticket#{row.id}  "
        f"-> {row.priority}  (actor={actor})"
    )
    _console.print(
        f"  审计已落库：state_log + model_calls(intent=ticket.priority.override)。"
    )
    return int(ExitCode.OK)


# ---------------------------------------------------------------------------
# Report (weekly digest) subcommand
# ---------------------------------------------------------------------------


def _iso_week_monday(year: int, week: int) -> datetime:
    """Return the Monday 00:00:00 UTC of the given ISO week.

    ``datetime.fromisocalendar`` was added in Python 3.11; we re-implement
    it minimally to stay compatible with 3.10. The algorithm follows ISO
    8601: week 1 of a year is the week containing the first Thursday.
    """

    from datetime import datetime, timedelta, timezone

    # Jan 4 is always in week 1 (per ISO 8601).
    jan4 = datetime(year, 1, 4, tzinfo=timezone.utc)
    week1_monday = jan4 - timedelta(days=jan4.weekday())
    return week1_monday + timedelta(weeks=week - 1)


def _resolve_week_start(arg: str | None) -> datetime:
    """Parse ``--week`` (YYYY-Www) or default to "last Monday"."""

    from datetime import datetime, timedelta, timezone

    if arg is None:
        now = datetime.now(timezone.utc)
        # weekday(): Mon=0 .. Sun=6. We want *last* Monday: if today is
        # Monday, "last Monday" is 7 days ago so the freshly-closed
        # week is what the operator wants to see.
        days_since_monday = now.weekday()
        last_monday = now - timedelta(days=days_since_monday + 7)
        return last_monday.replace(hour=0, minute=0, second=0, microsecond=0)

    # Parse "YYYY-Www" strictly.
    import re

    m = re.fullmatch(r"(\d{4})-W(\d{1,2})", arg.strip())
    if not m:
        raise ValueError(f"invalid --week format: {arg!r}; expected YYYY-Www")
    year, week = int(m.group(1)), int(m.group(2))
    if not (1 <= week <= 53):
        raise ValueError(f"--week out of range: {week}")
    return _iso_week_monday(year, week)


def cmd_report_generate(args: argparse.Namespace) -> int:
    """Generate a Markdown weekly digest draft."""

    init_db()
    try:
        week_start = _resolve_week_start(args.week)
    except ValueError as exc:
        _console.print(f"[red]E031 --week 参数非法[/red] {exc}")
        return int(ExitCode.BAD_USAGE)

    out = WeeklyReportGenerator().write(
        week_start,
        draft_dir=args.draft_dir,
    )
    _console.print(
        f"[green]草稿已生成[/green] {out}  "
        f"({out.stat().st_size} bytes; week_start={week_start.strftime('%Y-%m-%d')})"
    )
    _console.print(
        "[yellow]下一步[/yellow] 编辑该草稿后用：\n"
        f"  python -m itops ticket report send --draft {out} --confirm"
    )
    return int(ExitCode.OK)


def cmd_report_send(args: argparse.Namespace) -> int:
    """Send a draft report — manual confirm gate.

    Two execution paths:

    * Without ``--confirm``: the file is checked to exist; nothing
      else happens. Exit code 0. This is the safe default for cron /
      scheduled-task callers that forgot the flag.
    * With ``--confirm``: dispatch through :class:`Mailer` to SMTP or
      webhook. Transport errors return non-zero so an operator can
      detect them in a shell pipeline.
    """

    init_db()
    draft = Path(args.draft)
    if not draft.exists():
        _console.print(f"[red]草稿文件不存在[/red] {draft}")
        return int(ExitCode.DATABASE)

    mailer = Mailer()
    try:
        result = mailer.send_report(
            draft,
            channel=args.channel,
            confirm=args.confirm,
        )
    except RequireConfirmError as exc:
        # Should not happen — send_report is only called with confirm
        # from the CLI, and we only call it once. Defensive log anyway.
        _console.print(f"[red]E099 require confirm[/red] {exc}")
        return int(ExitCode.BAD_USAGE)
    except MailerConfigError as exc:
        _console.print(f"[red]E001 配置缺失[/red] {exc}")
        return int(ExitCode.CONFIG_MISSING)
    except MailerSendError as exc:
        _console.print(f"[red]E010 发送失败[/red] {exc}")
        return int(ExitCode.NETWORK)

    if isinstance(result, DraftResult):
        _console.print(
            f"[yellow]草稿模式（未发送）[/yellow] {result.path}  "
            f"({result.size_bytes} bytes; channel={result.channel})."
        )
        _console.print(
            "[cyan]如确认要发，请加 --confirm：[/cyan]\n"
            f"  python -m itops ticket report send --draft {result.path} "
            f"--channel {result.channel} --confirm"
        )
        return int(ExitCode.OK)
    if isinstance(result, SendResult):
        _console.print(
            f"[green]已发送[/green] channel={result.channel}  "
            f"recipient={result.recipient}  sent_at={result.sent_at}"
        )
        return int(ExitCode.OK)

    # Defensive — should not reach.
    _console.print(f"[red]E099 未知结果类型[/red] {type(result).__name__}")
    return int(ExitCode.UNKNOWN)


def cmd_serve_intake(args: argparse.Namespace) -> int:
    """Run the IMAP IDLE intake daemon (foreground).

    The daemon is a long-lived process; this function returns only on
    graceful shutdown (SIGINT / SIGTERM). When ``--once`` is set we run a
    single round of ingest against ``--maildir`` (or an empty mailbox if
    no ``--maildir`` is given) and exit — useful for cron / systemd
    timer integration and for the test suite.
    """

    from itops.ticket.intake_imap import IMAPConfig, IMAPIntake

    init_db()

    if args.once:
        if args.maildir is None or not args.maildir.exists():
            _console.print(
                "[yellow]--once 必须配合 --maildir <dir> 才有可入站内容[/yellow]"
            )
        else:
            blobs = [p.read_bytes() for p in sorted(args.maildir.glob("*.eml"))]
            intake = IMAPIntake(config=IMAPConfig(host=""))
            results = intake.ingest_once(blobs)
            for r in results:
                _console.print(
                    f"  message_id={r.message_id!s}  ticket_id={r.ticket_id}  "
                    f"error={r.error!r}"
                )
            _console.print(
                f"[green]--once done[/green] 入站 {len(results)} 条，"
                f"成功 {sum(1 for r in results if r.ticket_id)} 条。"
            )
        return int(ExitCode.OK)

    intake = IMAPIntake()
    intake.run()
    return int(ExitCode.OK)


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------


def _print_summary_table(
    *,
    ticket_id: int,
    intake: Intake,
    classification,
    status: str,
    dedupe: dict | None = None,
    tool_traces: list[dict] | None = None,
) -> None:
    table = Table(title=f"工单 #{ticket_id} 已上墙", show_lines=False)
    table.add_column("字段", style="bold cyan", no_wrap=True)
    table.add_column("值", overflow="fold")
    rule_hits = classification.get("rule_hits") or {}
    rows: list[tuple[str, str]] = [
        ("intake_uuid", intake.intake_uuid),
        ("source", intake.source),
        ("message_id", intake.message_id or "(none)"),
        ("status", status),
        ("vendor", classification.get("vendor", "?")),
        ("module", classification.get("module", "?")),
        ("priority", classification.get("priority", "?")),
        ("classifier", classification.get("source_text", "?")),
        ("rationale", classification.get("rationale") or "(无)"),
        ("classifier_hits",
         ", ".join(f"{k}={v}" for k, v in rule_hits.items()) or "(无匹配)"),
        ("subject", intake.subject),
        ("raw_sha256", intake.raw_sha256),
        ("fingerprint", intake.fingerprint()),
    ]
    if dedupe is not None:
        rows.append((
            "dedupe",
            f"is_dup={dedupe.get('is_duplicate')} "
            f"score={dedupe.get('score', 0):.3f} "
            f"candidates={dedupe.get('candidates', 0)}",
        ))
    if tool_traces:
        tools_repr = ", ".join(
            f"{t.get('name','?')}({t.get('status','?')}, {t.get('latency_ms', 0)}ms)"
            for t in tool_traces
        )
        rows.append(("tools", tools_repr or "(无)"))
    for k, v in rows:
        table.add_row(k, str(v))
    _console.print(table)


# ---------------------------------------------------------------------------
# Entry point used by ``python -m itops ticket …``
# ---------------------------------------------------------------------------


def main(argv: Sequence[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    if args.command == "ingest":
        return cmd_ingest(args)
    if args.command == "list":
        return cmd_list(args)
    if args.command == "show":
        return cmd_show(args)
    if args.command == "dispatch":
        return cmd_dispatch(args)
    if args.command == "acknowledge":
        return cmd_acknowledge(args)
    if args.command == "resolve":
        return cmd_resolve(args)
    if args.command == "archive":
        return cmd_archive(args)
    if args.command == "priority":
        if args.priority_command == "override":
            return cmd_priority_override(args)
        parser.error(f"unknown priority subcommand: {args.priority_command}")
        return int(ExitCode.BAD_USAGE)
    if args.command == "serve-intake":
        return cmd_serve_intake(args)
    if args.command == "report":
        if args.report_command == "generate":
            return cmd_report_generate(args)
        if args.report_command == "send":
            return cmd_report_send(args)
        parser.error(f"unknown report subcommand: {args.report_command}")
        return int(ExitCode.BAD_USAGE)
    parser.error(f"unknown subcommand: {args.command}")
    return int(ExitCode.BAD_USAGE)


# Touch the constant so static analyzers don't flag it as unused — it is
# referenced from CLI help text via the module docstring of
# `itops.ticket.machine`.
_ = TICKET_TRANSITIONS

if __name__ == "__main__":  # pragma: no cover - exercised via -m
    raise SystemExit(main())
