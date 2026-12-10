"""Guest captive-portal support chat endpoints (works before login)."""
from __future__ import annotations

import time

from django.conf import settings
from django.db.models import F
from django.http import JsonResponse
from django.utils.dateparse import parse_datetime
from django.views.decorators.http import require_GET, require_POST

from apps.billing.service import mac_from_request
from apps.network.models import Conversation, Customer, Message
from apps.network.support import (
    MAX_MESSAGE_LENGTH,
    MAX_OPEN_CHATS_PER_MAC,
    is_agent_online,
    sign_chat_token,
    verify_chat_token,
)
from apps.tenants.models import Router
from apps.web.portal_views import _portal_router, portal_access_json
from core.security import enforce_identifier_limit, enforce_request_limit, get_client_ip
from core.times import format_time, iso_utc


def _token_from_request(request) -> str:
    return (
        request.headers.get("X-Chat-Token")
        or request.POST.get("token")
        or request.GET.get("token")
        or request.COOKIES.get("pingota_chat_token")
        or ""
    ).strip()


def _serialize_message(msg: Message) -> dict:
    return {
        "id": str(msg.id),
        "sender_type": msg.sender_type,
        "body": msg.body,
        "created_at": iso_utc(msg.created_at),
        "time_label": format_time(msg.created_at),
    }


@portal_access_json
@require_GET
def chat_init(request, isp):
    mac = mac_from_request(request)
    ip = (request.GET.get("ip") or "").strip()[:45] or get_client_ip(request)
    router = _portal_router(request, isp)
    router_id = str(router.id) if router else ""

    existing_token = _token_from_request(request)
    claims = verify_chat_token(existing_token, isp.id)
    if claims:
        mac = mac or claims.get("mac", "")
        ip = ip or claims.get("ip", "")
        router_id = router_id or claims.get("router", "")
        token = existing_token
    else:
        token = sign_chat_token(isp.id, mac=mac, ip=ip, router_id=router_id)

    conv = None
    conv_id = (request.GET.get("conversation_id") or "").strip()
    if conv_id:
        conv = Conversation.objects.filter(pk=conv_id, isp=isp).first()
    if conv is None and mac:
        conv = (
            Conversation.objects.filter(isp=isp, mac_address=mac, status__in=["open", "assigned"])
            .order_by("-updated_at")
            .first()
        )

    messages = [_serialize_message(m) for m in conv.messages.order_by("created_at")[:50]] if conv else []
    resp = JsonResponse(
        {
            "ok": True,
            "token": token,
            "agent_online": is_agent_online(isp.id),
            "conversation_id": str(conv.id) if conv else "",
            "status": conv.status if conv else "",
            "messages": messages,
            "max_length": MAX_MESSAGE_LENGTH,
        },
        headers={"Cache-Control": "no-store"},
    )
    resp.set_cookie(
        "pingota_chat_token",
        token,
        max_age=86400,
        httponly=False,
        samesite="Lax",
        secure=settings.SESSION_COOKIE_SECURE,
    )
    return resp


@portal_access_json
@require_POST
def chat_send(request, isp):
    # Basic honeypot check against automated spam
    if (request.POST.get("website") or "").strip():
        return JsonResponse({"ok": False, "error": "Invalid request."}, status=400)

    token = _token_from_request(request)
    claims = verify_chat_token(token, isp.id)
    if not claims:
        return JsonResponse({"ok": False, "error": "Invalid or expired chat token."}, status=403)

    blocked_ip = enforce_request_limit(request, "chat_send_ip", limit=15, window=60, json=True)
    if blocked_ip is not None:
        return blocked_ip

    mac = (claims.get("mac") or mac_from_request(request) or "").strip().upper()
    if mac:
        blocked_mac = enforce_identifier_limit(
            request, "chat_send_mac", 10, 60, identifier=mac, json=True
        )
        if blocked_mac is not None:
            return blocked_mac

    body = (request.POST.get("body") or "").strip()
    if not body:
        return JsonResponse({"ok": False, "error": "Message cannot be empty."}, status=400)
    if len(body) > MAX_MESSAGE_LENGTH:
        return JsonResponse(
            {"ok": False, "error": f"Message too long (max {MAX_MESSAGE_LENGTH} characters)."},
            status=400,
        )

    conv = None
    conv_id = (request.POST.get("conversation_id") or "").strip()
    if conv_id:
        conv = Conversation.objects.filter(pk=conv_id, isp=isp).first()

    agent_online = is_agent_online(isp.id)
    phone = (request.POST.get("phone") or "").strip()[:24]

    if conv is None or conv.status == "closed":
        if mac:
            open_count = Conversation.objects.filter(
                isp=isp, mac_address=mac, status__in=["open", "assigned"]
            ).count()
            if open_count >= MAX_OPEN_CHATS_PER_MAC:
                return JsonResponse(
                    {"ok": False, "error": "Too many open support chats for this device."},
                    status=429,
                )
        if not agent_online and len(phone) < 7:
            return JsonResponse(
                {
                    "ok": False,
                    "offline_required": True,
                    "error": "No agent is online right now. Enter your phone number so we can reply by SMS.",
                },
                status=400,
            )

        ip = claims.get("ip") or get_client_ip(request)
        router = None
        if claims.get("router"):
            router = Router.objects.filter(isp=isp, pk=claims["router"]).first()
        if router is None:
            router = _portal_router(request, isp)
        customer = Customer.objects.filter(isp=isp, mac_address=mac).first() if mac else None

        conv = Conversation.objects.create(
            isp=isp,
            router=router,
            customer=customer,
            mac_address=mac,
            ip_address=ip[:45],
            phone=phone,
            offline_fallback=not agent_online,
            status="open",
        )
    elif phone and not conv.phone:
        conv.phone = phone
        conv.save(update_fields=["phone"])

    msg = Message.objects.create(conversation=conv, sender_type="customer", body=body)
    Conversation.objects.filter(pk=conv.pk).update(unread_agent=F("unread_agent") + 1)
    conv.refresh_from_db()

    return JsonResponse(
        {
            "ok": True,
            "conversation_id": str(conv.id),
            "offline_fallback": conv.offline_fallback,
            "message": _serialize_message(msg),
        }
    )


@portal_access_json
@require_GET
def chat_poll(request, isp):
    token = _token_from_request(request)
    claims = verify_chat_token(token, isp.id)
    if not claims:
        return JsonResponse({"ok": False, "error": "Invalid or expired chat token."}, status=403)

    conv_id = (request.GET.get("conversation_id") or "").strip()
    if not conv_id:
        return JsonResponse({"ok": True, "messages": [], "agent_online": is_agent_online(isp.id)})

    conv = Conversation.objects.filter(pk=conv_id, isp=isp).first()
    if conv is None:
        return JsonResponse({"ok": False, "error": "Conversation not found."}, status=404)

    after_raw = (request.GET.get("after") or "").strip()
    after_dt = parse_datetime(after_raw) if after_raw else None

    def _fetch():
        qs = conv.messages.order_by("created_at")
        if after_dt is not None:
            qs = qs.filter(created_at__gt=after_dt)
        return list(qs[:50])

    msgs = _fetch()
    # Long-poll briefly in live mode when no new messages exist yet
    if not msgs and not getattr(settings, "TESTING", False) and request.GET.get("wait") == "1":
        for _ in range(8):
            time.sleep(0.5)
            msgs = _fetch()
            if msgs:
                break

    conv.refresh_from_db(fields=["status"])
    return JsonResponse(
        {
            "ok": True,
            "status": conv.status,
            "agent_online": is_agent_online(isp.id),
            "messages": [_serialize_message(m) for m in msgs],
        },
        headers={"Cache-Control": "no-store"},
    )
