#!/usr/bin/env bash
# 01_imap_credential.sh — IMAP 凭据失效 / OAuth 续期失败
#
# 现象: 工单池长时间无新邮件入站，serve-intake 守护进程连续 IDLE 失败，
#       logs/intake_YYYYMMDD.jsonl 出现 E001 凭据缺失或 E005 IMAP_AUTH_FAILED
# 定位: 用 IMAP_PING 一次"无副作用"握手脚本测试凭据是否有效
# 修复: 重新签发应用专用密码 (网易企业邮 / 腾讯企业邮) 或刷新 OAuth refresh_token
# 验证: IMAP_PING 退出码 0、log 最近 60s 内出现 "intake.idle_resumed"
#
# 本脚本被设计成可在 *无真实凭据* 环境下被 pytest 触发并退出 0：
# - 真正"探测"用 IMAP_PROBE_REAL=1 开关；默认 IMAP_PROBE_REAL=0 走 noop 模式
# - 所有可能改变业务状态的修复动作 (重置 imap_state.last_uid、改 .env) 在
#   IMAP_FORCE_FIX=1 时才执行；默认只 dry-run 并打印建议

set -euo pipefail

ROOT="${ITOPS_ROOT:-$(cd "$(dirname "$0")/../../.." && pwd)}"
LOG_DIR="${ITOPS_LOG_DIR:-${ROOT}/logs}"
mkdir -p "$LOG_DIR"

PROBE_REAL="${IMAP_PROBE_REAL:-0}"
FORCE_FIX="${IMAP_FORCE_FIX:-0}"

# ---- 1. 打印症状摘要 ----
echo "[01_imap_credential] 现象: 工单池静默, 最近入站 > 30 分钟"
echo "[01_imap_credential] 目标: 验证 IMAP 凭据并按需续期"

# ---- 2. 探测 ----
if [[ "$PROBE_REAL" == "1" ]]; then
  # 真实探测：依赖环境变量 IMAP_HOST / IMAP_USER / IMAP_PASS
  : "${IMAP_HOST:?IMAP_HOST 未配置 (可设置 IMAP_PROBE_REAL=0 走 dry-run)}"
  : "${IMAP_USER:?IMAP_USER 未配置}"
  python - <<'PY'
import imaplib, os, sys
host = os.environ["IMAP_HOST"]
user = os.environ["IMAP_USER"]
pwd  = os.environ.get("IMAP_PASS", "")
use_ssl = os.environ.get("IMAP_USE_SSL", "1") == "1"
try:
    M = imaplib.IMAP4_SSL(host) if use_ssl else imaplib.IMAP4(host)
    M.login(user, pwd)
    typ, _ = M.select(os.environ.get("IMAP_MAILBOX", "INBOX"))
    print(f"imap_probe ok: host={host} selected={typ.decode()}")
    M.logout()
except Exception as exc:
    print(f"imap_probe fail: {type(exc).__name__}: {exc}", file=sys.stderr)
    sys.exit(2)
PY
else
  echo "[01_imap_credential] DRY-RUN: 设置 IMAP_PROBE_REAL=1 + IMAP_HOST/USER/PASS 触发真实握手"
  echo "[01_imap_credential] 典型失败码: E001 凭据缺失 / E005 IMAP_AUTH_FAILED"
fi

# ---- 3. 修复 (默认 dry-run) ----
ENV_FILE="${ROOT}/.env"
if [[ -f "$ENV_FILE" ]]; then
  if grep -qE '^IMAP_PASS=' "$ENV_FILE"; then
    if [[ "$FORCE_FIX" == "1" ]]; then
      ts=$(date -u +%Y-%m-%dT%H:%M:%SZ)
      # 备份 + 改写为占位 (人工到 OAUTH 控制台续期后再填回)
      cp "$ENV_FILE" "${ENV_FILE}.bak.${ts}"
      sed -i.bak 's|^IMAP_PASS=.*|IMAP_PASS=__PENDING_ROTATE__|' "$ENV_FILE" || true
      echo "[01_imap_credential] 已备份 .env 为 ${ENV_FILE}.bak.${ts} 并把 IMAP_PASS 置为 __PENDING_ROTATE__"
    else
      echo "[01_imap_credential] DRY-RUN: 将要备份 .env 并把 IMAP_PASS 置为 __PENDING_ROTATE__ (设置 IMAP_FORCE_FIX=1 执行)"
    fi
  else
    echo "[01_imap_credential] .env 中未找到 IMAP_PASS=, 无需修改"
  fi
else
  echo "[01_imap_credential] .env 不存在, 跳过修复步骤"
fi

# ---- 4. 验证 ----
VERIFY_LOG="${LOG_DIR}/intake_$(date -u +%Y%m%d).jsonl"
if [[ -f "$VERIFY_LOG" ]]; then
  if grep -q '"intake.idle_resumed"' "$VERIFY_LOG"; then
    echo "[01_imap_credential] VERIFY-OK: log 出现 intake.idle_resumed"
  else
    echo "[01_imap_credential] VERIFY-PENDING: 未在 $VERIFY_LOG 看到 intake.idle_resumed (等待 serve-intake 重连)"
  fi
else
  echo "[01_imap_credential] VERIFY-SKIP: 日志文件 $VERIFY_LOG 不存在 (进程可能未启动)"
fi

echo "[01_imap_credential] done"
exit 0
