"""Admin support inbox, quick replies, and confirmed quick actions."""
from __future__ import annotations

import logging
import time

from django.conf import settings
from django.contrib import messages
from django.db.models import Q, Sum
from django.http import JsonResponse
from django.shortcuts import get_object_or_404, redirect, render
from django.urls import reverse
from django.utils import timezone
from django.utils.dateparse import parse_datetime
from django.views.decorators.http import require_GET, require_POST

from apps.accounts.models import Membership
from apps.addons.services import send_sms
from apps.billing import mpesa
from apps.billing.models import Payment, WebhookEvent
from apps.billing.service import settle_payment
from apps.network.models import AccessGrant, Conversation, Customer, Message, QuickReply, Voucher
from apps.network.provisioning import activate_grant
from apps.network.router_actions import write_audit_log
from apps.network.support import build_customer_context, mark_agent_online
from apps.web.admin_views import current_isp, log_staff_action, staff_required
from core.security import enforce_request_limit
from core.times import format_time, iso_utc

log = logging.getLogger(__name__)


def _sms_outcome(result):
    """Accept SMSResult, or the old ``(ok, message)`` tuple used by tests."""
    if isinstance(result, tuple):
        return bool(result[0]), str(result[1])
    return bool(result.ok), str(result.message)


def _serialize_msg(msg: Message) -> dict:
    return {
        "id": str(msg.id),
        "sender_type": msg.sender_type,
        "sender_name": msg.sender_user.username if msg.sender_user else msg.sender_type,
        "body": msg.body,
        "created_at": iso_utc(msg.created_at),
        "time_label": format_time(msg.created_at),
    }


@staff_required
@require_GET
def support_inbox(request):
    isp = current_isp(request)
    mark_agent_online(isp.id)

    tab = (request.GET.get("status") or "open").strip().lower()
    if tab not in {"open", "assigned", "closed"}:
        tab = "open"

    conversations = (
        Conversation.objects.filter(isp=isp, status=tab)
        .select_related("router", "customer", "assigned_to")
        .order_by("-updated_at")[:50]
    )

    counts = {
        "open": Conversation.objects.filter(isp=isp, status="open").count(),
        "assigned": Conversation.objects.filter(isp=isp, status="assigned").count(),
        "closed": Conversation.objects.filter(isp=isp, status="closed").count(),
        "open_unread": Conversation.objects.filter(isp=isp, status="open").aggregate(
            total=Sum("unread_agent")
        )["total"]
        or 0,
        "assigned_unread": Conversation.objects.filter(isp=isp, status="assigned").aggregate(
            total=Sum("unread_agent")
        )["total"]
        or 0,
    }

    conv_id = (request.GET.get("c") or "").strip()
    active_conv = None
    if conv_id:
        active_conv = (
            Conversation.objects.filter(isp=isp, pk=conv_id)
            .select_related("router", "customer", "assigned_to")
            .first()
        )
    if active_conv is None and conversations:
        active_conv = conversations[0]

    chat_messages = []
    ctx = None
    if active_conv is not None:
        if active_conv.unread_agent:
            Conversation.objects.filter(pk=active_conv.pk).update(unread_agent=0)
            active_conv.unread_agent = 0
        chat_messages = list(active_conv.messages.select_related("sender_user").order_by("created_at")[:100])
        ctx = build_customer_context(
            isp,
            mac=active_conv.mac_address,
            ip=active_conv.ip_address,
            router=active_conv.router,
            customer=active_conv.customer,
        )

    quick_replies = QuickReply.objects.filter(isp=isp)
    members = Membership.objects.filter(isp=isp).select_related("user").order_by("user__username")

    return render(
        request,
        "admin/support.html",
        {
            "active_nav": "support",
            "isp": isp,
            "tab": tab,
            "counts": counts,
            "conversations": conversations,
            "active_conv": active_conv,
            "chat_messages": chat_messages,
            "customer_ctx": ctx,
            "quick_replies": quick_replies,
            "members": members,
            "mpesa_check": request.session.pop("support_mpesa_check", None),
        },
    )


@staff_required
@require_POST
def support_reply(request, conv_id):
    blocked = enforce_request_limit(request, "support_reply", limit=60, window=60, json=True)
    if blocked:
        return blocked

    isp = current_isp(request)
    mark_agent_online(isp.id)
    conv = get_object_or_404(Conversation, pk=conv_id, isp=isp)
    body = (request.POST.get("body") or "").strip()[:1000]
    if not body:
        return JsonResponse({"ok": False, "error": "Reply cannot be empty."}, status=400)

    msg = Message.objects.create(
        conversation=conv,
        sender_type="agent",
        sender_user=request.user,
        body=body,
    )
    update_fields = ["updated_at", "unread_agent"]
    conv.unread_agent = 0
    if conv.status == "open" and conv.assigned_to is None:
        conv.assigned_to = request.user
        conv.status = "assigned"
        update_fields.extend(["assigned_to", "status"])
    conv.save(update_fields=update_fields)

    sms_note = ""
    if conv.offline_fallback and conv.phone:
        result = send_sms(isp, conv.phone, body, "chat_fallback", actor=request.user)
        ok, info = _sms_outcome(result)
        sms_note = info
        write_audit_log(
            isp,
            request.user,
            "support.sms_reply",
            router=conv.router,
            target=conv.phone,
            detail=f"ok={ok}; {info}",
            request=request,
        )

    if request.headers.get("X-Requested-With") == "XMLHttpRequest" or "application/json" in request.headers.get("Accept", ""):
        return JsonResponse({"ok": True, "message": _serialize_msg(msg), "sms_note": sms_note})
    if sms_note:
        messages.info(request, sms_note)
    return redirect(f"{reverse('panel:support_inbox')}?status={conv.status}&c={conv.id}")


@staff_required
@require_GET
def support_poll(request, conv_id):
    isp = current_isp(request)
    mark_agent_online(isp.id)
    conv = get_object_or_404(Conversation, pk=conv_id, isp=isp)

    after_raw = (request.GET.get("after") or "").strip()
    after_dt = parse_datetime(after_raw) if after_raw else None

    def _fetch():
        qs = conv.messages.select_related("sender_user").order_by("created_at")
        if after_dt is not None:
            qs = qs.filter(created_at__gt=after_dt)
        return list(qs[:50])

    msgs = _fetch()
    if not msgs and not getattr(settings, "TESTING", False) and request.GET.get("wait") == "1":
        for _ in range(8):
            time.sleep(0.5)
            msgs = _fetch()
            if msgs:
                break

    if msgs and conv.unread_agent:
        Conversation.objects.filter(pk=conv.pk).update(unread_agent=0)

    return JsonResponse(
        {"ok": True, "status": conv.status, "messages": [_serialize_msg(m) for m in msgs]},
        headers={"Cache-Control": "no-store"},
    )


@staff_required
@require_POST
def support_assign(request, conv_id):
    isp = current_isp(request)
    conv = get_object_or_404(Conversation, pk=conv_id, isp=isp)
    member_id = (request.POST.get("member_id") or "").strip()
    if member_id == "me" or not member_id:
        assignee = request.user
    else:
        member = get_object_or_404(Membership, pk=member_id, isp=isp)
        assignee = member.user

    conv.assigned_to = assignee
    conv.status = "assigned"
    conv.save(update_fields=["assigned_to", "status", "updated_at"])
    Message.objects.create(
        conversation=conv,
        sender_type="system",
        body=f"Assigned to {assignee.username}",
    )
    write_audit_log(
        isp,
        request.user,
        "support.assign",
        router=conv.router,
        target=str(conv.id),
        detail=f"assigned_to={assignee.username}",
        request=request,
    )
    messages.success(request, f"Conversation assigned to {assignee.username}.")
    return redirect(f"{reverse('panel:support_inbox')}?status=assigned&c={conv.id}")


@staff_required
@require_POST
def support_close(request, conv_id):
    isp = current_isp(request)
    conv = get_object_or_404(Conversation, pk=conv_id, isp=isp)
    conv.status = "closed"
    conv.closed_at = timezone.now()
    conv.save(update_fields=["status", "closed_at", "updated_at"])
    Message.objects.create(conversation=conv, sender_type="system", body="Conversation closed.")
    write_audit_log(
        isp,
        request.user,
        "support.close",
        router=conv.router,
        target=str(conv.id),
        request=request,
    )
    messages.success(request, "Conversation closed.")
    return redirect(f"{reverse('panel:support_inbox')}?status=closed&c={conv.id}")


@staff_required
@require_POST
def quick_reply_create(request):
    isp = current_isp(request)
    title = (request.POST.get("title") or "").strip()[:60]
    body = (request.POST.get("body") or "").strip()[:500]
    if not title or not body:
        messages.error(request, "Provide both a title and reply text.")
        return redirect("panel:support_inbox")
    QuickReply.objects.create(isp=isp, title=title, body=body)
    messages.success(request, f"Quick reply '{title}' saved.")
    return redirect(request.META.get("HTTP_REFERER") or reverse("panel:support_inbox"))


@staff_required
@require_POST
def quick_reply_delete(request, reply_id):
    isp = current_isp(request)
    qr = get_object_or_404(QuickReply, pk=reply_id, isp=isp)
    qr.delete()
    messages.success(request, "Quick reply deleted.")
    return redirect(request.META.get("HTTP_REFERER") or reverse("panel:support_inbox"))


# ---------------------------------------------------------------------------
# Confirmed + audit-logged agent quick actions
# ---------------------------------------------------------------------------

@staff_required
@require_POST
def support_reactivate(request, conv_id):
    blocked = enforce_request_limit(request, "support_quick_action", limit=20, window=60, json=False)
    if blocked:
        return blocked

    isp = current_isp(request)
    conv = get_object_or_404(Conversation, pk=conv_id, isp=isp)
    customer = conv.customer or (
        Customer.objects.filter(isp=isp, mac_address=conv.mac_address).first() if conv.mac_address else None
    )
    if customer is None:
        messages.error(request, "No customer record found for this device.")
        return redirect(f"{reverse('panel:support_inbox')}?status={conv.status}&c={conv.id}")

    grant = AccessGrant.objects.filter(isp=isp, customer=customer).order_by("-started_at").first()
    if grant is None:
        messages.error(request, "No pass found to re-activate.")
        return redirect(f"{reverse('panel:support_inbox')}?status={conv.status}&c={conv.id}")

    try:
        activate_grant(grant)
        detail = f"Re-synced grant {grant.id} ({grant.package.name}) to router."
        Message.objects.create(conversation=conv, sender_type="system", body=detail)
        messages.success(request, detail)
    except Exception as exc:  # noqa: BLE001
        detail = f"Re-sync failed: {exc}"
        messages.error(request, detail)

    write_audit_log(
        isp,
        request.user,
        "support.reactivate_user",
        router=grant.router or conv.router,
        target=conv.mac_address or str(customer.id),
        detail=detail,
        request=request,
    )
    log_staff_action(isp, request.user, f"reactivate {conv.mac_address}", grant=grant, router=grant.router)
    return redirect(f"{reverse('panel:support_inbox')}?status={conv.status}&c={conv.id}")


@staff_required
@require_POST
def support_resend_voucher(request, conv_id):
    blocked = enforce_request_limit(request, "support_quick_action", limit=20, window=60, json=False)
    if blocked:
        return blocked

    isp = current_isp(request)
    conv = get_object_or_404(Conversation, pk=conv_id, isp=isp)
    customer = conv.customer or (
        Customer.objects.filter(isp=isp, mac_address=conv.mac_address).first() if conv.mac_address else None
    )
    phone = (request.POST.get("phone") or conv.phone or (customer.phone if customer else "") or "").strip()
    if not phone:
        messages.error(request, "No phone number on file for SMS delivery.")
        return redirect(f"{reverse('panel:support_inbox')}?status={conv.status}&c={conv.id}")

    voucher = Voucher.objects.filter(isp=isp, redeemed_by=customer).order_by("-redeemed_at").first() if customer else None
    grant = AccessGrant.objects.filter(isp=isp, customer=customer).order_by("-started_at").first() if customer else None

    if voucher:
        sms_text = f"{isp.name}: Your voucher code is {voucher.code} ({voucher.package.name})."
    elif grant:
        sms_text = f"{isp.name}: Your pass support code is {grant.display_support_code} ({grant.package.name})."
    else:
        messages.error(request, "No voucher or pass found for this customer.")
        return redirect(f"{reverse('panel:support_inbox')}?status={conv.status}&c={conv.id}")

    ok, info = _sms_outcome(
        send_sms(isp, phone, sms_text, "voucher_resend", actor=request.user)
    )
    write_audit_log(
        isp,
        request.user,
        "support.resend_voucher",
        router=conv.router,
        target=phone,
        detail=f"ok={ok}; {info}",
        request=request,
    )
    if ok:
        Message.objects.create(conversation=conv, sender_type="system", body=f"Voucher/code SMS sent to {phone}.")
        messages.success(request, info)
    else:
        messages.error(request, info)
    return redirect(f"{reverse('panel:support_inbox')}?status={conv.status}&c={conv.id}")


@staff_required
@require_POST
def support_check_mpesa(request, conv_id):
    blocked = enforce_request_limit(request, "support_quick_action", limit=20, window=60, json=False)
    if blocked:
        return blocked

    isp = current_isp(request)
    conv = get_object_or_404(Conversation, pk=conv_id, isp=isp)
    code = (request.POST.get("mpesa_code") or "").strip().upper()[:60]
    activate_flag = request.POST.get("activate") == "1"

    if not code:
        messages.error(request, "Enter an M-Pesa receipt or checkout code.")
        return redirect(f"{reverse('panel:support_inbox')}?status={conv.status}&c={conv.id}")

    payment = (
        Payment.objects.filter(isp=isp)
        .filter(
            Q(mpesa_receipt__iexact=code)
            | Q(provider_reference__iexact=code)
            | Q(checkout_request_id__iexact=code)
            | Q(reference__iexact=code)
        )
        .select_related("package", "customer")
        .first()
    )
    webhook_match = None
    if payment is None:
        webhook_match = WebhookEvent.objects.filter(provider="mpesa", payload__icontains=code).first()

    result = {
        "code": code,
        "found": bool(payment or webhook_match),
        "status": payment.status if payment else ("callback_found" if webhook_match else "unmatched"),
        "amount": f"{payment.currency} {payment.amount:,.0f}" if payment else "-",
        "payment_id": str(payment.id) if payment else "",
        "can_activate": False,
        "detail": "",
    }

    if payment and payment.status == "pending":
        try:
            daraja = mpesa.query_stk_status(payment)
            res_code = str(daraja.get("ResultCode", ""))
            result["detail"] = str(daraja.get("ResultDesc") or f"Daraja ResultCode={res_code}")
            if res_code == "0":
                result["status"] = "paid_at_daraja"
                result["can_activate"] = True
                if activate_flag:
                    settle_payment(payment, provider_reference=code, raw=daraja)
                    result["status"] = "paid"
                    result["can_activate"] = False
                    messages.success(request, f"Payment {code} verified and activated.")
        except mpesa.MpesaError as exc:
            result["detail"] = str(exc)
    elif payment and payment.status == "paid":
        result["detail"] = "Already settled in Pingota."
        if activate_flag and payment.grant is None:
            settle_payment(payment, provider_reference=code)
            messages.success(request, f"Pass activated for {code}.")
    elif webhook_match:
        result["detail"] = f"Matched raw M-Pesa callback event {webhook_match.event_id}."
    else:
        result["detail"] = "No matching payment or M-Pesa callback found."

    request.session["support_mpesa_check"] = result
    write_audit_log(
        isp,
        request.user,
        "support.check_mpesa",
        router=conv.router,
        target=code,
        detail=f"status={result['status']}; activate={activate_flag}",
        request=request,
    )
    return redirect(f"{reverse('panel:support_inbox')}?status={conv.status}&c={conv.id}")
