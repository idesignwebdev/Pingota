import uuid

import django.db.models.deletion
from django.conf import settings
from django.db import migrations, models


class Migration(migrations.Migration):

    dependencies = [
        ('helpdesk', '0004_ticket_priority'),
        ('tenants', '0019_isp_announcement_email_optout'),
        migrations.swappable_dependency(settings.AUTH_USER_MODEL),
    ]

    operations = [
        migrations.CreateModel(
            name='Announcement',
            fields=[
                ('id', models.UUIDField(default=uuid.uuid4, editable=False, primary_key=True, serialize=False)),
                ('title', models.CharField(max_length=160)),
                ('body', models.TextField(help_text='Plain text only. Line breaks are kept; HTML is never rendered.', max_length=5000)),
                ('type', models.CharField(choices=[('info', 'Information'), ('maintenance', 'Maintenance'), ('incident', 'Incident'), ('feature', 'New feature'), ('billing', 'Billing')], db_index=True, default='info', max_length=16)),
                ('severity', models.CharField(choices=[('normal', 'Normal'), ('important', 'Important'), ('critical', 'Critical')], db_index=True, default='normal', max_length=16)),
                ('audience_type', models.CharField(choices=[('all', 'All ISPs'), ('selected', 'Selected ISPs'), ('plan', 'By plan')], db_index=True, default='all', max_length=16)),
                ('audience_plans', models.JSONField(blank=True, default=list, help_text='Plan codes when audience is by plan.')),
                ('owners_only', models.BooleanField(default=False, help_text='When on, only ISP owners see this announcement.')),
                ('starts_at', models.DateTimeField(blank=True, db_index=True, null=True)),
                ('ends_at', models.DateTimeField(blank=True, null=True)),
                ('pinned', models.BooleanField(default=False)),
                ('dismissible', models.BooleanField(default=True)),
                ('status', models.CharField(choices=[('draft', 'Draft'), ('scheduled', 'Scheduled'), ('published', 'Published'), ('archived', 'Archived')], db_index=True, default='draft', max_length=16)),
                ('channel_in_app', models.BooleanField(default=True)),
                ('channel_email', models.BooleanField(default=False)),
                ('channel_sms', models.BooleanField(default=False, help_text='SMS is only allowed for critical announcements.')),
                ('created_at', models.DateTimeField(auto_now_add=True, db_index=True)),
                ('updated_at', models.DateTimeField(auto_now=True)),
                ('published_at', models.DateTimeField(blank=True, null=True)),
                ('edited_at', models.DateTimeField(blank=True, null=True)),
                ('deliveries_queued_at', models.DateTimeField(blank=True, null=True)),
                ('created_by', models.ForeignKey(blank=True, null=True, on_delete=django.db.models.deletion.SET_NULL, related_name='announcements', to=settings.AUTH_USER_MODEL)),
                ('audience_isps', models.ManyToManyField(blank=True, related_name='targeted_announcements', to='tenants.isp')),
            ],
            options={
                'ordering': ['-created_at'],
            },
        ),
        migrations.CreateModel(
            name='AnnouncementRead',
            fields=[
                ('id', models.UUIDField(default=uuid.uuid4, editable=False, primary_key=True, serialize=False)),
                ('read_at', models.DateTimeField(blank=True, null=True)),
                ('dismissed_at', models.DateTimeField(blank=True, null=True)),
                ('created_at', models.DateTimeField(auto_now_add=True)),
                ('announcement', models.ForeignKey(on_delete=django.db.models.deletion.CASCADE, related_name='reads', to='helpdesk.announcement')),
                ('isp', models.ForeignKey(on_delete=django.db.models.deletion.CASCADE, related_name='announcement_reads', to='tenants.isp')),
                ('user', models.ForeignKey(on_delete=django.db.models.deletion.CASCADE, related_name='announcement_reads', to=settings.AUTH_USER_MODEL)),
            ],
            options={
                'ordering': ['-created_at'],
                'unique_together': {('announcement', 'user')},
            },
        ),
        migrations.CreateModel(
            name='AnnouncementDelivery',
            fields=[
                ('id', models.UUIDField(default=uuid.uuid4, editable=False, primary_key=True, serialize=False)),
                ('channel', models.CharField(choices=[('email', 'Email'), ('sms', 'SMS')], db_index=True, max_length=12)),
                ('recipient', models.CharField(max_length=254)),
                ('status', models.CharField(choices=[('queued', 'Queued'), ('sent', 'Sent'), ('failed', 'Failed'), ('skipped', 'Skipped')], db_index=True, default='queued', max_length=12)),
                ('error', models.CharField(blank=True, max_length=300)),
                ('attempts', models.IntegerField(default=0)),
                ('created_at', models.DateTimeField(auto_now_add=True, db_index=True)),
                ('updated_at', models.DateTimeField(auto_now=True)),
                ('sent_at', models.DateTimeField(blank=True, null=True)),
                ('announcement', models.ForeignKey(on_delete=django.db.models.deletion.CASCADE, related_name='deliveries', to='helpdesk.announcement')),
                ('isp', models.ForeignKey(blank=True, null=True, on_delete=django.db.models.deletion.SET_NULL, related_name='announcement_deliveries', to='tenants.isp')),
                ('user', models.ForeignKey(blank=True, null=True, on_delete=django.db.models.deletion.SET_NULL, related_name='announcement_deliveries', to=settings.AUTH_USER_MODEL)),
            ],
            options={
                'ordering': ['created_at'],
                'unique_together': {('announcement', 'channel', 'recipient')},
            },
        ),
    ]
