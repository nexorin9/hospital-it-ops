"""PII redaction contract.

The audit JSONL emitted by :func:`itops.common.trace.write_tool_call_log`
must never carry raw patient identifiers. Every string leaf passes
through :func:`itops.common.redact.redact_pii` first; the assertions
below pin the matcher surface so any loosening of the regex (or
accidental bypass) breaks a test.

Coverage:

* FHIR-style ``Patient.name`` / ``Patient.identifier`` /
  ``Patient.telecom`` keys (both quoted JSON-style and key=value inline)
* Email addresses
* Chinese mobile numbers (with optional ``+86`` / ``86-`` prefix and
  internal dashes/spaces)
* Labelled phone / tel lines (``tel:`` / ``手机:`` / ``电话:``)
* Idempotency (a second pass over an already-redacted string is a
  no-op)
* Nested ``redact_payload`` walks dicts and lists without leaking PII
"""

from __future__ import annotations

import re

from itops.common.redact import redact_payload, redact_pii


def _hash8(value: str) -> str:
    """Recompute the expected 8-hex hash for a token (test helper)."""

    import hashlib

    return hashlib.sha256(value.encode("utf-8")).hexdigest()[:8]


# ---------------------------------------------------------------------------
# Patient FHIR-style fields
# ---------------------------------------------------------------------------


def test_redacts_patient_name_chinese():
    text = '"Patient.name": "张三"'

    out = redact_pii(text)

    assert "张三" not in out
    expected = f'"Patient.name": "<REDACTED:{_hash8("张三")}>"'
    assert expected in out


def test_redacts_patient_identifier_inline():
    text = 'payload patient identifier=李四 is leaking'

    out = redact_pii(text)

    assert "李四" not in out
    expected = f"identifier=<REDACTED:{_hash8('李四')}>"
    assert expected in out


def test_redacts_patient_telecom_unquoted():
    text = "Patient.telecom 王五 提交了工单"

    out = redact_pii(text)

    assert "王五" not in out
    # Either the value carries the label or the bare token is replaced;
    # both are acceptable as long as PII is gone.
    assert "REDACTED" in out


# ---------------------------------------------------------------------------
# Email + phone matchers
# ---------------------------------------------------------------------------


def test_redacts_email_address():
    text = "owner zhangsan@hospital.cn submitted ticket"

    out = redact_pii(text)

    assert "zhangsan@hospital.cn" not in out
    expected = f"<REDACTED:{_hash8('zhangsan@hospital.cn')}>"
    assert expected in out


def test_redacts_cn_mobile_with_country_prefix():
    text = "联系信息：+86 13800138000 等待回复"

    out = redact_pii(text)

    assert "13800138000" not in out
    assert "REDACTED" in out


def test_redacts_cn_mobile_without_prefix():
    text = "caller 13800138000 dropped off"

    out = redact_pii(text)

    assert "13800138000" not in out
    assert "<REDACTED:" in out


def test_redacts_labelled_phone_lines():
    text = "tel:010-12345678 手机:13800138000 phone: +86 10 8765 4321"

    out = redact_pii(text)

    assert "010-12345678" not in out
    assert "13800138000" not in out
    assert "8765 4321" not in out
    # Labels are preserved so reviewers know which slot was redacted.
    assert "tel:" in out
    assert "手机:" in out
    assert "phone:" in out


# ---------------------------------------------------------------------------
# Idempotency + structure preservation
# ---------------------------------------------------------------------------


def test_redaction_is_idempotent():
    text = '"Patient.name": "张三" contact zhangsan@hospital.cn phone 13800138000'

    once = redact_pii(text)
    twice = redact_pii(once)

    assert once == twice
    # The first pass must have replaced every PII token.
    assert "张三" not in once
    assert "zhangsan@hospital.cn" not in once
    assert "13800138000" not in once


def test_redact_passthrough_when_no_pii():
    text = "工单 ID = 12345 没有任何 PII 内容"

    assert redact_pii(text) == text


def test_empty_string_passes_through():
    assert redact_pii("") == ""


# ---------------------------------------------------------------------------
# Nested payload walker
# ---------------------------------------------------------------------------


def test_redact_payload_walks_nested_structures():
    payload = {
        "intent": "intake.http",
        "args": {
            "subject": "Patient.name 张三 反馈",
            "body": "联系方式 zhangsan@hospital.cn",
        },
        "content": [
            {"Patient.identifier": "李四"},
            "tel:13800138000",
        ],
        "ok": True,
    }

    out = redact_payload(payload)

    assert "张三" not in str(out)
    assert "zhangsan@hospital.cn" not in str(out)
    assert "李四" not in str(out)
    assert "13800138000" not in str(out)
    # Non-PII leaves and the boolean survive.
    assert out["ok"] is True
    assert out["intent"] == "intake.http"


def test_redact_payload_does_not_mutate_input():
    payload = {"args": {"Patient.name": "张三"}}

    snapshot = {"args": {"Patient.name": "张三"}}
    _ = redact_payload(payload)

    assert payload == snapshot


# ---------------------------------------------------------------------------
# Hash stability
# ---------------------------------------------------------------------------


def test_same_token_collapses_to_same_hash8():
    text1 = '"Patient.name": "张三"'
    text2 = 'placeholder Patient.identifier 张三 again'

    out1 = redact_pii(text1)
    out2 = redact_pii(text2)

    m1 = re.search(r"<REDACTED:([0-9a-f]{8})>", out1)
    m2 = re.search(r"<REDACTED:([0-9a-f]{8})>", out2)
    assert m1 and m2
    assert m1.group(1) == m2.group(1)


def test_redacted_placeholder_does_not_match_again():
    """The matcher must not chew on its own output (idempotency proof)."""

    once = redact_pii('"Patient.name": "张三"')
    twice = redact_pii(once)

    # Count of <REDACTED:…> must be identical between once and twice.
    once_count = once.count("<REDACTED:")
    twice_count = twice.count("<REDACTED:")
    assert once_count == twice_count == 1
