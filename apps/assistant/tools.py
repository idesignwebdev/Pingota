"""Read-only tenant tools exposed to the assistant.

The model never supplies a tenant id. Every function receives the ISP from the
server-side conversation, so an argument such as ``isp_id`` is ignored. The
schemas only allow a free-text name or lookup query, and every result is
minimal, redacted, and wrapped as untrusted data by the caller.
"""
from __future__ import annotations

import json
import re
from datetime import timedelta
from decimal import Decimal

from django.db.models import Count, Q, Sum
from django.utils import timezone

from apps.addons.models import Addon, TenantAddon, Wallet
from apps.addons.services import tenant_has_addon
from apps.assistant.filters import mask_phone, redact_text, scrub
from apps.assistant.models import AIToolCall
from apps.billing.models import Payment
from apps.network.models import SessionEvent
from apps.tenants.models import Router

TOOL_NAMES = {
    "get_router_status",
    "get_recent_payment_status",
    "get_revenue_summary",
    "get_sms_balance",
    "get_recent_errors",
}

TOOL_SCHEMAS = [
    {
        "name": "get_router_status",
        "description": (
            "Read the status of routers on the current network. Use it when the "
            "operator asks whether a router is online. Optionally pass part of a "
            "router name. Never pass a tenant id."
        ),
        "input_schema": {
            "type": "object",
            "properties": {
                "router_name": {
                    "type": "string",
                    "description": "Optional part of a router name on this network.",
                    "maxLength": 80,
                }
            },
            "additionalProperties": False,
        },
    },
    {
        "name": "get_recent_payment_status",
        "description": (
            "Look up recent payments on the current network by customer phone or "
            "M-Pesa receipt code. Returns status, amount, and dates only."
        ),
        "input_schema": {
            "type": "object",
            "properties": {
                "query": {
                    "type": "string",
                    "description": "A phone number or M-Pesa receipt code.",
                    "maxLength": 60,
                }
            },
            "required": ["query"],
            "additionalProperties": False,
        },
    },
    {
        "name": "get_sms_balance",
        "description": (
            "Read the SMS add-on state, sending mode, wallet balance, and price "
            "per message part for the current network."
        ),
        "input_schema": {"type": "object", "properties": {}, "additionalProperties": False},
    },
    {
        "name": "get_recent_errors",
        "description": (
            "List the most recent errors and warnings on the current network. "
            "Use it for router, payment, or provisioning failures."
        ),
        "input_schema": {"type": "object", "properties": {}, "additionalProperties": False},
    },
    {
        "name": "get_revenue_summary",
        "description": (
            "Read paid revenue totals for the current network over the last "
            "24 hours, 7 days and 30 days, by currency, plus how many "
            "payments are still pending in the last 24 hours. Use it when "
            "the operator asks how much revenue there was, or how many "
            "sales there were, in a period. Totals only; never pass a "
            "tenant id or a customer identifier."
        ),
        "input_schema": {"type": "object", "properties": {}, "additionalProperties": False},
    },
]


def _clean_args(args) -> dict:
    if not isinstance(args, dict):
        return {}
    cleaned = {}
    for key in ("router_name", "query"):
        value = args.get(key)
        if isinstance(value, str):
            cleaned[key] = value.strip()[:80]
    return cleaned


def _router_status(isp, args: dict) -> dict:
    routers = Router.objects.filter(isp=isp)
    name = (args.get("router_name") or "").strip()
    if name:
        routers = routers.filter(name__icontains=name)
    rows = []
    for router in routers.order_by("name")[:8]:
        rows.append(
            {
                "name": router.name,
                "status": router.health_label,
                "last_seen": router.last_seen_at.isoformat() if router.last_seen_at else "",
                "active_users": router.active_users_count,
                "uptime": router.uptime,
            }
        )
    result = {"routers": rows}
    if not rows:
        result["message"] = "No router on this network matches that name."
    return result


def _payment_status(isp, args: dict) -> dict:
    query = (args.get("query") or "").strip()
    if not query:
        return {"error": "A phone number or M-Pesa code is needed."}
    filters = (
        Q(mpesa_receipt__iexact=query)
        | Q(provider_reference__iexact=query)
        | Q(reference__iexact=query)
    )
    digits = re.sub(r"\D", "", query)
    if len(digits) >= 7:
        filters |= Q(phone__endswith=digits[-9:])
    payments = (
        Payment.objects.filter(isp=isp)
        .filter(filters)
        .select_related("package")
        .order_by("-created_at")[:5]
    )
    rows = []
    for payment in payments:
        receipt = payment.mpesa_receipt or ""
        if len(receipt) > 4:
            receipt = f"{receipt[:3]}***{receipt[-3:]}"
        rows.append(
            {
                "reference": payment.reference,
                "package": payment.package.name,
                "amount": str(payment.amount),
                "currency": payment.currency,
                "status": payment.status,
                "provider": payment.provider,
                "created_at": payment.created_at.isoformat(),
                "paid_at": payment.paid_at.isoformat() if payment.paid_at else "",
                "mpesa_code": receipt,
                "phone": mask_phone(payment.phone) if payment.phone else "",
                "callback": "recorded" if payment.provider_reference else "not_yet",
            }
        )
    result = {"payments": rows}
    if not rows:
        result["message"] = "No payment on this network matches that phone or code."
    return result


def _sms_balance(isp, args: dict) -> dict:
    enabled = tenant_has_addon(isp, "sms")
    row = (
        TenantAddon.objects.filter(isp=isp, addon__code="sms")
        .select_related("addon")
        .first()
    )
    wallet = Wallet.objects.filter(isp=isp).first()
    addon = Addon.objects.filter(code="sms").first()
    price = row.addon.price if row else (addon.price if addon else Decimal("0.00"))
    balance = wallet.balance if wallet else Decimal("0.00")
    parts = int(balance // price) if price and price > 0 else 0
    return {
        "enabled": enabled,
        "status": row.status if row else "not_configured",
        "mode": row.mode if row else "",
        "sender_id": (row.sender_id if row else "") or "",
        "balance": str(balance),
        "price_per_part": str(price),
        "parts_remaining": parts,
        "low_balance": bool(wallet and wallet.is_low),
    }


def _recent_errors(isp, args: dict) -> dict:
    events = (
        SessionEvent.objects.filter(isp=isp, level__in=["error", "warn"])
        .select_related("router")
        .order_by("-created_at")[:8]
    )
    rows = [
        {
            "event": event.event,
            "level": event.level,
            "detail": redact_text(event.detail or "", max_length=220),
            "router": event.router.name if event.router else "",
            "at": event.created_at.isoformat(),
        }
        for event in events
    ]
    return {"errors": rows}


def _revenue_summary(isp, args: dict) -> dict:
    now = timezone.now()
    windows = {}
    for label, days in (("last_24_hours", 1), ("last_7_days", 7), ("last_30_days", 30)):
        rows = (
            Payment.objects.filter(isp=isp, status="paid", paid_at__gte=now - timedelta(days=days))
            .values("currency")
            .annotate(total=Sum("amount"), payments=Count("id"))
            .order_by("currency")
        )
        windows[label] = {
            (row["currency"] or isp.currency): {
                "total": str(row["total"] or Decimal("0.00")),
                "payments": row["payments"],
            }
            for row in rows
        }
    pending = Payment.objects.filter(
        isp=isp, status="pending", created_at__gte=now - timedelta(days=1)
    ).count()
    return {"windows": windows, "pending_last_24_hours": pending, "currency": isp.currency}


_RUNNERS = {
    "get_router_status": _router_status,
    "get_recent_payment_status": _payment_status,
    "get_sms_balance": _sms_balance,
    "get_recent_errors": _recent_errors,
    "get_revenue_summary": _revenue_summary,
}


def run_tool(isp, conversation, name: str, args, *, user=None) -> dict:
    """Execute one whitelisted read-only tool and write its audit row."""
    if name not in TOOL_NAMES:
        return {"error": "That tool is not available."}
    cleaned = _clean_args(args)
    try:
        result = _RUNNERS[name](isp, cleaned)
    except Exception as exc:  # noqa: BLE001 - a tool failure must not break the chat
        result = {"error": f"The lookup failed: {type(exc).__name__}."}
    AIToolCall.objects.create(
        conversation=conversation,
        isp=isp,
        user=user if getattr(user, "is_authenticated", False) else None,
        tool=name,
        args=scrub(cleaned),
        result_summary=json.dumps(scrub(result), default=str)[:500],
    )
    return result
