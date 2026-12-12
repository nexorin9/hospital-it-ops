#!/usr/bin/env bash
# 02_mllp_port.sh — MLLP 端口被占 / TCP socket 绑定失败
#
# 现象: 通道心跳 (channel/probe) 反复报 "address already in use" 或
#       "ConnectionRefused"; 另一进程占着 MLLP 端口 (默认 2575)
# 定位: netstat / ss / lsof 找端口占用 PID；对照 .env 中 MLLP_LISTEN_PORT
# 修复: 占用方如果是旧 itops 实例 → kill；否则换端口 + 写 .env
# 验证: nc 127.0.0.1 <port> 发 0x0B 帧能 ACK 0x06 / NACK 0x15
#
# pytest 兼容: 默认只 *查询* 端口, 不真实占用也不 kill; 设置 MLLP_FORCE_KILL=1 才动手

set -euo pipefail

ROOT="${ITOPS_ROOT:-$(cd "$(dirname "$0")/../../.." && pwd)}"
PORT="${MLLP_LISTEN_PORT:-2575}"
FORCE_KILL="${MLLP_FORCE_KILL:-0}"

echo "[02_mllp_port] 现象: MLLP 监听端口 ${PORT} 报 'address already in use'"

# ---- 1. 定位 ----
# Windows / Git-Bash 兼容: 优先 ss, 没有就 netstat, 再没有就 lsof
PORT_HOLDER=""
if command -v ss >/dev/null 2>&1; then
  PORT_HOLDER=$(ss -ltnp 2>/dev/null | awk -v p=":${PORT}$" '$4 ~ p {print $0; exit}')
fi
if [[ -z "$PORT_HOLDER" ]] && command -v netstat >/dev/null 2>&1; then
  PORT_HOLDER=$(netstat -ano 2>/dev/null | awk -v p=":${PORT}$" '$2 ~ p {print $0; exit}')
fi
if [[ -z "$PORT_HOLDER" ]] && command -v lsof >/dev/null 2>&1; then
  PORT_HOLDER=$(lsof -nP -iTCP:"${PORT}" -sTCP:LISTEN 2>/dev/null | head -n 2 | tail -n 1)
fi

if [[ -n "$PORT_HOLDER" ]]; then
  echo "[02_mllp_port] 定位: 端口 ${PORT} 被占用 → ${PORT_HOLDER}"
  # 提取 PID (跨平台尽力解析)
  PID=$(echo "$PORT_HOLDER" | grep -oE '[0-9]+' | tail -n 1 || echo "")
  if [[ -n "$PID" && "$FORCE_KILL" == "1" ]]; then
    if command -v taskkill >/dev/null 2>&1; then
      taskkill //PID "$PID" //F || true
    else
      kill -9 "$PID" 2>/dev/null || true
    fi
    echo "[02_mllp_port] 已尝试 kill PID=${PID}"
  else
    echo "[02_mllp_port] DRY-RUN: 将要 kill PID=${PID} (设置 MLLP_FORCE_KILL=1 执行)"
  fi
else
  echo "[02_mllp_port] 定位: 端口 ${PORT} 当前空闲 (无 LISTEN)"
fi

# ---- 2. 修复 (改端口, 默认 dry-run) ----
ENV_FILE="${ROOT}/.env"
if [[ -f "$ENV_FILE" ]]; then
  if grep -qE '^MLLP_LISTEN_PORT=' "$ENV_FILE"; then
    NEW_PORT=$((PORT + 1))
    if [[ "${MLLP_APPLY_PORT_CHANGE:-0}" == "1" ]]; then
      sed -i.bak "s|^MLLP_LISTEN_PORT=.*|MLLP_LISTEN_PORT=${NEW_PORT}|" "$ENV_FILE" || true
      echo "[02_mllp_port] 已把 .env 中 MLLP_LISTEN_PORT 改为 ${NEW_PORT}"
    else
      echo "[02_mllp_port] DRY-RUN: 将要 sed MLLP_LISTEN_PORT=${PORT} → ${NEW_PORT} (设置 MLLP_APPLY_PORT_CHANGE=1 执行)"
    fi
  else
    echo "[02_mllp_port] .env 中 MLLP_LISTEN_PORT 未设置, 跳过"
  fi
fi

# ---- 3. 验证 ----
if command -v nc >/dev/null 2>&1; then
  # MLLP FS 帧: 0x0B ... 0x1C 0x0D
  PAYLOAD=$'\x0bMSH|^~\&|TEST|TEST|RECV|RECV|20261015||ACK||2.5\x1c\r'
  REPLY=$(printf '%s' "$PAYLOAD" | nc -w 2 127.0.0.1 "$PORT" 2>/dev/null | xxd -p 2>/dev/null | head -c 16 || true)
  if [[ -n "$REPLY" ]]; then
    echo "[02_mllp_port] VERIFY-OK: nc 返回字节 ${REPLY:0:16} (06 开头=ACK, 15 开头=NACK)"
  else
    echo "[02_mllp_port] VERIFY-PENDING: nc 无响应 (进程可能未启动或端口被改)"
  fi
else
  echo "[02_mllp_port] VERIFY-SKIP: nc 命令不可用"
fi

echo "[02_mllp_port] done"
exit 0
