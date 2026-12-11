"""Shared notification budget and per-ISP own email provider."""
from __future__ import annotations

import re
from datetime import datetime
from decimal import Decimal
from unittest import mock
from zoneinfo import ZoneInfo

from django.contrib.auth import get_user_model
from django.core import mail
from django.core.cache import cache
from django.test import TestCase, override_settings
from django.urls import reverse
from django.utils import timezone

from apps.accounts.models import Membership
from apps.tenants.models import (
    AuditLog,
    EmailProviderConfig,
    Isp,
    NotificationLog,
    NotificationPolicy,
)
from core import email_providers, mailer, notifications

EMAIL_ON = dict(
    EMAIL_BACKEND="django.core.mail.backends.locmem.EmailBackend",
    EMAIL_HOST="smtp.example.test",
    DEFAULT_FROM_EMAIL="Pingota <no-reply@pingota.test>",
    OPERATOR_ALERT_EMAIL="owner@pingota.test",
    PUBLIC_BASE_URL="https://pingota.test",
    NOTIFICATION_LIMITS_ENABLED=True,
    NOTIFICATION_ISP_DAILY_LIMIT=2,
    NOTIFICATION_RECIPIENT_DAILY_LIMIT=100,
    NOTIFICATION_GLOBAL_HOURLY_LIMIT=1000,
    NOTIFICATION_OWN_PROVIDER_ISP_DAILY_LIMIT=0,
    NOTIFICATION_BULK_HOLD_PERCENT=80,
)


def make_isp(slug="alpha-fibre", **overrides):
    fields = {"name": slug.replace("-", " ").title(), "slug": slug, "phone": "0712000000"}
    fields.update(overrides)
    return Isp.objects.create(**fields)


def owner_for(isp, email):
    user = get_user_model().objects.create_user(username=email, email=email, password="pw-123456")
    Membership.objects.create(user=user, isp=isp, role="owner")
    return user


class BudgetTestCase(TestCase):
    def setUp(self):
        cache.clear()
        mail.outbox.clear()
        patcher = mock.patch.object(mailer, "_spawn", lambda target, *args: target(*args))
        patcher.start()
        self.addCleanup(patcher.stop)
        self.addCleanup(cache.clear)

    def send(self, isp, address, classification="normal"):
        # ISP-triggered traffic (not platform-forced): charged to the ISP budget.
        return mailer.send_raw("Update", "Body", address, isp=isp, classification=classification)


@override_settings(**EMAIL_ON)
class EmailBudgetTests(BudgetTestCase):
    def test_isp_daily_cap_blocks_normal_and_logs_hash(self):
        isp = make_isp()
        self.assertTrue(self.send(isp, "a@example.com"))
        self.assertTrue(self.send(isp, "b@example.com"))
        self.assertFalse(self.send(isp, "c@example.com"))
        self.assertEqual(len(mail.outbox), 2)

        blocked = NotificationLog.objects.filter(status="blocked", scope="isp_daily").first()
        self.assertIsNotNone(blocked)
        self.assertEqual(blocked.isp, isp)
        self.assertEqual(blocked.recipient_hash, notifications.recipient_hash("c@example.com", "email"))
        self.assertNotIn("c@example.com", blocked.recipient_hash)
        sent = NotificationLog.objects.filter(status="sent", isp=isp)
        self.assertEqual(sent.count(), 2)

    def test_force_platform_mail_is_not_charged_to_isp_daily_cap(self):
        isp = make_isp()
        for index in range(3):
            self.assertTrue(
                mailer.send_raw(
                    "Notice", "Body", f"n{index}@example.com",
                    isp=isp, classification="normal", force_platform=True,
                )
            )
        self.assertEqual(notifications.budget_snapshot(isp)["isp_used"], 0)
        # Sent rows keep the subject so the recent list can label them.
        subjects = list(
            NotificationLog.objects.filter(channel="email", status="sent").values_list("subject", flat=True)
        )
        self.assertEqual(subjects, ["Notice", "Notice", "Notice"])
        # The ISP's own traffic still has its full daily cap afterwards.
        self.assertTrue(self.send(isp, "a@example.com"))
        self.assertTrue(self.send(isp, "b@example.com"))
        self.assertFalse(self.send(isp, "c@example.com"))

    def test_one_isp_exhausting_cap_never_affects_another(self):
        alpha = make_isp("alpha-fibre")
        beta = make_isp("beta-fibre")
        self.send(alpha, "a1@example.com")
        self.send(alpha, "a2@example.com")
        self.assertFalse(self.send(alpha, "a3@example.com"))
        self.assertTrue(self.send(beta, "b1@example.com"))
        self.assertEqual(len(mail.outbox), 3)

    def test_critical_is_exempt_from_isp_cap(self):
        isp = make_isp()
        self.send(isp, "a1@example.com")
        self.send(isp, "a2@example.com")
        self.assertFalse(self.send(isp, "a3@example.com"))
        mailer.password_reset_email("ops@example.com", business_name=isp.name, reset_url="https://x/reset/", isp=isp)
        self.assertEqual(len(mail.outbox), 3)
        self.assertIn("Reset your", mail.outbox[-1].subject)

    @override_settings(NOTIFICATION_RECIPIENT_DAILY_LIMIT=1)
    def test_recipient_cap_blocks_critical_across_isps(self):
        alpha = make_isp("alpha-fibre")
        beta = make_isp("beta-fibre")
        self.assertTrue(self.send(alpha, "same@example.com"))
        mailer.password_reset_email("same@example.com", business_name=beta.name, reset_url="https://x/reset/", isp=beta)
        self.assertEqual(len(mail.outbox), 1)
        blocked = NotificationLog.objects.filter(scope="recipient_daily").first()
        self.assertIsNotNone(blocked)
        # Password resets are platform-forced mail: logged in the platform
        # bucket, not charged to (or logged against) either ISP.
        self.assertIsNone(blocked.isp)
        self.assertTrue(blocked.subject.startswith("Reset your"))

    @override_settings(NOTIFICATION_GLOBAL_HOURLY_LIMIT=1, NOTIFICATION_ISP_DAILY_LIMIT=50)
    def test_global_hourly_cap(self):
        alpha = make_isp("alpha-fibre")
        beta = make_isp("beta-fibre")
        self.assertTrue(self.send(alpha, "a@example.com"))
        self.assertFalse(self.send(beta, "b@example.com"))
        self.assertEqual(len(mail.outbox), 1)
        self.assertTrue(NotificationLog.objects.filter(scope="global_hourly").exists())

    @override_settings(NOTIFICATION_ISP_DAILY_LIMIT=10)
    def test_bulk_is_held_at_eighty_percent_but_normal_continues(self):
        isp = make_isp()
        for index in range(8):
            self.assertTrue(self.send(isp, f"user{index}@example.com"))
        self.assertFalse(self.send(isp, "bulk@example.com", classification="bulk"))
        self.assertTrue(self.send(isp, "normal@example.com"))
        self.assertTrue(NotificationLog.objects.filter(scope="bulk_hold").exists())

    def test_per_isp_override_in_database(self):
        alpha = make_isp("alpha-fibre")
        beta = make_isp("beta-fibre")
        NotificationPolicy.objects.create(isp=alpha, daily_limit=3)
        self.assertTrue(self.send(alpha, "a1@example.com"))
        self.assertTrue(self.send(alpha, "a2@example.com"))
        self.assertTrue(self.send(alpha, "a3@example.com"))
        self.assertFalse(self.send(alpha, "a4@example.com"))
        self.assertTrue(self.send(beta, "b1@example.com"))
        self.assertTrue(self.send(beta, "b2@example.com"))
        self.assertFalse(self.send(beta, "b3@example.com"))

    @override_settings(NOTIFICATION_ISP_DAILY_LIMIT=5, NOTIFICATION_GLOBAL_HOURLY_LIMIT=1000)
    def test_operator_warned_once_at_eighty_and_once_when_full(self):
        isp = make_isp()
        owner_for(isp, "warn@example.com")
        for index in range(3):
            self.send(isp, f"user{index}@example.com")
        self.assertEqual([m for m in mail.outbox if "80%" in m.subject], [])
        self.send(isp, "user3@example.com")  # 4th of 5 = 80%
        self.send(isp, "user4@example.com")  # 5th, cap full but send allowed
        self.send(isp, "user5@example.com")  # blocked
        self.send(isp, "user6@example.com")  # blocked again, no second warning
        at80 = [m for m in mail.outbox if "at 80%" in m.subject]
        full = [m for m in mail.outbox if "limit reached" in m.subject]
        self.assertEqual(len(at80), 1)
        self.assertEqual(len(full), 1)
        self.assertTrue(NotificationLog.objects.filter(scope="budget_warning_80").exists())
        self.assertTrue(NotificationLog.objects.filter(scope="budget_warning_exhausted").exists())

    @override_settings(NOTIFICATION_ISP_DAILY_LIMIT=0)
    def test_default_isp_daily_limit_is_200(self):
        isp = make_isp()
        self.assertEqual(notifications.limits_for(isp)["isp_daily"], 200)

    def test_midnight_rollover_in_nairobi(self):
        isp = make_isp()
        nairobi = ZoneInfo("Africa/Nairobi")
        before = datetime(2026, 1, 1, 23, 59, tzinfo=nairobi)
        after = datetime(2026, 1, 2, 0, 1, tzinfo=nairobi)
        with mock.patch.object(notifications, "_nairobi_now", return_value=before):
            self.assertTrue(self.send(isp, "a@example.com"))
            self.assertTrue(self.send(isp, "b@example.com"))
            self.assertFalse(self.send(isp, "c@example.com"))
        with mock.patch.object(notifications, "_nairobi_now", return_value=after):
            self.assertTrue(self.send(isp, "c@example.com"))
        self.assertEqual(len(mail.outbox), 3)

    def test_own_provider_has_no_platform_daily_cap_by_default(self):
        isp = make_isp()
        for index in range(5):
            decision = notifications.reserve(
                channel="email",
                recipient=f"own{index}@example.com",
                isp=isp,
                classification="normal",
                via_own_provider=True,
            )
            self.assertTrue(decision.allowed, index)
        # Sending those 5 through the own provider did not spend platform budget.
        self.assertTrue(self.send(isp, "p1@example.com"))
        self.assertTrue(self.send(isp, "p2@example.com"))

    @override_settings(NOTIFICATION_RECIPIENT_DAILY_LIMIT=2)
    def test_own_provider_still_has_recipient_cap(self):
        isp = make_isp()
        for _ in range(2):
            self.assertTrue(
                notifications.reserve(
                    channel="email", recipient="same@example.com", isp=isp,
                    classification="normal", via_own_provider=True,
                ).allowed
            )
        self.assertFalse(
            notifications.reserve(
                channel="email", recipient="same@example.com", isp=isp,
                classification="normal", via_own_provider=True,
            ).allowed
        )


@override_settings(**EMAIL_ON)
class SmsBudgetTests(BudgetTestCase):
    def setUp(self):
        super().setUp()
        from apps.addons.models import Addon, TenantAddon, Wallet

        self.isp = make_isp()
        addon = Addon.objects.create(code="sms", name="SMS", price=Decimal("1.00"), active=True)
        TenantAddon.objects.create(
            isp=self.isp, addon=addon, status="active", mode="platform", sender_id="TEST", daily_cap=500
        )
        Wallet.objects.create(isp=self.isp, balance=Decimal("100.00"))

    @override_settings(NOTIFICATION_ISP_DAILY_LIMIT=1)
    def test_sms_budget_blocks_after_isp_cap_and_critical_bypasses(self):
        from apps.addons.services import send_sms

        first = send_sms(self.isp, "0712345678", "Hello", "voucher_resend")
        second = send_sms(self.isp, "0712345678", "Hello again", "voucher_resend")
        self.assertTrue(first.ok, first.message)
        self.assertFalse(second.ok)
        self.assertEqual(second.code, "notification_budget")
        critical = send_sms(self.isp, "0712345678", "Router down", "router_alert")
        self.assertTrue(critical.ok, critical.message)
        self.assertTrue(
            NotificationLog.objects.filter(channel="sms", status="blocked", scope="isp_daily").exists()
        )


def make_provider(isp, **overrides):
    fields = {
        "provider": "smtp",
        "smtp_host": "smtp.isp.example",
        "smtp_port": 587,
        "username": "mailer1",
        "enabled": True,
        "healthy": True,
        "from_email": "mail@isp.example",
        "last_test_ok": True,
        "ownership_confirmed_at": timezone.now(),
    }
    fields.update(overrides)
    config = EmailProviderConfig.objects.create(isp=isp, **fields)
    config.set_password("smtp-secret-9999")
    config.save()
    return config


@override_settings(**EMAIL_ON)
class OwnEmailProviderTests(BudgetTestCase):
    def setUp(self):
        super().setUp()
        self.isp = make_isp("alpha-fibre")
        self.owner = owner_for(self.isp, "owner-alpha@example.com")
        self.other = make_isp("beta-fibre")
        self.other_owner = owner_for(self.other, "owner-beta@example.com")

    def test_customer_mail_uses_own_provider_not_platform(self):
        make_provider(self.isp)
        with mock.patch("core.email_providers._send_smtp", return_value=(True, "")) as smtp:
            mailer.send_raw("Receipt", "Body", "guest@example.com", isp=self.isp, classification="normal")
        smtp.assert_called_once()
        snapshot = smtp.call_args.args[0]
        self.assertEqual(snapshot["from_email"], "mail@isp.example")
        self.assertEqual(snapshot["smtp_host"], "smtp.isp.example")
        self.assertEqual(len(mail.outbox), 0)

    def test_platform_mail_stays_on_platform_provider(self):
        make_provider(self.isp)
        with mock.patch("core.email_providers._send_smtp", return_value=(True, "")) as smtp:
            mailer.password_reset_email(
                "ops@example.com", business_name=self.isp.name, reset_url="https://x/reset/", isp=self.isp
            )
        smtp.assert_not_called()
        self.assertEqual(len(mail.outbox), 1)
        self.assertEqual(mail.outbox[0].to, ["ops@example.com"])

    def test_one_isps_provider_is_never_used_for_another(self):
        make_provider(self.isp)
        with mock.patch("core.email_providers._send_smtp", return_value=(True, "")) as smtp:
            mailer.send_raw("Receipt", "Body", "guest@example.com", isp=self.other, classification="normal")
        smtp.assert_not_called()
        self.assertEqual(len(mail.outbox), 1)

    def test_failure_marks_unhealthy_without_silent_fallback_and_alerts_once(self):
        config = make_provider(self.isp, provider="smtp", smtp_host="smtp.isp.example", smtp_port=587, username="u1")
        with mock.patch(
            "core.email_providers._send_smtp", return_value=(False, "535 auth failed smtp-secret-9999")
        ):
            mailer.send_raw("Receipt", "Body", "guest@example.com", isp=self.isp, classification="normal")
        config.refresh_from_db()
        self.assertFalse(config.healthy)
        self.assertNotIn("smtp-secret-9999", config.last_error)
        # Only the operator alert reached the platform outbox, not the guest mail.
        self.assertEqual([m.to for m in mail.outbox], [["owner-alpha@example.com"]])
        self.assertNotIn("guest@example.com", [addr for m in mail.outbox for addr in m.to])

        # A second attempt is held (unhealthy), with no second alert.
        mailer.send_raw("Receipt", "Body", "guest@example.com", isp=self.isp, classification="normal")
        self.assertEqual(len(mail.outbox), 1)
        self.assertTrue(NotificationLog.objects.filter(scope="provider_unhealthy").exists())

    def test_fallback_only_when_operator_opted_in(self):
        make_provider(
            self.isp, provider="smtp", smtp_host="smtp.isp.example", smtp_port=587,
            username="u1", fallback_to_platform=True,
        )
        with mock.patch("core.email_providers._send_smtp", return_value=(False, "connection refused")):
            mailer.send_raw("Receipt", "Body", "guest@example.com", isp=self.isp, classification="normal")
        self.assertIn("guest@example.com", [addr for m in mail.outbox for addr in m.to])

    def test_ssrf_host_and_port_validation(self):
        for host in ["127.0.0.1", "10.0.0.5", "192.168.1.1", "169.254.169.254", "::1", "localhost", "https://smtp.example.com"]:
            self.assertIsNotNone(email_providers.smtp_host_error(host, 587), host)
        self.assertIsNotNone(email_providers.smtp_host_error("smtp.example.com", 22))
        self.assertIsNotNone(email_providers.smtp_host_error("smtp.example.com", 8080))
        with mock.patch(
            "core.email_providers.socket.getaddrinfo",
            return_value=[(0, 0, 0, 0, ("93.184.216.34", 587))],
        ):
            self.assertIsNone(email_providers.smtp_host_error("smtp.example.com", 587))
        with mock.patch("core.email_providers.socket.getaddrinfo", return_value=[(0, 0, 0, 0, ("10.1.2.3", 587))]):
            self.assertIsNotNone(email_providers.smtp_host_error("sneaky.example.com", 587))

    def test_secret_is_encrypted_and_masked_in_panel(self):
        self.client.force_login(self.owner)
        response = self.client.post(
            reverse("panel:email_provider_save"),
            {
                "provider": "smtp",
                "smtp_host": "smtp.isp.example",
                "smtp_port": "587",
                "tls_mode": "starttls",
                "username": "mailer1",
                "password": "TopSecret-12345",
                "from_email": "mail@isp.example",
                "daily_limit": "",
            },
        )
        self.assertEqual(response.status_code, 302)
        self.assertNotIn("TopSecret-12345", response.content.decode("utf-8", "replace"))
        config = EmailProviderConfig.objects.get(isp=self.isp)
        self.assertNotEqual(config.password, "TopSecret-12345")
        self.assertEqual(config.get_password(), "TopSecret-12345")
        page = self.client.get(reverse("panel:notifications_home"))
        self.assertContains(page, "Saved")
        self.assertNotContains(page, "TopSecret-12345")
        self.assertNotContains(page, config.password)

    def test_cannot_enable_before_test_and_ownership(self):
        self.client.force_login(self.owner)
        self.client.post(
            reverse("panel:email_provider_save"),
            {
                "provider": "smtp", "smtp_host": "smtp.isp.example", "smtp_port": "587",
                "tls_mode": "starttls", "username": "mailer1", "password": "TopSecret-12345",
                "from_email": "mail@isp.example", "daily_limit": "",
            },
        )
        config = EmailProviderConfig.objects.get(isp=self.isp)
        self.assertFalse(config.enabled)

        self.client.post(reverse("panel:email_enable"))
        config.refresh_from_db()
        self.assertFalse(config.enabled)

        with mock.patch("core.email_providers.send_via_snapshot", return_value=(True, "")) as send:
            self.client.post(reverse("panel:email_test"))
            config.refresh_from_db()
            self.assertTrue(config.last_test_ok)

            self.client.post(reverse("panel:email_ownership_send"))
            body = send.call_args.args[2]
            token = re.search(r"/confirm/([^/\s]+)/", body).group(1)
            confirm = self.client.get(f"/admin/notifications/email/confirm/{token}/")
            self.assertEqual(confirm.status_code, 302)
            config.refresh_from_db()
            self.assertIsNotNone(config.ownership_confirmed_at)

        self.client.post(reverse("panel:email_enable"))
        config.refresh_from_db()
        self.assertTrue(config.enabled)
        self.assertTrue(AuditLog.objects.filter(isp=self.isp, action="email_provider.enable").exists())

    def test_other_isps_owner_cannot_change_this_provider(self):
        make_provider(self.isp)
        self.client.force_login(self.other_owner)
        self.client.post(
            reverse("panel:email_provider_save"),
            {
                "provider": "smtp", "smtp_host": "smtp.beta.example", "smtp_port": "587",
                "tls_mode": "starttls", "username": "beta", "password": "BetaSecret-999",
                "from_email": "mail@beta.example", "daily_limit": "",
            },
        )
        alpha = EmailProviderConfig.objects.get(isp=self.isp)
        beta = EmailProviderConfig.objects.get(isp=self.other)
        self.assertEqual(alpha.smtp_host, "smtp.isp.example")
        self.assertEqual(beta.smtp_host, "smtp.beta.example")

    def test_smtp_only_dispatch_and_no_provider_choice(self):
        config = make_provider(self.isp)
        snap = email_providers.snapshot(config)
        self.assertEqual(snap["provider"], "smtp")
        self.assertNotIn("api_key", snap)
        self.assertFalse(hasattr(email_providers, "_send_brevo"))
        with mock.patch("core.email_providers._send_smtp", return_value=(True, "")) as smtp:
            ok, error = email_providers.send_via_snapshot(snap, "Subj", "Body", None, ["guest@example.com"])
        self.assertTrue(ok, error)
        smtp.assert_called_once()
        # The panel offers no provider choice and no Brevo field any more,
        # and the removed helper line under "Switch it on" is gone too.
        self.client.force_login(self.owner)
        page = self.client.get(reverse("panel:notifications_home"))
        self.assertNotContains(page, "Brevo")
        self.assertNotContains(page, 'name="provider"')
        self.assertNotContains(page, "Before switching on:")

    def test_save_ignores_posted_provider_choice(self):
        self.client.force_login(self.owner)
        response = self.client.post(
            reverse("panel:email_provider_save"),
            {
                "provider": "brevo", "smtp_host": "smtp.isp.example", "smtp_port": "587",
                "tls_mode": "starttls", "username": "mailer1", "password": "TopSecret-12345",
                "from_email": "mail@isp.example", "daily_limit": "",
            },
        )
        self.assertEqual(response.status_code, 302)
        config = EmailProviderConfig.objects.get(isp=self.isp)
        self.assertEqual(config.provider, "smtp")

    def test_platform_notifications_page_renders(self):
        admin = get_user_model().objects.create_superuser(
            username="platform@example.com", email="platform@example.com", password="pw-123456"
        )
        self.client.force_login(admin)
        page = self.client.get(reverse("platform:notifications"))
        self.assertContains(page, "Alpha Fibre")
        self.assertContains(page, "Platform email this hour")

    def test_staff_cannot_open_notifications_page(self):
        staff = get_user_model().objects.create_user(
            username="staff@example.com", email="staff@example.com", password="pw-123456"
        )
        Membership.objects.create(user=staff, isp=self.isp, role="staff")
        self.client.force_login(staff)
        self.assertEqual(self.client.get(reverse("panel:notifications_home")).status_code, 403)
