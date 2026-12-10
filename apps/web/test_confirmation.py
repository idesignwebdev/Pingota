"""Email confirmation: sign up, click the link, sign in — no moderator."""
from __future__ import annotations

from datetime import timedelta
from unittest import mock

from django.contrib.auth import get_user_model
from django.core import mail
from django.test import TestCase, override_settings
from django.utils import timezone

from apps.accounts.models import EmailConfirmed, EmailVerification
from apps.tenants.models import Isp

MAIL_ON = dict(
    EMAIL_BACKEND="django.core.mail.backends.locmem.EmailBackend",
    EMAIL_HOST="smtp.example.test",
    PUBLIC_BASE_URL="https://pingota.test",
    OPERATOR_ALERT_EMAIL="",
)

PAYLOAD = {
    "business_name": "Kondele Fibre",
    "contact_name": "Amina",
    "county": "Kisumu",
    "email": "amina@example.com",
    "phone": "0712000000",
    "password1": "V7!mQ2#pL8@x",
    "password2": "V7!mQ2#pL8@x",
    "routers": 1,
    "note": "",
}


def link_from(mail_body) -> str:
    """Pull the /confirm/<uuid>/<token>/ path out of the mail text."""
    for word in str(mail_body).split():
        if "/confirm/" in word:
            return word.strip()
    raise AssertionError("no confirmation link in mail body")


@override_settings(**MAIL_ON)
class ConfirmationFlowTests(TestCase):
    def setUp(self):
        mail.outbox.clear()
        # mailer queued during the request; run it inline so the outbox fills.
        patcher = mock.patch("core.mailer._spawn", lambda target, *args: target(*args))
        patcher.start()
        self.addCleanup(patcher.stop)

    def signup(self):
        response = self.client.post("/signup/", PAYLOAD)
        self.assertEqual(response.status_code, 200)
        return self.user()

    def user(self):
        return get_user_model().objects.get(username="amina@example.com")

    def test_signup_sends_the_link_and_no_one_has_to_approve(self):
        user = self.signup()

        self.assertFalse(EmailConfirmed.objects.filter(user=user).exists())
        self.assertEqual(signup_manager_status(), "approved")
        self.assertIn("https://pingota.test/confirm/", mail.outbox[0].body)

    def test_unconfirmed_sign_in_is_refused(self):
        self.signup()

        response = self.client.post(
            "/admin/login/", {"username": "amina@example.com", "password": PAYLOAD["password1"]}
        )

        self.assertEqual(response.status_code, 200)
        self.assertNotIn("_auth_user_id", self.client.session)

    def test_confirmation_link_signs_the_operator_in(self):
        self.signup()
        path = link_from(mail.outbox[0].body).replace("https://pingota.test", "")

        response = self.client.get(path)

        self.assertRedirects(response, "/admin/network/", fetch_redirect_response=False)
        user = self.user()
        self.assertTrue(EmailConfirmed.objects.filter(user=user).exists())
        self.assertEqual(self.client.session["_auth_user_id"], str(user.pk))
        self.assertEqual(self.client.get("/admin/network/").status_code, 200)

    def test_confirmation_starts_the_trial_clock(self):
        self.signup()
        isp = Isp.objects.get(name="Kondele Fibre")
        isp.trial_ends_at = timezone.now() - timedelta(hours=1)  # signup was a day ago
        isp.save(update_fields=["trial_ends_at"])
        path = link_from(self.client_get_mail()).replace("https://pingota.test", "")

        self.client.get(path)

        isp.refresh_from_db()
        self.assertGreater(isp.trial_ends_at, timezone.now() + timedelta(hours=23))

    def client_get_mail(self):
        # mail.outbox may have several messages; find the confirm link one.
        for message in mail.outbox:
            if "/confirm/" in message.body:
                return message.body
        raise AssertionError("no confirmation email found")

    def test_used_link_still_signs_the_confirmed_operator_in(self):
        """One-click mail scanners and double clicks must not lock the operator out."""
        self.signup()
        path = link_from(mail.outbox[0].body).replace("https://pingota.test", "")

        self.assertEqual(self.client.get(path).status_code, 302)
        self.client.logout()

        second = self.client.get(path)

        self.assertRedirects(second, "/admin/network/", fetch_redirect_response=False)
        self.assertEqual(self.client.session["_auth_user_id"], str(self.user().pk))

    def test_expired_link_is_rejected(self):
        self.signup()
        EmailVerification.objects.update(expires_at=timezone.now() - timedelta(minutes=1))
        path = link_from(mail.outbox[0].body).replace("https://pingota.test", "")

        response = self.client.get(path)

        self.assertEqual(response.status_code, 400)
        self.assertContains(response, "expired", status_code=400)

    def test_tampered_token_is_rejected(self):
        self.signup()
        user = self.user()

        response = self.client.get(f"/confirm/{user.pk}/not-a-real-token/")

        self.assertEqual(response.status_code, 400)
        self.assertFalse(EmailConfirmed.objects.filter(user=user).exists())

    def test_resend_issues_a_working_link(self):
        self.signup()
        user = self.user()
        EmailVerification.objects.update(created_at=timezone.now() - timedelta(minutes=5))

        EmailVerification.objects.update(created_at=timezone.now() - timedelta(minutes=5))
        mail.outbox.clear()

        response = self.client.post("/signup/resend/", {"email": "AMINA@example.com"})

        self.assertEqual(response.status_code, 200)
        self.assertContains(response, "Link sent")
        self.assertEqual(EmailVerification.objects.filter(user=user, used_at__isnull=True).count(), 1)

        # The fresh link works; the superseded one does not.
        path = link_from(self.client_get_mail()).replace("https://pingota.test", "")
        self.assertRedirects(self.client.get(path), "/admin/network/", fetch_redirect_response=False)

    def test_old_link_stops_working_after_a_resend(self):
        self.signup()
        old_path = link_from(mail.outbox[0].body).replace("https://pingota.test", "")
        EmailVerification.objects.update(created_at=timezone.now() - timedelta(minutes=5))
        self.client.post("/signup/resend/", {"email": "amina@example.com"})

        response = self.client.get(old_path)

        self.assertEqual(response.status_code, 400)

    def test_resend_inside_the_cooldown_does_not_send_again(self):
        self.signup()  # the signup link was issued seconds ago
        before = len(mail.outbox)

        response = self.client.post("/signup/resend/", {"email": "amina@example.com"})

        self.assertEqual(response.status_code, 200)
        self.assertContains(response, "Link sent")
        self.assertContains(response, "Send again in")
        self.assertEqual(len(mail.outbox), before)

    def test_resend_for_unknown_email_does_not_leak(self):
        response = self.client.post("/signup/resend/", {"email": "nobody@example.com"})

        self.assertEqual(response.status_code, 200)
        self.assertContains(response, "Link sent")
        self.assertEqual(len(mail.outbox), 0)

    def test_platform_superuser_signs_in_without_confirming(self):
        get_user_model().objects.create_superuser(
            username="owner", email="owner@example.com", password="owner-pass-123"
        )

        response = self.client.post(
            "/admin/login/", {"username": "owner", "password": "owner-pass-123"}
        )

        # Platform staff (superusers included) land on the platform console.
        self.assertRedirects(response, "/platform/", fetch_redirect_response=False)

    def test_team_invites_are_confirmed_by_the_owner(self):
        from apps.web.tests import operator_for

        isp = Isp.objects.create(name="Net", slug="net")
        owner = operator_for(isp)
        self.client.force_login(owner)

        self.client.post("/admin/team/invite/", {"email": "staff@example.com", "role": "staff"})

        staff = get_user_model().objects.get(username="staff@example.com")
        self.assertTrue(EmailConfirmed.objects.filter(user=staff).exists())


def signup_manager_status():
    from apps.accounts.models import SignupRequest

    return SignupRequest.objects.get(email="amina@example.com").status
