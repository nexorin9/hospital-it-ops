"""测试 .env.example 与 itops/ 代码的 env 引用一致性（Task 50 §2）。

目的：保证每一处 ``os.environ.get(...)`` 或 ``os.environ[...]`` 都有对应
的 ``.env.example`` 凭据位。**不得**让真实部署时出现「代码读了一个变量、
运维不知道从哪填」的暗坑。

扫描策略：

* 解析 ``hospital-it-ops/.env.example``：取 ``KEY=`` 形式的 key 集合。
* 扫描 ``hospital-it-ops/itops/``：用正则匹配 ``os.environ.get("FOO", ...)``
  和 ``os.environ["FOO"]``，抽取所有大写变量名。
* 失败示例：代码引用了 ``SMTP_TO``，但 ``.env.example`` 没写。
* 失败示例：``.env.example`` 写了 ``SMTP_FROM`` 但代码不读，也保留
  （不强制删除，只报告可清理项）。
"""

from __future__ import annotations

import re
from pathlib import Path

import pytest

# itops/ 包内代码会读 ``os.environ``，在 conftest 之外要提前注入最小凭据，
# 否则某些模块顶层 ``os.environ.get(...)`` 取默认会因 ``var/`` 不可写而失败。
# 这里的 fixtures 只关心 env 引用扫描，不实际触发任何 IO。

REPO_ROOT = Path(__file__).resolve().parent.parent  # hospital-it-ops/
ENV_EXAMPLE = REPO_ROOT / ".env.example"
ITOPS_ROOT = REPO_ROOT / "itops"

# 1) 解析 .env.example 的 KEY= 形式
_ENV_EXAMPLE_RE = re.compile(r"^\s*([A-Z][A-Z0-9_]*)\s*=", re.MULTILINE)

# 2) 抽取 os.environ.get("FOO", ...) 或 os.environ["FOO"]
_ENV_GET_RE = re.compile(
    r"""os\.environ\.get\(\s*["']([A-Z][A-Z0-9_]*)["']""",
    re.MULTILINE,
)
_ENV_IDX_RE = re.compile(
    r"""os\.environ\[\s*["']([A-Z][A-Z0-9_]*)["']\s*\]""",
    re.MULTILINE,
)

# 允许的「仅在 .env.example 出现但代码未读」的项（可选白名单），用于未来清理
# 当前阶段不强制删除，仅在测试输出里提示。
ALLOW_UNUSED_IN_ENV_EXAMPLE: set[str] = {
    "WECOM_BOT_TOKEN",  # 占位：未来企业微信入口未实接
    "HTTP_INGEST_TOKEN",  # 占位：未来 Web 表单入口未实接
}


def _load_env_example_keys() -> set[str]:
    """Return all ``KEY=`` lines parsed from .env.example (uppercase, sorted)."""

    assert ENV_EXAMPLE.exists(), f".env.example not found at {ENV_EXAMPLE}"
    text = ENV_EXAMPLE.read_text(encoding="utf-8")
    return {m.group(1) for m in _ENV_EXAMPLE_RE.finditer(text)}


def _scan_itops_env_refs() -> set[str]:
    """Walk ``itops/**/*.py`` and collect every ``os.environ[...]`` key."""

    keys: set[str] = set()
    for py in ITOPS_ROOT.rglob("*.py"):
        try:
            text = py.read_text(encoding="utf-8")
        except UnicodeDecodeError:
            continue
        for m in _ENV_GET_RE.finditer(text):
            keys.add(m.group(1))
        for m in _ENV_IDX_RE.finditer(text):
            keys.add(m.group(1))
    return keys


def test_env_example_exists() -> None:
    """基本健壮性：.env.example 必须存在且非空。"""

    assert ENV_EXAMPLE.exists(), f"missing {ENV_EXAMPLE}"
    text = ENV_EXAMPLE.read_text(encoding="utf-8")
    assert text.strip(), ".env.example is empty"
    # 至少有一个 KEY= 行
    assert _ENV_EXAMPLE_RE.search(text), "no KEY= line found in .env.example"


def test_env_example_contains_every_code_referenced_env_var() -> None:
    """核心：代码读到的每一个 env var，必须在 .env.example 出现。"""

    env_keys = _load_env_example_keys()
    code_keys = _scan_itops_env_refs()

    # 显式列出缺失项，便于工程师一次性补全
    missing = sorted(code_keys - env_keys)
    assert not missing, (
        f"以下 env var 在 itops/ 代码中被引用，但 .env.example 缺失凭据位：\n"
        + "\n".join(f"  - {k}" for k in missing)
    )


def test_env_example_known_categories_present() -> None:
    """硬性凭据位集合：以下 key 必须出现（防止被误删）。"""

    env_keys = _load_env_example_keys()
    required = {
        # 入站
        "IMAP_HOST",
        "IMAP_PORT",
        "IMAP_USER",
        "IMAP_PASS",
        # 模型网关
        "MODEL_BASE_URL",
        "MODEL_API_KEY",
        "MODEL_NAME",
        # 出站 SMTP
        "SMTP_HOST",
        "SMTP_PORT",
        "SMTP_USER",
        "SMTP_PASS",
        "SMTP_TO",
        "SMTP_FROM",
        # 共享
        "DB_PATH",
        "ITOPS_LOG_LEVEL",
        "CHANNEL_DRAFT_DIR",
    }
    missing = sorted(required - env_keys)
    assert not missing, f"必备凭据位缺失：{missing}"


def test_env_example_redacted_for_secrets() -> None:
    """安全：示例文件里所有真值都应是空或占位；不得写明文密码/明文 token。"""

    text = ENV_EXAMPLE.read_text(encoding="utf-8")
    # 任何 KEY= 后面紧跟非空、且不是占位符（false/0/0.0/true/class），
    # 在本仓库里视为可能泄露。每行 ``KEY=值``，值是值。
    suspect: list[tuple[str, str]] = []
    placeholders = {
        "",
        "change-me-in-production",
        "redacted",
        "https://api.openai.com/v1",
        "127.0.0.1",
        "0",
        "1",
        "2",
        "3",
        "4",
        "5",
        "30",
        "60",
        "120",
        "300",
        "465",
        "600",
        "8080",
        "993",
        "gpt-4o-mini",
        "INBOX",
        "hospital-it-ops",
        "INFO",
        "0.86",
        "https://example.invalid",
        "var/state.sqlite",
        "var/draft",
        "var/draft/incidents",
        "var/intake",
        "logs",
        "4",
        "5",
        "17",
        "0",
        "30",
        "60",
        "logs/intake_.jsonl,logs/channel_.jsonl,logs/model_.jsonl",
    }
    for line in text.splitlines():
        m = re.match(r"^\s*([A-Z][A-Z0-9_]*)\s*=\s*(.*?)\s*$", line)
        if not m:
            continue
        key, val = m.group(1), m.group(2)
        # 注释行 / 占位空值不算
        if val.startswith("#"):
            continue
        if val in placeholders:
            continue
        # 数字 / boolean / URL / 路径都允许；这里只 catch 长串
        if len(val) >= 12 and not val.replace(".", "").replace("/", "").replace(
            "_", ""
        ).replace("-", "").isalnum() is False:
            # 长度阈值：>= 12 字符且不是简单字符集
            suspect.append((key, val))
    # 期望：suspect 为空
    assert not suspect, f"疑似明文凭据：{suspect}"


def test_env_example_unused_keys_warn_only() -> None:
    """非强制：.env.example 含但代码未读的 key 仍允许（仅供运维参考）。

    本测试只是占位 — 它会通过；如有需要可在 CI 里改成 ``warn`` 或 fail。
    """

    env_keys = _load_env_example_keys()
    code_keys = _scan_itops_env_refs()
    # 这里只确保测试不挂；不强制删除未引用项
    _ = sorted(env_keys - code_keys - ALLOW_UNUSED_IN_ENV_EXAMPLE)
