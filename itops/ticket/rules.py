"""Deterministic rule-based classifier for informator tickets.

This module is the *default* classifier for P1 ingest — it is LLM-free, has
zero external dependencies beyond the standard library, and runs in
sub-millisecond time. It is used:

1. as the fallback when :class:`itops.common.model.ModelGateway` is offline;
2. as the classifier for ``tools.yaml#subsets.draft_mode`` (no MODEL_API_KEY);
3. as the first hop in the CI / ``tests/conftest.py`` pipeline.

If a future task needs LLM-assisted classification (vendor inference, NLU),
it must wrap the *output* of this classifier — never replace it directly,
so the state machine and the audit trail keep a stable provenance.
"""

from __future__ import annotations

import re
from dataclasses import dataclass

from itops.ticket.ingest import Intake

# ---------------------------------------------------------------------------
# Keyword tables (SSOT mirrors config/fields.yaml)
# ---------------------------------------------------------------------------

# Vendor inference. Order matters: first hit wins. Each pattern is matched as
# a regex against the lowercased raw text + subject. Keep patterns conservative
# — they are first-pass only and may be overridden by humans later.
#
# ``his-vendor-b`` is listed first so the more specific ``his-b`` literal wins
# over the bare ``his`` standalone pattern in ``his-vendor-a`` (which would
# otherwise fire on the ``his`` in ``his-b`` because ``-`` is a non-word char).
VENDOR_KEYWORDS: tuple[tuple[str, tuple[str, ...]], ...] = (
    ("his-vendor-b", (r"his-b", r"his\s*b\s*(?:系统|核心|主)", r"\bhis[-_ ]?b\b")),
    ("his-vendor-a", (r"\bhis[-_ ]?(?:主索引|价表|挂号|收费|结算)\b", r"(?<![\w-])his(?![\w-])", r"his\s*价表", r"his\s*结算")),
    ("emr-vendor-a", (r"\bemr\b", r"电子病历", r"his\s*emr", r"住院\s*电子病历")),
    ("pacs-vendor-a", (r"\bpacs\b", r"影像", r"阅片", r"dicom")),
    ("lis-vendor-a", (r"\blis\b", r"检验", r"标本", r"危急值")),
    ("insurance-platform", (r"医保", r"结算单", r"drg", r"dip", r"对账", r"申诉")),
)

# Module inference. ``channel`` is special — it indicates this ticket should
# fan-out to the P2 channel subsystem (see spec.md / fields.yaml).
#
# ``tech`` patterns use the strict negative-lookahead form for ``his`` /
# ``emr`` so a bare mention in an outpatient or inpatient context still falls
# through to ``opd`` / ``ipd`` if those match first (opd/ipd are checked first
# because they sit earlier in the table). Chinese-only module keywords
# (门诊/挂号/etc.) are matched without ``\b`` because Python's default
# ``\b`` does not treat CJK chars as word chars.
MODULE_KEYWORDS: tuple[tuple[str, tuple[str, ...]], ...] = (
    ("channel", (r"\b接口\b", r"对接", r"通道", r"心跳", r"mllp", r"hl7", r"fhir", r"死信", r"丢包")),
    ("insurance", (r"医保", r"对账", r"drg", r"dip", r"结算单", r"稽核", r"申诉", r"拒付")),
    ("opd", (r"门诊", r"挂号", r"收费", r"导诊")),
    ("ipd", (r"住院", r"入科", r"床位", r"出院", r"病区")),
    ("tech", (r"\bpacs\b", r"\blis\b", r"(?<![\w-])his(?![\w-])", r"(?<![\w-])emr(?![\w-])", r"影像", r"检验", r"医技", r"危急值")),
    ("emr", (r"电子病历", r"病历", r"病案首页", r"知情同意", r"质控", r"病案")),
)

# Priority inference. Highest priority that matches wins; ``P0`` keywords
# (down / 紧急 / 全院) are matched first and the table is iterated in order.
# IMPORTANT: Python's default ``\b`` does not treat CJK characters as word
# chars, so ``\b全院\b`` would NOT match the substring ``全院`` inside
# ``全院挂号瘫痪`` (both neighbours are non-word CJK). For Chinese-only
# keywords we therefore drop the ``\b`` anchors; for ASCII keywords (down,
# P0/P1/P2/P3, oncall) we keep them. ``急`` uses a Unicode-aware boundary
# so it does not match inside ``危急值``.
PRIORITY_KEYWORDS: tuple[tuple[str, tuple[str, ...]], ...] = (
    (
        "P0",
        (
            r"(全院|down|宕机|挂掉|瘫痪|崩溃|故障\s*全院)",
            r"\bP0\b",
            r"紧急\s*上线",
            r"救命",
        ),
    ),
    (
        "P1",
        (
            r"(今日|立刻|马上|尽快|oncall|on-?call)",
            r"\bP1\b",
            r"影响\s*门诊",
            r"影响\s*结算",
            r"(?<![一-龥])急(?![一-龥])",
        ),
    ),
    (
        "P2",
        (r"(本周|尽快但不紧急|建议处理|建议改)", r"\bP2\b"),
    ),
    (
        "P3",
        (r"(观察|有空|留意|建议稍后)", r"\bP3\b", r"可暂缓"),
    ),
)


# ---------------------------------------------------------------------------
# Output container
# ---------------------------------------------------------------------------


@dataclass(slots=True, frozen=True)
class Classification:
    """Result of running the rule-based classifier over an Intake.

    Attributes
    ----------
    vendor:
        Inferred vendor key. ``"unknown"`` if no keyword matched.
    module:
        Inferred business module. ``"other"`` if no keyword matched.
    priority:
        Inferred priority. ``"P3"`` (lowest) is the safe default when nothing
        matches — the staff can always escalate manually.
    hits:
        Mapping ``dimension → matched_keyword``. Populated for audit; empty
        when the rule fired only the fallback default.
    """

    vendor: str
    module: str
    priority: str
    hits: dict[str, str]

    def as_dict(self) -> dict[str, str]:
        return {
            "vendor": self.vendor,
            "module": self.module,
            "priority": self.priority,
            **{f"hit_{k}": v for k, v in self.hits.items()},
        }


# ---------------------------------------------------------------------------
# Classifier
# ---------------------------------------------------------------------------


class RuleBasedClassifier:
    """Deterministic, allocation-light classifier.

    The classifier is stateless; constructing it has no side effects, so
    callers can share a single instance across the process. ``classify`` is
    safe to call from sync or async code (no I/O).
    """

    def __init__(
        self,
        vendor_keywords: tuple[tuple[str, tuple[str, ...]], ...] = VENDOR_KEYWORDS,
        module_keywords: tuple[tuple[str, tuple[str, ...]], ...] = MODULE_KEYWORDS,
        priority_keywords: tuple[tuple[str, tuple[str, ...]], ...] = PRIORITY_KEYWORDS,
    ) -> None:
        self._vendor = tuple(
            (vendor, tuple(re.compile(p) for p in patterns))
            for vendor, patterns in vendor_keywords
        )
        self._module = tuple(
            (module, tuple(re.compile(p) for p in patterns))
            for module, patterns in module_keywords
        )
        self._priority = tuple(
            (prio, tuple(re.compile(p) for p in patterns))
            for prio, patterns in priority_keywords
        )

    # ------------------------------------------------------------------ API

    def classify(self, intake: Intake) -> Classification:
        """Classify an Intake. Always returns a fully-populated Classification."""

        haystack = f"{intake.subject}\n{intake.raw_text}".lower()
        vendor, v_hit = self._first_match(self._vendor, haystack, "unknown")
        module, m_hit = self._first_match(self._module, haystack, "other")
        priority, p_hit = self._first_match(self._priority, haystack, "P3")
        hits: dict[str, str] = {}
        if v_hit:
            hits["vendor"] = v_hit
        if m_hit:
            hits["module"] = m_hit
        if p_hit:
            hits["priority"] = p_hit
        return Classification(vendor=vendor, module=module, priority=priority, hits=hits)

    # ------------------------------------------------------------- internal

    @staticmethod
    def _first_match(
        table: tuple[tuple[str, tuple[re.Pattern[str], ...]], ...],
        haystack: str,
        default: str,
    ) -> tuple[str, str | None]:
        """Return ``(value, matched_pattern)`` for the first table entry that
        hits ``haystack``. The matched pattern is the original regex *string*
        (not the compiled ``re.Pattern``) so it serializes cleanly to JSON."""

        for value, patterns in table:
            for pat in patterns:
                if pat.search(haystack):
                    return value, pat.pattern
        return default, None


__all__ = [
    "MODULE_KEYWORDS",
    "PRIORITY_KEYWORDS",
    "VENDOR_KEYWORDS",
    "Classification",
    "RuleBasedClassifier",
]
