"""``python -m itops dashboard …`` 子命令.

- ``serve``            — 启动 uvicorn（host/port 从 .env DASHBOARD_HOST/PORT 读）
- ``transition``       — CLI 方式推进工单状态机（绕开 Web 也能用）
- ``status``           — 打印当前三泳道计数

设计上：``serve`` 是常驻；``transition`` 和 ``status`` 是排障 / 临时任务，
无需启动 uvicorn 即可工作。
"""

from __future__ import annotations

import argparse
import sys
from typing import Sequence

from itops.common.db import init_db
from itops.common.errors import ExitCode
from itops.ticket.machine import TICKET_TRANSITIONS, TicketStateMachine

from itops.dashboard.routes import LANE_GROUPS


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="itops dashboard",
        description="P1 Web 看板 + 工单状态推进 CLI",
    )
    sub = parser.add_subparsers(dest="command", required=True)

    # ---- serve ----------------------------------------------------------
    p_serve = sub.add_parser(
        "serve",
        help="启动 Web 看板服务（默认 127.0.0.1:8080）",
        description=(
            "启动 uvicorn，监听 DASHBOARD_HOST / DASHBOARD_PORT（默认 127.0.0.1:8080）。\n"
            "提供三个端点：\n"
            "  GET  /                          三泳道首页\n"
            "  GET  /sse                       SSE 实时工单事件流\n"
            "  POST /api/tickets/{id}/transition  推进工单状态机"
        ),
    )
    p_serve.add_argument("--host", default=None, help="监听地址（默认读 DASHBOARD_HOST 环境变量）")
    p_serve.add_argument("--port", default=None, type=int, help="监听端口（默认读 DASHBOARD_PORT）")
    p_serve.add_argument("--reload", action="store_true", help="开发模式自动重载（默认关闭）")

    # ---- transition -----------------------------------------------------
    p_tx = sub.add_parser(
        "transition",
        help="推进工单状态机（不依赖 Web）",
        description="CLI 入口推进 ticket 状态机；与 Web /api/tickets/{id}/transition 共享底层。",
    )
    p_tx.add_argument("ticket_id", type=int, help="ticket id（数字）")
    p_tx.add_argument("--to", required=True, dest="to_state", help="目标状态，例如 classified")
    p_tx.add_argument("--actor", default="operator-cli", help="操作人（写入 state_log）")
    p_tx.add_argument("--reason", default="", help="迁移原因（写入 state_log）")

    # ---- status ---------------------------------------------------------
    p_status = sub.add_parser(
        "status",
        help="打印当前三泳道计数",
    )
    p_status.add_argument(
        "--json", action="store_true", help="以 JSON 形式输出（默认是文本）"
    )

    return parser


def cmd_serve(args: argparse.Namespace) -> int:
    import uvicorn

    host = args.host or __import__("os").environ.get("DASHBOARD_HOST", "127.0.0.1")
    port = int(args.port or __import__("os").environ.get("DASHBOARD_PORT", "8080"))
    # uvicorn.run 支持 factory=True 直接 import 我们的 create_app
    uvicorn.run(
        "itops.common.app:create_app",
        host=host,
        port=port,
        reload=bool(args.reload),
        factory=True,
        log_level="info",
    )
    return int(ExitCode.OK)


def cmd_transition(args: argparse.Namespace) -> int:
    from itops.common.db import Ticket, get_engine
    from sqlmodel import Session

    init_db()
    eng = get_engine()
    with Session(eng) as session:
        row = session.get(Ticket, args.ticket_id)
        if row is None:
            print(f"[E099 NOT_FOUND] ticket#{args.ticket_id} not found", file=sys.stderr)
            return int(ExitCode.BAD_USAGE)
        from_state = row.status

    if not TicketStateMachine().can_transition(from_state, args.to_state):
        allowed = TICKET_TRANSITIONS.get(from_state, [])
        print(
            f"[E040 ILLEGAL_STATE] ticket#{args.ticket_id} cannot {from_state} -> "
            f"{args.to_state} (allowed: {allowed or '∅'})",
            file=sys.stderr,
        )
        return int(ExitCode.ILLEGAL_STATE)

    try:
        TicketStateMachine().apply(
            args.ticket_id, from_state, args.to_state,
            actor=args.actor, reason=args.reason,
        )
    except Exception as exc:  # noqa: BLE001
        print(f"[E050 DATABASE] transition failed: {exc}", file=sys.stderr)
        return int(ExitCode.DATABASE)

    print(
        f"ticket#{args.ticket_id}: {from_state} -> {args.to_state} "
        f"(actor={args.actor})"
    )
    return int(ExitCode.OK)


def cmd_status(args: argparse.Namespace) -> int:
    import json as _json
    from itops.dashboard.routes import _load_tickets_by_lane

    init_db()
    lanes = _load_tickets_by_lane()
    counts = {lane: len(items) for lane, items in lanes.items()}
    total = sum(counts.values())
    if args.json:
        print(_json.dumps(
            {"lanes": counts, "total_active": total, "groups": LANE_GROUPS},
            ensure_ascii=False, indent=2,
        ))
    else:
        print(f"active tickets: {total}")
        for lane in LANE_GROUPS:
            print(f"  {lane}  ({'/'.join(LANE_GROUPS[lane])}): {counts[lane]}")
    return int(ExitCode.OK)


def main(argv: Sequence[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    if args.command == "serve":
        return cmd_serve(args)
    if args.command == "transition":
        return cmd_transition(args)
    if args.command == "status":
        return cmd_status(args)
    print(f"unknown command: {args.command}", file=sys.stderr)
    return int(ExitCode.BAD_USAGE)


if __name__ == "__main__":  # pragma: no cover - exercised via -m
    raise SystemExit(main())
