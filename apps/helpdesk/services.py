"""Ticket context, attachments, notifications, and thread helpers."""
from __future__ import annotations

import logging
import uuid
from pathlib import Path

from django.conf import settings
from django.core.files.base import ContentFile
from django.core.files.storage import default_storage
from django.utils import timezone

from apps.accounts.models import Membership
from apps.addons.services import send_sms, tenant_has_addon
from apps.billing.models import Payment
from apps.helpdesk.models import Ticket, TicketMessage
from apps.network.models import SessionEvent
from core.mailer import send_raw

log = logging.getLogger(__name__)

MAX_ATTACHMENT_BYTES = 2 * 1024 * 1024
IMAGE_TYPES = {
    "image/png": "png",
    "image/jpeg": "jpg",
    "image/webp": "webp",
}
MAGIC = {
    b"\x89PNG\r\n\x1a\n": ("png", "image/png"),
    b"\xff\xd8\xff": ("jpg", "image/jpeg"),
}
CATEGORY_VALUES = {choice for choice, _ in Ticket.CATEGORIES}


class AttachmentError(ValueError):
    pass


def build_ticket_context(isp) -> dict:
    """The context that travels with a ticket. No secrets, keys, or phone numbers."""
    routers = [
        {
            "name": router.name,
            "status": router.health_label,
            "last_seen": router.last_seen_at.isoformat() if router.last_seen_at else "",
        }
        for router in isp.routers.all()[:12]
    ]
    errors = [
        {
            "event": event.event,
            "detail": (event.detail or "")[:220],
            "at": event.created_at.isoformat(),
        }
        for event in SessionEvent.objects.filter(isp=isp, level="error").order_by("-created_at")[:5]
    ]
    payment = isp.payments.order_by("-created_at").first()
    last_payment = None
    if payment:
        last_payment = {
            "reference": payment.reference,
            "amount": str(payment.amount),
            "currency": payment.currency,
            "status": payment.status,
            "provider": payment.provider,
            "created_at": payment.created_at.isoformat(),
            "callback_status": (
                "settled"
                if payment.status == "paid"
                else ("callback_recorded" if payment.provider_reference else "awaiting_callback")
            ),
        }
    return {
        "plan": isp.plan_label,
        "plan_ends_at": isp.plan_ends_at.isoformat() if isp.plan_ends_at else "",
        "trial_ends_at": isp.trial_ends_at.isoformat() if isp.trial_ends_at else "",
        "routers": routers,
        "recent_errors": errors,
        "last_payment": last_payment,
        "sms_enabled": tenant_has_addon(isp, "sms"),
        "generated_at": timezone.now().isoformat(),
    }


def save_attachment(upload, isp) -> tuple[str, str]:
    """Validate and store one screenshot. Returns ``(path, original_name)``."""
    if upload is None:
        return "", ""
    if upload.size > MAX_ATTACHMENT_BYTES:
        raise AttachmentError("The screenshot must be 2 MB or smaller.")
    content_type = (getattr(upload, "content_type", "") or "").lower()
    if content_type not in IMAGE_TYPES:
        raise AttachmentError("Attach a PNG, JPG, or WebP image.")
    head = upload.read(16)
    upload.seek(0)
    ext = ""
    for magic, (detected_ext, _detected_type) in MAGIC.items():
        if head.startswith(magic):
            ext = detected_ext
            break
    if not ext and head[:4] == b"RIFF" and head[8:12] == b"WEBP":
        ext = "webp"
    if not ext:
        raise AttachmentError("That file is not a PNG, JPG, or WebP image.")
    path = f"support/{isp.slug}/{uuid.uuid4().hex}.{ext}"
    default_storage.save(path, ContentFile(upload.read()))
    return path, Path(upload.name or f"screenshot.{ext}").name[:200]


def attachment_is_safe(path: str) -> bool:
    return bool(path) and path.startswith("support/") and ".." not in path


def create_ticket(*, isp, requester, subject: str, category: str, message: str, upload=None, contact_phone="", transcript="") -> Ticket:
    subject = (subject or "").strip()[:160]
    body = (message or "").strip()
    if not subject:
        raise ValueError("Give the ticket a subject.")
    if not body:
        raise ValueError("Describe what you need help with.")
    if category not in CATEGORY_VALUES:
        category = "other"
    attachment, attachment_name = save_attachment(upload, isp)
    ticket = Ticket.objects.create(
        isp=isp,
        requester=requester,
        subject=subject,
        category=category,
        context=build_ticket_context(isp),
        contact_phone=(contact_phone or "").strip()[:24],
        transcript=transcript[:8000],
    )
    TicketMessage.objects.create(
        ticket=ticket,
        author=requester,
        author_type="tenant",
        body=body[:5000],
        attachment=attachment,
        attachment_name=attachment_name,
    )
    ticket.last_reply_at = timezone.now()
    ticket.save(update_fields=["last_reply_at", "updated_at"])
    notify_ticket(ticket, ticket.messages.first())
    return ticket


def add_tenant_reply(ticket: Ticket, user, body: str, upload=None) -> TicketMessage:
    body = (body or "").strip()
    if not body:
        raise ValueError("Write a reply before sending.")
    attachment, attachment_name = save_attachment(upload, ticket.isp)
    message = TicketMessage.objects.create(
        ticket=ticket,
        author=user,
        author_type="tenant",
        body=body[:5000],
        attachment=attachment,
        attachment_name=attachment_name,
    )
    ticket.status = "open"
    ticket.last_reply_at = timezone.now()
    ticket.save(update_fields=["status", "last_reply_at", "updated_at"])
    notify_ticket(ticket, message)
    return message


def add_platform_reply(ticket: Ticket, user, body: str, *, internal: bool = False) -> TicketMessage:
    body = (body or "").strip()
    if not body:
        raise ValueError("Write a reply before sending.")
    message = TicketMessage.objects.create(
        ticket=ticket,
        author=user,
        author_type="platform",
        body=body[:5000],
        is_internal=internal,
    )
    if not internal:
        ticket.status = "pending"
        ticket.last_reply_at = timezone.now()
        ticket.save(update_fields=["status", "last_reply_at", "updated_at"])
        notify_ticket(ticket, message)
    return message


def mark_viewed(ticket: Ticket, side: str) -> None:
    field = "last_viewed_by_tenant_at" if side == "tenant" else "last_viewed_by_platform_at"
    Ticket.objects.filter(pk=ticket.pk).update(**{field: timezone.now()})


def notify_ticket(ticket: Ticket, message: TicketMessage | None) -> None:
    """Email the other side, and SMS the tenant only when the add-on is active."""
    if message is None or message.is_internal:
        return
    label = str(ticket.id)[:8]
    if message.author_type == "tenant":
        to = (getattr(settings, "OPERATOR_ALERT_EMAIL", "") or getattr(settings, "ADMIN_EMAIL", "")).strip()
        if not to:
            return
        send_raw(
            f"[Pingota support] {ticket.isp.name}: {ticket.subject}",
            (
                f"Ticket #{label} from {ticket.isp.name}\n"
                f"Category: {ticket.get_category_display()}\n"
                f"Status: {ticket.get_status_display()}\n\n"
                f"{message.body}\n\n"
                f"Open: {settings.PUBLIC_BASE_URL}/platform/support/?t={ticket.id}"
            ),
            to,
            isp=ticket.isp,
            classification="normal",
            force_platform=True,
        )
        return

    recipients = []
    if ticket.requester and ticket.requester.email:
        recipients.append(ticket.requester.email)
    if not recipients:
        recipients = list(
            Membership.objects.filter(isp=ticket.isp, role="owner")
            .exclude(user__email="")
            .values_list("user__email", flat=True)[:3]
        )
    for address in recipients:
        send_raw(
            f"[Pingota support] {ticket.subject}",
            (
                f"Pingota replied to ticket #{label}.\n\n"
                f"{message.body}\n\n"
                f"Open: {settings.PUBLIC_BASE_URL}/admin/help/{ticket.id}/"
            ),
            address,
            isp=ticket.isp,
            classification="normal",
            force_platform=True,
        )
    if ticket.contact_phone and tenant_has_addon(ticket.isp, "sms"):
        result = send_sms(
            ticket.isp,
            ticket.contact_phone,
            f"{ticket.isp.name}: Pingota replied to ticket #{label}. Open the panel to read the reply.",
            "support_reply",
        )
        if not result.ok:
            log.info("ticket reply SMS not queued for %s: %s", ticket.pk, result.code)


def canned_replies():
    from apps.helpdesk.models import CannedReply

    return CannedReply.objects.all()
