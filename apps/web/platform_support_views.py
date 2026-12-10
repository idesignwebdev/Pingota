"""Platform support inbox: filters, thread, context, assignments, view-as."""
from __future__ import annotations

import logging
from datetime import timedelta

from django.conf import settings
from django.contrib import messages
from django.contrib.auth import get_user_model
from django.core.files.storage import default_storage
from django.http import FileResponse, Http404
from django.shortcuts import get_object_or_404, redirect, render
from django.utils import timezone
from django.views.decorators.http import require_GET, require_POST

from apps.helpdesk.middleware import SUPPORT_VIEW_SESSION_KEY
from apps.helpdesk.models import CannedReply, SupportSession, Ticket, TicketMessage
from apps.helpdesk.services import (
    add_platform_reply,
    attachment_is_safe,
    build_ticket_context,
    canned_replies,
    mark_viewed,
)
from apps.tenants.models import AuditLog, Isp
from apps.web.platform_views import platform_required, write_platform_audit
from core.security import enforce_request_limit

log = logging.getLogger(__name__)
User = get_user_model()


@platform_required
@require_GET
def support_inbox(request):
    status = (request.GET.get("status") or "open").strip().lower()
    if status not in {"open", "pending", "closed", "all"}:
        status = "open"
    tenant_slug = (request.GET.get("tenant") or "").strip()
    q = (request.GET.get("q") or "").strip()

    tickets = Ticket.objects.select_related("isp", "requester", "assigned_to").order_by("-updated_at")
    if status != "all":
        tickets = tickets.filter(status=status)
    if tenant_slug:
        tickets = tickets.filter(isp__slug=tenant_slug)
    if q:
        from django.db.models import Q

        tickets = tickets.filter(
            Q(subject__icontains=q)
            | Q(isp__name__icontains=q)
            | Q(requester__username__icontains=q)
        )
    tickets = tickets[:80]
    counts = {
        "open": Ticket.objects.filter(status="open").count(),
        "pending": Ticket.objects.filter(status="pending").count(),
        "closed": Ticket.objects.filter(status="closed").count(),
    }
    selected = None
    ticket_id = (request.GET.get("t") or "").strip()
    if ticket_id:
        selected = (
            Ticket.objects.filter(pk=ticket_id)
            .select_related("isp", "requester", "assigned_to")
            .first()
        )
    if selected is None and tickets:
        selected = tickets[0]
    thread = []
    context = {}
    if selected is not None:
        mark_viewed(selected, "platform")
        thread = list(selected.messages.select_related("author").order_by("created_at"))
        context = build_ticket_context(selected.isp)

    return render(
        request,
        "admin/platform_support.html",
        {
            "platform_nav": "support",
            "status": status,
            "tenant_slug": tenant_slug,
            "q": q,
            "tickets": tickets,
            "counts": counts,
            "selected": selected,
            "thread": thread,
            "context": context,
            "tenants": Isp.objects.order_by("name"),
            "canned": canned_replies(),
            "members": User.objects.filter(is_superuser=True, is_active=True).order_by("username"),
            "support_sessions": (
                SupportSession.objects.filter(ticket=selected).order_by("-created_at")[:5]
                if selected
                else []
            ),
        },
    )


@platform_required
@require_POST
def support_reply(request, ticket_id):
    blocked = enforce_request_limit(request, "platform_support_reply", limit=40, window=60, json=False)
    if blocked:
        return blocked
    ticket = get_object_or_404(Ticket, pk=ticket_id)
    internal = request.POST.get("internal") == "on"
    try:
        add_platform_reply(ticket, request.user, request.POST.get("body"), internal=internal)
    except ValueError as exc:
        messages.error(request, str(exc))
        return redirect(f"/platform/support/?t={ticket.id}")
    AuditLog.objects.create(
        isp=ticket.isp,
        actor=request.user,
        action="support.internal_note" if internal else "support.reply",
        target=str(ticket.id)[:120],
        detail=ticket.subject[:300],
    )
    messages.success(request, "Internal note saved." if internal else "Reply sent to the ISP.")
    return redirect(f"/platform/support/?t={ticket.id}")


@platform_required
@require_POST
def support_assign(request, ticket_id):
    ticket = get_object_or_404(Ticket, pk=ticket_id)
    member_id = (request.POST.get("member_id") or "").strip()
    if member_id in {"", "me"}:
        assignee = request.user
    else:
        assignee = get_object_or_404(User, pk=member_id, is_superuser=True)
    ticket.assigned_to = assignee
    ticket.save(update_fields=["assigned_to", "updated_at"])
    AuditLog.objects.create(
        isp=ticket.isp,
        actor=request.user,
        action="support.assign",
        target=str(ticket.id)[:120],
        detail=f"assigned_to={assignee.username}",
    )
    messages.success(request, f"Ticket assigned to {assignee.username}.")
    return redirect(f"/platform/support/?t={ticket.id}")


@platform_required
@require_POST
def support_close(request, ticket_id):
    ticket = get_object_or_404(Ticket, pk=ticket_id)
    ticket.status = "closed"
    ticket.closed_at = timezone.now()
    ticket.save(update_fields=["status", "closed_at", "updated_at"])
    TicketMessage.objects.create(
        ticket=ticket, author=request.user, author_type="platform", body="Ticket closed by Pingota."
    )
    AuditLog.objects.create(
        isp=ticket.isp, actor=request.user, action="support.close", target=str(ticket.id)[:120]
    )
    messages.success(request, "Ticket closed.")
    return redirect(f"/platform/support/?t={ticket.id}")


@platform_required
@require_POST
def support_phone_access(request, ticket_id):
    ticket = get_object_or_404(Ticket, pk=ticket_id)
    ticket.share_phone = not ticket.share_phone
    ticket.save(update_fields=["share_phone", "updated_at"])
    write_platform_audit(
        request,
        "support.phone_access",
        target=f"ticket:{ticket.id}",
        detail=f"tenant={ticket.isp.slug}; enabled={ticket.share_phone}",
    )
    messages.success(
        request,
        "Phone access toggled. This follows the tenant's choice on the ticket."
        if ticket.share_phone
        else "Phone numbers are hidden in support view again.",
    )
    return redirect(f"/platform/support/?t={ticket.id}")


@platform_required
@require_POST
def support_canned_create(request):
    title = (request.POST.get("title") or "").strip()[:80]
    body = (request.POST.get("body") or "").strip()[:2000]
    if not title or not body:
        messages.error(request, "A canned reply needs a title and text.")
        return redirect("platform:support")
    CannedReply.objects.create(title=title, body=body)
    write_platform_audit(request, "support.canned_create", target=title)
    messages.success(request, "Canned reply saved.")
    return redirect("platform:support")


@platform_required
@require_POST
def support_view_as(request, ticket_id):
    ticket = get_object_or_404(Ticket, pk=ticket_id)
    reason = (request.POST.get("reason") or "").strip()
    if len(reason) < 5:
        messages.error(request, "Give a reason of at least five characters before viewing as the tenant.")
        return redirect(f"/platform/support/?t={ticket.id}")
    minutes = int(getattr(settings, "SUPPORT_VIEW_MINUTES", 30))
    SupportSession.objects.filter(
        platform_user=request.user, ended_at__isnull=True
    ).update(ended_at=timezone.now())
    session = SupportSession.objects.create(
        isp=ticket.isp,
        platform_user=request.user,
        ticket=ticket,
        reason=reason[:300],
        ticket_grants_phone=ticket.share_phone,
        expires_at=timezone.now() + timedelta(minutes=minutes),
    )
    request.session[SUPPORT_VIEW_SESSION_KEY] = {
        "session_id": str(session.id),
        "tenant_id": str(ticket.isp_id),
        "expires_at": session.expires_at.isoformat(),
        "can_see_phones": ticket.share_phone,
    }
    AuditLog.objects.create(
        isp=ticket.isp,
        actor=request.user,
        action="support.view_as_tenant",
        target=str(ticket.id)[:120],
        detail=f"reason={reason}; expires_in={minutes}m; phone_access={ticket.share_phone}",
    )
    messages.warning(
        request,
        f"Read-only support view for {ticket.isp.name} started. It ends in {minutes} minutes.",
    )
    return redirect("/admin/")


@platform_required
@require_GET
def support_exit_view(request):
    data = request.session.pop(SUPPORT_VIEW_SESSION_KEY, None)
    ticket_id = (request.GET.get("t") or "").strip()
    if data and data.get("session_id"):
        session = SupportSession.objects.filter(
            pk=data["session_id"], ended_at__isnull=True
        ).select_related("isp").first()
        if session:
            SupportSession.objects.filter(pk=session.pk).update(ended_at=timezone.now())
            AuditLog.objects.create(
                isp=session.isp,
                actor=request.user,
                action="support.view_as_end",
                target=f"ticket:{session.ticket_id or ''}",
                detail=f"support_session={session.pk}",
            )
            write_platform_audit(
                request,
                "support.view_as_end",
                target=session.isp.slug,
                detail=f"support_session={session.pk}",
            )
    messages.info(request, "Support view ended.")
    if ticket_id:
        return redirect(f"/platform/support/?t={ticket_id}")
    return redirect("platform:support")


@platform_required
@require_GET
def support_attachment(request, message_id):
    message = get_object_or_404(TicketMessage, pk=message_id, is_internal=False)
    if not attachment_is_safe(message.attachment) or not default_storage.exists(message.attachment):
        raise Http404()
    return FileResponse(
        default_storage.open(message.attachment, "rb"),
        as_attachment=True,
        filename=message.attachment_name or "screenshot",
    )
