"""
test_demo_sh.py — 端到端验证 demo.sh 能在 mock 环境下拉起所有依赖并触发 ingest

要求:
  1. demo.sh 必须以 bash 解释 (shutil.which("bash") 可用, 否则 skip)
  2. 4 个端口 (8080 dashboard / 9999 imap / 9998 fhir / 9997 mllp) 必须全部 listening
  3. 至少 1 条 ticket 必须落到 demo 用的 sqlite
  4. demo.sh 关闭后, 端口应当释放 (释放失败不视为测试失败 — trap 有竞态)

设计: 这个测试在 pytest 中跑完一次后, demo 进程立刻被 teardown kill,
不在 CI 内存留常驻进程。
"""
from __future__ import annotations

import os
import shutil
import socket
import sqlite3
import subprocess
import sys
import time
from pathlib import Path

import pytest

PROJECT_DIR = Path(__file__).resolve().parents[1]
DEMO_SH = PROJECT_DIR / "demo.sh"
LOGS_DIR = PROJECT_DIR / "logs" / "demo"
PYTHON = sys.executable


def _to_bash_path(p: Path) -> str:
    """Convert a Windows path to a path bash on Cygwin can use.

    bash on Cygwin sees ``D:\\foo\\bar`` as ``D:fooround_009_20261014_225652hospital-it-opsdemo.sh``
    (no separator). Convert to a posix-style absolute path so it actually exists.
    """

    s = str(p)
    if len(s) >= 2 and s[1] == ":":
        # C:\foo -> /c/foo
        drive = s[0].lower()
        rest = s[2:].replace("\\", "/")
        return f"/{drive}{rest}"
    return s.replace("\\", "/")

DASHBOARD_PORT = 8080
IMAP_PORT = 9999
FHIR_PORT = 9998
MLLP_PORT = 9997

# 端口顺序与 demo.sh 启动顺序一致 (mocks 先, dashboard 后)
EXPECTED_PORTS = [
    (MLLP_PORT, "mllp-mock"),
    (FHIR_PORT, "fhir-mock"),
    (IMAP_PORT, "imap-mock"),
    (DASHBOARD_PORT, "dashboard"),
]


# ---- helpers ----------------------------------------------------------------


def _has_bash() -> bool:
    return shutil.which("bash") is not None


def _port_listening(host: str, port: int, timeout: float = 1.0) -> bool:
    try:
        with socket.create_connection((host, port), timeout=timeout):
            return True
    except (OSError, ConnectionRefusedError):
        return False


def _wait_any_port(host: str, port: int, deadline_s: float) -> bool:
    end = time.time() + deadline_s
    while time.time() < end:
        if _port_listening(host, port, timeout=0.5):
            return True
        time.sleep(0.3)
    return False


# ---- 1) demo.sh 自身存在且 shebang 正确 ------------------------------------


def test_demo_sh_exists():
    assert DEMO_SH.exists(), f"demo.sh 不存在: {DEMO_SH}"
    assert DEMO_SH.stat().st_size > 500, "demo.sh 太小 (<500 字节)"


def test_demo_sh_shebang():
    first = DEMO_SH.read_text(encoding="utf-8").splitlines()[0]
    assert first.startswith("#!/usr/bin/env bash"), (
        f"demo.sh shebang 应为 #!/usr/bin/env bash, 实际: {first}"
    )


def test_demo_sh_mentions_3_mocks_and_dashboard():
    text = DEMO_SH.read_text(encoding="utf-8")
    for kw in ("mllp-mock", "fhir-mock", "imap-mock", "dashboard"):
        assert kw in text, f"demo.sh 缺少关键字 {kw!r}"


# ---- 2) 真正跑一次 demo.sh ----------------------------------------------------


@pytest.mark.skipif(not _has_bash(), reason="bash 不可用, 跳过 demo.sh e2e")
def test_demo_sh_brings_up_3_mocks_and_dashboard(tmp_path):
    """Spawn demo.sh in background; assert 4 ports listen + 1 ticket in DB.

    端口分配用 9997-9999 + 8080 (demo.sh 内置默认值), 与 README 一致。
    """
    env = os.environ.copy()
    # 用临时目录放 sqlite, 不污染默认 DB_PATH
    demo_db_dir = tmp_path / "demo"
    demo_db_dir.mkdir()
    env["DB_PATH"] = str(demo_db_dir / "state.sqlite")
    env["TRACE_LOG_DIR"] = str(demo_db_dir / "trace")
    # 禁用真实 LLM / SMTP / webhook
    env["MODEL_API_KEY"] = "sk-test-mock"
    env["WECOM_BOT_TOKEN"] = ""
    # demo.sh 自己的端口 (保持默认 8080/9997-9999, 不让测试改)
    demo_log = tmp_path / "demo.stdout.log"
    with open(demo_log, "w", encoding="utf-8") as logf:
        # Windows native bash.exe 在 argv 模式下会把 D:\foo 当成 D:foo (反斜杠=转义);
        # 用 shell=True + 双引号把脚本路径包起来, 避免反斜杠被吞
        proc = subprocess.Popen(
            f'bash "{DEMO_SH}"',
            cwd=str(PROJECT_DIR),
            env=env,
            stdout=logf,
            stderr=subprocess.STDOUT,
            text=True,
            shell=True,
        )

    try:
        # 等 4 个端口 (按启动顺序)
        for port, name in EXPECTED_PORTS:
            ok = _wait_any_port("127.0.0.1", port, deadline_s=25.0)
            assert ok, (
                f"demo.sh 启动后端口 {port} ({name}) 未在 25s 内 listening; "
                f"demo pid={proc.pid}; demo stdout: {demo_log}; "
                f"demo 子日志: {LOGS_DIR}"
            )

        # 给 ingest 一点时间落库
        # — demo.sh 设了 ITOOLS_DRAFT_MODE=1, ingest 走 dedupe+rule, 几秒即可
        time.sleep(4.0)

        # 验证 sqlite 里至少有 1 条 ticket
        db_path = demo_db_dir / "state.sqlite"
        assert db_path.exists(), (
            f"DB_PATH={db_path} 未生成; demo.sh ingest 步骤可能未跑"
        )
        with sqlite3.connect(db_path) as conn:
            cur = conn.execute("SELECT name FROM sqlite_master WHERE type='table'")
            tables = {row[0] for row in cur.fetchall()}
        # 至少要有 ticket 主表
        ticket_like = {t for t in tables if "ticket" in t.lower()}
        assert ticket_like, (
            f"sqlite 中找不到 ticket 表; 现有表: {sorted(tables)}"
        )
        ticket_table = next(iter(ticket_like))
        with sqlite3.connect(db_path) as conn:
            n = conn.execute(f"SELECT COUNT(*) FROM {ticket_table}").fetchone()[0]
        assert n >= 1, (
            f"ticket 表 {ticket_table} 没有任何行, ingest 步骤可能未生效"
        )
    finally:
        # 关 demo — 给它 5s 自杀, 5s 后 SIGKILL
        try:
            proc.terminate()
            try:
                proc.wait(timeout=5)
            except subprocess.TimeoutExpired:
                proc.kill()
                proc.wait(timeout=2)
        except Exception:
            pass

        # 避免在 Windows 上句柄没释放, 短暂 sleep 让端口回收
        time.sleep(0.5)
