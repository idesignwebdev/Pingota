"""ISP-facing support tickets and the read-only tenant context page."""
from __future__ import annotations

import logging

from django.contrib import messages
from django.http import FileResponse, Http404, JsonResponse
from django.shortcuts import get_object_or_404, redirect, render
from django.utils import timezone
from django.views.decorators.http import require_GET, require_POST

from apps.helpdesk.models import Ticket, TicketMessage
from apps.helpdesk.services import (
    SUPPORT_HOURS_LABEL,
    add_tenant_reply,
    attachment_is_safe,
    build_thread_items,
    build_ticket_context,
    create_ticket,
    heartbeat,
    mark_viewed,
    other_presence,
    poll_ticket,
    serialize_message,
    set_typing,
    visible_messages,
)
from apps.tenants.models import AuditLog
from apps.web.admin_views import current_isp, log_staff_action, owner_required, staff_required
from core.security import enforce_request_limit
from core.times import iso_utc
from django.core.files.storage import default_storage

log = logging.getLogger(__name__)


def _is_ajax(request) -> bool:
    return (
        request.headers.get("X-Requested-With") == "XMLHttpRequest"
        or "application/json" in request.headers.get("Accept", "")
    )


def _assistant_available(isp):
    try:
        from apps.assistant.services import assistant_available

        return assistant_available(isp)
    except Exception:  # noqa: BLE001 - the help page must still load
        return False


@staff_required
@require_GET
def help_center(request):
    isp = current_isp(request)
    from apps.helpdesk.services import annotate_unread

    tickets = annotate_unread(
        Ticket.objects.filter(isp=isp).prefetch_related("messages")[:50], "tenant"
    )
    unread = sum(ticket.unread_n for ticket in tickets)
    return render(
        request,
        "admin/help.html",
        {
            "active_nav": "help",
            "isp": isp,
            "tickets": tickets,
            "unread": unread,
            "assistant_available": _assistant_available(isp),
        },
    )


@staff_required
def help_ticket_new(request):
    isp = current_isp(request)
    if request.method == "POST":
        try:
            ticket = create_ticket(
                isp=isp,
                requester=request.user,
                subject=request.POST.get("subject"),
                category=request.POST.get("category"),
                message=request.POST.get("message"),
                upload=request.FILES.get("screenshot"),
                contact_phone=request.POST.get("contact_phone"),
            )
        except ValueError as exc:
            messages.error(request, str(exc))
            return render(
                request,
                "admin/help_new.html",
                {
                    "active_nav": "help",
                    "isp": isp,
                    "categories": Ticket.CATEGORIES,
                    "values": request.POST,
                },
                status=400,
            )
        AuditLog.objects.create(
            isp=isp,
            actor=request.user,
            action="support.ticket_created",
            target=str(ticket.id)[:120],
            detail=ticket.subject[:300],
        )
        log_staff_action(isp, request.user, f"Opened support ticket {ticket.id}")
        messages.success(request, "Ticket sent to Pingota. Replies appear here and by email.")
        return redirect("panel:help_ticket", ticket_id=ticket.id)
    return render(
        request,
        "admin/help_new.html",
        {"active_nav": "help", "isp": isp, "categories": Ticket.CATEGORIES},
    )


@staff_required
@require_GET
def help_ticket(request, ticket_id):
    isp = current_isp(request)
    ticket = get_object_or_404(Ticket, pk=ticket_id, isp=isp)
    mark_viewed(ticket, "tenant")
    heartbeat(ticket, "tenant")
    messages_qs = visible_messages(ticket, "tenant")
    last_message = messages_qs.last()
    return render(
        request,
        "admin/help_ticket.html",
        {
            "active_nav": "help",
            "isp": isp,
            "ticket": ticket,
            "thread_items": build_thread_items(ticket, messages_qs, "tenant"),
            "last_message_id": str(last_message.pk) if last_message else "",
            "other_presence": other_presence(ticket, "tenant"),
            "support_hours_label": SUPPORT_HOURS_LABEL,
            "context": build_ticket_context(isp),
            "assistant_available": _assistant_available(isp),
        },
    )


@staff_required
@require_POST
def help_ticket_reply(request, ticket_id):
    ajax = _is_ajax(request)
    blocked = enforce_request_limit(
        request, "help_reply", limit=20, window=60, json=ajax,
        identifier=f"{request.user.pk}:{ticket_id}",
    )
    if blocked:
        return blocked
    isp = current_isp(request)
    ticket = get_object_or_404(Ticket, pk=ticket_id, isp=isp)
    try:
        message = add_tenant_reply(
            ticket, request.user, request.POST.get("body"), upload=request.FILES.get("screenshot")
        )
    except ValueError as exc:
        if ajax:
            return JsonResponse({"ok": False, "error": str(exc)}, status=400)
        messages.error(request, str(exc))
        return redirect("panel:help_ticket", ticket_id=ticket.id)
    if ajax:
        ticket.refresh_from_db()
        return JsonResponse(
            {
                "ok": True,
                "status": ticket.status,
                "messages": [serialize_message(message, ticket, "tenant")],
                "message": serialize_message(message, ticket, "tenant"),
                "other_viewed_at": iso_utc(ticket.last_viewed_by_platform_at) or None,
            }
        )
    messages.success(request, "Reply sent.")
    return redirect("panel:help_ticket", ticket_id=ticket.id)


def _poll_ticket(request, ticket_id):
    """Ticket scoped to the caller's ISP for JSON endpoints; 404 (never a
    redirect) when the caller has no membership on that side."""
    membership = getattr(request, "membership", None)
    if membership is None and getattr(request.user, "is_authenticated", False):
        membership = getattr(request.user, "membership", None)
    role_rank = {"readonly": 0, "reseller": 1, "staff": 2, "technician": 2, "owner": 3}
    if membership is None or role_rank.get(getattr(membership, "role", ""), -1) < 2:
        raise Http404()
    return get_object_or_404(Ticket, pk=ticket_id, isp=membership.isp)


@require_GET
def help_ticket_poll(request, ticket_id):
    blocked = enforce_request_limit(
        request, "help_poll", limit=90, window=60, json=True,
        identifier=f"{request.user.pk}:{ticket_id}",
    )
    if blocked:
        return blocked
    ticket = _poll_ticket(request, ticket_id)
    payload = poll_ticket(ticket, "tenant", request.GET.get("after", ""))
    return JsonResponse(payload, headers={"Cache-Control": "no-store"})


@require_POST
def help_ticket_typing(request, ticket_id):
    blocked = enforce_request_limit(
        request, "help_typing", limit=40, window=60, json=True,
        identifier=f"{request.user.pk}:{ticket_id}",
    )
    if blocked:
        return blocked
    ticket = _poll_ticket(request, ticket_id)
    if ticket.status != "closed":
        set_typing(ticket, "tenant")
    return JsonResponse({"ok": True}, headers={"Cache-Control": "no-store"})


@staff_required
@require_POST
def help_ticket_close(request, ticket_id):
    isp = current_isp(request)
    ticket = get_object_or_404(Ticket, pk=ticket_id, isp=isp)
    ticket.status = "closed"
    ticket.closed_at = timezone.now()
    ticket.save(update_fields=["status", "closed_at", "updated_at"])
    TicketMessage.objects.create(ticket=ticket, author=request.user, author_type="system", body="Ticket closed.")
    AuditLog.objects.create(
        isp=isp, actor=request.user, action="support.ticket_closed", target=str(ticket.id)[:120]
    )
    messages.success(request, "Ticket closed.")
    return redirect("panel:help_ticket", ticket_id=ticket.id)


@staff_required
@require_POST
def help_ticket_reopen(request, ticket_id):
    isp = current_isp(request)
    ticket = get_object_or_404(Ticket, pk=ticket_id, isp=isp)
    if ticket.status == "closed":
        ticket.status = "open"
        ticket.closed_at = None
        ticket.save(update_fields=["status", "closed_at", "updated_at"])
        TicketMessage.objects.create(
            ticket=ticket, author=request.user, author_type="system", body="Ticket reopened."
        )
        AuditLog.objects.create(
            isp=isp, actor=request.user, action="support.ticket_reopened", target=str(ticket.id)[:120]
        )
        messages.success(request, "Ticket reopened.")
    return redirect("panel:help_ticket", ticket_id=ticket.id)


@owner_required
@require_POST
def help_ticket_phone_access(request, ticket_id):
    isp = current_isp(request)
    ticket = get_object_or_404(Ticket, pk=ticket_id, isp=isp)
    ticket.share_phone = not ticket.share_phone
    ticket.save(update_fields=["share_phone", "updated_at"])
    AuditLog.objects.create(
        isp=isp,
        actor=request.user,
        action="support.phone_access",
        target=str(ticket.id)[:120],
        detail=f"enabled={ticket.share_phone}",
    )
    messages.success(
        request,
        "Customer phone numbers are now visible to the platform team for this ticket."
        if ticket.share_phone
        else "Customer phone numbers are hidden from the platform team again.",
    )
    return redirect("panel:help_ticket", ticket_id=ticket.id)


@staff_required
@require_GET
def help_attachment(request, message_id):
    isp = current_isp(request)
    message = get_object_or_404(
        TicketMessage, pk=message_id, ticket__isp=isp, is_internal=False
    )
    if not attachment_is_safe(message.attachment) or not default_storage.exists(message.attachment):
        raise Http404()
    return FileResponse(
        default_storage.open(message.attachment, "rb"),
        as_attachment=True,
        filename=message.attachment_name or "screenshot",
    )
