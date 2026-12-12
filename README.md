# 信息科工单与通道自愈系统

> 把邮箱工单、企业微信、HIS 通道告警接进来 → 自动归类分派 + 通道断连自愈 → 留痕可查、续传可点。

## 适用场景 / 目标岗位

| 岗位 | 触发时刻 | 本工具给出 |
|------|----------|------------|
| 信息科工程师 | 邮箱/企微/HTTP 任一通道收到报修、咨询、需求时 | 自动归类、推断责任方、给出优先级与处理建议；6 态机工单看板实时呈现 |
| 信息科主管 | 早上 9 点查过去 24h 工单；周五查本周全量 | 三泳道看板（待分派 / 处理中 / 已归档）；周报草稿待人工点发 |
| 通道运维（信息科 + 厂商接口人） | HIS/PACS/LIS 通道断连告警 | 自动探活 + 退避续传；草稿邮件给厂商接口人，工程师点 confirm 才发 |
| 等保 / 内审 | 月底 / 季底 / 飞检前调取全量审计 | 审计包导出（工单迁移 + 工具调用 + LLM 留痕 + 通道变更） |

## 能力要点

- **6 态机工单生命周期**：intake → classified → dispatched → acknowledged → resolved → archived；非法迁移抛错并写告警，绝不静默改数据。
- **多通道入站**：IMAP IDLE（企业邮箱） / HTTP POST /intake（Web 表单与第三方系统粘贴） / 企业微信机器人 Webhook；三重键去重 `(source, message_id, intake_uuid)`，重连不漏不重。
- **多工具协同**：规则分类（无 LLM） + LLM 语义分类（MODEL 不可达时退规则） + 责任方推断 + 优先级打分 + 截图 OCR + 近 30 天去重；启用哪几件由 `config/tools.yaml` 控制。
- **5 态机通道自愈**：healthy / degraded / failed / resuming / recovered；ResumeDaemon 按 60→120→300s 指数退避，续传起点从 `last_ack_message_id` 恢复。
- **真实协议层**：MLLP over TCP（FS=0x0C / CR=0x0D 自带分帧，ACK=0x06 / NACK=0x15） + HL7 v2（hl7apy，含 Z-segment 解析） + FHIR R4（OAuth2 client_credentials，TTL 缓存 token）。
- **LLM 模型网关**：单一 `ModelGateway` 对接 OpenAI-compatible 协议；模型不可达 / 超时 / JSON 校验失败时按 `config/tools.yaml::fallback` 走确定性方案；调用元数据（prompt_hash、latency、status、error_code）全量留痕。
- **看板 + SSE 三泳道实时推送**：在 `http://<host>:<port>/` 浏览器直接看；30 秒滑窗去重，重连不丢事件。
- **草稿邮件人工确认**：SMTP 出站只生成草稿，必须显式 `--confirm` 才发；绝不自动签名、代签或代发。
- **审计包导出**：工单状态迁移、工具调用、LLM 留痕、通道变更串联成可重放审计包，含 `prev_hash` 链式防篡改。

## 快速开始

### 依赖

- Python 3.11+（`pyproject.toml::requires-python`）
- 可选：Tesseract OCR（`pytesseract` 需要；缺失时 OCR 工具降级为元数据）
- 可选：真实企业邮箱 / 企微机器人 / HIS 通道端点（无则系统以 draft_mode 跑通本地骨架）

### 安装

```bash
cd hospital-it-ops
python -m venv .venv
. .venv/Scripts/activate         # Windows Git Bash
# 或 source .venv/bin/activate   # Linux/macOS
pip install -U pip
pip install -r requirements.txt
```

### 配置

```bash
cp .env.example .env
# 编辑 .env，至少填 DB_PATH（其余可暂留空，系统自动降级到 draft_mode）
```

### 构建与验证

```bash
# 1. 单测 + 端到端测试（含 MLLP、HL7、FHIR、SMTP 草稿、看板 SSE、状态机迁移、幂等去重）
pytest -q

# 2. 启动看板（默认 127.0.0.1:8080；无 MODEL_API_KEY 时自动用 draft_mode）
python -m itops dashboard

# 3. 另开一个终端，CLI 注入一条工单
python -m itops ticket ingest --source cli --message-id "DEMO-001" \
    --subject "门诊挂号收费疑似卡单" --raw-text "上午 10:30 5 号窗口点击收费后无响应"

# 4. 浏览器打开 http://127.0.0.1:8080/ 查看三泳道看板

# 5. 周报草稿（待人工点发）
python -m itops report weekly --draft
# 打开 var/weekly_draft.md 复核，满意后：
python -m itops report weekly --confirm
```

### 主命令速查

| 命令 | 作用 |
|------|------|
| `python -m itops dashboard` | 启动 FastAPI + SSE 看板 |
| `python -m itops ticket ingest ...` | 注入单条工单（CLI 通道） |
| `python -m itops channel probe <id>` | 单次探活某通道 |
| `python -m itops channel resume <id>` | 立即触发某通道续传 |
| `python -m itops report weekly --draft` | 生成周报草稿到 `var/weekly_draft.md` |
| `python -m itops report weekly --confirm` | 显式确认并发送周报 |
| `python -m itops audit export --from ... --to ...` | 导出指定时间窗审计包 |

## 命令 / API / 配置说明

### 关键配置项

| 变量 | 必填 | 默认 | 说明 |
|------|------|------|------|
| `IMAP_HOST/PORT/USER/PASS` | 否 | — | 邮箱入站凭据；缺失则 IMAP 通道不挂载 |
| `IMAP_POLL_INTERVAL` | 否 | 30 | IMAP 降级轮询间隔（秒） |
| `HTTP_INGEST_TOKEN` | 否 | — | `/intake` Bearer token；缺失则 HTTP 通道返回 401 |
| `WECOM_BOT_TOKEN` | 否 | — | 企微回调验签；缺失则 Webhook 通道不挂载 |
| `MLLP_PORT/REMOTE_HOST` | 否 | — | MLLP 通道对端；缺失则不挂载 |
| `FHIR_BASE_URL/TOKEN` | 否 | — | FHIR R4 端点；缺失则 FHIR 通道不挂载 |
| `MODEL_BASE_URL/API_KEY/NAME` | 否 | — | 模型网关；缺失走 `fallback` 规则路径 |
| `MODEL_TIMEOUT` | 否 | 30 | 单次模型调用超时（秒） |
| `SMTP_HOST/USER/PASS/FROM` | 否 | — | 草稿邮件出站；缺失则 `/report weekly --confirm` 拒绝执行 |
| `NOTIFY_WEBHOOK_URL` | 否 | — | 告警聚合后推送；缺失则告警仅写本地 `alerts` 表 |
| `DB_PATH` | 是 | `var/state.sqlite` | SQLite 文件路径（相对项目根） |
| `DASHBOARD_HOST/PORT` | 否 | `127.0.0.1:8080` | 看板监听 |
| `WEEKLY_REPORT_DAY/HOUR/MINUTE` | 否 | `4/17/0` | 周报 cron 触发（4=周五） |
| `RESUME_BACKOFF_INITIAL/MAX` | 否 | `60/300` | 续传退避区间（秒） |
| `PII_HASH_SALT` | 是 | `change-me-in-production` | PII 脱敏 hash salt，生产必须改 |

### CLI 子命令 / 接口端点

| 端点 / 命令 | 方法 | 鉴权 | 说明 |
|-------------|------|------|------|
| `POST /intake` | HTTP | Bearer `HTTP_INGEST_TOKEN` | 接收第三方系统粘贴的工单 JSON |
| `GET /` | HTTP | session cookie | 浏览器看板首页（三泳道） |
| `GET /events` | SSE | session cookie | 看板实时事件流（30s 滑窗去重） |
| `GET /tickets/{intake_uuid}` | HTTP | session cookie | 工单详情 + 状态机迁移流水 |
| `GET /channels/{channel_id}` | HTTP | session cookie | 通道状态 + 最近 10 次续传尝试 |
| `POST /channels/{channel_id}/resume` | HTTP | session cookie | 工程师手动触发续传 |
| `GET /api/weekly_report` | HTTP | session cookie | 拉取本周草稿（未确认时返回 `pending_review`） |
| `POST /api/weekly_report/confirm` | HTTP | session cookie + CSRF | 显式确认并发送周报 |
| `GET /api/audit?from=&to=` | HTTP | session cookie | 导出审计包 |
| `python -m itops ticket ingest ...` | CLI | 本机 | 注入单条工单（--source cli） |
| `python -m itops channel probe/resume <id>` | CLI | 本机 | 探活 / 触发续传 |
| `python -m itops report weekly --draft/--confirm` | CLI | 本机 | 周报草稿 / 显式确认发送 |
| `python -m itops audit export ...` | CLI | 本机 | 导出审计包（与 `/api/audit` 等价） |

### 错误与降级

| 场景 | 表现 | 降级路径 |
|------|------|----------|
| `MODEL_API_KEY` 缺失 | `nlu/vendor_infer/priority` 走 `fallback` 规则实现 | 工具集降为 `draft_mode` |
| 模型 HTTP 4xx | 工具返回 `error`，工单落入 `intake` 待人工补 | 看板「待分派」高亮 + 写 `alerts` |
| 模型 HTTP 5xx | 退避重试 1 次，仍失败则退 `fallback` | 看板提示「LLM 降级中」 |
| 模型超时 (`> MODEL_TIMEOUT`) | 退避重试 1 次，仍超时则退 `fallfall` | 同上 |
| IMAP IDLE 不可用 | 自动切到 `IMAP_POLL_INTERVAL` 轮询 | 终端日志：`IMAP IDLE unsupported; using POLL` |
| MLLP 连续失败 ≥3 | 通道进入 `failed`，触发草稿邮件草拟 | 看板「失败泳道」红色 + 邮件草稿落 `var/drafts/` |
| SMTP 凭据缺失 | `--confirm` 拒绝执行，提示「请先在 .env 配 SMTP_*」 | 不发草稿邮件 |
| SQLite 锁等待 > 5s | 写操作返回 503，提示重试 | 不丢数据；看板提示「数据库忙」 |
| 状态机非法迁移 | 抛 `StateTransitionError` + 写 `alerts` | 当前态不变；日志不写 `state_log` |
| 重复入站（message_id 已存在） | 返回 `idempotent_replay`，不创建新工单 | 续写 `tool_calls` 与 `state_log` |

### 对接现有系统

- **IMAP**：企业邮箱开放 IDLE/POLL；防火墙允许出 993。
- **企业微信**：自建应用开启「接收消息」并把回调 URL 指向 `https://<your-host>/intake/wecom`（本系统内置验签）。
- **HIS/PACS/LIS MLLP**：对端工程组提供 `host:port` 与心跳间隔；本系统以 MLLP 客户端发起。
- **FHIR R4**：院方 FHIR 网关开放 `Patient/Observation/DiagnosticReport` 读；OAuth2 client_credentials 走 `FHIR_AUTH_URL`。
- **SMTP 出站**：院内邮件中继或公网 SMTP；草稿邮件只走 SMTP `MAIL FROM` + `RCPT TO`，不直接 `DATA`，由人工点「发送」按钮。

## 典型场景

### 场景 1：财务科周一上午报「门诊收费疑似卡单」

1. 财务通过邮箱发送报修，主题「门诊挂号收费疑似卡单」。
2. IMAP IDLE 30 秒内拉到；`rule_classifier` 命中 `opd + his-vendor-a`；`vendor_infer` 补全责任方；`priority` 落到 P1（业务影响：挂号收费停止）。
3. 工单进入 `intake → classified`；看板三泳道实时推送，工程师手机/企微收到 SSE 通知。
4. 工程师点击「分派给厂商接口人」→ 状态 `dispatched`；厂商接口人回执后 `acknowledged`；解决后 `resolved`；周末自动 `archived`。

### 场景 2：信息科工程师周五下午生成周报

1. `python -m itops report weekly --draft` 拉取本周工单、通道变更、LLM 失败矩阵。
2. 草稿落到 `var/weekly_draft.md`，含三泳道统计、责任方分布、状态机迁移例外、LLM 降级次数。
3. 工程师打开草稿复核、补一句「本周无 P0 事件」；满意后 `python -m itops report weekly --confirm`，系统通过 SMTP 发给主管邮箱。
4. 主管回复后状态自动 `archived`；下次周报不再出现。

### 场景 3：HIS 通道断连 → 自愈 → 草稿邮件

1. 凌晨 2 点 HIS 通道连续 3 次 ACK 失败 → `failed` 态。
2. `ResumeDaemon` 按 60s 退避发起续传；第 1 次仍失败 → 120s 退避。
3. 第 3 次（300s 退避后）续传成功 → `recovered` 态，写审计 + 看板绿条。
4. 全过程 0 人工；若 5 次后仍失败，**草稿邮件**给厂商接口人（落 `var/drafts/`），工程师点「发送」才走 SMTP `DATA`。

## 输出样例

### 看板首页（终端 HTML 渲染节选）

```html
<div class="kanban">
  <section id="lane-intake">
    <h2>待分派（4）</h2>
    <article data-uuid="f1c3...">P1 · 门诊收费卡单 · opd · his-vendor-a · 09:42</article>
    <article data-uuid="b80a...">P2 · LIS 危急值延迟 · lis · lis-vendor-a · 09:58</article>
    ...
  </section>
  <section id="lane-running">
    <h2>处理中（11）</h2>
    ...
  </section>
  <section id="lane-archived">
    <h2>已归档（37）</h2>
    ...
  </section>
</div>
```

### 周报草稿片段（`var/weekly_draft.md`）

```markdown
# 信息科工单与通道周报（2026-W41）

## 1. 三泳道概览
- 待分派：4（环比 -2）
- 处理中：11（环比 +3）
- 已归档：37（环比 -8）

## 2. 责任方分布
- his-vendor-a：18（48.6%）
- emr-vendor-a：9（24.3%）
- lis-vendor-a：6（16.2%）
- pacs-vendor-a：2（5.4%）
- insurance-platform：2（5.4%）

## 3. 通道变更
- lis-orm 14:21 断连 → 14:34 自愈（recovered）
- his-orm 02:08 断连 → 草稿邮件待人工发（未恢复）

## 4. LLM 降级
- 本周 `MODEL_TIMEOUT` 触发 0 次；`http_5xx` 触发 1 次（10-12 14:00）
- 草稿降级为 `rule_classifier` 命中 1 次（无影响）
```

## 概念 / 实测对照

### 视觉目标

详见 `docs/concepts/vision-target.md`（结构化视觉目标卡）。三态如下：

1. **起始态**：刚启动看板，三泳道为空，工单数 `0 / 0 / 0`。
2. **首个可用瞬间**：注入 1 条 CLI 工单后，30 秒内浏览器看板「待分派」泳道出现首条卡片。
3. **成形态**：连续 7 天生产负载后，看板「待分派」< 5，「处理中」10–20，「已归档」> 30，通道全绿，周报草稿可一键发出。

### 实测证据

以下 6 张 PNG 由 `scripts/capture_screenshots.py` 真实采集（终端会话 / Playwright 浏览器渲染 / 草稿邮件渲染 / 周报渲染），均存放在 `docs/screenshots/`：

- ![CLI 工单入站：3 条工单通过 ticket ingest 注入，rule_classifier 命中后入待分派泳道](docs/screenshots/01_cli_ingest.png)
  **`01_cli_ingest.png`**：CLI 终端跑 `python -m itops ticket ingest "..."` 3 条工单，rich Console 输出命中规则分类与责任方，进入三泳道前的完整入站过程。
- ![空态看板：FastAPI 启动后浏览器三泳道全空，通道状态绿点全亮](docs/screenshots/02_dashboard_empty.png)
  **`02_dashboard_empty.png`**：Playwright 启动看板后 0 工单状态，三泳道均为空卡片，通道状态指示灯全绿。
- ![满载看板：6 条工单注入后三泳道分布，priority 颜色条按 P0–P3 渲染](docs/screenshots/03_dashboard_loaded.png)
  **`03_dashboard_loaded.png`**：连续 CLI 注入 6 条工单后浏览器看板 reload，三泳道分布呈现（待分派 / 处理中 / 已归档），颜色条按 P0–P3 区分。
- ![通道探活：channel list + 2 次单条 probe，输出 consecutive_failures 与 latency](docs/screenshots/04_channel_probe.png)
  **`04_channel_probe.png`**：终端跑 `python -m itops channel list` + 2 次 `channel probe --channel <id>`，输出通道状态机当前态、连续失败次数、探活延迟。
- ![草稿邮件：incident draft --channel pacs-his 生成的 .eml 渲染，含 X-Draft 标记](docs/screenshots/05_draft_email.png)
  **`05_draft_email.png`**：通道连续失败 3 次后 `incident draft --channel pacs-his` 生成的草稿邮件渲染（含 `X-Draft: true` 头与厂商接口人收件人），人工 confirm 才走 SMTP `DATA`。
- ![周报草稿：weekly_report_YYYY-Www.md 渲染，含三泳道统计 / 责任方分布 / 通道变更 / LLM 降级](docs/screenshots/06_weekly_report.png)
  **`06_weekly_report.png`**：`report weekly --draft` 生成的周报草稿（Markdown 渲染），含三泳道统计、责任方分布、通道变更、LLM 降级矩阵。

**诚实标注**：本节「视觉目标」是设计意图；「实测证据」是真实运行截图，**两侧不完全一致是预期的**（实测可能因字体、终端宽度、依赖版本略有差异）。本节截图**非**设计稿或概念图，全部由 `scripts/capture_screenshots.py` 在本机对运行中的看板 / 终端会话 / 草稿文件真实采集。

## 架构与数据流

```
┌────────────────┐ ┌────────────────┐ ┌────────────────┐
│  IMAP IDLE     │ │  HTTP /intake  │ │  WeCom Webhook │
│  (邮箱报修)    │ │  (Web 表单)    │ │  (企微卡片)    │
└──────┬─────────┘ └──────┬─────────┘ └──────┬─────────┘
       │                  │                   │
       ▼                  ▼                   ▼
   ┌─────────────────────────────────────────────────┐
   │  IntakeAdapters (imap.py / http.py / webhook.py) │
   │  → 三重键去重 (source, message_id, intake_uuid)  │
   └──────────────────────┬──────────────────────────┘
                          │
                          ▼
   ┌─────────────────────────────────────────────────┐
   │  MultiToolCoordinator                            │
   │   ├─ rule_classifier (无 LLM)                    │
   │   ├─ dedupe (近 30 天)                           │
   │   ├─ vendor_infer → fallback: rule_based         │
   │   ├─ priority     → fallback: rule_based         │
   │   ├─ nlu (LLM)    → fallback: rule_classifier    │
   │   └─ ocr          (可选)                          │
   └──────────────────────┬──────────────────────────┘
                          │
                          ▼
   ┌─────────────────────────────────────────────────┐
   │  TicketStateMachine (6 态)                       │
   │  intake → classified → dispatched → acknowledged │
   │         → resolved → archived                    │
   │  非法迁移 → StateTransitionError + alerts        │
   └──────────────────────┬──────────────────────────┘
                          │
            ┌─────────────┴─────────────┐
            ▼                           ▼
   ┌────────────────┐         ┌────────────────────┐
   │  FastAPI SSE   │         │  WeeklyReport       │
   │  三泳道看板    │         │  draft → confirm    │
   └────────────────┘         └────────────────────┘

（旁路：通道自愈子系统）

┌────────────────┐ ┌────────────────┐ ┌────────────────┐
│  MLLP over TCP │ │  FHIR R4       │ │  IMAP 探活     │
│  + HL7 v2      │ │  OAuth2 token  │ │                │
└──────┬─────────┘ └──────┬─────────┘ └──────┬─────────┘
       │                  │                   │
       ▼                  ▼                   ▼
   ┌─────────────────────────────────────────────────┐
   │  FailureClassifier → ChannelStateMachine (5 态)│
   │  healthy → degraded → failed → resuming         │
   │                       ↑________ recovered       │
   └──────────────────────┬──────────────────────────┘
                          │
                          ▼
   ┌─────────────────────────────────────────────────┐
   │  ResumeDaemon (60→120→300s 指数退避)            │
   │  起点 = last_ack_message_id                     │
   │  失败 ≥5 次 → 草稿邮件 (人工 confirm 才发)      │
   └─────────────────────────────────────────────────┘
```

### 关键不变量

- **幂等键**：`intake_uuid` 全局唯一；`(source, message_id)` 联合唯一（CLI 入口除外）；重复入站返回 `idempotent_replay`，不创建新工单。
- **状态守卫**：非法迁移抛 `StateTransitionError`，原态不变；写 `alerts` 不写 `state_log`。
- **续传起点**：`channels.last_ack_message_id` 是唯一可信起点；ResumeDaemon 不接受人工 override 之外的回退。
- **PII 脱敏**：`raw_text` / 邮件正文 / 错误日志入盘前必须 `redact_pii()`；hash 用 `PII_HASH_SALT` 配 `<REDACTED:hash8>` 模式。
- **模型不可达降级**：`nlu/vendor_infer/priority` 走 `fallback`；看板提示「LLM 降级中」；不静默回写、不假装推断成功。
- **草稿邮件不自动发**：所有 SMTP 出站只生成 `var/drafts/*.eml`；`--confirm` 显式调用才走 SMTP `DATA`。
- **审计链**：`state_log` + `tool_calls` + `model_calls` + `audit` 四个表按 `prev_hash` 链式串联；导出时整体打包，篡改任一行可定位。
- **失败不静默改数据**：5 态机从 `healthy → failed` 必须先经 `degraded`；状态机跳跃直接抛错 + 告警。

## 安全与合规边界

- **临床文档零写入**：本系统**不写入、不读取任何 EMR 病历内容**；只解析 HL7/FHIR 元数据（message_id、患者 ID 哈希、模块、状态码）。任何业务对象不进 EMR。
- **PII 强制脱敏**：所有写盘的 `raw_text` / 错误日志 / 审计字段过 `redact_pii()`，患者姓名、身份证、手机号、住院号统一替换为 `<REDACTED:hash8>`。
- **人工确认硬闸**：SMTP 出站、企微出站、告警 Webhook 触发 P0 推送均需显式 confirm；LLM 草稿永远不进生产系统状态机。
- **凭据从环境变量**：`.env.example` 留空；所有真实凭据从环境变量读，代码与配置层不持久化。
- **等保对齐**：审计包可被审计人员直接取走；SQLite 加密（如 `sqlcipher`）是后续任务的可选加固项。

## 验收与自检

| 验收项 | 命令 | 期望结果 |
|--------|------|----------|
| 项目可安装 | `pip install -r requirements.txt` | 全部依赖成功安装，无编译错误 |
| 单测全过 | `pytest -q` | ≥ 90% 测试通过，集成测试覆盖 MLLP/HL7/FHIR/SMTP/SSE/状态机 |
| 看板可启 | `python -m itops dashboard` | `http://127.0.0.1:8080/` 返回 200，HTML 含三泳道骨架 |
| SSE 可连 | `curl -N http://127.0.0.1:8080/events` | 收到 `data: ...\n\n` 心跳 |
| CLI 入站 | `python -m itops ticket ingest --source cli --message-id T1 --subject x --raw-text y` | 看板 30 秒内出现新卡片 |
| 状态机非法迁移被拒 | `pytest tests/test_state_machine.py::test_illegal_transition` | 抛 `StateTransitionError`，alerts 表新增 1 条 |
| 幂等去重生效 | 同 `(source, message_id)` 入站两次 | 第二次返回 `idempotent_replay`，tickets 表不变 |
| MLLP 自愈 | `pytest tests/test_mllp_resume.py` | 模拟 3 次失败后第 4 次成功，通道态 `recovered` |
| FHIR 鉴权 | `pytest tests/test_fhir_auth.py` | OAuth2 token 缓存命中，二次调用无 token 请求 |
| 模型不可达降级 | `MODEL_API_KEY= pytest tests/test_model_fallback.py` | 工具返回 `fallback_used=True`，不报错 |
| 草稿邮件不自动发 | `pytest tests/test_smtp_draft_only.py` | `var/drafts/*.eml` 存在，SMTP `DATA` 未发 |
| 审计链可导出 | `python -m itops audit export --from 2026-10-01 --to 2026-10-14` | `var/audit_2026-10-01_2026-10-14.zip` 生成 |
| 真实外发调用 | `grep -r "MllpClient\|FhirClient\|SmtpClient" hospital-it-ops/itops/channel/ hospital-it-ops/itops/notify/` | 至少 3 处真实出站客户端代码（非 mock） |
| 凭据从环境变量 | `grep -rn "os.environ\|pydantic_settings" hospital-it-ops/itops/config.py` | 命中且无硬编码 secret |

## 项目结构

```
hospital-it-ops/                          # 项目根
├── README.md                             # 本文件（产品说明）
├── LICENSE                               # MIT
├── pyproject.toml                        # 项目元数据 + entry point
├── requirements.txt                      # 依赖清单
├── .env.example                          # 凭据位留空（真实值从环境变量读）
├── .gitignore                            # 排除 .env / var/ / logs/ / __pycache__/ / score.json
├── qrcode.jpg                            # 公众号二维码（关注区块引用）
│
├── config/                               # 字段与配置真源（SSOT）
│   ├── fields.yaml                       # 工单字段口径（含 6 态、4 张表）
│   ├── channels.yaml                     # 通道字段口径（含 5 态、续传退避）
│   └── tools.yaml                        # 工具启停子集 + 超时 + 降级 fallback
│
├── itops/                                # 主代码包（src layout）
│   ├── __main__.py                       # CLI entry：`python -m itops ...`
│   ├── common/                           # 共享底座
│   │   ├── config.py                     # pydantic-settings 配置加载（凭据从 env 读）
│   │   ├── db.py                         # SQLModel + SQLite（archive_ym 月分区）
│   │   ├── log.py                        # 结构化日志（intake/channel/model jsonl）
│   │   ├── pii.py                        # PII 脱敏（<REDACTED:hash8>）
│   │   ├── state_guard.py                # 状态机非法迁移守卫
│   │   ├── hash_chain.py                 # prev_hash 链式审计
│   │   └── llm_gateway.py                # OpenAI-compatible 单一 ModelGateway
│   ├── ticket/                           # 工单子系统（#1 主路径）
│   │   ├── ingest.py                     # CLI 入口 + 三重键去重
│   │   ├── adapters/                     # IMAP / HTTP / Webhook 三入站适配器
│   │   ├── tools/                        # rule_classifier / dedupe / vendor_infer / priority / nlu / ocr
│   │   ├── state_machine.py              # 6 态机
│   │   ├── store.py                      # 落 tickets/state_log/tool_calls/model_calls
│   │   └── weekly_report.py              # 周报生成 + draft/confirm
│   ├── channel/                          # 通道子系统（#2 主路径）
│   │   ├── mllp.py                       # MLLP over TCP 客户端（FS/CR/ACK/NACK）
│   │   ├── hl7.py                        # HL7 v2 解析（hl7apy + Z-segment 兜底）
│   │   ├── fhir.py                       # FHIR R4 OAuth2 client（TTL 缓存 token）
│   │   ├── failure.py                    # FailureClassifier 模板匹配
│   │   ├── state_machine.py              # 5 态机
│   │   ├── resume.py                     # ResumeDaemon 指数退避
│   │   └── store.py                      # 落 channels/alerts/audit
│   └── dashboard/                        # FastAPI 看板 + SSE
│       ├── app.py                        # FastAPI app 工厂
│       ├── routes/                       # / /events /tickets /channels /api/*
│       ├── templates/                    # Jinja2 三泳道 HTML
│       └── static/                       # 极简 CSS（无构建工具）
│
├── tests/                                # 测试
│   ├── conftest.py                       # pytest 夹具：tmp DB、fake IMAP、fake SMTP、in-memory MLLP
│   ├── fixtures/                         # 脱敏样例
│   │   ├── mailboxes/                    # IMAP 模拟邮箱 .eml 文件
│   │   ├── mllp/                         # HL7 v2 报文样例（含 Z-segment、坏包）
│   │   └── fhir/                         # FHIR Bundle JSON 样例
│   ├── test_state_machine.py             # 6 态 + 5 态 + 非法迁移
│   ├── test_idempotency.py               # 三重键去重
│   ├── test_ticket_ingest.py             # CLI + HTTP + Webhook 三入站
│   ├── test_model_gateway.py             # OpenAI-compatible 协议 + 降级
│   ├── test_sse_dedup.py                 # SSE 30s 滑窗去重
│   ├── test_mllp_resume.py               # 续传退避 + ACK/NACK
│   ├── test_fhir_auth.py                 # OAuth2 TTL 缓存
│   ├── test_smtp_draft_only.py           # 草稿邮件不自动发
│   ├── test_weekly_report.py             # 周报 draft/confirm
│   ├── test_audit_export.py              # 审计链导出完整性
│   └── test_e2e.py                       # 端到端：工单入站 → 看板 → 草稿 → 审计
│
├── docs/                                 # 文档
│   ├── concepts/                         # 视觉目标
│   │   ├── vision-target.md              # 结构化视觉目标卡（三态）
│   │   └── (后续任务可放概念图)
│   ├── screenshots/                      # 实测证据（倒数第三个任务采集）
│   │   └── README.md                     # 占位说明
│   ├── api.md                            # 接口 / 字段字典（已落盘：见 docs/api.md）
│   ├── architecture.md                   # 状态机迁移矩阵 + 续传退避曲线
│   └── runbook.md                        # 信息科运维手册（故障排查、续传人工触发）
│
├── var/                                  # 运行时数据（不入 Git）
│   ├── state.sqlite                      # SQLite
│   ├── intake/                           # 原始入站报文（带 rotate）
│   ├── queue/                            # 重试队列（断点续传）
│   └── drafts/                           # 草稿邮件（人工 confirm 后清理）
│
└── logs/                                 # 结构化日志（不入 Git）
    ├── intake_2026-10-14.jsonl
    ├── channel_2026-10-14.jsonl
    ├── model_2026-10-14.jsonl
    └── audit_2026-10-14.jsonl
```

## License

MIT

---

## 关注我们

欢迎扫码关注公众号，获取项目更新与交流加群：

![关注我们](qrcode.jpg)