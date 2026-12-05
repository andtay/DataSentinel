"""
Deterministic redaction of sample values.

Profiles (and anything derived from them, such as the LLM context) store
values only through ``redact()``. Masking is deterministic (short hashes), so
equal inputs stay equal after redaction and category comparisons still work.
"""

import hashlib
import re
from typing import Any

MAX_SAMPLE_LENGTH = 80

_EMAIL = re.compile(r"^([^@\s]+)@([^@\s]+\.[^@\s]+)$")
_UUID = re.compile(
    r"^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$", re.IGNORECASE
)
# Opaque secrets/tokens: long runs of URL-safe characters with no spaces
_TOKEN = re.compile(r"^[A-Za-z0-9_\-+/=]{24,}$")
# Phone numbers, card numbers, national IDs, account numbers...
_LONG_DIGITS = re.compile(r"\d{6,}")


def _short_hash(text: str) -> str:
    """Stable 6-hex-digit fingerprint of a string."""
    return hashlib.sha256(text.encode("utf-8")).hexdigest()[:6]


def redact(value: Any, max_length: int = MAX_SAMPLE_LENGTH) -> str:
    """
    Render a scalar as a short, privacy-safe string.

    Rules (applied in order):
    - None/bool/small numbers are shown as-is
    - integers with 10+ digits are masked as digits
    - emails keep the domain, the local part becomes a hash
    - UUIDs and long opaque tokens become a hash
    - digit runs of 6+ inside text are masked
    - the result is truncated to ``max_length`` characters

    Args:
        value: Value to render (non-scalars are rendered by type only)
        max_length: Maximum length of the returned string

    Returns:
        Redacted string
    """
    if value is None:
        return "null"
    if isinstance(value, bool):
        return "true" if value else "false"
    if isinstance(value, int):
        return f"<{len(str(abs(value)))} digits>" if abs(value) >= 10**9 else str(value)
    if isinstance(value, float):
        return repr(value)
    if isinstance(value, dict):
        return "<object>"
    if isinstance(value, list):
        return f"<array:{len(value)}>"

    text = str(value)
    email = _EMAIL.match(text)
    if email:
        text = f"<h:{_short_hash(email.group(1))}>@{email.group(2)}"
    elif _UUID.match(text):
        text = f"<uuid:{_short_hash(text)}>"
    elif _TOKEN.match(text) and not text.isdigit():
        text = f"<token:{_short_hash(text)}>"
    else:
        text = _LONG_DIGITS.sub(lambda m: f"<{len(m.group())} digits>", text)

    if len(text) > max_length:
        text = text[: max_length - 1] + "…"
    return text
