"""Scheduler gating, bootstrap idempotency and mail logging."""
from __future__ import annotations

import os
from io import StringIO
from unittest import mock

from django.contrib.auth import get_user_model
from django.core import mail
from django.core.management import call_command
from django.test import SimpleTestCase, TestCase, override_settings

from apps.tenants.models import Isp
from core import scheduler
from core.times import (
    daraja_timestamp,
    format_display,
    iso_display,
    iso_utc,
    parse_display_datetime,
    start_of_day,
    to_display,
)


class DisplayTimeTests(SimpleTestCase):
    def test_utc_instant_renders_as_nairobi_wall_time(self):
        from datetime import datetime, timezone as dt_timezone

        instant = datetime(2026, 12, 10, 14, 6, tzinfo=dt_timezone.utc)
        local = to_display(instant)
        self.assertEqual((local.hour, local.minute), (17, 6))
        self.assertEqual(format_display(instant), "10 Dec 2026, 17:06 EAT")
        self.assertEqual(iso_display(instant), "2026-12-10T17:06:00+03:00")
        self.assertEqual(iso_utc(instant), "2026-12-10T14:06:00+00:00")

    def test_display_conversion_can_cross_midnight(self):
        from datetime import datetime, timezone as dt_timezone

        local = to_display(datetime(2026, 12, 10, 22, 30, tzinfo=dt_timezone.utc))
        self.assertEqual((local.day, local.hour, local.minute), (11, 1, 30))

    @override_settings(TIME_ZONE="Africa/Nairobi")
    def test_start_of_day_is_nairobi_midnight(self):
        from datetime import date, datetime, timezone as dt_timezone

        start = start_of_day(date(2026, 12, 10))
        self.assertEqual(start, datetime(2026, 12, 9, 21, 0, tzinfo=dt_timezone.utc))

    @override_settings(TIME_ZONE="Africa/Nairobi")
    def test_naive_user_input_is_display_wall_time(self):
        parsed = parse_display_datetime("2026-12-10 17:06")
        self.assertEqual(parsed.utcoffset().total_seconds(), 3 * 3600)

    @override_settings(TIME_ZONE="Africa/Nairobi")
    def test_daraja_timestamp_uses_kenyan_time(self):
        from datetime import datetime
        from zoneinfo import ZoneInfo

        fixed = datetime(2026, 12, 10, 17, 6, 5, tzinfo=ZoneInfo("Africa/Nairobi"))
        with mock.patch("core.times.local_now", return_value=fixed):
            self.assertEqual(daraja_timestamp(), "20261210170605")


@override_settings(SCHEDULER_ENABLED=True)
class SchedulerGateTests(SimpleTestCase):
    def test_management_commands_do_not_start_the_sweeper(self):
        with mock.patch.dict(os.environ, {"RUN_SCHEDULER": "true"}, clear=False):
            os.environ.pop("PINGOTA_WEB_PROCESS", None)
            self.assertFalse(scheduler.should_start())

    def test_wsgi_process_starts_the_sweeper(self):
        with mock.patch.dict(
            os.environ,
            {"PINGOTA_WEB_PROCESS": "1", "RUN_SCHEDULER": "true"},
            clear=False,
        ):
            self.assertTrue(scheduler.should_start())

    def test_run_scheduler_false_pins_it_off(self):
        with mock.patch.dict(
            os.environ,
            {"PINGOTA_WEB_PROCESS": "1", "RUN_SCHEDULER": "false"},
            clear=False,
        ):
            self.assertFalse(scheduler.should_start())

    @override_settings(SCHEDULER_ENABLED=False)
    def test_setting_disables_it_everywhere(self):
        with mock.patch.dict(os.environ, {"PINGOTA_WEB_PROCESS": "1"}, clear=False):
            self.assertFalse(scheduler.should_start())


class BootstrapCommandTests(TestCase):
    def run_bootstrap(self, *args):
        return call_command("bootstrap", *args, stdout=StringIO())

    def test_password_is_only_set_when_the_account_is_created(self):
        env = {
            "ADMIN_USERNAME": "owner@example.com",
            "ADMIN_PASSWORD": "first-password-123",
        }
        with mock.patch.dict(os.environ, env, clear=False):
            self.run_bootstrap()

        user = get_user_model().objects.get(username="owner@example.com")
        user.set_password("changed-by-owner-456")
        user.save(update_fields=["password"])

        with mock.patch.dict(
            os.environ, {**env, "ADMIN_PASSWORD": "env-password-789"}, clear=False
        ):
            self.run_bootstrap()

        user.refresh_from_db()
        self.assertTrue(user.check_password("changed-by-owner-456"))
        self.assertFalse(user.check_password("env-password-789"))

    def test_reset_password_flag_is_the_deliberate_override(self):
        env = {
            "ADMIN_USERNAME": "owner@example.com",
            "ADMIN_PASSWORD": "first-password-123",
        }
        with mock.patch.dict(os.environ, env, clear=False):
            self.run_bootstrap()
            self.run_bootstrap("--reset-password")

        user = get_user_model().objects.get(username="owner@example.com")
        self.assertTrue(user.check_password("first-password-123"))

    def test_bootstrap_confirms_the_platform_login(self):
        from apps.accounts.models import EmailConfirmed

        with mock.patch.dict(
            os.environ,
            {
                "ADMIN_USERNAME": "owner@example.com",
                "ADMIN_PASSWORD": "first-password-123",
            },
            clear=False,
        ):
            self.run_bootstrap()

        user = get_user_model().objects.get(username="owner@example.com")
        self.assertTrue(EmailConfirmed.objects.filter(user=user).exists())


class ConfirmOperatorsCommandTests(TestCase):
    def setUp(self):
        from apps.accounts.models import Membership

        self.isp = Isp.objects.create(name="Kondele Fibre", slug="kondele")
        self.operator = get_user_model().objects.create_user(
            username="ops@example.com",
            email="ops@example.com",
            password="operator-pass-123",
        )
        Membership.objects.create(user=self.operator, isp=self.isp, role="owner")

    def test_dry_run_lists_without_writing(self):
        from apps.accounts.models import EmailConfirmed

        out = StringIO()

        call_command("confirm_operators", stdout=out)

        self.assertIn("Would confirm ops@example.com", out.getvalue())
        self.assertFalse(EmailConfirmed.objects.filter(user=self.operator).exists())

    def test_apply_confirms_operators_and_is_idempotent(self):
        from apps.accounts import verification
        from apps.accounts.models import EmailConfirmed

        staff = get_user_model().objects.create_user(
            username="owner@example.com", is_staff=True
        )

        call_command("confirm_operators", "--apply", stdout=StringIO())
        call_command("confirm_operators", "--apply", stdout=StringIO())

        self.assertTrue(EmailConfirmed.objects.filter(user=self.operator).exists())
        self.assertEqual(
            EmailConfirmed.objects.filter(user=self.operator).count(), 1
        )
        self.assertFalse(EmailConfirmed.objects.filter(user=staff).exists())
        self.assertTrue(verification.is_verified(self.operator))


@override_settings(
    EMAIL_BACKEND="django.core.mail.backends.locmem.EmailBackend",
    EMAIL_HOST="smtp.example.test",
)
class MailLoggingTests(SimpleTestCase):
    def test_successful_delivery_is_logged(self):
        with self.assertLogs("core.mailer", level="INFO") as logs:
            from core import mailer

            mailer._send("Subject", "Body", None, ["owner@example.com"])

        self.assertIn("email sent", "\n".join(logs.output))
        self.assertEqual(len(mail.outbox), 1)
