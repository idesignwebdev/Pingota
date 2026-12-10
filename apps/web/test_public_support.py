"""Public support page, enquiries, and the data-blind public assistant."""
from __future__ import annotations

import json
from unittest.mock import patch

from django.contrib.auth import get_user_model
from django.core.cache import cache
from django.test import TestCase, override_settings
from django.urls import reverse

from apps.accounts.models import EmailConfirmed, Membership
from apps.assistant.models import AIConversation, AIToolCall
from apps.assistant.public_services import PublicResult
from apps.assistant.services import set_global_ai
from apps.helpdesk.models import Enquiry
from apps.tenants.models import Isp, PlatformAuditLog

User = get_user_model()


class FakeResponse:
    def __init__(self, payload, status_code=200):
        self._payload = payload
        self.status_code = status_code
        self.text = json.dumps(payload)

    def json(self):
        return self._payload


def text_response(text, tokens=(10, 5)):
    return FakeResponse(
        {
            "content": [{"type": "text", "text": text}],
            "usage": {"input_tokens": tokens[0], "output_tokens": tokens[1]},
        }
    )


def make_operator(isp, username, role="owner"):
    user = User.objects.create_user(
        username=username, password="Password123!", email=f"{username}@example.com"
    )
    EmailConfirmed.objects.create(user=user, email=user.email)
    Membership.objects.create(user=user, isp=isp, role=role)
    return user


def enquiry_payload(**overrides):
    data = {
        "name": "Amina Otieno",
        "email": "amina@example.com",
        "company": "Kondele Fibre",
        "phone": "0712345678",
        "message": "We run four MikroTik routers in Kisumu and want to bill hotspot passes.",
    }
    data.update(overrides)
    return data


@override_settings(
    AI_ENABLED=True,
    AI_PROTOCOL="anthropic",
    AI_API_KEY="test-key",
    AI_API_URL="https://ai.test/v1/messages",
    AI_MODEL="test-model",
    AI_EMBEDDINGS_ENABLED=False,
    AI_PUBLIC_PER_MINUTE=6,
    OPERATOR_ALERT_EMAIL="platform@example.com",
)
class PublicSupportTests(TestCase):
    def setUp(self):
        cache.clear()
        self.isp = Isp.objects.create(name="Alpha Net", slug="alpha", status="active")
        self.owner = make_operator(self.isp, "alpha-owner")
        self.platform = User.objects.create_superuser(
            username="platform", email="platform@example.com", password="Password123!"
        )

    def test_support_page_renders_without_login(self):
        response = self.client.get(reverse("public_support"))
        self.assertEqual(response.status_code, 200)
        self.assertContains(response, "Send a message")
        self.assertContains(response, "Quick help")
        self.assertContains(response, "cannot see accounts, routers, payments, or customer data")

    def test_marketing_navigation_links_to_support(self):
        response = self.client.get(reverse("home"))
        self.assertEqual(response.status_code, 200)
        self.assertContains(response, 'href="/support/"')
        self.assertContains(response, "Open support and quick help")

    @patch("apps.web.public_support_views.send_raw")
    def test_enquiry_is_saved_and_emailed(self, send_raw):
        response = self.client.post(reverse("public_enquiry"), enquiry_payload())
        self.assertRedirects(response, f"{reverse('public_support')}?sent=1")
        enquiry = Enquiry.objects.get()
        self.assertEqual(enquiry.email, "amina@example.com")
        self.assertEqual(enquiry.status, "new")
        send_raw.assert_called_once()
        subject, body, recipient = send_raw.call_args.args
        self.assertIn("Kondele Fibre", subject)
        self.assertIn("Kondele Fibre", body)
        self.assertEqual(recipient, "platform@example.com")

    @patch("apps.web.public_support_views.send_raw")
    def test_short_message_is_rejected_inline(self, send_raw):
        response = self.client.post(
            reverse("public_enquiry"), enquiry_payload(message="Too short")
        )
        self.assertEqual(response.status_code, 400)
        self.assertContains(response, "Add a little more detail", status_code=400)
        self.assertFalse(Enquiry.objects.exists())
        send_raw.assert_not_called()

    @patch("apps.web.public_support_views.send_raw")
    def test_honeypot_does_not_create_an_enquiry(self, send_raw):
        response = self.client.post(
            reverse("public_enquiry"), enquiry_payload(website="http://spam.example")
        )
        self.assertRedirects(response, f"{reverse('public_support')}?sent=1")
        self.assertFalse(Enquiry.objects.exists())
        send_raw.assert_not_called()

    @patch("apps.assistant.client.httpx.post")
    def test_public_assistant_sends_no_tools_and_keeps_no_conversation(self, post):
        post.return_value = text_response("The trial lasts 24 hours and needs no card.")
        response = self.client.post(
            reverse("public_assistant"),
            {"body": "How long is the trial?"},
            HTTP_X_REQUESTED_WITH="XMLHttpRequest",
        )
        self.assertEqual(response.status_code, 200)
        self.assertTrue(response.json()["ok"])
        body = post.call_args.kwargs["json"]
        self.assertNotIn("tools", body)
        self.assertNotIn("tool_choice", body)
        self.assertEqual(
            body["messages"], [{"role": "user", "content": "How long is the trial?"}]
        )
        system = body["system"].lower()
        self.assertIn("no access", system)
        self.assertIn("cannot see account data", system)
        self.assertFalse(AIConversation.objects.exists())
        self.assertFalse(AIToolCall.objects.exists())

    @patch("apps.assistant.client.httpx.post")
    def test_public_assistant_never_mentions_tenant_data(self, post):
        post.return_value = text_response("Pingota supports MikroTik.")
        self.client.post(
            reverse("public_assistant"),
            {"body": "Can you check router Alpha Gate for me?"},
            HTTP_X_REQUESTED_WITH="XMLHttpRequest",
        )
        body = post.call_args.kwargs["json"]
        self.assertNotIn("Alpha Net", json.dumps(body))
        self.assertNotIn("tools", body)
        self.assertNotIn("tool_choice", body)

    def test_global_switch_off_blocks_the_public_assistant(self):
        set_global_ai(False)
        with patch("apps.assistant.client.httpx.post") as post:
            response = self.client.post(
                reverse("public_assistant"),
                {"body": "What does it cost?"},
                HTTP_X_REQUESTED_WITH="XMLHttpRequest",
            )
        self.assertEqual(response.status_code, 200)
        payload = response.json()
        self.assertFalse(payload["ok"])
        self.assertEqual(payload["code"], "unavailable")
        self.assertIn("Quick help is unavailable", payload["reply"])
        post.assert_not_called()

    @patch(
        "apps.assistant.client.httpx.post",
        return_value=FakeResponse({"error": "down"}, status_code=503),
    )
    def test_api_failure_shows_the_contact_fallback(self, post):
        response = self.client.post(
            reverse("public_assistant"),
            {"body": "How do I add a router?"},
            HTTP_X_REQUESTED_WITH="XMLHttpRequest",
        )
        payload = response.json()
        self.assertFalse(payload["ok"])
        self.assertEqual(payload["code"], "unavailable")
        self.assertIn("Send a message", payload["reply"])

    @override_settings(SECURITY_LIMITS_ENABLED=True, AI_PUBLIC_PER_MINUTE=1)
    def test_public_assistant_rate_limit(self):
        cache.clear()
        fake = PublicResult(True, "Answer", "ok")
        with patch("apps.web.public_support_views.ask_public", return_value=fake):
            first = self.client.post(
                reverse("public_assistant"),
                {"body": "One"},
                HTTP_X_REQUESTED_WITH="XMLHttpRequest",
            )
            second = self.client.post(
                reverse("public_assistant"),
                {"body": "Two"},
                HTTP_X_REQUESTED_WITH="XMLHttpRequest",
            )
        self.assertEqual(first.status_code, 200)
        self.assertEqual(second.status_code, 429)

    def test_tenant_user_cannot_reach_platform_enquiries(self):
        self.client.force_login(self.owner)
        response = self.client.get(reverse("platform:enquiries"))
        self.assertEqual(response.status_code, 404)

    def test_platform_inbox_lists_and_updates_an_enquiry(self):
        enquiry = Enquiry.objects.create(
            name="Amina Otieno",
            email="amina@example.com",
            company="Kondele Fibre",
            message="We run four routers and want hotspot billing.",
        )
        self.client.force_login(self.platform)
        response = self.client.get(reverse("platform:enquiries"))
        self.assertEqual(response.status_code, 200)
        self.assertContains(response, "Amina Otieno")
        self.assertContains(response, "Kondele Fibre")

        response = self.client.post(
            reverse("platform:enquiry_status", args=[enquiry.id]),
            {"status": "handled"},
        )
        self.assertEqual(response.status_code, 302)
        enquiry.refresh_from_db()
        self.assertEqual(enquiry.status, "handled")
        self.assertEqual(enquiry.handled_by, self.platform)
        self.assertIsNotNone(enquiry.handled_at)
        self.assertTrue(
            PlatformAuditLog.objects.filter(action="enquiry.status", target=str(enquiry.id)).exists()
        )

    def test_public_assistant_prefers_public_guide_sections(self):
        from apps.assistant.knowledge import search

        results = search("How much does the trial cost?", limit=2, guide="public")
        self.assertTrue(results)
        titles = " ".join(row["title"] for row in results)
        self.assertTrue("Trial" in titles or "Pricing" in titles)
