"""Tests for Dedupe (Task 4).

The dedupe tool never raises ``DuplicateTicketError``; that is the
repository's job. It only computes a Jaccard score over the last 30
days' tickets. We test both the "no repo" degraded path and the happy
path with an in-memory fake repo.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any

import pytest

from itops.ticket.ingest import normalize_intake
from itops.ticket.tools.base import ToolMetadata
from itops.ticket.tools.dedupe import Dedupe, _jaccard, _tokenize


# ---------------------------------------------------------------------------
# token-level utilities
# ---------------------------------------------------------------------------


def test_tokenize_chinese_char_per_char():
    toks = _tokenize("HIS 价表异常")
    assert "h" not in toks
    assert "i" not in toks
    assert "his" in toks  # ASCII word, lowercased by _tokenize, len>1, not stop
    assert "价" in toks
    assert "表" in toks
    assert "异" in toks
    assert "常" in toks


def test_tokenize_drops_stop_words():
    toks = _tokenize("请协助一下 立刻处理 HIS 价表异常")
    assert "请" not in toks
    # Note: the tokenizer is char-per-char on CJK, so ``协助`` becomes
    # ``协`` + ``助`` (both kept; ``助`` is not in the stop list).
    # What *is* dropped from the multi-char stop list is the *subsequence
    # of single chars* that match — i.e. the stop char ``下``.
    assert "下" not in toks  # from ``一下``
    assert "刻" not in toks  # from ``立刻``
    # ``处理`` is not in the stop list, so its component chars survive.
    assert "处" in toks
    assert "理" in toks
    assert "his" in toks  # ASCII word lowercased


def test_tokenize_drops_single_latin_digits():
    toks = _tokenize("工单号 5 6 7 8 收到")
    assert "5" not in toks
    assert "6" not in toks


def test_tokenize_empty():
    assert _tokenize("") == set()
    assert _tokenize(None or "") == set()  # type: ignore[arg-type]


def test_jaccard_identical():
    s = {"HIS", "价表", "异常"}
    assert _jaccard(s, s) == 1.0


def test_jaccard_disjoint():
    assert _jaccard({"a"}, {"b"}) == 0.0


def test_jaccard_both_empty():
    assert _jaccard(set(), set()) == 0.0


# ---------------------------------------------------------------------------
# Dedupe tool
# ---------------------------------------------------------------------------


@dataclass
class _RowStub:
    id: int
    intake_uuid: str
    source: str = "cli"
    raw_text: str = ""


class _RepoStub:
    def __init__(self, rows: list[_RowStub]) -> None:
        self._rows = list(rows)

    def list_recent(self, limit: int = 50, statuses=None):
        return list(self._rows[:limit])


def _intake(body: str):
    return normalize_intake(raw=body, source="cli")


def test_dedupe_name_and_requires_llm():
    t = Dedupe()
    assert t.name == "dedupe"
    assert t.requires_llm is False


def test_dedupe_no_repo_returns_degraded():
    t = Dedupe()
    result, meta = t.run(_intake("HIS 价表异常"))
    assert result["is_duplicate"] is False
    assert result["candidates"] == 0
    assert meta.degraded is True
    assert "dedupe.no_repo" in meta.fallback_chain


def test_dedupe_no_duplicate_when_history_empty():
    repo = _RepoStub([])
    t = Dedupe(repo=repo)
    result, meta = t.run(_intake("HIS 价表异常，请协助"))
    assert result["is_duplicate"] is False
    assert result["candidates"] == 0
    assert meta.degraded is False


def test_dedupe_finds_near_duplicate():
    """A token-overlapping body should trigger is_duplicate=True."""

    history = [
        _RowStub(id=1, intake_uuid="u-1", raw_text="HIS 价表异常，请协助处理"),
    ]
    repo = _RepoStub(history)
    t = Dedupe(repo=repo)
    result, meta = t.run(_intake("HIS 价表异常，请协助处理"))
    assert result["is_duplicate"] is True
    assert result["match_id"] == 1
    assert result["match_intake_uuid"] == "u-1"
    assert result["score"] >= 0.85
    assert meta.degraded is False


def test_dedupe_dissimilar_body_not_duplicate():
    history = [
        _RowStub(id=1, intake_uuid="u-1", raw_text="急诊叫号屏宕机，门诊无法接诊"),
        _RowStub(id=2, intake_uuid="u-2", raw_text="LIS 标本条码打印失败"),
    ]
    repo = _RepoStub(history)
    t = Dedupe(repo=repo)
    result, _meta = t.run(_intake("病案首页编码有疑问"))
    assert result["is_duplicate"] is False
    assert result["match_id"] is None


def test_dedupe_threshold_respected(monkeypatch):
    """Lower the threshold to 0.5 and watch a moderate-similarity body
    become a duplicate."""

    history = [
        _RowStub(id=1, intake_uuid="u-1", raw_text="HIS 价表异常"),
    ]
    repo = _RepoStub(history)
    monkeypatch.setenv("ITOPS_DEDUPE_THRESHOLD", "0.5")
    t = Dedupe(repo=repo)
    # Add one extra word so the overlap is partial.
    result, _meta = t.run(_intake("HIS 价表异常，请协助"))
    assert result["is_duplicate"] is True
    # The score in metadata.extras should reflect the threshold.
    # (We do not check meta.extras here directly; the dict result is
    # already enough proof.)


def test_dedupe_rejects_non_intake():
    t = Dedupe()
    with pytest.raises(TypeError):
        t.run({"raw_text": "x"})


def test_dedupe_repo_exception_degrades_gracefully():
    class _BrokenRepo:
        def list_recent(self, limit=50, statuses=None):
            raise RuntimeError("sqlite locked")

    t = Dedupe(repo=_BrokenRepo())
    result, meta = t.run(_intake("任意正文"))
    assert result["is_duplicate"] is False
    assert meta.degraded is True
    assert "RuntimeError" in meta.extras.get("error", "")
