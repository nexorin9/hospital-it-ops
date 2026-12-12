"""Three-track JSONL logging + daily midnight rotation.

The on-disk contract verified here is:

* ``setup_logging(track)`` returns a :class:`logging.Logger` and writes
  one JSON object per line.
* The three tracks (``intake`` / ``channel`` / ``model``) are independent
  and each owns its own daily file.
* Forcing a :class:`TimedRotatingFileHandler` rollover creates a new
  dated file and leaves the original lines in the rotated copy.
* :func:`setup_logging` is idempotent — a second call does not stack
  handlers.
* Every emitted line round-trips through :func:`json.loads`.
* :func:`itops.common.trace.write_tool_call_log` routes its payload
  through the rotating handler and lands in the right track.
"""

from __future__ import annotations

import json
import logging
from logging.handlers import TimedRotatingFileHandler
from pathlib import Path

import pytest

from itops.common.logging import (
    LOG_DIR,
    JsonLineFormatter,
    _track_for,
    setup_logging,
)
from itops.common.trace import write_tool_call_log


# ---------------------------------------------------------------------------
# Pytest fixtures
# ---------------------------------------------------------------------------


@pytest.fixture(autouse=True)
def _reset_itops_loggers():
    """Strip handlers from the three track loggers before each test.

    The track loggers are module-level singletons; without a fresh start
    a previous test's rotating handler pointing at a stale
    ``tmp_path/logs`` would survive into this test and accumulate.
    """

    for name in ("itops.intake", "itops.channel", "itops.model"):
        lg = logging.getLogger(name)
        for h in list(lg.handlers):
            try:
                h.close()
            except Exception:
                pass
            lg.removeHandler(h)
    yield
    # Tear down after the test too so the next test starts clean even
    # if the test raised mid-way.
    for name in ("itops.intake", "itops.channel", "itops.model"):
        lg = logging.getLogger(name)
        for h in list(lg.handlers):
            try:
                h.close()
            except Exception:
                pass
            lg.removeHandler(h)


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------


def _read_jsonl(path: Path) -> list[dict]:
    """Parse a JSONL file into a list of dicts; ignores blank lines."""

    text = path.read_text(encoding="utf-8")
    out: list[dict] = []
    for line in text.splitlines():
        if not line.strip():
            continue
        out.append(json.loads(line))
    return out


def _emit(log, intent: str, *, tool_call_id: str, name: str, args=None, content=None, **extra) -> None:
    """Emit one audit line through a track logger, dict-as-message path."""

    payload = {
        "intent": intent,
        "tool_call_id": tool_call_id,
        "name": name,
        "args": args if args is not None else "",
        "content": content if content is not None else "",
    }
    payload.update(extra)
    log.info(payload)


# ---------------------------------------------------------------------------
# 1. setup_logging writes JSONL with the spec'd envelope
# ---------------------------------------------------------------------------


def test_setup_logging_writes_jsonl_with_envelope(tmp_path):
    """A track logger must emit one JSON object per line with the schema
    fields the audit pipeline expects: ts / level / intent / tool_call_id /
    name / args / content."""

    log = setup_logging("intake", log_dir=tmp_path)
    _emit(log, "intake.http", tool_call_id="t-1", name="nlu", args={"k": "v"}, content="ok", latency_ms=10)
    _emit(log, "intake.http", tool_call_id="t-2", name="dedupe", args=[1, 2], content="x", latency_ms=11)

    files = sorted(p for p in tmp_path.glob("intake*.jsonl"))
    assert files, "expected at least one daily file"
    rows = _read_jsonl(files[0])
    assert len(rows) == 2
    for r in rows:
        assert r["intent"] == "intake.http"
        assert r["level"] == "INFO"
        assert r["tool_call_id"] in {"t-1", "t-2"}
        assert r["name"] in {"nlu", "dedupe"}
        assert "ts" in r and r["ts"]
    assert rows[0]["tool_call_id"] == "t-1"
    assert rows[0]["args"] == {"k": "v"}
    assert rows[0]["content"] == "ok"
    assert rows[1]["tool_call_id"] == "t-2"
    assert rows[1]["args"] == [1, 2]


# ---------------------------------------------------------------------------
# 2. Three tracks each own their own file
# ---------------------------------------------------------------------------


def test_setup_logging_three_tracks_are_independent(tmp_path):
    """intake / channel / model must each own a daily file; lines never
    cross tracks."""

    for track, intent in (
        ("intake", "intake.http"),
        ("channel", "channel.fhir"),
        ("model", "model.gateway"),
    ):
        log = setup_logging(track, log_dir=tmp_path)
        _emit(log, intent, tool_call_id=f"{track}-1", name="probe", args={"x": 1}, content="ok")

    for track in ("intake", "channel", "model"):
        files = list(tmp_path.glob(f"{track}*.jsonl"))
        assert files, f"missing {track} track file in {tmp_path}"
        rows = _read_jsonl(files[0])
        # Every line in this file's payload must match the track prefix
        for r in rows:
            assert r["intent"].startswith(track), (
                f"line leaked across tracks in {track} file: {r}"
            )
        # And the file should have a row carrying the smoke-test id
        assert any(r["tool_call_id"] == f"{track}-1" for r in rows), (
            f"expected smoke-test row in {track} file: {rows}"
        )


# ---------------------------------------------------------------------------
# 3. Cross-date rollover creates a new dated file
# ---------------------------------------------------------------------------


def test_setup_logging_cross_date_creates_new_file(tmp_path):
    """A forced rollover (simulating the midnight boundary) must move the
    current file to ``<track>_<YYYY-MM-DD>.jsonl`` and start a fresh
    ``<track>.jsonl``."""

    log = setup_logging("intake", log_dir=tmp_path)
    _emit(log, "intake.http", tool_call_id="day-1", name="x", args="", content="")

    # Pre-rollover state: only the active file exists
    before = sorted(p.name for p in tmp_path.glob("intake*.jsonl"))
    assert before == ["intake.jsonl"], f"unexpected initial files: {before}"

    # Force the handler to rotate; doRollover renames intake.jsonl to
    # intake_<YYYY-MM-DD>.jsonl via our namer callback and opens a new
    # intake.jsonl.
    handler = next(h for h in log.handlers if isinstance(h, TimedRotatingFileHandler))
    handler.doRollover()

    _emit(log, "intake.http", tool_call_id="day-2", name="x", args="", content="")

    after = sorted(p.name for p in tmp_path.glob("intake*.jsonl"))
    assert len(after) >= 2, f"expected ≥2 files after rollover, got {after}"
    dated = [n for n in after if n != "intake.jsonl"]
    assert dated, f"expected at least one dated file after rollover, got {after}"
    # The dated file matches the ``<track>_<YYYY-MM-DD>.jsonl`` pattern
    assert all(name.startswith("intake_") and name.endswith(".jsonl") for name in dated), dated

    # The pre-rollover line is in the dated file, the post-rollover line
    # is in the active file.
    active = _read_jsonl(tmp_path / "intake.jsonl")
    assert [r["tool_call_id"] for r in active] == ["day-2"]
    dated_rows: list[str] = []
    for name in dated:
        dated_rows.extend(r["tool_call_id"] for r in _read_jsonl(tmp_path / name))
    assert "day-1" in dated_rows


# ---------------------------------------------------------------------------
# 4. setup_logging is idempotent
# ---------------------------------------------------------------------------


def test_setup_logging_idempotent(tmp_path):
    """A second call must not stack handlers; the same logger instance is
    returned both times."""

    log1 = setup_logging("channel", log_dir=tmp_path)
    log2 = setup_logging("channel", log_dir=tmp_path)
    assert log1 is log2
    rotating = [h for h in log2.handlers if isinstance(h, TimedRotatingFileHandler)]
    assert len(rotating) == 1, f"expected one rotating handler, got {rotating}"


def test_setup_logging_idempotent_different_dirs_does_not_share(tmp_path):
    """A second call with a different log_dir must NOT reuse the handler
    from the first dir; otherwise the first dir would silently miss
    emissions after the test reconfigured."""

    dir_a = tmp_path / "a"
    dir_b = tmp_path / "b"
    log_a = setup_logging("model", log_dir=dir_a)
    log_b = setup_logging("model", log_dir=dir_b)
    # Same logger name, different handlers
    handler_paths = {
        Path(h.baseFilename).parent.resolve()
        for h in log_b.handlers
        if isinstance(h, TimedRotatingFileHandler)
    }
    assert dir_a.resolve() in handler_paths or dir_b.resolve() in handler_paths
    # The new dir must be the active one for log_b
    assert any(Path(h.baseFilename).parent.resolve() == dir_b.resolve() for h in log_b.handlers
               if isinstance(h, TimedRotatingFileHandler))


# ---------------------------------------------------------------------------
# 5. End-to-end via write_tool_call_log
# ---------------------------------------------------------------------------


def test_write_tool_call_log_uses_rotating_handler(tmp_path):
    """write_tool_call_log should route the audit payload through the
    track's rotating file, not the legacy per-intent file."""

    # conftest sets TRACE_LOG_DIR=tmp_path/logs for every test
    write_tool_call_log(
        "intake.http",
        tool_call_id="abc-1",
        name="nlu",
        args={"k": "v"},
        content="ok",
        latency_ms=42,
        status="ok",
    )
    write_tool_call_log(
        "channel.fhir",
        tool_call_id="chan-1",
        name="fhir_probe",
        args="",
        content="pong",
        latency_ms=7,
    )
    write_tool_call_log(
        "model.gateway",
        tool_call_id="model-1",
        name="llm_call",
        args={"prompt": "summarise ticket"},
        content="done",
        latency_ms=200,
    )

    log_dir = tmp_path / "logs"
    # The active file is ``<track>.jsonl``; after a midnight rollover the
    # daily file becomes ``<track>_<YYYY-MM-DD>.jsonl``. The glob matches
    # both.
    intake_files = list(log_dir.glob("intake*.jsonl"))
    channel_files = list(log_dir.glob("channel*.jsonl"))
    model_files = list(log_dir.glob("model*.jsonl"))
    assert intake_files, f"missing intake track in {log_dir}"
    assert channel_files, f"missing channel track in {log_dir}"
    assert model_files, f"missing model track in {log_dir}"

    intake_rows: list[dict] = []
    for f in intake_files:
        intake_rows.extend(_read_jsonl(f))
    channel_rows: list[dict] = []
    for f in channel_files:
        channel_rows.extend(_read_jsonl(f))
    model_rows: list[dict] = []
    for f in model_files:
        model_rows.extend(_read_jsonl(f))

    assert any(r.get("tool_call_id") == "abc-1" and r.get("name") == "nlu" for r in intake_rows), intake_rows
    assert any(r.get("tool_call_id") == "chan-1" for r in channel_rows), channel_rows
    assert any(r.get("tool_call_id") == "model-1" and r.get("name") == "llm_call" for r in model_rows), model_rows


def test_write_tool_call_log_ticket_dedupe_routes_to_intake(tmp_path):
    """Legacy call sites use ``ticket.*`` intents. The track router must
    fall back to ``intake`` for any non-(channel|model) top-level so the
    P1 audit trail keeps working."""

    write_tool_call_log(
        "ticket.dedupe",
        tool_call_id="td-1",
        name="dedupe",
        args={"attempt": 1},
        content={"is_duplicate": False},
    )
    log_dir = tmp_path / "logs"
    files = list(log_dir.glob("intake*.jsonl"))
    assert files, f"ticket.* should land in intake track; got {list(log_dir.iterdir())}"
    rows: list[dict] = []
    for f in files:
        rows.extend(_read_jsonl(f))
    assert any(r.get("tool_call_id") == "td-1" and r.get("intent") == "ticket.dedupe" for r in rows)


# ---------------------------------------------------------------------------
# 6. JsonLineFormatter parseability + track routing
# ---------------------------------------------------------------------------


def test_json_lines_round_trip(tmp_path):
    """Every emitted line must be a single JSON object parseable by
    :func:`json.loads`."""

    log = setup_logging("channel", log_dir=tmp_path)
    _emit(log, "channel.fhir", tool_call_id="c-1", name="probe", args={"x": 1}, content={"y": 2})
    # Also exercise the string-message envelope branch
    log.warning("reconnect failed", extra={"intent": "channel.fhir", "tool_call_id": "c-2"})

    files = list(tmp_path.glob("channel*.jsonl"))
    assert files
    text = files[0].read_text(encoding="utf-8")
    lines = [ln for ln in text.splitlines() if ln.strip()]
    assert len(lines) == 2
    for line in lines:
        obj = json.loads(line)
        assert isinstance(obj, dict)
        assert "ts" in obj and obj["ts"]
        assert "level" in obj
        assert "intent" in obj


def test_track_for_routes_dotted_intent():
    """Direct unit test of the track-routing helper."""

    assert _track_for("intake.http") == "intake"
    assert _track_for("channel.fhir") == "channel"
    assert _track_for("model.gateway") == "model"
    assert _track_for("ticket.dedupe") == "intake"
    assert _track_for("vendor.parse") == "intake"
    assert _track_for("") == "intake"
    # Unknown top-level falls back to the intake track; the dotted
    # intent string is preserved inside the JSONL payload so downstream
    # tooling can still grep by intent.
    assert _track_for("weird..thing") == "intake"
    assert _track_for("unknown.subintent") == "intake"


# ---------------------------------------------------------------------------
# 7. JsonLineFormatter string-message envelope
# ---------------------------------------------------------------------------


def test_json_formatter_envelope_for_string_message():
    """When the message is a plain string, the formatter wraps the record
    in the standard envelope and merges any non-reserved ``extra=`` keys."""

    formatter = JsonLineFormatter()
    import logging

    record = logging.LogRecord(
        name="itops.intake",
        level=logging.INFO,
        pathname=__file__,
        lineno=1,
        msg="something happened",
        args=(),
        exc_info=None,
    )
    record.intent = "intake.http"
    record.tool_call_id = "abc"
    record.name = "nlu"
    record.args = {"k": "v"}
    record.content = "ok"
    line = formatter.format(record)
    obj = json.loads(line)
    assert obj["message"] == "something happened"
    assert obj["intent"] == "intake.http"
    assert obj["tool_call_id"] == "abc"
    assert obj["name"] == "nlu"
    assert obj["args"] == {"k": "v"}
    assert obj["content"] == "ok"
    assert obj["level"] == "INFO"
    assert obj["ts"]


# ---------------------------------------------------------------------------
# 8. backupCount=30 (sanity, the deleter side-effect)
# ---------------------------------------------------------------------------


def test_setup_logging_backup_count_is_30(tmp_path):
    """The rotating handler must keep 30 daily backups and roll at midnight."""

    log = setup_logging("model", log_dir=tmp_path)
    handler = next(h for h in log.handlers if isinstance(h, TimedRotatingFileHandler))
    assert handler.backupCount == 30
    assert handler.when == "MIDNIGHT"
    # ``TimedRotatingFileHandler`` normalises ``interval=1`` against the
    # selected ``when`` (one day == 86 400 s); assert on the seconds
    # form, which is what the handler actually uses.
    assert handler.interval == 86400
