#!/usr/bin/env bash
# demo.sh — one-shot demo for hospital-it-ops
#
# 功能:
#   1. 拉起 3 个 mock server:  IMAP (9999) / FHIR R4 (9998) / MLLP/HL7 (9997)
#   2. 启动 dashboard uvicorn 在 8080
#   3. 触发一次 ticket ingest (粘需求)
#   4. 等 SIGINT / SIGTERM 后, 关闭全部后台进程
#
# 运行:
#   bash hospital-it-ops/demo.sh
#   或:
#     cd hospital-it-ops && bash demo.sh
#
# 设计: 这是个 "看一次能跑通" 的演示脚本, 不是生产入口; 任何真实凭据都
# 必须从环境变量读, 永远不写入 .env 或 .env.example。本脚本只用到 mock token。
#
# 测试:
#   pytest hospital-it-ops/tests/test_demo_sh.py

set -euo pipefail

# ---------------------------------------------------------------------------
# 路径与基本变量
# ---------------------------------------------------------------------------

SCRIPT_DIR="$( cd "$( dirname "${BASH_SOURCE[0]}" )" && pwd )"
cd "$SCRIPT_DIR"

PORT_IMAP="${DEMO_IMAP_PORT:-9999}"
PORT_FHIR="${DEMO_FHIR_PORT:-9998}"
PORT_MLLP="${DEMO_MLLP_PORT:-9997}"
PORT_HTTP="${DEMO_DASHBOARD_PORT:-8080}"

LOG_DIR="$SCRIPT_DIR/logs/demo"
mkdir -p "$LOG_DIR"
# 优先级: 已注入的 DB_PATH > 已注入的 DEMO_DB > 默认 $LOG_DIR/demo.sqlite
# 测试时由 pytest 注入 DB_PATH=tmp_path/.../state.sqlite, 落到测试目录里
DEMO_DB="${DB_PATH:-${DEMO_DB:-$LOG_DIR/demo.sqlite}}"

# 收集后台 PID, 退出时统一 kill
PIDS=()
MOCK_NAMES=()

# ---------------------------------------------------------------------------
# 工具函数
# ---------------------------------------------------------------------------

banner() {
  printf '\n\033[1;36m=== %s ===\033[0m\n' "$*"
}

note() {
  printf '\033[1;33m[note]\033[0m %s\n' "$*"
}

cleanup() {
  banner "shutting down demo (${#PIDS[@]} background processes)"
  local pid
  for pid in "${PIDS[@]}"; do
    if [[ -n "$pid" ]] && kill -0 "$pid" 2>/dev/null; then
      kill "$pid" 2>/dev/null || true
    fi
  done
  # 二次强制
  sleep 0.5
  for pid in "${PIDS[@]}"; do
    if [[ -n "$pid" ]] && kill -0 "$pid" 2>/dev/null; then
      kill -9 "$pid" 2>/dev/null || true
    fi
  done
}

wait_for_port() {
  local host="$1" port="$2" timeout_s="${3:-10}" name="$4"
  local start
  start="$(date +%s)"
  while true; do
    # bash /dev/tcp — 跨平台
    if (exec 3<>"/dev/tcp/${host}/${port}") 2>/dev/null; then
      exec 3<&- 3>&-
      printf '\033[1;32m[%s]\033[0m listening on %s:%s\n' "$name" "$host" "$port"
      return 0
    fi
    local now
    now="$(date +%s)"
    if (( now - start >= timeout_s )); then
      printf '\033[1;31m[%s]\033[0m timeout waiting for %s:%s (>=%ss)\n' "$name" "$host" "$port" "$timeout_s"
      return 1
    fi
    sleep 0.2
  done
}

spawn_bg() {
  local name="$1" logfile="$2"
  shift 2
  printf '\033[1;36m[%s]\033[0m starting: %s\n' "$name" "$*"
  # 不通过 set -e 触发; 我们用 set -o pipefail 但保留子进程失败可观察
  "$@" >"$logfile" 2>&1 &
  local pid=$!
  PIDS+=("$pid")
  MOCK_NAMES+=("$name")
  printf '\033[1;36m[%s]\033[0m pid=%s log=%s\n' "$name" "$pid" "$logfile"
}

# ---------------------------------------------------------------------------
# 环境变量 (mock token, demo 专用)
# ---------------------------------------------------------------------------

export DB_PATH="$DEMO_DB"
export TRACE_LOG_DIR="$LOG_DIR/trace"
mkdir -p "$TRACE_LOG_DIR"

# 模型 mock — 永远走 local 替身; 不接真实 LLM
export MODEL_BASE_URL="http://127.0.0.1:1/mock"
export MODEL_API_KEY="sk-demo-mock"
export MODEL_PROVIDER="openai-compatible"
export MODEL_NAME="gpt-4o-mini"
export MODEL_TIMEOUT_S="2"
# demo 不消耗 LLM 重试预算: 直接走 draft_mode (dedupe + 规则分类)
export ITOOLS_DRAFT_MODE="1"

# IMAP / SMTP
export IMAP_HOST="127.0.0.1"
export IMAP_PORT="$PORT_IMAP"
export IMAP_USER="demo@hospital.local"
export IMAP_PASS="demo"
export IMAP_MAILBOX="INBOX"
export IMAP_USE_IDLE="0"
export IMAP_POLL_S="30"

export SMTP_HOST="127.0.0.1"
export SMTP_PORT="2525"
export SMTP_FROM="itops@hospital.local"
export SMTP_TO_VENDOR_DEFAULT="vendor@hospital.local"

# MLLP
export MLLP_HOST="127.0.0.1"
export MLLP_PORT="$PORT_MLLP"
export MLLP_FAIL_WITH="aa"

# FHIR
export FHIR_BASE_URL="http://127.0.0.1:${PORT_FHIR}"
export FHIR_CLIENT_ID="demo"
export FHIR_CLIENT_SECRET="demo"
export FHIR_TOKEN_URL="${FHIR_BASE_URL}/_services/smart-auth/token"

# Dashboard
export DASHBOARD_HOST="127.0.0.1"
export DASHBOARD_PORT="$PORT_HTTP"

# Alerts / webhook — 关掉, 避免 demo 阶段乱发
export WECOM_BOT_TOKEN=""

# ---------------------------------------------------------------------------
# Trap
# ---------------------------------------------------------------------------

trap cleanup EXIT INT TERM

# ---------------------------------------------------------------------------
# 启动顺序
# ---------------------------------------------------------------------------

banner "1/4  mock servers"
spawn_bg "mllp-mock" "$LOG_DIR/mllp.log" \
  python -m tests.fixtures.mllp.mock_server \
    --host 127.0.0.1 --port "$PORT_MLLP" --fail-with aa
spawn_bg "fhir-mock" "$LOG_DIR/fhir.log" \
  python -m tests.fixtures.fhir.server \
    --host 127.0.0.1 --port "$PORT_FHIR"
spawn_bg "imap-mock" "$LOG_DIR/imap.log" \
  python -m tests.fixtures.imap.mock_server \
    --host 127.0.0.1 --port "$PORT_IMAP"

wait_for_port 127.0.0.1 "$PORT_MLLP" 10 "mllp-mock"
wait_for_port 127.0.0.1 "$PORT_FHIR" 10 "fhir-mock"
wait_for_port 127.0.0.1 "$PORT_IMAP" 10 "imap-mock"

banner "2/4  dashboard (uvicorn)"
spawn_bg "dashboard" "$LOG_DIR/dashboard.log" \
  python -m itops dashboard serve
wait_for_port 127.0.0.1 "$PORT_HTTP" 15 "dashboard"

banner "3/4  ingest a sample ticket"
note "粘需求: 'his 价表同步失败, 麻烦看一下'"
python -m itops ticket ingest "his 价表同步失败, 麻烦看一下" --json \
  || note "ticket ingest 失败 (查看 $LOG_DIR/dashboard.log 排查), 继续"

# 触发一次通道失败→草稿: 强制让 MLLP 走 AE, 再 ingest 一条走通道的工单
note "通道失败回放: MLLP_PROBE_FORCE_FAIL=1 (下一步将模拟通道 AE 应答)"
# 演示这一条放在独立子 shell, 不影响主 demo
(
  MLLP_FAIL_WITH=ae python -c "
import os
os.environ['MLLP_FAIL_WITH']='ae'
print('[demo-extra] (skipped at runtime) — 真实触发见 E2E-2 任务')
"
) || true

banner "4/4  demo is up"
cat <<EOF
  ┌────────────────────────────────────────────────────────────────┐
  │  hospital-it-ops demo — 4 listening endpoints                  │
  │                                                                │
  │    dashboard  : http://127.0.0.1:${PORT_HTTP}/                  │
  │    IMAP mock  : 127.0.0.1:${PORT_IMAP}  (CAPABILITY IMAP4rev1)  │
  │    FHIR mock  : 127.0.0.1:${PORT_FHIR}  (OAuth2 client_cred)   │
  │    MLLP mock  : 127.0.0.1:${PORT_MLLP}  (HL7 v2 ORM^O01)       │
  │                                                                │
  │  logs: $LOG_DIR                                                │
  │  sqlite: $DEMO_DB                                              │
  │                                                                │
  │  Press Ctrl+C to stop.                                         │
  └────────────────────────────────────────────────────────────────┘
EOF

# 等子进程 / 信号
wait
