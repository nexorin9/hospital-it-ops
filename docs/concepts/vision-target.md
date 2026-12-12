# 视觉目标卡 — 信息科工单与通道自愈系统

> 本卡为 Phase 1 视觉目标，Phase 4 收尾会采集真实运行截图与之并排展示
> （README「概念 / 实测对照」）。**目标是「真实可运行的画面」，不是宣传图或壁纸。**

## 1. 三个状态

### 起始态（刚启动 dashboard，三泳道为空）

- **画面类型**：浏览器界面（FastAPI 渲染的 Jinja2 HTML）
- **画面元素**：
  - 顶部导航条左：「信息科工单与通道自愈系统」标题，右：「通道状态绿点 × N / 黄 × 0 / 红 × 0」
  - 三栏并排：`待分派（0）` / `处理中（0）` / `已归档（0）`，每栏下空白
  - 底部状态栏：`DB OK · IMAP idle · MLLP not configured · FHIR not configured · LLM draft_mode · 启动于 09:00:01`
- **配色**：
  - 背景 `#F7F8FA`（浅灰）
  - 三栏卡片底色 `#FFFFFF`，边线 `#E5E7EB`
  - 标题文字 `#111827`，正文 `#374151`
  - 通道绿点 `#10B981`、黄点 `#F59E0B`、红点 `#EF4444`
- **字体族**：系统默认无衬线（`-apple-system, Segoe UI, PingFang SC, Microsoft YaHei, sans-serif`）
- **信息层级**：标题 > 通道状态 > 三栏 > 底部状态栏
- **留白密度**：三栏之间 `24px`，栏内卡片间距 `12px`

### 首个可用瞬间（注入 1 条 CLI 工单后 30 秒内）

- **画面类型**：浏览器界面（同上）
- **画面元素**：
  - 「待分派（1）」栏出现一张卡片：
    - 左侧色条 `P1` 红 `#EF4444` 4px 宽
    - 标题：「门诊挂号收费疑似卡单」
    - 元信息行：`opd · his-vendor-a · intake_uuid=f1c3... · 09:42:13`
    - 卡片右下角：「分派给厂商接口人」按钮
  - 顶部通道状态条出现新行：`channels: his-orm ⚪ idle · lis-orm ⚪ idle · pacs-orm ⚪ idle`
- **配色变化**：`P1` 红条 `#EF4444`，按钮 `#2563EB`（蓝），hover `#1D4ED8`
- **字体族 / 信息层级 / 留白**：同起始态
- **必须可达的约束**：使用纯 Jinja2 + 极简 CSS（不引入 React / Vue / Webpack）；事件通过 SSE 推送，浏览器原生 `EventSource` 接收。

### 成形态（连续 7 天生产负载后）

- **画面类型**：浏览器界面（+ 周报草稿 markdown 渲染 + 通道健康曲线）
- **画面元素**：
  - 三泳道呈现稳定态：
    - 「待分派（4）」：4 张卡片，按 P0/P1/P2 红/橙/灰排序
    - 「处理中（11）」：11 张卡片，附「分派给 X · 状态 acknowledged · 已过 02:14」
    - 「已归档（37）」：折叠列表，点击展开
  - 通道状态条：`his-orm 🟢 healthy · lis-orm 🟡 degraded · pacs-orm 🟢 healthy · 1 通道草稿邮件待发`
  - 右下角浮窗：「本周周报已生成草稿 · [预览] [确认发送]」按钮组
  - 底部状态栏：`DB OK · IMAP idle · MLLP healthy · FHIR healthy · LLM full · 运行 7d 3h`
- **配色变化**：`degraded` 黄 `#F59E0B`、草稿邮件浮窗边框 `#2563EB` 2px
- **必须可达的约束**：所有元素均用 Jinja2 模板 + FastAPI 后端数据；不依赖外部 CDN；周报草稿 markdown 渲染用 Python `markdown` 库或自带 Jinja2 简单解析（不引第三方富文本编辑器）。

## 2. 画面类型清单

| 画面 | 用途 | 文件 |
|------|------|------|
| 浏览器看板 | 信息科工程师日常主界面 | `itops/dashboard/templates/index.html` |
| SSE 事件流 | 看板实时推送 | `GET /events` |
| 工单详情抽屉 | 看板内嵌，状态机迁移流水 | `itops/dashboard/templates/_ticket_drawer.html` |
| 周报草稿 | 工程师复核 + 主管确认 | `var/weekly_draft.md`（终端 `cat` 或浏览器 `/api/weekly_report`） |
| 通道健康页 | 通道运维专用 | `itops/dashboard/templates/channel_health.html` |
| CLI 终端 | 运维 / 自动化 / CI | `python -m itops ...` |

## 3. 视觉语言

- **配色**（精确色值）：
  - 背景 `#F7F8FA`
  - 卡片 `#FFFFFF`，边线 `#E5E7EB`
  - 标题 `#111827`，正文 `#374151`，弱化 `#6B7280`
  - P0 红 `#EF4444`、P1 橙 `#F59E0B`、P2 蓝 `#3B82F6`、P3 灰 `#9CA3AF`
  - 状态绿 `#10B981`、黄 `#F59E0B`、红 `#EF4444`、灰 `#9CA3AF`
  - 主按钮 `#2563EB`、次按钮 `#E5E7EB`
- **字体族**：`system-ui, -apple-system, "Segoe UI", "PingFang SC", "Microsoft YaHei", sans-serif`；等宽 `ui-monospace, "Cascadia Code", "Consolas", monospace`
- **信息层级**：标题 18px / 卡片标题 14px / 元信息 12px；P0/P1 元信息加粗
- **留白密度**：栏间距 24px、卡片间距 12px、卡片内边距 16px
- **阴影**：仅悬浮卡片用 `box-shadow: 0 1px 3px rgba(0,0,0,0.05)`；其余平铺

## 4. 必须可达的约束（避免画饼）

- ✅ **可达**：Jinja2 模板 + 极简 CSS（不引入 React/Vue/Webpack）
- ✅ **可达**：SSE 推送用 `sse-starlette` + 浏览器原生 `EventSource`
- ✅ **可达**：markdown 草稿用 Python `markdown` 库或自带简单解析
- ✅ **可达**：图表（通道健康曲线）用纯 ASCII 折线或极简 SVG（不引 Chart.js / ECharts）
- ✅ **可达**：终端 / 浏览器双视角，运维与日常查看看板同源数据
- ❌ **不可达**：3D 场景、WebGL 动画、视频背景
- ❌ **不可达**：实时大屏复杂动效（每帧 < 16ms 重绘的高频更新）
- ❌ **不可达**：依赖外部 CDN 的字体或图标库

## 5. 与 README「概念 / 实测对照」的关系

- 本卡是「设计意图」（左半边）
- `docs/screenshots/` 真实运行截图是「实测证据」（右半边）
- README 对照小节须**诚实标注**两侧不完全一致，**不得**用设计稿冒充实测

## 6. 不写的内容（避免伪目标）

- 不写「震撼」「高级感」「未来感」等形容词
- 不写「AI 大模型驱动」「智能化」等模糊营销词
- 不预设具体厂商（HIS 厂商不点名）
- 不画临床 EMR 内容（合规边界）
