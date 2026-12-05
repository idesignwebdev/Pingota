"""Canonical hosting plans and earnings-based billing calculation.

Standard pricing:
- Minimum monthly fee: KES 200
- Hotspot: 2% of settled hotspot revenue
- PPPoE: KES 20 per active PPPoE subscriber per month
"""
from datetime import timedelta
from decimal import Decimal, ROUND_HALF_UP

from django.db.models import Sum
from django.utils import timezone

from apps.tenants.models import SubscriptionPlan

STANDARD_MINIMUM_KES = Decimal("200.00")
HOTSPOT_REVENUE_RATE = Decimal("0.02")
PPPOE_USER_FEE_KES = Decimal("20.00")

PLAN_SPECS = (
    {
        "code": "standard",
        "name": "Standard",
        "monthly_price": STANDARD_MINIMUM_KES,
        "interval": "monthly",
        "max_routers": 0,  # 0 = unlimited routers under earnings-based pricing
        "max_active_users": 0,
        "features": [
            "KES 200 monthly minimum",
            "2% of settled hotspot revenue",
            "KES 20 per active PPPoE user / month",
            "Unlimited routers, packages and vouchers",
            "Paystack and M-Pesa (own till or platform)",
        ],
    },
)


def calculate_isp_bill(isp, *, days: int = 30) -> dict:
    """Compute metered earnings-based platform fee for an ISP over the last ``days``."""
    from apps.network.models import AccessGrant

    now = timezone.now()
    since = now - timedelta(days=days)
    paid_hotspot = (
        isp.payments.filter(status="paid", paid_at__gte=since, package__service_type="hotspot")
        .aggregate(total=Sum("amount"))["total"]
        or Decimal("0.00")
    )
    paid_pppoe = (
        isp.payments.filter(status="paid", paid_at__gte=since, package__service_type="pppoe")
        .aggregate(total=Sum("amount"))["total"]
        or Decimal("0.00")
    )
    active_pppoe_users = (
        AccessGrant.objects.filter(
            isp=isp,
            service_type="pppoe",
            state="active",
            expires_at__gt=now,
        )
        .values("customer_id")
        .distinct()
        .count()
    )
    hotspot_fee = (paid_hotspot * HOTSPOT_REVENUE_RATE).quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)
    pppoe_fee = (Decimal(active_pppoe_users) * PPPOE_USER_FEE_KES).quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)
    metered_total = hotspot_fee + pppoe_fee
    total_due = max(STANDARD_MINIMUM_KES, metered_total)
    return {
        "hotspot_revenue": paid_hotspot,
        "pppoe_revenue": paid_pppoe,
        "hotspot_fee": hotspot_fee,
        "active_pppoe_users": active_pppoe_users,
        "pppoe_fee": pppoe_fee,
        "metered_total": metered_total,
        "minimum_fee": STANDARD_MINIMUM_KES,
        "total_due": total_due,
    }


LEGACY_PLAN_CODES = ("starter", "growth", "scale")


def ensure_subscription_plans() -> list[SubscriptionPlan]:
    """Ensure the canonical ``standard`` plan exists and remove legacy fixed tiers."""
    from apps.billing.models import PlanPayment
    from apps.tenants.models import Isp

    created = []
    for spec in PLAN_SPECS:
        defaults = {key: value for key, value in spec.items() if key != "code"}
        plan, was_created = SubscriptionPlan.objects.get_or_create(code=spec["code"], defaults=defaults)
        if was_created:
            created.append(plan)

    standard = SubscriptionPlan.objects.filter(code="standard").first()
    if standard:
        legacy_ids = list(
            SubscriptionPlan.objects.filter(code__in=LEGACY_PLAN_CODES).values_list("pk", flat=True)
        )
        if legacy_ids:
            PlanPayment.objects.filter(plan_id__in=legacy_ids).update(plan=standard)
            Isp.objects.filter(plan__in=LEGACY_PLAN_CODES).update(plan="standard")
            SubscriptionPlan.objects.filter(pk__in=legacy_ids).delete()
    return created
