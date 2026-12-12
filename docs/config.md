# 配置项表 (.env 变量)

> 适用对象: **信息科部署 / 第三方集成方**。本表列出所有 `.env` 变量,字段顺序与
> `.env.example` 保持一致便于核对。
>
> **约定**:
> - 关键变量(`DB_PATH` / `MODEL_*`)缺失时启动即报错(`E001 CONFIG_MISSING`)。
> - 凭据**一律从环境变量读取**,绝不硬编码到代码或测试用例。
> - `默认值` 列:进程内 Pydantic 读取不到 `.env` 时的兜底;生产环境必须显式覆盖。
> - `何时必填` 列:对应通道 / 模块真正工作时才需要;探针或开发模式可留空。

---

## 1. 入站通道

| 变量名 | 类型 | 默认 | 何时必填 | 说明 |
|--------|------|------|----------|------|
| `IMAP_HOST` | str | `""` | IMAP 收件通道 | 企业邮箱 IMAP 服务器,典型如 `imap.exmail.qq.com` |
| `IMAP_PORT` | int | `993` | IMAP | 993(SSL)/ 143(明文);SSL 优先 |
| `IMAP_USER` | str | `""` | IMAP | 工单邮箱账号,典型 `itops@<HOSPITAL_DOMAIN>` |
| `IMAP_PASS` | str | `""` | IMAP | 邮箱密码或授权码;**绝不**写入仓库 |
| `IMAP_POLL_INTERVAL` | int | `30` | IMAP 降级 | IDLE 不可用时的轮询间隔(秒),30–120 安全区间 |
| `IMAP_FOLDER` | str | `INBOX` | IMAP | 收件文件夹;`Junk` / `Spam` 不接 |
| `HTTP_INGEST_TOKEN` | str | `""` | HTTP 入站 | `POST /intake` 的 Bearer token;缺失时该端点 503 |
| `WECOM_BOT_TOKEN` | str | `""` | Webhook 入站 | 企业微信 / 飞书 / 钉钉 机器人回调签名 HMAC 密钥 |

---

## 2. 接口通道 (P2: HIS / EMR / PACS / LIS)

| 变量名 | 类型 | 默认 | 何时必填 | 说明 |
|--------|------|------|----------|------|
| `MLLP_HOST` | str | `127.0.0.1` | MLLP 服务端 | 本地监听地址;`0.0.0.0` 仅在内网可信环境 |
| `MLLP_PORT` | int | `9998` | MLLP 服务端 | HL7 v2 over TCP 监听端口;避免与 `DASHBOARD_PORT` 冲突 |
| `MLLP_REMOTE_HOST` | str | `""` | MLLP 客户端 | 对端 HIS / PACS / LIS 地址,主动拨号模式必填 |
| `MLLP_KEEPALIVE_SEC` | int | `30` | MLLP | 心跳间隔 |
| `MLLP_ACK_TIMEOUT_SEC` | int | `10` | MLLP | 等待 ACK 的最长秒数;超时报 E012 |
| `FHIR_BASE_URL` | str | `""` | FHIR 读 | FHIR R4 服务根,典型如 `https://fhir.example.com/api/FHIR/R4` |
| `FHIR_AUTH_URL` | str | `""` | FHIR 写 | OAuth2 token 端点;只读可不配 |
| `FHIR_TOKEN` | str | `""` | FHIR 读 | 静态 token,优先用 OAuth |
| `FHIR_OAUTH_CLIENT_ID` | str | `""` | FHIR OAuth | 客户端 ID;与 `FHIR_AUTH_URL` 配套 |
| `FHIR_OAUTH_CLIENT_SECRET` | str | `""` | FHIR OAuth | 客户端密钥 |

---

## 3. 模型网关 (OpenAI-compatible)

| 变量名 | 类型 | 默认 | 何时必填 | 说明 |
|--------|------|------|----------|------|
| `MODEL_BASE_URL` | str | `""` | **关键** | OpenAI-compatible 端点,典型 `https://api.openai.com/v1` / `http://<INTERNAL_LLM>/v1` |
| `MODEL_API_KEY` | str | `""` | **关键** | API key;`sk-...` 风格;**绝不**入库 |
| `MODEL_NAME` | str | `""` | **关键** | 模型标识,典型 `gpt-4o-mini` / `qwen2.5-72b-instruct` |
| `MODEL_TIMEOUT` | int | `30` | 模型调用 | 单次 HTTP 超时秒;超过判 E031 |
| `MODEL_MAX_RETRIES` | int | `2` | 模型调用 | 失败后重试次数(指数退避);0 表示不重试 |

> **关键**: `MODEL_BASE_URL` / `MODEL_API_KEY` / `MODEL_NAME` 任意一项缺失,
> 启动时报 `E001 CONFIG_MISSING`(退出码 2)。

---

## 4. 出站通道

| 变量名 | 类型 | 默认 | 何时必填 | 说明 |
|--------|------|------|----------|------|
| `SMTP_HOST` | str | `""` | SMTP 草稿邮件 | 出站 SMTP 服务器 |
| `SMTP_PORT` | int | `465` | SMTP | 465(SSL)/ 587(STARTTLS) |
| `SMTP_USER` | str | `""` | SMTP | 发件账号 |
| `SMTP_PASS` | str | `""` | SMTP | 发件密码 / 授权码 |
| `SMTP_FROM` | str | `""` | SMTP | 发件人地址,典型 `IT Ops <itops@<HOSPITAL_DOMAIN>>` |
| `SMTP_USE_SSL` | bool | `true` | SMTP | `false` 时改用 STARTTLS |
| `NOTIFY_WEBHOOK_URL` | str | `""` | 告警聚合推送 | 告警 webhook,典型对接企业微信群机器人 / 钉钉 |
| `WATCH_LOG_PATHS` | str | `""` | 日志监控 | 逗号分隔的待监控日志路径,默认 `logs/intake_.jsonl,logs/channel_.jsonl,logs/model_.jsonl` |

> **安全约束**: SMTP 草稿邮件**永不自动签名**;`/api/incidents/{id}/confirm` 是
> 唯一发送入口,且必须由值班员点过 `/draft` 看过正文。

---

## 5. 本地持久化与服务端口

| 变量名 | 类型 | 默认 | 何时必填 | 说明 |
|--------|------|------|----------|------|
| `DB_PATH` | str | `""` | **关键** | SQLite 文件路径;绝对路径或相对项目根,典型 `var/state.sqlite` |
| `DASHBOARD_HOST` | str | `127.0.0.1` | 服务端口 | 看板监听地址 |
| `DASHBOARD_PORT` | int | `8080` | 服务端口 | 看板监听端口;避免与 `MLLP_PORT` 冲突 |

> **关键**: `DB_PATH` 缺失时启动报 `E001 CONFIG_MISSING`。

---

## 6. 周报 / 审计 / 自愈

| 变量名 | 类型 | 默认 | 何时必填 | 说明 |
|--------|------|------|----------|------|
| `WEEKLY_REPORT_DAY` | int | `4` | 周报 cron | 周报触发日(`0=周一 ... 6=周日`),默认周五 |
| `WEEKLY_REPORT_HOUR` | int | `17` | 周报 cron | 周报触发小时(24h) |
| `WEEKLY_REPORT_MINUTE` | int | `0` | 周报 cron | 周报触发分钟 |
| `RESUME_BACKOFF_INITIAL` | int | `60` | 通道自愈 | 通道恢复重试初始退避(秒) |
| `RESUME_BACKOFF_MAX` | int | `300` | 通道自愈 | 通道恢复重试最大退避(秒) |
| `RESUME_DAEMON_INTERVAL` | int | `60` | 通道自愈 | 自愈守护进程轮询间隔(秒) |

---

## 7. 安全 / PII 脱敏

| 变量名 | 类型 | 默认 | 何时必填 | 说明 |
|--------|------|------|----------|------|
| `PII_HASH_SALT` | str | `change-me-in-production` | 脱敏盐 | 患者标识 / 邮箱哈希的盐;**生产必须改** |

> `change-me-in-production` 是开发占位,生产环境必须改为 32+ 字节随机串并妥善
> 保管;若不换,审计哈希可被反查。

---

## 8. 配置矩阵 (关键 vs 凭据 vs 业务)

| 类别 | 变量 |
|------|------|
| **关键 (启动阻塞)** | `DB_PATH` / `MODEL_BASE_URL` / `MODEL_API_KEY` / `MODEL_NAME` |
| **凭据 (按通道必填)** | `IMAP_*` / `HTTP_INGEST_TOKEN` / `WECOM_BOT_TOKEN` / `MLLP_REMOTE_HOST` / `FHIR_*` / `SMTP_*` |
| **业务参数 (有默认值)** | `IMAP_PORT` / `IMAP_POLL_INTERVAL` / `IMAP_FOLDER` / `MLLP_HOST` / `MLLP_PORT` / `MLLP_KEEPALIVE_SEC` / `MLLP_ACK_TIMEOUT_SEC` / `MODEL_TIMEOUT` / `MODEL_MAX_RETRIES` / `SMTP_PORT` / `SMTP_USE_SSL` / `DASHBOARD_HOST` / `DASHBOARD_PORT` / `WEEKLY_REPORT_*` / `RESUME_*` |
| **安全 (生产必须改)** | `PII_HASH_SALT` |
| **可观测 (可选)** | `NOTIFY_WEBHOOK_URL` / `WATCH_LOG_PATHS` |

---

## 9. 校验 / 自检

```bash
# 关键变量是否齐
python -c "from itops.common.credentials import load_credentials; load_credentials()"

# 列出全部生效配置(注意:凭据值会被 pydantic 屏蔽,只显示 key)
python -c "from itops.common.settings import AppSettings; s = AppSettings(); print('\n'.join(sorted(s.model_dump().keys())))"

# 单元测试覆盖所有变量被读取
pytest tests/test_settings_env_complete.py -q
```

> 单元测试要求 `.env.example` 中每个变量都在 `AppSettings` 字段表里有对应;
> 反向也成立(每个字段在 `.env.example` 都有占位)。漏配时 `tests/test_env_example_complete.py` 会失败。
