from django.db import migrations

DEFAULTS = [
    (
        "Ask for the error text",
        "Please open Network, select the router, and copy the last error message from the event log. "
        "That tells us whether the router is unreachable or rejecting the login.",
    ),
    (
        "M-Pesa payment not showing",
        "Ask the guest to confirm the M-Pesa receipt code, then check Revenue for that code. "
        "If the callback has not arrived, wait two minutes and check again before re-activating.",
    ),
    (
        "SMS is locked",
        "The SMS add-on is disabled for this network. The owner can open Settings > SMS and enable it, "
        "or top up the wallet if the balance is below the message cost.",
    ),
]


def seed(apps, schema_editor):
    CannedReply = apps.get_model("helpdesk", "CannedReply")
    for title, body in DEFAULTS:
        CannedReply.objects.get_or_create(title=title, defaults={"body": body})


def unseed(apps, schema_editor):
    CannedReply = apps.get_model("helpdesk", "CannedReply")
    CannedReply.objects.filter(title__in=[title for title, _ in DEFAULTS]).delete()


class Migration(migrations.Migration):
    dependencies = [("helpdesk", "0001_initial")]
    operations = [migrations.RunPython(seed, unseed)]
