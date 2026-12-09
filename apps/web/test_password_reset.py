"""Password reset by email: request, choose, sign in."""
from __future__ import annotations

from unittest import mock

from django.contrib.auth import get_user_model
from django.core import mail
from django.core.cache import cache
from django.test import TestCase, override_settings

from apps.accounts.models import EmailConfirmed, Membership
from apps.tenants.models import Isp

MAIL_ON = dict(
    EMAIL_BACKEND="django.core.mail.backends.locmem.EmailBackend",
    EMAIL_HOST="smtp.example.test",
    PUBLIC_BASE_URL="https://pingota.test",
    OPERATOR_ALERT_EMAIL="",
)


def reset_path(body: str) -> str:
    for word in str(body).split():
        if "/admin/password-reset/" in word:
            return word.replace("https://pingota.test", "").strip()
    raise AssertionError("no reset link in mail body")


@override_settings(**MAIL_ON)
class PasswordResetFlowTests(TestCase):
    def setUp(self):
        cache.clear()
        mail.outbox.clear()
        patcher = mock.patch("core.mailer._spawn", lambda target, *args: target(*args))
        patcher.start()
        self.addCleanup(patcher.stop)
        self.isp = Isp.objects.create(name="Kondele Fibre", slug="kondele")
        self.user = get_user_model().objects.create_user(
            username="amina@example.com",
            email="amina@example.com",
            password="old-password-123",
        )
        Membership.objects.create(user=self.user, isp=self.isp, role="owner")

    def tearDown(self):
        cache.clear()

    def request_reset(self, email="amina@example.com"):
        return self.client.post("/admin/password-reset/", {"email": email})

    def test_request_sends_one_link(self):
        response = self.request_reset()

        self.assertEqual(response.status_code, 200)
        self.assertContains(response, "Check your email")
        self.assertEqual(len(mail.outbox), 1)
        self.assertEqual(mail.outbox[0].to, ["amina@example.com"])
        self.assertIn("/admin/password-reset/", mail.outbox[0].body)

    def test_unknown_address_gets_the_same_answer_and_no_mail(self):
        response = self.request_reset("nobody@example.com")

        self.assertEqual(response.status_code, 200)
        self.assertContains(response, "Check your email")
        self.assertEqual(len(mail.outbox), 0)

    def test_link_sets_a_new_password_once(self):
        self.request_reset()
        path = reset_path(mail.outbox[0].body)

        self.assertEqual(self.client.get(path).status_code, 200)
        response = self.client.post(
            path,
            {
                "new_password1": "new-password-456",
                "new_password2": "new-password-456",
            },
        )

        self.assertRedirects(response, "/admin/login/", fetch_redirect_response=False)
        self.user.refresh_from_db()
        self.assertTrue(self.user.check_password("new-password-456"))

        reused = self.client.get(path)
        self.assertEqual(reused.status_code, 400)
        self.assertContains(reused, "cannot be used", status_code=400)

    def test_reset_confirms_an_unconfirmed_address(self):
        self.assertFalse(EmailConfirmed.objects.filter(user=self.user).exists())

        self.request_reset()
        path = reset_path(mail.outbox[0].body)
        response = self.client.post(
            path,
            {
                "new_password1": "new-password-456",
                "new_password2": "new-password-456",
            },
        )
        self.assertRedirects(response, "/admin/login/", fetch_redirect_response=False)

        self.assertTrue(EmailConfirmed.objects.filter(user=self.user).exists())
        response = self.client.post(
            "/admin/login/",
            {"username": "amina@example.com", "password": "new-password-456"},
        )
        self.assertEqual(response.status_code, 302)

    def test_tampered_link_is_refused(self):
        from django.utils.http import urlsafe_base64_encode

        uid = urlsafe_base64_encode(str(self.user.pk).encode())

        response = self.client.get(f"/admin/password-reset/{uid}/not-a-real-token/")

        self.assertEqual(response.status_code, 400)
        self.assertContains(response, "cannot be used", status_code=400)

    @override_settings(SECURITY_LIMITS_ENABLED=True)
    def test_reset_lifts_the_sign_in_pause_for_this_browser(self):
        from apps.accounts import verification

        verification.mark_verified(self.user)
        for _ in range(6):
            self.client.post(
                "/admin/login/",
                {"username": "amina@example.com", "password": "wrong-password"},
            )

        blocked = self.client.post(
            "/admin/login/",
            {"username": "amina@example.com", "password": "old-password-123"},
        )
        self.assertEqual(blocked.status_code, 429)

        self.request_reset()
        path = reset_path(mail.outbox[-1].body)
        response = self.client.post(
            path,
            {
                "new_password1": "new-password-456",
                "new_password2": "new-password-456",
            },
        )
        self.assertRedirects(response, "/admin/login/", fetch_redirect_response=False)

        response = self.client.post(
            "/admin/login/",
            {"username": "amina@example.com", "password": "new-password-456"},
        )
        self.assertEqual(response.status_code, 302)

    @override_settings(SECURITY_LIMITS_ENABLED=True)
    def test_sixth_request_for_one_address_is_refused(self):
        for _ in range(5):
            self.assertEqual(self.request_reset().status_code, 200)

        response = self.request_reset()

        self.assertEqual(response.status_code, 429)
        self.assertIn("Retry-After", response)

    def test_platform_admin_password_change_confirms_the_address(self):
        admin_user = get_user_model().objects.create_superuser(
            username="owner@example.com",
            email="owner@example.com",
            password="admin-pass-123",
        )
        self.client.force_login(admin_user)

        response = self.client.post(
            f"/django-admin/auth/user/{self.user.pk}/password/",
            {"password1": "new-password-456", "password2": "new-password-456"},
        )

        self.assertEqual(response.status_code, 302)
        self.assertTrue(EmailConfirmed.objects.filter(user=self.user).exists())
        self.client.logout()
        response = self.client.post(
            "/admin/login/",
            {"username": "amina@example.com", "password": "new-password-456"},
        )
        self.assertEqual(response.status_code, 302)

    def test_login_page_links_to_the_reset_flow(self):
        response = self.client.get("/admin/login/")

        self.assertContains(response, "/admin/password-reset/")
