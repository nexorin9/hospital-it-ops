#!/usr/bin/env bash
# 07_mis_sent_draft.sh — 草稿误发 / confirm=True 走错通道
#
# 现象: 通道故障草稿邮件 (channel/mailer.send_draft) 在 confirm=True 路径上
#       误发到内部测试邮箱, 或发出去了但收件人是错的
# 定位: 找 var/draft/ 下最新 .eml, 看 X-Draft 头 + To 字段
# 修复: (1) 立刻 .env SMTP_TO 改空 (让后续 confirm 全部返 MailerConfigError)
#       (2) 给错发邮件对象回信澄清 + 抄送信息科
# 验证: 后续 send_draft(confirm=True) 抛 MailerConfigError, 不再触达网络

set -euo pipefail

ROOT="${ITOPS_ROOT:-$(cd "$(dirname "$0")/../../.." && pwd)}"
DRAFT_DIR="${ROOT}/var/draft"

echo "[07_mis_sent_draft] 现象: 通道草稿误发, 收件人错位或群发超出预期"

# ---- 1. 找最新 .eml ----
LATEST=""
if [[ -d "$DRAFT_DIR" ]]; then
  LATEST=$(ls -1t "${DRAFT_DIR}"/*.eml 2>/dev/null | head -n 1 || true)
fi
if [[ -n "$LATEST" ]]; then
  echo "[07_mis_sent_draft] 最新草稿: ${LATEST}"
  X_DRAFT=$(grep -i '^X-Draft:' "$LATEST" 2>/dev/null | head -n 1 || echo "(无 X-Draft 头)")
  TO=$(grep -i '^To:' "$LATEST" 2>/dev/null | head -n 1 || echo "(无 To 头)")
  echo "  ${X_DRAFT}"
  echo "  ${TO}"
  SIZE=$(stat -c %s "$LATEST" 2>/dev/null || stat -f %z "$LATEST" 2>/dev/null || echo "?")
  echo "  size=${SIZE}B"
else
  echo "[07_mis_sent_draft] 无 var/draft/*.eml, 无法定位最近草稿"
fi

# ---- 2. 关闭 SMTP 网关 (强制 confirm=True 失败) ----
ENV_FILE="${ROOT}/.env"
if [[ -f "$ENV_FILE" ]]; then
  if [[ "${DRAFT_FORCE_DISABLE_SMTP:-0}" == "1" ]]; then
    cp "$ENV_FILE" "${ENV_FILE}.bak.$(date -u +%H%M%S)"
    if grep -qE '^SMTP_HOST=' "$ENV_FILE"; then
      sed -i.bak 's|^SMTP_HOST=.*|SMTP_HOST=|' "$ENV_FILE" || true
    else
      echo 'SMTP_HOST=' >> "$ENV_FILE"
    fi
    echo "[07_mis_sent_draft] 已把 .env 中 SMTP_HOST 置空, 后续 send_draft(confirm=True) 将抛 MailerConfigError"
  else
    echo "[07_mis_sent_draft] DRY-RUN: 将要清空 SMTP_HOST (设置 DRAFT_FORCE_DISABLE_SMTP=1 执行)"
  fi
fi

# ---- 3. 验证: send_draft(confirm=True) 行为 ----
if [[ -x "$(command -v python)" ]]; then
  python - <<'PY' || true
import os, sys
os.environ.pop("SMTP_HOST", None)  # 模拟 SMTP 已关
sys.path.insert(0, os.environ.get("ITOPS_ROOT", ".") + "/hospital-it-ops")
try:
    from itops.channel.mailer import ChannelMailer, MailerConfigError
    m = ChannelMailer()
    m.send_draft("pacs-his", {"subject": "test", "body": "x"}, confirm=True)
    print("[07_mis_sent_draft] VERIFY-FAIL: 仍能发送")
except MailerConfigError as e:
    print(f"[07_mis_sent_draft] VERIFY-OK: confirm=True 抛 MailerConfigError ({e})")
except Exception as e:
    print(f"[07_mis_sent_draft] VERIFY-PARTIAL: {type(e).__name__}: {e}")
PY
else
  echo "[07_mis_sent_draft] VERIFY-SKIP: python 不可用"
fi

echo "[07_mis_sent_draft] done"
exit 0
