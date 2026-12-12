# 医院 IT 运维 Runbook

> 适用对象: **医院信息科 / 第三方运维驻场**。本手册汇总 8 类高频故障的处置流程,
> 每章均配一个 `docs/runbook/commands/<NN>_<slug>.sh` 一键脚本, 可复制粘贴使用。
>
> **安全约束**:
> 1. 所有脚本默认 **DRY-RUN** (只探测、只打印), 需要写盘 / 改 .env / 杀进程的步骤
>    都加了 `*_FORCE_*=1` 显式开关。
> 2. **凭据从环境变量读取**, 不得在命令行、`.env`、脚本里硬编码生产密钥。
> 3. 跑前先 `source hospital-it-ops/.env` 加载当前生效配置 (或使用现有的服务管理进程 env)。
> 4. 每次执行后追加一条日志到 `hospital-it-ops/logs/<event>.log`, 便于审计。
> 5. 任一脚本的 `VERIFY-*` 行为分三档:
>    - `VERIFY-OK`: 修复完成、断言已通过
>    - `VERIFY-PENDING`: 修复已落盘, 等待异步状态收敛 (例如 `intake.idle_resumed`)
>    - `VERIFY-SKIP`: 凭据 / DB / 进程未到位, 跳过该步 (需要在装好凭证的环境里重跑)

## 0. 通用前置

| 工具 / 环境变量 | 说明 |
|-----------------|------|
| `ITOPS_ROOT`    | 仓库根目录 (runbook 脚本据此定位 `hospital-it-ops/.env`、`var/state.sqlite`、`logs/`) |
| `DB_PATH`       | SQLite 文件路径, 默认 `${ITOPS_ROOT}/hospital-it-ops/var/state.sqlite` |
| `MLLP_LISTEN_PORT` | MLLP 监听端口, 默认 2575 |
| `MODEL_BASE_URL` / `MODEL_API_KEY` | LLM 网关地址与凭据 |
| `DASHBOARD_HOST` / `DASHBOARD_PORT` | 看板服务地址, 默认 127.0.0.1:8080 |
| `FHIR_BASE_URL` / `FHIR_CLIENT_ID` / `FHIR_CLIENT_SECRET` | FHIR OAuth 凭据 |

执行任一脚本前, 建议先在值班机上跑:

```bash
cd hospital-it-ops
export ITOPS_ROOT=$(cd ../ && pwd)
```

> 以下每章末尾的 `!bash docs/runbook/commands/<NN>_<slug>.sh` 是可直接复制的一行命令。
> 真实运维环境请通过 supervisor / systemd 把命令包成 unit, 不要直接 nohup。

---

## 1. IMAP 凭据失效 (工单池静默)

**现象**

- `serve-intake` 守护进程的 `intake_*.jsonl` 出现 `E001 凭据缺失` 或 `E005 IMAP_AUTH_FAILED`。
- 工单池超过 30 分钟无新邮件入站, 但 `last_uid` 文件无变化。
- `imap_idle_healthcheck.sh` 退出码非 0。

**定位**

```bash
# 1) 看最新错误码
tail -n 200 logs/intake_$(date -u +%Y%m%d).jsonl | grep -E '"event":"intake\.(error|fail|auth)"'

# 2) 直连一次 IMAP (需 IMAP_HOST/USER/PASS)
IMAP_PROBE_REAL=1 bash docs/runbook/commands/01_imap_credential.sh
```

**修复**

1. 登入企业邮箱后台, **吊销旧的应用专用密码** 并 **签发新密码**。
2. 把新密码写入 `hospital-it-ops/.env` 的 `IMAP_PASS=` (或用 vault 注入 env)。
3. 重启 `serve-intake` 让 IDLE 客户端重新握手。
4. OAuth 场景需刷新 `IMAP_OAUTH_REFRESH_TOKEN` 并重跑 `intake_auth_probe`。

**验证**

- `tail -f logs/intake_*.jsonl | grep intake.idle_resumed` 在 60s 内出现。
- `python -m itops ticket list --since=5m` 数量持续增长。

**一键脚本**

```bash
bash docs/runbook/commands/01_imap_credential.sh
# 真刷新:  IMAP_PROBE_REAL=1 IMAP_FORCE_FIX=1 bash docs/runbook/commands/01_imap_credential.sh
```

---

## 2. MLLP 端口被占 (通道监听失败)

**现象**

- `channel.probe` 日志连续报 `OSError: [Errno 98] address already in use`。
- HIS/LIS 上游 TCP 探活 ack 超时。
- `nc 127.0.0.1 2575` 连接被拒绝或被陌生进程 ack。

**定位**

```bash
# 找谁占着 MLLP 端口
ss -ltnp 2>/dev/null | grep :2575 || netstat -ano | grep :2575
```

**修复**

1. 占用方是上一个 itops 实例 → 停 supervisor 残留 → 重启 `serve-channel`。
2. 占用方是无关服务 (例: 测试用 `python -m mllp_echo`) → 通知责任人, 或把 `MLLP_LISTEN_PORT` 改到备用端口 (`2576`)。
3. 若端口泄漏到 `127.0.0.1:0`, 用 `MLLP_LISTEN_HOST=127.0.0.1` 强制绑回环。

**验证**

- 用 MLLP FS 帧发一个 `MSH` 包, 期待 `0x06` ACK 或 `0x15` NACK:

```bash
printf '\x0bMSH|^~\\&|TEST|TEST|RECV|RECV|20261015||ACK||2.5\x1c\r' | nc -w 2 127.0.0.1 2575 | xxd -p | head -c 16
```

**一键脚本**

```bash
bash docs/runbook/commands/02_mllp_port.sh
# 强杀占用: MLLP_FORCE_KILL=1 bash docs/runbook/commands/02_mllp_port.sh
# 改端口:    MLLP_APPLY_PORT_CHANGE=1 bash docs/runbook/commands/02_mllp_port.sh
```

---

## 3. LLM 模型不可达 (degraded 持续 true)

**现象**

- `nlu_tool` / `vendor_infer` / `priority` 工具 `degraded=True` 持续 >= 5 分钟。
- `model_calls` 表 `status ∈ {timeout, http_5xx, http_error}` 占比 > 80%。
- 看板"模型健康"灯变红。

**定位**

```bash
# 1) health 探活
curl -sS -o /dev/null -w "%{http_code}\n" --max-time 3 "${MODEL_BASE_URL%/v1}/health"

# 2) 统计最近 5 分钟
sqlite3 hospital-it-ops/var/state.sqlite "SELECT status, COUNT(*) FROM model_calls WHERE ts >= datetime('now','-5 minutes') GROUP BY status"
```

**修复**

1. **凭据过期**: 重新签发 `MODEL_API_KEY`, 写回 `.env`, 重启进程。
2. **上游故障**: 把 `MODEL_BASE_URL` 切到备用 base (本地 ollama / 第二供应商), 触发工具降级到 `rule_based`。
3. **网络隔离**: 出口 IP 被禁 → 联系医保云 / 医院网信, 提交白名单。
4. **超时过短**: 把 `MODEL_TIMEOUT` 从 10 提到 30, 临时缓解 (事后需回滚)。

**验证**

- 跑一次 `python -m itops vendor infer --probe`, 期待 `status=ok` 且 `degraded=False`。
- 看板"模型健康"灯 30s 内回绿。

**一键脚本**

```bash
bash docs/runbook/commands/03_model_unreachable.sh
# 强制回退 base_url: MODEL_FORCE_FALLBACK=1 bash docs/runbook/commands/03_model_unreachable.sh
```

---

## 4. SQLite 锁等待 (database is locked)

**现象**

- `state_log` / `tool_calls` 写入随机失败, 报错 `OperationalError: database is locked`。
- `archive_old_records` 跑批超时或被 SIGABRT。
- 现象反复: 重启后短暂恢复, 之后又锁。

**定位**

```bash
# 1) 看是否有遗留 itops 进程
ps -W 2>/dev/null | grep -iE "itops|python" | grep -v grep

# 2) 看当前 PRAGMA
sqlite3 hospital-it-ops/var/state.sqlite "PRAGMA journal_mode; PRAGMA busy_timeout"
```

**修复**

1. 找出所有 `serve-*` 残留进程, `taskkill //F //PID <pid>` (Windows) 或 `kill -9`。
2. 开启 **WAL 模式** + `busy_timeout=30000ms` + `synchronous=NORMAL`。
3. 如仍锁, 检查 `var/state.sqlite-wal` 文件大小; 若 > 50MB, 触发一次 `archive_old_records`。

**验证**

- 5 次连续 `INSERT` 全部 `ok` (脚本里已自带 5-write 烟测)。

**一键脚本**

```bash
bash docs/runbook/commands/04_sqlite_locked.sh
# 强杀进程:   DB_LOCK_FORCE_KILL=1 bash docs/runbook/commands/04_sqlite_locked.sh
# 改 PRAGMA:  DB_LOCK_APPLY_PRAGMA=1 bash docs/runbook/commands/04_sqlite_locked.sh
```

---

## 5. FHIR OAuth 过期 (fhir.client 持续 401)

**现象**

- `channel.fhir.client` 调 `_search` / `Patient` / `Observation` 全部 401。
- `logs/channel_*.jsonl` 出现 `fhir.auth.refreshed=false` 连续多条。
- 通道状态卡在 `probe_failed` 或 `retry_exhausted`。

**定位**

```bash
# 1) 用 client_credentials 拿一次新 token (需 FHIR_CLIENT_ID/SECRET)
FHIR_FORCE_REFRESH=1 bash docs/runbook/commands/05_fhir_oauth_expired.sh

# 2) 看 token 缓存文件 age
ls -la hospital-it-ops/var/cache/fhir_token.json 2>/dev/null
```

**修复**

1. **凭据泄露**: 撤旧 `client_secret`, 在 FHIR 授权服务器签发新 secret。
2. **token 缓存未刷新**: 删 `var/cache/fhir_token.json`, 重启 `serve-channel`。
3. **.env 占位**: `FHIR_FORCE_ROTATE=1` 把 `FHIR_ACCESS_TOKEN` 置为 `__PENDING_OAUTH_REFRESH__`。
4. **scope 错**: 检查 `client_credentials` 对应 `scope` 至少含 `user/*.read`。

**验证**

- `python -m itops channel probe <channel_id>` 最近 60s 出现 `status=ok`。
- 死信表 `dead_letter` 对应 `channel_id` 行不再增长。

**一键脚本**

```bash
bash docs/runbook/commands/05_fhir_oauth_expired.sh
# 真刷新:   FHIR_FORCE_REFRESH=1 bash docs/runbook/commands/05_fhir_oauth_expired.sh
# 清缓存:   FHIR_FORCE_CLEAR_CACHE=1 bash docs/runbook/commands/05_fhir_oauth_expired.sh
# 强制轮转: FHIR_FORCE_ROTATE=1 bash docs/runbook/commands/05_fhir_oauth_expired.sh
```

---

## 6. 死信堆积 (DLQ > 50)

**现象**

- 看板"死信告警"灯变红: `dead_letter > 50`。
- 告警邮件频率上升, 同一 `channel_id + reason` 重复出现。

**定位**

```bash
# 1) 总数
sqlite3 hospital-it-ops/var/state.sqlite "SELECT COUNT(*) FROM dead_letter"

# 2) top 3 死信分组
sqlite3 -separator '|' hospital-it-ops/var/state.sqlie "SELECT channel_id, reason, COUNT(*) c FROM dead_letter GROUP BY channel_id, reason ORDER BY c DESC LIMIT 3"
```

**修复**

1. **归档**: 把超过阈值的最老 N 行 (默认 N = 当前数 - 阈值 + 10) 转出到 `var/dlq/YYYYMMDD/dlq_HHMMSS.tsv`。
2. **批量 DELETE**: 归档后从主表 `DELETE` 同样范围的行 (脚本已封装)。
3. **重置 channel**: 把 `status='retry_exhausted'` 的 channel 改回 `'open'`, 让 `serve-channel` 重新探测。
4. **根因**: 看归档 TSV, 找规律 (字段缺失 / 编码错 / 厂商 schema 升级), 写回 Phase 1 / 2 的 `discovery.md`。

**验证**

- `SELECT COUNT(*) FROM dead_letter` 降回 ≤ 阈值。
- `channels` 表中 `retry_exhausted` 状态数为 0。

**一键脚本**

```bash
bash docs/runbook/commands/06_dead_letter_overflow.sh
# 强制归档:   DLQ_FORCE_ARCHIVE=1 bash docs/runbook/commands/06_dead_letter_overflow.sh
# 强制重置:   DLQ_FORCE_RESET_CHANNEL=1 bash docs/runbook/commands/06_dead_letter_overflow.sh
```

---

## 7. 草稿误发 (confirm=True 走错通道)

**现象**

- 通道故障草稿邮件 (channel/mailer.send_draft) 在 `confirm=True` 路径上误发:
  - 收件人是测试邮箱 / 内部白名单
  - 群发超出预期
  - `X-Draft: true` 头丢失, 收件方当作正式工单
- 临床或医保办回信"我们没要求发这个"。

**定位**

```bash
# 1) 看最近一封草稿
ls -1t hospital-it-ops/var/draft/*.eml | head -n 1 | xargs head -n 20

# 2) 看是否所有草稿都带 X-Draft 头
ls hospital-it-ops/var/draft/*.eml | xargs grep -L '^X-Draft: true'
```

**修复**

1. **立即关 SMTP**: `DRAFT_FORCE_DISABLE_SMTP=1` 把 `SMTP_HOST` 置空, 后续 `confirm=True` 全部抛 `MailerConfigError`。
2. **撤回 / 澄清**: 给错发对象回信 + 抄送信息科, 描述此邮件为内部草稿, 不代表院方决策。
3. **追责**: 查 `tool_calls` 表中 `confirm=True` 触发者, 倒查工单流转责任。
4. **流程**: 在 `mailer.send_draft` 加双签 (要 `receiver_confirm` + `boss_confirm` 两份 hash 才放行)。

**验证**

- `python -c "from itops.channel.mailer import ChannelMailer; ChannelMailer().send_draft('pacs-his', {'subject':'t','body':'x'}, confirm=True)"` 抛 `MailerConfigError`。
- 后续 `var/draft/*.eml` 均带 `X-Draft: true` 头。

**一键脚本**

```bash
bash docs/runbook/commands/07_mis_sent_draft.sh
# 强制关 SMTP: DRAFT_FORCE_DISABLE_SMTP=1 bash docs/runbook/commands/07_mis_sent_draft.sh
```

---

## 8. 看板 SSE 不更新 (EventSource 静默)

**现象**

- 浏览器打开 `/` 看到三泳道看板, 但工单状态机迁移 (新工单入、状态变化) 不刷新。
- 手动 F5 才看到新内容。
- 服务端 `broadcaster.publish` 已触发, 但 EventSource 不收事件。

**定位**

```bash
# 1) 探测 /sse content-type
curl -sS -o /dev/null -w "%{content_type}\n" --max-time 3 "http://127.0.0.1:8080/sse"
# 期望: text/event-stream

# 2) 长连 8s 看是否收到 event 帧
curl -N --max-time 8 "http://127.0.0.1:8080/sse" | head -c 2048
# 期望: 第一行 "event: <something>"
```

**修复**

1. **broadcaster 单例悬挂**: 重启 `serve-dashboard` (supervisor 自动重拉, 或手工 `SSE_FORCE_RESTART=1` kill)。
2. **nginx 缓冲**: 反向代理若启用 `proxy_buffering on; proxy_cache`, SSE 会被缓存。
   → 改 `proxy_buffering off;` + `proxy_http_version 1.1; proxy_set_header Connection ""`。
3. **payload 太大**: `broadcaster.publish` 把 `data` 截到 4KB 以内, 避免 EventSource buffer overflow。
4. **鉴权过期**: 重新登录, 让 EventSource 重新携带 cookie。

**验证**

- 8s 长连抓到至少一个 `event: ticket.transitioned` 帧 (脚本自带 4 步断言)。

**一键脚本**

```bash
bash docs/runbook/commands/08_sse_stalled.sh
# 强杀 dashboard: SSE_FORCE_RESTART=1 bash docs/runbook/commands/08_sse_stalled.sh
```

---

## 附: 脚本自检与回归测试

8 个脚本被 `tests/test_runbook_scripts.py` 在 mock 环境 (无真实凭据、无真实 DB) 下逐个跑通,
断言 `subprocess.run([...]).returncode == 0`。本地复跑:

```bash
cd hospital-it-ops
pytest tests/test_runbook_scripts.py -q
```

CI 上以 `--maxfail=1` 模式触发, 任一脚本 `set -e` 失败立即拉红。

## 附: 错误码对照 (E0xx)

| 码 | 章节 | 含义 |
|----|------|------|
| E001 | §1 | 凭据缺失 (IMAP_PASS / IMAP_USER) |
| E005 | §1 | IMAP 认证失败 / OAuth refresh_token 失效 |
| E012 | §2 | MLLP 端口被占 / bind 失败 |
| E020 | §3 | 模型 timeout (>= MODEL_TIMEOUT) |
| E021 | §3 | 模型 4xx (auth / schema) |
| E022 | §3 | 模型 5xx (上游故障) |
| E023 | §3 | 模型返回无法解析 JSON |
| E030 | §4 | SQLite locked / busy timeout 耗尽 |
| E040 | §4 | 状态机非法迁移 (StateGuard 拦下) |
| E050 | §5 | FHIR 401 (token 过期) |
| E051 | §5 | FHIR token 刷新失败 |
| E060 | §6 | 死信行数 > 阈值 |
| E070 | §7 | 草稿 confirm=True 但 X-Draft 头缺失 |
| E080 | §8 | broadcaster.publish 失败 (sse 异常) |

错误码统一在 `itops/common/errors.py`, 调用方按 `code` 分桶。
