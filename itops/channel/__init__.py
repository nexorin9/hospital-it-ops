"""P2 通道故障自愈（channel self-healing）— 包入口。

对外暴露的核心类：

* :class:`ChannelStateMachine` — 5 态机（healthy / degraded / failed /
  resuming / recovered）的合法迁移校验。
* :class:`ChannelRepository`    — 通道表（``channels``）的 CRUD，外加
  状态迁移与心跳留痕；含 ``record_classifier_call`` 把
  :class:`FailureClassifier` 结果写 ``model_calls``。
* :class:`Probe`                 — 对单个 channel 跑一次 MLLP 探活
  （ORM^O01 → AA/AE/timeout），把结果映射到 5 态机。
* :class:`FHIRClient`            — FHIR R4 只读客户端（按 ``message_id``
  拉 ``ImagingStudy`` 摘要，**不**落 Patient 字段）。
* :class:`FailureClassifier`     — 失败归因，LLM assist + 规则兜底。
* :func:`build_parser` / :func:`main` — ``python -m itops channel …`` CLI 入口。

设计原则见各子模块的 docstring。``itops/channel`` **不** 引入任何 P1
（ticket）依赖；它可以独立运行在 daemon / 计划任务下。
"""

from __future__ import annotations

from itops.channel.classifier import (
    ClassificationDraft,
    DEFAULT_VENDOR_SUPPORT_WINDOWS,
    FailureClassifier,
    RuleBasedClassifier,
)
from itops.channel.fhir import FHIRClient, ImagingStudySummary
from itops.channel.machine import (
    CHANNEL_TRANSITIONS,
    STATUS_LABELS,
    ChannelStateMachine,
)
from itops.channel.mailer import (
    ChannelMailer,
    ChannelMailerConfigError,
    ChannelMailerError,
    ChannelMailerSendError,
    DraftResult as ChannelDraftResult,
    IncidentDraft,
    SendResult as ChannelSendResult,
)
from itops.channel.probe import (
    Probe,
    ProbeConfig,
    ProbeOutcome,
    ProbeResult,
)
from itops.channel.store import ChannelRepository

__all__ = [
    "CHANNEL_TRANSITIONS",
    "STATUS_LABELS",
    "ChannelStateMachine",
    "ChannelRepository",
    "Probe",
    "ProbeConfig",
    "ProbeOutcome",
    "ProbeResult",
    "FHIRClient",
    "ImagingStudySummary",
    "FailureClassifier",
    "RuleBasedClassifier",
    "ClassificationDraft",
    "DEFAULT_VENDOR_SUPPORT_WINDOWS",
    "ChannelMailer",
    "ChannelMailerConfigError",
    "ChannelMailerError",
    "ChannelMailerSendError",
    "ChannelDraftResult",
    "ChannelSendResult",
    "IncidentDraft",
]
