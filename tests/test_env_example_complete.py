"""撞型自检 + .env.example 完整凭据位校验（Task 52）。

两步合一：

1. ``.env.example`` 与 ``itops/**/*.py`` 中实际读取的凭据位一致性扫描。
   用任务描述指定的正则 ``IMAP_[A-Z_]+|MLLP_[A-Z_]+|MODEL_[A-Z_]+|
   SMTP_[A-Z_]+|FHIR_[A-Z_]+|WECOM_BOT_TOKEN|HTTP_INGEST_TOKEN|
   NOTIFY_WEBHOOK_URL|WATCH_LOG_PATHS`` 抽代码里的引用；去重后必须
   全部出现在 ``.env.example``。**缺失即 fail**。

   去重策略：

   * 子串过滤：当 ``X`` 是 ``Y`` 的真子串（例如 ``FHIR_LOG_DIR`` 是
     ``IT_OPS_FHIR_LOG_DIR`` 的真子串）时只保留 ``Y``。
   * 已知 Python 标识符白名单：``IMAP_INGEST_NSN`` /
     ``MODEL_CALL_INTENT`` / ``MODEL_UNREACHABLE`` 都是模块级常量
     / 错误码，不是 ``os.environ`` 的 key。

2. ``collision_check.py`` 输出 **0 WARN**。

跑法::

    pytest hospital-it-ops/tests/test_env_example_complete.py
    python hospital-it-ops/scripts/collision_check.py
"""

from __future__ import annotations

import re
import subprocess
from pathlib import Path

import pytest

# ───────── 路径 ─────────
REPO_ROOT = Path(__file__).resolve().parent.parent  # hospital-it-ops/
ENV_EXAMPLE = REPO_ROOT / ".env.example"
ITOPS_ROOT = REPO_ROOT / "itops"
COLLISION_SCRIPT = REPO_ROOT / "scripts" / "collision_check.py"

# ───────── 任务描述里的扫描正则 ─────────
PATTERN = (
    r"IMAP_[A-Z_]+|MLLP_[A-Z_]+|MODEL_[A-Z_]+|SMTP_[A-Z_]+|FHIR_[A-Z_]+"
    r"|WECOM_BOT_TOKEN|HTTP_INGEST_TOKEN|NOTIFY_WEBHOOK_URL|WATCH_LOG_PATHS"
)
_COMPILED = re.compile(PATTERN)

# ───────── 已知 Python 标识符（非 env var） ─────────
NON_ENV_IDENTIFIERS: set[str] = {
    # intake_imap.py: ``from itops.ticket.cli import _IMAP_INGEST_NSN``
    # 前导下划线被正则吞掉，留下 IMAP_INGEST_NSN。
    "IMAP_INGEST_NSN",
    # nlu.py: ``_MODEL_CALL_INTENT = "ticket.nlu"`` —— 内部 intent 标签
    "MODEL_CALL_INTENT",
    # common/errors.py: ``MODEL_UNREACHABLE = 30`` —— 错误码 E030
    "MODEL_UNREACHABLE",
    # FHIR_LOG_DIR 是 IT_OPS_FHIR_LOG_DIR 的后缀（regex 不吞前导 IT_OPS_），
    # 真名是 IT_OPS_FHIR_LOG_DIR，FHIR_LOG_DIR 不存在。
    "FHIR_LOG_DIR",
}


def _scan_code_env_refs() -> set[str]:
    """Walk ``itops/**/*.py`` 并返回去重后的候选 key 集合。"""

    raw: set[str] = set()
    for py in ITOPS_ROOT.rglob("*.py"):
        try:
            text = py.read_text(encoding="utf-8")
        except UnicodeDecodeError:
            continue
        for m in _COMPILED.finditer(text):
            raw.add(m.group(0))

    # 1) 滤掉已知 Python 标识符
    raw -= NON_ENV_IDENTIFIERS

    # 2) 滤掉真子串：保留每个最长候选
    dedup: set[str] = set()
    for k in raw:
        if any((k != other) and (k in other) for other in raw):
            continue
        dedup.add(k)
    return dedup


def _load_env_example_keys() -> set[str]:
    """解析 ``.env.example`` 顶层 ``KEY=`` 形式。"""

    assert ENV_EXAMPLE.exists(), f".env.example 缺失：{ENV_EXAMPLE}"
    text = ENV_EXAMPLE.read_text(encoding="utf-8")
    return {m.group(1) for m in re.finditer(r"^\s*([A-Z][A-Z0-9_]*)\s*=", text, re.MULTILINE)}


# ───────── 步骤 1：env 凭据位完整 ─────────
def test_env_example_covers_all_code_refs() -> None:
    """代码里每一个候选凭据位都必须在 ``.env.example`` 出现。"""

    code_keys = _scan_code_env_refs()
    env_keys = _load_env_example_keys()
    missing = sorted(code_keys - env_keys)
    assert not missing, (
        "以下 env var 在 itops/ 代码里被引用，但 .env.example 没列凭据位：\n"
        + "\n".join(f"  - {k}" for k in missing)
    )


def test_env_example_recognised_subset_present() -> None:
    """硬性兜底：任务描述列举的 9 大类目，至少各有一个示例 key 在文件里。

    这条防线防止未来有人误把 ``.env.example`` 改空却仍想 ``passes=True``。
    """

    env_keys = _load_env_example_keys()
    families = {
        "IMAP_*": lambda k: k.startswith("IMAP_"),
        "MLLP_*": lambda k: k.startswith("MLLP_"),
        "MODEL_*": lambda k: k.startswith("MODEL_"),
        "SMTP_*": lambda k: k.startswith("SMTP_"),
        "FHIR_*": lambda k: k.startswith("FHIR_"),
        "WECOM_BOT_TOKEN": lambda k: k == "WECOM_BOT_TOKEN",
        "HTTP_INGEST_TOKEN": lambda k: k == "HTTP_INGEST_TOKEN",
        "NOTIFY_WEBHOOK_URL": lambda k: k == "NOTIFY_WEBHOOK_URL",
        "WATCH_LOG_PATHS": lambda k: k == "WATCH_LOG_PATHS",
    }
    missing = [name for name, pred in families.items() if not any(pred(k) for k in env_keys)]
    assert not missing, f"任务描述列举的凭据族名以下 .env.example 一项都没：{missing}"


# ───────── 步骤 2：撞型自检脚本 0 WARN ─────────
def test_collision_check_outputs_zero_warn() -> None:
    """``collision_check.py`` 输出 ``RESULT: OK`` 且退出码 0。"""

    assert COLLISION_SCRIPT.exists(), f"missing {COLLISION_SCRIPT}"
    result = subprocess.run(
        ["python", str(COLLISION_SCRIPT)],
        capture_output=True,
        text=True,
        cwd=REPO_ROOT.parent,  # round 根目录，collision_check.py 在此读 memory/projects.json
        timeout=30,
    )
    # 退出码 0
    assert result.returncode == 0, (
        f"collision_check.py 退出码 {result.returncode}：\n{result.stdout}\n{result.stderr}"
    )
    # 必须显式输出 RESULT: OK
    assert "RESULT: OK" in result.stdout, (
        f"collision_check.py 没有输出 RESULT: OK：\n{result.stdout}"
    )
    # 不允许撞型：显式 WARN 行（"WARN: ..." / "WARN："）或 RESULT: WARN。
    # 允许 "OK: ...（0 WARN）" 字样里的 WARN 字符。脚本标题"撞型自检"是
    # 自指，结果判定只看 RESULT 与 WARN: 起始行。
    assert "RESULT: WARN" not in result.stdout, (
        f"collision_check.py 输出 RESULT: WARN：\n{result.stdout}"
    )
    assert not re.search(r"^WARN[:：]", result.stdout, re.MULTILINE), (
        f"collision_check.py 输出含 WARN: 行：\n{result.stdout}"
    )
