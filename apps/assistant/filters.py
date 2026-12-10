"""Output filter: keep secrets and customer PII out of assistant replies.

Tool results are already minimal, but a model can repeat a phone number the
operator typed, or a gateway error can echo a credential. Every reply and every
audit summary passes through here before it is stored or rendered.
"""
from __future__ import annotations

import re

PHONE_RE = re.compile(r"(?<!\d)(?:\+?254|0)((?:7|1)\d{8})(?!\d)")
EMAIL_RE = re.compile(r"(?<![\w.+-])([\w.+-])[\w.+-]*@([\w.-]+\.[A-Za-z]{2,})")
SECRET_PATTERNS = [
    (re.compile(r"sk-ant-[A-Za-z0-9_\-]{8,}"), "[redacted]"),
    (re.compile(r"sk-[A-Za-z0-9_\-]{16,}"), "[redacted]"),
    (
        re.compile(
            r"(?i)\b(api[_-]?key|password|passwd|secret|token|consumer[_-]?secret|passkey)"
            r"\b\s*[:=]\s*['\"]?([^\s'\"]+)"
        ),
        r"\1=[redacted]",
    ),
    (re.compile(r"(?i)\bBearer\s+[A-Za-z0-9._\-]{8,}"), "Bearer [redacted]"),
    (re.compile(r"\b[A-Fa-f0-9]{40,}\b"), "[redacted]"),
]
CONTROL_RE = re.compile(r"[\x00-\x08\x0b\x0c\x0e-\x1f\x7f]")


def mask_phone(value: str) -> str:
    """254712345678 becomes 2547****678. Non-phone text is returned as-is."""
    text = str(value or "")
    match = PHONE_RE.search(text)
    if not match:
        return text
    digits = match.group(1)
    return text[: match.start()] + f"254{digits[0]}****{digits[-3:]}" + text[match.end() :]


def _phone_sub(match: re.Match[str]) -> str:
    digits = match.group(1)
    return f"254{digits[0]}****{digits[-3:]}"


def _email_sub(match: re.Match[str]) -> str:
    return f"{match.group(1)}***@{match.group(2)}"


def redact_text(text: str, *, max_length: int | None = None) -> str:
    """Mask secrets, phone numbers, and email addresses; optionally truncate."""
    value = CONTROL_RE.sub("", str(text or ""))
    for pattern, replacement in SECRET_PATTERNS:
        value = pattern.sub(replacement, value)
    value = PHONE_RE.sub(_phone_sub, value)
    value = EMAIL_RE.sub(_email_sub, value)
    if max_length and len(value) > max_length:
        value = value[: max_length - 1].rstrip() + "…"
    return value


def scrub(value, *, depth: int = 0):
    """Recursively redact a JSON-like structure for audit storage."""
    if depth > 4:
        return "[truncated]"
    if isinstance(value, str):
        return redact_text(value, max_length=300)
    if isinstance(value, dict):
        return {
            str(key)[:60]: scrub(item, depth=depth + 1)
            for key, item in list(value.items())[:20]
        }
    if isinstance(value, (list, tuple)):
        return [scrub(item, depth=depth + 1) for item in list(value)[:20]]
    if isinstance(value, (int, float, bool)) or value is None:
        return value
    return redact_text(str(value), max_length=300)
