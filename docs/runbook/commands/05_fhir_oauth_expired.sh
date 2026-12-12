#!/usr/bin/env bash
# 05_fhir_oauth_expired.sh — FHIR OAuth access_token 过期 / 401
#
# 现象: channel.fhir.client 调 _search / Patient / Observation 返回 401
#       logs 出现 fhir.auth.refreshed=false 连续多条
# 定位: 用 FHIR_TOKEN_URL + client_credentials 拿一次新 token, 看 expires_in
# 修复: 强制清 fhir_token_cache; 必要时把 FHIR_ACCESS_TOKEN 置占位
# 验证: fhir 探测任务 (probe.py) 最近 60s status=ok

set -euo pipefail

ROOT="${ITOPS_ROOT:-$(cd "$(dirname "$0")/../../.." && pwd)}"
TOKEN_URL="${FHIR_TOKEN_URL:-${FHIR_BASE_URL:-}/oauth2/token}"
CLIENT_ID="${FHIR_CLIENT_ID:-}"
CLIENT_SECRET="${FHIR_CLIENT_SECRET:-}"

echo "[05_fhir_oauth_expired] 现象: FHIR 客户端持续 401"

# ---- 1. 主动刷新一次 token (仅在有凭据时) ----
if [[ -n "$CLIENT_ID" && -n "$CLIENT_SECRET" && "${FHIR_FORCE_REFRESH:-0}" == "1" ]]; then
  RESP=$(curl -sS -X POST -u "${CLIENT_ID}:${CLIENT_SECRET}" \
    -d "grant_type=client_credentials&scope=launch/patient user/*.read" \
    "$TOKEN_URL" 2>&1) || RESP='{"error":"curl-failed"}'
  echo "[05_fhir_oauth_expired] token endpoint 响应: ${RESP:0:200}"
  EXP=$(echo "$RESP" | python -c "import json,sys; print(json.load(sys.stdin).get('expires_in','?'))" 2>/dev/null || echo "?")
  echo "[05_fhir_oauth_expired] 新 token 有效期: ${EXP}s"
else
  echo "[05_fhir_oauth_expired] DRY-RUN: 凭据未配置或 FHIR_FORCE_REFRESH!=1, 跳过真实刷新"
fi

# ---- 2. 清 fhir 进程内 token 缓存 ----
CACHE_FILE="${ROOT}/var/cache/fhir_token.json"
if [[ -f "$CACHE_FILE" ]]; then
  if [[ "${FHIR_FORCE_CLEAR_CACHE:-0}" == "1" ]]; then
    rm -f "$CACHE_FILE"
    echo "[05_fhir_oauth_expired] 已删除 ${CACHE_FILE}"
  else
    AGE=$(($(date +%s) - $(stat -c %Y "$CACHE_FILE" 2>/dev/null || stat -f %m "$CACHE_FILE" 2>/dev/null || echo 0)))
    echo "[05_fhir_oauth_expired] 缓存存在, age=${AGE}s (设置 FHIR_FORCE_CLEAR_CACHE=1 删除)"
  fi
else
  echo "[05_fhir_oauth_expired] 无 fhir 缓存文件 (进程未启动或已清空)"
fi

# ---- 3. .env FHIR_ACCESS_TOKEN 占位 ----
ENV_FILE="${ROOT}/.env"
if [[ -f "$ENV_FILE" ]]; then
  if grep -qE '^FHIR_ACCESS_TOKEN=' "$ENV_FILE" && [[ "${FHIR_FORCE_ROTATE:-0}" == "1" ]]; then
    sed -i.bak 's|^FHIR_ACCESS_TOKEN=.*|FHIR_ACCESS_TOKEN=__PENDING_OAUTH_REFRESH__|' "$ENV_FILE" || true
    echo "[05_fhir_oauth_expired] 已把 .env 中 FHIR_ACCESS_TOKEN 置为 __PENDING_OAUTH_REFRESH__"
  else
    echo "[05_fhir_oauth_expired] .env 中无 FHIR_ACCESS_TOKEN, 或 FHIR_FORCE_ROTATE!=1"
  fi
fi

# ---- 4. 验证: probe 状态 ----
LOG_DIR="${ITOPS_LOG_DIR:-${ROOT}/logs}"
PROBE_LOG="${LOG_DIR}/channel_$(date -u +%Y%m%d).jsonl"
if [[ -f "$PROBE_LOG" ]]; then
  if grep -q '"channel.fhir.probe"\|"channel.probe"' "$PROBE_LOG"; then
    RECENT_OK=$(grep '"channel.fhir.probe"\|"channel.probe"' "$PROBE_LOG" | tail -n 5 | grep -c '"status":"ok"' || echo 0)
    echo "[05_fhir_oauth_expired] probe 最近 5 条 ok=${RECENT_OK}"
  else
    echo "[05_fhir_oauth_expired] VERIFY-PENDING: log 中尚无 probe 记录"
  fi
else
  echo "[05_fhir_oauth_expired] VERIFY-SKIP: ${PROBE_LOG} 不存在"
fi

echo "[05_fhir_oauth_expired] done"
exit 0
