"""Tests for Router management, Location & Map, and Captive Portal Support Chat."""
from __future__ import annotations

from datetime import timedelta
from decimal import Decimal
from unittest.mock import patch
import re
import uuid

from django.contrib.auth import get_user_model
from django.core.cache import cache
from django.core.exceptions import ValidationError
from django.test import Client, TestCase, override_settings
from django.urls import reverse
from django.utils import timezone

from apps.accounts.models import EmailConfirmed, Membership
from apps.billing.models import Payment
from apps.network import mikrotik
from apps.network.models import AccessGrant, Conversation, Customer, Message, Package, QuickReply, Voucher
from apps.network.router_actions import dispatch_router_action
from apps.network.support import build_customer_context, mark_agent_online, sign_chat_token
from apps.tenants.models import AuditLog, Isp, Router, RouterAction

User = get_user_model()


def _make_operator(isp, username, role):
    user = User.objects.create_user(username=username, email=f"{username}@example.com", password="Password123!")
    EmailConfirmed.objects.create(user=user, email=user.email)
    Membership.objects.create(user=user, isp=isp, role=role)
    return user


class RouterManagementTests(TestCase):
    def setUp(self):
        cache.clear()
        self.isp = Isp.objects.create(name="TestNet", slug="testnet", status="active")
        self.owner = _make_operator(self.isp, "owner1", "owner")
        self.tech = _make_operator(self.isp, "tech1", "technician")
        self.staff = _make_operator(self.isp, "staff1", "staff")
        self.reseller = _make_operator(self.isp, "reseller1", "reseller")
        self.router_a = Router.objects.create(
            isp=self.isp,
            name="Core-A",
            host="10.70.0.2",
            status="connected",
            reseller=self.reseller,
        )
        self.router_b = Router.objects.create(
            isp=self.isp,
            name="Core-B",
            host="10.70.0.3",
            status="connected",
        )

    def test_role_limits_and_reseller_visibility(self):
        # Reseller sees only their own router on network list
        self.client.force_login(self.reseller)
        resp = self.client.get(reverse("panel:network"))
        self.assertEqual(resp.status_code, 200)
        self.assertContains(resp, "Core-A")
        self.assertNotContains(resp, "Core-B")

        # Staff & Reseller cannot trigger router actions (owner & technician only)
        for user in (self.staff, self.reseller):
            self.client.force_login(user)
            r = self.client.post(
                reverse("panel:router_action", args=[self.router_a.id]),
                {"action": "kick_all"},
            )
            self.assertEqual(r.status_code, 403)

        # Technician can trigger router action & writes AuditLog
        self.client.force_login(self.tech)
        with patch("apps.network.router_actions.dispatch_router_action") as mock_disp:
            mock_disp.return_value = RouterAction.objects.create(
                isp=self.isp, router=self.router_a, actor=self.tech, action="kick_all", status="pending"
            )
            r = self.client.post(
                reverse("panel:router_action", args=[self.router_a.id]),
                {"action": "kick_all"},
            )
            self.assertEqual(r.status_code, 302)
            self.assertTrue(
                AuditLog.objects.filter(isp=self.isp, router=self.router_a, action="router.kick_all").exists()
            )

    def test_action_retries_once_on_timeout(self):
        with patch("apps.network.mikrotik.kick_all_users") as mock_kick:
            mock_kick.side_effect = [
                mikrotik.RouterUnreachable("timed out"),
                mikrotik.RouterResult(ok=True, message="Kicked 3 active user(s)"),
            ]
            act = dispatch_router_action(self.isp, self.router_a, self.owner, "kick_all", background=False)
            self.assertEqual(act.status, "success")
            self.assertEqual(act.attempts, 2)
            self.assertIn("Kicked 3", act.result_message)

    def test_permission_trap_names_the_cause_and_the_fix(self):
        with patch("apps.network.mikrotik.reboot_router") as mock_reboot:
            mock_reboot.side_effect = mikrotik.RouterError("not enough permissions (9)")
            act = dispatch_router_action(
                self.isp, self.router_a, self.owner, "reboot", background=False
            )
        self.assertEqual(act.status, "failed")
        self.assertIn("not allowed", act.result_message)
        self.assertIn("user/group/set", act.result_message)
        self.assertNotIn("permissions (9)", act.result_message)

    def test_api_policy_allows_reboot_updates_and_file_writes(self):
        from apps.network.onboarding import API_POLICY

        policies = API_POLICY.split(",")
        self.assertIn("reboot", policies)
        self.assertIn("ftp", policies)
        self.assertIn("write", policies)
        self.assertNotIn("!reboot", policies)
        self.assertNotIn("!ftp", policies)

    def test_file_permission_trap_names_the_cause_and_the_fix(self):
        with patch("apps.network.mikrotik.repair_hotspot") as mock_repair:
            mock_repair.side_effect = mikrotik.RouterError(
                "failure: cannot open file: permission denied"
            )
            act = dispatch_router_action(
                self.isp, self.router_a, self.owner, "repair_hotspot", background=False
            )
        self.assertEqual(act.status, "failed")
        self.assertIn("write files", act.result_message)
        self.assertIn("user/group/set", act.result_message)
        self.assertNotIn("cannot open file", act.result_message)

    def test_repair_step_explains_a_file_permission_trap(self):
        self.assertEqual(
            mikrotik.plain_error(mikrotik.RouterError("cannot open file: permission denied")),
            "the API user cannot write files on the router. "
            "Paste the install script again to grant it file access.",
        )

    def test_reboot_connection_drop_counts_as_success(self):
        class FakeConnection:
            def __enter__(self):
                return self

            def __exit__(self, *exc):
                return False

            def command(self, cmd, **attrs):
                raise mikrotik.RouterUnreachable("Connection closed by router")

        with patch(
            "apps.network.mikrotik.RouterConnection",
            lambda router, timeout=6.0: FakeConnection(),
        ):
            act = dispatch_router_action(self.isp, self.router_a, self.owner, "reboot", background=False)
        self.assertEqual(act.status, "success")
        self.assertIn("accepted", act.result_message)

    def test_command_socket_timeout_becomes_unreachable(self):
        client = mikrotik.RouterOSClient("10.0.0.1", "pingota", "secret")

        class StubSocket:
            def sendall(self, data):
                pass

            def recv(self, n):
                raise TimeoutError("timed out")

        client._sock = StubSocket()
        with self.assertRaises(mikrotik.RouterUnreachable):
            client.command("/system/identity/print")

    def test_router_action_xhr_returns_state_url(self):
        self.client.force_login(self.tech)
        with patch("apps.network.router_actions.dispatch_router_action") as mock_disp:
            mock_disp.return_value = RouterAction.objects.create(
                isp=self.isp, router=self.router_a, actor=self.tech, action="kick_all", status="pending"
            )
            resp = self.client.post(
                reverse("panel:router_action", args=[self.router_a.id]),
                {"action": "kick_all"},
                HTTP_X_REQUESTED_WITH="XMLHttpRequest",
            )
        self.assertEqual(resp.status_code, 200)
        data = resp.json()
        self.assertTrue(data["ok"])
        self.assertIn("/actions/", data["state_url"])
        self.assertTrue(data["state_url"].endswith("/state/"))

    def test_router_action_xhr_unknown_router_returns_json_404(self):
        self.client.force_login(self.tech)
        resp = self.client.post(
            reverse("panel:router_action", args=[uuid.uuid4()]),
            {"action": "kick_all"},
            HTTP_X_REQUESTED_WITH="XMLHttpRequest",
        )
        self.assertEqual(resp.status_code, 404)
        data = resp.json()
        self.assertFalse(data["ok"])
        self.assertIn("could not be found", data["error"])

    def test_detail_page_posts_to_the_form_url_not_the_shadowed_property(self):
        """A hidden <input name="action"> shadows form.action, so the JS must not use it."""
        self.client.force_login(self.tech)
        resp = self.client.get(reverse("panel:router_detail", args=[self.router_a.id]))
        self.assertEqual(resp.status_code, 200)
        body = resp.content.decode()
        self.assertNotIn("fetch(form.action", body)
        self.assertIn("form.getAttribute('action')", body)

    def test_connection_test_answers_inline_without_a_reload(self):
        self.client.force_login(self.tech)
        with patch("apps.network.mikrotik.health", return_value=mikrotik.RouterResult(ok=True, message="Juja")):
            resp = self.client.post(
                reverse("panel:test_router", args=[self.router_a.id]),
                {},
                HTTP_X_REQUESTED_WITH="XMLHttpRequest",
            )
        self.assertEqual(resp.status_code, 200)
        data = resp.json()
        self.assertTrue(data["ok"])
        self.assertEqual(data["label"], "Online")
        self.assertIn("Connected to Juja", data["message"])
        self.client.force_login(self.tech)
        # The redirect still works for a browser without JavaScript.
        with patch("apps.network.mikrotik.health", return_value=mikrotik.RouterResult(ok=True, message="Juja")):
            plain = self.client.post(reverse("panel:test_router", args=[self.router_a.id]), {"next": reverse("panel:network")})
        self.assertEqual(plain.status_code, 302)

    def test_connection_test_timeout_is_reported_plainly(self):
        self.client.force_login(self.tech)
        with patch(
            "apps.network.mikrotik.health",
            side_effect=mikrotik.RouterUnreachable("10.70.0.2:8728 unreachable (timed out)"),
        ):
            resp = self.client.post(
                reverse("panel:test_router", args=[self.router_a.id]),
                {},
                HTTP_X_REQUESTED_WITH="XMLHttpRequest",
            )
        self.assertEqual(resp.status_code, 200)
        data = resp.json()
        self.assertFalse(data["ok"])
        self.assertEqual(data["label"], "Last check failed")
        self.assertIn("within 15 seconds", data["message"])
        self.router_a.refresh_from_db()
        self.assertEqual(self.router_a.last_status, "No answer from the API on port 8728")

    def test_suspended_router_blocks_portal_with_notice(self):
        self.router_a.is_suspended = True
        self.router_a.maintenance_notice = "Upgrading fiber uplink"
        self.router_a.site_name = "Westlands"
        self.router_a.save()

        resp = self.client.get(f"/portal/{self.isp.slug}/?router={self.router_a.id}")
        self.assertEqual(resp.status_code, 403)
        self.assertContains(resp, "Upgrading fiber uplink", status_code=403)


class RouterLocationTests(TestCase):
    def setUp(self):
        cache.clear()
        self.isp = Isp.objects.create(name="GeoNet", slug="geonet", status="active")
        self.owner = _make_operator(self.isp, "geoowner", "owner")
        self.router = Router.objects.create(
            isp=self.isp, name="Tower-1", host="10.70.0.5", status="connected", last_status="online"
        )

    def test_coordinate_validation(self):
        self.router.latitude = Decimal("95.000000")
        self.router.longitude = Decimal("36.800000")
        with self.assertRaises(ValidationError):
            self.router.clean()

    def test_location_save_and_map_view_and_portal_display(self):
        self.client.force_login(self.owner)
        resp = self.client.post(
            reverse("panel:router_location", args=[self.router.id]),
            {"site_name": "Kasarani Mall", "latitude": "-1.221100", "longitude": "36.896100"},
        )
        self.assertEqual(resp.status_code, 302)
        self.router.refresh_from_db()
        self.assertEqual(self.router.site_name, "Kasarani Mall")
        self.assertTrue(AuditLog.objects.filter(isp=self.isp, action="router.location_update").exists())

        map_resp = self.client.get(reverse("panel:network_map"))
        self.assertEqual(map_resp.status_code, 200)
        self.assertContains(map_resp, "Tower-1")
        self.assertContains(map_resp, "Kasarani Mall")

        # Customer portal shows "Router X, Site Y" only (no coordinates)
        portal_resp = self.client.get(f"/portal/{self.isp.slug}/?router={self.router.id}")
        self.assertEqual(portal_resp.status_code, 200)
        self.assertContains(portal_resp, "Tower-1, Kasarani Mall")
        self.assertNotContains(portal_resp, "-1.221100")


class SupportChatTests(TestCase):
    def setUp(self):
        cache.clear()
        self.isp = Isp.objects.create(name="ChatNet", slug="chatnet", status="active")
        self.agent = _make_operator(self.isp, "agent1", "staff")
        self.router = Router.objects.create(
            isp=self.isp, name="R-Mall", site_name="CBD", host="10.70.0.8", status="connected"
        )
        self.pkg = Package.objects.create(
            isp=self.isp, name="Daily 24h", price=Decimal("50.00"), duration_minutes=1440
        )
        self.customer = Customer.objects.create(
            isp=self.isp, mac_address="AA:BB:CC:11:22:33", phone="254712345678"
        )
        self.grant = AccessGrant.objects.create(
            isp=self.isp,
            customer=self.customer,
            package=self.pkg,
            router=self.router,
            state="active",
            started_at=timezone.now(),
            expires_at=timezone.now() + timedelta(hours=12),
        )
        self.payment = Payment.objects.create(
            isp=self.isp,
            package=self.pkg,
            customer=self.customer,
            grant=self.grant,
            provider="mpesa",
            reference="REF-100",
            mpesa_receipt="QK12XYZ789",
            amount=Decimal("50.00"),
            status="paid",
            paid_at=timezone.now(),
        )

    def test_customer_context_auto_attached(self):
        ctx = build_customer_context(
            self.isp, mac="AA:BB:CC:11:22:33", ip="192.168.88.10", router=self.router
        )
        self.assertEqual(ctx["mac"], "AA:BB:CC:11:22:33")
        self.assertEqual(ctx["ip"], "192.168.88.10")
        self.assertEqual(ctx["router_name"], "R-Mall")
        self.assertEqual(ctx["site_name"], "CBD")
        self.assertEqual(ctx["package_name"], "Daily 24h")
        self.assertEqual(ctx["session_state"], "active")
        self.assertEqual(ctx["last_payment"]["mpesa_code"], "QK12XYZ789")

    def test_chat_send_accepts_the_csrf_token_rendered_in_the_page(self):
        """CSRF_COOKIE_HTTPONLY hides the cookie, so the widget posts the token
        the page rendered. An empty header is rejected with 403."""
        mark_agent_online(self.isp.id)
        client = Client(enforce_csrf_checks=True)
        page = client.get(
            f"/portal/{self.isp.slug}/packages/?mac=AA:BB:CC:11:22:33&ip=192.168.88.10&router={self.router.id}"
        )
        self.assertEqual(page.status_code, 200)
        match = re.search(r'data-csrf-token="([^"]+)"', page.content.decode())
        self.assertIsNotNone(match, "portal page must render a csrf token for the chat widget")
        csrf = match.group(1)

        token = sign_chat_token(
            self.isp.id, mac="AA:BB:CC:11:22:33", ip="192.168.88.10", router_id=str(self.router.id)
        )
        sent = client.post(
            f"/portal/{self.isp.slug}/chat/send/",
            {"token": token, "body": "Wi-Fi keeps dropping", "csrfmiddlewaretoken": csrf},
            headers={"X-CSRFToken": csrf},
        )
        self.assertEqual(sent.status_code, 200)
        self.assertTrue(sent.json()["ok"])

    def test_chat_init_hands_the_client_a_usable_csrf_token(self):
        init_resp = self.client.get(
            f"/portal/{self.isp.slug}/chat/init/?mac=AA:BB:CC:11:22:33&ip=192.168.88.10"
        )
        self.assertEqual(init_resp.status_code, 200)
        csrf = init_resp.json().get("csrf_token", "")
        self.assertEqual(len(csrf), 64)

    def test_chat_before_login_and_offline_sms_fallback(self):
        # Init works before login
        init_resp = self.client.get(
            f"/portal/{self.isp.slug}/chat/init/?mac=AA:BB:CC:11:22:33&ip=192.168.88.10&router={self.router.id}"
        )
        self.assertEqual(init_resp.status_code, 200)
        data = init_resp.json()
        self.assertTrue(data["ok"])
        self.assertFalse(data["agent_online"])
        token = data["token"]

        # Offline fallback requires phone number
        no_phone = self.client.post(
            f"/portal/{self.isp.slug}/chat/send/",
            {"token": token, "body": "Help me connect"},
        )
        self.assertEqual(no_phone.status_code, 400)
        self.assertTrue(no_phone.json()["offline_required"])

        # With phone number, creates offline_fallback conversation
        ok_resp = self.client.post(
            f"/portal/{self.isp.slug}/chat/send/",
            {"token": token, "body": "Help me connect", "phone": "254712345678"},
        )
        self.assertEqual(ok_resp.status_code, 200)
        conv_id = ok_resp.json()["conversation_id"]
        conv = Conversation.objects.get(pk=conv_id)
        self.assertTrue(conv.offline_fallback)
        self.assertEqual(conv.unread_agent, 1)

        # Agent reply sends SMS and logs AuditLog
        self.client.force_login(self.agent)
        with patch("apps.web.support_views.send_sms", return_value=(True, "SMS sent")) as mock_sms:
            r = self.client.post(
                reverse("panel:support_reply", args=[conv.id]),
                {"body": "We have refreshed your session."},
            )
            self.assertEqual(r.status_code, 302)
            mock_sms.assert_called_once()
            self.assertTrue(AuditLog.objects.filter(isp=self.isp, action="support.sms_reply").exists())

    @override_settings(SECURITY_LIMITS_ENABLED=True)
    def test_chat_rate_limits_honeypot_and_open_cap(self):
        mark_agent_online(self.isp.id)
        token = sign_chat_token(self.isp.id, mac="AA:BB:CC:99:88:77", ip="10.0.0.5", router_id=str(self.router.id))

        # Honeypot blocks spam
        spam = self.client.post(
            f"/portal/{self.isp.slug}/chat/send/",
            {"token": token, "body": "buy stuff", "website": "http://spam.invalid"},
        )
        self.assertEqual(spam.status_code, 400)

        # Message length cap
        too_long = self.client.post(
            f"/portal/{self.isp.slug}/chat/send/",
            {"token": token, "body": "x" * 501},
        )
        self.assertEqual(too_long.status_code, 400)

        # Open chats per MAC cap (max 2)
        Conversation.objects.create(isp=self.isp, mac_address="AA:BB:CC:99:88:77", status="open")
        Conversation.objects.create(isp=self.isp, mac_address="AA:BB:CC:99:88:77", status="assigned")
        capped = self.client.post(
            f"/portal/{self.isp.slug}/chat/send/",
            {"token": token, "body": "Third chat"},
        )
        self.assertEqual(capped.status_code, 429)

        # Per-MAC rate limit (10 messages/min)
        cache.clear()
        mark_agent_online(self.isp.id)
        conv = Conversation.objects.filter(isp=self.isp, mac_address="AA:BB:CC:99:88:77").first()
        for i in range(10):
            res = self.client.post(
                f"/portal/{self.isp.slug}/chat/send/",
                {"token": token, "conversation_id": str(conv.id), "body": f"msg {i}"},
            )
            self.assertEqual(res.status_code, 200)
        limited = self.client.post(
            f"/portal/{self.isp.slug}/chat/send/",
            {"token": token, "conversation_id": str(conv.id), "body": "msg 11"},
        )
        self.assertEqual(limited.status_code, 429)

    def test_agent_quick_actions_and_audit_log(self):
        conv = Conversation.objects.create(
            isp=self.isp,
            router=self.router,
            customer=self.customer,
            mac_address=self.customer.mac_address,
            phone=self.customer.phone,
            status="open",
        )
        self.client.force_login(self.agent)

        with patch("apps.web.support_views.activate_grant") as mock_act:
            r1 = self.client.post(reverse("panel:support_reactivate", args=[conv.id]))
            self.assertEqual(r1.status_code, 302)
            mock_act.assert_called_once()
            self.assertTrue(AuditLog.objects.filter(isp=self.isp, action="support.reactivate_user").exists())

        with patch("apps.web.support_views.send_sms", return_value=(True, "SMS sent")):
            r2 = self.client.post(reverse("panel:support_resend_voucher", args=[conv.id]))
            self.assertEqual(r2.status_code, 302)
            self.assertTrue(AuditLog.objects.filter(isp=self.isp, action="support.resend_voucher").exists())

        r3 = self.client.post(
            reverse("panel:support_check_mpesa", args=[conv.id]),
            {"mpesa_code": "QK12XYZ789"},
        )
        self.assertEqual(r3.status_code, 302)
        self.assertTrue(AuditLog.objects.filter(isp=self.isp, action="support.check_mpesa").exists())

    def test_pppoe_profile_sync_refetch_and_zettatel_sms(self):
        from core.sms import send_sms

        isp = Isp.objects.create(name="FiberNet", slug="fibernet", status="active")
        owner = _make_operator(isp, "fiberowner", "owner")
        router = Router.objects.create(isp=isp, name="OLT-1", host="10.70.0.20", status="connected")

        # 1. Auto PPPoE profile sync
        with patch("apps.network.mikrotik.RouterConnection") as mock_conn:
            api = mock_conn.return_value.__enter__.return_value
            api.command.return_value = []
            prof = mikrotik.ensure_pppoe_profile(router, "", download_kbps=10240, upload_kbps=5120)
            self.assertEqual(prof, "pingota-10240k-5120k")
            api.command.assert_any_call(
                "/ppp/profile/add", name="pingota-10240k-5120k", **{"rate-limit": "5120k/10240k"}
            )

        # 2. Refetch login.html & firmware_update actions
        with patch("apps.network.mikrotik.refetch_portal_login", return_value=mikrotik.RouterResult(ok=True, message="Refetched hotspot/login.html")):
            act = dispatch_router_action(isp, router, owner, "refetch_login", background=False)
            self.assertEqual(act.status, "success")
            self.assertIn("Refetched", act.result_message)

        with patch("apps.network.mikrotik.RouterConnection") as mock_conn:
            api = mock_conn.return_value.__enter__.return_value
            api.command.side_effect = [
                [],
                [{"installed-version": "7.14", "latest-version": "7.15", "status": "New version is available"}],
                [],
            ]
            fw = dispatch_router_action(isp, router, owner, "firmware_update", background=False)
            self.assertEqual(fw.status, "success")
            self.assertIn("7.15", fw.result_message)

        # 2b. repair_hotspot re-applies profile/server/walled garden over the API
        with patch("apps.network.mikrotik.RouterConnection") as mock_conn, \
             patch("apps.network.mikrotik.refetch_portal_login",
                   return_value=mikrotik.RouterResult(ok=True, message="Refetched hotspot/login.html")):
            api = mock_conn.return_value.__enter__.return_value
            api.command.side_effect = lambda cmd, **kw: {
                "/ip/hotspot/profile/print": [],
                "/ip/hotspot/print": [],
                "/ip/hotspot/walled-garden/print": [],
                "/ip/hotspot/profile/add": [],
                "/ip/hotspot/add": [],
                "/ip/hotspot/walled-garden/add": [],
            }[cmd]
            repair = dispatch_router_action(isp, router, owner, "repair_hotspot", background=False)
            self.assertEqual(repair.status, "success", repair.result_message)
            self.assertIn("profile created", repair.result_message)
            self.assertIn("server added", repair.result_message)
            self.assertIn("login.html refetched", repair.result_message)
            # The tunnel and API user must never be removed by a repair.
            touched = [c.args[0] for c in api.command.call_args_list]
            self.assertNotIn("/interface/wireguard/remove", touched)
            self.assertNotIn("/user/remove", touched)

        # 3. Zettatel SMS delivery
        with patch.dict("os.environ", {"ZETTATEL_USERID": "u1", "ZETTATEL_API_KEY": "k1", "ZETTATEL_SENDER_ID": "PINGOTA"}), \
             patch("core.sms.httpx.Client") as mock_client:
            fake_resp = mock_client.return_value.__enter__.return_value.post.return_value
            fake_resp.status_code = 200
            fake_resp.content = b'{"status": "success", "statusCode": "200", "transactionId": "1"}'
            fake_resp.json.return_value = {"status": "success", "statusCode": "200", "transactionId": "1"}
            ok, msg = send_sms("254712345678", "Test Zettatel", isp=isp)
            self.assertTrue(ok)
            self.assertIn("Zettatel", msg)
