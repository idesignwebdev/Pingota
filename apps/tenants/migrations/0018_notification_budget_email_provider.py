import uuid

from django.db import migrations, models
import django.db.models.deletion


class Migration(migrations.Migration):

    dependencies = [
        ('tenants', '0017_router_hotspot_ok'),
    ]

    operations = [
        migrations.CreateModel(
            name='NotificationPolicy',
            fields=[
                ('id', models.UUIDField(default=uuid.uuid4, editable=False, primary_key=True, serialize=False)),
                ('daily_limit', models.PositiveIntegerField(blank=True, null=True)),
                ('own_provider_daily_limit', models.PositiveIntegerField(blank=True, null=True)),
                ('recipient_daily_limit', models.PositiveIntegerField(blank=True, null=True)),
                ('created_at', models.DateTimeField(auto_now_add=True)),
                ('updated_at', models.DateTimeField(auto_now=True)),
                ('isp', models.OneToOneField(on_delete=django.db.models.deletion.CASCADE, related_name='notification_policy', to='tenants.isp')),
            ],
        ),
        migrations.CreateModel(
            name='NotificationLog',
            fields=[
                ('id', models.UUIDField(default=uuid.uuid4, editable=False, primary_key=True, serialize=False)),
                ('channel', models.CharField(choices=[('email', 'Email'), ('sms', 'SMS')], db_index=True, default='email', max_length=12)),
                ('classification', models.CharField(choices=[('critical', 'Critical'), ('normal', 'Normal'), ('bulk', 'Bulk')], db_index=True, default='normal', max_length=16)),
                ('recipient_hash', models.CharField(db_index=True, max_length=64)),
                ('status', models.CharField(choices=[('sent', 'Sent'), ('blocked', 'Blocked'), ('failed', 'Failed'), ('warning', 'Warning')], db_index=True, default='sent', max_length=12)),
                ('scope', models.CharField(blank=True, db_index=True, max_length=40)),
                ('reason', models.CharField(blank=True, max_length=200)),
                ('provider', models.CharField(blank=True, max_length=40)),
                ('created_at', models.DateTimeField(auto_now_add=True, db_index=True)),
                ('isp', models.ForeignKey(blank=True, null=True, on_delete=django.db.models.deletion.SET_NULL, related_name='notification_logs', to='tenants.isp')),
            ],
            options={
                'ordering': ['-created_at'],
            },
        ),
        migrations.CreateModel(
            name='EmailProviderConfig',
            fields=[
                ('id', models.UUIDField(default=uuid.uuid4, editable=False, primary_key=True, serialize=False)),
                ('provider', models.CharField(choices=[('smtp', 'SMTP'), ('brevo', 'Brevo')], default='smtp', max_length=16)),
                ('enabled', models.BooleanField(default=False)),
                ('healthy', models.BooleanField(default=True)),
                ('fallback_to_platform', models.BooleanField(default=False, help_text='When on, mail falls back to the platform provider if this provider fails.')),
                ('smtp_host', models.CharField(blank=True, max_length=255)),
                ('smtp_port', models.IntegerField(default=587)),
                ('tls_mode', models.CharField(choices=[('starttls', 'STARTTLS'), ('ssl', 'SSL/TLS'), ('none', 'No encryption')], default='starttls', max_length=16)),
                ('username', models.CharField(blank=True, max_length=255)),
                ('password', models.CharField(blank=True, max_length=1024)),
                ('api_key', models.CharField(blank=True, max_length=1024)),
                ('from_email', models.EmailField(blank=True, max_length=254)),
                ('daily_limit', models.PositiveIntegerField(blank=True, help_text='Daily cap for mail through this provider. Blank uses the settings default.', null=True)),
                ('last_tested_at', models.DateTimeField(blank=True, null=True)),
                ('last_test_ok', models.BooleanField(default=False)),
                ('last_success_at', models.DateTimeField(blank=True, null=True)),
                ('last_error', models.CharField(blank=True, max_length=300)),
                ('last_error_at', models.DateTimeField(blank=True, null=True)),
                ('unhealthy_alerted_at', models.DateTimeField(blank=True, null=True)),
                ('ownership_token_hash', models.CharField(blank=True, max_length=64)),
                ('ownership_token_expires_at', models.DateTimeField(blank=True, null=True)),
                ('ownership_confirmed_at', models.DateTimeField(blank=True, null=True)),
                ('created_at', models.DateTimeField(auto_now_add=True)),
                ('updated_at', models.DateTimeField(auto_now=True)),
                ('isp', models.OneToOneField(on_delete=django.db.models.deletion.CASCADE, related_name='email_provider', to='tenants.isp')),
            ],
        ),
    ]
