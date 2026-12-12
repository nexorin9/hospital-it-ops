"""Dedupe — near-duplicate intake detector.

Looks back over the last 30 days' tickets (capped at 200 rows for cost)
and computes Jaccard similarity between the incoming body and each
historical ``raw_text``. The tool *only* computes the candidates; it
never raises ``DuplicateTicketError`` itself — that is the repository's
responsibility. The CLI is the layer that decides what to do with a
"is_duplicate=True" finding.

Default Jaccard threshold is **0.85** (configurable via env
``ITOPS_DEDUPE_THRESHOLD``). The tokenizer is a coarse CN-aware split
that drops CJK stop chars and English stop words but keeps domain
keywords (HIS/EMR/PACS/LIS/DRG/…).

Output: ``{"is_duplicate": bool, "score": float, "match_id": int|None,
"match_intake_uuid": str|None, "candidates": int}``.
"""

from __future__ import annotations

import os
import re
from typing import Any, Iterable

from itops.ticket.ingest import Intake
from itops.ticket.tools.base import BaseTool, ToolMetadata

# Stop words we always drop (CN + EN). Small but enough to suppress
# "请协助" / "立刻处理" noise from the Jaccard numerator.
_STOP = {
    "的", "了", "和", "在", "是", "我", "你", "他", "她", "它",
    "请", "协助", "一下", "帮忙", "马上", "立刻", "尽快", "今天", "明天",
    "the", "a", "an", "is", "are", "to", "of", "in", "on", "and",
    "or", "for", "with", "as", "at", "be", "this", "that",
}

# CJK char is anything in the CJK Unified Ideographs range.
_CJK_RE = re.compile(r"[一-鿿]")
_TOKEN_RE = re.compile(r"[A-Za-z0-9]+|[一-鿿]")

# Set of single CJK chars that are part of any multi-char stop word, so
# the char-per-char tokenizer can drop them. Built from ``_STOP`` once
# the regex constants are available.
_STOP_CJK_CHARS: set[str] = set()
for w in _STOP:
    if all(_CJK_RE.match(c) for c in w):
        _STOP_CJK_CHARS.update(w)


def _tokenize(text: str) -> set[str]:
    """Coarse tokenizer: CJK char-per-char + ASCII words, then dedup+filter."""

    if not text:
        return set()
    out: set[str] = set()
    for tok in _TOKEN_RE.findall(text.lower()):
        if not tok:
            continue
        if _CJK_RE.match(tok):
            # CJK stop words (single or multi char) live in _STOP too.
            if tok not in _STOP and tok not in _STOP_CJK_CHARS:
                out.add(tok)
        else:
            t = tok.strip()
            if t and t not in _STOP and len(t) > 1:
                out.add(t)
    # Drop single-char Latin digits that mostly come from dates / phone numbers.
    return {t for t in out if not (len(t) == 1 and t.isdigit())}


def _jaccard(a: set[str], b: set[str]) -> float:
    if not a and not b:
        return 0.0
    inter = len(a & b)
    union = len(a | b) or 1
    return inter / union


_DEFAULT_THRESHOLD = 0.85
_DEFAULT_LOOKBACK_DAYS = 30
_DEFAULT_LOOKBACK_LIMIT = 200


class Dedupe(BaseTool):
    """Score an intake against the recent intake history."""

    name = "dedupe"
    requires_llm = False

    def __init__(self, *, repo: Any | None = None, **kwargs: Any) -> None:
        super().__init__(repo=repo, **kwargs)
        self.repo = repo

    # ----------------------------------------------------------- public API

    def is_enabled(self, env=None) -> bool:
        # The dedupe tool is always enabled; without a repo, the run
        # returns ``is_duplicate=False, candidates=0`` and stamps
        # ``status="degraded"``.
        return True

    def run(self, input: Any) -> tuple[dict[str, Any], ToolMetadata]:  # noqa: A002
        if not isinstance(input, Intake):
            raise TypeError(f"Dedupe expects Intake, got {type(input).__name__}")

        tool_call_id, start = self._start(intent="ticket.dedupe")

        threshold = float(os.environ.get("ITOPS_DEDUPE_THRESHOLD") or _DEFAULT_THRESHOLD)

        if self.repo is None:
            return self._finish_no_repo(tool_call_id, start, threshold)

        try:
            recent = self.repo.list_recent(limit=_DEFAULT_LOOKBACK_LIMIT)
        except Exception as exc:  # noqa: BLE001
            return self._finish_no_repo(
                tool_call_id, start, threshold,
                error=f"{type(exc).__name__}: {exc}",
            )

        candidate_tokens = _tokenize(input.raw_text or "")
        best_score = 0.0
        best_row: Any = None
        for row in recent:
            row_tokens = _tokenize(getattr(row, "raw_text", "") or "")
            if not row_tokens:
                continue
            score = _jaccard(candidate_tokens, row_tokens)
            if score > best_score:
                best_score = score
                best_row = row

        is_dup = best_score >= threshold and best_row is not None
        return (
            {
                "is_duplicate": bool(is_dup),
                "score": round(best_score, 4),
                "match_id": getattr(best_row, "id", None) if is_dup else None,
                "match_intake_uuid": getattr(best_row, "intake_uuid", None) if is_dup else None,
                "candidates": len(recent),
            },
            self._finish(
                tool_call_id, start,
                status="ok", degraded=False,
                fallback_chain=["dedupe.repo"],
                intent="ticket.dedupe",
                extras={"threshold": threshold, "candidates_scanned": len(recent)},
            ),
        )

    # ----------------------------------------------------------- helpers

    def _finish_no_repo(
        self,
        tool_call_id: str,
        start: float,
        threshold: float,
        *,
        error: str = "no_repo",
    ) -> tuple[dict[str, Any], ToolMetadata]:
        return (
            {
                "is_duplicate": False,
                "score": 0.0,
                "match_id": None,
                "match_intake_uuid": None,
                "candidates": 0,
            },
            self._finish(
                tool_call_id, start,
                status="degraded", degraded=True,
                fallback_chain=["dedupe.no_repo"],
                intent="ticket.dedupe",
                extras={"threshold": threshold, "error": error},
            ),
        )


__all__ = ["Dedupe", "_tokenize", "_jaccard"]
