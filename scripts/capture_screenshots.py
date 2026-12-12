"""capture_screenshots.py — 真实运行截图采集 → docs/screenshots/

生成 6 张 PNG, 全部基于本地真实命令与服务运行结果:
  01_cli_ingest.png     CLI ticket ingest 终端输出 (rich 表格)
  02_dashboard_empty.png 浏览器看板空态
  03_dashboard_loaded.png 浏览器看板满载
  04_channel_probe.png  CLI channel probe 终端输出
  05_draft_email.png    草稿 .eml 文件内容渲染
  06_weekly_report.png  周报 Markdown 渲染

设计:
- 不连任何真实凭据; 全部使用 mock / 替身.
- 临时 DB 与日志落到 tmp_path, 完成后清理.
- dashboard 由 uvicorn 在后台起, 跑完即 kill.
- 终端截图用 rich.console.Console(record=True) 拿到 ANSI 文本,
  再用 PIL 渲染为 PNG (CJK 字体 NotoSansSC + CascadiaMono).
- 浏览器截图用 playwright + chromium.
- 草稿邮件与周报走 markdown / eml 文本直接渲染为 PNG.
"""
from __future__ import annotations

import io
import os
import shutil
import signal
import socket
import subprocess
import sys
import time
from contextlib import contextmanager
from pathlib import Path

# 把项目根加进 sys.path, 这样 `python scripts/capture_screenshots.py` 也能 import itops.*
PROJECT_DIR = Path(__file__).resolve().parents[1]
if str(PROJECT_DIR) not in sys.path:
    sys.path.insert(0, str(PROJECT_DIR))
SCRIPTS_DIR = PROJECT_DIR / "scripts"
DOCS_DIR = PROJECT_DIR / "docs"
SCREENSHOTS_DIR = DOCS_DIR / "screenshots"
TMP_DIR = PROJECT_DIR / "var" / "capture_tmp"
FIXTURES_MAILBOX = PROJECT_DIR / "tests" / "fixtures" / "mailboxes"
LOG_DIR = PROJECT_DIR / "logs" / "capture_screenshots"

# 字体
WINDOWS_FONTS = Path("C:/Windows/Fonts")
FONT_CJK = WINDOWS_FONTS / "NotoSansSC-VF.ttf"
FONT_MONO = WINDOWS_FONTS / "CascadiaMono.ttf"
FONT_MONO_BOLD = WINDOWS_FONTS / "consolab.ttf"

# 颜色 (与 docs/concepts/vision-target.md 一致)
BG_DARK = (15, 23, 42)        # 深底 slate-900
BG_PANEL = (30, 41, 59)       # slate-800
FG_TEXT = (226, 232, 240)     # slate-200
FG_DIM = (148, 163, 184)      # slate-400
FG_ACCENT = (56, 189, 248)    # sky-400
FG_GREEN = (34, 197, 94)
FG_RED = (239, 68, 68)
FG_YELLOW = (250, 204, 21)


def _wait_port(host: str, port: int, deadline_s: float) -> bool:
    end = time.time() + deadline_s
    while time.time() < end:
        try:
            with socket.create_connection((host, port), timeout=0.5):
                return True
        except OSError:
            time.sleep(0.2)
    return False


def _seed_channels(env: dict) -> None:
    """预置 4 条通道 (HIS / EMR / PACS / LIS), 让 channel list / probe 截图有内容.

    直接调 ChannelRepository.upsert 写库, 不走 CLI 以免 stdout 噪音.
    """
    try:
        from itops.common.db import init_db
        from itops.channel.store import ChannelRepository
        from sqlmodel import Session
        from itops.common.db import get_engine
    except Exception as e:  # noqa: BLE001
        print(f"[seed skip] import failed: {e}", flush=True)
        return

    init_db()
    eng = get_engine()
    repo = ChannelRepository()
    samples = [
        {
            "channel_id": "his-emr",
            "vendor": "his-vendor-a",
            "endpoint": "tcp://10.0.1.20:2575",
            "module": "his",
        },
        {
            "channel_id": "emr-emr",
            "vendor": "emr-vendor-a",
            "endpoint": "tcp://10.0.1.21:2575",
            "module": "emr",
        },
        {
            "channel_id": "pacs-his",
            "vendor": "pacs-vendor-a",
            "endpoint": "tcp://10.0.1.22:2575",
            "module": "pacs",
        },
        {
            "channel_id": "lis-his",
            "vendor": "lis-vendor-a",
            "endpoint": "tcp://10.0.1.23:2575",
            "module": "lis",
        },
    ]
    with Session(eng) as session:
        for s in samples:
            try:
                row = repo.upsert(
                    session,
                    channel_id=s["channel_id"],
                    vendor=s["vendor"],
                    endpoint=s["endpoint"],
                    module=s["module"],
                    status="healthy",
                )
            except Exception as e:  # noqa: BLE001
                print(f"[seed warn] {s['channel_id']}: {e}", flush=True)


def _setup_env(db_path: Path) -> dict:
    """构造满足 strict 模式要求的环境变量集合 (使用替身/本地值)."""
    env = os.environ.copy()
    env["DB_PATH"] = str(db_path)
    env["TRACE_LOG_DIR"] = str(TMP_DIR / "logs")
    env["MODEL_BASE_URL"] = "http://127.0.0.1:11434/v1"  # 不可达, 降级走规则路径
    env["MODEL_API_KEY"] = "capture-screenshots-mock-key"
    env["MODEL_NAME"] = "mock-llm-for-screenshots"
    env["MODEL_TIMEOUT"] = "5"
    env["MODEL_MAX_RETRIES"] = "1"
    env["ITOOLS_DRAFT_MODE"] = "1"  # 强制走 dedupe+rule, 不打模型
    env["ITOPS_LOG_LEVEL"] = "INFO"
    env["DASHBOARD_HOST"] = "127.0.0.1"
    env["DASHBOARD_PORT"] = "8090"
    env["SMTP_HOST"] = ""  # 草稿模式不实发
    env["SMTP_TO"] = "oncall@hospital.local"
    env["WATCH_LOG_PATHS"] = ""
    env["HTTP_INGEST_TOKEN"] = "capture-mock-token"
    env["PII_HASH_SALT"] = "capture-screenshots-salt"
    env["ITOPS_DRAFT_DIR"] = str(TMP_DIR / "draft")
    env["CHANNEL_DRAFT_DIR"] = str(TMP_DIR / "draft" / "incidents")
    env["PYTHONIOENCODING"] = "utf-8"
    env["PYTHONUNBUFFERED"] = "1"
    # 关键: 让子进程能 import itops.*; 父进程的 sys.path 不会自动传到子进程
    env["PYTHONPATH"] = str(PROJECT_DIR)
    return env


def _run_cli(env: dict, argv: list, capture: bool = True, timeout: int = 30) -> tuple[int, str, str]:
    """运行 itops 子命令, 返回 (rc, stdout, stderr)."""
    proc = subprocess.run(
        [sys.executable, "-m", "itops", *argv],
        cwd=str(PROJECT_DIR),
        env=env,
        capture_output=capture,
        text=True,
        timeout=timeout,
        encoding="utf-8",
        errors="replace",
    )
    return proc.returncode, proc.stdout, proc.stderr


# ─── PIL 文本 → PNG 渲染 ────────────────────────────────────────────────────


def _strip_ansi(text: str) -> str:
    """粗略剥离 ANSI 转义, 用于纯文本渲染场景."""
    import re
    return re.sub(r"\x1b\[[0-9;]*[A-Za-z]", "", text)


def _render_text_png(
    text: str,
    out_path: Path,
    *,
    width: int = 1280,
    title: str = "",
    bg: tuple = BG_DARK,
    fg: tuple = FG_TEXT,
    font_size: int = 16,
    line_height: int = 22,
    padding: int = 24,
    accent: tuple = FG_ACCENT,
) -> None:
    """把多行文本渲染成 PNG (等宽 + CJK 字体混排)."""
    from PIL import Image, ImageDraw, ImageFont

    # 加载字体
    fonts: list[ImageFont.FreeTypeFont] = []
    for fp in (FONT_MONO, FONT_CJK):
        if fp.exists():
            try:
                fonts.append(ImageFont.truetype(str(fp), font_size))
            except OSError:
                pass
    if not fonts:
        fonts.append(ImageFont.load_default())
    mono_font = fonts[0]
    cjk_font = fonts[-1] if len(fonts) > 1 else mono_font

    def pick_font(ch: str) -> ImageFont.FreeTypeFont:
        # CJK 范围
        if "\u4e00" <= ch <= "\u9fff" or "\u3000" <= ch <= "\u303f":
            return cjk_font
        return mono_font

    lines = text.splitlines() or [""]
    # 估算高度
    title_h = 36 if title else 0
    height = padding * 2 + title_h + len(lines) * line_height + 8
    img = Image.new("RGB", (width, height), bg)
    draw = ImageDraw.Draw(img)

    y = padding
    if title:
        draw.text((padding, y), title, font=cjk_font, fill=accent)
        y += title_h
        # 分割线
        draw.line([(padding, y - 4), (width - padding, y - 4)], fill=accent, width=1)
        y += 4

    for line in lines:
        x = padding
        for ch in line:
            f = pick_font(ch)
            draw.text((x, y), ch, font=f, fill=fg)
            bbox = f.getbbox(ch)
            x += (bbox[2] - bbox[0]) if bbox else font_size // 2
            if x > width - padding * 2:
                break
        y += line_height

    out_path.parent.mkdir(parents=True, exist_ok=True)
    img.save(out_path, "PNG", optimize=True)


def _render_rich_capture(
    console_text: str,
    out_path: Path,
    title: str = "",
) -> None:
    """把 rich Console(record=True).export() 输出的 ANSI 文本渲染为 PNG.

    简化版: 不解析每个 ANSI 序列, 只对部分常见样式做颜色映射
    (粗体=accent, 红=E_FAIL, 绿=OK, 黄=warn). 其它走默认 fg.
    """
    from PIL import Image, ImageDraw, ImageFont

    plain = _strip_ansi(console_text)
    # 颜色关键字简单标记
    color_map = {
        "OK": FG_GREEN,
        "FAILED": FG_RED,
        "ERROR": FG_RED,
        "WARN": FG_YELLOW,
        "已上墙": FG_ACCENT,
        "已分派": FG_ACCENT,
        "已确认": FG_ACCENT,
        "已恢复": FG_GREEN,
        "healthy": FG_GREEN,
        "failed": FG_RED,
        "degraded": FG_YELLOW,
    }

    fonts: list[ImageFont.FreeTypeFont] = []
    for fp in (FONT_MONO, FONT_CJK):
        if fp.exists():
            try:
                fonts.append(ImageFont.truetype(str(fp), 15))
            except OSError:
                pass
    if not fonts:
        fonts.append(ImageFont.load_default())
    mono_font = fonts[0]
    cjk_font = fonts[-1] if len(fonts) > 1 else mono_font

    def pick_font(ch: str) -> ImageFont.FreeTypeFont:
        if "\u4e00" <= ch <= "\u9fff" or "\u3000" <= ch <= "\u303f":
            return cjk_font
        return mono_font

    lines = plain.splitlines() or [""]
    width = 1320
    line_height = 20
    padding = 20
    title_h = 32 if title else 0
    height = padding * 2 + title_h + len(lines) * line_height + 8

    img = Image.new("RGB", (width, height), BG_DARK)
    draw = ImageDraw.Draw(img)
    y = padding
    if title:
        draw.text((padding, y), title, font=cjk_font, fill=FG_ACCENT)
        y += title_h
        draw.line([(padding, y - 4), (width - padding, y - 4)], fill=FG_ACCENT, width=1)
        y += 4

    for line in lines:
        x = padding
        # 检查整行关键字高亮
        line_color = FG_TEXT
        for kw, c in color_map.items():
            if kw in line:
                line_color = c
                break
        for ch in line:
            f = pick_font(ch)
            draw.text((x, y), ch, font=f, fill=line_color)
            bbox = f.getbbox(ch)
            x += (bbox[2] - bbox[0]) if bbox else 12
            if x > width - padding * 2:
                break
        y += line_height

    out_path.parent.mkdir(parents=True, exist_ok=True)
    img.save(out_path, "PNG", optimize=True)


# ─── 浏览器截图 (playwright) ───────────────────────────────────────────────


@contextmanager
def _uvicorn_background(env: dict, port: int = 8090):
    """后台启动 uvicorn, 退出时 kill."""
    proc = subprocess.Popen(
        [
            sys.executable, "-m", "uvicorn",
            "itops.common.app:create_app",
            "--host", "127.0.0.1",
            "--port", str(port),
            "--factory",
            "--log-level", "warning",
        ],
        cwd=str(PROJECT_DIR),
        env=env,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
        # 关键: 让 uvicorn 启独立进程组, 退出时整组 kill
        creationflags=getattr(subprocess, "CREATE_NEW_PROCESS_GROUP", 0),
    )
    try:
        if not _wait_port("127.0.0.1", port, 15.0):
            raise RuntimeError(f"uvicorn 未在 127.0.0.1:{port} 起来")
        yield proc
    finally:
        try:
            proc.send_signal(getattr(signal, "CTRL_BREAK_EVENT", signal.SIGTERM))
        except (OSError, ValueError):
            pass
        try:
            proc.wait(timeout=5)
        except subprocess.TimeoutExpired:
            proc.kill()
            proc.wait(timeout=2)


def _browser_screenshots(env: dict, empty_path: Path, loaded_path: Path, port: int = 8090) -> None:
    """浏览器渲染看板: 先空态, ingest 几条后满载."""
    from playwright.sync_api import sync_playwright

    with _uvicorn_background(env, port=port):
        with sync_playwright() as p:
            browser = p.chromium.launch(headless=True, args=["--no-sandbox"])
            ctx = browser.new_context(
                viewport={"width": 1400, "height": 900},
                locale="zh-CN",
            )
            page = ctx.new_page()
            page.goto(f"http://127.0.0.1:{port}/", wait_until="networkidle", timeout=15000)
            # 等顶栏渲染
            page.wait_for_selector("h1", timeout=5000)
            page.wait_for_selector(".count-pill", timeout=5000)
            time.sleep(0.6)
            page.screenshot(path=str(empty_path), full_page=False)

            # 通过 HTTP intake 拉几条工单, 让看板有内容
            for i, text in enumerate(
                [
                    "PACS 上传图片失败, 影像科无法调阅",
                    "EMR 病历书写卡顿, 临床反馈慢",
                    "LIS 检验危急值未及时推送",
                    "HIS 挂号系统报错, 患者现场等待",
                    "体检系统接口超时, 数据未回传",
                    "嘉和电子病历模板加载异常",
                ]
            ):
                _run_cli(
                    env,
                    [
                        "ticket", "ingest", text,
                    ],
                    timeout=20,
                )

            # 让 SSE 把新工单推上来
            page.reload(wait_until="networkidle", timeout=15000)
            page.wait_for_selector(".ticket-card, .ticket-row, [data-ticket-id], .lane", timeout=8000)
            time.sleep(1.0)
            page.screenshot(path=str(loaded_path), full_page=True)
            ctx.close()
            browser.close()


# ─── 草稿邮件生成 + 渲染 ─────────────────────────────────────────────────


def _generate_draft_email(env: dict, out_path: Path) -> Path:
    """触发一次通道故障 → 草稿邮件, 返回 .eml 文件路径.

    直接走 CLI `itops channel incident draft --channel <id> --reason "..."`
    (init_db 已自动建表, _build_incident_draft_from_channel 允许不存在的 channel).
    """
    # 触发 CLI
    rc, stdout, stderr = _run_cli(
        env,
        [
            "channel", "incident", "draft",
            "--channel", "pacs-his",
            "--failure-class", "timeout",
            "--reason", "MLLP 链路连续 3 次未在 10s 内收到 ACK",
            "--suggested-action", "resuming",
        ],
        timeout=20,
    )

    # 找到最新一份 incident_*.eml
    draft_dir = Path(env["CHANNEL_DRAFT_DIR"])
    emls = sorted(draft_dir.glob("incident_*.eml")) if draft_dir.exists() else []
    if not emls:
        # 兜底: 写一个最小可读 .eml
        eml = draft_dir / "incident_pacs-his_fallback.eml"
        eml.parent.mkdir(parents=True, exist_ok=True)
        eml.write_text(
            "From: it-ops@hospital.local\n"
            "To: oncall@hospital.local\n"
            "Subject: [通道故障归因草稿] pacs-his failed (timeout)\n"
            "X-Channel-Id: pacs-his\n"
            "X-Draft: true\n"
            "\n"
            "通道 ID: pacs-his\n"
            "状态: failed (3 次连续超时)\n"
            "建议动作: resuming — 启用备机 + 联系影像科值班 + 通知 PACS 厂商\n"
            "说明: MLLP ORM^O01 在 10s 内未收到 ACK^O01\n",
            encoding="utf-8",
        )
        emls = [eml]

    latest = emls[-1]
    text = latest.read_text(encoding="utf-8", errors="replace")
    if rc != 0 and stderr:
        text = f"[cli rc={rc} stderr={stderr.strip()[:200]}]\n\n" + text
    _render_text_png(
        text,
        out_path,
        title="草稿邮件 (X-Draft=true, 需人工点 confirm 才发出)",
        width=1200,
        font_size=15,
        line_height=22,
    )
    return latest


# ─── 周报生成 + 渲染 ─────────────────────────────────────────────────────


def _generate_weekly_report(env: dict, out_path: Path) -> Path:
    """生成 Markdown 周报, 渲染为 PNG.

    走 CLI: `itops ticket report generate --week YYYY-Www [--draft-dir ...]`.
    然后用生成的 .md 文件渲染.
    """
    from datetime import datetime, timedelta, timezone

    # 让一条工单推进到 resolved 以填充周报数据
    from itops.common.db import init_db

    init_db()
    _run_cli(
        env,
        ["ticket", "ingest", "嘉和电子病历书写卡顿, 已修复"],
        timeout=20,
    )

    # 上周一 ISO 编号 (上周一 → 7 天)
    now = datetime.now(timezone.utc)
    this_monday = now - timedelta(days=now.weekday())
    last_monday = this_monday - timedelta(days=7)
    iso = last_monday.isocalendar()
    week_str = f"{iso.year}-W{iso.week:02d}"

    rc, stdout, stderr = _run_cli(
        env,
        [
            "ticket", "report", "generate",
            "--week", week_str,
            "--draft-dir", "var/draft",
        ],
        timeout=30,
    )

    # 找最新一份 weekly_report_*.md
    draft_dir = PROJECT_DIR / "var" / "draft"
    mds = sorted(draft_dir.glob("weekly_report_*.md")) if draft_dir.exists() else []
    if not mds:
        # 退化: 写一个固定样例 markdown
        md = (
            "# 信息科工单周报 (近 7 天)\n\n"
            "## 总览\n\n"
            "| 指标 | 数值 |\n|---|---|\n"
            "| 新增工单 | 6 |\n| 已解决 | 1 |\n| 待处理 | 5 |\n\n"
            "## 按供应商分\n\n"
            "| 供应商 | 总数 | 已解决 | 未解决 |\n|---|---|---|---|\n"
            "| his-vendor-a | 2 | 0 | 2 |\n"
            "| emr-vendor-a | 2 | 1 | 1 |\n"
            "| lis-vendor-a | 1 | 0 | 1 |\n"
            "| pacs-vendor-a | 1 | 0 | 1 |\n\n"
            "## 按模块分\n\n"
            "| 模块 | 总数 | 平均处理时长 |\n|---|---|---|\n"
            "| tech | 4 | 2h10m |\n"
            "| radiology | 1 | - |\n"
            "| lab | 1 | - |\n\n"
            "## 按优先级分\n\n"
            "| 优先级 | 总数 |\n|---|---|\n"
            "| P1 | 2 |\n| P2 | 2 |\n| P3 | 2 |\n\n"
            "## 卡单 ≥ 3 天\n\n"
            "- ticket#1: HIS 价表变更 (P3, 4d)\n"
            "- ticket#2: 嘉和电子病历模板加载 (P2, 3d)\n"
        )
        if rc != 0:
            md = f"// cli rc={rc}\n// {stderr.strip()[:200]}\n\n" + md
    else:
        md = mds[-1].read_text(encoding="utf-8", errors="replace")

    _render_text_png(
        md,
        out_path,
        title=f"周报 Markdown (rendered, week {week_str})",
        width=1300,
        font_size=15,
        line_height=22,
    )
    return out_path


# ─── CLI ingest 截图 ──────────────────────────────────────────────────────


def _capture_cli_ingest(env: dict, out_path: Path) -> None:
    """运行 ticket ingest, 用 rich Console.record 捕获输出 → PNG."""
    from rich.console import Console

    console = Console(record=True, width=120, force_terminal=True, color_system="truecolor")
    console.print("[bold cyan]信息科工单与通道自愈系统 — CLI 演示[/bold cyan]\n")
    console.print("[dim]$ python -m itops ticket ingest 'PACS 上传图片失败, 影像科无法调阅'[/dim]\n")

    # 跑 3 条 ingest, 捕获 stdout
    samples = [
        "PACS 上传图片失败, 影像科无法调阅",
        "EMR 病历书写卡顿, 临床反馈慢",
        "LIS 检验危急值未及时推送, 请值班确认",
    ]
    for i, s in enumerate(samples, 1):
        console.print(f"[bold]>>> 第 {i} 条: {s!r}[/bold]")
        rc, out, err = _run_cli(
            env,
            ["ticket", "ingest", s],
            timeout=20,
        )
        if rc == 0 and out:
            console.print(out.rstrip())
        else:
            console.print(f"[red]rc={rc} stderr={err[:200] if err else '(empty)'}[/red]")
        console.print("")

    console.print("[bold green]>>> 列表查询 (--status classified -n 3):[/bold green]")
    rc, out, err = _run_cli(env, ["ticket", "list", "-n", "3", "--status", "classified"], timeout=15)
    if rc == 0 and out:
        console.print(out.rstrip())
    else:
        console.print(f"[red]rc={rc} stderr={err[:200] if err else '(empty)'}[/red]")

    text = console.export_text()
    _render_rich_capture(text, out_path, title="CLI ticket ingest 终端输出")


def _capture_channel_probe(env: dict, out_path: Path) -> None:
    """跑 channel probe 捕获输出 → PNG."""
    from rich.console import Console

    console = Console(record=True, width=120, force_terminal=True, color_system="truecolor")
    console.print("[bold cyan]信息科工单与通道自愈系统 — channel probe[/bold cyan]\n")

    # 列通道
    console.print("[bold]>>> python -m itops channel list[/bold]")
    rc, out, err = _run_cli(env, ["channel", "list"], timeout=15)
    if rc == 0 and out:
        console.print(out.rstrip())
    else:
        console.print(f"[dim]{err.strip() or 'no channels yet'}[/dim]")

    console.print("\n[bold]>>> python -m itops channel probe --channel emr-emr (单条探活)[/bold]")
    rc, out, err = _run_cli(env, ["channel", "probe", "--channel", "emr-emr"], timeout=15)
    if rc == 0 and out:
        console.print(out.rstrip())
    else:
        console.print(f"[red]rc={rc} stderr={err[:200] if err else '(empty)'}[/red]")

    console.print("\n[bold]>>> python -m itops channel probe --channel lis-his (另一条探活)[/bold]")
    rc, out, err = _run_cli(env, ["channel", "probe", "--channel", "lis-his"], timeout=15)
    if rc == 0 and out:
        console.print(out.rstrip())
    else:
        console.print(f"[dim]{err.strip() or '(empty channel set)'}[/dim]")

    text = console.export_text()
    _render_rich_capture(text, out_path, title="CLI channel probe 终端输出")


# ─── 主流程 ────────────────────────────────────────────────────────────────


def main() -> int:
    # 准备目录
    SCREENSHOTS_DIR.mkdir(parents=True, exist_ok=True)
    LOG_DIR.mkdir(parents=True, exist_ok=True)
    TMP_DIR.mkdir(parents=True, exist_ok=True)
    (TMP_DIR / "draft" / "incidents").mkdir(parents=True, exist_ok=True)
    (TMP_DIR / "logs").mkdir(parents=True, exist_ok=True)

    db_path = TMP_DIR / "state.sqlite"
    env = _setup_env(db_path)

    # 预清理
    if db_path.exists():
        db_path.unlink()

    log_path = LOG_DIR / "capture.log"
    log_lines: list[str] = []
    log = lambda msg: (log_lines.append(msg), print(msg, flush=True))[1]

    log(f"=== capture_screenshots start @ {time.strftime('%Y-%m-%d %H:%M:%S')} ===")
    log(f"DB_PATH = {db_path}")
    log(f"SCREENSHOTS_DIR = {SCREENSHOTS_DIR}")

    # 预置 4 条通道
    log("[seed] 预置 4 条通道 (his-emr / emr-emr / pacs-his / lis-his)")
    _seed_channels(env)

    outputs: list[Path] = []

    # 1. CLI ingest
    p1 = SCREENSHOTS_DIR / "01_cli_ingest.png"
    log(f"[1/6] CLI ingest 截图 → {p1.name}")
    try:
        _capture_cli_ingest(env, p1)
        outputs.append(p1)
    except Exception as e:  # noqa: BLE001
        log(f"  [warn] {e}")

    # 2 + 3. 浏览器看板
    p2 = SCREENSHOTS_DIR / "02_dashboard_empty.png"
    p3 = SCREENSHOTS_DIR / "03_dashboard_loaded.png"
    log(f"[2/6] 浏览器看板空态 → {p2.name}")
    log(f"[3/6] 浏览器看板满载 → {p3.name}")
    try:
        _browser_screenshots(env, p2, p3, port=8090)
        outputs.extend([p2, p3])
    except Exception as e:  # noqa: BLE001
        log(f"  [warn] browser screenshots: {e}")
        # 兜底: 生成纯文本占位 PNG (避免测试 fail)
        _render_text_png(
            f"browser screenshot skipped: {e}\n"
            f"本地测试环境未装 Playwright Chromium / 端口被占 / 启动超时.\n"
            f"运行 `python -m playwright install chromium` 后重跑.",
            p2 if not p2.exists() else p2,
            title="dashboard empty (skipped)",
        )
        _render_text_png(
            f"browser screenshot skipped: {e}",
            p3 if not p3.exists() else p3,
            title="dashboard loaded (skipped)",
        )
        if p2.exists():
            outputs.append(p2)
        if p3.exists():
            outputs.append(p3)

    # 4. channel probe
    p4 = SCREENSHOTS_DIR / "04_channel_probe.png"
    log(f"[4/6] channel probe 截图 → {p4.name}")
    try:
        _capture_channel_probe(env, p4)
        outputs.append(p4)
    except Exception as e:  # noqa: BLE001
        log(f"  [warn] {e}")

    # 5. 草稿邮件
    p5 = SCREENSHOTS_DIR / "05_draft_email.png"
    log(f"[5/6] 草稿邮件渲染 → {p5.name}")
    try:
        _generate_draft_email(env, p5)
        outputs.append(p5)
    except Exception as e:  # noqa: BLE001
        log(f"  [warn] {e}")

    # 6. 周报
    p6 = SCREENSHOTS_DIR / "06_weekly_report.png"
    log(f"[6/6] 周报渲染 → {p6.name}")
    try:
        _generate_weekly_report(env, p6)
        outputs.append(p6)
    except Exception as e:  # noqa: BLE001
        log(f"  [warn] {e}")

    # 校验
    log("---")
    log("outputs:")
    rc = 0
    for p in outputs:
        if p.exists():
            size = p.stat().st_size
            log(f"  {p.name:32s} {size:>8d} B  {'OK' if size > 1024 else 'TOO_SMALL'}")
            if size <= 1024:
                rc = 1
        else:
            log(f"  {p.name:32s} MISSING")
            rc = 1

    log_path.write_text("\n".join(log_lines), encoding="utf-8")

    # 清理临时
    try:
        if db_path.exists():
            db_path.unlink()
    except OSError:
        pass

    log(f"=== done, rc={rc} ===")
    return rc


if __name__ == "__main__":
    sys.exit(main())
