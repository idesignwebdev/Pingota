"""Platform support inbox: filters, ticket page, replies, view-as-ISP."""
from __future__ import annotations

import logging
from datetime import timedelta

from django.conf import settings
from django.contrib import messages
from django.contrib.auth import get_user_model
from django.core.files.storage import default_storage
from django.db.models import Q
from django.http import FileResponse, Http404, JsonResponse
from django.shortcuts import get_object_or_404, redirect, render
from django.utils import timezone
from django.views.decorators.http import require_GET, require_POST

from core.times import iso_utc

from apps.helpdesk.middleware import SUPPORT_VIEW_SESSION_KEY
from apps.helpdesk.models import CannedReply, SupportSession, Ticket, TicketMessage
from apps.helpdesk.services import (
    STATUS_LABELS,
    SUPPORT_HOURS_LABEL,
    add_platform_reply,
    annotate_unread,
    attachment_is_safe,
    build_thread_items,
    build_ticket_context,
    canned_replies,
    heartbeat,
    mark_viewed,
    other_presence,
    poll_ticket,
    serialize_message,
    set_typing,
    unread_counts,
    visible_messages,
)
from apps.tenants.models import AuditLog, Isp
from apps.web.platform_views import (
    paginate,
    platform_required,
    reason_from,
    valid_reason,
    write_audit,
    write_platform_audit,
)
from core.security import enforce_request_limit

log = logging.getLogger(__name__)
User = get_user_model()


def _is_ajax(request) -> bool:
    return (
        request.headers.get("X-Requested-With") == "XMLHttpRequest"
        or "application/json" in request.headers.get("Accept", "")
    )


def platform_members():
    """Assignable platform users: superusers and platform-role group members."""
    return User.objects.filter(
        Q(is_superuser=True) | Q(groups__name__in=["platform staff", "platform owner", "platform finance", "platform support"])
    ).exclude(membership__isnull=False).distinct().order_by("username")


def rich_isp_context(isp) -> dict:
    """Ticket context panel data. No secrets, keys, or customer phones."""
    from apps.addons.models import TenantAddon, Wallet
    from apps.network.models import Customer

    context = build_ticket_context(isp)
    context["addons"] = [
        {
            "name": row.addon.name,
            "code": row.addon.code,
            "status": row.get_status_display(),
            "current": row.is_current,
            "comped": row.comped,
        }
        for row in TenantAddon.objects.filter(isp=isp).select_related("addon")
    ]
    wallet = Wallet.objects.filter(isp=isp).first()
    context["wallet_balance"] = wallet.balance if wallet else None
    context["wallet_low"] = wallet.is_low if wallet else False
    context["customer_count"] = Customer.objects.filter(isp=isp).count()
    context["open_tickets"] = Ticket.objects.filter(isp=isp, status__in=["open", "pending"]).count()
    router_rows = list(isp.routers.all()[:12])
    context["routers"] = [
        {
            "name": router.name,
            "status": router.health_label,
            "last_seen": router.last_seen_at,
        }
        for router in router_rows
    ]
    return context


def ticket_timeline(ticket):
    events = []
    for message in ticket.messages.select_related("author").order_by("created_at"):
        label = {
            "tenant": "ISP reply",
            "platform": "Internal note" if message.is_internal else "Pingota reply",
            "system": "System",
        }.get(message.author_type, "Message")
        events.append((message.created_at, label, (message.author.username if message.author else "")))
    for entry in AuditLog.objects.filter(isp=ticket.isp, target=str(ticket.id)).order_by("created_at"):
        actor = entry.actor.username if entry.actor else "system"
        events.append((entry.created_at, entry.action, actor))
    events.sort(key=lambda item: item[0])
    return events


def _ticket_context_base(request, selected):
    thread_items = []
    last_message_id = ""
    presence = {"other_online": False, "other_last_seen_at": None, "other_role": "tenant"}
    context = {}
    if selected is not None:
        mark_viewed(selected, "platform")
        heartbeat(selected, "platform")
        messages_qs = visible_messages(selected, "platform")
        thread_items = build_thread_items(selected, messages_qs, "platform")
        last = messages_qs.last()
        last_message_id = str(last.pk) if last else ""
        presence = other_presence(selected, "platform")
        context = rich_isp_context(selected.isp)
    return {
        "selected": selected,
        "thread_items": thread_items,
        "last_message_id": last_message_id,
        "other_presence": presence,
        "support_hours_label": SUPPORT_HOURS_LABEL,
        "context": context,
        "canned": canned_replies(),
        "members": platform_members(),
        "support_sessions": (
            SupportSession.objects.filter(ticket=selected).order_by("-created_at")[:5] if selected else []
        ),
        "timeline": ticket_timeline(selected) if selected else [],
        "priorities": Ticket.PRIORITY,
        "statuses": Ticket.STATUS,
    }


@platform_required
@require_GET
def support_inbox(request):
    legacy_ticket = (request.GET.get("t") or "").strip()
    if legacy_ticket:
        return redirect("platform:support_ticket", ticket_id=legacy_ticket)
    status = (request.GET.get("status") or "open").strip().lower()
    if status not in {"open", "pending", "closed", "all"}:
        status = "open"
    category = (request.GET.get("category") or "").strip()
    priority = (request.GET.get("priority") or "").strip()
    tenant_slug = (request.GET.get("tenant") or "").strip()
    assignee = (request.GET.get("assignee") or "").strip()
    unread_only = request.GET.get("unread") == "1"
    q = (request.GET.get("q") or "").strip()

    tickets = Ticket.objects.select_related("isp", "requester", "assigned_to").order_by("-updated_at")
    if status != "all":
        tickets = tickets.filter(status=status)
    if category in {value for value, _ in Ticket.CATEGORIES}:
        tickets = tickets.filter(category=category)
    if priority in {value for value, _ in Ticket.PRIORITY}:
        tickets = tickets.filter(priority=priority)
    if tenant_slug:
        tickets = tickets.filter(isp__slug=tenant_slug)
    if assignee == "me":
        tickets = tickets.filter(assigned_to=request.user)
    elif assignee == "unassigned":
        tickets = tickets.filter(assigned_to__isnull=True)
    elif assignee:
        tickets = tickets.filter(assigned_to_id=assignee)
    if q:
        tickets = tickets.filter(
            Q(subject__icontains=q) | Q(isp__name__icontains=q) | Q(requester__username__icontains=q)
        )
    if unread_only:
        # A ticket is unread for the platform when the ISP wrote after we last looked.
        candidates = list(tickets[:300])
        counts_map = unread_counts(candidates, "platform")
        tickets = [
            ticket
            for ticket in candidates
            if ticket.status != "closed" and counts_map.get(ticket.pk, 0) > 0
        ]
        page_obj_tickets = tickets
        total = len(tickets)
        # Paginate the short list in memory (platform_unread is per-ticket).
        from django.core.paginator import Paginator

        page_obj = Paginator(page_obj_tickets, 25).get_page(request.GET.get("page"))
        tickets_page = page_obj
        querystring = request.GET.copy()
        querystring.pop("page", None)
        querystring_url = querystring.urlencode()
    else:
        page_obj, querystring_url = paginate(request, tickets, per_page=25)
        tickets_page = page_obj
        total = page_obj.paginator.count

    counts = {
        "open": Ticket.objects.filter(status="open").count(),
        "pending": Ticket.objects.filter(status="pending").count(),
        "closed": Ticket.objects.filter(status="closed").count(),
        "unread_tickets": sum(
            1
            for n in unread_counts(
                Ticket.objects.filter(status__in=["open", "pending"]).only(
                    "id", "last_viewed_by_platform_at"
                )[:200],
                "platform",
            ).values()
            if n > 0
        ),
    }
    annotate_unread(list(tickets_page), "platform")
    return render(
        request,
        "admin/platform_support.html",
        {
            "platform_nav": "support",
            "status": status,
            "category": category,
            "priority": priority,
            "tenant_slug": tenant_slug,
            "assignee": assignee,
            "unread_only": unread_only,
            "q": q,
            "tickets": tickets_page,
            "page_obj": page_obj,
            "querystring": querystring_url,
            "total": total,
            "counts": counts,
            "categories": Ticket.CATEGORIES,
            "priorities": Ticket.PRIORITY,
            "tenants": Isp.objects.order_by("name"),
            "members": platform_members(),
        },
    )


@platform_required
@require_GET
def support_ticket(request, ticket_id):
    ticket = get_object_or_404(
        Ticket.objects.select_related("isp", "requester", "assigned_to"), pk=ticket_id
    )
    base = _ticket_context_base(request, ticket)
    base.update(
        {
            "platform_nav": "support",
            "isp_tickets": Ticket.objects.filter(isp=ticket.isp).exclude(pk=ticket.pk).order_by("-updated_at")[:5],
        }
    )
    return render(request, "admin/platform_ticket.html", base)


@platform_required
@require_POST
def support_reply(request, ticket_id):
    ajax = _is_ajax(request)
    blocked = enforce_request_limit(
        request, "platform_support_reply", limit=40, window=60, json=ajax,
        identifier=f"{request.user.pk}:{ticket_id}",
    )
    if blocked:
        return blocked
    ticket = get_object_or_404(Ticket, pk=ticket_id)
    outcome = (request.POST.get("outcome") or "send").strip().lower()
    if outcome not in {"send", "pending", "close"}:
        outcome = "send"
    internal = (
        request.POST.get("composer_mode") == "internal"
        or request.POST.get("internal") in {"on", "true", "1", "internal"}
    )
    previous_status = ticket.status
    created = []
    try:
        reply = add_platform_reply(ticket, request.user, request.POST.get("body"), internal=internal)
    except ValueError as exc:
        if ajax:
            return JsonResponse({"ok": False, "error": str(exc)}, status=400)
        messages.error(request, str(exc))
        return redirect("platform:support_ticket", ticket_id=ticket.id)
    created.append(reply)
    ticket.refresh_from_db()
    if not internal:
        if outcome == "close":
            ticket.status = "closed"
            ticket.closed_at = timezone.now()
            ticket.save(update_fields=["status", "closed_at", "updated_at"])
            created.append(
                TicketMessage.objects.create(
                    ticket=ticket, author=request.user, author_type="system", body="Ticket closed by Pingota."
                )
            )
        elif outcome == "send" and previous_status == "open":
            # Plain "Send" answers without moving the ticket to Waiting-on-ISP.
            ticket.status = "open"
            ticket.save(update_fields=["status", "updated_at"])
        # outcome == "pending": add_platform_reply already set it.
    write_audit(
        request,
        "support.internal_note" if internal else "support.reply",
        isp=ticket.isp,
        target=str(ticket.id)[:120],
        detail=f"{ticket.subject[:200]}; outcome={outcome if not internal else 'internal'}",
    )
    if ajax:
        ticket.refresh_from_db()
        return JsonResponse(
            {
                "ok": True,
                "status": ticket.status,
                "messages": [serialize_message(m, ticket, "platform") for m in created],
                "message": serialize_message(created[0], ticket, "platform"),
                "other_viewed_at": iso_utc(ticket.last_viewed_by_tenant_at) or None,
            }
        )
    if internal:
        messages.success(request, "Internal note saved. The ISP cannot see it.")
    elif outcome == "close":
        messages.success(request, "Reply sent and ticket closed.")
    else:
        messages.success(request, "Reply sent to the ISP.")
    return redirect("platform:support_ticket", ticket_id=ticket.id)


@platform_required
@require_GET
def support_poll(request, ticket_id):
    blocked = enforce_request_limit(
        request, "platform_support_poll", limit=90, window=60, json=True,
        identifier=f"{request.user.pk}:{ticket_id}",
    )
    if blocked:
        return blocked
    ticket = get_object_or_404(Ticket, pk=ticket_id)
    payload = poll_ticket(ticket, "platform", request.GET.get("after", ""))
    return JsonResponse(payload, headers={"Cache-Control": "no-store"})


@platform_required
@require_POST
def support_typing(request, ticket_id):
    blocked = enforce_request_limit(
        request, "platform_support_typing", limit=40, window=60, json=True,
        identifier=f"{request.user.pk}:{ticket_id}",
    )
    if blocked:
        return blocked
    ticket = get_object_or_404(Ticket, pk=ticket_id)
    if ticket.status != "closed":
        set_typing(ticket, "platform")
    return JsonResponse({"ok": True}, headers={"Cache-Control": "no-store"})


@platform_required
@require_POST
def support_update(request, ticket_id):
    ticket = get_object_or_404(Ticket, pk=ticket_id)
    status = (request.POST.get("status") or "").strip()
    priority = (request.POST.get("priority") or "").strip()
    changed = []
    if status in {value for value, _ in Ticket.STATUS} and status != ticket.status:
        ticket.status = status
        ticket.closed_at = timezone.now() if status == "closed" else None
        changed.append(f"status={status}")
    if priority in {value for value, _ in Ticket.PRIORITY} and priority != ticket.priority:
        ticket.priority = priority
        changed.append(f"priority={priority}")
    if changed:
        ticket.save(update_fields=["status", "priority", "closed_at", "updated_at"])
        if any(entry.startswith("status=") for entry in changed):
            TicketMessage.objects.create(
                ticket=ticket,
                author=request.user,
                author_type="system",
                body=f"Status changed to {STATUS_LABELS.get(ticket.status, ticket.status)}.",
            )
        write_audit(
            request,
            "support.update",
            isp=ticket.isp,
            target=str(ticket.id)[:120],
            detail="; ".join(changed),
        )
        messages.success(request, "Ticket updated.")
    else:
        messages.info(request, "No change to save.")
    return redirect("platform:support_ticket", ticket_id=ticket.id)


@platform_required
@require_POST
def support_assign(request, ticket_id):
    ticket = get_object_or_404(Ticket, pk=ticket_id)
    member_id = (request.POST.get("member_id") or "").strip()
    if member_id in {"", "me"}:
        assignee = request.user
    elif member_id == "none":
        assignee = None
    else:
        assignee = get_object_or_404(platform_members(), pk=member_id)
    ticket.assigned_to = assignee
    ticket.save(update_fields=["assigned_to", "updated_at"])
    TicketMessage.objects.create(
        ticket=ticket,
        author=request.user,
        author_type="system",
        body=f"Assigned to {assignee.username}." if assignee else "Ticket unassigned.",
    )
    write_audit(
        request,
        "support.assign",
        isp=ticket.isp,
        target=str(ticket.id)[:120],
        detail=f"assigned_to={assignee.username if assignee else 'unassigned'}",
    )
    messages.success(request, f"Ticket assigned to {assignee.username}." if assignee else "Ticket unassigned.")
    return redirect("platform:support_ticket", ticket_id=ticket.id)


@platform_required
@require_POST
def support_close(request, ticket_id):
    ticket = get_object_or_404(Ticket, pk=ticket_id)
    ticket.status = "closed"
    ticket.closed_at = timezone.now()
    ticket.save(update_fields=["status", "closed_at", "updated_at"])
    TicketMessage.objects.create(
        ticket=ticket, author=request.user, author_type="system", body="Ticket closed by Pingota."
    )
    write_audit(request, "support.close", isp=ticket.isp, target=str(ticket.id)[:120])
    messages.success(request, "Ticket closed.")
    return redirect("platform:support_ticket", ticket_id=ticket.id)


@platform_required
@require_POST
def support_reopen(request, ticket_id):
    ticket = get_object_or_404(Ticket, pk=ticket_id)
    if ticket.status == "closed":
        ticket.status = "open"
        ticket.closed_at = None
        ticket.save(update_fields=["status", "closed_at", "updated_at"])
        TicketMessage.objects.create(
            ticket=ticket, author=request.user, author_type="system", body="Ticket reopened by Pingota."
        )
        write_audit(request, "support.reopen", isp=ticket.isp, target=str(ticket.id)[:120])
        messages.success(request, "Ticket reopened.")
    return redirect("platform:support_ticket", ticket_id=ticket.id)


@platform_required
@require_POST
def support_phone_access(request, ticket_id):
    """Platform staff can hide phones again; only the ISP can grant access."""
    ticket = get_object_or_404(Ticket, pk=ticket_id)
    if not ticket.share_phone:
        messages.error(
            request,
            "Phone numbers stay hidden until the ISP allows access on this ticket.",
        )
        return redirect("platform:support_ticket", ticket_id=ticket.id)
    ticket.share_phone = False
    ticket.save(update_fields=["share_phone", "updated_at"])
    write_audit(
        request,
        "support.phone_access",
        isp=ticket.isp,
        target=f"ticket:{ticket.id}",
        detail="phone access hidden by platform",
    )
    messages.success(request, "Phone numbers are hidden in support view again.")
    return redirect("platform:support_ticket", ticket_id=ticket.id)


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
    return redirect("platform:support_ticket", ticket_id=request.POST.get("ticket_id")) if request.POST.get("ticket_id") else redirect("platform:support")


def start_support_view(request, *, isp, ticket=None, reason=""):
    """Create the time-boxed read-only session and point the browser at the ISP panel."""
    minutes = int(getattr(settings, "SUPPORT_VIEW_MINUTES", 30))
    SupportSession.objects.filter(platform_user=request.user, ended_at__isnull=True).update(
        ended_at=timezone.now()
    )
    session = SupportSession.objects.create(
        isp=isp,
        platform_user=request.user,
        ticket=ticket,
        reason=reason[:300],
        ticket_grants_phone=bool(ticket and ticket.share_phone),
        expires_at=timezone.now() + timedelta(minutes=minutes),
    )
    request.session[SUPPORT_VIEW_SESSION_KEY] = {
        "session_id": str(session.id),
        "tenant_id": str(isp.id),
        "expires_at": iso_utc(session.expires_at),
        "can_see_phones": bool(ticket and ticket.share_phone),
    }
    write_audit(
        request,
        "support.view_as_tenant",
        isp=isp,
        target=f"ticket:{ticket.id}" if ticket else isp.slug,
        detail=f"reason={reason}; expires_in={minutes}m; phone_access={bool(ticket and ticket.share_phone)}",
    )
    return session, minutes


@platform_required
@require_POST
def support_view_as(request, ticket_id):
    ticket = get_object_or_404(Ticket, pk=ticket_id)
    if not valid_reason(request, action_label="starting a view of the ISP panel"):
        return redirect("platform:support_ticket", ticket_id=ticket.id)
    _, minutes = start_support_view(request, isp=ticket.isp, ticket=ticket, reason=reason_from(request))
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
        session = SupportSession.objects.filter(pk=data["session_id"], ended_at__isnull=True).select_related("isp").first()
        if session:
            SupportSession.objects.filter(pk=session.pk).update(ended_at=timezone.now())
            write_audit(
                request,
                "support.view_as_end",
                isp=session.isp,
                target=f"ticket:{session.ticket_id or ''}",
                detail=f"support_session={session.pk}",
            )
            if ticket_id:
                return redirect("platform:support_ticket", ticket_id=ticket_id)
            return redirect("platform:support")
    messages.info(request, "Support view ended.")
    if ticket_id:
        return redirect("platform:support_ticket", ticket_id=ticket_id)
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
