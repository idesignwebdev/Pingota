"""Alerts for platform and ISP events.

Two channels, same fail-safe shape:

* **ntfy** push to the platform topic (:func:`send_alert`): signups, plan
  payments, router outages and security lockouts. Shared by every tenant.
* **email** (:mod:`core.mailer`): a welcome / confirmation to the operator who
  signs up, a new-signup notice to the platform inbox, a hosting receipt, a
  router outage notice to the ISP's own alert address, and lockout notices.

All calls are non-blocking and fail-safe: failures are logged and never
unpack request processing or the scheduler loop.
"""
from __future__ import annotations

import logging
import threading

import httpx
from django.conf import settings

log = logging.getLogger(__name__)


def send_alert(
    title: str,
    message: str,
    *,
    priority: str = "default",
    tags: list[str] | None = None,
    click: str | None = None,
) -> None:
    """Send a notification to ntfy. Safe and non-blocking."""
    topic = getattr(settings, "NTFY_TOPIC", "")
    if not topic:
        return

    server = getattr(settings, "NTFY_SERVER", "https://ntfy.sh").rstrip("/")
    token = getattr(settings, "NTFY_TOKEN", "")

    url = f"{server}/{topic}"
    headers = {
        "Title": title[:200],
        "Priority": priority,
    }
    if tags:
        headers["Tags"] = ",".join(tags)
    if click:
        headers["Click"] = click
    if token:
        headers["Authorization"] = f"Bearer {token}"

    def _deliver():
        try:
            with httpx.Client(timeout=5.0) as client:
                resp = client.post(url, content=message.encode("utf-8"), headers=headers)
                if resp.status_code >= 400:
                    log.warning("ntfy alert failed: HTTP %s (%s)", resp.status_code, resp.text)
        except Exception as exc:
            log.warning("ntfy delivery failed: %s", exc)

    # Deliver in a daemon thread so the caller is never slowed down
    threading.Thread(target=_deliver, daemon=True).start()


def notify_signup(signup, isp=None) -> None:
    """Alert platform owner when an ISP opens a panel."""
    base_url = getattr(settings, "PUBLIC_BASE_URL", "").rstrip("/")
    if isp is not None:
        path = f"/django-admin/tenants/isp/{isp.pk}/change/"
    else:
        path = f"/django-admin/accounts/signuprequest/{signup.pk}/change/"
    admin_url = f"{base_url}{path}" if base_url else ""
    _email_safely(
        "notify_signup_email",
        business_name=signup.business_name,
        contact_name=signup.contact_name,
        email=signup.email,
        phone=signup.phone,
        county=signup.county,
        routers=signup.routers,
        isp=isp,
    )
    send_alert(
        title="New ISP Signed Up",
        message=(
            f"Business: {signup.business_name}\n"
            f"Contact: {signup.contact_name or 'N/A'}\n"
            f"Phone: {signup.phone} | Email: {signup.email}\n"
            f"County: {signup.county or 'N/A'} | Routers: {signup.routers}"
        ),
        priority="high",
        tags=["memo", "inbox_tray"],
        click=admin_url or None,
    )


def notify_plan_payment(payment) -> None:
    """Alert when an ISP pays for a hosting plan."""
    _email_safely("plan_payment_email", payment)
    send_alert(
        title="Hosting Plan Payment Received",
        message=(
            f"{payment.isp.name} paid {payment.currency} {payment.amount:,.0f} for "
            f"Plan '{payment.plan.name}' via {payment.provider.upper()}."
        ),
        priority="high",
        tags=["moneybag", "white_check_mark"],
    )


def notify_router_down(router, reason: str = "") -> None:
    """Alert when a previously online router goes offline.

    Email goes to the ISP itself (alert address plus every owner login); the
    ntfy push goes to the platform topic, shared by every tenant.
    """
    _email_safely("router_down_email", router, reason)
    send_alert(
        title="Router Offline Alert",
        message=f"Router '{router.name}' ({router.isp.name}) is unreachable: {reason}",
        priority="urgent",
        tags=["warning", "satellite"],
    )
    _sms_safely(
        router.isp,
        router.isp.support_phone or router.isp.phone,
        f"{router.isp.name}: router {router.name} is offline. Check power and WAN.",
        "router_alert",
    )


def notify_router_up(router) -> None:
    """Alert once when a router that had failed answers again."""
    _email_safely("router_up_email", router)
    send_alert(
        title="Router Back Online",
        message=f"Router '{router.name}' ({router.isp.name}) is answering again.",
        priority="default",
        tags=["white_check_mark", "satellite"],
    )


def _email_safely(function: str, *args, **kwargs) -> None:
    """Run a mailer helper; mail is never allowed to break the caller."""
    try:
        from core import mailer

        getattr(mailer, function)(*args, **kwargs)
    except Exception as exc:  # noqa: BLE001
        log.warning("email %s failed: %s", function, exc)


def _sms_safely(tenant, phone: str, text: str, purpose: str) -> None:
    """Send through the one add-on-aware SMS path; never break an alert."""
    if not phone:
        return
    try:
        from apps.addons.services import send_sms

        classification = "critical" if purpose == "router_alert" else "normal"
        send_sms(tenant, phone, text, purpose, classification=classification)
    except Exception as exc:  # noqa: BLE001
        log.warning("SMS alert failed for tenant %s: %s", getattr(tenant, "pk", "?"), exc)


def notify_security_lockout(kind: str, ip: str, count: int) -> None:
    """Alert on potential brute force attack lockout."""
    send_alert(
        title="Security Lockout Alert",
        message=f"IP {ip} locked out after {count} failed attempts on '{kind}'.",
        priority="high",
        tags=["shield", "rotating_light"],
    )
