"""``python -m itops channel …`` 子命令。

当前实现：

* ``probe --channel <id> [--host H] [--port P] [--timeout S]``  跑一次探活
  并打印 5 态结果（兼做心跳留痕）。
* ``list`` / ``show``  查通道元信息。
* ``incident draft --channel <id>``  生成故障归因草稿（不触网）。
* ``incident send --draft <path> --confirm``  按草稿文件走 SMTP 真正发送。

后续 task 会扩展 ``resume / recover`` 等。
"""

from __future__ import annotations

import argparse
import json
import os
import sys
from pathlib import Path
from typing import Sequence

from rich.console import Console
from rich.table import Table

from itops.channel.machine import STATUS_LABELS, ChannelStateMachine
from itops.channel.mailer import ChannelMailer, IncidentDraft
from itops.channel.probe import Probe, ProbeConfig
from itops.channel.store import ChannelRepository
from itops.common.db import init_db
from itops.common.errors import ExitCode, format_error
from itops.common.state import StateTransitionError

_console = Console()


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="itops channel",
        description="P2 通道故障自愈（probe / list / show）",
    )
    sub = parser.add_subparsers(dest="command", required=True)

    # ---- probe -------------------------------------------------------------
    p_probe = sub.add_parser(
        "probe",
        help="对指定 channel 跑一次 MLLP 探活（ORM^O01），打印 5 态结果。",
        description=(
            "MLLP 探活一次：\n"
            "  1) Probe.run 发送 ORM^O01 + 等 ACK\n"
            "  2) 按 (outcome, current_state) 折算 5 态目标\n"
            "  3) ChannelRepository.update_state 走状态机\n"
            "  4) ChannelRepository.write_heartbeat 留 JSONL 心跳"
        ),
    )
    p_probe.add_argument(
        "--channel",
        required=True,
        help="通道业务标识（对应 channels.channel_id，如 pacs-his）",
    )
    p_probe.add_argument("--host", default="127.0.0.1", help="上游主机（默认 127.0.0.1）")
    p_probe.add_argument("--port", type=int, default=2575, help="MLLP 端口（默认 2575）")
    p_probe.add_argument(
        "--timeout",
        type=float,
        default=1.0,
        help="单次连接/读超时秒（默认 1.0）",
    )
    p_probe.add_argument(
        "--threshold",
        type=int,
        default=3,
        help="连续失败 N 次算 failed（默认 3）",
    )
    p_probe.add_argument(
        "--actor",
        default="operator",
        help="操作者标识（写入 state_log.actor）",
    )
    p_probe.add_argument(
        "--json",
        action="store_true",
        help="以 JSON 形式输出（便于脚本消费）",
    )
    p_probe.add_argument(
        "--target",
        default=None,
        help="强制目标态（仅供调试；不推荐生产用）",
    )

    # ---- list --------------------------------------------------------------
    p_list = sub.add_parser(
        "list",
        help="列出当前所有通道的 5 态。",
    )
    p_list.add_argument(
        "--status",
        default=None,
        choices=sorted(STATUS_LABELS.keys()),
        help="按状态过滤（如 healthy / failed）",
    )

    # ---- show --------------------------------------------------------------
    p_show = sub.add_parser(
        "show",
        help="显示单条通道元信息 + 最近心跳 JSONL。",
    )
    p_show.add_argument("--channel", required=True, help="通道业务标识")
    p_show.add_argument(
        "--log-tail",
        type=int,
        default=10,
        help="显示最近多少条心跳 JSONL（默认 10）",
    )

    # ---- incident ---------------------------------------------------------
    # incident draft --channel <id>             生成 .eml 草稿（不触网）
    # incident send  --draft <path> --confirm  按草稿文件 SMTP 发出
    p_incident = sub.add_parser(
        "incident",
        help="通道故障归因草稿（人工确认门控）：draft 生成；send 真正 SMTP 发出。",
    )
    incident_sub = p_incident.add_subparsers(dest="incident_command", required=True)

    p_incident_draft = incident_sub.add_parser(
        "draft",
        help="生成故障归因草稿 .eml（不触网；写到 var/draft/）。",
    )
    p_incident_draft.add_argument(
        "--channel",
        required=True,
        help="通道业务标识（channels.channel_id）",
    )
    p_incident_draft.add_argument(
        "--failure-class",
        default="unknown",
        help="故障归类（ae/timeout/connection/unknown）",
    )
    p_incident_draft.add_argument(
        "--reason",
        default="",
        help="一句话人工可读原因（可选）",
    )
    p_incident_draft.add_argument(
        "--suggested-action",
        default="",
        help="建议动作（resuming / 联系厂商 / 等待 ACK）",
    )
    p_incident_draft.add_argument(
        "--draft-dir",
        default=None,
        help="草稿输出目录（默认 var/draft，可由 CHANNEL_DRAFT_DIR 覆盖）",
    )
    p_incident_draft.add_argument(
        "--json",
        action="store_true",
        help="以 JSON 形式输出（便于脚本消费）",
    )

    p_incident_send = incident_sub.add_parser(
        "send",
        help="按草稿文件走 SMTP 真正发送（需 --confirm 显式确认）。",
    )
    p_incident_send.add_argument(
        "--draft",
        required=True,
        help="由 `incident draft` 生成的 .eml 路径",
    )
    p_incident_send.add_argument(
        "--channel",
        required=True,
        help="通道业务标识（写入 X-Channel-Id）",
    )
    p_incident_send.add_argument(
        "--confirm",
        action="store_true",
        help="显式确认要发；不传则 dry-run 提示需要 --confirm",
    )
    p_incident_send.add_argument(
        "--failure-class",
        default="unknown",
        help="故障归类（与 draft 一致，便于邮件头）",
    )
    p_incident_send.add_argument(
        "--json",
        action="store_true",
        help="以 JSON 形式输出（便于脚本消费）",
    )

    return parser


def cmd_probe(args: argparse.Namespace) -> int:
    init_db()
    repo = ChannelRepository()
    row = repo.get_by_channel_id(args.channel)
    current_state = row.status if row else "healthy"
    consecutive = 0  # 内存累计；持久化由后续 task（自愈 daemon）做

    cfg = ProbeConfig(
        host=args.host,
        port=args.port,
        timeout_s=args.timeout,
        failure_threshold=args.threshold,
    )
    probe = Probe(config=cfg, store=repo)
    result, new_consec, target, _ = probe.run_with_retry(
        args.channel,
        current_state=current_state,
        consecutive_failures=consecutive,
        force_target=args.target,
    )

    channel_pk = probe.apply_to_store(
        channel_id=args.channel,
        target_state=target,
        result=result,
        actor=args.actor,
    )

    if args.json:
        payload = {
            "channel": {
                "channel_id": args.channel,
                "pk": channel_pk,
                "current_state_before": current_state,
                "new_state": target,
                "consecutive_failures": new_consec,
            },
            "probe": result.to_dict(),
        }
        _console.print_json(json.dumps(payload, ensure_ascii=False, indent=2))
        return int(ExitCode.OK)

    table = Table(title=f"channel probe {args.channel}", show_lines=False)
    table.add_column("field", style="bold cyan", no_wrap=True)
    table.add_column("value")
    rows = [
        ("channel_id", args.channel),
        ("pk", str(channel_pk) if channel_pk else "-"),
        ("endpoint", cfg.endpoint()),
        ("timeout_s", f"{cfg.timeout_s}"),
        ("threshold", f"{cfg.failure_threshold}"),
        ("outcome", result.outcome.value),
        ("msa_code", result.msa_code or "-"),
        ("message_id", result.message_id or "-"),
        ("latency_ms", str(result.latency_ms)),
        ("from_state", current_state),
        ("to_state", target),
        ("status_label", STATUS_LABELS.get(target, target)),
        ("consecutive_failures", str(new_consec)),
        ("actor", args.actor),
        ("reason", result.reason),
        ("ts", result.ts),
    ]
    for k, v in rows:
        table.add_row(k, v)
    _console.print(table)
    return int(ExitCode.OK)


def cmd_list(args: argparse.Namespace) -> int:
    init_db()
    repo = ChannelRepository()
    rows = repo.list_by_status(args.status) if args.status else repo.list_all()
    if not rows:
        _console.print("(暂无通道)")
        return int(ExitCode.OK)
    table = Table(title=f"channels ({len(rows)})", show_lines=False)
    table.add_column("id", justify="right")
    table.add_column("channel_id")
    table.add_column("vendor")
    table.add_column("status")
    table.add_column("last_success")
    table.add_column("last_ack")
    for r in rows:
        table.add_row(
            str(r.id),
            r.channel_id,
            r.vendor or "-",
            r.status,
            r.last_success_ts.strftime("%Y-%m-%d %H:%M:%S") if r.last_success_ts else "-",
            r.last_ack_message_id or "-",
        )
    _console.print(table)
    return int(ExitCode.OK)


def cmd_show(args: argparse.Namespace) -> int:
    init_db()
    repo = ChannelRepository()
    row = repo.get_by_channel_id(args.channel)
    if row is None:
        _console.print(f"[red]未找到通道[/red] channel_id={args.channel}")
        return int(ExitCode.DATABASE)

    table = Table(title=f"channel {args.channel}", show_lines=False)
    table.add_column("field", style="bold cyan", no_wrap=True)
    table.add_column("value")
    table.add_row("id", str(row.id))
    table.add_row("channel_id", row.channel_id)
    table.add_row("vendor", row.vendor or "-")
    table.add_row("status", row.status)
    table.add_row(
        "last_success_ts",
        row.last_success_ts.strftime("%Y-%m-%d %H:%M:%S") if row.last_success_ts else "-",
    )
    table.add_row("last_ack_message_id", row.last_ack_message_id or "-")
    table.add_row(
        "updated_at",
        row.updated_at.strftime("%Y-%m-%d %H:%M:%S") if row.updated_at else "-",
    )
    _console.print(table)

    # 顺手打最近心跳
    log_path = repo._log_dir / f"channel_{args.channel}_{_today()}.jsonl"
    if log_path.exists():
        lines = log_path.read_text(encoding="utf-8").splitlines()
        tail = lines[-args.log_tail :] if args.log_tail > 0 else []
        if tail:
            _console.print(f"\n[cyan]最近心跳[/cyan] {log_path}（{len(tail)}/{len(lines)}）")
            for ln in tail:
                _console.print(f"  {ln}")
    return int(ExitCode.OK)


def _today() -> str:
    import time as _t

    return _t.strftime("%Y-%m-%d", _t.localtime())


def _build_incident_draft_from_channel(
    channel_id: str,
    *,
    failure_class: str = "unknown",
    reason: str = "",
    suggested_action: str = "",
) -> IncidentDraft:
    """从 channel repo + 最近心跳/状态，拼一份 IncidentDraft。"""
    init_db()
    repo = ChannelRepository()
    row = repo.get_by_channel_id(channel_id)
    if row is None:
        # 允许不存在的 channel 也写草稿（信息科可手写原因），但 PK=0
        return IncidentDraft(
            channel_id=channel_id,
            channel_pk=0,
            current_state="failed",
            consecutive_failures=0,
            last_success_ts="",
            last_ack_message_id="",
            failure_class=failure_class,
            failure_reason=reason or "（草稿生成时该 channel 在库中未找到）",
            suggested_action=suggested_action or "人工确认并联系厂商",
            vendor="—",
            extra_lines=[],
        )
    consecutive = 0
    log_path = repo._log_dir / f"channel_{channel_id}_{_today()}.jsonl"
    if log_path.exists():
        try:
            lines = [
                ln for ln in log_path.read_text(encoding="utf-8").splitlines()
                if ln.strip()
            ]
            # 取最后 10 条统计连续失败
            for ln in reversed(lines[-10:]):
                try:
                    d = json.loads(ln)
                except json.JSONDecodeError:
                    continue
                ev = d.get("event") or d.get("kind")
                if ev == "probe":
                    if d.get("outcome") in ("ae", "timeout", "connection_error", "rejected"):
                        consecutive += 1
                    else:
                        break
                elif ev == "state_transition":
                    break
        except OSError:
            pass
    return IncidentDraft(
        channel_id=channel_id,
        channel_pk=row.id,
        current_state=row.status,
        consecutive_failures=consecutive,
        last_success_ts=(
            row.last_success_ts.isoformat() if row.last_success_ts else ""
        ),
        last_ack_message_id=row.last_ack_message_id or "",
        failure_class=failure_class,
        failure_reason=reason,
        suggested_action=suggested_action,
        vendor=row.vendor or "—",
        extra_lines=[],
    )


def cmd_incident_draft(args: argparse.Namespace) -> int:
    draft = _build_incident_draft_from_channel(
        args.channel,
        failure_class=args.failure_class,
        reason=args.reason,
        suggested_action=args.suggested_action,
    )
    mailer = ChannelMailer(draft_dir=args.draft_dir)
    try:
        result = mailer.send_draft(args.channel, draft)
    except Exception as exc:  # noqa: BLE001
        _console.print(f"[red]生成草稿失败[/red] {format_error('E099', str(exc))}")
        return int(ExitCode.UNKNOWN)

    if args.json:
        payload = {
            "status": result.status,
            "channel": args.channel,
            "draft_path": str(result.path),
            "size_bytes": result.size_bytes,
            "subject": draft.render_subject(),
            "body_preview": draft.render_body()[:240],
        }
        _console.print_json(json.dumps(payload, ensure_ascii=False, indent=2))
        return int(ExitCode.OK)

    table = Table(title=f"incident draft {args.channel}", show_lines=False)
    table.add_column("field", style="bold cyan", no_wrap=True)
    table.add_column("value")
    table.add_row("status", result.status)
    table.add_row("channel", args.channel)
    table.add_row("draft_path", str(result.path))
    table.add_row("size_bytes", str(result.size_bytes))
    table.add_row("subject", draft.render_subject())
    _console.print(table)
    _console.print(
        f"\n[dim]下一步：[/dim] [cyan]itops channel incident send "
        f"--draft {result.path} --channel {args.channel} --confirm[/cyan]"
    )
    return int(ExitCode.OK)


def cmd_incident_send(args: argparse.Namespace) -> int:
    if not args.confirm:
        _console.print(
            "[yellow]dry-run[/yellow] 未传 --confirm；本次不会触达 SMTP。"
        )
        _console.print(
            f"要真正发出，请执行：[cyan]itops channel incident send "
            f"--draft {args.draft} --channel {args.channel} --confirm[/cyan]"
        )
        return int(ExitCode.OK)

    draft = _build_incident_draft_from_channel(
        args.channel, failure_class=args.failure_class
    )
    mailer = ChannelMailer()
    try:
        result = mailer.send_draft(
            args.channel, draft, draft_path=args.draft, confirm=True
        )
    except Exception as exc:  # noqa: BLE001
        _console.print(f"[red]SMTP 发送失败[/red] {format_error('E099', str(exc))}")
        # 配置错 vs 真发送错做轻微区分
        from itops.channel.mailer import (
            ChannelMailerConfigError,
            ChannelMailerSendError,
        )
        if isinstance(exc, ChannelMailerConfigError):
            return int(ExitCode.CONFIG_MISSING)
        if isinstance(exc, ChannelMailerSendError):
            return int(ExitCode.NETWORK)
        return int(ExitCode.UNKNOWN)

    if args.json:
        payload = {
            "status": result.status,
            "channel": result.channel,
            "recipient": result.recipient,
            "draft_path": str(result.path),
            "sent_at": result.sent_at,
        }
        _console.print_json(json.dumps(payload, ensure_ascii=False, indent=2))
        return int(ExitCode.OK)

    table = Table(title=f"incident send {args.channel}", show_lines=False)
    table.add_column("field", style="bold cyan", no_wrap=True)
    table.add_column("value")
    table.add_row("status", result.status)
    table.add_row("channel", result.channel)
    table.add_row("recipient", result.recipient)
    table.add_row("draft_path", str(result.path))
    table.add_row("sent_at", result.sent_at)
    _console.print(table)
    return int(ExitCode.OK)


def main(argv: Sequence[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    if args.command == "probe":
        return cmd_probe(args)
    if args.command == "list":
        return cmd_list(args)
    if args.command == "show":
        return cmd_show(args)
    if args.command == "incident":
        if args.incident_command == "draft":
            return cmd_incident_draft(args)
        if args.incident_command == "send":
            return cmd_incident_send(args)
        parser.error(f"unknown incident subcommand: {args.incident_command}")
    parser.error(f"unknown channel subcommand: {args.command}")
    return int(ExitCode.BAD_USAGE)


if __name__ == "__main__":  # pragma: no cover - exercised via -m
    raise SystemExit(main())
