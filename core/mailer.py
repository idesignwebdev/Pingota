"""Transactional email.

Covers the messages an ISP platform has to send by mail:

* a welcome / account confirmation to the operator who signs up
* a new-signup notice to the platform inbox
* a hosting receipt when a plan payment is confirmed
* an outage notice when a previously online router stops answering
* a security lockout notice

Delivery runs in a short-lived daemon thread with a bounded pool, the same
fail-safe shape as ``core.alerts``: the call never blocks a request or the
scheduler loop, a slow SMTP host cannot pile up threads, and failures are
logged instead of raised. When EMAIL_HOST is blank Django falls back to the
console backend and the message is printed to the log, which is what a laptop
install wants.

Rendering templates makes database queries (branding, router rows), so callers
must build the context *before* handing it here — nothing in the thread touches
the ORM.
"""
from __future__ import annotations

import logging
import threading

from django.conf import settings
from django.core.mail import EmailMultiAlternatives, get_connection
from django.template.loader import render_to_string

log = logging.getLogger(__name__)

#: At most this many messages are in flight at once. A dead SMTP host then costs
#: a handful of threads, not one per router per minute.
MAX_IN_FLIGHT = 4
_slots = threading.Semaphore(MAX_IN_FLIGHT)


def notify_email() -> str:
    """The platform inbox for signups, payments and security events."""
    return (
        getattr(settings, "OPERATOR_ALERT_EMAIL", "")
        or getattr(settings, "ADMIN_EMAIL", "")
        or ""
    ).strip()


def is_configured() -> bool:
    """True when a real recipient can exist; the console backend needs no host."""
    return bool(settings.EMAIL_HOST) or settings.EMAIL_BACKEND.endswith("console.EmailBackend")


def render(email: str, context: dict | None = None):
    """Return ``(subject, text_body, html_body)`` for ``templates/emails/<email>.{txt,html}``.

    Missing templates are a programming error, so this raises; callers wrap it.
    The subject is passed in the context so each template only carries the body.
    """
    data = dict(context or {})
    data.setdefault("brand", getattr(settings, "PUBLIC_BASE_URL", ""))
    text = render_to_string(f"emails/{email}.txt", data)
    html = render_to_string(f"emails/{email}.html", data)
    return data["subject"], text, html


def send_email(email: str, to: str | list[str], context: dict | None = None) -> None:
    """Queue a templated email for background delivery. Never raises."""
    recipients = [to] if isinstance(to, str) else list(to)
    recipients = [address.strip() for address in recipients if address and address.strip()]
    if not recipients or not email:
        return
    if not is_configured():
        log.debug("skipping email %s: no EMAIL_HOST", email)
        return
    _spawn(_deliver, email, recipients, dict(context or {}))


def send_raw(subject: str, body: str, to: str | list[str], *, html: str | None = None) -> None:
    """Queue a plain message. Same guarantees as :func:`send_email`."""
    recipients = [to] if isinstance(to, str) else list(to)
    recipients = [address.strip() for address in recipients if address and address.strip()]
    if not recipients:
        return
    if not is_configured():
        log.debug("skipping raw email: no EMAIL_HOST")
        return
    _spawn(_deliver_raw, subject, body, recipients, html)


def _spawn(target, *args) -> None:
    """Start a delivery thread if a slot is free; otherwise drop and log.

    Dropping is deliberate. Mail must never queue unboundedly while an SMTP
    server hangs: the platform's critical path (expiry, provisioning) must keep
    running.
    """
    if not _slots.acquire(blocking=False):
        log.warning("email dropped: %s delivery slots busy (%s)", MAX_IN_FLIGHT, args[0])
        return
    threading.Thread(target=_run, args=(target, args), daemon=True).start()


def _run(target, args) -> None:
    try:
        target(*args)
    except Exception as exc:  # noqa: BLE001 - mail must never break the caller
        log.warning("email delivery failed (%s): %s", args[0], exc)
    finally:
        _slots.release()


def _deliver(email: str, recipients: list[str], context: dict) -> None:
    subject, text, html = render(email, context)
    _send(subject, text, html, recipients)


def _deliver_raw(subject: str, body: str, recipients: list[str], html: str | None) -> None:
    _send(subject, body, html, recipients)


def _send(subject: str, text: str, html: str | None, recipients: list[str]) -> None:
    message = EmailMultiAlternatives(
        subject=subject,
        body=text,
        from_email=settings.DEFAULT_FROM_EMAIL,
        to=recipients,
        connection=get_connection(),
    )
    if html:
        message.attach_alternative(html, "text/html")
    sent = message.send()
    if sent:
        log.info("email sent: %s -> %s", subject, ", ".join(recipients))
    else:
        log.warning("email not accepted by the backend: %s -> %s", subject, ", ".join(recipients))


# --- Concrete messages ------------------------------------------------------

def welcome_operator(email: str, *, business_name: str, portal_url: str, contact_name: str = "") -> None:
    """Confirm account creation and point the operator at the panel."""
    if not email:
        return
    send_email(
        "welcome_operator",
        email,
        {
            "subject": f"Welcome to Pingota — {business_name} is ready",
            "business_name": business_name,
            "contact_name": contact_name or email,
            "portal_url": portal_url,
            "panel_url": f"{settings.PUBLIC_BASE_URL}/admin/",
        },
    )


def confirm_operator(
    email: str,
    *,
    business_name: str,
    confirm_url: str,
    portal_url: str,
    contact_name: str = "",
    hours: int = 48,
) -> None:
    """The signup confirmation: click the link to open the panel.

    This is the only step between signup and a working account — there is no
    moderator review.
    """
    if not email:
        return
    send_email(
        "confirm_signup",
        email,
        {
            "subject": f"Confirm your email to open {business_name} on Pingota",
            "business_name": business_name,
            "contact_name": contact_name or email,
            "confirm_url": confirm_url,
            "portal_url": portal_url,
            "hours": hours,
        },
    )


def notify_signup_email(*, business_name: str, contact_name: str, email: str, phone: str, county: str, routers) -> None:
    """Tell the platform inbox a new ISP joined. Synchronous on purpose: callers
    already invoke it from a non-critical path and a mock needs a real call."""
    to = notify_email()
    if not to:
        return
    send_email(
        "signup_notify",
        to,
        {
            "subject": f"New ISP signup: {business_name}",
            "business_name": business_name,
            "contact_name": contact_name or "N/A",
            "signup_email": email,
            "phone": phone,
            "county": county or "N/A",
            "routers": routers,
            "admin_url": f"{settings.PUBLIC_BASE_URL}/django-admin/accounts/signuprequest/",
        },
    )


def router_down_email(router, reason: str = "") -> None:
    """Email the ISP's alert address when a live router goes offline."""
    isp = router.isp
    recipients = alert_recipients(isp)
    if not recipients:
        return
    send_email(
        "router_down",
        recipients,
        {
            "subject": f"Router offline: {router.name} — {isp.name}",
            "isp_name": isp.name,
            "router_name": router.name,
            "router_host": router.host or "unknown",
            "reason": reason or "unreachable",
            "router_url": f"{settings.PUBLIC_BASE_URL}/admin/routers/{router.pk}/",
            "support_phone": isp.support_phone or "",
        },
    )


def router_up_email(router) -> None:
    """Email the ISP once when a router that failed answers again."""
    isp = router.isp
    recipients = alert_recipients(isp)
    if not recipients:
        return
    send_email(
        "router_up",
        recipients,
        {
            "subject": f"Router back online: {router.name} — {isp.name}",
            "isp_name": isp.name,
            "router_name": router.name,
            "router_host": router.host or "unknown",
            "router_url": f"{settings.PUBLIC_BASE_URL}/admin/routers/{router.pk}/",
            "support_phone": isp.support_phone or "",
        },
    )


def password_reset_email(email: str, *, business_name: str, reset_url: str) -> None:
    """Send a one-time password reset link. The token is never logged."""
    if not email:
        return
    days = max(1, int(getattr(settings, "PASSWORD_RESET_TIMEOUT", 259200)) // 86400)
    send_email(
        "password_reset",
        email,
        {
            "subject": f"Reset your {business_name} password",
            "business_name": business_name,
            "reset_url": reset_url,
            "days": days,
        },
    )


def plan_payment_email(payment) -> None:
    """Receipt to the ISP operator for a confirmed hosting payment."""
    isp = payment.isp
    recipients = alert_recipients(isp)
    if not recipients:
        return
    send_email(
        "plan_receipt",
        recipients,
        {
            "subject": f"Payment received — {payment.plan.name}",
            "isp_name": isp.name,
            "plan_name": payment.plan.name,
            "amount": f"{payment.currency} {payment.amount:,.0f}",
            "provider": payment.provider.upper(),
            "reference": payment.reference,
            "period_end": payment.period_end.strftime("%d %b %Y") if payment.period_end else "",
        },
    )


def alert_recipients(isp) -> list[str]:
    """Everyone who should hear about an ISP's routers: the alert inbox plus
    every owner login that has an email address.

    Owner logins are included even before they confirm their email: the alert
    address an operator typed is only proven when the confirmation link is
    opened, so the sign-in address is the fallback that still reaches them
    during setup. Platform accounts are never included.
    """
    addresses: list[str] = []
    configured = (getattr(isp, "alert_email", "") or "").strip()
    if configured:
        addresses.append(configured)
    try:
        for membership in isp.members.filter(role="owner").select_related("user"):
            user = membership.user
            if user.is_superuser or user.is_staff:
                continue
            address = (getattr(user, "email", "") or "").strip()
            if address:
                addresses.append(address)
    except Exception:  # noqa: BLE001 - a broken lookup must not mute outages
        log.exception("could not read operator emails for %s", getattr(isp, "slug", "?"))
    return list(dict.fromkeys(addresses))
