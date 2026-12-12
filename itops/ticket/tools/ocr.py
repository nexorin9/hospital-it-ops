"""OCR tool — extract text from screenshot attachments.

Backends
--------
1. ``pytesseract`` if installed (preferred). Returns the recognized
   text and confidence (best-effort from ``image_to_data``).
2. Mock fallback when ``pytesseract`` is missing. The mock returns a
   fixed string + ``degraded=True`` so the audit log still records
   that OCR was attempted.

The tool never raises — a missing file, an unreadable image, or a
broken tesseract install all degrade to ``status="degraded"`` with an
empty ``text`` field.

Edge handling (Task 16)
-----------------------
* Multi-language: ``pytesseract.image_to_string(..., lang="chi_sim+eng")``
  is the default invocation; callers may override the lang hint via
  ``_run_tesseract``.
* ``TesseractNotFoundError`` is caught explicitly (separately from
  generic ``TesseractError``). When tesseract is missing the result
  is ``{degraded: True, reason: "tesseract_unavailable", file_hash: <sha256>[:24]}``
  and an alert line is written to ``logs/ocr_alerts_<date>.jsonl``.
* Oversized images (>10 MB) are rejected before the tesseract call to
  avoid long-running OCR on pathological inputs. Rejection also
  produces an alert line and a degraded result with
  ``reason="oversized"``.
* Other tesseract errors (e.g. corrupted image) fall through to the
  mock engine with ``reason="tesseract_error"``.
"""

from __future__ import annotations

import hashlib
import json
import logging
import os
import time
from pathlib import Path
from typing import Any

from itops.ticket.tools.base import BaseTool, ToolMetadata

log = logging.getLogger("itops.ticket.tools.ocr")

# Try to import pytesseract at module-load. A missing dep is *not* fatal.
try:  # pragma: no cover - import only
    import pytesseract  # type: ignore[import-untyped]
    from PIL import Image  # type: ignore[import-untyped]

    _HAS_TESSERACT = True
except Exception:  # noqa: BLE001 - broad: PIL or tesseract may be absent
    pytesseract = None  # type: ignore[assignment]
    Image = None  # type: ignore[assignment]
    _HAS_TESSERACT = False


# 10 MB hard limit — anything above this is rejected before OCR.
MAX_FILE_BYTES = 10 * 1024 * 1024

# Default alert JSONL location. Override via env var when needed.
_DEFAULT_ALERT_DIR = Path(__file__).resolve().parents[3] / "logs"


def _alert_dir() -> Path:
    base = os.environ.get("TRACE_LOG_DIR")
    if base:
        return Path(base)
    return _DEFAULT_ALERT_DIR


_MOCK_OCR_TEXT = (
    "[OCR-MOCK] 系统截图：HIS 价表同步失败，请协助核对\n"
    "[OCR-MOCK] 张工 ext-1234 / 2026-10-14 09:12"
)


def _file_hash(path: Path | None, raw_bytes: bytes | None) -> str:
    """Return a short, stable SHA-256 hex (24 chars) for a file path or
    raw bytes. Identical content yields identical hashes; the truncation
    is enough for the audit/dedupe use cases (collisions at 24 hex chars
    are negligible at expected volumes)."""

    h = hashlib.sha256()
    if path is not None:
        with open(path, "rb") as fh:
            for chunk in iter(lambda: fh.read(64 * 1024), b""):
                h.update(chunk)
    elif raw_bytes is not None:
        h.update(raw_bytes)
    return h.hexdigest()[:24]


def _write_ocr_alert(
    *,
    file_hash: str,
    reason: str,
    size_bytes: int | None,
    path_str: str | None,
) -> Path:
    """Append a structured alert line for OCR edge events.

    Returns the JSONL path written to. Failures here are logged and
    swallowed — the OCR tool never raises from a logging-side miss.
    """

    target_dir = _alert_dir()
    try:
        target_dir.mkdir(parents=True, exist_ok=True)
    except Exception as exc:  # noqa: BLE001
        log.warning("ocr alert dir mkdir failed: %s", exc)
        return target_dir / "ocr_alerts_unwritable.jsonl"

    day = time.strftime("%Y-%m-%d", time.localtime())
    path = target_dir / f"ocr_alerts_{day}.jsonl"
    payload = {
        "ts": time.strftime("%Y-%m-%dT%H:%M:%S", time.localtime()),
        "kind": "ocr.alert",
        "reason": reason,
        "file_hash": file_hash,
        "size_bytes": size_bytes,
        "path": path_str,
    }
    try:
        with open(path, "a", encoding="utf-8") as fh:
            fh.write(json.dumps(payload, ensure_ascii=False) + "\n")
            fh.flush()
    except Exception as exc:  # noqa: BLE001
        log.warning("ocr alert write failed: %s", exc)
    return path


class OcrTool(BaseTool):
    """Run OCR on a screenshot path; degrade to mock when no backend."""

    name = "ocr"
    requires_llm = False

    # ----------------------------------------------------------- public API

    def is_enabled(self, env=None) -> bool:
        # Always "enabled" — the mock path is the degraded fallback.
        return True

    def run(self, input: Any) -> tuple[dict[str, Any], ToolMetadata]:
        """Run OCR on ``input`` (a path or bytes).

        ``input`` may be a ``str``/``Path`` (file path) or ``bytes``
        (raw image data). The return is one of:

        * Success — ``({"text": str, "confidence": float, "engine":
          "tesseract"}, metadata with status="ok")``
        * Tesseract missing — ``({"text": "", "degraded": True, "reason":
          "tesseract_unavailable", "file_hash": str}, metadata
          status="degraded", degraded=True)``
        * Oversized — ``({"text": "", "degraded": True, "reason":
          "oversized", "file_hash": str, "size_bytes": int}, metadata
          status="error", degraded=True)``
        * Tesseract error — mock fallback with ``reason="tesseract_error"``
        * Mock fallback (no tesseract installed) — ``({"text": <mock>,
          "engine": "mock"}, metadata status="degraded")``
        """

        tool_call_id, start = self._start(intent="ticket.ocr")

        path, raw_bytes = self._resolve_input(input)
        if path is None and raw_bytes is None:
            return (
                {"text": "", "confidence": 0.0, "engine": "none"},
                self._finish(
                    tool_call_id, start,
                    status="error", degraded=True,
                    fallback_chain=["ocr.mock"],
                    intent="ticket.ocr",
                    extras={"error": "no_input"},
                ),
            )

        # ----------------------------------------------------------------
        # Edge 1: oversized image — reject before tesseract starts.
        # ----------------------------------------------------------------
        size_bytes: int | None = None
        if path is not None:
            try:
                size_bytes = path.stat().st_size
            except OSError:
                size_bytes = None
        elif raw_bytes is not None:
            size_bytes = len(raw_bytes)

        if size_bytes is not None and size_bytes > MAX_FILE_BYTES:
            file_hash = _file_hash(path, raw_bytes)
            _write_ocr_alert(
                file_hash=file_hash,
                reason="oversized",
                size_bytes=size_bytes,
                path_str=str(path) if path else None,
            )
            return (
                {
                    "text": "",
                    "degraded": True,
                    "reason": "oversized",
                    "file_hash": file_hash,
                    "size_bytes": size_bytes,
                },
                self._finish(
                    tool_call_id, start,
                    status="error", degraded=True,
                    fallback_chain=["ocr.rejected.oversized"],
                    intent="ticket.ocr",
                    extras={
                        "path": str(path) if path else None,
                        "size_bytes": size_bytes,
                        "max_bytes": MAX_FILE_BYTES,
                    },
                ),
            )

        # ----------------------------------------------------------------
        # Edge 2: tesseract missing — degrade with file_hash + reason.
        # ----------------------------------------------------------------
        if not _HAS_TESSERACT:
            file_hash = _file_hash(path, raw_bytes)
            _write_ocr_alert(
                file_hash=file_hash,
                reason="tesseract_unavailable",
                size_bytes=size_bytes,
                path_str=str(path) if path else None,
            )
            return (
                {
                    "text": "",
                    "confidence": 0.0,
                    "engine": "none",
                    "degraded": True,
                    "reason": "tesseract_unavailable",
                    "file_hash": file_hash,
                },
                self._finish(
                    tool_call_id, start,
                    status="degraded", degraded=True,
                    fallback_chain=["ocr.tesseract_unavailable"],
                    intent="ticket.ocr",
                    extras={"path": str(path) if path else None, "error": "pytesseract not installed"},
                ),
            )

        # ----------------------------------------------------------------
        # Normal path: tesseract installed. Try the call, catch
        # TesseractNotFoundError (binary not on PATH even though the
        # Python module is importable) vs generic tesseract errors.
        # ----------------------------------------------------------------
        try:
            text, confidence = self._run_tesseract(path, raw_bytes)
            return (
                {"text": text, "confidence": confidence, "engine": "tesseract"},
                self._finish(
                    tool_call_id, start,
                    status="ok", degraded=False,
                    fallback_chain=["ocr.tesseract"],
                    intent="ticket.ocr",
                    extras={"path": str(path) if path else None},
                ),
            )
        except _TESSERACT_NOT_FOUND_ERRORS as exc:
            file_hash = _file_hash(path, raw_bytes)
            _write_ocr_alert(
                file_hash=file_hash,
                reason="tesseract_unavailable",
                size_bytes=size_bytes,
                path_str=str(path) if path else None,
            )
            return (
                {
                    "text": "",
                    "confidence": 0.0,
                    "engine": "none",
                    "degraded": True,
                    "reason": "tesseract_unavailable",
                    "file_hash": file_hash,
                },
                self._finish(
                    tool_call_id, start,
                    status="degraded", degraded=True,
                    fallback_chain=["ocr.tesseract_unavailable"],
                    intent="ticket.ocr",
                    extras={
                        "path": str(path) if path else None,
                        "error": f"{type(exc).__name__}: {exc}",
                    },
                ),
            )
        except Exception as exc:  # noqa: BLE001 - tesseract runtime error
            # Other tesseract errors (corrupted image, encoding, etc.) —
            # fall through to the mock engine with a marker.
            file_hash = _file_hash(path, raw_bytes)
            return (
                {
                    "text": _MOCK_OCR_TEXT,
                    "confidence": 0.0,
                    "engine": "mock",
                    "degraded": True,
                    "reason": "tesseract_error",
                    "file_hash": file_hash,
                },
                self._finish(
                    tool_call_id, start,
                    status="degraded", degraded=True,
                    fallback_chain=["ocr.tesseract", "ocr.mock"],
                    intent="ticket.ocr",
                    extras={
                        "path": str(path) if path else None,
                        "error": f"{type(exc).__name__}: {exc}",
                    },
                ),
            )

    # ----------------------------------------------------------- internals

    @staticmethod
    def _resolve_input(input: Any) -> tuple[Path | None, bytes | None]:
        if isinstance(input, (str, Path)):
            p = Path(input)
            if p.exists() and p.is_file():
                return p, None
            return None, None
        if isinstance(input, (bytes, bytearray)):
            return None, bytes(input)
        return None, None

    @staticmethod
    def _run_tesseract(path: Path | None, raw_bytes: bytes | None) -> tuple[str, float]:
        if pytesseract is None or Image is None:
            raise RuntimeError("pytesseract unavailable")
        if path is not None:
            image = Image.open(path)
        else:
            from io import BytesIO

            image = Image.open(BytesIO(raw_bytes or b""))
        text = pytesseract.image_to_string(image, lang="chi_sim+eng")
        # Best-effort confidence: mean of ``image_to_data`` confidences.
        try:
            data = pytesseract.image_to_data(image, output_type=pytesseract.Output.DICT)
            confs = [int(c) for c in data.get("conf", []) if c not in ("-1", "", -1)]
            confidence = (sum(confs) / len(confs) / 100.0) if confs else 0.0
        except Exception:  # noqa: BLE001
            confidence = 0.0
        return text.strip(), round(float(confidence), 3)


# Build a tuple of exception classes to treat as "tesseract not available".
# ``pytesseract.pytesseract.TesseractNotFoundError`` is a subclass of
# ``RuntimeError``; on systems where the binding is missing the class
# itself is unavailable, so we resolve it lazily.
def _build_tesseract_not_found_errors() -> tuple[type[BaseException], ...]:
    classes: list[type[BaseException]] = []
    if pytesseract is not None:
        # Try the canonical name first; fall back to a string-based
        # class lookup for the older spelling.
        candidate = getattr(pytesseract, "TesseractNotFoundError", None)
        if isinstance(candidate, type) and issubclass(candidate, BaseException):
            classes.append(candidate)
        module = getattr(pytesseract, "pytesseract", None)
        if module is not None:
            candidate2 = getattr(module, "TesseractNotFoundError", None)
            if isinstance(candidate2, type) and issubclass(candidate2, BaseException):
                classes.append(candidate2)
    # Always include the platform-agnostic runtime miss as a fallback.
    if not any(issubclass(RuntimeError, c) for c in classes):
        classes.append(RuntimeError)
    # Deduplicate.
    seen: set[type[BaseException]] = set()
    out: list[type[BaseException]] = []
    for c in classes:
        if c not in seen:
            seen.add(c)
            out.append(c)
    return tuple(out)


_TESSERACT_NOT_FOUND_ERRORS = _build_tesseract_not_found_errors()


__all__ = ["OcrTool", "MAX_FILE_BYTES", "_file_hash", "_write_ocr_alert"]
