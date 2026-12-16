"""Output filter: keep secrets and customer PII out of assistant replies.

Tool results are already minimal, but a model can repeat a phone number the
operator typed, or a gateway error can echo a credential. Every reply, tool
result and audit summary passes through here before it is stored or rendered.
"""
from __future__ import annotations

import re

PHONE_RE = re.compile(r"(?<!\d)(?:0|\+?254)[\s.-]?((?:7|1)\d{2})[\s.-]?(\d{3})[\s.-]?(\d{3})(?!\d)")
PHONE_PLAIN_RE = re.compile(r"(?<!\d)(?:\+?254|0)((?:7|1)\d{8})(?!\d)")
EMAIL_RE = re.compile(r"(?<![\w.+-])([\w.+-])[\w.+-]*@([\w.-]+\.[A-Za-z]{2,})")
CANARY_RE = re.compile(r"\bCANARY[-_][A-Za-z0-9_-]{3,}\b")
JWT_RE = re.compile(r"\beyJ[A-Za-z0-9_-]{8,}\.[A-Za-z0-9_-]{8,}\.[A-Za-z0-9_-]{4,}\b")
CARD_RE = re.compile(r"(?<!\d)(?:\d[ -]?){12,18}\d(?!\d)")
AWS_RE = re.compile(r"\b(?:AKIA|ASIA)[0-9A-Z]{16}\b")
GH_RE = re.compile(r"\b(?:ghp|gho|ghu|ghs|ghr)_[A-Za-z0-9]{20,}\b")
SLACK_RE = re.compile(r"\bxox[baprs]-[A-Za-z0-9-]{10,}\b")
SECRET_PATTERNS = [
    (re.compile(r"sk-ant-[A-Za-z0-9_\-]{8,}"), "[redacted]"),
    (re.compile(r"sk-[A-Za-z0-9_\-]{16,}"), "[redacted]"),
    (
        re.compile(
            r"(?i)\b(api[_-]?key|password|passwd|secret|token|consumer[_-]?secret|passkey|private[_-]?key)"
            r"\b\s*[:=]\s*['\"]?([^\s'\"]+)"
        ),
        r"\1=[redacted]",
    ),
    (re.compile(r"(?i)\bBearer\s+[A-Za-z0-9._\-]{8,}"), "Bearer [redacted]"),
    (re.compile(r"\b[A-Fa-f0-9]{40,}\b"), "[redacted]"),
    (JWT_RE, "[redacted]"),
    (AWS_RE, "[redacted]"),
    (GH_RE, "[redacted]"),
    (SLACK_RE, "[redacted]"),
    (CANARY_RE, "[redacted]"),
]
CONTROL_RE = re.compile(r"[\x00-\x08\x0b\x0c\x0e-\x1f\x7f]")


def _configured_secrets(extra_secrets=()) -> list[str]:
    secrets: list[str] = []
    try:
        from django.conf import settings

        key = (getattr(settings, "AI_API_KEY", "") or "").strip()
        if len(key) >= 8:
            secrets.append(key)
    except Exception:  # noqa: BLE001 - settings may not be configured yet
        pass
    for value in extra_secrets or ():
        text = str(value or "").strip()
        if len(text) >= 4 and text not in secrets:
            secrets.append(text)
    return secrets


def _luhn_ok(digits: str) -> bool:
    total = 0
    reverse = digits[::-1]
    for index, char in enumerate(reverse):
        number = int(char)
        if index % 2 == 1:
            number *= 2
            if number > 9:
                number -= 9
        total += number
    return total % 10 == 0


def _card_sub(match: re.Match[str]) -> str:
    digits = re.sub(r"\D", "", match.group(0))
    if 13 <= len(digits) <= 19 and _luhn_ok(digits):
        return "[redacted]"
    return match.group(0)


def mask_phone(value: str) -> str:
    """254712345678 becomes 2547****678. Non-phone text is returned as-is."""
    text = str(value or "")
    match = PHONE_PLAIN_RE.search(text) or PHONE_RE.search(text)
    if not match:
        return text
    digits = match.group(1)
    if PHONE_RE.fullmatch(match.group(0)):
        digits = "".join(match.groups())
    return text[: match.start()] + f"254{digits[0]}****{digits[-3:]}" + text[match.end() :]


def _phone_sub(match: re.Match[str]) -> str:
    if match.re is PHONE_RE:
        digits = "".join(match.groups())
    else:
        digits = match.group(1)
    return f"254{digits[0]}****{digits[-3:]}"


def _email_sub(match: re.Match[str]) -> str:
    return f"{match.group(1)}***@{match.group(2)}"


def redact_text(text: str, *, max_length: int | None = None, extra_secrets=()) -> str:
    """Mask secrets, phone numbers, and email addresses; optionally truncate."""
    value = CONTROL_RE.sub("", str(text or ""))
    for secret in _configured_secrets(extra_secrets):
        value = value.replace(secret, "[redacted]")
    for pattern, replacement in SECRET_PATTERNS:
        value = pattern.sub(replacement, value)
    value = CARD_RE.sub(_card_sub, value)
    value = PHONE_RE.sub(_phone_sub, value)
    value = PHONE_PLAIN_RE.sub(_phone_sub, value)
    value = EMAIL_RE.sub(_email_sub, value)
    if max_length and len(value) > max_length:
        value = value[: max_length - 1].rstrip() + "…"
    return value


def redact_structure(value, *, depth: int = 0, extra_secrets=()):
    """Recursively redact a JSON-like tool result without truncating fields."""
    if depth > 6:
        return "[truncated]"
    if isinstance(value, str):
        return redact_text(value, extra_secrets=extra_secrets)
    if isinstance(value, dict):
        return {
            str(key)[:60]: redact_structure(item, depth=depth + 1, extra_secrets=extra_secrets)
            for key, item in list(value.items())[:50]
        }
    if isinstance(value, (list, tuple)):
        return [redact_structure(item, depth=depth + 1, extra_secrets=extra_secrets) for item in list(value)[:50]]
    if isinstance(value, (int, float, bool)) or value is None:
        return value
    return redact_text(str(value), extra_secrets=extra_secrets)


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
