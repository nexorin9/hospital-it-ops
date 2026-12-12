"""``python -m itops …`` entry point.

Dispatches to the per-domain subcommand CLIs:

    python -m itops ticket …    → itops.ticket.cli.main
    python -m itops channel …   → itops.channel.cli.main
    python -m itops dashboard … → itops.dashboard.cli.main
    python -m itops serve       → 并行启动 IMAP 入站 + dashboard

Each subcommand CLI is responsible for its own ``build_parser()`` /
``cmd_xxx()`` set; this dispatcher only routes by the first positional
argument. Subcommands not yet implemented exit 2 (BAD_USAGE) with a clear
message — the operator should be able to read the error and tell which
domain is still under construction.

``python -m itops serve`` 是常驻组合入口，把两个独立的常驻进程
（``ticket serve-intake`` 走 IMAP，``dashboard serve`` 走 HTTP）放在
同一父进程下并行跑。父进程负责信号转发和子进程清理；任一子进程退出
非零都会让整个组合退出，便于 systemd / 任务计划发现失败。两个子进程
的日志通过各自的 logger 写到 var/log/ 下，不会被父进程吞掉。

Examples
--------
::

    python -m itops --help                        # 顶层子命令速查
    python -m itops ticket --help                 # ticket 子命令速查
    python -m itops ticket ingest "his 挂了"     # CLI 端到端 ingest
    python -m itops ticket list --status intake
    python -m itops ticket dispatch 1 --actor operator
    python -m itops channel probe --channel pacs-his
    python -m itops channel incident draft --channel pacs-his
    python -m itops serve                          # 并行启动入站+dashboard

错误码速查（E001–E099，详见 ``itops.common.errors``）：

  E001 CONFIG_MISSING     (exit 2)  必填 .env 缺失
  E002 BAD_CREDENTIAL     (exit 2)  凭据无效或被拒
  E010 NETWORK_UNREACHABLE (exit 10) 3rd-party 不可达
  E020 PARSE_FAILED       (exit 20) HL7/FHIR/JSON 解析失败
  E030 MODEL_UNREACHABLE  (exit 30) LLM 端点不可达或结构不合规
  E040 ILLEGAL_STATE      (exit 40) 状态机迁移非法
  E050 DATABASE_ERROR     (exit 50) SQLite/SQLModel 异常
  E099 UNKNOWN            (exit 99) 未捕获异常

出现错误时，stderr 一律以 ``[E0xx NAME] message`` 形式输出，前 4 字符
（``[E0`` 后的 3 位数字）就是机器可读的错误码（便于 CI / 监控解析）。
"""

from __future__ import annotations

import argparse
import os
import signal
import subprocess
import sys
import threading
import time
from typing import Sequence

from itops.common.credentials import (
    MissingCredentialError,
    format_missing_credentials,
    load_credentials,
)
from itops.common.errors import ExitCode, _ERROR_REGISTRY


_DISPATCH = {
    "ticket": "itops.ticket.cli:main",
    "channel": "itops.channel.cli:main",
    "dashboard": "itops.dashboard.cli:main",
    "audit": "itops.common.audit:audit_main",
    "alert": "itops.common.alerts_cli:main",
}


# Subcommands that do **not** need MODEL_* credentials.
# ``audit`` 只读 SQLite，不调 LLM；可由信息科在无模型环境（演练/审计）下独立使用。
# ``alert`` 同样只读 alerts 表 + 可选 webhook POST，值班场景必须可在无 LLM 环境运行。
_NO_GATE_SUBCOMMANDS: frozenset[str] = frozenset({"audit", "alert"})


_SUBCOMMAND_HELP = {
    "ticket": "工单池：ingest / list / show / dispatch / acknowledge / "
              "resolve / archive / serve-intake / report / priority",
    "channel": "通道自愈：probe / list / show / incident {draft,send}",
    "dashboard": "仪表盘 HTTP 服务：serve",
    "audit": "审计包导出（飞检场景）：export / verify",
    "alert": "状态非法迁移告警：list / check（聚合 + 可选 webhook）",
}


def _build_top_parser() -> argparse.ArgumentParser:
    """顶层 argparse。

    顶层用 argparse 而非手写 usage 输出，是为了 ``--help`` 行为对
    shell/Tmux/系统调度器友好（脚本里 ``python -m itops --help | less``
    能直接读）。子命令速查（不展开子命令的子参数）通过 description 与
    epilog 给出：description 列出每个子命令能干什么，epilog 列出
    错误码体系（便于运维 grep）。
    """

    parser = argparse.ArgumentParser(
        prog="itops",
        description=(
            "信息科工单与通道自愈系统：CLI 入口。\n"
            "\n"
            "顶层子命令（每个子命令都可单独 --help 查看完整参数）：\n"
            "  ticket     工单池：ingest / list / show / dispatch / acknowledge /\n"
            "             resolve / archive / priority / serve-intake / report\n"
            "  channel    通道自愈：probe / list / show / incident {draft,send}\n"
            "  dashboard  仪表盘服务：serve（HTTP）\n"
            "  audit      审计包导出（飞检场景）：export / verify（只读，不需要 LLM 凭据）\n"
            "  alert      状态非法迁移告警：list / check（聚合 + 可选 webhook；只读，不需要 LLM 凭据）\n"
            "  serve      组合入口：并行启动 ticket serve-intake + dashboard serve\n"
            "\n"
            "示例：\n"
            "  python -m itops ticket ingest 'his 收费系统卡死'\n"
            "  python -m itops ticket list --status intake\n"
            "  python -m itops channel probe --channel pacs-his\n"
            "  python -m itops audit export --start 2026-09-01 --end 2026-10-01 -o audit.zip\n"
            "  python -m itops alert list --limit 50\n"
            "  python -m itops alert check --threshold 10\n"
            "  python -m itops serve\n"
        ),
        epilog=(
            "错误码（stderr 形如 [E0xx NAME] message；详见 itops.common.errors）：\n"
            + "\n".join(
                f"  {code:<5} {meta['name']:<22} (exit {meta['exit']:<2})  {meta['trigger']}"
                for code, meta in sorted(_ERROR_REGISTRY.items())
            )
        ),
        formatter_class=argparse.RawDescriptionHelpFormatter,
    )
    sub = parser.add_subparsers(dest="subcommand")
    # 只为 --help 注册名字，不在这里写参数（参数由各域自己 build_parser 解析）
    for name, target in _DISPATCH.items():
        sub.add_parser(
            name,
            help=_SUBCOMMAND_HELP.get(name, target),
            add_help=False,
        )
    sub.add_parser(
        "serve",
        help="组合入口：并行启动 ticket serve-intake + dashboard serve",
        add_help=False,
    )
    return parser


def _gate_credentials() -> int | None:
    """Pre-dispatch credential gate.

    Returns ``None`` when the environment has the critical keys
    (DB_PATH, MODEL_*) and the dispatcher can proceed. Returns the
    int exit code (CONFIG_MISSING = 2) when at least one is missing —
    the message has already been written to stderr in the standard
    ``[E001 CONFIG_MISSING] …`` form so monitoring pipelines can parse
    the code and the operator can read the body in one go.
    """

    try:
        load_credentials(strict=True)
    except MissingCredentialError as exc:
        # Wrap the multi-line human message under the E001 prefix so
        # monitoring / CI can grep the first line. ``format_error`` keeps
        # the body on a single line; we append the rest as a continuation
        # block so the operator can still copy-paste the checklist.
        body = format_missing_credentials(exc)
        first, _, rest = body.partition("\n")
        sys.stderr.write(
            f"[E001 CONFIG_MISSING] {first}\n"
            + (rest + "\n" if rest else "")
        )
        return int(ExitCode.CONFIG_MISSING)
    return None


def _cmd_serve(argv: Sequence[str]) -> int:
    """Run ``ticket serve-intake`` + ``dashboard serve`` in parallel.

    Both children share the same env (which the parent inherits). The
    function blocks until either child exits with a non-zero code or
    the parent receives SIGINT / SIGTERM. On exit, both children are
    sent SIGTERM and the parent waits up to 5s for graceful shutdown
    before SIGKILL.
    """

    gate = _gate_credentials()
    if gate is not None:
        return gate

    py = sys.executable
    children: list[subprocess.Popen] = []

    def _spawn(label: str, args: list[str]) -> subprocess.Popen:
        cmd = [py, "-m", "itops", *args]
        # Inherit stdout/stderr so the operator sees both daemons'
        # logs in the same terminal session.
        proc = subprocess.Popen(
            cmd,
            env=os.environ.copy(),
            stdout=sys.stdout,
            stderr=sys.stderr,
        )
        print(f"[serve] started {label} pid={proc.pid}: {' '.join(args)}",
              file=sys.stderr, flush=True)
        return proc

    intake = _spawn("ticket-serve-intake", ["ticket", "serve-intake", *argv])
    dashboard = _spawn("dashboard-serve", ["dashboard", "serve", *argv])
    children = [intake, dashboard]

    stop_event = threading.Event()

    def _stop(_signum, _frame):  # pragma: no cover - signal path
        stop_event.set()
        for p in children:
            if p.poll() is None:
                try:
                    p.terminate()
                except Exception:
                    pass

    if threading.current_thread() is threading.main_thread():
        for sig in (signal.SIGINT, signal.SIGTERM):
            try:
                signal.signal(sig, _stop)
            except (ValueError, OSError):  # pragma: no cover
                pass

    rc = 0
    try:
        while not stop_event.is_set():
            for p in children:
                status = p.poll()
                if status is not None and status != 0:
                    print(
                        f"[serve] child pid={p.pid} exited with code {status}; "
                        f"stopping siblings.",
                        file=sys.stderr, flush=True,
                    )
                    rc = int(status) if status != 0 else 1
                    stop_event.set()
                    break
            if stop_event.is_set():
                break
            time.sleep(0.5)
    finally:
        for p in children:
            if p.poll() is None:
                try:
                    p.terminate()
                except Exception:
                    pass
        deadline = time.time() + 5.0
        for p in children:
            remaining = max(0.0, deadline - time.time())
            try:
                p.wait(timeout=remaining)
            except subprocess.TimeoutExpired:  # pragma: no cover
                try:
                    p.kill()
                except Exception:
                    pass
    return rc


def main(argv: Sequence[str] | None = None) -> int:
    argv = list(sys.argv[1:] if argv is None else argv)

    # Step 1: 顶层 argparse 仅用于 --help / -h 解析和未知子命令识别。
    # 必须**在凭据闸之前**运行：否则空 .env 下 ``python -m itops --help``
    # 会先撞 E001 退出，操作者连子命令速查都看不到（这正是本轮任务
    # 31 重点修复的"友好退出"路径之一）。
    top = _build_top_parser()
    if not argv:
        # 无参数：直接打印完整 --help（含子命令速查 + 错误码速查），
        # 退出码 0，因为这是"用户成功请求了帮助"而非错误。
        top.print_help(sys.stderr)
        return int(ExitCode.OK)
    if argv[0] in ("--help", "-h"):
        top.print_help(sys.stdout)
        return int(ExitCode.OK)

    sub = argv[0]
    # 未知子命令：先按 BAD_USAGE 退出，不进入凭据闸；避免把"输错了命令"
    # 误报成"缺配置"。
    if sub not in _DISPATCH and sub != "serve":
        top.print_usage(sys.stderr)
        print(
            f"unknown subcommand: {sub!r}; available: "
            f"{', '.join(sorted(list(_DISPATCH) + ['serve']))}",
            file=sys.stderr,
        )
        return int(ExitCode.BAD_USAGE)

    # Step 2: 凭据闸。已知子命令才会到这里；缺 MODEL_API_KEY 等会立即
    # 以 E001 退出 2，stderr 形如 ``[E001 CONFIG_MISSING] missing: ...``。
    # 但 ``audit`` 是只读 DB 子命令（飞检场景），不应要求 LLM 凭据——
    # 否则无模型环境下根本拿不到审计包。
    if sub not in _NO_GATE_SUBCOMMANDS:
        gate = _gate_credentials()
        if gate is not None:
            return gate

    # ``serve`` is a top-level convenience dispatcher implemented
    # directly in this file (it composes two domain subcommands).
    if sub == "serve":
        return int(_cmd_serve(argv[1:]))

    target = _DISPATCH[sub]
    module_name, _, attr = target.partition(":")
    import importlib

    try:
        mod = importlib.import_module(module_name)
    except ModuleNotFoundError as exc:
        print(
            f"subcommand {sub!r} is not implemented yet ({exc})",
            file=sys.stderr,
        )
        return int(ExitCode.BAD_USAGE)

    fn = getattr(mod, attr, None)
    if fn is None:
        print(
            f"subcommand {sub!r} module has no entry point {attr!r}",
            file=sys.stderr,
        )
        return int(ExitCode.BAD_USAGE)

    return int(fn(argv[1:]))


if __name__ == "__main__":  # pragma: no cover - exercised via -m
    raise SystemExit(main())
