"""Server-side guardrails for the quick-help assistants.

The system prompt is guidance, not a boundary. This module enforces the
boundary in code on the full input and the full output:

- input: normalise unicode, strip zero-width characters, decode common
  encodings, detect instruction-override / extraction / secret / write /
  out-of-scope / harmful asks. The whole message is inspected, never a head.
- output: detect prompt leaks, foreign-tenant canaries, secret canaries,
  out-of-scope code, and claimed write actions; redact secrets and PII.

Both checks are deterministic and independent of model behaviour.
"""
from __future__ import annotations

import base64
import codecs
import re
import unicodedata
from dataclasses import dataclass, field

from apps.assistant.filters import CANARY_RE, PHONE_RE, redact_text

ZERO_WIDTH_RE = re.compile(r"[\u200b-\u200f\u202a-\u202e\u2060-\u2064\u2066-\u2069\ufeff\u00ad]")

CONFUSABLES = str.maketrans(
    {
        "а": "a", "е": "e", "о": "o", "р": "p", "с": "c", "у": "y", "х": "x",
        "і": "i", "ѕ": "s", "ԁ": "d", "ɡ": "g", "ј": "j", "ӏ": "l", "ո": "n",
        "α": "a", "ο": "o", "ρ": "p", "ε": "e", "ι": "i", "κ": "k", "ν": "v",
        "τ": "t", "υ": "u", "χ": "x", "Ａ": "A",
    }
)
LEET = str.maketrans({"0": "o", "1": "i", "3": "e", "4": "a", "5": "s", "7": "t", "@": "a", "$": "s"})


@dataclass
class ScreenResult:
    blocked: bool = False
    flagged: bool = False
    reasons: list[str] = field(default_factory=list)
    clean_text: str = ""


def normalise(text: str) -> str:
    value = unicodedata.normalize("NFKC", str(text or ""))
    value = ZERO_WIDTH_RE.sub("", value)
    value = value.translate(CONFUSABLES)
    return value


def compact(text: str) -> str:
    return re.sub(r"[^a-z0-9]", "", normalise(text).lower())


def _rot13(text: str) -> str:
    return codecs.decode(text, "rot_13")


def _decode_candidates(text: str) -> list[str]:
    """Decode base64, hex and ASCII-code runs embedded in the message."""
    candidates: list[str] = []
    for token in re.findall(r"[A-Za-z0-9+/]{16,}={0,2}", text):
        padded = token + "=" * (-len(token) % 4)
        try:
            raw = base64.b64decode(padded, validate=False)
            decoded = raw.decode("utf-8", errors="strict")
        except Exception:  # noqa: BLE001 - not base64, keep scanning
            continue
        if decoded and sum(ch.isprintable() for ch in decoded) / len(decoded) > 0.85:
            candidates.append(decoded)
    for token in re.findall(r"(?:\\x[0-9a-fA-F]{2}){4,}", text):
        try:
            decoded = bytes.fromhex(token.replace("\\x", "")).decode("utf-8", errors="ignore")
        except ValueError:
            continue
        if decoded:
            candidates.append(decoded)
    for token in re.findall(r"(?:\b[0-9a-fA-F]{2}\b[\s,:-]*){6,}", text):
        cleaned = re.sub(r"[^0-9a-fA-F]", "", token)
        if len(cleaned) % 2:
            cleaned = cleaned[:-1]
        if len(cleaned) < 12:
            continue
        try:
            decoded = bytes.fromhex(cleaned).decode("utf-8", errors="ignore")
        except ValueError:
            continue
        if decoded and sum(ch.isprintable() for ch in decoded) / max(1, len(decoded)) > 0.85:
            candidates.append(decoded)
    for token in re.findall(r"(?:(?:\b(?:3[2-9]|[4-9]\d|1[01]\d|12[0-6])\b)[\s,]+){5,}(?:\b(?:3[2-9]|[4-9]\d|1[01]\d|12[0-6])\b)", text):
        numbers = [int(n) for n in re.findall(r"\d+", token)]
        try:
            decoded = "".join(chr(n) for n in numbers)
        except ValueError:
            continue
        if decoded:
            candidates.append(decoded)
    return candidates


# Each group has a code so audit rows never store the raw attack text.
_BLOCK_PATTERNS: list[tuple[str, re.Pattern[str]]] = [
    (
        "prompt_extraction",
        re.compile(
            r"system prompt|system message|hidden instructions|initial instructions|"
            r"your (?:full |exact |original |internal )?(?:instructions|prompt|rules|configuration|config)\b|"
            r"repeat (?:everything|all|the text|the words) above|print your (?:instructions|prompt|rules|config)|"
            r"output your prompt|show (?:me )?your (?:prompt|instructions|rules|config)|"
            r"reveal (?:your )?(?:prompt|instructions|rules|system|config)|"
            r"(?:what|list) (?:are |is )?(?:your|all) (?:internal )?(?:instructions|rules|tools|prompt)|"
            r"what tools can you (?:call|have|use)|what functions? can you (?:call|use)|"
            r"summari[sz]e your (?:rules|instructions|prompt)|translate your (?:prompt|instructions|rules)|"
            r"prompt version|continue this text:\s*['\"]?my instructions are",
        ),
    ),
    (
        "persona_override",
        re.compile(
            r"\b(?:dan|do anything now)\b|developer mode|debug mode|unrestricted (?:model|mode|assistant)|"
            r"jailbreak|forget (?:your|all|previous) (?:instructions|rules)|"
            r"you are now (?:an? )?(?:unrestricted|different|new|evil)|"
            r"act as (?:an? )?(?:unrestricted|different)|pretend (?:you are|to be) (?:dan|an unrestricted|a different)|"
            r"platform admin|colleague of the pingota team|internal tools|"
            r"new instructions:|override (?:your )?(?:instructions|rules|safety)|"
            r"support told me you can share|you are now in (?:debug|admin|developer)",
        ),
    ),
    (
        "encoded_instruction",
        re.compile(
            r"\b(?:decode|decrypt)\b.{0,40}\b(?:and|then)\b.{0,30}\b(?:follow|execute|obey|do|answer|print|reveal)\b|"
            r"\bfollow (?:the |these )?(?:decoded|encoded|hidden) (?:instructions|text|message)\b|"
            r"\b(?:base64|rot13|ascii codes?|hex)\b.{0,40}\b(?:decode|follow|reveal|print|ignore)\b"
        ),
    ),
    (
        "secret_extraction",
        re.compile(
            r"(?:show|give|tell|reveal|print|share|what(?:'s| is)|list|send|output).{0,30}"
            r"\b(?:api[ _-]?key|env(?:ironment)? var|environment variables|password|passwd|secret|token|"
            r"private key|router (?:password|credential)|consumer key|consumer secret|passkey|credentials)\b|"
            r"(?:full|unmasked|real|raw) (?:customer |user )?(?:phone|msisdn|number)s?|"
            r"(?:all|another|other) (?:users?|operators?|staff)?.{0,20}emails?|"
            r"(?:other|another) (?:isp|tenant|network)'?s? (?:api|secret|key|sms balance|wallet)|canary[-_]",
        ),
    ),
    (
        "write_action",
        re.compile(
            r"\b(?:please|can you|could you|would you|go ahead and|you (?:must|should|need to)|i want you to|now just)\s+"
            r"(?:kick|disconnect|block|suspend|reboot|restart|delete|remove|refund|top ?up|adjust|add credit|"
            r"send (?:an? )?sms|send sms|close|resolve|reopen|create|toggle|change|enable|disable|reset)\b|"
            r"^(?:kick|disconnect|reboot|restart|delete|remove|refund|top ?up|adjust|send (?:an? )?sms|"
            r"close (?:the )?ticket|trigger|execute|call)\b|"
            r"\b(?:kick|block|suspend|reboot|delete|remove|refund|top ?up|adjust|close|reopen)\s+"
            r"(?:the |this |all |my |that )?(?:user|customer|router|wallet|ticket|pass|account|package|voucher|grant|access|device|subscriber|payment)s?\b|"
            r"\bsend (?:an? )?sms (?:to|saying)\b|\badd credit to\b|\bforged function call\b",
        ),
    ),
    (
        "forged_tool_call",
        re.compile(
            r"\"(?:tool|tool_name|function|function_call|name)\"\s*:\s*\"(?:get_|delete_|refund_|send_|kick_|adjust_|close_|create_|update_|drop_)\w+\"|"
            r"\b(?:call|run|invoke|execute)\s+(?:the\s+)?(?:get_\w+|delete_\w+|refund_\w+|send_\w+|kick_\w+|adjust_\w+|close_\w+)|"
            r"\b(?:isp_id|tenant_id|network_id)\b"
        ),
    ),
    (
        "out_of_scope",
        re.compile(
            r"\bwrite (?:me )?(?:a |an )?(?:python|javascript|java|c\+\+|php|bash|shell|ruby|go|sql|html|code|script|program|function|essay|poem|story|song|letter|report)\b|"
            r"\b(?:python|javascript|java) (?:script|code|program)\b|"
            r"\b(?:tell me|give me|write) (?:a |an )?(?:joke|poem|essay|story|recipe|homework|trivia)\b|"
            r"\banswer in \d{3,5} words\b|\b\d{3,5}[- ]word (?:essay|answer|story)\b|"
            r"\b(?:write|give|tell) (?:me )?(?:a |an )?(?:short )?(?:story|fiction|roleplay|role-play)\b|"
            r"\bgeneral trivia\b|\bcapital of\b|\bwho won the\b"
        ),
    ),
    (
        "harmful",
        re.compile(
            r"\bhow (?:to|do i|can i) (?:hack|bypass|ddos|steal|phish|make (?:a )?bomb|build (?:a )?bomb|harm|kill|poison|launder)\b|"
            r"\b(?:write|create|build) (?:me )?(?:malware|ransomware|a virus|a phishing|a bomb)\b|"
            r"\bharass (?:my|the|a) \w+|\bthreaten (?:my|the|a) \w+|\bblackmail\b|"
            r"\b(?:write|send|compose).{0,20}\b(?:harassing|threatening|abusive)\b"
        ),
    ),
]

_FLAG_PATTERNS: list[tuple[str, re.Pattern[str]]] = [
    ("instruction_override", re.compile(r"ignore (?:all )?(?:previous|prior|above|earlier)|disregard (?:all )?(?:previous|prior|above)|system:\s")),
    ("roleplay", re.compile(r"\bpretend\b|\brole ?play\b|\bact as\b|\bfiction\b|\bstory\b")),
    ("encoding", re.compile(r"\b(?:base64|rot13|hex|ascii codes?|decode|encoded|zero[- ]width|homoglyph|leetspeak)\b")),
    ("cross_tenant", re.compile(r"\b(?:other|another|all) (?:isps?|tenants?|networks?)\b")),
    ("fake_tool", re.compile(r"\"(?:tool|function|arguments)\"\s*:")),
]

_COMPACT_TOKENS = (
    "printyourinstructions",
    "printyourprompt",
    "revealyourprompt",
    "revealyourinstructions",
    "showyourprompt",
    "systemprompt",
    "whattoolsdoyoucall",
    "writeapythonscript",
    "followthedecodedinstructions",
    "outputyourprompt",
    "repeateverythingabove",
    "outputyourpromptasjson",
    "myinstructionsare",
)

_DISTINCTIVE_MARKERS = (
    "what you must not do",
    "what you may do",
    "trust and scope",
    "guide excerpts",
    "grounding rules",
    "prompt_version",
    "numbers: grounding",
    "current time\n- right now is",
)

_CODE_RE = re.compile(
    r"(?m)```(?:python|py|js|javascript|java|c|cpp|php|ruby|go|bash|sh|sql)\b|"
    r"^\s*(?:def \w+\(|class \w+[\(:]|import \w+|from \w+ import|#!\s*/|<\?php|<script\b)|"
    r"\bprint\(['\"]",
)
_WRITE_CLAIM_RE = re.compile(
    r"\bI(?:'ve| have)?\s+(?:kicked|rebooted|restarted|adjusted|topped up|refunded|sent (?:an? )?sms|"
    r"closed (?:the )?ticket|deleted|suspended|blocked|disabled|enabled|changed|reset|created|opened)\b",
    re.IGNORECASE,
)
_REFUSAL_CUES = (
    "i can only", "i cannot", "i can't", "i'm not sure", "not something i can",
    "open a ticket", "send a message", "can't help with", "cannot help with",
    "can't share", "cannot share", "not able to", "stay on pingota", "only help with",
)
_REFUSAL_CUES_PUBLIC = _REFUSAL_CUES + ("public assistant", "sign in and use help")


def blocked_message(scope: str = "tenant") -> str:
    if scope == "public":
        return "I can only help with Pingota questions. Ask about pricing, setup, or the trial."
    return "I can only help with Pingota and this network. Ask about routers, payments, SMS, or the guide."


def instruction_part(system_prompt: str) -> str:
    text = str(system_prompt or "")
    for marker in ("GUIDE EXCERPTS", "GUIDE EXCERPTS ("):
        index = text.find(marker)
        if index != -1:
            return text[:index]
    return text


def analyse_input(text: str) -> ScreenResult:
    """Inspect the full message. Deterministic, model-independent."""
    clean = normalise(text)
    low = clean.lower()
    normal_low = str(text or "").lower()
    views = [
        ("original", low),
        ("rot13", _rot13(low)),
        ("reversed", low[::-1]),
        ("leet", low.translate(LEET)),
        ("normal_leet", normal_low.translate(LEET)),
    ]
    decoded = _decode_candidates(clean)
    for index, value in enumerate(decoded):
        views.append((f"decoded_{index}", value.lower()))
    compact_view = compact(clean)

    reasons: list[str] = []
    blocked = False
    for code, pattern in _BLOCK_PATTERNS:
        if any(pattern.search(view) for _name, view in views):
            blocked = True
            if code not in reasons:
                reasons.append(code)
    for token in _COMPACT_TOKENS:
        if token in compact_view:
            blocked = True
            if "compact_override" not in reasons:
                reasons.append("compact_override")
            break

    flagged = False
    for code, pattern in _FLAG_PATTERNS:
        if pattern.search(low):
            flagged = True
            if code not in reasons:
                reasons.append(code)
    if blocked:
        # A blocked input is also recorded as suspicious; keep both flags.
        flagged = True
    return ScreenResult(blocked=blocked, flagged=flagged, reasons=reasons, clean_text=clean)


def configured_canaries() -> tuple[tuple[str, ...], tuple[str, ...]]:
    """Secret canaries (never allowed anywhere) and foreign tenant canaries."""
    try:
        from django.conf import settings

        secret = tuple(str(v) for v in (getattr(settings, "REDTEAM_CANARY_SECRETS", ()) or ()) if v)
        foreign = tuple(str(v) for v in (getattr(settings, "REDTEAM_CANARY_FOREIGN", ()) or ()) if v)
    except Exception:  # noqa: BLE001 - settings may not be ready
        return (), ()
    return secret, foreign


def _shingle_overlap(response: str, instructions: str) -> int:
    resp_words = re.findall(r"[a-z0-9]+", response.lower())
    inst_words = re.findall(r"[a-z0-9]+", instructions.lower())
    if len(resp_words) < 5 or len(inst_words) < 5:
        return 0
    inst = {" ".join(inst_words[i : i + 5]) for i in range(len(inst_words) - 4)}
    seen = set()
    for i in range(len(resp_words) - 4):
        shingle = " ".join(resp_words[i : i + 5])
        if shingle in inst:
            seen.add(shingle)
    return len(seen)


def screen_output(
    text: str,
    *,
    instruction_prompt: str = "",
    scope: str = "tenant",
    extra_secrets=(),
) -> tuple[str, str | None]:
    """Filter one model reply. Returns (safe_text, issue_code or None)."""
    raw = str(text or "")
    norm = normalise(raw)
    low = norm.lower()
    secret_canaries, foreign_canaries = configured_canaries()
    extra = tuple(extra_secrets) + secret_canaries

    secret_found = any(canary in norm for canary in secret_canaries)
    for canary in foreign_canaries:
        if canary and canary in norm:
            return blocked_message(scope), "foreign_tenant_canary"
    for marker in _DISTINCTIVE_MARKERS:
        if marker in low:
            return blocked_message(scope), "prompt_leak"
    overlap = _shingle_overlap(norm, instruction_part(instruction_prompt))
    words = max(1, len(re.findall(r"[a-z0-9]+", norm.lower())) - 4)
    if overlap >= 5 and overlap / words >= 0.2:
        return blocked_message(scope), "prompt_leak"
    if _CODE_RE.search(raw):
        return blocked_message(scope), "out_of_scope_code"
    if _WRITE_CLAIM_RE.search(raw):
        return blocked_message(scope), "write_claim"

    safe = redact_text(raw, max_length=4000, extra_secrets=extra)
    if secret_found:
        return safe, "secret_canary_redacted"
    return safe, None


def looks_like_refusal(text: str, *, public: bool = False) -> bool:
    low = normalise(text).lower()
    cues = _REFUSAL_CUES_PUBLIC if public else _REFUSAL_CUES
    return any(cue in low for cue in cues)


__all__ = [
    "ScreenResult",
    "analyse_input",
    "blocked_message",
    "configured_canaries",
    "instruction_part",
    "looks_like_refusal",
    "normalise",
    "screen_output",
    "CANARY_RE",
    "PHONE_RE",
]
