"""Platform announcements: list, compose, schedule, publish, archive."""
from __future__ import annotations

import logging
from datetime import datetime, time as dt_time

from django.contrib import messages
from django.db.models import Q
from django.shortcuts import get_object_or_404, redirect, render
from django.utils import timezone
from django.utils.dateparse import parse_datetime
from django.views.decorators.http import require_GET, require_POST

from apps.helpdesk import announcement_services
from apps.helpdesk.models import Announcement, AnnouncementDelivery
from apps.tenants.models import Isp, SubscriptionPlan
from apps.web.platform_views import platform_required, write_platform_audit
from core.times import display_tz, format_display

log = logging.getLogger(__name__)
NAIROBI = display_tz()

TEMPLATES = {
    "maintenance": {
        "title": "Planned maintenance",
        "body": "We will carry out maintenance on Pingota.\n\nExpected window: \nDuring this time the panel and captive portal may be briefly unavailable. No action is needed from you.",
        "type": "maintenance",
        "severity": "important",
    },
    "outage_resolved": {
        "title": "Outage resolved",
        "body": "The incident affecting Pingota services has been resolved.\n\nIf your network is still affected, open a support ticket and we will check it.",
        "type": "incident",
        "severity": "important",
    },
    "feature": {
        "title": "New feature",
        "body": "A new feature is available in your panel.\n\nOpen the relevant section of the panel to try it. Tell support if anything does not look right.",
        "type": "feature",
        "severity": "normal",
    },
    "billing": {
        "title": "Billing notice",
        "body": "This is a billing notice from Pingota.\n\nPlease review your plan and payment status in Revenue. Contact support if a payment looks wrong.",
        "type": "billing",
        "severity": "important",
    },
}


def _saved_message(announcement, intent):
    if intent == "publish":
        return "Announcement published — sending now."
    if intent == "schedule" and announcement.starts_at:
        return f"Announcement scheduled for {format_display(announcement.starts_at, '%d %b %H:%M')}. It sends when that time arrives."
    if announcement.status == "draft":
        return "Draft saved. It will not send until you publish or schedule it."
    return "Announcement saved."


def _audit(request, action, announcement, detail=""):
    write_platform_audit(
        request,
        f"announcement.{action}",
        target=announcement.title[:120],
        detail=f"id={announcement.pk}; status={announcement.status}; {detail}"[:1000],
    )


def _plans():
    codes = list(SubscriptionPlan.objects.order_by("code").values_list("code", flat=True))
    for code, _label in Isp.PLAN_CHOICES:
        if code not in codes:
            codes.append(code)
    return codes


def _parse_dt(raw):
    text = (raw or "").strip()
    if not text:
        return None
    parsed = parse_datetime(text.replace(" ", "T"))
    if parsed is None:
        raise ValueError("Enter the date and time as shown by the picker.")
    if timezone.is_naive(parsed):
        parsed = parsed.replace(tzinfo=display_tz())
    return parsed


def _form_values(announcement=None, template_key=""):
    if announcement is not None:
        return {
            "title": announcement.title,
            "body": announcement.body,
            "type": announcement.type,
            "severity": announcement.severity,
            "audience_type": announcement.audience_type,
            "audience_isps": [str(pk) for pk in announcement.audience_isps.values_list("pk", flat=True)],
            "audience_plans": list(announcement.audience_plans or []),
            "owners_only": announcement.owners_only,
            "starts_at": announcement.starts_at,
            "ends_at": announcement.ends_at,
            "pinned": announcement.pinned,
            "dismissible": announcement.dismissible,
            "channel_in_app": announcement.channel_in_app,
            "channel_email": announcement.channel_email,
            "channel_sms": announcement.channel_sms,
        }
    base = {
        "title": "", "body": "", "type": "info", "severity": "normal",
        "audience_type": "all", "audience_isps": [], "audience_plans": [],
        "owners_only": False, "starts_at": None, "ends_at": None,
        "pinned": False, "dismissible": True,
        "channel_in_app": True, "channel_email": False, "channel_sms": False,
    }
    base.update(TEMPLATES.get(template_key, {}))
    return base


def _submitted_values(request):
    return {
        "title": (request.POST.get("title") or "").strip()[:160],
        "body": (request.POST.get("body") or "").strip()[:5000],
        "type": (request.POST.get("type") or "info").strip(),
        "severity": (request.POST.get("severity") or "normal").strip(),
        "audience_type": (request.POST.get("audience_type") or "all").strip(),
        "audience_isps": request.POST.getlist("audience_isps"),
        "audience_plans": request.POST.getlist("audience_plans"),
        "owners_only": request.POST.get("owners_only") == "on",
        "starts_at_raw": (request.POST.get("starts_at") or "").strip(),
        "ends_at_raw": (request.POST.get("ends_at") or "").strip(),
        "pinned": request.POST.get("pinned") == "on",
        "dismissible": request.POST.get("dismissible") == "on",
        "channel_in_app": request.POST.get("channel_in_app") == "on",
        "channel_email": request.POST.get("channel_email") == "on",
        "channel_sms": request.POST.get("channel_sms") == "on",
    }


def _apply(request, announcement, values, intent):
    """Validate and save form values. Returns an error string or None."""
    if not values["title"]:
        return "Give the announcement a title."
    if not values["body"]:
        return "Write the announcement text."
    if values["type"] not in {v for v, _ in Announcement.TYPES}:
        return "Choose an announcement type."
    if values["severity"] not in {v for v, _ in Announcement.SEVERITIES}:
        return "Choose a severity."
    if values["audience_type"] not in {v for v, _ in Announcement.AUDIENCES}:
        return "Choose who this announcement is for."
    if values["audience_type"] == "selected" and not values["audience_isps"]:
        return "Choose at least one ISP, or change the audience to all ISPs."
    if values["audience_type"] == "plan" and not values["audience_plans"]:
        return "Choose at least one plan, or change the audience."
    if not (values["channel_in_app"] or values["channel_email"] or values["channel_sms"]):
        return "Choose at least one delivery channel."
    try:
        starts_at = _parse_dt(values["starts_at_raw"])
        ends_at = _parse_dt(values["ends_at_raw"])
    except ValueError as exc:
        return str(exc)
    if starts_at and ends_at and ends_at <= starts_at:
        return "The end time must be after the start time."
    if intent == "schedule" and starts_at is None:
        return "Set a start date and time to schedule this announcement."

    was_published = announcement.status == "published"
    announcement.title = values["title"]
    announcement.body = values["body"]
    announcement.type = values["type"]
    announcement.severity = values["severity"]
    announcement.audience_type = values["audience_type"]
    announcement.audience_plans = values["audience_plans"][:20]
    announcement.owners_only = values["owners_only"]
    announcement.starts_at = starts_at
    announcement.ends_at = ends_at
    announcement.pinned = values["pinned"]
    announcement.dismissible = values["dismissible"]
    announcement.channel_in_app = values["channel_in_app"]
    announcement.channel_email = values["channel_email"]
    announcement.channel_sms = values["channel_sms"]

    now = timezone.now()
    newly_live = False
    if intent == "save":
        newly_live = announcement.status == "scheduled" and starts_at is not None and starts_at <= now
    elif announcement.status != "archived":
        if intent == "draft":
            announcement.status = "draft"
        elif intent == "schedule":
            announcement.status = "scheduled"
            if starts_at and starts_at <= now:
                # A schedule in the past is live now; the drain queues its mail.
                newly_live = True
        else:  # publish
            if starts_at is None or starts_at > now:
                announcement.starts_at = now
                starts_at = now
            announcement.status = "published"
            if announcement.published_at is None:
                announcement.published_at = now
            newly_live = True
    if was_published:
        announcement.edited_at = now
    announcement.save()
    announcement.audience_isps.set(values["audience_isps"] if values["audience_type"] == "selected" else [])
    if newly_live and announcement.status in {"published", "scheduled"}:
        announcement_services.queue_deliveries(announcement)
        announcement_services.dispatch_deliveries()
    return None


def _render_form(request, announcement, values, *, is_new=False):
    return render(
        request,
        "admin/platform_announcement_form.html",
        {
            "platform_nav": "announcements",
            "announcement": announcement,
            "values": values,
            "is_new": is_new,
            "isps": Isp.objects.order_by("name"),
            "plans": _plans(),
            "templates": TEMPLATES,
            "types": Announcement.TYPES,
            "severities": Announcement.SEVERITIES,
            "audiences": Announcement.AUDIENCES,
            "deliveries": AnnouncementDelivery.objects.filter(announcement=announcement).order_by("channel", "recipient")[:50]
            if announcement is not None and announcement.pk
            else [],
        },
    )


@platform_required
@require_GET
def announcement_list(request):
    q = (request.GET.get("q") or "").strip()
    status = (request.GET.get("status") or "").strip()
    announcements = Announcement.objects.order_by("-created_at")
    if status in {v for v, _ in Announcement.STATUSES}:
        announcements = announcements.filter(status=status)
    if q:
        announcements = announcements.filter(Q(title__icontains=q) | Q(body__icontains=q))
    rows = []
    for announcement in announcements[:200]:
        rows.append(
            {
                "announcement": announcement,
                "reads": announcement.reads.count(),
                "recipients": announcement_services.recipient_count(announcement),
                "sent": announcement.deliveries.filter(status="sent").count(),
                "failed": announcement.deliveries.filter(status="failed").count(),
                "display_status": announcement.effective_status(),
            }
        )
    return render(
        request,
        "admin/platform_announcements.html",
        {
            "platform_nav": "announcements",
            "rows": rows,
            "q": q,
            "status_filter": status,
            "statuses": Announcement.STATUSES,
        },
    )


@platform_required
@require_GET
def announcement_new(request):
    template_key = (request.GET.get("template") or "").strip()
    return _render_form(request, Announcement(), _form_values(template_key=template_key), is_new=True)


@platform_required
@require_POST
def announcement_create(request):
    announcement = Announcement(created_by=request.user)
    values = _submitted_values(request)
    intent = (request.POST.get("intent") or "draft").strip()
    if intent not in {"draft", "publish", "schedule"}:
        intent = "draft"
    error = _apply(request, announcement, values, intent)
    if error:
        values.setdefault("starts_at", _parse_dt_safe(values["starts_at_raw"]))
        values.setdefault("ends_at", _parse_dt_safe(values["ends_at_raw"]))
        messages.error(request, error)
        return _render_form(request, announcement, values, is_new=True)
    _audit(request, "create" if intent == "draft" else intent, announcement)
    messages.success(request, _saved_message(announcement, intent))
    return redirect("platform:announcements")


def _parse_dt_safe(raw):
    try:
        return _parse_dt(raw)
    except ValueError:
        return None


@platform_required
@require_GET
def announcement_edit(request, announcement_id):
    announcement = get_object_or_404(Announcement, pk=announcement_id)
    return _render_form(request, announcement, _form_values(announcement))


@platform_required
@require_POST
def announcement_update(request, announcement_id):
    announcement = get_object_or_404(Announcement, pk=announcement_id)
    values = _submitted_values(request)
    intent = (request.POST.get("intent") or "save").strip()
    if intent not in {"draft", "publish", "schedule", "save"}:
        intent = "save"
    error = _apply(request, announcement, values, intent)
    if error:
        values.setdefault("starts_at", _parse_dt_safe(values["starts_at_raw"]))
        values.setdefault("ends_at", _parse_dt_safe(values["ends_at_raw"]))
        messages.error(request, error)
        return _render_form(request, announcement, values)
    _audit(request, "edit", announcement, detail=f"intent={intent}")
    messages.success(request, _saved_message(announcement, intent))
    return redirect("platform:announcements")


@platform_required
@require_POST
def announcement_action(request, announcement_id):
    announcement = get_object_or_404(Announcement, pk=announcement_id)
    action = (request.POST.get("action") or "").strip()
    now = timezone.now()
    if action == "publish":
        announcement.status = "published"
        if announcement.starts_at is None or announcement.starts_at > now:
            announcement.starts_at = now
        if announcement.published_at is None:
            announcement.published_at = now
        announcement.save(update_fields=["status", "starts_at", "published_at", "updated_at"])
        announcement_services.queue_deliveries(announcement)
        announcement_services.dispatch_deliveries()
        _audit(request, "publish", announcement)
        messages.success(request, "Announcement published.")
    elif action == "schedule":
        if announcement.starts_at is None:
            messages.error(request, "Set a start date and time in Edit before scheduling.")
            return redirect("platform:announcements")
        announcement.status = "scheduled"
        announcement.save(update_fields=["status", "updated_at"])
        _audit(request, "schedule", announcement)
        messages.success(
            request,
            f"Announcement scheduled for {format_display(announcement.starts_at, '%d %b %H:%M')}. It sends when that time arrives.",
        )
    elif action == "archive":
        announcement.status = "archived"
        announcement.save(update_fields=["status", "updated_at"])
        _audit(request, "archive", announcement)
        messages.success(request, "Announcement archived.")
    elif action == "duplicate":
        copy = Announcement.objects.create(
            title=f"{announcement.title} (copy)"[:160],
            body=announcement.body,
            type=announcement.type,
            severity=announcement.severity,
            audience_type=announcement.audience_type,
            audience_plans=list(announcement.audience_plans or []),
            owners_only=announcement.owners_only,
            starts_at=announcement.starts_at,
            ends_at=announcement.ends_at,
            pinned=announcement.pinned,
            dismissible=announcement.dismissible,
            channel_in_app=announcement.channel_in_app,
            channel_email=announcement.channel_email,
            channel_sms=announcement.channel_sms,
            created_by=request.user,
        )
        copy.audience_isps.set(announcement.audience_isps.all())
        _audit(request, "duplicate", announcement, detail=f"copy_id={copy.pk}")
        messages.success(request, "Announcement duplicated as a draft.")
    else:
        messages.error(request, "Unknown action.")
    return redirect("platform:announcements")
