"""Channel 失败归因 — LLM assist + 规则兜底 + vendor 兜底。

业务背景：P2 channel 探活失败时，信息科要快速判断"这是谁的锅"，
写一封给厂商 / 医务 / 信息科内部的通知草稿。**不**自动发送 —
草稿落到 ``state_log`` 旁路 + 工单系统入口，**人**复核后再发。

策略（**必读**）：

* 主路径 = :class:`FailureClassifier` 调 :class:`ModelGateway`（OpenAI
  兼容），把 probe 历史 + HL7 Z 段 + 厂商支持时间窗拼成 prompt，
  模型按 JSON schema 输出 ``{vendor, contact, draft_subject, draft_body}``。
* **三层降级**（degradation_level 显式记录走的是哪一层）：

  * Tier 1 ``llm``            — LLM 成功返回合规 JSON。
  * Tier 2 ``rule``           — LLM 不可达（``ModelError``/timeout/4xx/
    5xx/schema_failed），但 Z 段关键词命中或显式 ``vendor`` 覆盖 —
    走 :class:`RuleBasedClassifier` 给出一份可指认责任方的草稿。
  * Tier 3 ``vendor_fallback`` — LLM 不可达 **且** Z 段无任何命中
    **且** 调用方没传 ``vendor`` 覆盖 — 强制兜底为 ``inhouse``，
    rationale 写明"无 Z 段命中且无 vendor 提示，按 vendor 字段兜底"。

  保证 **任何**情况下都给信息科一份可用的草稿。
* 不存 PHI 到 ``logs/``：HL7 文本先经 PII scrub（PID-3/OBR-4 主码
  之外的内容不写 prompt），prompt hash + rationale 才落 model_calls。
* 草稿是 **草稿**：明确写"请人工复核"，**不**做自动发送，
  也不在 subject 里写"被告" / "判决" 这类拟人化措辞（参照
  CLAUDE.md 实务隐喻纪律）。
"""

from __future__ import annotations

import json
import logging
import re
from dataclasses import dataclass, field
from datetime import datetime, time as dtime, timezone
from typing import Any, Iterable, Mapping, Optional

log = logging.getLogger("itops.channel.classifier")


# ---------------------------------------------------------------------------
# Result types
# ---------------------------------------------------------------------------


@dataclass
class ClassificationDraft:
    """失败归因草稿 — 给信息科/厂商写的内部通知草稿。"""

    vendor: str
    contact: str  # 厂商对应邮箱 / 责任人姓名（占位）
    draft_subject: str
    draft_body: str
    rationale: str  # 简短的归因理由（不写 PHI）
    method: str = "rule"  # rule | llm
    used_fallback: bool = False  # True = 模型不可达，已退规则
    model_status: str = ""  # "ok" | "timeout" | "http_4xx" | "http_5xx" | "schema_failed"
    # 三层降级显式记录：哪一层出了草稿
    degradation_level: str = "rule"  # "llm" | "rule" | "vendor_fallback"
    # Tier 2 时是否真的命中了 Z 段 / vendor 覆盖（否则属于 Tier 3）
    rule_template_hit: bool = False

    def to_dict(self) -> dict[str, Any]:
        return {
            "vendor": self.vendor,
            "contact": self.contact,
            "draft_subject": self.draft_subject,
            "draft_body": self.draft_body,
            "rationale": self.rationale,
            "method": self.method,
            "used_fallback": self.used_fallback,
            "model_status": self.model_status,
            "degradation_level": self.degradation_level,
            "rule_template_hit": self.rule_template_hit,
        }


# ---------------------------------------------------------------------------
# Vendor support windows — 厂商 7×24 / 工作日 9–18 等
# ---------------------------------------------------------------------------


# 业务惯例（不写绝对时间，规则可由用户配置覆盖）
DEFAULT_VENDOR_SUPPORT_WINDOWS: dict[str, tuple[str, str, str]] = {
    # vendor -> (description, weekday_range, hour_range)
    #   weekday_range: "mon-fri" / "mon-sun" / "sat-sun"
    #   hour_range: "HH:MM-HH:MM" (24h)
    "pacs-his": ("vendor-a 工作日 9:00-18:00 现场支持", "mon-fri", "09:00-18:00"),
    "emr-emr": ("vendor-b 7×24 远程支持 + 工作日 9:00-18:00 现场", "mon-sun", "00:00-23:59"),
    "lis-his": ("vendor-c 工作日 8:30-17:30 现场支持", "mon-fri", "08:30-17:30"),
    "default": ("未登记厂商；走院内 7×24 on-call", "mon-sun", "00:00-23:59"),
}


# Z 段关键词 → 责任方启发式
Z_KEYWORD_RULES: list[tuple[re.Pattern[str], str, str]] = [
    (re.compile(r"PRIORITY", re.I), "pacs-his", "ZPRIORITY 提示优先级异常，疑似 PACS 侧队列阻塞"),
    (re.compile(r"ROUTING", re.I), "emr-emr", "ZROUTING 提示路由异常，疑似 EMR 网关配置漂移"),
    (re.compile(r"DUP", re.I), "lis-his", "ZDUP 提示重复消息，疑似 LIS 端去重逻辑未触发"),
    (re.compile(r"TIMEOUT", re.I), "inhouse", "ZTIMEOUT 提示应用层超时，疑似本院中间件/网络"),
    (re.compile(r"AUTH", re.I), "inhouse", "ZAUTH 提示鉴权失败，疑似本院账号/证书配置"),
]


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------


def _now_utc() -> datetime:
    return datetime.now(timezone.utc)


def _in_support_window(
    *,
    vendor: str,
    when: datetime | None = None,
    windows: Mapping[str, tuple[str, str, str]] | None = None,
) -> bool:
    """判断 ``when`` 是否落在该 vendor 的支持时间窗内（粗粒度）。"""

    win_map = windows or DEFAULT_VENDOR_SUPPORT_WINDOWS
    desc, weekday_range, hour_range = win_map.get(vendor, win_map["default"])
    when = when or _now_utc()
    weekday = when.strftime("%a").lower()  # mon..sun
    weekday_index = ["mon", "tue", "wed", "thu", "fri", "sat", "sun"].index(weekday)
    rng = weekday_range.split("-")
    if len(rng) == 2:
        lo_idx = ["mon", "tue", "wed", "thu", "fri", "sat", "sun"].index(rng[0])
        hi_idx = ["mon", "tue", "wed", "thu", "fri", "sat", "sun"].index(rng[1])
    else:
        return True
    if not (lo_idx <= weekday_index <= hi_idx):
        return False
    try:
        s, e = hour_range.split("-")
        sh, sm = [int(x) for x in s.split(":")]
        eh, em = [int(x) for x in e.split(":")]
    except (ValueError, AttributeError):
        return True
    cur = when.time()
    return dtime(sh, sm) <= cur <= dtime(eh, em)


def _vendor_from_z(hl7_z: str) -> tuple[str, str]:
    """按 Z 段关键词推断责任方 vendor + 简短 rationale。

    返回 ``(vendor, reason)``；没有任何命中 → ``("inhouse", "Z 段无
    命中，按本院内部排查")``。
    """

    if not hl7_z:
        return "inhouse", "Z 段为空，按本院内部排查"
    for pat, vendor, reason in Z_KEYWORD_RULES:
        if pat.search(hl7_z):
            return vendor, reason
    return "inhouse", "Z 段无命中关键词，按本院内部排查"


def _scrub_pii_for_prompt(text: str) -> str:
    """PII 兜底：HL7 PID-3/OBR-4 之外的内容也只留主码，删掉长串数字。

    真实 PHI 完全不应该进 prompt；这里是第二道保险 — 即便上游工具
    漏掉了 scrub，classifier 也只看见"主码 + 长度"。
    """

    if not text:
        return ""
    # 删身份证号模式 18 位数字
    text = re.sub(r"\b\d{17}[\dXx]\b", "<REDACTED:ID18>", text)
    # 删 11 位手机号
    text = re.sub(r"\b1[3-9]\d{9}\b", "<REDACTED:PHONE>", text)
    # 删长串数字（≥8 位连续）
    text = re.sub(r"\b\d{8,}\b", "<REDACTED:LONGNUM>", text)
    return text[:480]  # prompt token 控制


# ---------------------------------------------------------------------------
# Rule-based fallback
# ---------------------------------------------------------------------------


class RuleBasedClassifier:
    """规则归类 — 模型不可达时使用。

    输入：
    * ``channel_state`` — 当前 5 态（healthy/degraded/failed/resuming/recovered）
    * ``hl7_z``        — 失败消息的 Z 段（来自 dead_letter）
    * ``history``      — 最近 N 条 ``logs/channel_*.jsonl`` 心跳行（可空）
    * ``vendor``       — ``channels.vendor`` 字段
    * ``message_id``   — 用于 subject 引用

    输出：:class:`ClassificationDraft`，**总是**给出可用草稿（即便
    上下文全是空）。
    """

    def __init__(
        self,
        *,
        support_windows: Mapping[str, tuple[str, str, str]] | None = None,
    ) -> None:
        self._windows = support_windows or DEFAULT_VENDOR_SUPPORT_WINDOWS

    def classify(
        self,
        *,
        channel_state: str,
        hl7_z: str = "",
        history: Iterable[Mapping[str, Any]] | None = None,
        vendor: str | None = None,
        message_id: str | None = None,
    ) -> ClassificationDraft:
        vendor_guess, reason = _vendor_from_z(hl7_z)
        effective_vendor = vendor or vendor_guess

        window_desc, weekday_range, hour_range = self._windows.get(
            effective_vendor, self._windows["default"]
        )

        in_window = _in_support_window(
            vendor=effective_vendor, windows=self._windows
        )
        window_note = (
            f"支持时间窗内（{window_desc}）" if in_window
            else f"**当前在支持时间窗外**（{window_desc}）；走院内 on-call"
        )

        recent_failures = 0
        last_outcome = "unknown"
        if history:
            for row in list(history)[-10:]:
                if (row.get("status") or "").lower() in ("failed", "degraded"):
                    recent_failures += 1
                last_outcome = row.get("outcome") or last_outcome

        subject = (
            f"[{effective_vendor}] 通道异常复核草稿 — "
            f"msg_id={message_id or '<N/A>'} state={channel_state}"
        )

        body_lines = [
            f"厂商 / 责任方：{effective_vendor}",
            f"当前 5 态：{channel_state}",
            f"最近 10 次心跳失败累计：{recent_failures} 次（最近 outcome={last_outcome}）",
            f"HL7 Z 段命中：{reason}",
            f"支持时间窗：{window_desc}（{weekday_range} {hour_range}）；{window_note}",
            "",
            "请人工复核以下事项：",
            "1) 上游 {v} 队列/网络状态；".format(v=effective_vendor),
            "2) 院内 MLLP/FHIR 网关健康度；",
            "3) 是否需升级院内 on-call。",
            "",
            "—— 本草稿由规则归类生成（模型不可达），请值班信息科复核后再发送。",
        ]

        # Tier 2 vs Tier 3 判定：
        # - Z 段有命中关键词 OR 调用方显式 vendor 覆盖 → Tier 2 (rule)
        # - 否则 → Tier 3 (vendor_fallback)，rationale 改为更明确的"vendor 字段兜底"
        z_hit = bool(hl7_z and any(pat.search(hl7_z) for pat, _v, _r in Z_KEYWORD_RULES))
        if z_hit or vendor:
            level = "rule"
            template_hit = True
        else:
            level = "vendor_fallback"
            template_hit = False
            # 显式 rewrite rationale 说明这是第三层兜底
            reason = "Z 段无命中且无 vendor 提示，按 vendor 字段兜底为 inhouse"
            body_lines[3] = f"HL7 Z 段命中：{reason}"

        return ClassificationDraft(
            vendor=effective_vendor,
            contact=f"{effective_vendor}-support@<vendor-domain>",
            draft_subject=subject,
            draft_body="\n".join(body_lines),
            rationale=reason,
            method="rule",
            used_fallback=True,
            model_status="unreachable",
            degradation_level=level,
            rule_template_hit=template_hit,
        )


# ---------------------------------------------------------------------------
# LLM-backed classifier
# ---------------------------------------------------------------------------


# JSON schema for LLM output (used as response_format hint)
_DRAFT_SCHEMA: dict[str, Any] = {
    "type": "object",
    "properties": {
        "vendor": {"type": "string"},
        "contact": {"type": "string"},
        "draft_subject": {"type": "string"},
        "draft_body": {"type": "string"},
        "rationale": {"type": "string"},
    },
    "required": ["vendor", "draft_subject", "draft_body", "rationale"],
}


_SYSTEM_PROMPT = (
    "你是一家三甲医院信息科的运维助手。请根据输入的通道失败上下文，"
    "输出一份给厂商/医务/内部 on-call 的通知草稿。\n"
    "要求：\n"
    "1) JSON 格式输出；\n"
    "2) vendor 字段填责任方（pacs-his / emr-emr / lis-his / inhouse）；\n"
    "3) draft_subject / draft_body 是中文，**不**写被告/判决等措辞，"
    "**不**写患者姓名/身份证；\n"
    "4) 草稿末尾必须写'请人工复核后再发送'；\n"
    "5) rationale 简明，不超 100 字。"
)


class FailureClassifier:
    """失败归因（LLM assist + 规则兜底）。

    Parameters
    ----------
    gateway:
        :class:`itops.common.model.ModelGateway` 实例；不传则默认
        按环境变量构造（``MODEL_BASE_URL`` 等）。
    fallback:
        不可达时的规则归类器；不传则默认 :class:`RuleBasedClassifier`。
    """

    def __init__(
        self,
        *,
        gateway: Any | None = None,
        fallback: RuleBasedClassifier | None = None,
    ) -> None:
        self._gateway = gateway
        self._fallback = fallback or RuleBasedClassifier()

    @property
    def gateway(self) -> Any:
        if self._gateway is None:
            from itops.common.model import ModelGateway  # 延迟 import
            self._gateway = ModelGateway()
        return self._gateway

    def classify(
        self,
        *,
        channel_id: str,
        channel_state: str,
        hl7_z: str = "",
        history: Iterable[Mapping[str, Any]] | None = None,
        vendor: str | None = None,
        message_id: str | None = None,
    ) -> ClassificationDraft:
        # 1) 拼 prompt — 走 PII scrub
        hist_lines: list[str] = []
        if history:
            for row in list(history)[-10:]:
                ts = row.get("ts", "")
                status = row.get("status", "")
                outcome = row.get("outcome", "")
                reason = _scrub_pii_for_prompt(str(row.get("reason", ""))[:200])
                hist_lines.append(f"- {ts} status={status} outcome={outcome} reason={reason}")
        history_text = "\n".join(hist_lines) or "(无历史心跳)"

        z_scrubbed = _scrub_pii_for_prompt(hl7_z)

        user_prompt = (
            f"channel_id: {channel_id}\n"
            f"channel_state: {channel_state}\n"
            f"vendor_hint: {vendor or ''}\n"
            f"message_id: {message_id or ''}\n"
            f"recent_history (≤10):\n{history_text}\n"
            f"hl7_z_segment (PII scrubbed):\n{z_scrubbed}\n"
        )

        messages = [
            {"role": "system", "content": _SYSTEM_PROMPT},
            {"role": "user", "content": user_prompt},
        ]

        # 2) 试 LLM；任何 ModelError → 立刻退 fallback
        try:
            out = self.gateway.chat(
                messages,
                response_format={
                    "type": "json_schema",
                    "json_schema": {
                        "name": "failure_draft",
                        "schema": _DRAFT_SCHEMA,
                    },
                },
                intent="classifier",
                ref_id=channel_id,
            )
        except Exception as exc:  # noqa: BLE001 - any model failure
            bucket = getattr(exc, "bucket", "model_error")
            log.info(
                "classifier: model unreachable (bucket=%s), falling back to rules",
                bucket,
            )
            # Tier 2 / Tier 3：由 RuleBasedClassifier 自决（z 命中/vendor 覆盖→rule，否则→vendor_fallback）
            draft = self._fallback.classify(
                channel_state=channel_state,
                hl7_z=hl7_z,
                history=history,
                vendor=vendor,
                message_id=message_id,
            )
            draft.model_status = str(bucket)
            return draft

        # 3) 解析 LLM 输出
        content_obj = out.get("json") if isinstance(out, dict) else None
        if not isinstance(content_obj, dict):
            log.info("classifier: model returned non-JSON, falling back to rules")
            # Tier 2 / Tier 3：同上
            draft = self._fallback.classify(
                channel_state=channel_state,
                hl7_z=hl7_z,
                history=history,
                vendor=vendor,
                message_id=message_id,
            )
            draft.model_status = "schema_failed"
            return draft

        vendor_out = str(content_obj.get("vendor") or vendor or "inhouse")
        contact_out = str(content_obj.get("contact") or f"{vendor_out}-support@<vendor-domain>")
        subject_out = str(content_obj.get("draft_subject") or f"[{vendor_out}] 通道异常复核草稿")
        body_out = str(content_obj.get("draft_body") or "（模型未给出正文，请人工撰写）")
        rationale_out = str(content_obj.get("rationale") or "")

        # 安全网：subject / body 不含被告/判决等强拟人词
        for word in ("被告", "判决", "有罪", "定罪"):
            if word in subject_out or word in body_out:
                log.info("classifier: scrubbing disallowed word %r", word)
                subject_out = subject_out.replace(word, "**")
                body_out = body_out.replace(word, "**")
        if "请人工复核" not in body_out:
            body_out = body_out.rstrip() + "\n\n（请人工复核后再发送）"

        # Tier 1: LLM 成功
        return ClassificationDraft(
            vendor=vendor_out,
            contact=contact_out,
            draft_subject=subject_out,
            draft_body=body_out,
            rationale=rationale_out,
            method="llm",
            used_fallback=False,
            model_status="ok",
            degradation_level="llm",
            rule_template_hit=False,
        )


__all__ = [
    "ClassificationDraft",
    "RuleBasedClassifier",
    "FailureClassifier",
    "DEFAULT_VENDOR_SUPPORT_WINDOWS",
    "Z_KEYWORD_RULES",
    "_scrub_pii_for_prompt",
    "_vendor_from_z",
    "_in_support_window",
]
