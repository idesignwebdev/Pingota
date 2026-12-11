"""Ticket context, attachments, notifications, and thread helpers."""
from __future__ import annotations

import logging
import uuid
from pathlib import Path

from datetime import timedelta

from django.conf import settings
from django.core.cache import cache
from django.core.files.base import ContentFile
from django.core.files.storage import default_storage
from django.utils import timezone
from django.utils.dateparse import parse_datetime

from apps.accounts.models import Membership
from apps.addons.services import send_sms, tenant_has_addon
from apps.billing.models import Payment
from apps.helpdesk.models import Ticket, TicketMessage
from apps.network.models import SessionEvent
from core.mailer import send_raw
from core.times import iso_display, iso_utc, parse_display_datetime, to_display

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
            "last_seen": iso_display(router.last_seen_at),
        }
        for router in isp.routers.all()[:12]
    ]
    errors = [
        {
            "event": event.event,
            "detail": (event.detail or "")[:220],
            "at": iso_display(event.created_at),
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
            "created_at": iso_display(payment.created_at),
            "callback_status": (
                "settled"
                if payment.status == "paid"
                else ("callback_recorded" if payment.provider_reference else "awaiting_callback")
            ),
        }
    return {
        "plan": isp.plan_label,
        "plan_ends_at": iso_display(isp.plan_ends_at),
        "trial_ends_at": iso_display(isp.trial_ends_at),
        "routers": routers,
        "recent_errors": errors,
        "last_payment": last_payment,
        "sms_enabled": tenant_has_addon(isp, "sms"),
        "generated_at": iso_display(timezone.now()),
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
        # Matches the cap transcript() redacts to, so a long conversation
        # keeps its most recent messages instead of losing the tail here.
        transcript=transcript[:12000],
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
    if ticket.status == "closed":
        raise ValueError("This ticket is closed. Reopen it to reply.")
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
    if ticket.status == "closed" and not internal:
        raise ValueError("This ticket is closed. Reopen it to reply.")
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


# ---------------------------------------------------------------------------
# Live ticket chat: typing, presence, and tiny polls.
#
# Typing and presence live only in the cache (never the database). Both store
# an ISO timestamp as the value so their age can be checked directly; the
# cache TTL is the backstop that drops stale keys.
# ---------------------------------------------------------------------------

TYPING_TTL_SECONDS = 4
PRESENCE_TTL_SECONDS = 60
VIEW_MARK_MIN_INTERVAL = timedelta(seconds=15)
SUPPORT_HOURS_LABEL = getattr(settings, "SUPPORT_HOURS_LABEL", "8am to 8pm EAT")
STATUS_LABELS = {"open": "Open", "pending": "Pending", "closed": "Closed"}


def _role_key(prefix: str, ticket_id, role: str) -> str:
    return f"{prefix}:{ticket_id}:{role}"


def typing_cache_key(ticket_id, role: str) -> str:
    return _role_key("ticket-typing", ticket_id, role)


def presence_cache_key(ticket_id, role: str) -> str:
    return _role_key("ticket-presence", ticket_id, role)


def _cache_timestamp(key: str, max_age_seconds: int):
    """Return the cached timestamp if it is still fresh, else ``None``."""
    try:
        raw = cache.get(key)
    except Exception:  # noqa: BLE001 - a cache miss must never break a page
        return None
    if not raw:
        return None
    at = parse_datetime(str(raw)) if isinstance(raw, str) else raw
    if at is None:
        return None
    if timezone.is_naive(at):
        at = parse_display_datetime(at)
    if timezone.now() - at > timedelta(seconds=max_age_seconds):
        return None
    return at


def set_typing(ticket: Ticket, role: str) -> None:
    try:
        cache.set(typing_cache_key(ticket.pk, role), iso_utc(timezone.now()), TYPING_TTL_SECONDS)
    except Exception:  # noqa: BLE001
        pass


def is_typing(ticket_id, role: str) -> bool:
    return _cache_timestamp(typing_cache_key(ticket_id, role), TYPING_TTL_SECONDS) is not None


def heartbeat(ticket: Ticket, role: str) -> None:
    try:
        cache.set(
            presence_cache_key(ticket.pk, role), iso_utc(timezone.now()), PRESENCE_TTL_SECONDS
        )
    except Exception:  # noqa: BLE001
        pass


def other_role(role: str) -> str:
    return "platform" if role == "tenant" else "tenant"


def _viewed_at(ticket: Ticket, role: str):
    return ticket.last_viewed_by_tenant_at if role == "tenant" else ticket.last_viewed_by_platform_at


def other_presence(ticket: Ticket, viewer_role: str) -> dict:
    """Presence of the other party on this ticket page.

    Online comes from the presence cache; when that expires we fall back to
    the other side's last viewed time (kept fresh while they poll) so a
    "last seen" label still works. No IPs or personal data are involved.
    """
    role = other_role(viewer_role)
    cached = _cache_timestamp(presence_cache_key(ticket.pk, role), PRESENCE_TTL_SECONDS)
    viewed = _viewed_at(ticket, role)
    last_seen = cached or viewed
    return {
        "other_role": role,
        "other_online": cached is not None,
        "other_last_seen_at": iso_utc(last_seen) or None,
    }


def author_display(message: TicketMessage, ticket: Ticket, viewer_role: str) -> tuple[str, str]:
    """Display name and initials for a message, from the viewer's side."""
    if message.author_type == "platform":
        name = "Pingota support"
    elif message.author_type == "tenant":
        if viewer_role == "platform":
            name = ticket.isp.name if ticket.isp_id else "ISP"
        else:
            name = message.author.username if message.author_id else "You"
    else:
        name = "Pingota"
    words = [w for w in name.replace(".", " ").replace("_", " ").split() if w]
    initials = "".join(word[0] for word in words[:2]).upper() or "P"
    return name, initials


def _is_mine(message: TicketMessage, viewer_role: str) -> bool:
    if viewer_role == "tenant":
        return message.author_type == "tenant"
    return message.author_type == "platform"


def serialize_message(message: TicketMessage, ticket: Ticket, viewer_role: str) -> dict:
    """Plain-text payload for one message. ``body`` is raw text: the client
    must insert it as text (never HTML) and may linkify URLs itself."""
    name, initials = author_display(message, ticket, viewer_role)
    viewed_by_other = _viewed_at(ticket, other_role(viewer_role))
    seen = bool(
        _is_mine(message, viewer_role)
        and not message.is_internal
        and viewed_by_other
        and message.created_at
        and viewed_by_other >= message.created_at
    )
    return {
        "id": str(message.pk),
        "author_type": message.author_type,
        "author_id": str(message.author_id) if message.author_id else "",
        "author_name": name,
        "initials": initials,
        "body": message.body,
        "created_at": iso_utc(message.created_at) or None,
        "is_internal": bool(message.is_internal),
        "mine": _is_mine(message, viewer_role),
        "seen": seen,
        "seen_at": iso_utc(viewed_by_other) or None,
        "attachment_name": message.attachment_name or "",
        "attachment_url_name": (
            "panel:help_attachment" if viewer_role == "tenant" else "platform:support_attachment"
        )
        if message.attachment
        else "",
        "attachment_message_id": str(message.pk) if message.attachment else "",
    }


def _day_label(day, today) -> str:
    if day == today:
        return "Today"
    if day == today - timedelta(days=1):
        return "Yesterday"
    return day.strftime("%d %b")


def build_thread_items(ticket: Ticket, messages, viewer_role: str) -> list[dict]:
    """Rows for the server-rendered thread: day separators, centred system
    lines, and chat messages with grouping (head only on the first of a
    run from the same sender on the same day)."""
    items: list[dict] = []
    today = to_display(timezone.now()).date()
    prev_day = None
    prev_group = None
    for message in messages:
        created = to_display(message.created_at) if message.created_at else to_display(timezone.now())
        day = created.date()
        if day != prev_day:
            items.append(
                {"kind": "day", "day": day.isoformat(), "label": _day_label(day, today), "message": message}
            )
            prev_group = None
            prev_day = day
        if message.author_type == "system":
            items.append({"kind": "system", "message": message})
            prev_group = None
            continue
        group = (message.author_type, bool(message.is_internal), message.author_id)
        name, initials = author_display(message, ticket, viewer_role)
        payload = serialize_message(message, ticket, viewer_role)
        items.append(
            {
                "kind": "message",
                "message": message,
                "mine": payload["mine"],
                "author_name": name,
                "initials": initials,
                "show_head": group != prev_group,
                "seen": payload["seen"],
                "seen_at": payload["seen_at"],
                "seen_at_dt": _viewed_at(ticket, other_role(viewer_role)) if payload["seen"] else None,
                "attachment_url_name": payload["attachment_url_name"],
            }
        )
        prev_group = group
    return items


def visible_messages(ticket: Ticket, viewer_role: str):
    qs = ticket.messages.select_related("author").order_by("created_at")
    if viewer_role == "tenant":
        qs = qs.filter(is_internal=False)
    return qs


def _after_queryset(qs, ticket: Ticket, after_raw: str):
    """Filter to messages after ``after`` (a message id, or an ISO datetime
    for compatibility with older clients)."""
    after_raw = (after_raw or "").strip()
    if not after_raw:
        return qs
    anchor = qs.filter(pk=after_raw).first() if _looks_like_uuid(after_raw) else None
    if anchor is not None and anchor.created_at:
        return qs.filter(created_at__gt=anchor.created_at)
    parsed = parse_datetime(after_raw)
    if parsed is not None:
        if timezone.is_naive(parsed):
            parsed = parse_display_datetime(parsed)
        return qs.filter(created_at__gt=parsed)
    return qs.none()


def _looks_like_uuid(value: str) -> bool:
    try:
        uuid.UUID(value)
        return True
    except (ValueError, AttributeError, TypeError):
        return False


def mark_viewed_throttled(ticket: Ticket, role: str) -> None:
    """Record that this side has the ticket open, at most once per interval,
    so polling "seen" state stays current without a write every 3 seconds."""
    viewed = _viewed_at(ticket, role)
    if viewed is None or timezone.now() - viewed > VIEW_MARK_MIN_INTERVAL:
        mark_viewed(ticket, role)
        field = "last_viewed_by_tenant_at" if role == "tenant" else "last_viewed_by_platform_at"
        setattr(ticket, field, timezone.now())


def unread_counts(tickets, side: str) -> dict:
    """``{ticket_id: unread}`` for a page of tickets in at most two queries.

    The per-ticket properties (``tenant_unread``/``platform_unread``) each
    run a COUNT; on a list page or the branding badge that was one query per
    ticket on every request/poll. Tickets whose messages were prefetched
    are counted from that cache for free. ``side`` is the viewer's side:
    ``"tenant"`` counts platform messages, ``"platform"`` counts tenant ones.
    """
    from django.db.models import Count

    tickets = list(tickets)
    if not tickets:
        return {}
    viewed_field = "last_viewed_by_tenant_at" if side == "tenant" else "last_viewed_by_platform_at"
    author_type = "platform" if side == "tenant" else "tenant"
    counts: dict = {}
    pending = []
    for ticket in tickets:
        viewed = getattr(ticket, viewed_field, None)
        cache = getattr(ticket, "_prefetched_objects_cache", None) or {}
        if "messages" in cache:
            counts[ticket.pk] = sum(
                1
                for message in cache["messages"]
                if message.author_type == author_type
                and not message.is_internal
                and (viewed is None or (message.created_at and message.created_at > viewed))
            )
        else:
            pending.append((ticket, viewed))
    if pending:
        base = TicketMessage.objects.filter(author_type=author_type)
        if side == "tenant":
            base = base.filter(is_internal=False)
        never_viewed = [ticket for ticket, viewed in pending if viewed is None]
        if never_viewed:
            totals = (
                base.filter(ticket_id__in=[t.pk for t in never_viewed])
                .values("ticket_id")
                .annotate(n=Count("id"))
            )
            for row in totals:
                counts[row["ticket_id"]] = int(row["n"])
            for ticket in never_viewed:
                counts.setdefault(ticket.pk, 0)
        viewed_rows = [(ticket, viewed) for ticket, viewed in pending if viewed is not None]
        if viewed_rows:
            # One messages query bounded by the oldest viewed stamp in the
            # page, then compared per ticket in Python. The bound keeps this
            # to recent mail in practice (view stamps refresh while polling).
            thresholds = {ticket.pk: viewed for ticket, viewed in viewed_rows}
            oldest = min(thresholds.values())
            rows = base.filter(
                ticket_id__in=list(thresholds), created_at__gt=oldest
            ).values_list("ticket_id", "created_at")
            for ticket_id, created_at in rows:
                if created_at and created_at > thresholds[ticket_id]:
                    counts[ticket_id] = counts.get(ticket_id, 0) + 1
            for ticket_id in thresholds:
                counts.setdefault(ticket_id, 0)
    return counts


def annotate_unread(tickets, side: str) -> list:
    """Attach ``unread_n`` to each ticket (templates read it instead of the
    per-ticket property, which would query once per row)."""
    tickets = list(tickets)
    counts = unread_counts(tickets, side)
    for ticket in tickets:
        ticket.unread_n = counts.get(ticket.pk, 0)
    return tickets


def global_unread_count(ticket: Ticket, viewer_role: str) -> int:
    """Badge total for the viewer's side (same scope as the page context)."""
    if viewer_role == "tenant":
        tickets = (
            Ticket.objects.filter(isp=ticket.isp)
            .exclude(status="closed")
            .only("id", "last_viewed_by_tenant_at")[:40]
        )
    else:
        tickets = Ticket.objects.filter(status__in=["open", "pending"]).only(
            "id", "last_viewed_by_platform_at"
        )[:200]
    return sum(unread_counts(tickets, viewer_role).values())


def poll_ticket(ticket: Ticket, viewer_role: str, after_raw: str = "") -> dict:
    """Tiny poll payload: only new messages, the other side's typing and
    presence, ticket status, and the viewer's unread badge total."""
    heartbeat(ticket, viewer_role)
    mark_viewed_throttled(ticket, viewer_role)
    qs = _after_queryset(visible_messages(ticket, viewer_role), ticket, after_raw)
    messages = list(qs[:50])
    role = other_role(viewer_role)
    presence = other_presence(ticket, viewer_role)
    viewed_by_other = _viewed_at(ticket, role)
    return {
        "ok": True,
        "status": ticket.status,
        "status_label": STATUS_LABELS.get(ticket.status, ticket.status),
        "messages": [serialize_message(m, ticket, viewer_role) for m in messages],
        "typing": is_typing(ticket.pk, role),
        **presence,
        "other_viewed_at": iso_utc(viewed_by_other) or None,
        "unread_count": global_unread_count(ticket, viewer_role),
        "support_hours_label": SUPPORT_HOURS_LABEL,
    }
