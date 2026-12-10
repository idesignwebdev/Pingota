import logging

from django.conf import settings
from django.utils import timezone

from core.times import today_local

log = logging.getLogger(__name__)


def branding(request):
    """Values every template can rely on without a view passing them."""
    isp = getattr(request, "isp", None)
    help_unread_count = 0
    user = getattr(request, "user", None)
    membership = getattr(request, "membership", None) or getattr(user, "membership", None)
    if membership is not None and getattr(user, "is_authenticated", False):
        try:
            from apps.helpdesk.models import Ticket
            from apps.helpdesk.services import unread_counts

            help_unread_count = sum(
                unread_counts(
                    Ticket.objects.filter(isp=membership.isp)
                    .exclude(status="closed")
                    .only("id", "last_viewed_by_tenant_at")[:40],
                    "tenant",
                ).values()
            )
        except Exception:  # noqa: BLE001 - a badge must not break every page
            log.warning("help badge count failed", exc_info=True)
            help_unread_count = 0
    announcement_toasts = []
    support_view = getattr(request, "support_view", None)
    if membership is not None and getattr(user, "is_authenticated", False) and not support_view:
        try:
            from apps.helpdesk import announcement_services

            role = getattr(membership, "role", "")
            isp = membership.isp
            announcement_toasts = announcement_services.toasts_for(user, isp, role)
        except Exception:  # noqa: BLE001 - a toast must not break every page
            log.warning("announcement toasts failed", exc_info=True)
    platform_unread_count = 0
    platform_role = ""
    if membership is None and getattr(user, "is_authenticated", False):
        try:
            from apps.web.platform_views import platform_role as _role

            platform_role = _role(user)
            if platform_role:
                from apps.helpdesk.models import Ticket
                from apps.helpdesk.services import unread_counts

                platform_unread_count = sum(
                    unread_counts(
                        Ticket.objects.filter(status__in=["open", "pending"])
                        .only("id", "last_viewed_by_platform_at")[:200],
                        "platform",
                    ).values()
                )
        except Exception:  # noqa: BLE001 - a badge must not break every page
            log.warning("platform badge count failed", exc_info=True)
            platform_unread_count = 0
            platform_role = ""
    return {
        "brand_name": "Pingota",
        "brand_tagline": "Hotspot billing and network control",
        "current_isp": isp,
        "brand_color": (isp.brand_color if isp else "#1F6FEB"),
        "year": today_local().year,
        "currency": (isp.currency if isp else settings.PAYMENT_DEFAULT_CURRENCY),
        "help_unread_count": help_unread_count,
        "announcement_toasts": announcement_toasts,
        "support_view": support_view,
        "support_view_can_see_phones": bool(support_view and support_view.get("can_see_phones")),
        "platform_unread_count": platform_unread_count,
        "platform_role": platform_role,
    }
