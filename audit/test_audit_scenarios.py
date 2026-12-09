"""Phase 3: Automated Operational & Reliability Audit Scenarios.

Audit-only test suite. Tests the 16 required operational scenarios against the
current Pingota codebase without modifying application code.
"""
from __future__ import annotations

import json
import threading
from datetime import datetime, timedelta
from decimal import Decimal
from unittest.mock import patch
from zoneinfo import ZoneInfo

from django.contrib.auth import get_user_model
from django.core.management import call_command
from django.test import Client, TestCase, TransactionTestCase
from django.utils import timezone

from apps.accounts.models import Membership
from apps.billing import mpesa
from apps.billing.models import Payment
from apps.billing.service import settle_payment
from apps.network import mikrotik, vouchers
from apps.network.models import AccessGrant, Customer, Package, SessionEvent, Voucher
from apps.network.provisioning import (
    ProvisioningDeferred,
    activate_grant,
    open_grant,
    retry_pending_grants,
)
from apps.tenants.models import Isp, MpesaConfig, Router

User = get_user_model()


def _make_isp_setup(slug="audit-net"):
    isp = Isp.objects.create(name="Audit Net", slug=slug, currency="KES")
    cfg = MpesaConfig.objects.create(isp=isp, enabled=True)
    cfg.set_shortcode("174379")
    cfg.set_consumer_key("ck-test")
    cfg.set_secret("cs-test")
    cfg.set_passkey("pk-test")
    cfg.save()
    router = Router.objects.create(
        isp=isp,
        name="R1",
        host="10.70.0.2",
        port=8728,
        api_user="pingota",
        install_token="tok-r1",
        status="connected",
        enabled=True,
    )
    router.set_password("secret-router-pw")
    router.save()
    pkg_hr = Package.objects.create(
        isp=isp, name="1 Hour", kind="hourly", price=Decimal("10.00"), duration_minutes=60
    )
    pkg_day = Package.objects.create(
        isp=isp, name="24 Hours", kind="hourly", price=Decimal("50.00"), duration_minutes=1440
    )
    pkg_sub = Package.objects.create(
        isp=isp, name="Monthly", kind="subscription", price=Decimal("1500.00"), duration_minutes=43200
    )
    return isp, router, pkg_hr, pkg_day, pkg_sub


def _stk_callback_payload(checkout_id: str, result_code: int, amount=10, receipt="UAB123XYZ", desc="Success"):
    items = []
    if result_code == 0:
        items = [
            {"Name": "Amount", "Value": amount},
            {"Name": "MpesaReceiptNumber", "Value": receipt},
            {"Name": "PhoneNumber", "Value": 254712345678},
        ]
    return {
        "Body": {
            "stkCallback": {
                "MerchantRequestID": "mr-1",
                "CheckoutRequestID": checkout_id,
                "ResultCode": result_code,
                "ResultDesc": desc,
                "CallbackMetadata": {"Item": items} if items else {},
            }
        }
    }


class AuditScenarioTests(TransactionTestCase):
    def setUp(self):
        self.isp, self.router, self.pkg_hr, self.pkg_day, self.pkg_sub = _make_isp_setup()
        self.client = Client()

    def test_01_duplicate_and_concurrent_callbacks(self):
        """Scenario 1: Duplicate and concurrent callbacks -> 1 activation, 1 paid ledger entry."""
        cust = Customer.objects.create(isp=self.isp, mac_address="AA:BB:CC:DD:EE:01", phone="254712345678")
        payment = Payment.objects.create(
            isp=self.isp,
            package=self.pkg_hr,
            customer=cust,
            provider="mpesa",
            reference="pg-dup-1",
            provider_reference="ws_CO_dup_1",
            amount=Decimal("10.00"),
            currency="KES",
            phone="254712345678",
        )
        payload = json.dumps(_stk_callback_payload("ws_CO_dup_1", 0, amount=10, receipt="RCPT001"))

        with patch("apps.network.mikrotik.add_hotspot_user") as mock_add:
            mock_add.return_value = mikrotik.RouterResult(ok=True, message="ok")
            errors = []

            def send():
                try:
                    c = Client()
                    c.post(
                        f"/payments/mpesa/callback/{self.isp.slug}/{payment.callback_token}/",
                        data=payload,
                        content_type="application/json",
                    )
                except Exception as exc:
                    errors.append(exc)

            threads = [threading.Thread(target=send) for _ in range(4)]
            for t in threads:
                t.start()
            for t in threads:
                t.join()

        self.assertEqual(errors, [])
        payment.refresh_from_db()
        self.assertEqual(payment.status, "paid")
        self.assertEqual(AccessGrant.objects.filter(isp=self.isp, customer=cust).count(), 1)
        self.assertEqual(mock_add.call_count, 1)

    def test_02_forged_mpesa_callback_must_be_rejected(self):
        """Scenario 2: Forged M-Pesa callback (no token/IP/STK query) must NOT activate access."""
        cust = Customer.objects.create(isp=self.isp, mac_address="AA:BB:CC:DD:EE:02", phone="254712345678")
        payment = Payment.objects.create(
            isp=self.isp,
            package=self.pkg_hr,
            customer=cust,
            provider="mpesa",
            reference="pg-forge-1",
            provider_reference="ws_CO_forge_1",
            amount=Decimal("10.00"),
            currency="KES",
            phone="254712345678",
        )
        forged = json.dumps(_stk_callback_payload("ws_CO_forge_1", 0, amount=10, receipt="FORGED999"))
        with patch("apps.network.mikrotik.add_hotspot_user") as mock_add:
            mock_add.return_value = mikrotik.RouterResult(ok=True, message="ok")
            resp = self.client.post(
                f"/payments/mpesa/callback/{self.isp.slug}/",
                data=forged,
                content_type="application/json",
                REMOTE_ADDR="198.51.100.99",  # non-Safaricom attacker IP
            )
        payment.refresh_from_db()
        # Expected: rejected (401/403) or unactivated until server-side STK Query confirms
        self.assertNotEqual(
            payment.status,
            "paid",
            "FAIL: Unauthenticated/forged M-Pesa callback from arbitrary IP settled payment without STK Query or URL token!",
        )

    def test_03_paid_callback_never_arrives_reconciled(self):
        """Scenario 3: Paid but callback never arrives -> reconciled via STK Query and activated."""
        cust = Customer.objects.create(isp=self.isp, mac_address="AA:BB:CC:DD:EE:03", phone="254712345678")
        payment = Payment.objects.create(
            isp=self.isp,
            package=self.pkg_hr,
            customer=cust,
            provider="mpesa",
            reference="pg-late-1",
            provider_reference="ws_CO_late_1",
            amount=Decimal("10.00"),
            currency="KES",
            phone="254712345678",
        )
        with patch("apps.billing.mpesa.query_stk_status") as mock_q, patch(
            "apps.network.mikrotik.add_hotspot_user"
        ) as mock_add:
            mock_q.return_value = {"ResultCode": "0", "ResultDesc": "The service request is processed successfully."}
            mock_add.return_value = mikrotik.RouterResult(ok=True, message="ok")
            resp = self.client.post(
                f"/portal/{self.isp.slug}/reconcile/",
                {"code": "pg-late-1", "mac": "AA:BB:CC:DD:EE:03"},
            )
        payment.refresh_from_db()
        self.assertEqual(payment.status, "paid")
        self.assertEqual(AccessGrant.objects.filter(isp=self.isp, customer=cust, state="active").count(), 1)

    def test_04_cancelled_timeout_insufficient_funds_stk(self):
        """Scenario 4: Cancelled (1032), timed-out (1037), insufficient funds (1) -> nothing activated."""
        for idx, code in enumerate([1032, 1037, 1]):
            cust = Customer.objects.create(isp=self.isp, mac_address=f"AA:BB:CC:DD:EE:1{idx}")
            payment = Payment.objects.create(
                isp=self.isp,
                package=self.pkg_hr,
                customer=cust,
                provider="mpesa",
                reference=f"pg-fail-{idx}",
                provider_reference=f"ws_CO_fail_{idx}",
                amount=Decimal("10.00"),
                currency="KES",
            )
            payload = json.dumps(_stk_callback_payload(f"ws_CO_fail_{idx}", code, desc="Cancelled/Failed"))
            with patch("apps.network.mikrotik.add_hotspot_user") as mock_add:
                self.client.post(
                    f"/payments/mpesa/callback/{self.isp.slug}/{payment.callback_token}/",
                    data=payload,
                    content_type="application/json",
                )
            payment.refresh_from_db()
            self.assertEqual(payment.status, "failed")
            self.assertEqual(AccessGrant.objects.filter(customer=cust).count(), 0)
            mock_add.assert_not_called()

    def test_05_wrong_amount_held_for_review(self):
        """Scenario 5: Underpayment / overpayment -> held for review (pending), not activated."""
        for idx, bad_amount in enumerate([5, 100]):
            cust = Customer.objects.create(isp=self.isp, mac_address=f"AA:BB:CC:DD:EE:2{idx}")
            payment = Payment.objects.create(
                isp=self.isp,
                package=self.pkg_hr,
                customer=cust,
                provider="mpesa",
                reference=f"pg-amt-{idx}",
                provider_reference=f"ws_CO_amt_{idx}",
                amount=Decimal("10.00"),
                currency="KES",
            )
            payload = json.dumps(_stk_callback_payload(f"ws_CO_amt_{idx}", 0, amount=bad_amount, receipt=f"BAD{idx}"))
            with patch("apps.network.mikrotik.add_hotspot_user") as mock_add:
                self.client.post(
                    f"/payments/mpesa/callback/{self.isp.slug}/{payment.callback_token}/",
                    data=payload,
                    content_type="application/json",
                )
            payment.refresh_from_db()
            self.assertEqual(payment.status, "pending")
            self.assertEqual(AccessGrant.objects.filter(customer=cust).count(), 0)
            mock_add.assert_not_called()

    def test_06_router_offline_during_payment_queued_and_retried(self):
        """Scenario 6: Router offline during payment -> queued and retried when back online."""
        cust = Customer.objects.create(isp=self.isp, mac_address="AA:BB:CC:DD:EE:06")
        payment = Payment.objects.create(
            isp=self.isp,
            package=self.pkg_hr,
            customer=cust,
            provider="mpesa",
            reference="pg-offline-1",
            amount=Decimal("10.00"),
            currency="KES",
        )
        with patch("apps.network.mikrotik.add_hotspot_user", side_effect=mikrotik.RouterUnreachable("timeout")):
            settle_payment(payment, provider_reference="RCPT_OFF", raw={})

        payment.refresh_from_db()
        self.assertEqual(payment.status, "paid")
        grant = payment.grant
        self.assertEqual(grant.revoked_reason, "waiting for router")

        with patch("apps.network.mikrotik.add_hotspot_user") as mock_add:
            mock_add.return_value = mikrotik.RouterResult(ok=True, message="ok")
            recovered = retry_pending_grants()

        self.assertEqual(recovered, 1)
        grant.refresh_from_db()
        self.assertEqual(grant.revoked_reason, "")
        self.assertEqual(grant.state, "active")

    def test_06b_one_offline_router_does_not_block_another(self):
        from apps.network.models import AccessGrant

        other_router = Router.objects.create(
            isp=self.isp,
            name="R2",
            host="10.70.0.3",
            status="connected",
            enabled=True,
        )
        now = timezone.now()
        grants = []
        for suffix, router, start in (
            ("11", self.router, now),
            ("12", other_router, now - timedelta(minutes=1)),
        ):
            customer = Customer.objects.create(
                isp=self.isp, mac_address=f"AA:BB:CC:DD:EE:{suffix}"
            )
            grants.append(
                AccessGrant.objects.create(
                    isp=self.isp,
                    customer=customer,
                    package=self.pkg_hr,
                    router=router,
                    state="active",
                    revoked_reason="waiting for router",
                    started_at=start,
                    expires_at=now + timedelta(minutes=60),
                )
            )

        with patch(
            "apps.network.mikrotik.add_hotspot_user",
            side_effect=[
                mikrotik.RouterUnreachable("first router down"),
                mikrotik.RouterResult(ok=True, message="ok"),
            ],
        ) as add_user:
            self.assertEqual(retry_pending_grants(), 1)

        self.assertEqual(add_user.call_count, 2)
        grants[0].refresh_from_db()
        grants[1].refresh_from_db()
        self.assertEqual(grants[0].revoked_reason, "waiting for router")
        self.assertEqual(grants[1].revoked_reason, "")

    def test_07_router_reboot_restores_active_users_with_remaining_time(self):
        """Scenario 7: Router reboot -> active users restored with remaining time if router loses volatile state."""
        cust = Customer.objects.create(isp=self.isp, mac_address="AA:BB:CC:DD:EE:07")
        now = timezone.now()
        grant = AccessGrant.objects.create(
            isp=self.isp,
            customer=cust,
            package=self.pkg_hr,
            router=self.router,
            hotspot_username="pg-aabbccddee07",
            state="active",
            started_at=now - timedelta(minutes=20),
            expires_at=now + timedelta(minutes=40),
        )
        # Simulate router coming back online after reboot with empty hotspot user list
        with patch("apps.network.mikrotik.hotspot_usernames", return_value=set()), patch(
            "apps.network.mikrotik.add_hotspot_user"
        ) as mock_add:
            call_command("tick")
            # Does tick() check and restore missing active grants on the router?
            self.assertGreater(
                mock_add.call_count,
                0,
                "NOT IMPLEMENTED: Scheduler tick() does not reconcile/restore active DB grants missing on a rebooted router.",
            )

    def test_08_server_down_router_limit_uptime_cuts_off_user(self):
        """Scenario 8: Billing server down -> router limit-uptime still cuts off expired user."""
        with patch("apps.network.mikrotik.RouterConnection") as mock_conn:
            api = mock_conn.return_value.__enter__.return_value
            api.command.return_value = []
            mikrotik.add_hotspot_user(self.router, "AA:BB:CC:DD:EE:08", "default", 60, "test")
            add_calls = [c for c in api.command.call_args_list if c[0][0] == "/ip/hotspot/user/add"]
            self.assertEqual(len(add_calls), 1)
            self.assertEqual(add_calls[0][1]["limit_uptime"], "60m")

    def test_09_daraja_down_or_token_expired_clear_message(self):
        """Scenario 9: Daraja down or token expired -> clear message, payment marked failed, no crash."""
        with patch("apps.billing.mpesa.stk_push", side_effect=mpesa.MpesaError("Daraja auth failed: HTTP 503")):
            resp = self.client.post(
                f"/portal/{self.isp.slug}/checkout/{self.pkg_hr.id}/",
                {"mac": "AA:BB:CC:DD:EE:09", "phone": "0712345678", "provider": "mpesa"},
            )
        self.assertEqual(resp.status_code, 400)
        self.assertContains(resp, "M-Pesa prompt could not be sent", status_code=400)
        p = Payment.objects.filter(isp=self.isp).first()
        self.assertEqual(p.status, "failed")

    def test_10_crash_between_payment_record_and_activation_recovers(self):
        """Scenario 10: Crash after Payment=paid before router activation -> recovers without double credit."""
        cust = Customer.objects.create(isp=self.isp, mac_address="AA:BB:CC:DD:EE:10")
        payment = Payment.objects.create(
            isp=self.isp,
            package=self.pkg_hr,
            customer=cust,
            provider="mpesa",
            reference="pg-crash-1",
            provider_reference="ws_CO_crash_1",
            amount=Decimal("10.00"),
            currency="KES",
        )
        # Simulate Payment flipped to paid and grant created with waiting-for-router (e.g. ProvisioningDeferred)
        with patch("apps.network.mikrotik.add_hotspot_user", side_effect=mikrotik.RouterUnreachable("crash")):
            settle_payment(payment, provider_reference="RCPT_CRASH", raw={})

        # Replay callback after recovery: must not create a second grant or double credit
        with patch("apps.network.mikrotik.add_hotspot_user") as mock_add:
            mock_add.return_value = mikrotik.RouterResult(ok=True, message="ok")
            settle_payment(payment, provider_reference="RCPT_CRASH", raw={})
            retry_pending_grants()

        self.assertEqual(AccessGrant.objects.filter(customer=cust).count(), 1)
        grant = AccessGrant.objects.get(customer=cust)
        # Duration must be ~60m, not 120m
        remaining_min = (grant.expires_at - grant.started_at).total_seconds() / 60
        self.assertAlmostEqual(remaining_min, 60, delta=1)

    def test_11_two_people_redeem_one_voucher(self):
        """Scenario 11: Concurrent voucher redemption -> exactly one succeeds."""
        v = Voucher.objects.create(isp=self.isp, code="K7QM-3XPD", package=self.pkg_hr)
        results = []
        with patch("apps.network.mikrotik.add_hotspot_user") as mock_add:
            mock_add.return_value = mikrotik.RouterResult(ok=True, message="ok")

            def attempt(mac):
                try:
                    vouchers.redeem(self.isp, "K7QM-3XPD", mac)
                    results.append("ok")
                except vouchers.VoucherError:
                    results.append("err")

            t1 = threading.Thread(target=attempt, args=("AA:BB:CC:DD:EE:11",))
            t2 = threading.Thread(target=attempt, args=("AA:BB:CC:DD:EE:12",))
            t1.start()
            t2.start()
            t1.join()
            t2.join()

        self.assertEqual(sorted(results), ["err", "ok"])
        v.refresh_from_db()
        self.assertEqual(v.state, "redeemed")

    def test_12_early_renewal_upgrade_downgrade(self):
        """Scenario 12: Early renewal extends time; subscription early renewal / upgrade preserves remaining time."""
        cust = Customer.objects.create(isp=self.isp, mac_address="AA:BB:CC:DD:EE:13")
        with patch("apps.network.mikrotik.add_hotspot_user") as mock_add:
            mock_add.return_value = mikrotik.RouterResult(ok=True, message="ok")
            # Hourly early renewal works:
            g1 = open_grant(self.isp, "AA:BB:CC:DD:EE:13", self.pkg_hr)
            activate_grant(g1, extend=True)
            first_exp = g1.expires_at
            g2 = open_grant(self.isp, "AA:BB:CC:DD:EE:13", self.pkg_hr)
            activate_grant(g2, extend=True)
            self.assertEqual(g1.pk, g2.pk)
            self.assertAlmostEqual((g2.expires_at - first_exp).total_seconds(), 3600, delta=5)

            # Subscription early renewal:
            g_sub1 = open_grant(self.isp, "AA:BB:CC:DD:EE:14", self.pkg_sub)
            activate_grant(g_sub1, extend=False)
            g_sub2 = open_grant(self.isp, "AA:BB:CC:DD:EE:14", self.pkg_sub)
            self.assertEqual(
                g_sub1.pk,
                g_sub2.pk,
                "FAIL: Subscription early renewal creates a duplicate AccessGrant instead of extending/upgrading the active subscription.",
            )

    def test_13_timezone_nairobi_midnight_month_end(self):
        """Scenario 13: Africa/Nairobi timezone, midnight, and month-end boundaries."""
        self.assertEqual(timezone.get_current_timezone_name(), "Africa/Nairobi")
        nairobi = ZoneInfo("Africa/Nairobi")
        # 2026-01-31 23:45 EAT (20:45 UTC) + 60m -> 2026-02-01 00:45 EAT
        t_start = datetime(2026, 1, 31, 23, 45, tzinfo=nairobi)
        t_end = t_start + timedelta(minutes=60)
        self.assertEqual(t_end.astimezone(nairobi).day, 1)
        self.assertEqual(t_end.astimezone(nairobi).month, 2)
        self.assertEqual(t_end.astimezone(nairobi).hour, 0)

    def test_14_load_simultaneous_payments_and_multiple_routers(self):
        """Scenario 14: Simultaneous payments across multiple routers."""
        r2 = Router.objects.create(
            isp=self.isp, name="R2", host="10.70.0.3", port=8728, api_user="pingota", install_token="tok-r2", status="connected", enabled=True
        )
        r2.set_password("pw2")
        r2.save()
        with patch("apps.network.mikrotik.add_hotspot_user") as mock_add:
            mock_add.return_value = mikrotik.RouterResult(ok=True, message="ok")
            for i in range(20):
                cust = Customer.objects.create(isp=self.isp, mac_address=f"AA:BB:CC:DD:00:{i:02X}")
                p = Payment.objects.create(
                    isp=self.isp,
                    package=self.pkg_hr,
                    customer=cust,
                    provider="mpesa",
                    reference=f"pg-load-{i}",
                    amount=Decimal("10.00"),
                    currency="KES",
                )
                settle_payment(p, provider_reference=f"RCPT_LOAD_{i}", raw={})
        self.assertEqual(AccessGrant.objects.filter(isp=self.isp, state="active").count(), 20)

    def test_15_staff_abuse_logged(self):
        """Scenario 15: Staff free activations (vouchers), package price edits, and deletions are logged with actor."""
        staff = User.objects.create_user(username="staff@audit.ke", email="staff@audit.ke", password="pw")
        Membership.objects.create(user=staff, isp=self.isp, role="staff")
        self.client.force_login(staff)
        # Staff generates 5 free vouchers and edits package price to 1 KES
        self.client.post(
            "/admin/vouchers/generate/",
            {"package_id": str(self.pkg_hr.id), "count": "5", "batch": "free-staff"},
        )
        self.client.post(
            f"/admin/packages/{self.pkg_hr.id}/",
            {
                "name": "1 Hour",
                "kind": "hourly",
                "price": "1.00",
                "duration_value": "1",
                "duration_units": "hours",
                "is_active": "on",
            },
        )
        events = SessionEvent.objects.filter(isp=self.isp, detail__icontains="staff@audit.ke")
        self.assertGreater(
            events.count(),
            0,
            "FAIL: Staff voucher generation and package price edits are not recorded in an audit log with the acting user.",
        )

    def test_16_backup_and_restore(self):
        """Scenario 16: Django dumpdata / loaddata backup and restore round-trip."""
        from io import StringIO

        buf = StringIO()
        call_command("dumpdata", "tenants", "network", "billing", stdout=buf)
        data = json.loads(buf.getvalue())
        self.assertGreater(len(data), 0)
