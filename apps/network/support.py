"""Support chat tokens, agent presence, and customer context builder."""
from __future__ import annotations

import secrets

from django.core import signing
from django.core.cache import cache

from apps.billing.models import Payment
from apps.network.models import AccessGrant, Customer
from core.times import format_display

CHAT_SIGNER_SALT = "pingota-support-chat"
MAX_MESSAGE_LENGTH = 500
MAX_OPEN_CHATS_PER_MAC = 2
AGENT_ONLINE_TTL = 120


def sign_chat_token(isp_id, mac: str = "", ip: str = "", router_id: str = "") -> str:
    """Create a signed token binding a portal guest's MAC/IP/router to an ISP."""
    payload = {
        "isp": str(isp_id),
        "mac": (mac or "").upper(),
        "ip": ip or "",
        "router": str(router_id or ""),
        "nonce": secrets.token_hex(6),
    }
    return signing.dumps(payload, salt=CHAT_SIGNER_SALT)


def verify_chat_token(token: str, isp_id, max_age: int = 86400) -> dict | None:
    """Validate a signed chat token and ensure it belongs to ``isp_id``."""
    if not token:
        return None
    try:
        data = signing.loads(token, salt=CHAT_SIGNER_SALT, max_age=max_age)
    except signing.BadSignature:
        return None
    if str(data.get("isp") or "") != str(isp_id):
        return None
    return data


def mark_agent_online(isp_id) -> None:
    cache.set(f"pingota:agent_online:{isp_id}", "1", timeout=AGENT_ONLINE_TTL)


def is_agent_online(isp_id) -> bool:
    return bool(cache.get(f"pingota:agent_online:{isp_id}"))


def build_customer_context(isp, *, mac: str = "", ip: str = "", router=None, customer=None) -> dict:
    """Auto-attach MAC, IP, router/site, package, last payment, and session state."""
    clean_mac = (mac or "").strip().upper()
    if customer is None and clean_mac:
        customer = Customer.objects.filter(isp=isp, mac_address=clean_mac).first()

    latest_grant = None
    if customer is not None:
        latest_grant = (
            AccessGrant.objects.filter(isp=isp, customer=customer)
            .select_related("package", "router")
            .order_by("-started_at")
            .first()
        )
    if router is None and latest_grant is not None:
        router = latest_grant.router

    last_payment = None
    if customer is not None:
        last_payment = (
            Payment.objects.filter(isp=isp, customer=customer)
            .select_related("package")
            .order_by("-created_at")
            .first()
        )

    package_name = ""
    if latest_grant and latest_grant.package:
        package_name = latest_grant.package.name
    elif last_payment and last_payment.package:
        package_name = last_payment.package.name

    session_state = "none"
    time_left = ""
    if latest_grant is not None:
        session_state = "active" if latest_grant.is_live else latest_grant.state
        time_left = latest_grant.time_left_label

    payment_info = None
    if last_payment is not None:
        payment_info = {
            "amount": f"{last_payment.currency} {last_payment.amount:,.0f}",
            "time": format_display(last_payment.paid_at or last_payment.created_at, "%d %b %H:%M"),
            "mpesa_code": last_payment.mpesa_receipt or last_payment.provider_reference or "-",
            "status": last_payment.status,
            "reference": last_payment.reference,
        }

    return {
        "mac": clean_mac or "-",
        "ip": ip or "-",
        "router_name": router.name if router else "-",
        "site_name": (router.site_name if router and router.site_name else "-"),
        "package_name": package_name or "-",
        "last_payment": payment_info,
        "session_state": session_state,
        "time_left": time_left,
        "grant_id": str(latest_grant.id) if latest_grant else "",
    }
