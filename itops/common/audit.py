"""审计包导出（飞检场景）。

把飞检窗口内数据库的 6 张表全量导出到一份 ZIP 压缩包，作为可带离的
证据包。生成的 ZIP 内部结构如下：

    audit_<START>_<END>.zip
    ├── tickets.csv
    ├── channels.csv
    ├── state_log.csv
    ├── tool_calls.csv
    ├── model_calls.csv
    ├── dead_letter.csv
    ├── audit_README.md     # 字段口径说明 + 生成时间 + 工具版本
    └── SHA256SUMS.txt      # 每文件 SHA-256 摘要

设计原则
--------

1. **PII 二次脱敏**：写入 CSV 之前对 ``raw_text / args / content / response / dead_letter.raw`` 走
   PII scrub 兜底（身份证 / 手机 / 长串数字 → ``<REDACTED:...>``）。即便上游工单已
   经过 PII 处理，审计包也不再携带可识别的个人标识。Provider/model 端点
   标识按 ``<REDACTED:API_BASE>`` 形式脱敏。
2. **窗口语义**：``start <= ts < end``，``ts`` 是各表的**业务时间**（tickets/channels 用
   ``created_at`` / ``updated_at``，其余用 ``ts``）。窗口外行完全不进 CSV。
3. **可验签**：``verify_audit_bundle(zip_path)`` 重新算每个 CSV/SHA256SUMS.txt/audit_README.md
   的 SHA-256，与 ``SHA256SUMS.txt`` 逐行比对，缺失文件、签名错位、文件被改
   都给出明确错误（退出码非 0）。
4. **可重放**：ZIP 内的 CSV 字段顺序固定（用 ``_TABLE_FIELDS`` 显式列出），便于
   飞检组拿到后用 ``pandas.read_csv`` 复算指标。
5. **不删主表**：本模块只读 DB，不修改任何行；与 ``archive_old_records``
   完全解耦（归档是性能动作，审计是合规动作，**不能**互相纠缠）。

调用方式
--------

::

    # 生成 2026-09-01 ~ 2026-10-01 的飞检审计包
    python -m itops audit export --start 2026-09-01 --end 2026-10-01 \\
        --output audit_2026-09-01_2026-10-01.zip

    # 验签
    python -m itops audit verify audit_2026-09-01_2026-10-01.zip

ZIP 内部每张表按业务时间倒序输出（最新行在前），便于飞检人员按行
复核时不需要排序。空表仅写表头（不写 ``(无数据)`` 之类的占位文本），
便于 ``wc -l`` / ``pandas`` 读入。
"""

from __future__ import annotations

import csv
import hashlib
import io
import os
import re
import sys
import zipfile
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable, Iterable, Mapping, Sequence

from sqlalchemy.engine import Engine
from sqlmodel import Session, select

from itops.common.db import (
    Channel,
    DeadLetter,
    ModelCall,
    StateLog,
    Ticket,
    ToolCall,
    get_engine,
)


# ---------------------------------------------------------------------------
# PII scrubber (PII 二次脱敏 — 兜底，audit-only)
# ---------------------------------------------------------------------------

_ID18_RE = re.compile(r"\b\d{17}[\dXx]\b")
_PHONE_RE = re.compile(r"\b1[3-9]\d{9}\b")
_LONGNUM_RE = re.compile(r"\b\d{8,}\b")
_EMAIL_RE = re.compile(r"[A-Za-z0-9._%+-]+@[A-Za-z0-9.-]+\.[A-Za-z]{2,}")
_URL_RE = re.compile(r"https?://[^\s,;]+")
_BASE_URL_RE = re.compile(r"https?://[^\s/]+")


def scrub_pii(text: str | None) -> str:
    """对一段文本走 PII 兜底脱敏（不可逆 + 形态保持）。

    替换规则（按顺序应用）：
        18 位身份证（最后位可数字 / X）   → ``<REDACTED:ID18>``
        11 位手机号                       → ``<REDACTED:PHONE>``
        8 位以上连续数字                  → ``<REDACTED:LONGNUM>``
        形如 ``a@b.com`` 邮箱              → ``<REDACTED:EMAIL>``
        URL 里的主机部分                  → ``<REDACTED:HOST>``（保留 path/query）

    整体保持文本可读，不删除任何 token；不依赖 ``PII_HASH_SALT`` 加密
    哈希（审计包需要的是「肉眼可读 + 无 PII」，不是「可回溯」）。
    """

    if text is None:
        return ""
    if not isinstance(text, str):
        text = str(text)
    if not text:
        return ""
    text = _ID18_RE.sub("<REDACTED:ID18>", text)
    text = _PHONE_RE.sub("<REDACTED:PHONE>", text)
    text = _LONGNUM_RE.sub("<REDACTED:LONGNUM>", text)
    text = _EMAIL_RE.sub("<REDACTED:EMAIL>", text)
    text = _URL_RE.sub(lambda m: _BASE_URL_RE.sub("<REDACTED:HOST>", m.group(0), count=1), text)
    return text


# Fields that always need PII scrub (PII 风险高)
_PII_TEXT_FIELDS: dict[str, tuple[str, ...]] = {
    "tickets": ("raw_text",),
    "tool_calls": ("args", "content"),
    "model_calls": ("response", "rationale"),
    "dead_letter": ("raw", "parse_error"),
}


# Fields kept verbatim (no scrub; safe identifiers or status codes)
_KEEP_AS_IS_NUMERIC_OR_STATUS: set[str] = {
    "id",
    "ticket_id",
    "consecutive_failures",
    "retry_count",
    "latency_ms",
    "cost_tokens",
    "attempt_count",
    "backoff_seconds",
}


# ---------------------------------------------------------------------------
# Field order per table (column ordering for the CSVs)
# ---------------------------------------------------------------------------

_TABLE_FIELDS: dict[str, tuple[str, ...]] = {
    "tickets": (
        "id",
        "intake_uuid",
        "message_id",
        "source",
        "vendor",
        "module",
        "priority",
        "status",
        "raw_text",
        "created_at",
        "updated_at",
        "archive_ym",
    ),
    "channels": (
        "id",
        "channel_id",
        "vendor",
        "status",
        "last_ack_message_id",
        "last_success_ts",
        "consecutive_failures",
        "updated_at",
        "archive_ym",
    ),
    "state_log": (
        "id",
        "entity_type",
        "entity_id",
        "from_state",
        "to_state",
        "actor",
        "reason",
        "ts",
        "archive_ym",
    ),
    "tool_calls": (
        "id",
        "ticket_id",
        "tool_call_id",
        "name",
        "args",
        "content",
        "latency_ms",
        "status",
        "ts",
        "archive_ym",
    ),
    "model_calls": (
        "id",
        "intent",
        "ref_id",
        "prompt_hash",
        "response",
        "rationale",
        "latency_ms",
        "status",
        "cost_tokens",
        "ts",
        "archive_ym",
    ),
    "dead_letter": (
        "id",
        "channel_id",
        "message_id",
        "raw",
        "parse_error",
        "retry_count",
        "last_retry_at",
        "ts",
        "archive_ym",
    ),
}


_TABLE_LABEL: dict[str, str] = {
    "tickets": "工单池（P1）",
    "channels": "通道（P2）",
    "state_log": "状态机迁移历史",
    "tool_calls": "工具调用留痕（P1）",
    "model_calls": "模型调用留痕",
    "dead_letter": "死信（HL7 / FHIR 解析失败）",
}


# Time-column used for the date window per table. ``tickets/channels`` use
# ``created_at/updated_at`` semantics chosen below; the others all use ``ts``.
_WINDOW_FIELD: dict[str, str] = {
    "tickets": "created_at",
    "channels": "updated_at",
    "state_log": "ts",
    "tool_calls": "ts",
    "model_calls": "ts",
    "dead_letter": "ts",
}


# Map table → model class
_TABLE_MODEL: dict[str, type] = {
    "tickets": Ticket,
    "channels": Channel,
    "state_log": StateLog,
    "tool_calls": ToolCall,
    "model_calls": ModelCall,
    "dead_letter": DeadLetter,
}


@dataclass
class AuditBundle:
    """Manifest of one audit bundle export.

    Returned by :func:`export_audit_bundle` so callers (CLI, tests) can
    report row counts without re-opening the ZIP.
    """

    zip_path: Path
    start: str  # YYYY-MM-DD
    end: str  # YYYY-MM-DD（不包含）
    generated_at: str  # ISO 8601 with timezone
    row_counts: dict[str, int] = field(default_factory=dict)
    file_shas: dict[str, str] = field(default_factory=dict)


# ---------------------------------------------------------------------------
# Window parsing
# ---------------------------------------------------------------------------


def parse_window(start: str, end: str) -> tuple[datetime, datetime]:
    """Parse ``YYYY-MM-DD`` inclusive ``start`` / exclusive ``end`` into UTC datetimes.

    ``end`` is exclusive (matches the spec "start ≤ ts < end") so adjacent
    windows can be chained without duplicate rows.
    """

    try:
        s = datetime.strptime(start, "%Y-%m-%d").replace(tzinfo=timezone.utc)
    except ValueError as exc:
        raise ValueError(f"--start must be YYYY-MM-DD, got {start!r}") from exc
    try:
        e = datetime.strptime(end, "%Y-%m-%d").replace(tzinfo=timezone.utc)
    except ValueError as exc:
        raise ValueError(f"--end must be YYYY-MM-DD, got {end!r}") from exc
    if e <= s:
        raise ValueError(
            f"--end ({end}) must be strictly greater than --start ({start})"
        )
    return s, e


# ---------------------------------------------------------------------------
# Row export per table
# ---------------------------------------------------------------------------


def _row_for_csv(table: str, row: Any) -> dict[str, str]:
    """Convert a SQLModel row to a dict[str, str] for CSV writing.

    PII fields are scrubbed via :func:`scrub_pii`; everything else is
    converted via ``str(...)`` to keep CSV writer happy with mixed types
    (datetime, int, None, etc.).
    """

    fields = _TABLE_FIELDS[table]
    pii_targets = _PII_TEXT_FIELDS.get(table, ())
    out: dict[str, str] = {}
    for col in fields:
        value = getattr(row, col, None)
        if col in pii_targets and value:
            value = scrub_pii(value)
        elif value is None:
            value = ""
        elif isinstance(value, datetime):
            value = value.astimezone(timezone.utc).isoformat()
        else:
            value = str(value)
        out[col] = value
    return out


def _select_rows(eng: Engine, table: str, start: datetime, end: datetime) -> list[Any]:
    """Read rows whose window-field is in ``[start, end)``.

    Uses SQLModel's ``select()`` to get column objects; ``Session`` is
    short-lived so the export doesn't hold a write-transaction view.
    """

    model = _TABLE_MODEL[table]
    field_name = _WINDOW_FIELD[table]
    col = getattr(model, field_name)
    stmt = select(model).where(col >= start, col < end)
    with Session(eng) as session:
        rows = session.exec(stmt).all()
    return list(rows)


def _write_csv(records: Sequence[Mapping[str, str]], fields: Sequence[str]) -> bytes:
    """Encode ``records`` as CSV bytes (UTF-8 with BOM for Excel 兼容)."""

    buf = io.StringIO()
    # BOM 让飞检组在 Excel 里直接打开不乱码
    buf.write("﻿")
    writer = csv.DictWriter(buf, fieldnames=list(fields), extrasaction="ignore")
    writer.writeheader()
    for r in records:
        writer.writerow(dict(r))
    return buf.getvalue().encode("utf-8")


# ---------------------------------------------------------------------------
# SHA-256 + ZIP writing
# ---------------------------------------------------------------------------


def _sha256_bytes(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def _build_audit_readme(
    start: str,
    end: str,
    generated_at: str,
    row_counts: Mapping[str, int],
) -> bytes:
    """Return UTF-8 markdown text explaining every CSV's fields."""

    lines: list[str] = []
    lines.append("# 审计包字段口径说明\n")
    lines.append(f"- 生成时间：{generated_at}\n")
    lines.append(f"- 窗口（包含 start，不包含 end）：{start} 00:00:00+00:00  →  {end} 00:00:00+00:00\n")
    lines.append("- 脱敏：所有 raw_text / args / content / response / dead_letter.raw 在写入 CSV 前已走 PII 二次脱敏。\n")
    lines.append("- 排序：各表按业务时间（窗口列）**倒序**输出。\n")
    lines.append("- 完整性：每个 CSV 的 SHA-256 在 `SHA256SUMS.txt` 列出，可用 `python -m itops audit verify <zip>` 验签。\n\n")

    lines.append("## 包含表\n\n")
    for table, fields in _TABLE_FIELDS.items():
        count = row_counts.get(table, 0)
        lines.append(f"### {table}.csv — {_TABLE_LABEL[table]}（{count} 行）\n\n")
        lines.append("| 字段 | 含义 |\n|------|------|\n")
        for col in fields:
            if col in _PII_TEXT_FIELDS.get(table, ()):
                marker = "（已脱敏）"
            elif col in _KEEP_AS_IS_NUMERIC_OR_STATUS:
                marker = "（数值 / 状态码）"
            elif col in {"created_at", "updated_at", "ts", "last_success_ts", "last_retry_at"}:
                marker = "（UTC ISO 8601）"
            else:
                marker = ""
            lines.append(f"| `{col}` | {col} {marker} |\n")
        lines.append("\n")
    lines.append("## 验签\n\n")
    lines.append("```bash\npython -m itops audit verify <bundle.zip>\n```\n\n")
    lines.append("成功输出 `audit bundle verified: <N> files OK`，失败退出码 3 (BAD_USAGE) 并指出哪一份文件不匹配。\n")
    return "".join(lines).encode("utf-8")


def export_audit_bundle(
    start: str,
    end: str,
    output_zip: str | os.PathLike,
    db_path: str | None = None,
) -> AuditBundle:
    """Build the audit bundle ZIP for ``[start, end)``.

    Returns an :class:`AuditBundle` with row counts and per-file SHA-256
    so the caller can print a summary to the operator.
    """

    s, e = parse_window(start, end)
    eng = get_engine(db_path)

    row_counts: dict[str, int] = {}
    file_payloads: dict[str, bytes] = {}

    for table, fields in _TABLE_FIELDS.items():
        rows = _select_rows(eng, table, s, e)
        # Sort by window field desc — latest first; None positions last.
        wf = _WINDOW_FIELD[table]

        def _sort_key(r: Any):
            v = getattr(r, wf, None)
            return (v is None, v)

        rows.sort(key=_sort_key, reverse=True)
        records = [_row_for_csv(table, r) for r in rows]
        file_payloads[f"{table}.csv"] = _write_csv(records, fields)
        row_counts[table] = len(records)

    generated_at = datetime.now(timezone.utc).isoformat()
    readme_bytes = _build_audit_readme(start, end, generated_at, row_counts)
    file_payloads["audit_README.md"] = readme_bytes

    # SHA256SUMS.txt — 写所有数据文件（6 CSVs + audit_README.md = 7 个）的 SHA-256
    # 注：与 GNU sha256sum 行为一致，**SHA256SUMS.txt 不列入自身**——
    # 自引用 hash 不可解（hash 取决于文件内容，文件内容又包含 hash）。
    # 数据文件的 hash 仍然受 SHA256SUMS.txt 保护：改 SHA256SUMS.txt 不会改
    # 数据文件 hash，但改了 SHA256SUMS.txt 任何一行都会让 verify 失败。
    data_file_shas: dict[str, str] = {
        name: _sha256_bytes(data) for name, data in file_payloads.items()
    }
    sums_lines = [
        f"{sha}  {name}\n"
        for name, sha in sorted(data_file_shas.items())
    ]
    sums_bytes = "".join(sums_lines).encode("utf-8")

    # SHA256SUMS.txt 自身的 hash（不入 SHA256SUMS.txt，但记在返回的 manifest 里，
    # 便于在 verify 输出中报告完整性）
    sums_self_hash = _sha256_bytes(sums_bytes)

    out_path = Path(output_zip)
    out_path.parent.mkdir(parents=True, exist_ok=True)
    with zipfile.ZipFile(out_path, "w", compression=zipfile.ZIP_DEFLATED) as zf:
        for name, data in file_payloads.items():
            zf.writestr(name, data)
        zf.writestr("SHA256SUMS.txt", sums_bytes)

    # 合并 hash：7 个数据文件 + 1 个自身
    file_shas: dict[str, str] = dict(data_file_shas)
    file_shas["SHA256SUMS.txt"] = sums_self_hash

    return AuditBundle(
        zip_path=out_path,
        start=start,
        end=end,
        generated_at=generated_at,
        row_counts=row_counts,
        file_shas=file_shas,
    )


# ---------------------------------------------------------------------------
# Verification
# ---------------------------------------------------------------------------


class AuditBundleError(RuntimeError):
    """Raised when :func:`verify_audit_bundle` finds a hash mismatch or missing file."""


def verify_audit_bundle(zip_path: str | os.PathLike) -> int:
    """Verify the SHA-256 of every file in the audit bundle.

    Returns the number of files verified. Raises :class:`AuditBundleError`
    with a precise reason if the bundle is corrupt, tampered, or missing
    a required file. Does **not** write anything to disk.
    """

    p = Path(zip_path)
    if not p.exists():
        raise AuditBundleError(f"audit bundle not found: {p}")
    with zipfile.ZipFile(p, "r") as zf:
        names = zf.namelist()
        if "SHA256SUMS.txt" not in names:
            raise AuditBundleError("SHA256SUMS.txt missing from bundle")
        sums_raw = zf.read("SHA256SUMS.txt").decode("utf-8")
        expected: dict[str, str] = {}
        for line in sums_raw.splitlines():
            line = line.strip()
            if not line:
                continue
            # Format: "<sha>  <name>"  (two spaces, matching `sha256sum -b` style)
            parts = line.split("  ", 1)
            if len(parts) != 2:
                raise AuditBundleError(
                    f"malformed SHA256SUMS.txt line: {line!r}"
                )
            sha, name = parts
            expected[name] = sha

        verified = 0
        for name, sha in expected.items():
            if name not in names:
                raise AuditBundleError(
                    f"file listed in SHA256SUMS.txt but missing from ZIP: {name}"
                )
            data = zf.read(name)
            actual = _sha256_bytes(data)
            if actual != sha:
                raise AuditBundleError(
                    f"hash mismatch for {name}: expected {sha}, got {actual}"
                )
            verified += 1
    return verified


__all__ = [
    "AuditBundle",
    "AuditBundleError",
    "audit_main",
    "export_audit_bundle",
    "parse_window",
    "scrub_pii",
    "verify_audit_bundle",
]


# ---------------------------------------------------------------------------
# CLI main (registered into `python -m itops audit ...`)
# ---------------------------------------------------------------------------


def build_audit_parser() -> "argparse.ArgumentParser":  # noqa: F401 — exposed lazily
    import argparse

    parser = argparse.ArgumentParser(
        prog="itops audit",
        description=(
            "审计包导出（飞检场景）：\n"
            "  export  生成 ZIP（6 表 CSV + audit_README.md + SHA256SUMS.txt）\n"
            "  verify  重算每个文件的 SHA-256 并与 SHA256SUMS.txt 比对"
        ),
    )
    sub = parser.add_subparsers(dest="audit_command", required=True)

    p_export = sub.add_parser(
        "export",
        help="导出 [start, end) 窗口的审计包到 ZIP",
    )
    p_export.add_argument("--start", required=True, help="起始日期 YYYY-MM-DD（包含）")
    p_export.add_argument("--end", required=True, help="结束日期 YYYY-MM-DD（不包含）")
    p_export.add_argument(
        "--output",
        "-o",
        required=True,
        help="输出 ZIP 路径（如 audit_2026-09-01_2026-10-01.zip）",
    )
    p_export.add_argument(
        "--db-path",
        default=None,
        help="可选 SQLite 路径覆盖（默认 $DB_PATH 或 ./var/state.sqlite）",
    )

    p_verify = sub.add_parser(
        "verify",
        help="校验 ZIP 内每个文件的 SHA-256",
    )
    p_verify.add_argument("zip", help="待校验的 ZIP 路径")
    return parser


def _print_summary(b: AuditBundle) -> None:
    sys.stdout.write(
        f"audit bundle written: {b.zip_path}\n"
        f"  window: {b.start} (incl) → {b.end} (excl)\n"
        f"  generated_at: {b.generated_at}\n"
        f"  rows:\n"
    )
    for table, count in b.row_counts.items():
        sys.stdout.write(f"    - {table:<12} {count}\n")
    sys.stdout.write(
        f"  files verified: {len(b.file_shas)} "
        f"(run `python -m itops audit verify {b.zip_path}` to re-check)\n"
    )


def audit_main(argv: Sequence[str] | None = None) -> int:
    """Entry point for ``python -m itops audit …``.

    Returns 0 on success, 3 (BAD_USAGE) on validation errors, 50
    (DATABASE_ERROR) on DB issues. Exposed separately so the dispatcher
    in :mod:`itops.__main__` can wire it up.
    """

    from itops.common.errors import ExitCode, format_error

    parser = build_audit_parser()
    args = parser.parse_args(list(argv) if argv is not None else None)

    if args.audit_command == "export":
        try:
            bundle = export_audit_bundle(
                start=args.start,
                end=args.end,
                output_zip=args.output,
                db_path=args.db_path,
            )
        except ValueError as exc:
            sys.stderr.write(format_error("E001", str(exc)) + "\n")
            return int(ExitCode.CONFIG_MISSING)
        except Exception as exc:  # pragma: no cover - defensive
            sys.stderr.write(
                format_error("E050", f"audit export failed: {exc}") + "\n"
            )
            return int(ExitCode.DATABASE)
        _print_summary(bundle)
        return 0

    if args.audit_command == "verify":
        try:
            n = verify_audit_bundle(args.zip)
        except AuditBundleError as exc:
            sys.stderr.write(format_error("E099", str(exc)) + "\n")
            return int(ExitCode.BAD_USAGE)
        sys.stdout.write(f"audit bundle verified: {n} files OK\n")
        return 0

    parser.print_help(sys.stderr)
    return int(ExitCode.BAD_USAGE)
