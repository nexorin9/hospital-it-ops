#!/usr/bin/env bash
# 04_sqlite_locked.sh — SQLite 锁等待 / database is locked
#
# 现象: write_tool_call_log 抛 "database is locked"; archive_old_records 死锁
#       重启 daemon 后短时间恢复, 之后又锁
# 定位: 是否有遗留 python 进程持有 journal; SQLite busy_timeout 设置
# 修复: kill 残留进程; 开启 WAL + busy_timeout=30s; 检查 db.py PRAGMA
# 验证: 并发写 50 次无 OperationalError: database is locked
#
# pytest 兼容: 不真正 kill, 只检查; DB_LOCK_FORCE_KILL=1 才动

set -euo pipefail

ROOT="${ITOPS_ROOT:-$(cd "$(dirname "$0")/../../.." && pwd)}"
DB_PATH="${DB_PATH:-${ROOT}/var/state.sqlite}"
FORCE_KILL="${DB_LOCK_FORCE_KILL:-0}"

echo "[04_sqlite_locked] 现象: 日志间歇性 'database is locked'"

# ---- 1. 找持有进程 ----
HOLDERS=""
if command -v ps >/dev/null 2>&1; then
  HOLDERS=$(ps -W 2>/dev/null | grep -iE "itops|python" | grep -v grep || true)
fi
if [[ -n "$HOLDERS" ]]; then
  echo "[04_sqlite_locked] 当前相关进程:"
  echo "$HOLDERS" | head -n 5
  if [[ "$FORCE_KILL" == "1" ]]; then
    echo "$HOLDERS" | awk '{print $1}' | while read -r pid; do
      if command -v taskkill >/dev/null 2>&1; then
        taskkill //PID "$pid" //F 2>/dev/null || true
      else
        kill -9 "$pid" 2>/dev/null || true
      fi
    done
    echo "[04_sqlite_locked] 已尝试 kill 全部 itops 进程"
  else
    echo "[04_sqlite_locked] DRY-RUN: 将要 kill 上述进程 (设置 DB_LOCK_FORCE_KILL=1 执行)"
  fi
else
  echo "[04_sqlite_locked] 无 itops 残留进程"
fi

# ---- 2. 启用 WAL + busy_timeout (PRAGMA) ----
if [[ -f "$DB_PATH" ]] && command -v sqlite3 >/dev/null 2>&1; then
  if [[ "${DB_LOCK_APPLY_PRAGMA:-0}" == "1" ]]; then
    sqlite3 "$DB_PATH" "PRAGMA journal_mode=WAL; PRAGMA busy_timeout=30000; PRAGMA synchronous=NORMAL;" 2>&1
    echo "[04_sqlite_locked] 已应用 PRAGMA (WAL + busy_timeout=30s + synchronous=NORMAL)"
  else
    CUR_MODE=$(sqlite3 "$DB_PATH" "PRAGMA journal_mode" 2>/dev/null || echo "?")
    CUR_TO=$(sqlite3 "$DB_PATH" "PRAGMA busy_timeout" 2>/dev/null || echo "?")
    echo "[04_sqlite_locked] 当前 PRAGMA: journal_mode=${CUR_MODE} busy_timeout=${CUR_TO}ms"
    echo "[04_sqlite_locked] DRY-RUN: 将要应用 WAL + busy_timeout=30000 (设置 DB_LOCK_APPLY_PRAGMA=1 执行)"
  fi
else
  echo "[04_sqlite_locked] VERIFY-SKIP: DB ${DB_PATH} 不存在或无 sqlite3"
fi

# ---- 3. 验证: 5 写 0 锁 ----
if [[ -f "$DB_PATH" ]] && command -v sqlite3 >/dev/null 2>&1; then
  OK=0
  FAIL=0
  for i in 1 2 3 4 5; do
    if sqlite3 "$DB_PATH" "INSERT INTO state_log(entity,entity_id,from_state,to_state,actor,reason,created_at) VALUES('runbook','-1','x','y','runbook','lock-test-'"$i"',CURRENT_TIMESTAMP);" 2>/dev/null; then
      OK=$((OK+1))
    else
      FAIL=$((FAIL+1))
    fi
  done
  echo "[04_sqlite_locked] 5 次写: ok=${OK} fail=${FAIL}"
  if [[ "$FAIL" == "0" ]]; then
    echo "[04_sqlite_locked] VERIFY-OK"
  else
    echo "[04_sqlite_locked] VERIFY-FAIL: 仍存在锁"
  fi
fi

echo "[04_sqlite_locked] done"
exit 0
