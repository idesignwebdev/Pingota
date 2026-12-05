from decimal import Decimal
from django.db import migrations


LEGACY_CODES = ("starter", "growth", "scale")


def cleanup_legacy_plans(apps, schema_editor):
    SubscriptionPlan = apps.get_model("tenants", "SubscriptionPlan")
    Isp = apps.get_model("tenants", "Isp")
    PlanPayment = apps.get_model("billing", "PlanPayment")

    standard, _ = SubscriptionPlan.objects.get_or_create(
        code="standard",
        defaults={
            "name": "Standard",
            "monthly_price": Decimal("200.00"),
            "interval": "monthly",
            "max_routers": 0,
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
    legacy_ids = list(
        SubscriptionPlan.objects.filter(code__in=LEGACY_CODES).values_list("pk", flat=True)
    )
    if legacy_ids:
        PlanPayment.objects.filter(plan_id__in=legacy_ids).update(plan=standard)
        Isp.objects.filter(plan__in=LEGACY_CODES).update(plan="standard")
        SubscriptionPlan.objects.filter(pk__in=legacy_ids).delete()


class Migration(migrations.Migration):

    dependencies = [
        ("tenants", "0009_alter_isp_plan"),
        ("billing", "0003_payment_callback_token_payment_checkout_request_id_and_more"),
    ]

    operations = [
        migrations.RunPython(cleanup_legacy_plans, migrations.RunPython.noop),
    ]
