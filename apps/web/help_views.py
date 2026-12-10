"""ISP-facing support tickets and the read-only tenant context page."""
from __future__ import annotations

import logging

from django.contrib import messages
from django.http import FileResponse, Http404
from django.shortcuts import get_object_or_404, redirect, render
from django.utils import timezone
from django.views.decorators.http import require_GET, require_POST

from apps.helpdesk.models import Ticket, TicketMessage
from apps.helpdesk.services import (
    add_tenant_reply,
    attachment_is_safe,
    build_ticket_context,
    create_ticket,
    mark_viewed,
)
from apps.tenants.models import AuditLog
from apps.web.admin_views import current_isp, log_staff_action, owner_required, staff_required
from core.security import enforce_request_limit
from django.core.files.storage import default_storage

log = logging.getLogger(__name__)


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
    tickets = Ticket.objects.filter(isp=isp).prefetch_related("messages")[:50]
    unread = sum(ticket.tenant_unread for ticket in tickets)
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
    messages_qs = ticket.messages.filter(is_internal=False).select_related("author")
    return render(
        request,
        "admin/help_ticket.html",
        {
            "active_nav": "help",
            "isp": isp,
            "ticket": ticket,
            "thread": messages_qs,
            "context": build_ticket_context(isp),
            "assistant_available": _assistant_available(isp),
        },
    )


@staff_required
@require_POST
def help_ticket_reply(request, ticket_id):
    blocked = enforce_request_limit(request, "help_reply", limit=20, window=60, json=False)
    if blocked:
        return blocked
    isp = current_isp(request)
    ticket = get_object_or_404(Ticket, pk=ticket_id, isp=isp)
    try:
        add_tenant_reply(ticket, request.user, request.POST.get("body"), upload=request.FILES.get("screenshot"))
    except ValueError as exc:
        messages.error(request, str(exc))
        return redirect("panel:help_ticket", ticket_id=ticket.id)
    messages.success(request, "Reply sent.")
    return redirect("panel:help_ticket", ticket_id=ticket.id)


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
