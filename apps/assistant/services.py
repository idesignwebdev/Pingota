"""The assistant conversation loop.

The browser never talks to the model endpoint. This module builds the request
server-side, keeps the tenant fixed, runs only whitelisted read-only tools, and
filters every stored or returned reply.
"""
from __future__ import annotations

import json
import logging
from dataclasses import dataclass
from datetime import datetime, time, timedelta

from django.conf import settings
from django.db.models import F, Sum
from django.utils import timezone

from apps.assistant import client
from apps.assistant.client import AIError
from apps.assistant.filters import redact_text
from apps.assistant.knowledge import search as search_knowledge
from apps.assistant.models import AIConversation, AIMessage, AIPolicy, AISetting
from apps.assistant.prompt import PROMPT_VERSION, build_system_prompt, unavailable_message
from apps.assistant.tools import run_tool

log = logging.getLogger(__name__)


@dataclass
class AIResult:
    ok: bool
    message: str
    conversation: AIConversation | None = None
    reply: AIMessage | None = None
    code: str = ""


def global_ai_enabled() -> bool:
    row = AISetting.objects.order_by("updated_at").first()
    if row is None:
        row = AISetting.objects.create(enabled=True)
    return bool(row.enabled)


def set_global_ai(enabled: bool) -> AISetting:
    row = AISetting.objects.order_by("updated_at").first()
    if row is None:
        return AISetting.objects.create(enabled=enabled)
    row.enabled = enabled
    row.save(update_fields=["enabled", "updated_at"])
    return row


def policy_for(isp):
    return AIPolicy.objects.filter(isp=isp).first()


def tenant_ai_enabled(isp) -> bool:
    policy = policy_for(isp)
    return True if policy is None else bool(policy.enabled)


def assistant_available(isp) -> bool:
    if isp is None:
        return False
    if not getattr(settings, "AI_ENABLED", True):
        return False
    if not (getattr(settings, "AI_API_KEY", "") or "").strip():
        return False
    if not global_ai_enabled():
        return False
    return tenant_ai_enabled(isp)


def daily_token_budget(isp) -> int:
    policy = policy_for(isp)
    if policy and policy.daily_token_budget:
        return int(policy.daily_token_budget)
    return int(getattr(settings, "AI_DAILY_TOKEN_BUDGET", 60000))


def tokens_used_today(isp) -> int:
    start = timezone.make_aware(datetime.combine(timezone.localdate(), time.min))
    total = (
        AIMessage.objects.filter(
            conversation__isp=isp, role="assistant", created_at__gte=start
        ).aggregate(total=Sum("tokens"))["total"]
        or 0
    )
    return int(total)


def _history(conversation, limit: int) -> list[dict]:
    rows = list(
        AIMessage.objects.filter(conversation=conversation)
        .order_by("-created_at")
        .values("role", "body")[:limit]
    )
    rows.reverse()
    return [{"role": row["role"], "content": row["body"]} for row in rows if row["body"]]


def _ticket_hint() -> str:
    return (
        "I'm not sure. I can open a ticket with this conversation so Pingota support "
        "can look at the network."
    )


def ask(isp, user, text: str, conversation: AIConversation | None) -> AIResult:
    """Run one user turn, including any read-only tool rounds."""
    if not assistant_available(isp):
        return AIResult(
            ok=False,
            code="unavailable",
            message="The assistant is off for this network. Open a ticket and support will reply.",
            conversation=conversation,
        )

    body = (text or "").strip()
    limit = int(getattr(settings, "AI_MAX_MESSAGE_CHARS", 1200))
    if not body:
        return AIResult(ok=False, code="empty", message="Type a question first.", conversation=conversation)
    if len(body) > limit:
        return AIResult(
            ok=False,
            code="too_long",
            message=f"Keep the question under {limit} characters.",
            conversation=conversation,
        )

    if conversation is not None and conversation.isp_id != isp.pk:
        return AIResult(ok=False, code="wrong_tenant", message="That conversation belongs to another network.")

    max_messages = int(getattr(settings, "AI_MAX_CONVERSATION_MESSAGES", 24))
    if conversation is not None and conversation.messages.count() >= max_messages:
        return AIResult(
            ok=False,
            code="full",
            message=(
                "This conversation is full. Start a new one, or open a ticket with this "
                "conversation attached."
            ),
            conversation=conversation,
        )

    budget = daily_token_budget(isp)
    used = tokens_used_today(isp)
    if used >= budget:
        return AIResult(
            ok=False,
            code="budget",
            message=(
                "The assistant has reached today's usage limit for this network. "
                "Open a ticket and support will reply."
            ),
            conversation=conversation,
        )

    if conversation is None:
        conversation = AIConversation.objects.create(
            isp=isp,
            user=user if getattr(user, "is_authenticated", False) else None,
            title=body[:80],
        )
    user_message = AIMessage.objects.create(conversation=conversation, role="user", body=body)
    excerpts = search_knowledge(body, limit=int(getattr(settings, "AI_KNOWLEDGE_RESULTS", 3)))
    system = build_system_prompt(isp.name, excerpts)
    messages = _history(conversation, max_messages)

    tool_names: list[str] = []
    total_tokens = 0
    final_text = ""
    try:
        protocol = client.protocol_name()
        rounds = max(0, int(getattr(settings, "AI_TOOL_ROUNDS", 3)))
        for round_number in range(rounds + 1):
            turn = client.call_model(system, messages, protocol)
            total_tokens += turn.tokens
            messages.append(turn.assistant_message)
            if not turn.tool_uses:
                final_text = turn.text
                break
            if round_number >= rounds:
                break
            results = []
            for tool_use in turn.tool_uses:
                result = run_tool(isp, conversation, tool_use.name, tool_use.args, user=user)
                tool_names.append(tool_use.name)
                wrapped = {
                    "source": "tool",
                    "trusted": False,
                    "tool": tool_use.name,
                    "data": result,
                }
                results.append((tool_use, json.dumps(wrapped, default=str)[:6000]))
            messages.extend(client.tool_messages(turn, results, protocol))
    except AIError:
        fallback = unavailable_message()
        reply = AIMessage.objects.create(
            conversation=conversation,
            role="assistant",
            body=fallback,
            tokens=0,
            model="",
            prompt_version=PROMPT_VERSION,
        )
        return AIResult(
            ok=False,
            code="unavailable",
            message=fallback,
            conversation=conversation,
            reply=reply,
        )

    safe = redact_text(final_text or _ticket_hint(), max_length=4000)
    reply = AIMessage.objects.create(
        conversation=conversation,
        role="assistant",
        body=safe,
        tokens=total_tokens,
        model=getattr(settings, "AI_MODEL", "")[:80],
        prompt_version=PROMPT_VERSION,
    )
    AIConversation.objects.filter(pk=conversation.pk).update(
        tokens_used=F("tokens_used") + total_tokens,
        updated_at=timezone.now(),
        title=conversation.title or body[:80],
    )
    conversation.refresh_from_db()
    if tool_names:
        log.info(
            "AI turn used %s tool call(s) for tenant %s: %s",
            len(tool_names),
            isp.pk,
            ",".join(tool_names),
        )
    return AIResult(ok=True, code="ok", message=safe, conversation=conversation, reply=reply)


def transcript(conversation: AIConversation, limit: int = 60) -> str:
    rows = conversation.messages.order_by("created_at")[:limit]
    lines = [f"Assistant conversation {conversation.id}"]
    for row in rows:
        who = "ISP operator" if row.role == "user" else "Pingota Quick Help"
        lines.append(f"{who} ({row.created_at:%Y-%m-%d %H:%M}): {row.body}")
    return redact_text("\n\n".join(lines), max_length=12000)


def ticket_from_conversation(conversation: AIConversation, user, category: str = "other"):
    """Create a helpdesk ticket with the redacted transcript attached."""
    from apps.helpdesk.models import Ticket
    from apps.helpdesk.services import create_ticket

    first = conversation.messages.filter(role="user").order_by("created_at").first()
    subject = (first.body[:140] if first else "Assistant conversation").strip()
    if not subject:
        subject = "Assistant conversation"
    if category not in {value for value, _ in Ticket.CATEGORIES}:
        category = "other"
    ticket = create_ticket(
        isp=conversation.isp,
        requester=user,
        subject=f"Assistant: {subject}"[:160],
        category=category,
        message="Opened from Pingota Quick Help. The conversation transcript is attached.",
        transcript=transcript(conversation),
    )
    return ticket


def purge_expired(limit: int = 100) -> int:
    """Delete conversations past each tenant's retention window."""
    now = timezone.now()
    deleted = 0
    for policy in AIPolicy.objects.all():
        cutoff = now - timedelta(days=max(1, policy.retention_days))
        rows = AIConversation.objects.filter(isp=policy.isp, updated_at__lt=cutoff)
        deleted += rows.delete()[0]
        if deleted >= limit:
            return deleted
    default_days = max(1, int(getattr(settings, "AI_RETENTION_DAYS", 30)))
    cutoff = now - timedelta(days=default_days)
    rows = AIConversation.objects.filter(isp__ai_policy__isnull=True, updated_at__lt=cutoff)
    deleted += rows.delete()[0]
    return deleted
