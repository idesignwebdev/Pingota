"""Announcement targeting, reads, and email/SMS delivery.

Delivery rows are the outbox (one per recipient, deduplicated), drained by
the scheduler and after publish. Email goes through ``core.mailer`` as bulk
(critical severity maps to the critical budget class); SMS goes through the
platform gateway in ``core.sms`` at platform cost, never the ISP wallet.
"""
from __future__ import annotations

import logging
import threading

from django.conf import settings
from django.db.models import F
from django.utils import timezone

from apps.accounts.models import Membership
from apps.helpdesk.models import Announcement, AnnouncementDelivery, AnnouncementRead
from apps.tenants.models import Isp
from core.mailer import alert_recipients, send_raw
from core.sms import send_sms as platform_send_sms

log = logging.getLogger(__name__)


def targeted_isps(announcement) -> list:
    if announcement.audience_type == "selected":
        return list(announcement.audience_isps.all())
    return list(Isp.objects.all())


def recipient_users(announcement, isp):
    qs = Membership.objects.filter(isp=isp).select_related("user")
    if announcement.owners_only:
        qs = qs.filter(role="owner")
    return [member.user for member in qs]


def recipient_count(announcement) -> int:
    count = 0
    for isp in targeted_isps(announcement):
        count += len(recipient_users(announcement, isp))
    return count


def _visible(announcement, isp, role) -> bool:
    if announcement.owners_only and role != "owner":
        return False
    return announcement.targets_isp(isp)


def _sort_key(announcement):
    stamp = announcement.published_at or announcement.starts_at or announcement.created_at
    return (
        Announcement.SEVERITY_RANK.get(announcement.severity, 1),
        0 if announcement.pinned else 1,
        -(stamp.timestamp() if stamp else 0),
    )


def visible_announcements(isp, role, *, active_only: bool = False) -> list:
    now = timezone.now()
    # No prefetch_related here: the MongoDB backend does not support it for
    # the audience M2M, and toasts run on every panel page.
    qs = Announcement.objects.all()
    if active_only:
        # Window filter in the DB (this runs on every panel page via toasts);
        # non-active listing keeps the Python effective-status handling.
        from django.db.models import Q

        # Scheduled announcements stay status="scheduled" after their start
        # (they go live by effective status), so both states are admitted
        # here and is_active() below makes the final call.
        qs = qs.filter(status__in=["published", "scheduled"]).filter(
            Q(starts_at__isnull=True) | Q(starts_at__lte=now)
        ).filter(Q(ends_at__isnull=True) | Q(ends_at__gt=now))
    else:
        qs = qs.filter(status__in=["published", "scheduled", "archived"])
    rows = []
    for announcement in qs:
        if not _visible(announcement, isp, role):
            continue
        if active_only and not announcement.is_active(now):
            continue
        rows.append(announcement)
    rows.sort(key=_sort_key)
    return rows


def active_announcements(isp, role) -> list:
    return visible_announcements(isp, role, active_only=True)


def _read_row(announcement, user, isp, *, read=False, dismissed=False):
    now = timezone.now()
    row, _created = AnnouncementRead.objects.get_or_create(
        announcement=announcement, user=user, defaults={"isp": isp}
    )
    updates = {}
    if row.isp_id != isp.pk:
        updates["isp"] = isp
    if read and row.read_at is None:
        updates["read_at"] = now
    if dismissed and row.dismissed_at is None:
        updates["dismissed_at"] = now
        if row.read_at is None:
            updates["read_at"] = now
    if updates:
        for field, value in updates.items():
            setattr(row, field, value)
        AnnouncementRead.objects.filter(pk=row.pk).update(**updates)
        for field, value in updates.items():
            setattr(row, field, value)
    return row


def mark_read(announcement, user, isp) -> AnnouncementRead:
    return _read_row(announcement, user, isp, read=True)


def mark_dismissed(announcement, user, isp) -> AnnouncementRead | None:
    """Dismiss when allowed; critical non-dismissible stays until it ends."""
    if not announcement.dismissible:
        return None
    return _read_row(announcement, user, isp, read=True, dismissed=True)


def read_map(user, announcements) -> dict:
    if not user or not getattr(user, "is_authenticated", False) or not announcements:
        return {}
    rows = AnnouncementRead.objects.filter(user=user, announcement__in=list(announcements))
    return {row.announcement_id: row for row in rows}


def unread_count(user, isp, role) -> int:
    if user is None or not getattr(user, "is_authenticated", False):
        return 0
    active = active_announcements(isp, role)
    reads = read_map(user, active)
    return sum(1 for item in active if not (reads.get(item.pk) and reads[item.pk].read_at))


def banner_for(user, isp, role):
    """First active announcement not dismissed by this user."""
    if user is None or not getattr(user, "is_authenticated", False):
        return None, False
    active = active_announcements(isp, role)
    reads = read_map(user, active)
    for announcement in active:
        row = reads.get(announcement.pk)
        if row is not None and row.dismissed_at is not None:
            continue
        return announcement, bool(announcement.dismissible)
    return None, False


def toasts_for(user, isp, role, *, limit: int = 3) -> list:
    """Active announcements shown as dismissible toasts in the panel.

    Dismissed ones never come back; ones that cannot be dismissed stay
    until they end. ``limit`` matches the toast system's visible cap."""
    if user is None or not getattr(user, "is_authenticated", False):
        return []
    active = active_announcements(isp, role)
    reads = read_map(user, active)
    rows = []
    for announcement in active:
        row = reads.get(announcement.pk)
        if row is not None and row.dismissed_at is not None:
            continue
        rows.append(
            {"announcement": announcement, "can_dismiss": bool(announcement.dismissible)}
        )
        if len(rows) >= limit:
            break
    return rows


# --- delivery outbox --------------------------------------------------------

def queue_deliveries(announcement) -> int:
    """Create one queued row per email/SMS recipient. Idempotent per recipient."""
    if announcement.deliveries_queued_at is not None:
        return 0
    created = 0
    for isp in targeted_isps(announcement):
        if announcement.channel_email:
            opted_out = bool(getattr(isp, "announcement_email_optout", False))
            critical = announcement.severity == "critical"
            for address in alert_recipients(isp):
                key = address.strip()
                if not key:
                    continue
                _row, made = AnnouncementDelivery.objects.get_or_create(
                    announcement=announcement, channel="email", recipient=key[:254],
                    defaults={
                        "isp": isp,
                        "status": "skipped" if (opted_out and not critical) else "queued",
                        "error": "ISP opted out of announcement email" if (opted_out and not critical) else "",
                    },
                )
                created += int(made)
        if announcement.channel_sms:
            phone = (isp.support_phone or isp.phone or "").strip()
            if phone:
                _row, made = AnnouncementDelivery.objects.get_or_create(
                    announcement=announcement, channel="sms", recipient=phone[:254],
                    defaults={"isp": isp, "status": "queued"},
                )
                created += int(made)
            else:
                _row, made = AnnouncementDelivery.objects.get_or_create(
                    announcement=announcement, channel="sms", recipient=f"no-phone:{isp.slug}",
                    defaults={"isp": isp, "status": "failed", "error": "No phone number on this network"},
                )
                created += int(made)
    Announcement.objects.filter(pk=announcement.pk).update(deliveries_queued_at=timezone.now())
    return created


def _process_email(row) -> tuple[bool, str]:
    announcement = row.announcement
    classification = "critical" if announcement.severity == "critical" else "bulk"
    body = (
        f"{announcement.body}\n\n"
        f"Open your Pingota panel to see this announcement: "
        f"{settings.PUBLIC_BASE_URL}/admin/"
    )
    queued = send_raw(
        f"[Pingota] {announcement.title}",
        body,
        row.recipient,
        isp=row.isp,
        classification=classification,
        force_platform=True,
    )
    return bool(queued), "" if queued else "Held by the notification budget or mail not configured."


def _process_sms(row) -> tuple[bool, str]:
    from core import notifications

    announcement = row.announcement
    # Platform announcements are platform traffic (sent at platform cost):
    # they take the per-recipient anti-flood cap only, never the ISP's own
    # daily budget — the matching email path does the same via force_platform.
    decision = notifications.reserve(
        channel="sms",
        recipient=row.recipient,
        isp=None,
        classification="critical" if announcement.severity == "critical" else "bulk",
        via_own_provider=False,
        subject=announcement.title,
    )
    if not decision.allowed:
        return False, f"Held by the notification budget ({decision.scope})."
    text = f"Pingota: {announcement.title}. {announcement.body}"[:480]
    ok, message = platform_send_sms(row.recipient, text, isp=row.isp)
    return bool(ok), "" if ok else str(message)[:300]


def drain_deliveries(limit: int = 20) -> int:
    """Send queued rows; also queue deliveries for schedules that came due."""
    for announcement in Announcement.objects.filter(
        status="scheduled", deliveries_queued_at__isnull=True, starts_at__lte=timezone.now()
    )[:50]:
        try:
            queue_deliveries(announcement)
        except Exception:  # noqa: BLE001
            log.exception("announcement delivery queue failed for %s", announcement.pk)

    rows = list(
        AnnouncementDelivery.objects.filter(status="queued").select_related("announcement", "isp")[:limit]
    )
    done = 0
    for row in rows:
        if not row.announcement.is_active():
            continue
        AnnouncementDelivery.objects.filter(pk=row.pk).update(attempts=F("attempts") + 1)
        try:
            ok, error = _process_email(row) if row.channel == "email" else _process_sms(row)
        except Exception as exc:  # noqa: BLE001
            ok, error = False, str(exc)[:300]
        AnnouncementDelivery.objects.filter(pk=row.pk).update(
            status="sent" if ok else "failed",
            error="" if ok else error[:300],
            sent_at=timezone.now() if ok else None,
        )
        done += 1
    return done


def dispatch_deliveries() -> None:
    """Prompt background drain after publish; the scheduler sweeps the rest."""
    if getattr(settings, "TESTING", False):
        return

    def _run():
        from django.db import close_old_connections

        try:
            drain_deliveries(limit=50)
        except Exception:  # noqa: BLE001
            log.exception("announcement delivery drain failed")
        finally:
            close_old_connections()

    threading.Thread(target=_run, daemon=True).start()
