"""Platform announcements: targeting, panel banner/bell, delivery, audit."""
from __future__ import annotations

from datetime import timedelta
from unittest import mock

from django.contrib.auth import get_user_model
from django.test import TestCase
from django.urls import reverse
from django.utils import timezone

from apps.accounts.models import Membership
from apps.helpdesk import announcement_services
from apps.helpdesk.models import Announcement, AnnouncementDelivery, AnnouncementRead
from apps.tenants.models import Isp, PlatformAuditLog

NOW = timezone.now()


def make_isp(slug, plan="standard", **overrides):
    fields = {"name": slug.replace("-", " ").title(), "slug": slug, "phone": "0712000000", "plan": plan}
    fields.update(overrides)
    return Isp.objects.create(**fields)


def user_for(isp, email, role="owner"):
    user = get_user_model().objects.create_user(username=email, email=email, password="pw-123456")
    Membership.objects.create(user=user, isp=isp, role=role)
    return user


def announcement(title="Notice", **overrides):
    fields = {
        "title": title,
        "body": "Body text for operators.",
        "status": "published",
        "starts_at": NOW - timedelta(hours=1),
    }
    fields.update(overrides)
    return Announcement.objects.create(**fields)


class PanelAnnouncementTests(TestCase):
    def setUp(self):
        self.alpha = make_isp("alpha-fibre", plan="standard")
        self.beta = make_isp("beta-fibre", plan="growth")
        self.alpha_owner = user_for(self.alpha, "owner-alpha@example.com")
        self.alpha_staff = user_for(self.alpha, "staff-alpha@example.com", role="staff")
        self.beta_owner = user_for(self.beta, "owner-beta@example.com")

    def test_selected_audience_only_reaches_targeted_isp(self):
        item = announcement("Alpha only notice")
        item.audience_type = "selected"
        item.save(update_fields=["audience_type"])
        item.audience_isps.add(self.alpha)

        self.client.force_login(self.alpha_owner)
        self.assertContains(self.client.get(reverse("panel:overview")), "Alpha only notice")
        self.client.force_login(self.beta_owner)
        self.assertNotContains(self.client.get(reverse("panel:overview")), "Alpha only notice")
        self.assertNotContains(self.client.get(reverse("panel:announcements")), "Alpha only notice")

    def test_plan_audience_and_all_audience(self):
        announcement("For every network")
        planned = announcement("Growth plan notice")
        planned.audience_type = "plan"
        planned.audience_plans = ["growth"]
        planned.save(update_fields=["audience_type", "audience_plans"])

        self.client.force_login(self.alpha_owner)
        page = self.client.get(reverse("panel:announcements"))
        self.assertContains(page, "For every network")
        self.assertNotContains(page, "Growth plan notice")

        self.client.force_login(self.beta_owner)
        page = self.client.get(reverse("panel:announcements"))
        self.assertContains(page, "For every network")
        self.assertContains(page, "Growth plan notice")

    def test_owners_only_filter(self):
        item = announcement("Owners only notice", owners_only=True)
        self.client.force_login(self.alpha_owner)
        self.assertContains(self.client.get(reverse("panel:announcements")), "Owners only notice")
        self.client.force_login(self.alpha_staff)
        self.assertNotContains(self.client.get(reverse("panel:announcements")), "Owners only notice")
        self.assertNotContains(self.client.get(reverse("panel:overview")), "Owners only notice")

    def test_schedule_windows_control_banner_and_unread(self):
        future = announcement("Future maintenance", starts_at=NOW + timedelta(hours=3))
        ended = announcement("Ended incident", ends_at=NOW - timedelta(minutes=5))
        live = announcement("Live notice")

        self.client.force_login(self.alpha_owner)
        overview = self.client.get(reverse("panel:overview"))
        self.assertContains(overview, "Live notice")
        self.assertNotContains(overview, "Future maintenance")
        self.assertNotContains(overview, "Ended incident")
        self.assertContains(overview, "1 unread")

        page = self.client.get(reverse("panel:announcements"))
        self.assertContains(page, "Future maintenance")
        self.assertContains(page, "Scheduled")
        self.assertContains(page, "Africa/Nairobi")
        self.assertTrue(future.is_active() is False)
        self.assertTrue(ended.is_active() is False)
        self.assertTrue(live.is_active())

    def test_dismiss_is_per_user_and_persistent(self):
        item = announcement("Dismissable notice")
        self.client.force_login(self.alpha_owner)
        self.client.post(reverse("panel:announcement_dismiss", args=[item.pk]))
        row = AnnouncementRead.objects.get(announcement=item, user=self.alpha_owner)
        self.assertIsNotNone(row.dismissed_at)
        self.assertIsNotNone(row.read_at)
        self.assertNotContains(self.client.get(reverse("panel:overview")), "Dismissable notice")

        # Another user at the same ISP still sees it.
        self.client.force_login(self.alpha_staff)
        self.assertContains(self.client.get(reverse("panel:overview")), "Dismissable notice")

    def test_critical_non_dismissible_cannot_be_dismissed(self):
        item = announcement("Critical outage", severity="critical", dismissible=False)
        self.client.force_login(self.alpha_owner)
        overview = self.client.get(reverse("panel:overview"))
        self.assertContains(overview, "Critical outage")
        self.assertNotContains(overview, f"/admin/announcements/{item.pk}/dismiss/")

        self.client.post(reverse("panel:announcement_dismiss", args=[item.pk]))
        row = AnnouncementRead.objects.filter(announcement=item, user=self.alpha_owner).first()
        self.assertTrue(row is None or row.dismissed_at is None)
        self.assertContains(self.client.get(reverse("panel:overview")), "Critical outage")

    def test_announcement_text_is_escaped(self):
        announcement(
            "<script>alert(1)</script>",
            body='<img src=x onerror="alert(2)">\nSecond line',
        )
        self.client.force_login(self.alpha_owner)
        page = self.client.get(reverse("panel:announcements"))
        self.assertContains(page, "&lt;script&gt;")
        self.assertNotContains(page, "<script>alert(1)</script>")
        self.assertNotContains(page, "<img src=x onerror=")
        self.assertContains(page, "Second line")

    def test_opening_announcements_page_marks_read(self):
        item = announcement("Read me notice")
        self.client.force_login(self.alpha_owner)
        self.client.get(reverse("panel:announcements"))
        row = AnnouncementRead.objects.get(announcement=item, user=self.alpha_owner)
        self.assertIsNotNone(row.read_at)
        overview = self.client.get(reverse("panel:overview"))
        self.assertNotContains(overview, "1 unread")


class PlatformAnnouncementTests(TestCase):
    def setUp(self):
        self.alpha = make_isp("alpha-fibre", support_phone="0712000000")
        self.alpha_owner = user_for(self.alpha, "owner-alpha@example.com")
        self.admin = get_user_model().objects.create_superuser(
            username="platform@example.com", email="platform@example.com", password="pw-123456"
        )
        self.client.force_login(self.admin)

    def form_data(self, **overrides):
        data = {
            "title": "Platform notice",
            "body": "Please note the maintenance window.",
            "type": "maintenance",
            "severity": "important",
            "audience_type": "selected",
            "audience_isps": [str(self.alpha.pk)],
            "audience_plans": [],
            "starts_at": "",
            "ends_at": "",
            "channel_in_app": "on",
            "channel_email": "on",
            "dismissible": "on",
        }
        data.update(overrides)
        return data

    def test_non_staff_gets_404(self):
        self.client.force_login(self.alpha_owner)
        self.assertEqual(self.client.get(reverse("platform:announcements")).status_code, 404)
        self.assertEqual(self.client.post(reverse("platform:announcement_create"), {}) .status_code, 404)

    def test_publish_queues_email_once_and_audits(self):
        with mock.patch("apps.helpdesk.announcement_services.send_raw", return_value=True) as send:
            response = self.client.post(
                reverse("platform:announcement_create"),
                self.form_data(intent="publish"),
            )
            self.assertEqual(response.status_code, 302)
            item = Announcement.objects.get(title="Platform notice")
            self.assertEqual(item.status, "published")
            announcement_services.drain_deliveries(limit=10)
            announcement_services.drain_deliveries(limit=10)
            self.assertEqual(send.call_count, 1)
        delivery = AnnouncementDelivery.objects.get(announcement=item, channel="email")
        self.assertEqual(delivery.status, "sent")
        self.assertEqual(delivery.recipient, "owner-alpha@example.com")
        self.assertTrue(PlatformAuditLog.objects.filter(action="announcement.publish").exists())

    def test_sms_requires_critical_and_sends_once_without_wallet(self):
        from apps.addons.models import SMSLog

        response = self.client.post(
            reverse("platform:announcement_create"),
            self.form_data(title="Normal sms", severity="normal", channel_sms="on", intent="publish"),
        )
        self.assertContains(response, "SMS is only for critical announcements")
        self.assertFalse(Announcement.objects.filter(title="Normal sms").exists())

        with mock.patch("apps.helpdesk.announcement_services.platform_send_sms", return_value=(True, "sent")) as sms:
            self.client.post(
                reverse("platform:announcement_create"),
                self.form_data(
                    title="Critical outage", severity="critical", type="incident",
                    channel_sms="on", channel_email="", intent="publish",
                ),
            )
            item = Announcement.objects.get(title="Critical outage")
            announcement_services.drain_deliveries(limit=10)
            announcement_services.drain_deliveries(limit=10)
            self.assertEqual(sms.call_count, 1)
        self.assertEqual(AnnouncementDelivery.objects.get(announcement=item, channel="sms").status, "sent")
        self.assertFalse(SMSLog.objects.filter(isp=self.alpha).exists())

    def test_email_optout_skips_non_critical_only(self):
        self.alpha.announcement_email_optout = True
        self.alpha.save(update_fields=["announcement_email_optout"])
        with mock.patch("apps.helpdesk.announcement_services.send_raw", return_value=True) as send:
            self.client.post(
                reverse("platform:announcement_create"),
                self.form_data(title="Opted out notice", intent="publish"),
            )
            item = Announcement.objects.get(title="Opted out notice")
            announcement_services.drain_deliveries(limit=10)
            send.assert_not_called()
        delivery = AnnouncementDelivery.objects.get(announcement=item, channel="email")
        self.assertEqual(delivery.status, "skipped")

    def test_duplicate_archive_and_edit_audit(self):
        item = announcement("Original notice", created_by=self.admin)
        self.client.post(reverse("platform:announcement_action", args=[item.pk]), {"action": "duplicate"})
        copy = Announcement.objects.get(title="Original notice (copy)")
        self.assertEqual(copy.status, "draft")

        self.client.post(
            reverse("platform:announcement_update", args=[item.pk]),
            self.form_data(title="Original notice edited", intent="save", channel_email=""),
        )
        item.refresh_from_db()
        self.assertIsNotNone(item.edited_at)

        self.client.post(reverse("platform:announcement_action", args=[item.pk]), {"action": "archive"})
        item.refresh_from_db()
        self.assertEqual(item.status, "archived")
        for action in ["announcement.duplicate", "announcement.edit", "announcement.archive"]:
            self.assertTrue(PlatformAuditLog.objects.filter(action=action).exists(), action)

        self.client.force_login(self.alpha_owner)
        self.assertContains(self.client.get(reverse("panel:announcements")), "Edited")
