from django.db import migrations, models


class Migration(migrations.Migration):

    dependencies = [
        ('tenants', '0018_notification_budget_email_provider'),
    ]

    operations = [
        migrations.AddField(
            model_name='isp',
            name='announcement_email_optout',
            field=models.BooleanField(default=False, help_text='When on, non-critical platform announcement emails are skipped for this network.'),
        ),
    ]
