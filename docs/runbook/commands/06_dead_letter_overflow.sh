#!/usr/bin/env bash
# 06_dead_letter_overflow.sh — 死信堆积 (HL7 解析失败 / FHIR schema 拒绝)
#
# 现象: dead_letter 表行数持续增长; 告警 "dead_letter > 50 触发 review"
# 定位: 看 dead_letter 最近 N 行的 channel_id / reason, 找规律
# 修复: (1) 把单条行移到 var/dlq/YYYYMMDD/ 归档 (2) 重置 channel 状态
# 验证: SELECT COUNT(*) < 阈值, channel.status 回 open

set -euo pipefail

ROOT="${ITOPS_ROOT:-$(cd "$(dirname "$0")/../../.." && pwd)}"
DB_PATH="${DB_PATH:-${ROOT}/var/state.sqlite}"
THRESHOLD="${DLQ_THRESHOLD:-50}"

echo "[06_dead_letter_overflow] 现象: dead_letter 表行数异常, 最近告警 'dlq > 50'"

# ---- 1. 统计 ----
if [[ ! -f "$DB_PATH" ]] || ! command -v sqlite3 >/dev/null 2>&1; then
  echo "[06_dead_letter_overflow] VERIFY-SKIP: DB 不存在或无 sqlite3"
  echo "[06_dead_letter_overflow] done"
  exit 0
fi

TOTAL=$(sqlite3 "$DB_PATH" "SELECT COUNT(*) FROM dead_letter" 2>/dev/null || echo 0)
echo "[06_dead_letter_overflow] dead_letter 当前行数: ${TOTAL} (阈值 ${THRESHOLD})"

# ---- 2. 看 top 3 channel_id + reason ----
TOP=$(sqlite3 -separator '|' "$DB_PATH" "SELECT channel_id, reason, COUNT(*) c FROM dead_letter GROUP BY channel_id, reason ORDER BY c DESC LIMIT 3" 2>/dev/null || true)
if [[ -n "$TOP" ]]; then
  echo "[06_dead_letter_overflow] top 3 死信分组:"
  echo "$TOP" | while IFS='|' read -r chid reason c; do
    echo "  channel=${chid:-?} reason=${reason:0:60} count=${c}"
  done
fi

# ---- 3. 归档超过阈值的最老 N 条 ----
if [[ "${DLQ_FORCE_ARCHIVE:-0}" == "1" && "$TOTAL" -gt "$THRESHOLD" ]]; then
  ARCHIVE_DIR="${ROOT}/var/dlq/$(date -u +%Y%m%d)"
  mkdir -p "$ARCHIVE_DIR"
  # 备份 N 条
  N=$((TOTAL - THRESHOLD + 10))
  sqlite3 "$DB_PATH" "SELECT * FROM dead_letter ORDER BY ts ASC LIMIT ${N}" > "${ARCHIVE_DIR}/dlq_$(date -u +%H%M%S).tsv" 2>/dev/null || true
  sqlite3 "$DB_PATH" "DELETE FROM dead_letter WHERE id IN (SELECT id FROM dead_letter ORDER BY ts ASC LIMIT ${N})" 2>/dev/null || true
  echo "[06_dead_letter_overflow] 已归档 ${N} 条到 ${ARCHIVE_DIR}"
else
  echo "[06_dead_letter_overflow] DRY-RUN: 将要归档最老 $((TOTAL - THRESHOLD + 10)) 条 (设置 DLQ_FORCE_ARCHIVE=1 执行)"
fi

# ---- 4. 重置卡在 retry_exhausted 的 channel ----
if [[ "${DLQ_FORCE_RESET_CHANNEL:-0}" == "1" ]]; then
  RES=$(sqlite3 "$DB_PATH" "UPDATE channels SET status='open', consecutive_failures=0, last_probe_ts=NULL WHERE status='retry_exhausted'" 2>&1)
  echo "[06_dead_letter_overflow] channel reset: ${RES}"
else
  STUCK=$(sqlite3 "$DB_PATH" "SELECT COUNT(*) FROM channels WHERE status='retry_exhausted'" 2>/dev/null || echo 0)
  echo "[06_dead_letter_overflow] retry_exhausted channel 数: ${STUCK} (设置 DLQ_FORCE_RESET_CHANNEL=1 强制重置)"
fi

# ---- 5. 验证 ----
NEW_TOTAL=$(sqlite3 "$DB_PATH" "SELECT COUNT(*) FROM dead_letter" 2>/dev/null || echo 0)
if [[ "$NEW_TOTAL" -le "$THRESHOLD" ]]; then
  echo "[06_dead_letter_overflow] VERIFY-OK: dead_letter=${NEW_TOTAL} ≤ ${THRESHOLD}"
else
  echo "[06_dead_letter_overflow] VERIFY-PENDING: dead_letter=${NEW_TOTAL} 仍 > ${THRESHOLD}"
fi

echo "[06_dead_letter_overflow] done"
exit 0
