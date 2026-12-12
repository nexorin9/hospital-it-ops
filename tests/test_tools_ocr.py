"""Tests for OcrTool (Task 4).

The OCR tool is LLM-free; it tries ``pytesseract`` when available and
falls back to a deterministic Chinese mock otherwise. These tests are
written so they pass whether or not pytesseract is installed.
"""

from __future__ import annotations

from pathlib import Path

import pytest

from itops.ticket.tools.base import ToolMetadata
from itops.ticket.tools.ocr import OcrTool, _HAS_TESSERACT


def test_ocr_name_and_requires_llm():
    t = OcrTool()
    assert t.name == "ocr"
    assert t.requires_llm is False


def test_ocr_accepts_string_path(tmp_path: Path):
    """A file path on disk should round-trip through the tool."""

    f = tmp_path / "screenshot.png"
    f.write_bytes(b"\x89PNG\r\n\x1a\n--fake-image-bytes--")
    t = OcrTool()
    result, meta = t.run(str(f))
    assert isinstance(result, dict)
    assert "text" in result and "confidence" in result and "engine" in result
    assert isinstance(meta, ToolMetadata)
    assert meta.tool_call_id
    # If pytesseract is missing, the tesseract_unavailable path must
    # report degraded=True with engine="none" and a stable file_hash.
    if not _HAS_TESSERACT:
        assert meta.degraded is True
        assert result["engine"] == "none"
        assert result.get("reason") == "tesseract_unavailable"
        assert result["text"] == ""
        assert isinstance(result.get("file_hash"), str)


def test_ocr_accepts_path_object(tmp_path: Path):
    f = tmp_path / "shot.jpg"
    f.write_bytes(b"--fake-jpg-bytes--")
    t = OcrTool()
    result, _meta = t.run(f)
    assert "text" in result
    assert result["engine"] in {"tesseract", "mock", "none"}


def test_ocr_accepts_raw_bytes():
    t = OcrTool()
    result, meta = t.run(b"--raw-image-bytes--")
    assert "text" in result
    # If we got here without an exception, the bytes path works.
    assert meta.status in {"ok", "degraded", "fallback"}


def test_ocr_missing_path_returns_empty():
    t = OcrTool()
    result, meta = t.run("/no/such/file/anywhere.png")
    assert result["text"] == ""
    assert meta.degraded is True


def test_ocr_metadata_contains_intent():
    t = OcrTool()
    _result, meta = t.run(b"x")
    assert meta.intent == "ticket.ocr"
    assert meta.tool_call_id.startswith("tc_")
    assert meta.ts.endswith("Z")  # ISO 8601 UTC
