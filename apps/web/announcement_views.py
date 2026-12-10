"""ISP panel announcements: banner targets, history, read/dismiss, opt-out."""
from __future__ import annotations

import logging
from urllib.parse import urlparse

from django.contrib import messages
from django.shortcuts import get_object_or_404, redirect, render
from django.utils import timezone
from django.views.decorators.http import require_GET, require_POST

from apps.helpdesk import announcement_services
from apps.helpdesk.models import Announcement
from apps.web.admin_views import current_isp, owner_required, panel_required

log = logging.getLogger(__name__)


def _window_label(announcement, now=None) -> str:
    current = now or timezone.now()
    parts = []
    if announcement.starts_at:
        local = timezone.localtime(announcement.starts_at)
        if announcement.starts_at > current:
            delta = announcement.starts_at - current
            hours, remainder = divmod(int(delta.total_seconds()), 3600)
            minutes = remainder // 60
            when = f"in {hours} h {minutes} min" if hours else f"in {minutes} min"
            parts.append(f"Starts {local:%d %b %Y %H:%M} ({when})")
        else:
            parts.append(f"From {local:%d %b %Y %H:%M}")
    if announcement.ends_at:
        local = timezone.localtime(announcement.ends_at)
        parts.append(f"until {local:%d %b %Y %H:%M}")
    return (" · ".join(parts) + " Africa/Nairobi") if parts else ""


def _safe_back(request, fallback):
    referer = request.META.get("HTTP_REFERER") or ""
    path = urlparse(referer).path
    return path if path.startswith("/admin/") else fallback


def _targeted(request, announcement_id):
    isp = current_isp(request)
    role = request.membership.role
    announcement = get_object_or_404(Announcement, pk=announcement_id)
    visible = {item.pk for item in announcement_services.visible_announcements(isp, role)}
    if announcement.pk not in visible:
        from django.http import Http404

        raise Http404()
    return isp, announcement


@panel_required
@require_GET
def announcements_home(request):
    isp = current_isp(request)
    role = request.membership.role
    announcements = announcement_services.visible_announcements(isp, role)
    # Opening this page marks what is on it as read for this user.
    for announcement in announcements:
        if announcement.effective_status() in {"published", "scheduled"}:
            announcement_services.mark_read(announcement, request.user, isp)
    reads = announcement_services.read_map(request.user, announcements)
    rows = []
    for announcement in announcements:
        row = reads.get(announcement.pk)
        rows.append(
            {
                "announcement": announcement,
                "read": bool(row and row.read_at),
                "dismissed": bool(row and row.dismissed_at),
                "can_dismiss": bool(announcement.dismissible),
                "window": _window_label(announcement),
                "display_status": announcement.effective_status(),
            }
        )
    return render(
        request,
        "admin/announcements.html",
        {
            "active_nav": "announcements",
            "isp": isp,
            "rows": rows,
            "email_optout": bool(getattr(isp, "announcement_email_optout", False)),
            "is_owner": role == "owner",
        },
    )


@panel_required
@require_POST
def announcement_read(request, announcement_id):
    isp, announcement = _targeted(request, announcement_id)
    announcement_services.mark_read(announcement, request.user, isp)
    return redirect(f"/admin/announcements/#announcement-{announcement.pk}")


@panel_required
@require_POST
def announcement_dismiss(request, announcement_id):
    isp, announcement = _targeted(request, announcement_id)
    result = announcement_services.mark_dismissed(announcement, request.user, isp)
    if result is None:
        messages.error(request, "This announcement stays here until it ends.")
    return redirect(_safe_back(request, "/admin/announcements/"))


@owner_required
@require_POST
def announcement_optout(request):
    isp = current_isp(request)
    isp.announcement_email_optout = request.POST.get("email_optout") == "on"
    isp.save(update_fields=["announcement_email_optout"])
    messages.success(request, "Announcement email setting saved.")
    return redirect("panel:announcements")
