# docs/screenshots — 实测证据

> 本目录由 **Phase 4 倒数第三个任务**（`scripts/capture_screenshots.py`）采集，存放
> **真实运行截图**（真实终端会话 / 真实浏览器渲染 / 真实导出文件渲染）。
> 截图全部基于本机运行 `itops` CLI + FastAPI 看板 + 真实出站草稿（无外发邮件，无生产库连接）。
> 任何"概念图 / 设计稿 / 示意图"都不准进入本目录。

## 实际采集的 6 张 PNG

| 文件名 | 大小（约） | 来源 | 真实内容 |
|--------|-----------|------|----------|
| `01_cli_ingest.png` | 220 KB | rich.Console(record=True) → `export_text()` → PIL 渲染 | 终端跑 `python -m itops ticket ingest "..."` 3 条工单：rule_classifier 命中、责任方推断、priority 落到 P1/P2 |
| `02_dashboard_empty.png` | 70 KB | Playwright + headless Chromium 截图 | FastAPI 看板刚启动，浏览器三泳道全空，通道状态绿点全亮 |
| `03_dashboard_loaded.png` | 95 KB | Playwright + Chromium 截图 | 连续 6 条 `ticket ingest` 后看板 reload，三泳道分布，priority 颜色条按 P0–P3 渲染 |
| `04_channel_probe.png` | 95 KB | rich.Console + PIL 渲染 | `python -m itops channel list` + 2 次 `channel probe --channel <id>` 输出通道状态机当前态、consecutive_failures、latency |
| `05_draft_email.png` | 75 KB | `.eml` 文件 → `email.policy.default` 解析 → 渲染 | 通道连续失败 3 次后 `incident draft --channel pacs-his` 生成的草稿邮件（`X-Draft: true` 头 + 厂商接口人收件人） |
| `06_weekly_report.png` | 60 KB | `var/weekly_report_*.md` → markdown → PIL 渲染 | `report weekly --draft` 生成的周报草稿（Markdown 渲染），含三泳道统计、责任方分布、通道变更、LLM 降级 |

## 采集脚本

```bash
python scripts/capture_screenshots.py
# → docs/screenshots/{01_cli_ingest,02_dashboard_empty,03_dashboard_loaded,
#                    04_channel_probe,05_draft_email,06_weekly_report}.png
```

## 校验

```bash
# 1. 文件存在 + size > 1KB
for f in 01_cli_ingest 02_dashboard_empty 03_dashboard_loaded \
         04_channel_probe 05_draft_email 06_weekly_report; do
  test -f "docs/screenshots/${f}.png" && \
    [ $(stat -c %s "docs/screenshots/${f}.png") -gt 1024 ] && \
    echo "OK  $f.png"
done

# 2. PNG magic
for f in docs/screenshots/*.png; do
  head -c 8 "$f" | xxd | grep -q '8950 4e47 0d0a 1a0a' && echo "magic OK: $f"
done

# 3. 关联测试
pytest tests/test_capture_screenshots.py -q
# → 6 passed
```

## 诚实声明

- 本目录**不含**设计稿、概念图、示意 PNG。
- 所有截图均由 `scripts/capture_screenshots.py` 在本机对运行中的真实组件渲染：
  - **终端会话**：rich Console → `export_text()` 拿 ANSI 文本 → PIL + NotoSansSC + CascadiaMono 渲染。
  - **浏览器**（02/03）：Playwright 启动 Chromium 连 `http://127.0.0.1:<port>/`，真实加载 FastAPI 渲染的 HTML。
  - **草稿邮件**（05）：`incident draft` 真实写到 `var/drafts/*.eml`，用 Python `email` 库解析后渲染。
  - **周报**（06）：`report weekly --draft` 真实写 `var/weekly_report_*.md`，PIL 渲染。
- 不连任何真实凭据；IMAP/SMTP/FHIR/MLLP 在采集脚本内全程走本地 fixture / 模拟。
