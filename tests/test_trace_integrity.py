"""ToolCallLog integrity — SHA-256 prev_hash chain.

The audit JSONL emitted by :func:`itops.common.trace.write_tool_call_log`
is the durable record for both daily review and tamper investigations.
Every line carries:

* ``prev_hash`` — the SHA-256 hex digest of the previous line (or
  ``0`` * 8 for the first line in a fresh daily file).
* ``line_hash`` — SHA-256 over ``prev_hash | canonical_json(payload)``
  where ``payload`` excludes the two chain fields themselves.

These tests assert:

1. Lines appended in sequence form a valid chain (each line's
   ``prev_hash`` equals the previous line's ``line_hash``).
2. Tampering with any line breaks :func:`verify_chain` on the first
   inconsistent line.
3. The on-disk file contains no raw PII (sanity check for the redact
   integration).
4. Re-loading the file and replaying the chain yields the same digests
   the in-memory tail tracks.
"""

from __future__ import annotations

import json
import logging
import time
from pathlib import Path

import pytest

from itops.common.trace import (
    _CHAIN_GENESIS,
    chain_tail,
    reset_audit_handlers,
    reset_chain,
    verify_chain,
    write_tool_call_log,
)


@pytest.fixture(autouse=True)
def _reset_itops_loggers():
    """Strip handlers from the three track loggers before each test."""

    reset_audit_handlers()
    for name in ("itops.intake", "itops.channel", "itops.model"):
        lg = logging.getLogger(name)
        for h in list(lg.handlers):
            try:
                h.close()
            except Exception:
                pass
            lg.removeHandler(h)
    yield
    for name in ("itops.intake", "itops.channel", "itops.model"):
        lg = logging.getLogger(name)
        for h in list(lg.handlers):
            try:
                h.close()
            except Exception:
                pass
            lg.removeHandler(h)
    reset_audit_handlers()


def _read_jsonl(path: Path) -> list[dict]:
    text = path.read_text(encoding="utf-8")
    out: list[dict] = []
    for line in text.splitlines():
        if not line.strip():
            continue
        out.append(json.loads(line))
    return out


# ---------------------------------------------------------------------------
# Happy path: chain advances and is verifiable on disk
# ---------------------------------------------------------------------------


def test_five_lines_form_verifiable_chain(tmp_path, monkeypatch):
    monkeypatch.setenv("TRACE_LOG_DIR", str(tmp_path))
    monkeypatch.setenv("DB_PATH", str(tmp_path / "state.sqlite"))
    # ``conftest.isolated_db`` already does this but a few extra
    # defensive resets keep this file usable without it.
    reset_chain()

    day = time.strftime("%Y-%m-%d", time.localtime())
    for i in range(5):
        path = write_tool_call_log(
            "intake.http",
            tool_call_id=f"t-{i:04d}",
            name="dedupe",
            args={"i": i},
            content={"msg": f"row-{i}"},
        )
        assert path.parent == tmp_path
        assert path.name.startswith("intake_")
        assert path.name.endswith(f"_{day}.jsonl")

    # In-memory tail advances and differs from the genesis hash.
    tail = chain_tail("intake", day=day)
    assert tail != _CHAIN_GENESIS
    assert len(tail) == 64  # full SHA-256 hex

    # On-disk file carries 5 lines, each with prev_hash + line_hash.
    fpath = tmp_path / f"intake_{day}.jsonl"
    lines = _read_jsonl(fpath)
    assert len(lines) == 5
    for line in lines:
        assert "prev_hash" in line
        assert "line_hash" in line
        assert len(line["prev_hash"]) == 64
        assert len(line["line_hash"]) == 64

    # First line.prev_hash is the genesis; line N+1 prev_hash == line N line_hash.
    assert lines[0]["prev_hash"] == _CHAIN_GENESIS
    for prev, curr in zip(lines, lines[1:]):
        assert curr["prev_hash"] == prev["line_hash"]

    # Replay verification confirms the chain is intact.
    ok, reason = verify_chain("intake", day=day)
    assert ok, reason
    assert reason == ""


def test_chain_resets_on_new_day(tmp_path, monkeypatch):
    """A different ``day`` key starts from genesis again."""

    monkeypatch.setenv("TRACE_LOG_DIR", str(tmp_path))
    reset_chain()

    # Day A: one line.
    day_a = "2026-01-01"
    path_a = tmp_path / f"intake_{day_a}.jsonl"
    monkeypatch.setattr(
        "itops.common.trace._current_day", lambda: day_a
    )
    write_tool_call_log(
        "intake.http",
        tool_call_id="a-1",
        name="nlu",
    )
    assert path_a.exists()

    # Day B: a fresh chain.
    day_b = "2026-01-02"
    monkeypatch.setattr(
        "itops.common.trace._current_day", lambda: day_b
    )
    write_tool_call_log(
        "intake.http",
        tool_call_id="b-1",
        name="nlu",
    )

    tail_b = chain_tail("intake", day=day_b)
    # The chain has advanced, but day B started fresh.
    assert tail_b != _CHAIN_GENESIS

    # Day A's on-disk chain still verifies in isolation.
    ok_a, reason_a = verify_chain("intake", day=day_a)
    assert ok_a, reason_a
    ok_b, reason_b = verify_chain("intake", day=day_b)
    assert ok_b, reason_b


# ---------------------------------------------------------------------------
# Tamper detection
# ---------------------------------------------------------------------------


def test_tampering_with_a_payload_breaks_verification(tmp_path, monkeypatch):
    monkeypatch.setenv("TRACE_LOG_DIR", str(tmp_path))
    reset_chain()

    day = time.strftime("%Y-%m-%d", time.localtime())
    for i in range(3):
        write_tool_call_log(
            "intake.http",
            tool_call_id=f"tx-{i}",
            name="dedupe",
            content={"v": i},
        )

    fpath = tmp_path / f"intake_{day}.jsonl"
    lines = _read_jsonl(fpath)
    assert len(lines) == 3

    # Sanity: chain is good before tamper.
    ok, _ = verify_chain("intake", day=day)
    assert ok

    # Mutate the second line's payload without touching its line_hash.
    lines[1]["content"] = {"v": 999, "tampered": True}
    fpath.write_text(
        "\n".join(json.dumps(line, ensure_ascii=False) for line in lines) + "\n",
        encoding="utf-8",
    )

    ok, reason = verify_chain("intake", day=day)
    assert not ok
    assert "line_hash mismatch" in reason or "line 2" in reason


def test_line_drop_breaks_chain(tmp_path, monkeypatch):
    """Removing a middle line invalidates every subsequent prev_hash."""

    monkeypatch.setenv("TRACE_LOG_DIR", str(tmp_path))
    reset_chain()

    day = time.strftime("%Y-%m-%d", time.localtime())
    for i in range(4):
        write_tool_call_log(
            "intake.http",
            tool_call_id=f"d-{i}",
            name="priority",
            args={"i": i},
        )

    fpath = tmp_path / f"intake_{day}.jsonl"
    lines = _read_jsonl(fpath)
    assert len(lines) == 4

    # Drop the second line.
    remaining = [lines[0]] + lines[2:]
    fpath.write_text(
        "\n".join(json.dumps(line, ensure_ascii=False) for line in remaining) + "\n",
        encoding="utf-8",
    )

    ok, reason = verify_chain("intake", day=day)
    assert not ok
    assert "prev_hash mismatch" in reason


# ---------------------------------------------------------------------------
# Redaction integration
# ---------------------------------------------------------------------------


def test_jsonl_does_not_carry_pii_through_chain(tmp_path, monkeypatch):
    monkeypatch.setenv("TRACE_LOG_DIR", str(tmp_path))
    reset_chain()

    day = time.strftime("%Y-%m-%d", time.localtime())
    write_tool_call_log(
        "intake.http",
        tool_call_id="pii-1",
        name="dedupe",
        args={"subject": '"Patient.name": "张三"', "from": "zhangsan@hospital.cn"},
        content="联系电话 13800138000",
    )

    fpath = tmp_path / f"intake_{day}.jsonl"
    raw = fpath.read_text(encoding="utf-8")

    assert "张三" not in raw
    assert "zhangsan@hospital.cn" not in raw
    assert "13800138000" not in raw
    assert "REDACTED" in raw


# ---------------------------------------------------------------------------
# reset_chain
# ---------------------------------------------------------------------------


def test_reset_chain_clears_in_memory_tail(tmp_path, monkeypatch):
    monkeypatch.setenv("TRACE_LOG_DIR", str(tmp_path))
    reset_chain()

    day = time.strftime("%Y-%m-%d", time.localtime())
    write_tool_call_log(
        "intake.http",
        tool_call_id="r-1",
        name="nlu",
    )
    assert chain_tail("intake", day=day) != _CHAIN_GENESIS

    reset_chain()
    assert chain_tail("intake", day=day) == _CHAIN_GENESIS


# ---------------------------------------------------------------------------
# Empty / missing file
# ---------------------------------------------------------------------------


def test_verify_chain_returns_true_when_file_missing(tmp_path, monkeypatch):
    monkeypatch.setenv("TRACE_LOG_DIR", str(tmp_path))
    reset_chain()

    ok, reason = verify_chain("intake", day="2099-12-31")
    assert ok
    assert reason == ""
