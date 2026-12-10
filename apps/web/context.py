import logging

from django.conf import settings
from django.utils import timezone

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

            help_unread_count = sum(
                ticket.tenant_unread
                for ticket in Ticket.objects.filter(isp=membership.isp)
                .exclude(status="closed")
                .only("id", "last_viewed_by_tenant_at")[:40]
            )
        except Exception:  # noqa: BLE001 - a badge must not break every page
            log.warning("help badge count failed", exc_info=True)
            help_unread_count = 0
    announcement_banner = None
    announcement_can_dismiss = False
    announcement_unread_count = 0
    announcement_recent = []
    if membership is not None and getattr(user, "is_authenticated", False):
        try:
            from apps.helpdesk import announcement_services

            role = getattr(membership, "role", "")
            isp = membership.isp
            announcement_banner, announcement_can_dismiss = announcement_services.banner_for(user, isp, role)
            announcement_unread_count = announcement_services.unread_count(user, isp, role)
            active = announcement_services.active_announcements(isp, role)
            reads = announcement_services.read_map(user, active)
            announcement_recent = [
                {"announcement": item, "read": bool(reads.get(item.pk) and reads[item.pk].read_at)}
                for item in active
                if not (reads.get(item.pk) and reads[item.pk].dismissed_at)
            ][:5]
        except Exception:  # noqa: BLE001 - a banner must not break every page
            log.warning("announcement banner failed", exc_info=True)
    platform_unread_count = 0
    platform_role = ""
    if membership is None and getattr(user, "is_authenticated", False):
        try:
            from apps.web.platform_views import platform_role as _role

            platform_role = _role(user)
            if platform_role:
                from apps.helpdesk.models import Ticket

                platform_unread_count = sum(
                    ticket.platform_unread
                    for ticket in Ticket.objects.filter(status__in=["open", "pending"])
                    .only("id", "last_viewed_by_platform_at")[:200]
                )
        except Exception:  # noqa: BLE001 - a badge must not break every page
            log.warning("platform badge count failed", exc_info=True)
            platform_unread_count = 0
            platform_role = ""
    support_view = getattr(request, "support_view", None)
    return {
        "brand_name": "Pingota",
        "brand_tagline": "Hotspot billing and network control",
        "current_isp": isp,
        "brand_color": (isp.brand_color if isp else "#1F6FEB"),
        "year": timezone.now().year,
        "currency": (isp.currency if isp else settings.PAYMENT_DEFAULT_CURRENCY),
        "help_unread_count": help_unread_count,
        "announcement_banner": announcement_banner,
        "announcement_can_dismiss": announcement_can_dismiss,
        "announcement_unread_count": announcement_unread_count,
        "announcement_recent": announcement_recent,
        "support_view": support_view,
        "support_view_can_see_phones": bool(support_view and support_view.get("can_see_phones")),
        "platform_unread_count": platform_unread_count,
        "platform_role": platform_role,
    }
