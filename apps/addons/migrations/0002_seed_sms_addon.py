from decimal import Decimal

from django.conf import settings
from django.db import migrations


def seed_sms(apps, schema_editor):
    Addon = apps.get_model("addons", "Addon")
    price = Decimal(str(getattr(settings, "SMS_DEFAULT_PRICE", "1.00")))
    Addon.objects.get_or_create(
        code="sms",
        defaults={"name": "SMS notifications", "price": price, "active": True},
    )


def unseed_sms(apps, schema_editor):
    Addon = apps.get_model("addons", "Addon")
    Addon.objects.filter(code="sms").delete()


class Migration(migrations.Migration):
    dependencies = [("addons", "0001_initial")]
    operations = [migrations.RunPython(seed_sms, unseed_sms)]
