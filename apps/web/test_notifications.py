"""Email notification checks: signup confirmation, outage alerts, receipts."""
from __future__ import annotations

from unittest import mock

from django.contrib.auth import get_user_model
from django.core import mail
from django.test import TestCase, override_settings

from apps.accounts.models import Membership
from apps.network.mikrotik import RouterError, record_health
from apps.tenants.models import Isp, Router
from core import mailer

EMAIL_ON = dict(
    EMAIL_BACKEND="django.core.mail.backends.locmem.EmailBackend",
    EMAIL_HOST="smtp.example.test",
    DEFAULT_FROM_EMAIL="Pingota <no-reply@pingota.test>",
    OPERATOR_ALERT_EMAIL="owner@pingota.test",
    PUBLIC_BASE_URL="https://pingota.test",
)


def make_isp(**overrides) -> Isp:
    fields = {"name": "Kondele Fibre", "slug": "kondele-fibre", "phone": "0712000000"}
    fields.update(overrides)
    return Isp.objects.create(**fields)


def make_router(isp, **overrides) -> Router:
    fields = {"isp": isp, "name": "AP1", "status": "connected", "last_status": "online"}
    fields.update(overrides)
    return Router.objects.create(**fields)


def owner_for(isp, email="owner@example.com"):
    user = get_user_model().objects.create_user(
        username=email, email=email, password="pw-123456"
    )
    Membership.objects.create(user=user, isp=isp, role="owner")
    return user


@override_settings(**EMAIL_ON)
class MailerTests(TestCase):
    """Delivery is threaded in production; here _spawn runs inline so the
    outbox is filled before the assertion."""

    def setUp(self):
        from apps.network.mikrotik import _health_misses

        _health_misses.clear()
        mail.outbox.clear()
        patcher = mock.patch.object(mailer, "_spawn", lambda target, *args: target(*args))
        patcher.start()
        self.addCleanup(patcher.stop)

    def test_welcome_email_names_the_network_and_panel(self):
        mailer.welcome_operator(
            "ops@example.com",
            business_name="Kondele Fibre",
            portal_url="https://pingota.test/portal/kondele-fibre/",
        )

        self.assertEqual(len(mail.outbox), 1)
        message = mail.outbox[0]
        self.assertEqual(message.to, ["ops@example.com"])
        self.assertEqual(message.from_email, "Pingota <no-reply@pingota.test>")
        self.assertIn("Kondele Fibre", message.subject)
        self.assertIn("https://pingota.test/admin/", message.body)
        self.assertIn("https://pingota.test/portal/kondele-fibre/", message.body)
        self.assertTrue(any(part.mimetype == "text/html" for part in message.alternatives))

    def test_operator_notice_goes_to_the_platform_inbox(self):
        mailer.notify_signup_email(
            business_name="Kondele Fibre",
            contact_name="Amina",
            email="amina@example.com",
            phone="0712000000",
            county="Kisumu",
            routers=2,
        )

        self.assertEqual(len(mail.outbox), 1)
        self.assertEqual(mail.outbox[0].to, ["owner@pingota.test"])
        self.assertIn("Kondele Fibre", mail.outbox[0].subject)

    def test_router_outage_goes_to_owner_logins(self):
        isp = make_isp()
        operator = owner_for(isp)
        router = make_router(isp)

        self._fail_router_connection("timed out")
        record_health(router)
        record_health(router)

        self.assertEqual(len(mail.outbox), 1)
        self.assertEqual(mail.outbox[0].to, [operator.email])
        self.assertIn("AP1", mail.outbox[0].subject)
        self.assertIn("timed out", mail.outbox[0].body)

    def test_alert_address_reaches_the_isp_alongside_the_owner(self):
        isp = make_isp(alert_email="noc@gmail.com")
        operator = owner_for(isp)
        router = make_router(isp)

        self._fail_router_connection("unreachable")
        record_health(router)
        record_health(router)

        self.assertEqual(len(mail.outbox), 1)
        self.assertEqual(
            sorted(mail.outbox[0].recipients()), sorted(["noc@gmail.com", operator.email])
        )

    def test_one_miss_never_sends_a_mail(self):
        isp = make_isp()
        owner_for(isp)
        router = make_router(isp)

        self._fail_router_connection("one blip")
        record_health(router)

        self.assertEqual(len(mail.outbox), 0)

    def test_no_recipient_means_no_delivery(self):
        mailer.router_down_email(make_router(make_isp()), "unreachable")

        self.assertEqual(len(mail.outbox), 0)

    def test_unconfigured_smtp_is_a_no_op(self):
        with override_settings(
            EMAIL_HOST="", EMAIL_BACKEND="django.core.mail.backends.smtp.EmailBackend"
        ):
            mailer.welcome_operator("ops@example.com", business_name="X", portal_url="https://x")

        self.assertEqual(len(mail.outbox), 0)

    def test_every_template_renders(self):
        isp = make_isp()
        router = make_router(isp)
        renderable = {
            "welcome_operator": dict(
                business_name="X", contact_name="A", portal_url="https://x", panel_url="https://x"
            ),
            "confirm_signup": dict(
                business_name="X", contact_name="A", confirm_url="https://x/confirm/1/tok/",
                portal_url="https://x", hours=48,
            ),
            "signup_notify": dict(
                business_name="X", contact_name="A", signup_email="a@x", phone="1",
                county="", routers=1, admin_url="https://x",
            ),
            "router_down": dict(
                isp_name="X", router_name="R", router_host="10.0.0.1", reason="down",
                router_url="https://x", support_phone="",
            ),
            "router_up": dict(
                isp_name="X", router_name="R", router_host="10.0.0.1",
                router_url="https://x", support_phone="",
            ),
            "password_reset": dict(
                business_name="X", reset_url="https://x/admin/password-reset/1/tok/", days=3,
            ),
            "plan_receipt": dict(
                isp_name="X", plan_name="Growth", amount="KES 1,000", provider="PAYSTACK",
                reference="ref", period_end="",
            ),
        }
        for name, context in renderable.items():
            context["subject"] = "Test"
            subject, text, html = mailer.render(name, context)
            self.assertEqual(subject, "Test")
            self.assertIn("X", text)
            self.assertIn("<html", html)

    def _fail_router_connection(self, message):
        connection = mock.patch("apps.network.mikrotik.RouterConnection")
        started = connection.start()
        started.side_effect = RouterError(message)
        self.addCleanup(connection.stop)
