# 错误码表

> 适用对象: **信息科值班 / 第三方系统对接方**。本表汇总 CLI 与 HTTP 两类错误码。
>
> **约定**:
> - 错误码一旦发布即**不再重编号**;新增错误码只能往后追加(`E100+`)。
> - CLI 错误以 `[E0xx NAME] message` 形式打到 stderr,退出码见 `exit_code` 列。
> - HTTP 错误返回 `{"detail": "..."}` 或领域结构化对象(如 `illegal_transition`),
>   状态码以 `status` 列为准。
> - 修复建议是**默认路径**——具体环境若不同,以现场排查为准。

---

## 1. CLI 退出码 (E0xx,源自 `itops/common/errors.py`)

| 错误码 | 名称 | 退出码 | 触发场景 | 默认修复 | 示例 |
|--------|------|--------|----------|----------|------|
| **E001** | `CONFIG_MISSING` | 2 | `.env` 中关键变量未填(`DB_PATH` / `MODEL_BASE_URL` / `MODEL_API_KEY` / `MODEL_NAME` 之一缺失) | 复制 `.env.example` 为 `.env` 并填齐四项;运行 `python -c "from itops.common.credentials import load_credentials; load_credentials()"` 验证 | `Missing critical credentials: - DB_PATH - MODEL_API_KEY` |
| **E002** | `BAD_CREDENTIAL` | 2 | 凭据被远端拒绝(例如 SMTP 535 / IMAP AUTH 失败 / FHIR 401) | 重新生成对应凭据,更新 `.env` 后重启进程;用 `python -c "import smtplib; smtplib.SMTP('...', 465).login(...)"` 单独验证 | `SMTP 535 Authentication failed` |
| **E003** | `INVALID_CHANNEL_ID` | 2 | `--channel-id` 含非 `[a-z0-9._-]` 字符(用于 `var/state.sqlite` 唯一键) | 改为 `[a-z0-9._-]` 组合,典型格式如 `his-vendor-a` | `channel id 'HIS/A' 含非法字符 '/'` |
| **E004** | `MISSING_ARG` | 2 | 必填 CLI 参数未传(典型如 `--vendor` / `--module` / `--date-from`) | 跑 `python -m itops ticket report --help` 看必填项 | `--date-from is required for --range=last-week` |
| **E010** | `NETWORK_UNREACHABLE` | 10 | 第三方服务无响应(SMTP / IMAP / FHIR / 企业微信 / 通知 Webhook 连接超时或拒绝) | `curl -v <endpoint>` 验证网络可达;检查防火墙 / 代理 / 端口 | `Connection refused: smtp.example.com:465` |
| **E011** | `IMAP_IDLE_UNSUPPORTED` | 10 | IMAP 服务器不支持 IDLE,需降级为轮询 | 设 `IMAP_POLL_INTERVAL=60` 并重启 IMAP daemon;服务端推荐开启 IDLE 扩展 | `CAPABILITY: IMAP4rev1` 不含 `IDLE` |
| **E012** | `MLLP_HANDSHAKE_TIMEOUT` | 10 | MLLP over TCP 连接已建立但 `VT` 帧 + ACK 在 `MLLP_ACK_TIMEOUT_SEC` 内未回 | 检查对端 HIS / PACS / LIS 进程是否在线;调整 `MLLP_ACK_TIMEOUT_SEC`;查看 `logs/channel_*.jsonl` 详细抓包 | `mllp send timeout after 10s` |
| **E013** | `FHIR_OAUTH_EXPIRED` | 10 | FHIR OAuth token 过期(典型 1 小时) | 触发 `python -m itops channel fhir refresh-token`;若仍失败,核对 `FHIR_AUTH_URL` 与客户端凭据 | `401 token expired at 2026-10-15T08:30:00Z` |
| **E020** | `PARSE_FAILED` | 20 | HL7 v2 / FHIR JSON / webhook payload 解析失败 | 检查 `logs/intake_*.jsonl` 原始 raw 字段;典型有 BOM 混入、字段缺失、GBK/UTF-8 错编 | `hl7apy: unexpected segment "OBR"` |
| **E021** | `INVALID_INTENT_UUID` | 20 | `intake_uuid` 不是合法 UUID 格式 | 客户端修复 UUID 生成逻辑;服务端严格校验(v4) | `intake_uuid='abc-123' 不符合 v4 格式` |
| **E022** | `EML_RENDER_FAILED` | 20 | 草稿邮件渲染失败(模板缺失 / 字段类型错误) | 升级 `itops.channel.mailer` 后重跑;看 `logs/channel_*.jsonl` 的 traceback | `KeyError: 'failure_class'` |
| **E030** | `MODEL_UNREACHABLE` | 30 | OpenAI-compatible 端点不可达 / 返回非 200 / 响应 JSON 结构不匹配 | `curl -v $MODEL_BASE_URL/models` 验证;若可达,核对 `MODEL_NAME` 与响应 schema | `model 502 from upstream` |
| **E031** | `MODEL_TIMEOUT` | 30 | 模型调用超过 `MODEL_TIMEOUT` 秒 | 增大 `MODEL_TIMEOUT`;若是网络问题,改走专线 / 院内 LLM | `model call timeout after 30s` |
| **E032** | `MODEL_SCHEMA_INVALID` | 30 | 模型响应缺字段(如 `class` / `reason`)或类型错误 | 启用 strict schema 校验;`fallback_classifier.rules` 提供确定性降级路径 | `expected str, got None for 'class'` |
| **E040** | `ILLEGAL_STATE` | 40 | 状态机推进非法(典型:从 `intake` 直接跳到 `resolved`) | 按 `TICKET_TRANSITIONS` 白名单选合法 `to_state`;详见 `docs/state-machine.md`(若存在) | `from=intake to=resolved allowed=['classified']` |
| **E041** | `STATE_LOG_BROKEN` | 40 | StateLog 时间线断链(prev_hash 不匹配) | 触发审计导出 `python -m itops audit export`;`var/state.sqlite` 走只读快照,联系维护者恢复 | `prev_hash mismatch at log id=42` |
| **E050** | `DATABASE_ERROR` | 50 | SQLite 锁等待 / 写盘失败 / 迁移异常 | `fuser var/state.sqlite` 看占用;若锁 30s+,检查是否有 daemon 未关;`var/state.sqlite-wal` 与 `-shm` 残留需清 | `OperationalError: database is locked` |
| **E051** | `MIGRATION_VERSION_MISMATCH` | 50 | `schema_version` 元数据低于代码版本,启动时拒绝 | 跑 `python -m itops db upgrade`;若失败,导备份后重建 | `schema_version=0 expected≥3` |
| **E099** | `UNKNOWN` | 99 | 未捕获异常(任何模块主动捕获后塞到这一类) | 看完整 traceback + `logs/*.jsonl` 的最后一行;若是依赖版本问题,固定 `requirements.txt` | `Exception: ...` |

> 退出码语义: `0` 成功;`2` 配置 / 参数;`10` 网络;`20` 解析;`30` 模型;`40` 状态;`50` 数据库;`99` 其它。

---

## 2. HTTP 状态码语义

| 状态码 | 含义 | 触发 | 修复 / 处理 |
|--------|------|------|-------------|
| 200 | OK | 读 / 状态机推进成功 | — |
| 201 | Created | 资源已创建(`POST /intake` / `/webhook/wecom` / 草稿首次落盘) | 响应体 `ticket_id` 即为新建资源主键 |
| 400 | Bad Request | 参数类型 / 必填缺失 / 路径非法 | 看 `detail` 字段;典型: webhook `{"detail":"empty content"}`;`/draft-preview?path=../etc/passwd` 触发 400 `path escapes draft_dir` |
| 401 | Unauthorized | Bearer token 缺失 / 错 / 过期 | 重发时附 `Authorization: Bearer <HTTP_INGEST_TOKEN>`;对端 webhook 签名重算 |
| 404 | Not Found | 资源不存在(典型 `ticket#42` / `channel#pacs-his` / `draft not found`) | 复核 id;`/api/tickets/{id}` 用真实主键 |
| 409 | Conflict | 状态机非法 / 凭据缺失 | `illegal_transition` 回显 `from/to/allowed`;`ChannelMailerConfigError` 走 409,补 `.env` 后重试 |
| 422 | Unprocessable Entity | Pydantic 校验失败 | 看 FastAPI 默认 `detail[].loc/msg/type` |
| 500 | Internal Server Error | 内部异常(已捕获但未分类) | `logs/intake_*.jsonl` / `logs/channel_*.jsonl` 查 traceback |
| 502 | Bad Gateway | 上游失败(SMTP / FHIR / 模型 / 通知 webhook) | 复核上游凭据与网络;`ChannelMailerSendError` 走 502 |
| 503 | Service Unavailable | 服务未就绪(典型: `HTTP_INGEST_TOKEN` 服务端未配置) | 配齐 `.env` 后重启进程 |

---

## 3. 错误响应结构

### 3.1 标准结构(`{"detail": ...}`)

```json
{"detail": "ticket#42 not found"}
```

### 3.2 状态机非法(`/api/tickets/{id}/transition`)

```json
{
  "error": "illegal_transition",
  "from": "intake",
  "to": "resolved",
  "allowed": ["classified"]
}
```

### 3.3 邮件发送失败(`/api/incidents/{id}/confirm`)

```json
{
  "detail": "SMTP 535 Authentication failed"
}
```

> 状态码为 409 表示 `ChannelMailerConfigError`(凭据缺失);502 表示
> `ChannelMailerSendError`(上游拒收)。两者**不**会自动重试,须值班人工复核。

### 3.4 草稿预览路径校验(`/draft-preview`)

```json
{"detail": "path escapes draft_dir: ../../etc/passwd"}
```

> 服务端用 `Path.is_relative_to(CHANNEL_DRAFT_DIR)` 拒绝任何目录逃逸,
> 避免 `?path=../../etc/passwd` 类 LFI。

---

## 4. 错误日志的快速定位

```bash
# 全部 E0xx 错误
grep -E '\[E0[0-9]{2}' logs/*.log | tail -50

# 单类(如 E050 DATABASE)
grep -E '\[E050' logs/*.log | tail -20

# 某 ticket 的全部状态推进
sqlite3 var/state.sqlite "SELECT * FROM state_log WHERE entity_id=42 ORDER BY ts;"

# 某 channel 的 5 态时间线
sqlite3 var/state.sqlite "SELECT from_state,to_state,reason,ts FROM state_log WHERE entity_type='channel' AND entity_id=(SELECT id FROM channels WHERE channel_id='pacs-his') ORDER BY ts;"
```

> 错误日志全部走三轨 JSONL:`logs/intake_*.jsonl` / `logs/channel_*.jsonl` /
> `logs/model_*.jsonl`。**禁止**用 `> /dev/null` 丢掉——飞检审计会要。
