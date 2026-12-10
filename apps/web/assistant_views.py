"""Quick-help chat UI and actions. All model calls stay server-side."""
from __future__ import annotations

import logging

from django.conf import settings
from django.contrib import messages
from django.http import JsonResponse
from django.shortcuts import get_object_or_404, redirect, render
from django.views.decorators.http import require_GET, require_POST

from apps.assistant.models import AIFeedback, AIConversation, AIMessage
from apps.assistant.services import (
    ask,
    assistant_available,
    ticket_from_conversation,
)
from apps.tenants.models import AuditLog
from apps.web.admin_views import current_isp, log_staff_action, staff_required
from core.security import enforce_request_limit

log = logging.getLogger(__name__)


def _wants_json(request) -> bool:
    if request.headers.get("x-requested-with") == "XMLHttpRequest":
        return True
    return "application/json" in (request.headers.get("accept") or "")


def _conversation_or_404(isp, conversation_id):
    return get_object_or_404(AIConversation, pk=conversation_id, isp=isp)


@staff_required
@require_GET
def assistant_home(request):
    isp = current_isp(request)
    conversations = AIConversation.objects.filter(isp=isp).select_related("user")[:12]
    conversation = None
    conversation_id = (request.GET.get("c") or "").strip()
    if conversation_id:
        conversation = _conversation_or_404(isp, conversation_id)
    elif conversations:
        conversation = conversations[0]
    thread = (
        conversation.messages.select_related("feedback").order_by("created_at")[:60]
        if conversation is not None
        else []
    )
    return render(
        request,
        "admin/assistant.html",
        {
            "active_nav": "help",
            "isp": isp,
            "available": assistant_available(isp),
            "conversations": conversations,
            "conversation": conversation,
            "thread": thread,
        },
    )


@staff_required
@require_POST
def assistant_new(request):
    isp = current_isp(request)
    if not assistant_available(isp):
        messages.error(request, "Quick help is off for this network. Open a ticket instead.")
        return redirect("panel:assistant")
    conversation = AIConversation.objects.create(
        isp=isp, user=request.user, title=""
    )
    return redirect(f"/admin/help/assistant/?c={conversation.id}")


@staff_required
@require_POST
def assistant_send(request):
    isp = current_isp(request)
    wants_json = _wants_json(request)
    blocked = enforce_request_limit(
        request,
        "assistant_message",
        limit=int(getattr(settings, "AI_PER_USER_PER_MINUTE", 12)),
        window=60,
        identifier=str(request.user.pk),
        json=wants_json,
    )
    if blocked:
        return blocked

    conversation = None
    conversation_id = (request.POST.get("conversation") or "").strip()
    if conversation_id:
        conversation = _conversation_or_404(isp, conversation_id)
    result = ask(isp, request.user, request.POST.get("body"), conversation)

    if wants_json:
        return JsonResponse(
            {
                "ok": result.ok,
                "reply": result.message,
                "code": result.code,
                "conversation": str(result.conversation.id) if result.conversation else "",
                "message_id": str(result.reply.id) if result.reply else "",
                "feedback_url": (
                    f"/admin/help/assistant/feedback/{result.reply.id}/" if result.reply else ""
                ),
            }
        )

    if result.ok:
        messages.success(request, "Reply ready.")
    else:
        messages.error(request, result.message)
    if result.conversation:
        return redirect(f"/admin/help/assistant/?c={result.conversation.id}")
    return redirect("panel:assistant")


@staff_required
@require_POST
def assistant_feedback(request, message_id):
    isp = current_isp(request)
    message = get_object_or_404(
        AIMessage, pk=message_id, role="assistant", conversation__isp=isp
    )
    rating = (request.POST.get("rating") or "").strip()
    if rating not in {"up", "down"}:
        if _wants_json(request):
            return JsonResponse({"ok": False, "error": "Choose helpful or not helpful."}, status=400)
        messages.error(request, "Choose helpful or not helpful.")
        return redirect(f"/admin/help/assistant/?c={message.conversation_id}")
    AIFeedback.objects.update_or_create(message=message, defaults={"rating": rating})
    AuditLog.objects.create(
        isp=isp,
        actor=request.user,
        action="assistant.feedback",
        target=str(message.conversation_id)[:120],
        detail=f"rating={rating}",
    )
    if _wants_json(request):
        return JsonResponse({"ok": True, "rating": rating})
    messages.success(request, "Thanks, that helps us improve the guide.")
    return redirect(f"/admin/help/assistant/?c={message.conversation_id}")


@staff_required
@require_POST
def assistant_ticket(request, conversation_id):
    isp = current_isp(request)
    conversation = _conversation_or_404(isp, conversation_id)
    try:
        ticket = ticket_from_conversation(conversation, request.user)
    except ValueError as exc:
        messages.error(request, str(exc))
        return redirect(f"/admin/help/assistant/?c={conversation.id}")
    AuditLog.objects.create(
        isp=isp,
        actor=request.user,
        action="assistant.ticket_created",
        target=str(ticket.id)[:120],
        detail=f"conversation={conversation.id}"[:300],
    )
    log_staff_action(isp, request.user, f"Opened a ticket from quick help ({ticket.id})")
    messages.success(request, "Ticket opened with the conversation attached.")
    return redirect("panel:help_ticket", ticket_id=ticket.id)
