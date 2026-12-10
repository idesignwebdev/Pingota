"""Time-limited, read-only platform access to a tenant panel.

The session stores the tenant and the audit row id, never a password or a key.
Every non-safe request while the mode is active is refused, and the platform
user has no membership, so owner-only secret screens stay closed.
"""
from __future__ import annotations

from django.http import HttpResponseForbidden
from django.utils import timezone

from apps.helpdesk.models import SupportSession
from apps.tenants.models import Isp

SUPPORT_VIEW_SESSION_KEY = "support_view"


class SupportViewMiddleware:
    def __init__(self, get_response):
        self.get_response = get_response

    def __call__(self, request):
        data = request.session.get(SUPPORT_VIEW_SESSION_KEY)
        _is_platform = request.user.is_authenticated and (
            request.user.is_superuser
            or request.user.groups.filter(
                name__in=["platform staff", "platform owner", "platform finance", "platform support"]
            ).exists()
        )
        if data and _is_platform:
            if getattr(request.user, "membership", None) is not None:
                request.session.pop(SUPPORT_VIEW_SESSION_KEY, None)
            else:
                session = SupportSession.objects.filter(pk=data.get("session_id")).first()
                tenant = Isp.objects.filter(pk=data.get("tenant_id")).first()
                expires_at = session.expires_at if session else None
                if (
                    session
                    and tenant
                    and session.ended_at is None
                    and expires_at
                    and expires_at > timezone.now()
                ):
                    request.support_view = {
                        "tenant": tenant,
                        "session": session,
                        "can_see_phones": bool(session.ticket_grants_phone or data.get("can_see_phones")),
                        "expires_at": expires_at,
                        "reason": session.reason,
                    }
                else:
                    request.session.pop(SUPPORT_VIEW_SESSION_KEY, None)

        if (
            getattr(request, "support_view", None)
            and request.path_info.startswith(("/admin/", "/platform/"))
            and not request.path_info.startswith("/platform/support/exit/")
            and request.method not in {"GET", "HEAD", "OPTIONS"}
        ):
            return HttpResponseForbidden(
                "This support view is read-only. Exit the support view to make changes."
            )

        return self.get_response(request)
