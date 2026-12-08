# Generated manually: per-ISP email address for outage and payment notices.

from django.db import migrations, models


class Migration(migrations.Migration):

    dependencies = [
        ("tenants", "0010_cleanup_legacy_plans"),
    ]

    operations = [
        migrations.AddField(
            model_name="isp",
            name="alert_email",
            field=models.EmailField(
                blank=True,
                help_text=(
                    "Where router outage and payment notices go. Leave blank to use the "
                    "owner logins' email addresses. Set it to an address off your own "
                    "network so an outage does not silence the alert."
                ),
            ),
        ),
    ]
