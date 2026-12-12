# API 速查

> 适用对象: **信息科运维 / 第三方系统对接方**。本表汇总看板后端所有 HTTP 端点。
>
> **基础地址**: 默认 `http://127.0.0.1:8080`(由 `.env` 中 `DASHBOARD_HOST` /
> `DASHBOARD_PORT` 控制)。
>
> **认证约定**:
> - 大多数端点为**内网直连**——按院内网络隔离(信息科 VLAN)使用,**不**对外暴露。
> - `/intake` 与 `/webhook/wecom` 走显式鉴权(Bearer / 平台签名)。
> - `/healthz` 与 `/_schema` 类为**无鉴权探测端点**,供 LB / 探针使用。
>
> **状态码约定**:
> - `200` / `201` 正常;`400` 参数错误;`401` 鉴权失败;`404` 资源不存在;
>   `409` 状态非法;`500` 服务异常;`502` 上游失败;`503` 服务尚未就绪。
> - 错误响应 body 形如 `{"detail": "..."}` 或
>   `{"error": "illegal_transition", "from": "...", "to": "...", "allowed": [...]}`。

---

## 1. 健康探测 (Common)

### `GET /healthz`

| 项 | 值 |
|----|----|
| 用途 | LB / K8s 探针;SQLite 文件可写即视为存活 |
| 鉴权 | 无 |
| 请求 | — |
| 响应 200 | `{"status": "ok"}` |
| 错误码 | 500 (DB 不可写) |
| 示例 | `curl -sS http://127.0.0.1:8080/healthz` |

> 备注: 即使模型网关未配置也返回 200;模型可用性另由 `app.state.model.describe()` 在
> lifespan 阶段探测,失败仅打 WARNING 日志,**不会**让探针红。

---

## 2. P1 工单看板 (Dashboard)

### `GET /`

| 项 | 值 |
|----|----|
| 用途 | 渲染三泳道看板首页(Jinja2 + HTMX) |
| 鉴权 | 内网直连 |
| Query 参数 | `vendor` / `module` / `priority`(CSV) / `status`(CSV) / `date_from` / `date_to` |
| 响应 200 | HTML 页面(完整三泳道 + P2 通道 5 态) |
| 错误码 | — |

### `GET /sse`

| 项 | 值 |
|----|----|
| 用途 | Server-Sent Events 实时推送(`ticket.upserted` / `ticket.transitioned` / `incident.sent`) |
| 鉴权 | 内网直连(浏览器同源) |
| Query 参数 | `keepalive`(秒,默认 15,0.05–60) |
| 响应 200 | `text/event-stream`;每 15s 一次 `: keepalive` 注释帧 |
| 错误码 | 503(广播器未就绪时仅推 keepalive) |

### `GET /api/tickets`

| 项 | 值 |
|----|----|
| 用途 | 三泳道分组 JSON(供外部脚本 / 自动化测试) |
| 鉴权 | 内网直连 |
| 响应 200 | `{"待分派":[...], "进行中":[...], "待复核":[...]}` |
| 错误码 | — |

### `GET /api/tickets/{ticket_id}`

| 项 | 值 |
|----|----|
| 用途 | 单 ticket 详情(raw_text + tool_calls + state_log 时间线) |
| 鉴权 | 内网直连 |
| 路径参数 | `ticket_id: int` |
| 响应 200 | `{"id":..., "tool_calls":[...], "state_log":[...], ...}` |
| 错误码 | 404(`ticket#<id> not found`) |

### `POST /api/tickets/{ticket_id}/transition`

| 项 | 值 |
|----|----|
| 用途 | 状态机推进(intake→classified→dispatched→acknowledged→resolved→archived) |
| 鉴权 | 内网直连 |
| 请求体 | `{"to_state": "dispatched", "actor": "operator-dashboard", "reason": "..."}` |
| 响应 200 | `{"ok": true, "ticket": {...最新行...}}` |
| 错误码 | 404(无此 ticket) / 409(`illegal_transition`,回显 `from/to/allowed`) / 400(应用层异常) |
| 副作用 | 成功时通过 `/sse` 广播 `ticket.transitioned` 事件 |

### `GET /api/lane_summary`

| 项 | 值 |
|----|----|
| 用途 | 轻量三泳道计数(顶部徽章) |
| 鉴权 | 内网直连 |
| 响应 200 | `{"lanes":{"待分派":n, "进行中":n, "待复核":n}, "total_active":..., "ts":"..."}` |
| 错误码 | — |

### `GET /api/aggregate/by_module`

| 项 | 值 |
|----|----|
| 用途 | 按 module 分组聚合(信息科主任巡检 "哪个模块堆得多") |
| 鉴权 | 内网直连 |
| Query 参数 | 与首页相同(`vendor` / `module` / `priority` / `status` / `date_*`) |
| 响应 200 | `{"modules":[{"module":"his-vendor-a", "count":5}, ...], "total":N, "filters":..., "ts":"..."}` |
| 错误码 | — |

---

## 3. P2 通道看板 (Channel)

### `GET /api/channel_summary`

| 项 | 值 |
|----|----|
| 用途 | P2 通道 5 态(healthy / degraded / failed / resuming / recovered)聚合 |
| 鉴权 | 内网直连 |
| 响应 200 | `{"lanes":{"healthy":n, "degraded":n, ...}, "total":N, "labels":{...}, "ts":"..."}` |
| 错误码 | — |

### `GET /api/incidents/{channel_id}/draft`

| 项 | 值 |
|----|----|
| 用途 | 为单条通道生成 `IncidentDraft` 并落 `.eml` 草稿(**不**触达网络) |
| 鉴权 | 内网直连 |
| 路径参数 | `channel_id: str` |
| 响应 200 | `{"channel_id":"pacs-his", "current_state":"failed", "subject":"...", "body":"...", "draft_path":"var/draft/incident_..._...eml", "draft_size":N, "ts":"..."}` |
| 错误码 | 404(无此 channel) / 500(mailer 内部异常) |

### `POST /api/incidents/{channel_id}/confirm`

| 项 | 值 |
|----|----|
| 用途 | 人工确认门控:复用 `.eml` 草稿正文,SMTP 发送 |
| 鉴权 | 内网直连(**双因素**:必须已经看过 `/draft` 渲染) |
| 请求体 | `{"draft_path":"var/draft/incident_..._...eml", "actor":"operator-dashboard"}` |
| 响应 200 | `{"ok":true, "status":"sent", "channel":..., "recipient":"...", "path":"...", "sent_at":"..."}` |
| 错误码 | 404(无此 channel) / 409(`ChannelMailerConfigError` — 凭据缺失) / 502(SMTP 上游失败) / 500 |
| 副作用 | 成功时通过 `/sse` 广播 `incident.sent`;**草稿文件标记 `X-Draft: false`** |
| 安全约束 | `draft=true` 时 confirm 按钮 enabled;`draft=false`(已发)时 disabled |

### `GET /api/incidents/{channel_id}/detail`

| 项 | 值 |
|----|----|
| 用途 | 抽屉用:通道元信息 + state_log 时间线 + 最近草稿路径(只读) |
| 鉴权 | 内网直连 |
| 路径参数 | `channel_id: str` |
| 响应 200 | `{"channel":{...}, "timeline":[...], "draft_path":"..."}` |
| 错误码 | 404 |

### `GET /draft-preview`

| 项 | 值 |
|----|----|
| 用途 | 沙箱预览 `var/draft/incident_*.eml` 邮件(头 + 正文),父页面读 `X-Draft` 决定按钮状态 |
| 鉴权 | 内网直连 |
| Query 参数 | `path: str`(必须以 `.eml` 结尾,且必须落在 `CHANNEL_DRAFT_DIR` 内) |
| 响应 200 | HTML(沙箱样式,内含 `<div id='x-draft' data-value='true|false' ...>`) |
| 错误码 | 400(`path` 逃逸 `CHANNEL_DRAFT_DIR` 或后缀非 `.eml`) / 404 / 500(EML 解析失败) |
| 安全约束 | HTML 邮件会被剥标签防 XSS;绝对路径校验 `is_relative_to` 防 `?path=../../etc/passwd` |

---

## 4. P1 入站 (Intake)

### `POST /intake`

| 项 | 值 |
|----|----|
| 用途 | 第三方系统 / 内部脚本通过 JSON 提交工单 |
| 鉴权 | **Bearer Token** — `Authorization: Bearer <HTTP_INGEST_TOKEN>` |
| 请求头 | `Content-Type: application/json`;`X-Request-ID`(推荐,幂等键) |
| 请求体 | `{"raw_text":"...", "subject":"...", "request_id":"...", "contact":"...", "source_tag":"...", "attachments_meta":[{"name":"..."}]}` |
| 响应 201 | `{"ticket_id":N, "intake_uuid":"...", "status":"intake", "source":"http", "message_id":"...", "duplicate":bool, "received_at":"..."}` |
| 错误码 | 401(token 缺失/错误) / 503(`HTTP_INGEST_TOKEN` 服务端未配置) / 422(Pydantic 校验失败) |
| 幂等性 | 相同 `(source="http", message_id)` 二次 POST → 200 + `duplicate=true`,不创建新行 |

### `GET /intake/_schema`

| 项 | 值 |
|----|----|
| 用途 | 一次性返回 `POST /intake` 的请求体形状 + 鉴权约定(便于客户端首次对接) |
| 鉴权 | 无 |
| 响应 200 | `{"method":"POST", "path":"/intake", "content_type":"application/json", "auth":"...", "fields":{...}}` |

---

## 5. 入站 Webhook (企业微信 / 飞书 / 钉钉)

### `POST /webhook/wecom`

| 项 | 值 |
|----|----|
| 用途 | IM 平台回调入站(企业微信 / 飞书 / 钉钉) |
| 鉴权 | **HMAC 签名** — `X-Wecom-Timestamp` / `X-Wecom-Nonce` / `X-Wecom-Signature`,服务端用 `WECOM_BOT_TOKEN` 校验 |
| 请求体 | `{"msg_id":"...", "content":"...", "sender_id":"...", "sender_name":"...", "chat_id":"...", "create_time":N, "challenge":"..." (URL 校验握手)}` |
| 响应 201 | `{"ticket_id":N, "intake_uuid":"...", "status":"intake", "source":"webhook", "message_id":"...", "duplicate":bool, "received_at":"..."}` |
| 错误码 | 400(JSON 解析失败 / 必填字段缺失) / 401(签名错) |
| 握手 | URL 校验一次:`{"challenge":"..."}` 单字段 → 原样 echo;**不**入库 |

### `GET /webhook/_schema`

| 项 | 值 |
|----|----|
| 用途 | 返回 `POST /webhook/wecom` 的请求 / 响应契约 + 签名算法 |
| 鉴权 | 无 |
| 响应 200 | `{"method":"POST", "path":"/webhook/wecom", "auth":"HMAC-SHA256", "headers":[...], "body":{...}}` |

---

## 6. 调用示例

```bash
# 1. 健康探测
curl -sS http://127.0.0.1:8080/healthz
# {"status":"ok"}

# 2. 三泳道聚合
curl -sS http://127.0.0.1:8080/api/lane_summary
# {"lanes":{"待分派":3, "进行中":5, "待复核":1}, "total_active":9, "ts":"..."}

# 3. HTTP 入站(需 .env 中 HTTP_INGEST_TOKEN)
curl -sS -X POST http://127.0.0.1:8080/intake \
  -H "Authorization: Bearer ${HTTP_INGEST_TOKEN}" \
  -H "Content-Type: application/json" \
  -H "X-Request-ID: <EXAMPLE_UUID>" \
  -d '{"raw_text":"<EXAMPLE_RAW_TEXT>","subject":"<EXAMPLE_SUBJECT>"}'
# {"ticket_id":42, "duplicate":false, "status":"intake", ...}

# 4. 推进状态
curl -sS -X POST http://127.0.0.1:8080/api/tickets/42/transition \
  -H "Content-Type: application/json" \
  -d '{"to_state":"dispatched","actor":"<EXAMPLE_USER>","reason":"已分派给 HIS 工程师"}'

# 5. 通道故障 → 生成草稿
curl -sS http://127.0.0.1:8080/api/incidents/pacs-his/draft
# {"channel_id":"pacs-his", "draft_path":"var/draft/incident_pacs-his_...eml", ...}

# 6. 通道故障 → 人工确认 + 发送
curl -sS -X POST http://127.0.0.1:8080/api/incidents/pacs-his/confirm \
  -H "Content-Type: application/json" \
  -d '{"draft_path":"var/draft/incident_pacs-his_...eml","actor":"<EXAMPLE_USER>"}'
# {"ok":true, "status":"sent", "recipient":"<EXAMPLE_RECIPIENT>", ...}
```

> **脱敏约定**: 示例中的 `ticket_id`、UUID、`raw_text`、邮箱、用户名一律用
> `<EXAMPLE_*>` 占位,绝不写真实值。
