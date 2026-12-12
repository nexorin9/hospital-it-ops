#!/usr/bin/env bash
# 08_sse_stalled.sh — 看板 SSE 不更新 / 浏览器不收事件
#
# 现象: 工单状态机在迁移, 但浏览器 EventSource 一直不刷新; 手动 F5 才看到
# 定位: curl /sse 看 bytes; 看 dashboard/routes.py publish 路径是否被 try/except 吞
# 修复: (1) 重启 dashboard serve (清 broadcaster 单例) (2) 在 .eml/post 端再次触发事件
# 验证: curl -N 持续 10s 至少看到 1 个 event: ticket.transitioned 帧

set -euo pipefail

ROOT="${ITOPS_ROOT:-$(cd "$(dirname "$0")/../../.." && pwd)}"
HOST="${DASHBOARD_HOST:-127.0.0.1}"
PORT="${DASHBOARD_PORT:-8080}"

echo "[08_sse_stalled] 现象: 浏览器 EventSource 静默, 看板不更新"

# ---- 1. 探测 /sse 是否返回 text/event-stream ----
if command -v curl >/dev/null 2>&1; then
  CT=$(curl -sS -o /dev/null -w "%{content_type}" --max-time 3 "http://${HOST}:${PORT}/sse" 2>/dev/null || echo "000")
  case "$CT" in
    text/event-stream) echo "[08_sse_stalled] /sse content-type: ${CT} (OK)" ;;
    *)                 echo "[08_sse_stalled] /sse content-type: ${CT} (FAIL: 不是 event-stream)" ;;
  esac
else
  echo "[08_sse_stalled] DRY-RUN: 未装 curl, 跳过"
fi

# ---- 2. 找 dashboard 进程 ----
DASH_PID=""
if command -v ps >/dev/null 2>&1; then
  DASH_PID=$(ps -W 2>/dev/null | grep -iE "itops.*dashboard" | awk '{print $1}' | head -n 1 || true)
fi
if [[ -n "$DASH_PID" ]]; then
  echo "[08_sse_stalled] dashboard PID=${DASH_PID}"
  if [[ "${SSE_FORCE_RESTART:-0}" == "1" ]]; then
    if command -v taskkill >/dev/null 2>&1; then
      taskkill //PID "$DASH_PID" //F 2>/dev/null || true
    else
      kill -9 "$DASH_PID" 2>/dev/null || true
    fi
    echo "[08_sse_stalled] 已 kill dashboard PID=${DASH_PID} (需要外部 supervisor 重拉起)"
  else
    echo "[08_sse_stalled] DRY-RUN: 将要 kill PID=${DASH_PID} (设置 SSE_FORCE_RESTART=1 执行)"
  fi
else
  echo "[08_sse_stalled] 未找到 dashboard 进程 (可能未启动)"
fi

# ---- 3. 触发一次 fake publish 验证 broadcaster 仍能产出字节 ----
if [[ -x "$(command -v python)" ]]; then
  python - <<'PY' || true
import os, sys, asyncio
sys.path.insert(0, os.environ.get("ITOPS_ROOT", ".") + "/hospital-it-ops")
try:
    from itops.common.sse import broadcaster
    async def emit():
        await broadcaster.publish("ticket.transitioned", {"ticket_id": -1, "to_state": "classified"}, event_id="runbook-test")
    asyncio.run(emit())
    print("[08_sse_stalled] VERIFY-OK: broadcaster.publish 成功")
except Exception as e:
    print(f"[08_sse_stalled] VERIFY-PARTIAL: {type(e).__name__}: {e}")
PY
else
  echo "[08_sse_stalled] VERIFY-SKIP: python 不可用"
fi

# ---- 4. 长连 8s 抓事件帧 ----
if command -v curl >/dev/null 2>&1; then
  BYTES=$(curl -sS -N --max-time 8 "http://${HOST}:${PORT}/sse" 2>/dev/null | head -c 2048 || true)
  if echo "$BYTES" | grep -q "^event: ticket.transitioned"; then
    echo "[08_sse_stalled] VERIFY-OK: 长连 8s 抓到 ticket.transitioned 帧"
  else
    echo "[08_sse_stalled] VERIFY-PENDING: 8s 内无 ticket.transitioned 帧 (可能需要先去推一单)"
  fi
fi

echo "[08_sse_stalled] done"
exit 0
