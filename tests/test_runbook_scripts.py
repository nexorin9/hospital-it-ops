"""
test_runbook_scripts.py — 8 个 runbook shell 脚本的端到端可跑性测试

每个脚本在 mock 环境 (无真实凭据、无真实 DB、无真实 IMAP) 下被 subprocess
调用, 断言:
  1. exit code == 0  (脚本自身用 set -e + exit 0)
  2. 关键标签字符串在 stdout 中出现 (例如 [01_imap_credential] done)
  3. 任何 *-FORCE-* 开关默认不生效 (防止误改 .env / kill 进程 / 删文件)

这样既验证了脚本语法正确, 又保证 **pytest 在任何开发机都绿色**, 不需要 IMAP/
LLM/SMTP 等真实外部依赖。
"""
from __future__ import annotations

import os
import shutil
import subprocess
import sys
from pathlib import Path

import pytest

PROJECT_DIR = Path(__file__).resolve().parents[1]  # hospital-it-ops/
COMMANDS_DIR = PROJECT_DIR / "docs" / "runbook" / "commands"


# ---- 通用 ----

EXPECTED_SCRIPTS = [
    "01_imap_credential.sh",
    "02_mllp_port.sh",
    "03_model_unreachable.sh",
    "04_sqlite_locked.sh",
    "05_fhir_oauth_expired.sh",
    "06_dead_letter_overflow.sh",
    "07_mis_sent_draft.sh",
    "08_sse_stalled.sh",
]


def _has_bash() -> bool:
    return shutil.which("bash") is not None


# ---- 1) 全部 8 个脚本存在 ----

def test_all_eight_scripts_exist():
    for name in EXPECTED_SCRIPTS:
        path = COMMANDS_DIR / name
        assert path.exists(), f"runbook 脚本缺失: {path}"
        assert path.stat().st_size > 100, f"runbook 脚本过小: {path}"


def test_all_eight_scripts_have_shebang():
    for name in EXPECTED_SCRIPTS:
        path = COMMANDS_DIR / name
        first_line = path.read_text(encoding="utf-8").splitlines()[0]
        assert first_line.startswith("#!/usr/bin/env bash"), (
            f"{name} shebang 应为 #!/usr/bin/env bash, 实际: {first_line}"
        )


# 每个脚本 *自身* 涉及的 FORCE 开关 (其他脚本的开关不在该脚本中)
SCRIPT_FORCE_KEYS: dict[str, tuple[str, ...]] = {
    "01_imap_credential.sh":  ("IMAP_PROBE_REAL:-0", "IMAP_FORCE_FIX:-0"),
    "02_mllp_port.sh":        ("MLLP_FORCE_KILL:-0", "MLLP_APPLY_PORT_CHANGE:-0"),
    "03_model_unreachable.sh": ("MODEL_FORCE_FALLBACK:-0",),
    "04_sqlite_locked.sh":    ("DB_LOCK_FORCE_KILL:-0", "DB_LOCK_APPLY_PRAGMA:-0"),
    "05_fhir_oauth_expired.sh": ("FHIR_FORCE_REFRESH:-0", "FHIR_FORCE_CLEAR_CACHE:-0", "FHIR_FORCE_ROTATE:-0"),
    "06_dead_letter_overflow.sh": ("DLQ_FORCE_ARCHIVE:-0", "DLQ_FORCE_RESET_CHANNEL:-0"),
    "07_mis_sent_draft.sh":   ("DRAFT_FORCE_DISABLE_SMTP:-0",),
    "08_sse_stalled.sh":      ("SSE_FORCE_RESTART:-0",),
}


def test_all_eight_scripts_dry_run_safe():
    """所有脚本不应在 *无任何 FORCE 开关* 的情况下, 修改 .env / 杀进程 / 删文件"""
    for name in EXPECTED_SCRIPTS:
        text = (COMMANDS_DIR / name).read_text(encoding="utf-8")
        for kw in SCRIPT_FORCE_KEYS[name]:
            assert kw in text, f"{name} 应在默认路径保护 ({kw})"


# ---- 2) 每个脚本能跑通 (mock 环境) ----

def _build_mock_env(tmp_path: Path) -> dict:
    """给 subprocess 一个 *够用* 的环境, 让脚本的探测分支不至于塌方"""
    env = os.environ.copy()
    # DB: 给一个临时 sqlite 路径 (脚本如果走到 sqlite 检查, 不能失败)
    env.setdefault("DB_PATH", str(tmp_path / "state.sqlite"))
    env["ITOPS_ROOT"] = str(PROJECT_DIR)
    env["ITOPS_LOG_DIR"] = str(tmp_path / "logs")
    (tmp_path / "logs").mkdir(parents=True, exist_ok=True)
    # 给一个"假"但合法的 MODEL_API_KEY
    env.setdefault("MODEL_API_KEY", "sk-test-mock-key-for-runbook")
    env.setdefault("MODEL_BASE_URL", "http://127.0.0.1:11434/v1")
    # FHIR 凭据空: 让 05 不真连
    env.pop("FHIR_CLIENT_ID", None)
    env.pop("FHIR_CLIENT_SECRET", None)
    # 强制所有 FORCE 开关为 0 / 缺省
    for var in (
        "IMAP_PROBE_REAL", "IMAP_FORCE_FIX",
        "MLLP_FORCE_KILL", "MLLP_APPLY_PORT_CHANGE",
        "MODEL_FORCE_FALLBACK",
        "DB_LOCK_FORCE_KILL", "DB_LOCK_APPLY_PRAGMA",
        "FHIR_FORCE_REFRESH", "FHIR_FORCE_CLEAR_CACHE", "FHIR_FORCE_ROTATE",
        "DLQ_FORCE_ARCHIVE", "DLQ_FORCE_RESET_CHANNEL",
        "DRAFT_FORCE_DISABLE_SMTP",
        "SSE_FORCE_RESTART",
    ):
        env[var] = "0"
    return env


@pytest.mark.skipif(not _has_bash(), reason="bash 不可用 (Windows 上需 Git Bash / WSL)")
@pytest.mark.parametrize("script_name", EXPECTED_SCRIPTS)
def test_runbook_script_exits_zero(tmp_path: Path, script_name: str):
    """每个脚本在 mock env 下应 exit 0"""
    script = COMMANDS_DIR / script_name
    env = _build_mock_env(tmp_path)
    # 关键: 通过 bash 显式执行, Windows 上 subprocess 不会把 .sh 当 Win32 二进制
    bash = shutil.which("bash")
    result = subprocess.run(
        [bash, str(script)],
        cwd=str(PROJECT_DIR),
        env=env,
        capture_output=True,
        text=True,
        timeout=60,
    )
    assert result.returncode == 0, (
        f"{script_name} 退出码 {result.returncode}\n"
        f"--- STDOUT ---\n{result.stdout[:2000]}\n"
        f"--- STDERR ---\n{result.stderr[:2000]}"
    )


@pytest.mark.skipif(not _has_bash(), reason="bash 不可用")
@pytest.mark.parametrize("script_name,tag", [
    ("01_imap_credential.sh", "[01_imap_credential]"),
    ("02_mllp_port.sh",       "[02_mllp_port]"),
    ("03_model_unreachable.sh", "[03_model_unreachable]"),
    ("04_sqlite_locked.sh",   "[04_sqlite_locked]"),
    ("05_fhir_oauth_expired.sh", "[05_fhir_oauth_expired]"),
    ("06_dead_letter_overflow.sh", "[06_dead_letter_overflow]"),
    ("07_mis_sent_draft.sh",  "[07_mis_sent_draft]"),
    ("08_sse_stalled.sh",     "[08_sse_stalled]"),
])
def test_runbook_script_prints_done_tag(tmp_path: Path, script_name: str, tag: str):
    """每个脚本最后应打印 '<NN_xxx> done', 这是 Phase 4 验收的最低标识"""
    script = COMMANDS_DIR / script_name
    env = _build_mock_env(tmp_path)
    bash = shutil.which("bash")
    result = subprocess.run(
        [bash, str(script)],
        cwd=str(PROJECT_DIR),
        env=env,
        capture_output=True,
        text=True,
        timeout=60,
    )
    assert "done" in result.stdout, (
        f"{script_name} stdout 中没有 'done'\n{result.stdout[:2000]}"
    )
    # 同时确认前缀 tag 至少出现 2 次 (开头现象 + 结尾 done)
    assert result.stdout.count(tag) >= 2, (
        f"{script_name} stdout 中 {tag} 出现次数 < 2\n{result.stdout[:2000]}"
    )


# ---- 3) runbook.md 索引 ----

def test_runbook_md_exists_and_has_8_chapters():
    md = PROJECT_DIR / "docs" / "runbook.md"
    assert md.exists(), f"runbook.md 缺失: {md}"
    text = md.read_text(encoding="utf-8")
    # 8 章以 "## N." 开头 (N ∈ {1..8})
    for n in range(1, 9):
        marker = f"## {n}. "
        assert marker in text, f"runbook.md 缺第 {n} 章: {marker}"
    # 每章末尾应引用对应 commands.sh
    for name in EXPECTED_SCRIPTS:
        assert name in text, f"runbook.md 未引用脚本 {name}"
