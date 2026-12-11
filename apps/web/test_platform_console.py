"""Platform console: access, roles, support replies, view-as, money guards."""
from __future__ import annotations

from datetime import timedelta
from decimal import Decimal
from unittest import mock

from django.contrib.auth import get_user_model
from django.contrib.auth.models import Group
from django.test import TestCase
from django.urls import reverse
from django.utils import timezone

from apps.accounts.models import Membership
from apps.addons.models import Addon, TenantAddon, Wallet
from apps.helpdesk.models import SupportSession, Ticket
from apps.helpdesk.services import create_ticket
from apps.tenants.models import Isp, PlatformAuditLog

User = get_user_model()


def make_platform_user(username, *, role=None, superuser=False):
    if superuser:
        user = User.objects.create_superuser(
            username=username, email=f"{username}@pingota.example", password="platform-pass-123"
        )
    else:
        user = User.objects.create_user(
            username=username, email=f"{username}@pingota.example", password="platform-pass-123"
        )
    if role:
        for group_name in ["platform staff", f"platform {role}"]:
            group, _ = Group.objects.get_or_create(name=group_name)
            user.groups.add(group)
    return user


def make_isp_user(isp, username, *, role="owner"):
    user = User.objects.create_user(
        username=username, email=f"{username}@example.com", password="operator-pass-123"
    )
    Membership.objects.create(user=user, isp=isp, role=role)
    from apps.accounts import verification

    verification.mark_verified(user)
    return user


class PlatformAccessTests(TestCase):
    def setUp(self):
        self.isp_a = Isp.objects.create(name="Alpha Net", slug="alpha-net")
        self.isp_b = Isp.objects.create(name="Beta Net", slug="beta-net")
        self.akeeper_a = make_isp_user(self.isp_a, "alpha-owner")
        self.owner = make_platform_user("powner", superuser=True)
        self.support = make_platform_user("psupport", role="support")
        self.finance = make_platform_user("pfinance", role="finance")
        self.plain = User.objects.create_user(
            username="plain", email="plain@example.com", password="plain-pass-123"
        )

    def test_non_staff_gets_404_everywhere(self):
        for user in [self.akeeper_a, self.plain]:
            self.client.force_login(user)
            for url in [
                reverse("platform:dashboard"),
                reverse("platform:support"),
                reverse("platform:isps"),
                reverse("platform:payments"),
                reverse("platform:users"),
                reverse("platform:audit"),
                reverse("platform:health"),
            ]:
                with self.subTest(user=user.username, url=url):
                    self.assertEqual(self.client.get(url).status_code, 404)

    def test_isp_a_user_cannot_open_isp_b_pages(self):
        self.client.force_login(self.akeeper_a)
        self.assertEqual(
            self.client.get(reverse("platform:isp_detail", args=[self.isp_b.id])).status_code, 404
        )
        ticket = create_ticket(
            isp=self.isp_b, requester=make_isp_user(self.isp_b, "beta-owner"),
            subject="Beta issue", category="routers", message="Help please",
        )
        self.assertEqual(
            self.client.get(reverse("platform:support_ticket", args=[ticket.id])).status_code, 404
        )

    def test_platform_roles_can_open_console(self):
        for user in [self.owner, self.support, self.finance]:
            self.client.force_login(user)
            for url in [reverse("platform:dashboard"), reverse("platform:support"), reverse("platform:isps")]:
                with self.subTest(user=user.username, url=url):
                    self.assertEqual(self.client.get(url).status_code, 200)

    def test_support_role_cannot_adjust_wallet(self):
        wallet = Wallet.objects.create(isp=self.isp_a, balance=Decimal("100.00"))
        addon = Addon.objects.create(code="sms", name="SMS", price=Decimal("1.00"))
        TenantAddon.objects.get_or_create(isp=self.isp_a, addon=addon)
        self.client.force_login(self.support)
        response = self.client.post(
            reverse("platform:sms_wallet_adjust", args=[self.isp_a.id]),
            {"amount": "50", "reason": "Goodwill credit"},
        )
        self.assertEqual(response.status_code, 404)
        wallet.refresh_from_db()
        self.assertEqual(wallet.balance, Decimal("100.00"))
        response = self.client.post(
            reverse("platform:isp_wallet_adjust", args=[self.isp_a.id]),
            {"amount": "50", "reason": "Goodwill credit"},
        )
        self.assertEqual(response.status_code, 404)
        wallet.refresh_from_db()
        self.assertEqual(wallet.balance, Decimal("100.00"))

    def test_wallet_and_addon_changes_require_reason_and_are_audited(self):
        wallet = Wallet.objects.create(isp=self.isp_a, balance=Decimal("100.00"))
        addon = Addon.objects.create(code="sms", name="SMS", price=Decimal("1.00"))
        row, _ = TenantAddon.objects.get_or_create(isp=self.isp_a, addon=addon)
        self.client.force_login(self.finance)

        # No reason: refused, nothing changes, no audit row.
        self.client.post(
            reverse("platform:sms_wallet_adjust", args=[self.isp_a.id]), {"amount": "50"}
        )
        wallet.refresh_from_db()
        self.assertEqual(wallet.balance, Decimal("100.00"))
        self.assertFalse(PlatformAuditLog.objects.filter(action="sms.wallet_adjust").exists())

        self.client.post(
            reverse("platform:sms_tenant_action", args=[self.isp_a.id]), {"action": "comp"}
        )
        row.refresh_from_db()
        self.assertFalse(row.comped)

        # With a reason: applied and audited.
        self.client.post(
            reverse("platform:sms_wallet_adjust", args=[self.isp_a.id]),
            {"amount": "50", "reason": "Goodwill credit"},
        )
        wallet.refresh_from_db()
        self.assertEqual(wallet.balance, Decimal("150.00"))
        self.assertTrue(
            PlatformAuditLog.objects.filter(action="sms.wallet_adjust", target=self.isp_a.slug).exists()
        )

        self.client.post(
            reverse("platform:sms_tenant_action", args=[self.isp_a.id]),
            {"action": "comp", "reason": "Outage goodwill"},
        )
        row.refresh_from_db()
        self.assertTrue(row.comped)
        self.assertTrue(PlatformAuditLog.objects.filter(action="sms.comp").exists())

    def test_suspend_requires_reason_and_owner(self):
        self.client.force_login(self.finance)
        response = self.client.post(
            reverse("platform:isp_suspend", args=[self.isp_a.id]),
            {"action": "suspend", "reason": "Non-payment after warnings"},
        )
        self.assertEqual(response.status_code, 404)
        self.isp_a.refresh_from_db()
        self.assertEqual(self.isp_a.status, "active")

        self.client.force_login(self.owner)
        self.client.post(
            reverse("platform:isp_suspend", args=[self.isp_a.id]), {"action": "suspend"}
        )
        self.isp_a.refresh_from_db()
        self.assertEqual(self.isp_a.status, "active")

        self.client.post(
            reverse("platform:isp_suspend", args=[self.isp_a.id]),
            {"action": "suspend", "reason": "Non-payment after warnings"},
        )
        self.isp_a.refresh_from_db()
        self.assertEqual(self.isp_a.status, "suspended")
        self.assertTrue(PlatformAuditLog.objects.filter(action="isp.suspend").exists())


class PlatformSupportTests(TestCase):
    def setUp(self):
        self.isp = Isp.objects.create(name="Alpha Net", slug="alpha-net")
        self.isp_user = make_isp_user(self.isp, "alpha-owner")
        self.owner = make_platform_user("powner", superuser=True)
        with mock.patch("apps.helpdesk.services.send_raw"):
            self.ticket = create_ticket(
                isp=self.isp, requester=self.isp_user, subject="Router down",
                category="routers", message="The main router is offline.",
            )

    def test_platform_reply_shows_on_isp_side_and_internal_note_does_not(self):
        self.client.force_login(self.owner)
        with mock.patch("apps.helpdesk.services.send_raw") as mail:
            response = self.client.post(
                reverse("platform:support_reply", args=[self.ticket.id]),
                {"body": "We can see the router; please check the power cable.", "outcome": "send"},
            )
        self.assertEqual(response.status_code, 302)
        self.assertTrue(mail.called, "ISP should be emailed about the reply")

        self.client.force_login(self.isp_user)
        response = self.client.get(reverse("panel:help_ticket", args=[self.ticket.id]))
        self.assertEqual(response.status_code, 200)
        self.assertContains(response, "please check the power cable")

        self.client.force_login(self.owner)
        self.client.post(
            reverse("platform:support_reply", args=[self.ticket.id]),
            {"body": "INTERNAL-DIAGNOSTIC-ONLY", "internal": "on"},
        )
        self.client.force_login(self.isp_user)
        response = self.client.get(reverse("panel:help_ticket", args=[self.ticket.id]))
        self.assertNotContains(response, "INTERNAL-DIAGNOSTIC-ONLY")

    def test_send_and_close_closes_ticket(self):
        self.client.force_login(self.owner)
        with mock.patch("apps.helpdesk.services.send_raw"):
            self.client.post(
                reverse("platform:support_reply", args=[self.ticket.id]),
                {"body": "Fixed by rebooting the router.", "outcome": "close"},
            )
        self.ticket.refresh_from_db()
        self.assertEqual(self.ticket.status, "closed")

    def test_priority_update(self):
        self.client.force_login(self.owner)
        self.client.post(
            reverse("platform:support_update", args=[self.ticket.id]),
            {"status": "open", "priority": "urgent"},
        )
        self.ticket.refresh_from_db()
        self.assertEqual(self.ticket.priority, "urgent")

    def test_view_as_is_read_only_and_expires(self):
        self.client.force_login(self.owner)
        response = self.client.post(
            reverse("platform:support_view_as", args=[self.ticket.id]),
            {"reason": "Checking the router screen raised in this ticket"},
        )
        self.assertRedirects(response, "/admin/", fetch_redirect_response=False)

        response = self.client.get("/admin/")
        self.assertEqual(response.status_code, 200)
        self.assertContains(response, "Read-only support view")

        # A state-changing request inside the support view is refused.
        response = self.client.post(reverse("panel:help_ticket_close", args=[self.ticket.id]))
        self.assertEqual(response.status_code, 403)
        self.ticket.refresh_from_db()
        self.assertNotEqual(self.ticket.status, "closed")

        # After expiry the support view is gone.
        session = SupportSession.objects.order_by("-created_at").first()
        SupportSession.objects.filter(pk=session.pk).update(
            expires_at=timezone.now() - timedelta(minutes=1)
        )
        response = self.client.get("/admin/")
        self.assertRedirects(response, "/platform/", fetch_redirect_response=False)
        self.assertNotIn("support_view", self.client.session)

    def test_all_console_pages_render_for_owner(self):
        from apps.assistant.models import AIConversation, AIMessage

        conversation = AIConversation.objects.create(isp=self.isp, user=self.isp_user, title="Router help")
        AIMessage.objects.create(conversation=conversation, role="user", body="How do I reboot?")
        self.client.force_login(self.owner)
        urls = [
            reverse("platform:dashboard"),
            reverse("platform:support"),
            reverse("platform:support_ticket", args=[self.ticket.id]),
            reverse("platform:isps"),
            reverse("platform:isp_detail", args=[self.isp.id]),
            reverse("platform:addons"),
            reverse("platform:sms"),
            reverse("platform:sms_logs"),
            reverse("platform:wallets"),
            reverse("platform:providers"),
            reverse("platform:health"),
            reverse("platform:payments"),
            reverse("platform:users"),
            reverse("platform:audit"),
            reverse("platform:enquiries"),
            reverse("platform:ai"),
            reverse("platform:ai_conversations"),
            reverse("platform:ai_conversation", args=[conversation.id]),
            reverse("platform:ai_feedback"),
        ]
        for url in urls:
            with self.subTest(url=url):
                self.assertEqual(self.client.get(url).status_code, 200)

    def test_view_as_requires_reason(self):
        self.client.force_login(self.owner)
        self.client.post(
            reverse("platform:support_view_as", args=[self.ticket.id]), {"reason": "x"}
        )
        self.assertFalse(SupportSession.objects.exists())


class PlatformSMSProviderTests(TestCase):
    def setUp(self):
        self.owner = make_platform_user("powner", superuser=True)
        self.support = make_platform_user("psupport", role="support")

    def test_save_mobitech_provider_is_audited_and_key_never_rendered(self):
        from apps.addons.models import PlatformSMSConfig

        self.client.force_login(self.owner)
        response = self.client.post(
            reverse("platform:sms_platform_provider"),
            {
                "provider": "mobitech",
                "sender_id": "PINGOTA",
                "api_key": "platform-secret-key",
                "enabled": "on",
                "reason": "Switch platform sends to Mobitech",
            },
        )
        self.assertEqual(response.status_code, 302)
        config = PlatformSMSConfig.objects.get()
        self.assertEqual(config.provider, "mobitech")
        self.assertTrue(config.enabled)
        self.assertEqual(config.get_api_key(), "platform-secret-key")
        self.assertNotEqual(config.api_key, "platform-secret-key")
        audit = PlatformAuditLog.objects.get(action="sms.platform_provider")
        self.assertNotIn("platform-secret-key", audit.detail)
        with mock.patch("apps.addons.providers.MobitechProvider.balance", return_value="12 units"):
            page = self.client.get(reverse("platform:sms"))
        self.assertContains(page, "Platform provider")
        self.assertContains(page, "12 units")
        self.assertNotContains(page, "platform-secret-key")

    def test_support_role_cannot_save_platform_provider(self):
        from apps.addons.models import PlatformSMSConfig

        self.client.force_login(self.support)
        response = self.client.post(
            reverse("platform:sms_platform_provider"),
            {
                "provider": "mobitech",
                "api_key": "platform-secret-key",
                "enabled": "on",
                "reason": "Switch platform sends to Mobitech",
            },
        )
        self.assertEqual(response.status_code, 404)
        self.assertFalse(PlatformSMSConfig.objects.exists())

    def test_provider_test_send_masks_the_phone_in_the_audit(self):
        from apps.addons.models import PlatformSMSConfig
        from apps.addons.providers import ProviderSendResult

        config = PlatformSMSConfig.objects.create(
            provider="mobitech", sender_id="PINGOTA", enabled=True
        )
        config.set_api_key("platform-secret-key")
        config.save()
        self.client.force_login(self.owner)
        with mock.patch(
            "apps.addons.providers.MobitechProvider.send",
            return_value=ProviderSendResult(ok=True, message="accepted", provider="mobitech"),
        ):
            response = self.client.post(
                reverse("platform:sms_platform_provider_test"), {"phone": "0712 345 678"}
            )
        self.assertEqual(response.status_code, 302)
        config.refresh_from_db()
        self.assertTrue(config.last_test_ok)
        audit = PlatformAuditLog.objects.get(action="sms.platform_provider_test")
        self.assertIn("25471****678", audit.detail)
        self.assertNotIn("254712345678", audit.detail)
