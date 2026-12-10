"""The public, data-blind assistant used on the marketing site.

This path never touches a tenant, a conversation row, a tool, or any private
data. It sends one question and one public guide excerpt set to the model, and
returns text. There is deliberately no tool schema in the request, so the model
has no way to ask for account data.
"""
from __future__ import annotations

import logging
from dataclasses import dataclass

from django.conf import settings
from django.core.cache import cache
from django.utils import timezone

from apps.assistant import client
from apps.assistant.client import AIError
from apps.assistant.filters import redact_text
from apps.assistant.knowledge import search as search_knowledge
from apps.assistant.prompt import (
    PUBLIC_PROMPT_VERSION,
    build_public_prompt,
    public_unavailable_message,
)
from apps.assistant.services import global_ai_enabled
from core.times import today_local

log = logging.getLogger(__name__)


@dataclass
class PublicResult:
    ok: bool
    message: str
    code: str = ""
    prompt_version: str = PUBLIC_PROMPT_VERSION


def public_available() -> bool:
    if not getattr(settings, "AI_ENABLED", True):
        return False
    if not (getattr(settings, "AI_API_KEY", "") or "").strip():
        return False
    return global_ai_enabled()


def _budget_key() -> str:
    return f"assistant:public:tokens:{today_local():%Y-%m-%d}"


def public_tokens_today() -> int:
    try:
        return int(cache.get(_budget_key()) or 0)
    except Exception as exc:  # noqa: BLE001 - a cache failure must not block the page
        log.warning("public AI budget read failed: %s", type(exc).__name__)
        return 0


def _add_tokens(count: int) -> None:
    if count <= 0:
        return
    key = _budget_key()
    try:
        if not cache.add(key, count, timeout=60 * 60 * 26):
            cache.incr(key, count)
    except ValueError:
        cache.set(key, count, timeout=60 * 60 * 26)
    except Exception as exc:  # noqa: BLE001 - accounting must not break chat
        log.warning("public AI budget write failed: %s", type(exc).__name__)


def ask_public(text: str) -> PublicResult:
    """One stateless public turn. Never reads or writes tenant data."""
    if not public_available():
        return PublicResult(False, public_unavailable_message(), "unavailable")

    body = (text or "").strip()
    limit = int(getattr(settings, "AI_PUBLIC_MAX_MESSAGE_CHARS", 600))
    if not body:
        return PublicResult(False, "Type a question first.", "empty")
    if len(body) > limit:
        return PublicResult(
            False, f"Keep the question under {limit} characters.", "too_long"
        )

    budget = int(getattr(settings, "AI_PUBLIC_DAILY_BUDGET", 25000))
    if public_tokens_today() >= budget:
        return PublicResult(False, public_unavailable_message(), "budget")

    excerpts = search_knowledge(body, limit=2, guide="public")
    system = build_public_prompt(excerpts)
    messages = [{"role": "user", "content": body}]
    try:
        turn = client.call_model(
            system, messages, include_tools=False
        )
    except AIError:
        log.warning("public AI request failed")
        return PublicResult(False, public_unavailable_message(), "unavailable")

    _add_tokens(turn.tokens)
    safe = redact_text(
        turn.text
        or "I'm not sure. Send a message on this page and the team will reply.",
        max_length=3000,
    )
    return PublicResult(True, safe, "ok")
