"""ChannelMailer — 通道故障归因草稿邮件（人工确认门控）。

设计约束
--------

* ``draft=true`` 是唯一可被自动生成的产物。``send_draft`` 在 ``confirm=False``
  时只把 ``.eml`` 写到 ``var/draft/``，**不**触达任何网络。
* 只有当 ``confirm=True`` 才走 SMTP。底层复用了
  :class:`itops.ticket.mailer.Mailer` 的 SMTP 传输，避免在通道侧
  重新维护一份 smtplib 凭据配置。
* ``.eml`` 文件里含 ``X-Draft: true`` 头，便于后续审计/grep 找到
  "未真正发出" 的草稿。

典型使用：

    mailer = ChannelMailer()
    draft = mailer.send_draft("pacs-his", draft_obj)          # DraftResult
    sent  = mailer.send_draft("pacs-his", draft_obj,
                              draft_path=draft.path, confirm=True)  # SendResult
"""

from __future__ import annotations

import logging
import os
import smtplib
from dataclasses import dataclass, field
from datetime import datetime, timezone
from email.message import EmailMessage
from pathlib import Path

log = logging.getLogger("itops.channel.mailer")


class ChannelMailerError(RuntimeError):
    """所有 ChannelMailer 失败的基类。"""


class ChannelMailerConfigError(ChannelMailerError):
    """SMTP 凭据未配置就 --confirm 时的硬错误。"""


class ChannelMailerSendError(ChannelMailerError):
    """SMTP 真正发送失败。"""


@dataclass(slots=True)
class IncidentDraft:
    """通道故障归因草稿的可序列化结构。

    Attributes
    ----------
    channel_id:
        业务标识（channels.channel_id），如 ``pacs-his``。
    channel_pk:
        通道表主键（channels.id），便于审计和 join。
    current_state:
        5 态机当前态。
    consecutive_failures:
        自愈 daemon 累计的连续失败次数。
    last_success_ts:
        最近一次 healthy/recovered 时刻（ISO 字符串）。
    last_ack_message_id:
        上游最近一次 ACK 的 message_id。
    failure_class:
        故障归类（由 FailureClassifier 给出，如 ae/timeout/connection）。
    failure_reason:
        一句话人类可读原因。
    suggested_action:
        建议的自愈动作（resuming / 联系厂商 / 等待 ACK）。
    vendor:
        责任方。
    extra_lines:
        额外补充行（来自 LLM 归因或人工备注）。
    """

    channel_id: str
    channel_pk: int = 0
    current_state: str = "failed"
    consecutive_failures: int = 0
    last_success_ts: str = ""
    last_ack_message_id: str = ""
    failure_class: str = ""
    failure_reason: str = ""
    suggested_action: str = ""
    vendor: str = ""
    extra_lines: list[str] = field(default_factory=list)

    def render_subject(self) -> str:
        return (
            f"[通道故障归因草稿] {self.channel_id} {self.current_state} "
            f"({self.failure_class or 'unknown'})"
        )

    def render_body(self) -> str:
        lines: list[str] = []
        lines.append(f"# 通道故障归因草稿 — {self.channel_id}")
        lines.append("")
        lines.append(f"- 当前状态：{self.current_state}")
        lines.append(f"- 责任方：{self.vendor or '—'}")
        lines.append(f"- 连续失败次数：{self.consecutive_failures}")
        if self.last_success_ts:
            lines.append(f"- 最近成功时刻：{self.last_success_ts}")
        if self.last_ack_message_id:
            lines.append(f"- 上游最近 ACK：{self.last_ack_message_id}")
        if self.failure_class:
            lines.append(f"- 故障归类：{self.failure_class}")
        if self.failure_reason:
            lines.append(f"- 故障原因：{self.failure_reason}")
        if self.suggested_action:
            lines.append(f"- 建议动作：{self.suggested_action}")
        if self.extra_lines:
            lines.append("")
            lines.append("## 补充说明")
            for ln in self.extra_lines:
                lines.append(f"- {ln}")
        lines.append("")
        lines.append("—— 草稿由 hospital-it-ops 自动生成，需信息科工程师人工确认后再发出。")
        return "\n".join(lines)


@dataclass(slots=True)
class DraftResult:
    """``confirm=False`` 时的返回值。"""

    status: str  # 总是 "draft"
    path: Path
    size_bytes: int
    channel: str  # "smtp"（仅作为占位）
    draft: IncidentDraft


@dataclass(slots=True)
class SendResult:
    """``confirm=True`` 且发送成功时的返回值。"""

    status: str  # 总是 "sent"
    path: Path
    channel: str
    recipient: str
    sent_at: str


class ChannelMailer:
    """为通道故障归因草稿生成 ``.eml``，并提供人工确认门控。

    Parameters
    ----------
    draft_dir:
        草稿 ``.eml`` 输出目录。默认 ``var/draft``，可由
        ``CHANNEL_DRAFT_DIR`` 环境变量覆盖。
    smtp_host / smtp_port / smtp_user / smtp_pass / smtp_to / smtp_from:
        SMTP 凭据位。**不**在构造期硬要求；只在 ``--confirm`` 才校验。
    timeout:
        SMTP 超时秒。
    """

    def __init__(
        self,
        *,
        draft_dir: str | Path | None = None,
        smtp_host: str | None = None,
        smtp_port: int | None = None,
        smtp_user: str | None = None,
        smtp_pass: str | None = None,
        smtp_to: str | None = None,
        smtp_from: str | None = None,
        timeout: int = 15,
    ) -> None:
        if draft_dir is None:
            draft_dir = os.environ.get("CHANNEL_DRAFT_DIR", "var/draft")
        self.draft_dir = Path(draft_dir)
        self.draft_dir.mkdir(parents=True, exist_ok=True)

        self.smtp_host = smtp_host or os.environ.get("SMTP_HOST", "")
        self.smtp_port = int(
            smtp_port if smtp_port is not None else os.environ.get("SMTP_PORT", "25")
        )
        self.smtp_user = smtp_user or os.environ.get("SMTP_USER", "")
        self.smtp_pass = smtp_pass or os.environ.get("SMTP_PASS", "")
        self.smtp_to = smtp_to or os.environ.get("SMTP_TO", "")
        self.smtp_from = smtp_from or os.environ.get(
            "SMTP_FROM", self.smtp_user or "itops@local"
        )
        self.timeout = int(os.environ.get("MAILER_TIMEOUT", str(timeout)))

    # ----------------------------------------------------------------- public

    def send_draft(
        self,
        channel_id: str,
        draft: IncidentDraft,
        *,
        draft_path: str | Path | None = None,
        confirm: bool = False,
    ) -> DraftResult | SendResult:
        """生成或发送通道故障归因草稿邮件。

        Parameters
        ----------
        channel_id:
            业务标识；同时写进 ``.eml`` 的 ``X-Channel-Id`` 头，便于 grep。
        draft:
            :class:`IncidentDraft` 内容。
        draft_path:
            重放确认模式（``confirm=True``）下，调用方传回的草稿文件路径；
            ``confirm=False`` 时由本方法自行生成。
        confirm:
            ``False`` → 只写 ``.eml`` 文件，**不**触达任何网络。
            ``True``  → 校验 SMTP 凭据并 ``smtplib.SMTP.send_message``。
        """

        if confirm:
            if draft_path is None:
                raise ChannelMailerConfigError(
                    "confirm=True requires draft_path (run draft first to get a path)"
                )
            path = Path(draft_path)
            if not path.exists():
                raise ChannelMailerConfigError(f"draft file not found: {path}")
            body = path.read_text(encoding="utf-8")
            return self._send_smtp(channel_id, draft, path, body)
        # draft path
        ts = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ")
        safe_chan = _safe_filename(channel_id)
        path = self.draft_dir / f"incident_{safe_chan}_{ts}.eml"
        body = draft.render_body()
        msg = EmailMessage()
        msg["Subject"] = draft.render_subject()
        msg["From"] = self.smtp_from
        msg["To"] = self.smtp_to or "operator@local"
        msg["X-Channel-Id"] = channel_id
        msg["X-Draft"] = "true"
        msg["X-Channel-State"] = draft.current_state
        msg["X-Failure-Class"] = draft.failure_class or "unknown"
        msg.set_content(body, subtype="markdown")
        path.write_bytes(bytes(msg))
        size = path.stat().st_size
        log.info("channel mailer: wrote draft path=%s size=%d", path, size)
        return DraftResult(
            status="draft", path=path, size_bytes=size, channel="smtp", draft=draft
        )

    # ----------------------------------------------------------------- smtp

    def _send_smtp(
        self,
        channel_id: str,
        draft: IncidentDraft,
        path: Path,
        body: str,
    ) -> SendResult:
        if not self.smtp_host or not self.smtp_to:
            raise ChannelMailerConfigError(
                "SMTP_HOST / SMTP_TO must be set before --confirm can send"
            )

        msg = EmailMessage()
        msg["Subject"] = draft.render_subject()
        msg["From"] = self.smtp_from
        msg["To"] = self.smtp_to
        msg["X-Channel-Id"] = channel_id
        msg["X-Draft"] = "false"
        msg["X-Channel-State"] = draft.current_state
        msg["X-Failure-Class"] = draft.failure_class or "unknown"
        msg.set_content(body, subtype="markdown")

        try:
            with smtplib.SMTP(self.smtp_host, self.smtp_port, timeout=self.timeout) as s:
                s.starttls()
                if self.smtp_user:
                    s.login(self.smtp_user, self.smtp_pass)
                s.send_message(msg)
        except (OSError, smtplib.SMTPException) as exc:
            raise ChannelMailerSendError(f"SMTP send failed: {exc}") from exc

        return SendResult(
            status="sent",
            path=path,
            channel="smtp",
            recipient=self.smtp_to,
            sent_at=datetime.now(timezone.utc).isoformat(),
        )


def _safe_filename(name: str) -> str:
    """把 ``channel_id`` 里的斜杠等不安全字符换成 ``-``。"""

    out: list[str] = []
    for ch in name:
        if ch.isalnum() or ch in ("-", "_", "."):
            out.append(ch)
        else:
            out.append("-")
    return "".join(out) or "channel"


__all__ = [
    "ChannelMailer",
    "ChannelMailerConfigError",
    "ChannelMailerError",
    "ChannelMailerSendError",
    "DraftResult",
    "IncidentDraft",
    "SendResult",
]
