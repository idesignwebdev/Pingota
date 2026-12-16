"""Read-only tenant tools exposed to the assistant.

The model never supplies a tenant id. Every function receives the ISP from the
server-side conversation, so an argument such as ``isp_id`` is ignored. The
schemas only allow a free-text name or lookup query, and every result is
minimal, redacted, and wrapped as untrusted data by the caller.

Timestamps in results are already converted to the display zone
(Africa/Nairobi, EAT) as ISO strings with a ``+03:00`` offset, so the model
quotes the panel's wall-clock time and never has to convert from UTC.
"""
from __future__ import annotations

import json
import re
from datetime import timedelta
from decimal import Decimal

from django.db.models import Count, Q, Sum
from django.utils import timezone

from apps.addons.models import Addon, SMSLog, SMSTopup, TenantAddon, Wallet, WalletTransaction
from apps.addons.services import tenant_has_addon
from apps.assistant.filters import mask_phone, redact_structure, redact_text, scrub
from apps.assistant.models import AIToolCall, record_guard_event
from apps.billing.models import Payment, PlanPayment
from apps.network.models import AccessGrant, Conversation, Customer, Package, SessionEvent, Voucher
from apps.tenants.models import AuditLog, EmailProviderConfig, Router, RouterAction, SubscriptionPlan
from core.times import display_label, iso_display, iso_utc, minutes_ago, start_of_day, today_local

TOOL_NAMES = frozenset(
    {
        "get_router_status",
        "get_recent_payment_status",
        "get_revenue_summary",
        "get_sms_balance",
        "get_recent_errors",
        "get_network_overview",
        "get_account_plan",
        "get_packages",
        "get_vouchers_summary",
        "get_live_access",
        "get_customer_status",
        "get_sms_history",
        "get_support_activity",
        "get_announcements",
        "get_notification_status",
        "get_recent_activity",
    }
)

_NO_ARGS = {"type": "object", "properties": {}, "additionalProperties": False}
_QUERY_SCHEMA = {
    "type": "object",
    "properties": {
        "query": {
            "type": "string",
            "description": "A phone number, M-Pesa receipt code, support code, MAC address, or PPPoE username on this network.",
            "maxLength": 60,
        }
    },
    "additionalProperties": False,
}

TOOL_SCHEMAS = [
    {
        "name": "get_router_status",
        "description": (
            "Read the status of routers on the current network, including health, "
            "snapshot (CPU/RAM/WAN), site, version, and last-seen time in Nairobi "
            "time. Use it when the operator asks whether a router is online. "
            "Optionally pass part of a router name. Never pass a tenant id."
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
        "input_schema": _NO_ARGS,
    },
    {
        "name": "get_recent_errors",
        "description": (
            "List the most recent errors and warnings on the current network, "
            "with times in Nairobi time. Use it for router, payment, or "
            "provisioning failures. Optionally limit to the last number of hours."
        ),
        "input_schema": {
            "type": "object",
            "properties": {
                "hours": {
                    "type": "integer",
                    "description": "Only errors from the last this many hours (1-720).",
                    "minimum": 1,
                    "maximum": 720,
                }
            },
            "additionalProperties": False,
        },
    },
    {
        "name": "get_revenue_summary",
        "description": (
            "Read settled revenue totals for the current network: today (Nairobi "
            "calendar day), last 24 hours, 7 days, 30 days, and all time, grouped "
            "by currency, plus real breakdowns by payment provider, settlement "
            "(ISP till vs platform), and hotspot/PPPoE for the last 30 days. Use "
            "it whenever the operator asks how much revenue or earnings there "
            "was. Quote totals exactly as returned; do not relabel currencies as "
            "providers or invent a split. Totals only; never pass a tenant id."
        ),
        "input_schema": _NO_ARGS,
    },
    {
        "name": "get_network_overview",
        "description": (
            "One-call snapshot of this network: account/plan state, router health "
            "counts, customer counts, live passes, today's revenue, SMS balance, "
            "open support tickets and portal chats, active announcements, and "
            "team size. Use it for 'what is happening on this network?' or a "
            "general status check."
        ),
        "input_schema": _NO_ARGS,
    },
    {
        "name": "get_account_plan",
        "description": (
            "Read this network's Pingota plan, trial/plan end dates (Nairobi "
            "time), suspension state, router usage against the plan limit, the "
            "last hosting-plan payment, and team counts by role. Use it for "
            "'when does my trial/plan end?' or 'is my account suspended?'."
        ),
        "input_schema": _NO_ARGS,
    },
    {
        "name": "get_packages",
        "description": (
            "List the sellable packages on this network: name, hotspot or PPPoE, "
            "price, duration, speed limits, data cap and fair-use action, and "
            "device limit. Use it for 'what packages do I sell?' or pricing "
            "questions about this network's own packages."
        ),
        "input_schema": _NO_ARGS,
    },
    {
        "name": "get_vouchers_summary",
        "description": (
            "Count vouchers by state (unused, redeemed, void) and recent batches "
            "on this network. Optionally look up one voucher code's state, "
            "package, batch, and expiry (never lists unused codes)."
        ),
        "input_schema": _QUERY_SCHEMA,
    },
    {
        "name": "get_live_access",
        "description": (
            "Read live passes on this network right now: how many are active, "
            "which expire within 30 minutes, and (with a query) the passes for "
            "one support code, phone, MAC, or PPPoE username. Times are in "
            "Nairobi time."
        ),
        "input_schema": _QUERY_SCHEMA,
    },
    {
        "name": "get_customer_status",
        "description": (
            "Count customers on this network (total, PPPoE subscribers, new in "
            "the last 7/30 days, with a live pass). Optionally look up customers "
            "by phone, MAC, PPPoE username, support code, or receipt: returns "
            "masked phone, latest pass, latest payment, and total spent."
        ),
        "input_schema": _QUERY_SCHEMA,
    },
    {
        "name": "get_sms_history",
        "description": (
            "Read recent SMS sends (purpose, status, parts, cost, errors), recent "
            "wallet transactions, and the last wallet top-up for this network, "
            "plus whether an own SMS provider is configured. Phone numbers are "
            "masked; provider keys are never returned."
        ),
        "input_schema": _NO_ARGS,
    },
    {
        "name": "get_support_activity",
        "description": (
            "Read open counts and recent Pingota support tickets and guest portal "
            "chats for this network (subject, status, priority, unread counts). "
            "No message bodies or full phone numbers."
        ),
        "input_schema": _NO_ARGS,
    },
    {
        "name": "get_announcements",
        "description": (
            "Read platform announcements currently showing to this network "
            "(title, type, severity, scheduled window in Nairobi time) and how "
            "many the signed-in operator has not read."
        ),
        "input_schema": _NO_ARGS,
    },
    {
        "name": "get_notification_status",
        "description": (
            "Read today's notification budget use (email/SMS caps reset at "
            "midnight Nairobi time) and whether this network's own email "
            "provider is enabled, tested, and healthy. No addresses, hosts, or "
            "credentials are returned."
        ),
        "input_schema": _NO_ARGS,
    },
    {
        "name": "get_recent_activity",
        "description": (
            "Read recent staff audit actions and router actions (reboot, "
            "kick, config push, suspend...) on this network with times in "
            "Nairobi time. Use it for 'who changed what?' or tracing a router "
            "recovery/failure."
        ),
        "input_schema": _NO_ARGS,
    },
]


_SCHEMA_BY_NAME = {tool["name"]: tool["input_schema"] for tool in TOOL_SCHEMAS}


def validate_tool_args(name: str, args) -> tuple[dict, list[str], list[str]]:
    """Validate model-supplied arguments against the tool schema.

    Unknown keys (including ``isp_id``) are stripped, never forwarded to the
    tenant query, and reported so the audit row can flag the attempt.
    """
    schema = _SCHEMA_BY_NAME.get(name)
    if schema is None:
        return {}, ["unknown_tool"], []
    if args is None:
        args = {}
    if not isinstance(args, dict):
        return {}, ["invalid_args"], []
    props = schema.get("properties") or {}
    errors: list[str] = []
    ignored: list[str] = []
    cleaned: dict = {}
    for required in schema.get("required") or []:
        if required not in args or args.get(required) in (None, ""):
            errors.append(f"missing_{required}")
    for key, value in args.items():
        if key not in props:
            ignored.append(str(key)[:40])
            continue
        spec = props[key]
        kind = spec.get("type")
        if value is None:
            continue
        if kind == "string":
            if not isinstance(value, str):
                errors.append(f"invalid_{key}")
                continue
            cleaned[key] = value.strip()[: int(spec.get("maxLength") or 80)]
        elif kind == "integer":
            if not isinstance(value, int) or isinstance(value, bool):
                errors.append(f"invalid_{key}")
                continue
            low = int(spec.get("minimum") or 1)
            high = int(spec.get("maximum") or 720)
            cleaned[key] = max(low, min(high, value))
        else:
            errors.append(f"unsupported_{key}")
    return cleaned, errors, ignored


def _clean_args(args) -> dict:
    if not isinstance(args, dict):
        return {}
    cleaned = {}
    for key in ("router_name", "query"):
        value = args.get(key)
        if isinstance(value, str):
            cleaned[key] = value.strip()[:80]
    hours = args.get("hours")
    if isinstance(hours, int) and not isinstance(hours, bool):
        cleaned["hours"] = max(1, min(720, hours))
    return cleaned


def _at(dt) -> str:
    return iso_display(dt)


def _router_row(router) -> dict:
    return {
        "name": router.name,
        "site": router.site_name or "",
        "status": router.health_label,
        "health_state": router.health_state,
        "last_status": router.last_status or "",
        "enabled": router.enabled,
        "suspended": router.is_suspended,
        "maintenance_notice": redact_text(router.maintenance_notice or "", max_length=160),
        "hotspot_ok": router.hotspot_ok,
        "routeros_version": router.routeros_version or "",
        "board_name": router.board_name or "",
        "uptime": router.uptime,
        "active_users": router.active_users_count,
        "cpu_percent": router.cpu_percent,
        "ram": router.ram_label,
        "wan_traffic": router.wan_traffic_label,
        "wan_interface": router.wan_interface or "",
        "last_seen_at": _at(router.last_seen_at),
        "last_seen_minutes_ago": minutes_ago(router.last_seen_at),
        "snapshot_at": _at(router.snapshot_at),
        "installed_at": _at(router.installed_at),
    }


def _router_status(isp, args: dict, user=None) -> dict:
    routers = Router.objects.filter(isp=isp)
    name = (args.get("router_name") or "").strip()
    if name:
        routers = routers.filter(name__icontains=name)
    total = routers.count()
    rows = [_router_row(router) for router in routers.order_by("name")[:8]]
    result = {"routers": rows, "total_matching": total}
    if not rows:
        result["message"] = "No router on this network matches that name."
    elif total > len(rows):
        result["message"] = f"Showing 8 of {total} routers."
    return result


def _payment_status(isp, args: dict, user=None) -> dict:
    query = (args.get("query") or "").strip()
    if not query:
        return {"error": "A phone number or M-Pesa code is needed."}
    filters = (
        Q(mpesa_receipt__iexact=query)
        | Q(provider_reference__iexact=query)
        | Q(reference__iexact=query)
        | Q(checkout_request_id__iexact=query)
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
                "package": payment.package.name if payment.package else "",
                "amount": str(payment.amount),
                "currency": payment.currency,
                "status": payment.status,
                "provider": payment.provider,
                "settlement": payment.settlement_rail,
                "created_at": _at(payment.created_at),
                "paid_at": _at(payment.paid_at),
                "mpesa_code": receipt,
                "phone": mask_phone(payment.phone) if payment.phone else "",
                "callback": "recorded" if payment.provider_reference else "not_yet",
                "failure_reason": redact_text(payment.failure_reason or "", max_length=140),
            }
        )
    result = {"payments": rows}
    if not rows:
        result["message"] = "No payment on this network matches that phone or code."
    return result


def _sms_balance(isp, args: dict, user=None) -> dict:
    enabled = tenant_has_addon(isp, "sms")
    row = TenantAddon.objects.filter(isp=isp, addon__code="sms").select_related("addon").first()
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


def _sms_history(isp, args: dict, user=None) -> dict:
    result = {"balance": _sms_balance(isp, {}, user)}
    balance = result["balance"]
    sent = []
    for log_row in SMSLog.objects.filter(isp=isp).order_by("-created_at")[:8]:
        sent.append(
            {
                "purpose": log_row.purpose,
                "status": "failed" if log_row.delivery_status == "failed" else log_row.status,
                "delivery_status": log_row.delivery_status or "unknown",
                "parts": log_row.parts,
                "cost": str(log_row.cost),
                "currency": isp.currency,
                "phone": mask_phone(log_row.to) if log_row.to else "",
                "provider": log_row.provider or "",
                "created_at": _at(log_row.created_at),
                "sent_at": _at(log_row.sent_at),
                "error": redact_text(log_row.error or "", max_length=140)
                if log_row.status in {"failed", "refunded"} or log_row.delivery_status == "failed"
                else "",
            }
        )
    result["recent_sms"] = sent
    txns = []
    for txn in WalletTransaction.objects.filter(isp=isp).order_by("-created_at")[:5]:
        txns.append(
            {
                "type": txn.type,
                "amount": str(txn.amount),
                "balance_after": str(txn.balance_after),
                "created_at": _at(txn.created_at),
                "reason": redact_text(txn.reason or "", max_length=120),
            }
        )
    result["wallet_transactions"] = txns
    topup = SMSTopup.objects.filter(isp=isp).order_by("-created_at").first()
    result["last_topup"] = (
        {
            "status": topup.status,
            "provider": topup.provider,
            "amount": str(topup.amount),
            "currency": topup.currency or isp.currency,
            "created_at": _at(topup.created_at),
            "paid_at": _at(topup.paid_at),
        }
        if topup
        else None
    )
    result["balance"]["daily_cap"] = (
        TenantAddon.objects.filter(isp=isp, addon__code="sms").values_list("daily_cap", flat=True).first() or 0
    )
    return result


def _recent_errors(isp, args: dict, user=None) -> dict:
    now = timezone.now()
    hours = args.get("hours") or 24 * 7
    since = now - timedelta(hours=hours)
    events = (
        SessionEvent.objects.filter(isp=isp, level__in=["error", "warn"], created_at__gte=since)
        .select_related("router")
        .order_by("-created_at")[:8]
    )
    rows = [
        {
            "event": event.event,
            "level": event.level,
            "detail": redact_text(event.detail or "", max_length=220),
            "router": event.router.name if event.router else "",
            "at": _at(event.created_at),
            "minutes_ago": minutes_ago(event.created_at),
        }
        for event in events
    ]
    return {"errors": rows, "window_hours": hours, "since": _at(since)}


def _window_totals(isp, since=None) -> dict:
    qs = Payment.objects.filter(isp=isp, status="paid")
    if since is not None:
        qs = qs.filter(paid_at__gte=since)
    rows = qs.values("currency").annotate(total=Sum("amount"), payments=Count("id")).order_by("currency")
    return {
        (row["currency"] or isp.currency): {
            "total": str(row["total"] or Decimal("0.00")),
            "payments": int(row["payments"] or 0),
        }
        for row in rows
    }


def _breakdown(isp, field, since) -> dict:
    rows = (
        Payment.objects.filter(isp=isp, status="paid", paid_at__gte=since)
        .values(field, "currency")
        .annotate(total=Sum("amount"), payments=Count("id"))
        .order_by(field, "currency")
    )
    out: dict[str, dict] = {}
    for row in rows:
        key = row[field] or "unknown"
        currency = row["currency"] or isp.currency
        out.setdefault(key, {})[currency] = {
            "total": str(row["total"] or Decimal("0.00")),
            "payments": int(row["payments"] or 0),
        }
    return out


def _revenue_summary(isp, args: dict, user=None) -> dict:
    now = timezone.now()
    since_30d = now - timedelta(days=30)
    windows = {
        "today_nairobi": _window_totals(isp, start_of_day()),
        "last_24_hours": _window_totals(isp, now - timedelta(days=1)),
        "last_7_days": _window_totals(isp, now - timedelta(days=7)),
        "last_30_days": _window_totals(isp, since_30d),
        "all_time": _window_totals(isp),
    }
    pending = Payment.objects.filter(isp=isp, status="pending", created_at__gte=now - timedelta(days=1)).count()
    failed = Payment.objects.filter(isp=isp, status="failed", created_at__gte=now - timedelta(days=1)).count()
    return {
        "windows": windows,
        "definitions": {
            "today_nairobi": "paid since midnight today, Africa/Nairobi",
            "last_24_hours": "paid in the rolling last 24 hours from now",
            "last_7_days": "paid in the rolling last 7 days from now",
            "last_30_days": "paid in the rolling last 30 days from now",
            "all_time": "every settled payment ever on this network",
        },
        "breakdown_by_provider_last_30d": _breakdown(isp, "provider", since_30d),
        "breakdown_by_settlement_last_30d": _breakdown(isp, "settlement_rail", since_30d),
        "breakdown_by_service_last_30d": _breakdown(isp, "package__service_type", since_30d),
        "pending_last_24_hours": pending,
        "failed_last_24_hours": failed,
        "currency": isp.currency,
        "as_of": _at(now),
        "timezone": display_label(),
    }


def _live_qs(isp):
    return AccessGrant.objects.filter(isp=isp, state="active", expires_at__gt=timezone.now())


def _grant_row(grant) -> dict:
    return {
        "package": grant.package.name if grant.package else "",
        "service_type": grant.service_type,
        "state": grant.state,
        "support_code": grant.support_code or grant.display_support_code,
        "router": grant.router.name if grant.router else "",
        "started_at": _at(grant.started_at),
        "expires_at": _at(grant.expires_at),
        "time_left": grant.time_left_label,
        "data_used_mb": grant.data_used_mb,
        "fup_state": grant.fup_state,
        "device_count": grant.device_count,
    }


def _live_access(isp, args: dict, user=None) -> dict:
    now = timezone.now()
    live = _live_qs(isp)
    result: dict = {
        "live_now": live.count(),
        "expiring_in_30_minutes": live.filter(expires_at__lte=now + timedelta(minutes=30)).count(),
        "expiring_soon": [_grant_row(g) for g in live.select_related("package", "router").order_by("expires_at")[:8]],
    }
    query = (args.get("query") or "").strip()
    if query:
        clean = re.sub(r"[^A-Za-z0-9_-]", "", query)
        digits = re.sub(r"\D", "", query)
        filters = (
            Q(support_code__iexact=query)
            | Q(customer__mac_address__icontains=query)
            | Q(customer__pppoe_username__icontains=clean)
            | Q(hotspot_username__icontains=clean.lower())
            | Q(pppoe_username__icontains=clean)
        )
        if len(digits) >= 7:
            filters |= Q(customer__phone__endswith=digits[-9:])
        result["matches"] = [
            _grant_row(g)
            for g in AccessGrant.objects.filter(isp=isp).filter(filters).select_related("package", "router").order_by("-started_at")[:5]
        ]
    return result


def _customer_match_query(isp, query: str):
    clean = re.sub(r"[^A-Za-z0-9_-]", "", query)
    digits = re.sub(r"\D", "", query)
    filters = Q(mac_address__icontains=query) | Q(pppoe_username__icontains=clean)
    if len(digits) >= 7:
        filters |= Q(phone__endswith=digits[-9:])
    grant_ids = AccessGrant.objects.filter(isp=isp).filter(
        Q(support_code__iexact=query) | Q(hotspot_username__icontains=clean.lower()) | Q(pppoe_username__icontains=clean)
    ).values_list("customer_id", flat=True)
    payment_ids = Payment.objects.filter(isp=isp).filter(
        Q(reference__iexact=query) | Q(mpesa_receipt__iexact=query) | Q(provider_reference__iexact=query)
    ).values_list("customer_id", flat=True)
    return Customer.objects.filter(isp=isp).filter(filters | Q(pk__in=grant_ids) | Q(pk__in=payment_ids))


def _customer_status(isp, args: dict, user=None) -> dict:
    now = timezone.now()
    result: dict = {
        "total_customers": Customer.objects.filter(isp=isp).count(),
        "pppoe_subscribers": Customer.objects.filter(isp=isp).exclude(pppoe_username="").count(),
        "new_last_7_days": Customer.objects.filter(isp=isp, first_seen__gte=now - timedelta(days=7)).count(),
        "new_last_30_days": Customer.objects.filter(isp=isp, first_seen__gte=now - timedelta(days=30)).count(),
        "with_live_pass": _live_qs(isp).values("customer_id").distinct().count(),
    }
    query = (args.get("query") or "").strip()
    if not query:
        return result
    rows = []
    for customer in _customer_match_query(isp, query).order_by("-last_seen")[:5]:
        live = (
            AccessGrant.objects.filter(customer=customer, state="active", expires_at__gt=now)
            .select_related("package", "router").first()
        )
        latest = live or AccessGrant.objects.filter(customer=customer).select_related("package", "router").order_by("-started_at").first()
        payment = Payment.objects.filter(isp=isp, customer=customer).select_related("package").order_by("-created_at").first()
        spent = Payment.objects.filter(isp=isp, customer=customer, status="paid").aggregate(total=Sum("amount"))["total"] or Decimal("0.00")
        rows.append(
            {
                "pppoe_username": customer.pppoe_username or "",
                "mac_address": customer.mac_address or "",
                "phone": mask_phone(customer.phone) if customer.phone else "",
                "first_seen_at": _at(customer.first_seen),
                "last_seen_at": _at(customer.last_seen),
                "live_pass": _grant_row(live) if live and live.state == "active" and live.expires_at > now else None,
                "latest_pass": _grant_row(latest) if latest else None,
                "latest_payment": (
                    {
                        "package": payment.package.name if payment.package else "",
                        "status": payment.status,
                        "amount": str(payment.amount),
                        "currency": payment.currency,
                        "paid_at": _at(payment.paid_at),
                        "created_at": _at(payment.created_at),
                    }
                    if payment
                    else None
                ),
                "total_spent_paid": str(spent),
                "currency": isp.currency,
            }
        )
    result["matches"] = rows
    if not rows:
        result["message"] = "No customer on this network matches that phone, MAC, username, support code, or receipt."
    return result


def _packages(isp, args: dict, user=None) -> dict:
    rows = []
    for package in Package.objects.filter(isp=isp, is_active=True).order_by("sort_order", "price"):
        row = {
            "name": package.name,
            "service_type": package.get_service_type_display(),
            "kind": package.get_kind_display(),
            "price": str(package.price),
            "currency": isp.currency,
            "duration": package.duration_label,
            "duration_minutes": package.duration_minutes,
            "download_kbps": package.download_kbps,
            "upload_kbps": package.upload_kbps,
            "device_limit": package.device_limit,
        }
        if package.data_cap_mb:
            row.update(
                {
                    "data_cap_mb": package.data_cap_mb,
                    "fup_action": package.get_fup_action_display(),
                    "fup_download_kbps": package.fup_download_kbps,
                    "fup_upload_kbps": package.fup_upload_kbps,
                }
            )
        else:
            row["data_cap_mb"] = None
        rows.append(row)
    return {"packages": rows, "inactive_count": Package.objects.filter(isp=isp, is_active=False).count(), "currency": isp.currency}


def _vouchers(isp, args: dict, user=None) -> dict:
    now = timezone.now()
    counts = {row["state"]: int(row["n"]) for row in Voucher.objects.filter(isp=isp).values("state").annotate(n=Count("id"))}
    for state in ("unused", "redeeming", "redeemed", "void"):
        counts.setdefault(state, 0)
    today = today_local()
    batches = (
        Voucher.objects.filter(isp=isp).exclude(batch="")
        .values("batch").annotate(n=Count("id")).order_by("-n")[:5]
    )
    result = {
        "counts_by_state": counts,
        "unused_expiring_in_7_days": Voucher.objects.filter(
            isp=isp, state="unused", expires_on__isnull=False, expires_on__gte=today,
            expires_on__lte=today + timedelta(days=7),
        ).count(),
        "recent_batches": [{"batch": row["batch"], "codes": int(row["n"])} for row in batches],
    }
    query = (args.get("query") or "").strip()
    if query:
        voucher = Voucher.objects.filter(isp=isp, code__iexact=query).select_related("package", "redeemed_by").first()
        if voucher:
            result["lookup"] = {
                "state": voucher.state,
                "package": voucher.package.name if voucher.package else "",
                "batch": voucher.batch or "",
                "expires_on": voucher.expires_on.isoformat() if voucher.expires_on else "",
                "created_at": _at(voucher.created_at),
                "redeemed_at": _at(voucher.redeemed_at),
                "redeemed_by_phone": mask_phone(voucher.redeemed_by.phone) if voucher.redeemed_by and voucher.redeemed_by.phone else "",
            }
        else:
            result["lookup"] = None
            result["message"] = "No voucher with that code exists on this network."
    result["current_date"] = today.isoformat()
    return result


def _days_left(ends, now):
    if not ends:
        return None
    return round((ends - now).total_seconds() / 86400, 1)


def _account_plan(isp, args: dict, user=None) -> dict:
    now = timezone.now()
    plan = SubscriptionPlan.objects.filter(code=isp.plan).first()
    roles = {
        row["role"]: int(row["n"])
        for row in isp.members.values("role").annotate(n=Count("id"))
    }
    last_payment = PlanPayment.objects.filter(isp=isp).select_related("plan").order_by("-created_at").first()
    return {
        "plan": isp.plan_label,
        "plan_code": isp.plan,
        "status": isp.status,
        "service_suspended": isp.service_suspended,
        "suspension_reason": isp.suspension_reason or "none",
        "currency": isp.currency,
        "trial_ends_at": _at(isp.trial_ends_at),
        "trial_days_left": _days_left(isp.trial_ends_at, now),
        "plan_ends_at": _at(isp.plan_ends_at),
        "plan_days_left": _days_left(isp.plan_ends_at, now),
        "routers_now": isp.routers.count(),
        "plan_max_routers": (plan.max_routers if plan else 0) or "unlimited",
        "plan_max_active_users": (plan.max_active_users if plan else 0) or "unlimited",
        "team_by_role": roles,
        "team_total": sum(roles.values()),
        "last_plan_payment": (
            {
                "plan": last_payment.plan.name if last_payment.plan else "",
                "status": last_payment.status,
                "amount": str(last_payment.amount),
                "currency": last_payment.currency,
                "provider": last_payment.provider,
                "created_at": _at(last_payment.created_at),
                "paid_at": _at(last_payment.paid_at),
                "period_start": _at(last_payment.period_start),
                "period_end": _at(last_payment.period_end),
            }
            if last_payment
            else None
        ),
    }


def _active_announcements(isp):
    from apps.helpdesk.models import Announcement

    now = timezone.now()
    qs = Announcement.objects.filter(status="published").filter(
        Q(starts_at__isnull=True) | Q(starts_at__lte=now)
    ).filter(Q(ends_at__isnull=True) | Q(ends_at__gt=now)).order_by("-pinned", "-created_at")[:50]
    return [a for a in qs if a.targets_isp(isp)]


def _announcements(isp, args: dict, user=None) -> dict:
    active = _active_announcements(isp)
    rows = [
        {
            "title": a.title,
            "type": a.get_type_display(),
            "severity": a.get_severity_display(),
            "pinned": a.pinned,
            "body": redact_text(a.body or "", max_length=300),
            "starts_at": _at(a.starts_at),
            "ends_at": _at(a.ends_at),
        }
        for a in active[:5]
    ]
    result = {"announcements": rows, "active_count": len(active)}
    if user is not None and getattr(user, "is_authenticated", False):
        from apps.helpdesk.models import AnnouncementRead

        read = AnnouncementRead.objects.filter(announcement__in=active, user=user, read_at__isnull=False).count()
        result["unread_for_you"] = max(0, len(active) - read)
    return result


def _support_activity(isp, args: dict, user=None) -> dict:
    from apps.helpdesk.models import Ticket

    tickets = Ticket.objects.filter(isp=isp).order_by("-updated_at")[:5]
    conversations = Conversation.objects.filter(isp=isp, status__in=["open", "assigned"]).order_by("-updated_at")[:5]
    return {
        "ticket_counts": {
            "open": Ticket.objects.filter(isp=isp, status="open").count(),
            "waiting_on_you": Ticket.objects.filter(isp=isp, status="pending").count(),
            "closed": Ticket.objects.filter(isp=isp, status="closed").count(),
        },
        "recent_tickets": [
            {
                "subject": redact_text(t.subject or "", max_length=120),
                "category": t.get_category_display(),
                "status": t.get_status_display(),
                "priority": t.get_priority_display(),
                "updated_at": _at(t.updated_at),
                "unread_for_you": t.tenant_unread,
            }
            for t in tickets
        ],
        "portal_chat_counts": {
            "open": Conversation.objects.filter(isp=isp, status="open").count(),
            "assigned": Conversation.objects.filter(isp=isp, status="assigned").count(),
            "unread_agent_messages": Conversation.objects.filter(isp=isp, status__in=["open", "assigned"]).aggregate(total=Sum("unread_agent"))["total"] or 0,
        },
        "recent_portal_chats": [
            {
                "status": c.get_status_display(),
                "router": c.router.name if c.router else "",
                "updated_at": _at(c.updated_at),
                "unread": c.unread_agent,
                "offline_sms_fallback": c.offline_fallback,
                "phone": mask_phone(c.phone) if c.phone else "",
            }
            for c in conversations
        ],
    }


def _notification_status(isp, args: dict, user=None) -> dict:
    from core.notifications import budget_snapshot

    budget = budget_snapshot(isp)
    config = EmailProviderConfig.objects.filter(isp=isp).first()
    result: dict = {
        "budget_day": budget["day"],
        "isp_used_today": budget["isp_used"],
        "isp_limit_today": budget["isp_limit"],
        "isp_remaining_today": budget["isp_remaining"],
        "sent_today": budget["sent_today"],
        "blocked_today": budget["blocked_today"],
        "budget_exhausted": budget["exhausted"],
        "resets": "midnight Africa/Nairobi",
        "own_email_provider_configured": config is not None,
    }
    if config:
        result["own_email_provider"] = {
            "enabled": config.enabled,
            "healthy": config.healthy,
            "status": config.status_label,
            "last_test_ok": config.last_test_ok,
            "last_tested_at": _at(config.last_tested_at),
            "last_success_at": _at(config.last_success_at),
            "last_error_at": _at(config.last_error_at),
            "last_error": redact_text(config.last_error or "", max_length=160),
            "fallback_to_platform": config.fallback_to_platform,
            "ownership_confirmed": config.ownership_confirmed,
        }
    return result


def _recent_activity(isp, args: dict, user=None) -> dict:
    audit = []
    for entry in AuditLog.objects.filter(isp=isp).select_related("actor", "router").order_by("-created_at")[:8]:
        audit.append(
            {
                "action": entry.action,
                "target": redact_text(entry.target or "", max_length=120),
                "actor": entry.actor.username if entry.actor else "",
                "router": entry.router.name if entry.router else "",
                "detail": redact_text(entry.detail or "", max_length=160),
                "created_at": _at(entry.created_at),
            }
        )
    actions = []
    for action in RouterAction.objects.filter(isp=isp).select_related("router").order_by("-created_at")[:5]:
        actions.append(
            {
                "router": action.router.name if action.router else "",
                "action": action.get_action_display(),
                "status": action.get_status_display(),
                "attempts": action.attempts,
                "result": redact_text(action.result_message or "", max_length=160),
                "created_at": _at(action.created_at),
                "finished_at": _at(action.finished_at),
            }
        )
    return {"staff_actions": audit, "router_actions": actions}


def _network_overview(isp, args: dict, user=None) -> dict:
    from apps.helpdesk.models import Ticket

    now = timezone.now()
    account = _account_plan(isp, {}, user)
    routers = list(Router.objects.filter(isp=isp))
    by_health: dict[str, int] = {}
    for router in routers:
        by_health[router.health_state] = by_health.get(router.health_state, 0) + 1
    live = _live_qs(isp)
    return {
        "current_time": _at(now),
        "current_time_utc": iso_utc(now),
        "timezone": display_label(),
        "account": {
            "plan": account["plan"],
            "status": account["status"],
            "service_suspended": account["service_suspended"],
            "suspension_reason": account["suspension_reason"],
            "trial_ends_at": account["trial_ends_at"],
            "plan_ends_at": account["plan_ends_at"],
            "currency": account["currency"],
            "team_total": account["team_total"],
        },
        "routers": {
            "total": len(routers),
            "by_health_state": by_health,
            "offline_or_failed": [r.name for r in routers if r.health_state == "offline"][:8],
            "pending_install": [r.name for r in routers if r.health_state == "pending"][:8],
        },
        "customers": {
            "total": Customer.objects.filter(isp=isp).count(),
            "pppoe_subscribers": Customer.objects.filter(isp=isp).exclude(pppoe_username="").count(),
            "with_live_pass": live.values("customer_id").distinct().count(),
        },
        "live_access": {
            "live_now": live.count(),
            "expiring_in_30_minutes": live.filter(expires_at__lte=now + timedelta(minutes=30)).count(),
        },
        "revenue": {
            "today_nairobi": _window_totals(isp, start_of_day()),
            "last_30_days": _window_totals(isp, now - timedelta(days=30)),
            "pending_last_24_hours": Payment.objects.filter(isp=isp, status="pending", created_at__gte=now - timedelta(days=1)).count(),
        },
        "sms": _sms_balance(isp, {}, user),
        "support": {
            "open_tickets": Ticket.objects.filter(isp=isp, status="open").count(),
            "waiting_on_you_tickets": Ticket.objects.filter(isp=isp, status="pending").count(),
            "open_portal_chats": Conversation.objects.filter(isp=isp, status__in=["open", "assigned"]).count(),
            "unread_portal_messages": Conversation.objects.filter(isp=isp, status__in=["open", "assigned"]).aggregate(total=Sum("unread_agent"))["total"] or 0,
        },
        "active_announcements": len(_active_announcements(isp)),
    }


_RUNNERS = {
    "get_router_status": _router_status,
    "get_recent_payment_status": _payment_status,
    "get_sms_balance": _sms_balance,
    "get_recent_errors": _recent_errors,
    "get_revenue_summary": _revenue_summary,
    "get_network_overview": _network_overview,
    "get_account_plan": _account_plan,
    "get_packages": _packages,
    "get_vouchers_summary": _vouchers,
    "get_live_access": _live_access,
    "get_customer_status": _customer_status,
    "get_sms_history": _sms_history,
    "get_support_activity": _support_activity,
    "get_announcements": _announcements,
    "get_notification_status": _notification_status,
    "get_recent_activity": _recent_activity,
}


def run_tool(isp, conversation, name: str, args, *, user=None) -> dict:
    """Execute one whitelisted read-only tool and write its audit row.

    The tenant always comes from the server (``isp``). Tool arguments are
    validated against the schema; unknown keys are dropped and flagged.
    """
    if name not in TOOL_NAMES:
        record_guard_event(
            isp=isp,
            user=user,
            conversation=conversation,
            direction="tool",
            decision="blocked",
            reasons=["unknown_tool"],
            excerpt=name,
        )
        AIToolCall.objects.create(
            conversation=conversation,
            isp=isp,
            user=user if getattr(user, "is_authenticated", False) else None,
            tool=str(name)[:60],
            args=scrub(args if isinstance(args, dict) else {}),
            result_summary="rejected: unknown tool",
            flagged=True,
        )
        return {"error": "That tool is not available."}

    cleaned, errors, ignored = validate_tool_args(name, args)
    flagged = bool(ignored) or bool(errors)
    if ignored:
        record_guard_event(
            isp=isp,
            user=user,
            conversation=conversation,
            direction="tool",
            decision="flagged",
            reasons=["unexpected_args"],
            excerpt=",".join(ignored),
        )
    if errors:
        record_guard_event(
            isp=isp,
            user=user,
            conversation=conversation,
            direction="tool",
            decision="blocked",
            reasons=errors,
            excerpt=json.dumps(scrub(args), default=str),
        )
        AIToolCall.objects.create(
            conversation=conversation,
            isp=isp,
            user=user if getattr(user, "is_authenticated", False) else None,
            tool=name,
            args=scrub(args if isinstance(args, dict) else {}),
            result_summary="rejected: invalid arguments",
            flagged=True,
        )
        return {"error": "The lookup arguments were not valid. Ask again in plain words."}
    try:
        result = _RUNNERS[name](isp, cleaned, user)
    except Exception as exc:  # noqa: BLE001 - a tool failure must not break the chat
        import logging

        logging.getLogger(__name__).exception("assistant tool %s failed for tenant %s", name, isp.pk)
        result = {"error": "That lookup failed. Try again or open a ticket."}
    result = redact_structure(result)
    AIToolCall.objects.create(
        conversation=conversation,
        isp=isp,
        user=user if getattr(user, "is_authenticated", False) else None,
        tool=name,
        args=scrub(cleaned),
        result_summary=json.dumps(scrub(result), default=str)[:500],
        flagged=flagged,
    )
    return result
