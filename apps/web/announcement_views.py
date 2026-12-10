"""ISP panel announcements: dismissible toasts, read/dismiss, email opt-out.

There is no announcements page any more: active announcements reach the
panel as dismissible toasts (see partials/messages.html). The email
opt-out toggle lives on the Settings page; these endpoints stay so the
toast close button can dismiss server-side."""
from __future__ import annotations

import logging
from urllib.parse import urlparse

from django.contrib import messages
from django.http import JsonResponse
from django.shortcuts import get_object_or_404, redirect
from django.views.decorators.http import require_POST

from apps.helpdesk import announcement_services
from apps.helpdesk.models import Announcement
from apps.web.admin_views import current_isp, owner_required, panel_required

log = logging.getLogger(__name__)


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


def _is_ajax(request) -> bool:
    return (
        request.headers.get("X-Requested-With") == "XMLHttpRequest"
        or "application/json" in request.headers.get("Accept", "")
    )


@panel_required
@require_POST
def announcement_read(request, announcement_id):
    isp, announcement = _targeted(request, announcement_id)
    announcement_services.mark_read(announcement, request.user, isp)
    if _is_ajax(request):
        return JsonResponse({"ok": True})
    return redirect(_safe_back(request, "/admin/"))


@panel_required
@require_POST
def announcement_dismiss(request, announcement_id):
    isp, announcement = _targeted(request, announcement_id)
    result = announcement_services.mark_dismissed(announcement, request.user, isp)
    if result is None:
        if _is_ajax(request):
            return JsonResponse(
                {"ok": False, "error": "This announcement stays here until it ends."}, status=400
            )
        messages.error(request, "This announcement stays here until it ends.")
    elif _is_ajax(request):
        return JsonResponse({"ok": True})
    return redirect(_safe_back(request, "/admin/"))


@owner_required
@require_POST
def announcement_optout(request):
    isp = current_isp(request)
    isp.announcement_email_optout = request.POST.get("email_optout") == "on"
    isp.save(update_fields=["announcement_email_optout"])
    messages.success(request, "Announcement email setting saved.")
    return redirect("panel:settings")
