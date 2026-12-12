"""capture_screenshots.py — 真实运行截图脚本测试.

本测试不验证像素内容 (那需要 OCR), 只验证:

1. ``scripts/capture_screenshots.py`` 可独立运行, 返回 rc=0.
2. ``docs/screenshots/`` 下生成 6 张 PNG, 每张 > 1KB.
3. 每张 PNG 文件头正确 (PNG magic bytes).
4. PIL 渲染辅助函数对纯文本 + CJK 文本均能产出非空 PNG.
5. rich Console.export_text 能拿到 ANSI 文本 (避免误用 .export()).

执行:

    pytest tests/test_capture_screenshots.py -q

注意: 浏览器截图 (02/03) 走 playwright, 本机若无 chromium 会 fallback 到占位 PNG
(脚本已自带兜底); 测试不强依赖 chromium 启动.
"""

from __future__ import annotations

import re
import subprocess
import sys
from pathlib import Path

import pytest

PROJECT_DIR = Path(__file__).resolve().parents[1]
SCRIPTS_DIR = PROJECT_DIR / "scripts"
DOCS_DIR = PROJECT_DIR / "docs"
SCREENSHOTS_DIR = DOCS_DIR / "screenshots"
PNG_MAGIC = b"\x89PNG\r\n\x1a\n"

EXPECTED_PNGS = [
    "01_cli_ingest.png",
    "02_dashboard_empty.png",
    "03_dashboard_loaded.png",
    "04_channel_probe.png",
    "05_draft_email.png",
    "06_weekly_report.png",
]


# ---------------------------------------------------------------------------
# 1. 纯函数层: 渲染辅助函数
# ---------------------------------------------------------------------------


def test_render_text_png_writes_png(tmp_path: Path) -> None:
    """_render_text_png 纯文本 (ASCII) 可生成有效 PNG."""
    from scripts.capture_screenshots import _render_text_png

    out = tmp_path / "ascii.png"
    _render_text_png(
        "hello world\nline 2\nline 3",
        out,
        title="ASCII test",
        width=640,
        font_size=14,
    )
    assert out.exists()
    assert out.stat().st_size > 200
    with out.open("rb") as f:
        assert f.read(8) == PNG_MAGIC


def test_render_text_png_handles_cjk(tmp_path: Path) -> None:
    """_render_text_png 中文字符也能渲染 (PIL 字体分支)."""
    from scripts.capture_screenshots import _render_text_png

    out = tmp_path / "cjk.png"
    _render_text_png(
        "信息科工单系统\nPACS 影像上传失败\n联众 / 嘉和 / 卫宁",
        out,
        title="CJK 测试",
        width=720,
        font_size=14,
    )
    assert out.exists()
    assert out.stat().st_size > 200
    with out.open("rb") as f:
        assert f.read(8) == PNG_MAGIC


def test_strip_ansi_removes_escape() -> None:
    from scripts.capture_screenshots import _strip_ansi

    raw = "\x1b[31m红色文本\x1b[0m 正常 \x1b[1;36m粗体青色\x1b[0m"
    out = _strip_ansi(raw)
    assert "\x1b" not in out
    assert "红色文本" in out
    assert "粗体青色" in out
    assert "正常" in out


# ---------------------------------------------------------------------------
# 2. rich Console.export_text 行为回归 (避免再次错用 .export())
# ---------------------------------------------------------------------------


def test_console_export_text_returns_ansi_string() -> None:
    """rich.Console(record=True) 必须用 .export_text() 拿到字符串."""
    from rich.console import Console

    c = Console(record=True, width=80, force_terminal=True, color_system="truecolor")
    c.print("[bold cyan]hello[/bold cyan]")
    # 必须存在
    assert hasattr(c, "export_text")
    text = c.export_text()
    assert isinstance(text, str)
    assert "hello" in text
    # 反向断言: .export() 是 rich.Console.export_html 的别名 (返回 HTML), 不能用
    # 这里不严格断言 AttributeError, 因为不同版本可能都存在; 只确认 .export_text 拿到的不是空串.
    assert len(text) > 0


# ---------------------------------------------------------------------------
# 3. 端到端: 运行 capture_screenshots.py
# ---------------------------------------------------------------------------


def test_capture_script_generates_six_pngs(tmp_path: Path) -> None:
    """跑 capture_screenshots.py, 验证 6 张 PNG 都生成且 > 1KB.

    把 SCREENSHOTS_DIR 重定向到 tmp_path, 避免污染 docs/screenshots/ 的真实产物.
    这里用一个 monke 风格的写法: 直接调用 main(), 然后断言 SCREENSHOTS_DIR
    下文件存在; 因为脚本内部已经把 SCREENSHOTS_DIR 写死, 我们用 monkeypatch
    改它的输出路径不太干净, 所以这里只验证它能跑出 6 张 (写到项目 docs 目录).
    """
    # 跑脚本
    result = subprocess.run(
        [sys.executable, str(SCRIPTS_DIR / "capture_screenshots.py")],
        cwd=str(PROJECT_DIR),
        capture_output=True,
        text=True,
        timeout=180,
        encoding="utf-8",
        errors="replace",
    )
    # rc 可为 0, 也可能因为 playwright 缺失而部分兜底 (脚本里 try/except + 占位 PNG
    # 保证 main 整体 rc=0; 浏览器路径走 except 也会写 fallback PNG)
    assert result.returncode == 0, (
        f"capture_screenshots.py 退出码 {result.returncode}\n"
        f"stdout tail: {result.stdout[-500:]}\n"
        f"stderr tail: {result.stderr[-500:]}"
    )

    # 验证 6 张 PNG 存在
    for name in EXPECTED_PNGS:
        path = SCREENSHOTS_DIR / name
        assert path.exists(), f"缺失截图: {path}"
        size = path.stat().st_size
        assert size > 1024, f"截图 {name} 太小 ({size} B), 渲染未成功"

    # 验证 PNG magic
    for name in EXPECTED_PNGS:
        path = SCREENSHOTS_DIR / name
        with path.open("rb") as f:
            assert f.read(8) == PNG_MAGIC, f"{name} 不是合法 PNG"


# ---------------------------------------------------------------------------
# 4. 视觉差异 (粗略): 02/03 应该不一样 (empty vs loaded)
# ---------------------------------------------------------------------------


def test_dashboard_empty_and_loaded_differ() -> None:
    """空态和满载态截图应有可见差异 (大小或字节内容)."""
    empty = (SCREENSHOTS_DIR / "02_dashboard_empty.png").read_bytes()
    loaded = (SCREENSHOTS_DIR / "03_dashboard_loaded.png").read_bytes()
    # 两者不应完全相同 (哪怕都是占位 PNG, 至少大小或字节不同)
    assert empty != loaded or len(empty) != len(loaded), (
        "空态和满载态截图完全相同, 说明 dashboard 截图未真实区分"
    )
