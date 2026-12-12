"""``python -m itops alert ...`` 子命令。

提供两个面向信息科值班的运维动作：

- ``alert list [--limit N]``  —— 查看最近 ``N`` 条（默认 100）状态
  非法迁移记录。纯本地读，不调 LLM，**不需要 MODEL_* 凭据**。
- ``alert check [--threshold N] [--webhook URL]``  —— 重算过去 1 小时
  拦截次数；超过阈值时 POST 一条 ``{"text", "count", "threshold"}``
  到 ``NOTIFY_WEBHOOK_URL``（或 ``--webhook`` 覆盖）。可被 cron /
  systemd timer 5 分钟跑一次，作为「被滥推状态」的旁路告警。

设计原则
--------

1. **只读 alerts 表**（``list``）或**只做一次聚合 + 一次 POST**（``check``），
   不修改任何业务行。``alerts`` 表由 :class:`StateGuard` 在拦截时
   写入；CLI 不在这里再追加行（避免重复计数）。
2. **不需要 LLM 凭据**——和 :mod:`itops.common.audit` 一样，走
   ``_NO_GATE_SUBCOMMANDS`` 旁路。
3. 输出格式为**机器可读 + 人类可读**：默认 ``ts|entity|id|from|to|actor|reason``，
   一行一条；可被 ``awk`` / ``grep`` 直接切分。人类看 ``head -20``
   也能秒懂。
"""

from __future__ import annotations

import argparse
import sys
from typing import Sequence

from itops.common.alerts import (
    AlertsRepository,
    notify_webhook_if_threshold,
)


def build_alert_parser() -> argparse.ArgumentParser:
    """构造 ``itops alert`` 子命令的 argparse。"""

    parser = argparse.ArgumentParser(
        prog="itops alert",
        description=(
            "状态非法迁移告警（安全审计）：\n"
            "  list    列出最近 N 条（默认 100）告警记录\n"
            "  check   聚合过去 1 小时次数；超过阈值时推 webhook"
        ),
    )
    sub = parser.add_subparsers(dest="alert_command", required=True)

    p_list = sub.add_parser("list", help="列出最近 N 条告警记录（默认 100）")
    p_list.add_argument(
        "--limit", type=int, default=100,
        help="返回行数上限（默认 100，最大 1000）",
    )

    p_check = sub.add_parser(
        "check",
        help="聚合过去 1 小时次数；超过阈值时推 webhook",
    )
    p_check.add_argument(
        "--threshold", type=int, default=10,
        help="触发 webhook 的最小次数（默认 10）",
    )
    p_check.add_argument(
        "--webhook", default=None,
        help="可选：覆盖 $NOTIFY_WEBHOOK_URL；空字符串显式禁用",
    )
    return parser


def _format_row(row) -> str:
    """把 alerts 表的一行格式化成 ``\\t`` 分隔的可读字符串。"""

    ts = row.ts.isoformat() if row.ts is not None else ""
    actor = row.actor or ""
    reason = (row.reason or "").replace("\t", " ").replace("\n", " ")
    return f"{ts}\t{row.entity_type}\t{row.entity_id}\t{row.from_state}\t{row.to_state}\t{actor}\t{reason}"


def cmd_list(args: argparse.Namespace) -> int:
    """实现 ``alert list``。"""

    rows = AlertsRepository.list_recent(limit=args.limit)
    if not rows:
        print("(no alerts)", file=sys.stdout)
        return 0
    print(
        "ts\tentity\tid\tfrom\tto\treason(actor)actor",
        file=sys.stdout,
    )
    for row in rows:
        print(_format_row(row), file=sys.stdout)
    return 0


def cmd_check(args: argparse.Namespace) -> int:
    """实现 ``alert check``。"""

    if args.webhook is not None:
        url = args.webhook
    else:
        # Read once at call time so the operator can override
        # NOTIFY_WEBHOOK_URL per cron run without restarting anything.
        import os
        url = os.environ.get("NOTIFY_WEBHOOK_URL", "")

    result = notify_webhook_if_threshold(url=url, threshold=args.threshold)
    print(
        f"count={result.count} threshold={result.threshold} "
        f"sent={str(result.sent).lower()} status={result.status_code} "
        f"reason={result.reason}",
        file=sys.stdout,
    )
    return 0 if result.sent or result.reason == "below_threshold" else 0


def main(argv: Sequence[str] | None = None) -> int:
    """CLI 入口。``python -m itops alert ...`` 走这里。"""

    parser = build_alert_parser()
    args = parser.parse_args(argv)
    if args.alert_command == "list":
        return int(cmd_list(args))
    if args.alert_command == "check":
        return int(cmd_check(args))
    parser.print_usage(sys.stderr)
    return 2


__all__ = ["build_alert_parser", "main"]
