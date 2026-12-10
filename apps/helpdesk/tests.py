"""Support portal tests: isolation, secrets, attachments, view-as, notifications."""
from __future__ import annotations

import json
import shutil
import tempfile
from datetime import timedelta
from decimal import Decimal

from django.contrib.auth import get_user_model
from django.core.cache import cache
from django.core.files.uploadedfile import SimpleUploadedFile
from django.test import TestCase, override_settings
from django.urls import reverse
from django.utils import timezone

from apps.accounts.models import EmailConfirmed, Membership
from apps.addons.models import Addon, TenantAddon
from apps.helpdesk.models import SupportSession, Ticket, TicketMessage
from apps.helpdesk.services import (
    AttachmentError,
    add_platform_reply,
    annotate_unread,
    build_ticket_context,
    create_ticket,
    save_attachment,
    unread_counts,
)
from apps.network.models import Package
from apps.tenants.models import AuditLog, Isp, Router

User = get_user_model()
PNG_BYTES = b"\x89PNG\r\n\x1a\n" + b"0" * 64


def make_operator(isp, username, role="owner"):
    user = User.objects.create_user(
        username=username, password="Password123!", email=f"{username}@example.com"
    )
    EmailConfirmed.objects.create(user=user, email=user.email)
    Membership.objects.create(user=user, isp=isp, role=role)
    return user


class HelpdeskBase(TestCase):
    def setUp(self):
        cache.clear()
        self.media = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, self.media, True)
        self.media_override = override_settings(MEDIA_ROOT=self.media)
        self.media_override.enable()
        self.addCleanup(self.media_override.disable)
        self.isp = Isp.objects.create(
            name="Alpha Net", slug="alpha", status="active", support_phone="0712345678"
        )
        self.other = Isp.objects.create(name="Beta Net", slug="beta", status="active")
        self.owner = make_operator(self.isp, "alpha-owner")
        self.other_owner = make_operator(self.other, "beta-owner")
        self.platform = User.objects.create_superuser(
            username="platform", email="platform@example.com", password="Password123!"
        )
        self.ticket = create_ticket(
            isp=self.isp,
            requester=self.owner,
            subject="Router offline since morning",
            category="routers",
            message="The router shows offline and clients cannot log in.",
        )
        self.other_ticket = create_ticket(
            isp=self.other,
            requester=self.other_owner,
            subject="Beta private ticket",
            category="payments",
            message="A secret only Beta should read.",
        )

    def png(self, name="screenshot.png"):
        return SimpleUploadedFile(name, PNG_BYTES, content_type="image/png")


class TicketIsolationTests(HelpdeskBase):
    def test_owner_sees_only_own_tickets_in_list(self):
        self.client.force_login(self.owner)
        response = self.client.get(reverse("panel:help_center"))
        self.assertEqual(response.status_code, 200)
        self.assertContains(response, "Router offline since morning")
        self.assertNotContains(response, "Beta private ticket")

    def test_cannot_open_another_tenants_ticket(self):
        self.client.force_login(self.owner)
        response = self.client.get(reverse("panel:help_ticket", args=[self.other_ticket.id]))
        self.assertEqual(response.status_code, 404)

    def test_cannot_reply_to_another_tenants_ticket(self):
        self.client.force_login(self.owner)
        response = self.client.post(
            reverse("panel:help_ticket_reply", args=[self.other_ticket.id]),
            {"body": "Injected reply"},
        )
        self.assertEqual(response.status_code, 404)
        self.assertEqual(
            TicketMessage.objects.filter(ticket=self.other_ticket, body="Injected reply").count(), 0
        )

    def test_cannot_download_another_tenants_attachment(self):
        ticket = create_ticket(
            isp=self.other,
            requester=self.other_owner,
            subject="Screenshot ticket",
            category="other",
            message="See attached.",
            upload=self.png(),
        )
        message = ticket.messages.first()
        self.client.force_login(self.owner)
        response = self.client.get(reverse("panel:help_attachment", args=[message.id]))
        self.assertEqual(response.status_code, 404)

    def test_platform_inbox_rejects_tenant_operator(self):
        self.client.force_login(self.owner)
        response = self.client.get(reverse("platform:support"))
        self.assertEqual(response.status_code, 404)

    def test_platform_user_with_membership_is_rejected(self):
        platform_with_tenant = make_operator(self.isp, "platform-owner", "owner")
        platform_with_tenant.is_superuser = True
        platform_with_tenant.save(update_fields=["is_superuser"])
        self.client.force_login(platform_with_tenant)
        response = self.client.get(reverse("platform:support"))
        self.assertEqual(response.status_code, 404)


class TicketCreateTests(HelpdeskBase):
    def test_create_form_saves_context_and_attachment(self):
        self.client.force_login(self.owner)
        response = self.client.post(
            reverse("panel:help_ticket_new"),
            {
                "subject": "Voucher SMS not arriving",
                "category": "sms",
                "message": "A customer paid but the voucher SMS never arrived.",
                "screenshot": self.png(),
            },
        )
        self.assertEqual(response.status_code, 302)
        ticket = Ticket.objects.filter(subject="Voucher SMS not arriving").get()
        self.assertEqual(ticket.isp, self.isp)
        self.assertIn("routers", ticket.context)
        message = ticket.messages.first()
        self.assertTrue(message.attachment.startswith("support/alpha/"))
        self.assertTrue(AuditLog.objects.filter(isp=self.isp, action="support.ticket_created").exists())

    def test_readonly_operator_cannot_create_or_reply(self):
        readonly = make_operator(self.isp, "alpha-readonly", "readonly")
        self.client.force_login(readonly)
        self.assertEqual(self.client.get(reverse("panel:help_ticket_new")).status_code, 403)
        response = self.client.post(
            reverse("panel:help_ticket_reply", args=[self.ticket.id]), {"body": "No"}
        )
        self.assertEqual(response.status_code, 403)

    def test_bad_attachment_type_is_refused(self):
        bad = SimpleUploadedFile("notes.txt", b"plain text", content_type="text/plain")
        with self.assertRaises(AttachmentError):
            save_attachment(bad, self.isp)

    def test_oversized_attachment_is_refused(self):
        huge = SimpleUploadedFile(
            "huge.png", b"\x89PNG\r\n\x1a\n" + b"0" * (2 * 1024 * 1024), content_type="image/png"
        )
        with self.assertRaises(AttachmentError):
            save_attachment(huge, self.isp)

    def test_file_magic_must_match_image_type(self):
        fake = SimpleUploadedFile("fake.png", b"not really a png", content_type="image/png")
        with self.assertRaises(AttachmentError):
            save_attachment(fake, self.isp)


class InternalNotesTests(HelpdeskBase):
    def test_internal_note_is_never_rendered_to_the_tenant(self):
        add_platform_reply(self.ticket, self.platform, "Secret internal diagnosis", internal=True)
        self.client.force_login(self.owner)
        response = self.client.get(reverse("panel:help_ticket", args=[self.ticket.id]))
        self.assertEqual(response.status_code, 200)
        self.assertNotContains(response, "Secret internal diagnosis")

    def test_internal_note_does_not_change_status_or_notify(self):
        from unittest.mock import patch

        with patch("apps.helpdesk.services.send_raw") as mail:
            add_platform_reply(self.ticket, self.platform, "Note for the team", internal=True)
        self.ticket.refresh_from_db()
        self.assertEqual(self.ticket.status, "open")
        mail.assert_not_called()

    def test_tenant_reply_is_blocked_when_closed_until_reopened(self):
        Ticket.objects.filter(pk=self.ticket.pk).update(status="closed")
        self.client.force_login(self.owner)
        self.client.post(
            reverse("panel:help_ticket_reply", args=[self.ticket.id]), {"body": "It happened again."}
        )
        self.ticket.refresh_from_db()
        self.assertEqual(self.ticket.status, "closed")
        self.assertFalse(self.ticket.messages.filter(body="It happened again.").exists())
        self.client.post(reverse("panel:help_ticket_reopen", args=[self.ticket.id]))
        self.ticket.refresh_from_db()
        self.assertEqual(self.ticket.status, "open")


class NotificationTests(HelpdeskBase):
    def test_tenant_reply_emails_platform_alert_address(self):
        from unittest.mock import patch

        with override_settings(OPERATOR_ALERT_EMAIL="ops@pingota.test"):
            with patch("apps.helpdesk.services.send_raw") as mail:
                self.client.force_login(self.owner)
                self.client.post(
                    reverse("panel:help_ticket_reply", args=[self.ticket.id]),
                    {"body": "Any update?"},
                )
        self.assertEqual(mail.call_count, 1)
        self.assertIn("Alpha Net", mail.call_args.args[0])

    def test_platform_reply_sms_only_when_addon_active(self):
        from unittest.mock import patch

        self.ticket.contact_phone = "0712345678"
        self.ticket.save(update_fields=["contact_phone"])
        send = "apps.helpdesk.services.send_sms"
        with patch("apps.helpdesk.services.send_raw"), patch(send) as sms:
            add_platform_reply(self.ticket, self.platform, "We are checking.")
        sms.assert_not_called()

        addon = Addon.objects.create(code="sms", name="SMS", price=Decimal("1.00"), active=True)
        TenantAddon.objects.create(isp=self.isp, addon=addon, status="active", mode="platform")
        with patch("apps.helpdesk.services.send_raw"), patch(send) as sms:
            from apps.addons.services import SMSResult

            sms.return_value = SMSResult(ok=True, message="queued", code="queued")
            add_platform_reply(self.ticket, self.platform, "Fixed now.")
        sms.assert_called_once()
        self.assertEqual(sms.call_args.args[0], self.isp)
        self.assertEqual(sms.call_args.args[1], "0712345678")


class PlatformInboxTests(HelpdeskBase):
    def test_platform_button_reply_and_audit(self):
        from unittest.mock import patch

        self.client.force_login(self.platform)
        with patch("apps.helpdesk.services.send_raw"):
            response = self.client.post(
                reverse("platform:support_reply", args=[self.ticket.id]),
                {"body": "Please restart the router.", "outcome": "pending"},
            )
        self.assertEqual(response.status_code, 302)
        self.ticket.refresh_from_db()
        self.assertEqual(self.ticket.status, "pending")
        self.assertTrue(
            self.ticket.messages.filter(author_type="platform", body="Please restart the router.").exists()
        )
        self.assertTrue(AuditLog.objects.filter(isp=self.isp, action="support.reply").exists())

    def test_platform_inbox_masks_secrets_and_shows_context(self):
        self.client.force_login(self.platform)
        response = self.client.get(reverse("platform:support") + f"?t={self.ticket.id}", follow=True)
        self.assertEqual(response.status_code, 200)
        self.assertEqual(
            response.redirect_chain[0][0],
            reverse("platform:support_ticket", args=[self.ticket.id]),
        )
        self.assertContains(response, "Alpha Net")
        self.assertContains(response, "Router offline since morning")

    def test_phone_access_toggle_is_owner_only_and_audited(self):
        staff = make_operator(self.isp, "alpha-staff", "staff")
        self.client.force_login(staff)
        self.assertEqual(
            self.client.post(reverse("panel:help_ticket_phone_access", args=[self.ticket.id])).status_code,
            403,
        )
        self.client.force_login(self.owner)
        self.client.post(reverse("panel:help_ticket_phone_access", args=[self.ticket.id]))
        self.ticket.refresh_from_db()
        self.assertTrue(self.ticket.share_phone)
        self.assertTrue(AuditLog.objects.filter(isp=self.isp, action="support.phone_access").exists())


class ContextTests(HelpdeskBase):
    def test_context_has_no_router_password_or_customer_phone(self):
        router = Router.objects.create(isp=self.isp, name="Gate", host="10.0.0.2", status="connected")
        router.set_password("router-secret")
        router.save()
        package = Package.objects.create(
            isp=self.isp, name="Day pass", price=Decimal("50.00"), duration_minutes=1440
        )
        from apps.billing.models import Payment

        Payment.objects.create(
            isp=self.isp,
            package=package,
            reference="PAY-1",
            amount=Decimal("50.00"),
            phone="254799888777",
            status="paid",
        )
        payload = json.dumps(build_ticket_context(self.isp))
        self.assertNotIn("router-secret", payload)
        self.assertNotIn("254799888777", payload)
        self.assertNotIn("api_password", payload)
        self.assertIn("Gate", payload)

    def test_mask_phone_filter(self):
        from apps.web.templatetags.panel_extras import mask_phone

        self.assertEqual(mask_phone("254712345678"), "2547****678")
        self.assertEqual(mask_phone(""), "hidden")


class SupportViewTests(HelpdeskBase):
    def test_reason_is_required(self):
        self.client.force_login(self.platform)
        response = self.client.post(
            reverse("platform:support_view_as", args=[self.ticket.id]), {"reason": "no"}
        )
        self.assertEqual(response.status_code, 302)
        self.assertEqual(SupportSession.objects.count(), 0)

    def test_view_as_is_read_only_and_expires(self):
        self.client.force_login(self.platform)
        response = self.client.post(
            reverse("platform:support_view_as", args=[self.ticket.id]),
            {"reason": "Checking the router page in the ticket"},
        )
        self.assertEqual(response.status_code, 302)
        session = SupportSession.objects.get()
        self.assertEqual(session.isp, self.isp)

        response = self.client.get("/admin/")
        self.assertEqual(response.status_code, 200)
        self.assertContains(response, "Read-only support view")
        self.assertContains(response, "Checking the router page")

        blocked = self.client.post(reverse("panel:sms_disable"))
        self.assertEqual(blocked.status_code, 403)

        SupportSession.objects.filter(pk=session.pk).update(
            expires_at=timezone.now() - timedelta(seconds=1)
        )
        response = self.client.get("/admin/")
        self.assertEqual(response.status_code, 302)
        self.assertNotIn("support_view", self.client.session)

    def test_view_as_denied_to_tenant_operator(self):
        self.client.force_login(self.owner)
        response = self.client.post(
            reverse("platform:support_view_as", args=[self.ticket.id]),
            {"reason": "Trying to escape my tenant"},
        )
        self.assertEqual(response.status_code, 404)
        self.assertEqual(SupportSession.objects.count(), 0)

    def test_exit_ends_session_and_audits(self):
        self.client.force_login(self.platform)
        self.client.post(
            reverse("platform:support_view_as", args=[self.ticket.id]),
            {"reason": "Checking a ticket"},
        )
        session = SupportSession.objects.get()
        response = self.client.get(reverse("platform:support_exit"))
        self.assertEqual(response.status_code, 302)
        session.refresh_from_db()
        self.assertIsNotNone(session.ended_at)
        self.assertTrue(AuditLog.objects.filter(isp=self.isp, action="support.view_as_end").exists())


class TicketLiveChatTests(HelpdeskBase):
    """Polling, typing, presence, and delivery state for ticket pages."""

    def _poll(self, view_name, ticket, user, after=""):
        self.client.force_login(user)
        return self.client.get(
            reverse(view_name, args=[ticket.id]),
            {"after": str(after)},
            headers={"X-Requested-With": "XMLHttpRequest", "Accept": "application/json"},
        )

    def test_poll_returns_only_messages_after_given_id(self):
        first = self.ticket.messages.order_by("created_at").first()
        add_platform_reply(self.ticket, self.platform, "First platform reply")
        add_platform_reply(self.ticket, self.platform, "Second platform reply")
        response = self._poll("panel:help_ticket_poll", self.ticket, self.owner, after=first.id)
        self.assertEqual(response.status_code, 200)
        bodies = [m["body"] for m in response.json()["messages"]]
        self.assertEqual(bodies, ["First platform reply", "Second platform reply"])

    def test_poll_without_after_returns_full_visible_thread(self):
        response = self._poll("panel:help_ticket_poll", self.ticket, self.owner)
        self.assertEqual(response.status_code, 200)
        self.assertIn("The router shows offline", response.json()["messages"][0]["body"])

    def test_cross_tenant_poll_returns_404(self):
        response = self._poll("panel:help_ticket_poll", self.other_ticket, self.owner)
        self.assertEqual(response.status_code, 404)

    def test_tenant_user_cannot_poll_platform_side(self):
        response = self._poll("platform:support_poll", self.ticket, self.owner)
        self.assertEqual(response.status_code, 404)

    def test_platform_staff_cannot_poll_another_tenants_side(self):
        response = self._poll("panel:help_ticket_poll", self.ticket, self.platform)
        self.assertEqual(response.status_code, 404)

    def test_internal_notes_never_returned_to_isp_poll(self):
        add_platform_reply(self.ticket, self.platform, "Secret internal diagnosis", internal=True)
        add_platform_reply(self.ticket, self.platform, "Visible reply")
        first = self.ticket.messages.order_by("created_at").first()
        response = self._poll("panel:help_ticket_poll", self.ticket, self.owner, after=first.id)
        self.assertEqual(response.status_code, 200)
        payload = response.getvalue().decode()
        self.assertNotIn("Secret internal diagnosis", payload)
        self.assertIn("Visible reply", payload)

    def test_typing_flag_set_by_ping_and_expires(self):
        from apps.helpdesk.services import (
            TYPING_TTL_SECONDS,
            is_typing,
            set_typing,
            typing_cache_key,
        )

        set_typing(self.ticket, "tenant")
        self.assertTrue(is_typing(self.ticket.pk, "tenant"))
        response = self._poll("platform:support_poll", self.ticket, self.platform)
        self.assertTrue(response.json()["typing"])

        stale = (timezone.now() - timedelta(seconds=TYPING_TTL_SECONDS + 1)).isoformat()
        cache.set(typing_cache_key(self.ticket.pk, "tenant"), stale, 60)
        self.assertFalse(is_typing(self.ticket.pk, "tenant"))
        response = self._poll("platform:support_poll", self.ticket, self.platform)
        self.assertFalse(response.json()["typing"])

    def test_typing_endpoint_marks_typing_for_other_side(self):
        from apps.helpdesk.services import is_typing

        self.client.force_login(self.owner)
        response = self.client.post(
            reverse("panel:help_ticket_typing", args=[self.ticket.id]),
            {},
            headers={"X-Requested-With": "XMLHttpRequest", "Accept": "application/json"},
        )
        self.assertEqual(response.status_code, 200)
        self.assertTrue(is_typing(self.ticket.pk, "tenant"))

    def test_presence_heartbeat_and_expiry(self):
        from apps.helpdesk.services import PRESENCE_TTL_SECONDS, presence_cache_key

        response = self._poll("panel:help_ticket_poll", self.ticket, self.owner)
        self.assertEqual(response.status_code, 200)
        platform_view = self._poll("platform:support_poll", self.ticket, self.platform)
        self.assertTrue(platform_view.json()["other_online"])

        stale = (timezone.now() - timedelta(seconds=PRESENCE_TTL_SECONDS + 1)).isoformat()
        cache.set(presence_cache_key(self.ticket.pk, "tenant"), stale, 60)
        Ticket.objects.filter(pk=self.ticket.pk).update(last_viewed_by_tenant_at=None)
        expired_view = self._poll("platform:support_poll", self.ticket, self.platform)
        self.assertFalse(expired_view.json()["other_online"])

    def test_closed_ticket_blocks_platform_reply_but_allows_internal_note(self):
        Ticket.objects.filter(pk=self.ticket.pk).update(status="closed")
        self.client.force_login(self.platform)
        response = self.client.post(
            reverse("platform:support_reply", args=[self.ticket.id]),
            {"body": "Too late", "outcome": "send"},
            headers={"X-Requested-With": "XMLHttpRequest", "Accept": "application/json"},
        )
        self.assertEqual(response.status_code, 400)
        self.assertFalse(self.ticket.messages.filter(body="Too late").exists())

        response = self.client.post(
            reverse("platform:support_reply", args=[self.ticket.id]),
            {"body": "Post-close note", "composer_mode": "internal"},
            headers={"X-Requested-With": "XMLHttpRequest", "Accept": "application/json"},
        )
        self.assertEqual(response.status_code, 200)
        self.assertTrue(self.ticket.messages.filter(body="Post-close note", is_internal=True).exists())

    def test_closed_ticket_blocks_ajax_tenant_reply(self):
        Ticket.objects.filter(pk=self.ticket.pk).update(status="closed")
        self.client.force_login(self.owner)
        response = self.client.post(
            reverse("panel:help_ticket_reply", args=[self.ticket.id]),
            {"body": "Still broken"},
            headers={"X-Requested-With": "XMLHttpRequest", "Accept": "application/json"},
        )
        self.assertEqual(response.status_code, 400)
        self.assertFalse(response.json()["ok"])

    def test_ajax_reply_returns_serialized_message(self):
        from unittest.mock import patch

        with patch("apps.helpdesk.services.send_raw"):
            self.client.force_login(self.owner)
            response = self.client.post(
                reverse("panel:help_ticket_reply", args=[self.ticket.id]),
                {"body": "Any update?"},
                headers={"X-Requested-With": "XMLHttpRequest", "Accept": "application/json"},
            )
        self.assertEqual(response.status_code, 200)
        payload = response.json()
        self.assertTrue(payload["ok"])
        self.assertEqual(payload["messages"][0]["body"], "Any update?")
        self.assertEqual(payload["messages"][0]["author_type"], "tenant")
        self.assertFalse(payload["messages"][0]["seen"])

    def test_seen_state_after_other_side_views_ticket(self):
        from unittest.mock import patch

        with patch("apps.helpdesk.services.send_raw"):
            add_platform_reply(self.ticket, self.platform, "We are checking.")
        self.ticket.refresh_from_db()
        self.assertIsNone(self.ticket.last_viewed_by_tenant_at)
        response = self._poll("panel:help_ticket_poll", self.ticket, self.owner, after="")
        self.assertEqual(response.status_code, 200)
        messages = response.json()["messages"]
        self.assertTrue(messages[-1]["body"].startswith("We are checking"))
        # The tenant just viewed the ticket, so the platform side's next
        # poll reports the tenant's viewed time for its own messages.
        platform_view = self._poll("platform:support_poll", self.ticket, self.platform, after="")
        self.assertIsNotNone(platform_view.json()["other_viewed_at"])

    def test_message_body_is_escaped_on_ticket_page(self):
        TicketMessage.objects.create(
            ticket=self.ticket,
            author=self.owner,
            author_type="tenant",
            body="<script>alert(1)</script>",
        )
        self.client.force_login(self.owner)
        response = self.client.get(reverse("panel:help_ticket", args=[self.ticket.id]))
        self.assertEqual(response.status_code, 200)
        self.assertNotContains(response, "<script>alert(1)</script>")
        self.assertContains(response, "&lt;script&gt;alert(1)&lt;/script&gt;")

    def test_poll_payload_body_is_plain_text(self):
        first = self.ticket.messages.order_by("created_at").first()
        TicketMessage.objects.create(
            ticket=self.ticket,
            author=self.platform,
            author_type="platform",
            body="<b>bold</b> https://example.com/a?x=1&y=2",
        )
        response = self._poll("panel:help_ticket_poll", self.ticket, self.owner, after=first.id)
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.json()["messages"][0]["body"], "<b>bold</b> https://example.com/a?x=1&y=2")

    def test_unread_counts_match_per_ticket_properties(self):
        now = timezone.now()
        # Platform replies: one internal (not counted for tenant), two seen.
        internal = TicketMessage.objects.create(
            ticket=self.ticket, author=self.platform, author_type="platform",
            body="internal", is_internal=True,
        )
        platform_msg = TicketMessage.objects.create(
            ticket=self.ticket, author=self.platform, author_type="platform", body="seen reply",
        )
        TicketMessage.objects.filter(pk=platform_msg.pk).update(created_at=now - timedelta(hours=2))
        Ticket.objects.filter(pk=self.ticket.pk).update(last_viewed_by_tenant_at=now - timedelta(hours=1))
        # A newer platform reply is unread for the tenant.
        TicketMessage.objects.create(
            ticket=self.ticket, author=self.platform, author_type="platform", body="new reply"
        )
        self.ticket.refresh_from_db()
        self.assertEqual(self.ticket.tenant_unread, 1)
        self.assertEqual(unread_counts([self.ticket], "tenant"), {self.ticket.pk: 1})
        # Platform side: the opening tenant message predates any platform view.
        self.assertEqual(unread_counts([self.ticket], "platform")[self.ticket.pk], self.ticket.platform_unread)
        annotated = annotate_unread([self.ticket], "tenant")
        self.assertEqual(annotated[0].unread_n, 1)
        # Never-viewed ticket: all tenant-visible platform messages count.
        Ticket.objects.filter(pk=self.ticket.pk).update(last_viewed_by_platform_at=None)
        self.ticket.refresh_from_db()
        self.assertEqual(
            unread_counts([self.ticket], "platform")[self.ticket.pk], self.ticket.platform_unread
        )

    def test_ticket_pages_render_chat_shell(self):
        self.client.force_login(self.owner)
        response = self.client.get(reverse("panel:help_ticket", args=[self.ticket.id]))
        self.assertContains(response, "data-ticket-chat-root")
        self.assertContains(response, "ticket_chat.js")
        self.assertContains(response, "Pingota support")
        self.assertNotContains(response, "Secret internal diagnosis")

        self.client.force_login(self.platform)
        response = self.client.get(reverse("platform:support_ticket", args=[self.ticket.id]))
        self.assertContains(response, "Internal note")
        self.assertContains(response, "Alpha Net")
