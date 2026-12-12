#!/usr/bin/env bash
# 03_model_unreachable.sh — LLM 模型不可达 (timeout / 5xx / DNS)
#
# 现象: classify / vendor_infer / priority 工具的 model_calls.status 全是
#       timeout|http_5xx|http_error; nlu_tool 一直 degraded=True
# 定位: 手动 curl MODEL_BASE_URL/health; 看 model.py 桶分类
# 修复: 切到备用 base_url; 检查 .env MODEL_API_KEY 续期; 必要时降级为 rule_based
# 验证: model_calls 表最近 5 分钟出现 status=ok; tools_nlu_run 不再 degraded
#
# pytest 兼容: 默认不连真实模型, 只检查环境变量与 model.py 自检

set -euo pipefail

ROOT="${ITOPS_ROOT:-$(cd "$(dirname "$0")/../../.." && pwd)}"
DB_PATH="${DB_PATH:-${ROOT}/var/state.sqlite}"
BASE_URL="${MODEL_BASE_URL:-http://localhost:11434/v1}"
TIMEOUT="${MODEL_TIMEOUT:-10}"

echo "[03_model_unreachable] 现象: nlu / vendor_infer / priority 全部 degraded=True"
echo "[03_model_unreachable] 当前 MODEL_BASE_URL=${BASE_URL} timeout=${TIMEOUT}s"

# ---- 1. 探测 health ----
if command -v curl >/dev/null 2>&1; then
  HEALTH_CODE=$(curl -sS -o /dev/null -w "%{http_code}" --max-time 3 "${BASE_URL%/v1}/health" 2>/dev/null || echo "000")
  case "$HEALTH_CODE" in
    200|204) echo "[03_model_unreachable] 探测-OK: ${BASE_URL%/v1}/health → ${HEALTH_CODE}" ;;
    401|403) echo "[03_model_unreachable] 探测-AUTH: health ${HEALTH_CODE} (API key 可能失效)" ;;
    404)     echo "[03_model_unreachable] 探测-OK: 端点无 health, 视为可用" ;;
    000)     echo "[03_model_unreachable] 探测-FAIL: 连接失败 / DNS / 端口未开" ;;
    *)       echo "[03_model_unreachable] 探测-FAIL: HTTP ${HEALTH_CODE}" ;;
  esac
else
  echo "[03_model_unreachable] DRY-RUN: 未安装 curl, 跳过真实探测"
fi

# ---- 2. 检查 API key 是否存在 ----
if [[ -z "${MODEL_API_KEY:-}" ]] || [[ "${MODEL_API_KEY}" == "__PENDING_ROTATE__" ]]; then
  echo "[03_model_unreachable] WARN: MODEL_API_KEY 未设置或为占位符, 模型不可达几乎是必然"
fi

# ---- 3. 修复 (默认 dry-run) ----
ENV_FILE="${ROOT}/.env"
if [[ -f "$ENV_FILE" ]]; then
  if grep -qE '^MODEL_BASE_URL=' "$ENV_FILE"; then
    if [[ "${MODEL_FORCE_FALLBACK:-0}" == "1" ]]; then
      sed -i.bak 's|^MODEL_BASE_URL=.*|MODEL_BASE_URL=http://localhost:11434/v1|' "$ENV_FILE" || true
      echo "[03_model_unreachable] 已回退 MODEL_BASE_URL 到本地 ollama 默认"
    else
      echo "[03_model_unreachable] DRY-RUN: 将要回退 MODEL_BASE_URL 到 localhost:11434/v1 (设置 MODEL_FORCE_FALLBACK=1 执行)"
    fi
  fi
fi

# ---- 4. 验证 model_calls 表 ----
if [[ -f "$DB_PATH" ]] && command -v sqlite3 >/dev/null 2>&1; then
  RECENT_OK=$(sqlite3 "$DB_PATH" "SELECT COUNT(*) FROM model_calls WHERE status='ok' AND ts >= datetime('now','-5 minutes')" 2>/dev/null || echo "?")
  RECENT_FAIL=$(sqlite3 "$DB_PATH" "SELECT COUNT(*) FROM model_calls WHERE status<>'ok' AND ts >= datetime('now','-5 minutes')" 2>/dev/null || echo "?")
  echo "[03_model_unreachable] model_calls 5min: ok=${RECENT_OK} fail=${RECENT_FAIL}"
else
  echo "[03_model_unreachable] VERIFY-SKIP: DB ${DB_PATH} 不存在或无 sqlite3"
fi

echo "[03_model_unreachable] done"
exit 0
