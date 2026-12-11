"""Platform announcements: targeting, panel toasts, delivery, audit."""
from __future__ import annotations

from datetime import timedelta
from unittest import mock

from django.contrib.auth import get_user_model
from django.test import TestCase, override_settings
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
        self.beta = make_isp("beta-fibre", plan="trial")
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
        # There is no announcements page any more.
        self.assertEqual(self.client.get("/admin/announcements/").status_code, 404)

    def test_all_audience_reaches_every_isp(self):
        announcement("For every network")

        self.client.force_login(self.alpha_owner)
        self.assertContains(self.client.get(reverse("panel:overview")), "For every network")

        self.client.force_login(self.beta_owner)
        self.assertContains(self.client.get(reverse("panel:overview")), "For every network")

    def test_owners_only_filter(self):
        item = announcement("Owners only notice", owners_only=True)
        self.client.force_login(self.alpha_owner)
        self.assertContains(self.client.get(reverse("panel:overview")), "Owners only notice")
        self.client.force_login(self.alpha_staff)
        self.assertNotContains(self.client.get(reverse("panel:overview")), "Owners only notice")
        self.assertNotContains(self.client.get(reverse("panel:overview")), "Owners only notice")

    def test_schedule_windows_control_toasts(self):
        future = announcement("Future maintenance", starts_at=NOW + timedelta(hours=3))
        ended = announcement("Ended incident", ends_at=NOW - timedelta(minutes=5))
        live = announcement("Live notice")

        self.client.force_login(self.alpha_owner)
        overview = self.client.get(reverse("panel:overview"))
        self.assertContains(overview, "Live notice")
        self.assertContains(overview, "toast--announcement")
        self.assertNotContains(overview, "Future maintenance")
        self.assertNotContains(overview, "Ended incident")
        self.assertTrue(future.is_active() is False)
        self.assertTrue(ended.is_active() is False)
        self.assertTrue(live.is_active())

    def test_scheduled_announcement_toasts_once_its_window_opens(self):
        # Scheduled rows keep status="scheduled" forever; going live is an
        # effective-status calculation, so the toast query must admit them.
        announcement(
            "Timed feature notice", status="scheduled", starts_at=NOW + timedelta(hours=2),
            ends_at=NOW + timedelta(days=1),
        )
        due = announcement(
            "Due scheduled notice", status="scheduled", starts_at=NOW - timedelta(minutes=5),
            ends_at=NOW + timedelta(days=1),
        )
        self.client.force_login(self.alpha_owner)
        overview = self.client.get(reverse("panel:overview"))
        self.assertContains(overview, "Due scheduled notice")
        self.assertNotContains(overview, "Timed feature notice")
        self.assertTrue(due.is_active())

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
        self.assertContains(overview, 'data-announcement-dismiss="false"')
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
        page = self.client.get(reverse("panel:overview"))
        self.assertContains(page, "&lt;script&gt;")
        self.assertNotContains(page, "<script>alert(1)</script>")
        self.assertNotContains(page, "<img src=x onerror=")
        self.assertContains(page, "Second line")

    def test_announcement_toast_stays_until_dismissed(self):
        item = announcement("Read me notice")
        self.client.force_login(self.alpha_owner)
        # Showing the toast does not mark it read; dismissing it does.
        self.assertContains(self.client.get(reverse("panel:overview")), "toast--announcement")
        self.assertFalse(AnnouncementRead.objects.filter(announcement=item, user=self.alpha_owner).exists())
        self.client.post(
            reverse("panel:announcement_dismiss", args=[item.pk]),
            headers={"X-Requested-With": "XMLHttpRequest", "Accept": "application/json"},
        )
        row = AnnouncementRead.objects.get(announcement=item, user=self.alpha_owner)
        self.assertIsNotNone(row.read_at)
        self.assertIsNotNone(row.dismissed_at)
        self.assertNotContains(self.client.get(reverse("panel:overview")), "Read me notice")

    def test_removed_pages_are_not_linked_in_nav(self):
        self.client.force_login(self.alpha_owner)
        overview = self.client.get(reverse("panel:overview"))
        self.assertContains(overview, 'href="/admin/support/"')
        self.assertContains(overview, ">Customer chat</a>")
        # Help is not in the nav any more; the one remaining link to it is
        # the floating dock button.
        self.assertEqual(overview.content.decode("utf-8", "replace").count('href="/admin/help/"'), 1)
        self.assertNotContains(overview, 'href="/admin/announcements/"')
        self.assertNotContains(overview, 'href="/admin/sms/"')
        self.assertEqual(self.client.get("/admin/sms/").status_code, 404)

    def test_announcement_email_toggle_lives_on_settings(self):
        self.client.force_login(self.alpha_owner)
        page = self.client.get(reverse("panel:settings"))
        self.assertContains(page, "Stop non-critical announcement emails to this network")
        self.assertContains(page, reverse("panel:announcement_optout"))
        response = self.client.post(reverse("panel:announcement_optout"), {"email_optout": "on"})
        self.assertEqual(response.status_code, 302)
        self.assertEqual(response.url, reverse("panel:settings"))
        self.alpha.refresh_from_db()
        self.assertTrue(self.alpha.announcement_email_optout)

        self.client.force_login(self.alpha_staff)
        self.assertEqual(
            self.client.post(reverse("panel:announcement_optout"), {"email_optout": "on"}).status_code, 403
        )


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
        # The mailer receives the announcement title as its subject, which is
        # what lands in the notification log's subject column.
        self.assertEqual(send.call_args.args[0], "[Pingota] Platform notice")
        self.assertTrue(PlatformAuditLog.objects.filter(action="announcement.publish").exists())

    @override_settings(NOTIFICATION_LIMITS_ENABLED=True, NOTIFICATION_ISP_DAILY_LIMIT=200)
    def test_sms_allowed_for_any_severity_and_sends_once_without_wallet(self):
        from apps.addons.models import SMSLog

        from core import notifications

        with mock.patch("apps.helpdesk.announcement_services.platform_send_sms", return_value=(True, "sent")) as sms:
            self.client.post(
                reverse("platform:announcement_create"),
                self.form_data(title="Normal sms", severity="normal", channel_sms="on", intent="publish"),
            )
            item = Announcement.objects.get(title="Normal sms")
            announcement_services.drain_deliveries(limit=10)
            announcement_services.drain_deliveries(limit=10)
            self.assertEqual(sms.call_count, 1)
        self.assertEqual(AnnouncementDelivery.objects.get(announcement=item, channel="sms").status, "sent")
        self.assertFalse(SMSLog.objects.filter(isp=self.alpha).exists())
        # Platform announcement traffic (email + SMS) is not charged to the ISP.
        self.assertEqual(notifications.budget_snapshot(self.alpha)["isp_used"], 0)

    def test_scheduled_announcement_delivers_when_its_window_opens(self):
        starts = (timezone.now() + timedelta(days=2)).strftime("%Y-%m-%dT%H:%M")
        ends = (timezone.now() + timedelta(days=3)).strftime("%Y-%m-%dT%H:%M")
        self.client.post(
            reverse("platform:announcement_create"),
            self.form_data(
                title="Timed notice", severity="normal", starts_at=starts, ends_at=ends,
                channel_sms="on", intent="schedule",
            ),
        )
        item = Announcement.objects.get(title="Timed notice")
        self.assertEqual(item.status, "scheduled")
        with mock.patch("apps.helpdesk.announcement_services.send_raw", return_value=True) as mail, \
             mock.patch("apps.helpdesk.announcement_services.platform_send_sms", return_value=(True, "sent")) as sms:
            # Before the window opens, a drain queues and sends nothing.
            announcement_services.drain_deliveries(limit=10)
            self.assertEqual(mail.call_count, 0)
            self.assertFalse(AnnouncementDelivery.objects.filter(announcement=item).exists())
            # Once the start time is reached, the scheduler's drain queues
            # the deliveries and sends email + SMS exactly once.
            Announcement.objects.filter(pk=item.pk).update(
                starts_at=timezone.now() - timedelta(minutes=1)
            )
            announcement_services.drain_deliveries(limit=10)
            announcement_services.drain_deliveries(limit=10)
            self.assertEqual(mail.call_count, 1)
            self.assertEqual(sms.call_count, 1)
        statuses = set(
            AnnouncementDelivery.objects.filter(announcement=item).values_list("status", flat=True)
        )
        self.assertEqual(statuses, {"sent"})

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

        # The edited announcement reaches the ISP panel as a toast.
        self.client.force_login(self.alpha_owner)
        self.assertContains(self.client.get(reverse("panel:overview")), "Original notice edited")
        self.client.force_login(self.admin)

        self.client.post(reverse("platform:announcement_action", args=[item.pk]), {"action": "archive"})
        item.refresh_from_db()
        self.assertEqual(item.status, "archived")
        for action in ["announcement.duplicate", "announcement.edit", "announcement.archive"]:
            self.assertTrue(PlatformAuditLog.objects.filter(action=action).exists(), action)
