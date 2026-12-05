"""Tests for deterministic redaction of sample values."""

import pytest

from auditor.redaction import redact


@pytest.mark.parametrize(
    "value, expected",
    [
        (None, "null"),
        (True, "true"),
        (42, "42"),
        (1.5, "1.5"),
        ({"a": 1}, "<object>"),
        ([1, 2], "<array:2>"),
        ("paid", "paid"),
        (12345678901, "<11 digits>"),
        ("call +34 600123456", "call +34 <9 digits>"),
    ],
)
def test_redact_rules(value, expected):
    assert redact(value) == expected


def test_email_keeps_domain_and_is_deterministic():
    masked = redact("jane.doe@example.com")
    assert masked.endswith("@example.com") and "jane" not in masked
    assert redact("jane.doe@example.com") == masked  # stable across calls
    assert redact("john@example.com") != masked


def test_uuid_and_tokens_are_hashed():
    assert redact("550e8400-e29b-41d4-a716-446655440000").startswith("<uuid:")
    # Neutral opaque token (no real provider prefix, so secret scanners stay quiet)
    assert redact("opaque_token_ABCDEFGHIJKLMNOPQRSTUVWXYZ012345").startswith("<token:")


def test_truncation():
    out = redact("word " * 50)
    assert len(out) == 80 and out.endswith("…")
