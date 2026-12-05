"""Tests for PPPoE provisioning, portal renewal, and earnings-based pricing."""
from __future__ import annotations

import json
from datetime import timedelta
from decimal import Decimal
from unittest.mock import patch

from django.contrib.auth import get_user_model
from django.test import Client, TestCase
from django.utils import timezone

from apps.accounts.models import Membership
from apps.billing.models import Payment
from apps.network import mikrotik
from apps.network.models import AccessGrant, Customer, Package
from apps.network.provisioning import restore_missing_grants, revoke_grant
from apps.tenants.models import Isp, MpesaConfig, Router
from core.plans import calculate_isp_bill, ensure_subscription_plans

User = get_user_model()


class PppoeAndPricingTests(TestCase):
    def setUp(self):
        ensure_subscription_plans()
        self.isp = Isp.objects.create(name="Fiber Net", slug="fiber-net", currency="KES")
        cfg = MpesaConfig.objects.create(isp=self.isp, enabled=True)
        cfg.set_shortcode("174379")
        cfg.set_consumer_key("ck")
        cfg.set_secret("cs")
        cfg.set_passkey("pk")
        cfg.save()
        self.router = Router.objects.create(
            isp=self.isp,
            name="Core1",
            host="10.70.0.5",
            port=8728,
            api_user="pingota",
            status="connected",
            enabled=True,
        )
        self.router.set_password("pw")
        self.router.save()
        self.owner = User.objects.create_user(username="owner@fiber.ke", email="owner@fiber.ke", password="pw")
        Membership.objects.create(user=self.owner, isp=self.isp, role="owner")
        self.pkg_hs = Package.objects.create(
            isp=self.isp, name="1 Hour", service_type="hotspot", kind="hourly", price=Decimal("10.00"), duration_minutes=60
        )
        self.pkg_ppp = Package.objects.create(
            isp=self.isp, name="10Mbps Home", service_type="pppoe", kind="subscription", price=Decimal("1500.00"), duration_minutes=43200
        )
        self.client = Client()

    def test_admin_add_pppoe_user_and_revoke(self):
        self.client.force_login(self.owner)
        with patch("apps.network.mikrotik.add_pppoe_secret") as mock_add:
            mock_add.return_value = mikrotik.RouterResult(ok=True, message="ok")
            resp = self.client.post(
                "/admin/pppoe/add/",
                {
                    "username": "house-12b",
                    "password": "secret123",
                    "phone": "0712345678",
                    "package_id": str(self.pkg_ppp.id),
                    "router_id": str(self.router.id),
                },
            )
        self.assertEqual(resp.status_code, 302)
        mock_add.assert_called_once()
        grant = AccessGrant.objects.get(isp=self.isp, service_type="pppoe", pppoe_username="house-12b")
        self.assertEqual(grant.state, "active")

        with patch("apps.network.mikrotik.remove_pppoe_secret") as mock_rm:
            revoke_grant(grant, "package ended")
        mock_rm.assert_called_once_with(self.router, "house-12b")
        grant.refresh_from_db()
        self.assertEqual(grant.state, "expired")

    def test_portal_pppoe_checkout_and_settlement(self):
        # Step 1: Unknown PPPoE username must be rejected (no payment form, no Payment created)
        resp_unknown = self.client.post(
            f"/portal/{self.isp.slug}/pppoe/",
            {"action": "lookup", "pppoe_username": "unknown-user"},
        )
        self.assertEqual(resp_unknown.status_code, 200)
        self.assertContains(resp_unknown, "No PPPoE account found")
        self.assertEqual(Payment.objects.filter(isp=self.isp).count(), 0)

        sub = Customer.objects.create(isp=self.isp, pppoe_username="shop-04", phone="0712345678")
        sub.set_pppoe_password("shop-pass")
        sub.save()

        # Step 1 (valid): Sign in / look up existing account
        resp_lookup = self.client.post(
            f"/portal/{self.isp.slug}/pppoe/",
            {"action": "lookup", "pppoe_username": "shop-04"},
        )
        self.assertEqual(resp_lookup.status_code, 200)
        self.assertContains(resp_lookup, "Pay &amp; Renew")

        # Step 2: Pay for the signed-in account
        with patch("apps.billing.mpesa.stk_push") as mock_stk:
            mock_stk.return_value = {"ResponseCode": "0", "CheckoutRequestID": "ws_CO_ppp_1"}
            resp = self.client.post(
                f"/portal/{self.isp.slug}/pppoe/",
                {
                    "action": "pay",
                    "package_id": str(self.pkg_ppp.id),
                    "phone": "0712345678",
                    "provider": "mpesa",
                },
            )
        self.assertEqual(resp.status_code, 302)
        payment = Payment.objects.get(isp=self.isp, checkout_request_id="ws_CO_ppp_1")
        self.assertEqual(payment.customer.pppoe_username, "shop-04")

        payload = json.dumps(
            {
                "Body": {
                    "stkCallback": {
                        "CheckoutRequestID": "ws_CO_ppp_1",
                        "ResultCode": 0,
                        "ResultDesc": "Success",
                        "CallbackMetadata": {
                            "Item": [
                                {"Name": "Amount", "Value": 1500},
                                {"Name": "MpesaReceiptNumber", "Value": "PPP999"},
                                {"Name": "PhoneNumber", "Value": 254712345678},
                            ]
                        },
                    }
                }
            }
        )
        with patch("apps.network.mikrotik.add_pppoe_secret") as mock_add:
            mock_add.return_value = mikrotik.RouterResult(ok=True, message="ok")
            cb = self.client.post(
                f"/payments/mpesa/callback/{self.isp.slug}/{payment.callback_token}/",
                data=payload,
                content_type="application/json",
            )
        self.assertEqual(cb.status_code, 200)
        mock_add.assert_called_once()
        grant = AccessGrant.objects.get(isp=self.isp, pppoe_username="shop-04", state="active")
        self.assertEqual(grant.service_type, "pppoe")

    def test_restore_missing_pppoe_grants_after_reboot(self):
        cust = Customer.objects.create(isp=self.isp, pppoe_username="villa-7")
        cust.set_pppoe_password("pw7")
        cust.save()
        now = timezone.now()
        AccessGrant.objects.create(
            isp=self.isp,
            customer=cust,
            package=self.pkg_ppp,
            router=self.router,
            service_type="pppoe",
            pppoe_username="villa-7",
            state="active",
            started_at=now - timedelta(days=5),
            expires_at=now + timedelta(days=25),
        )
        with patch("apps.network.mikrotik.pppoe_usernames", return_value=set()), patch(
            "apps.network.mikrotik.add_pppoe_secret"
        ) as mock_add:
            restored = restore_missing_grants()
        self.assertEqual(restored, 1)
        mock_add.assert_called_once()

    def test_earnings_based_pricing_calculation(self):
        # 1. Minimum floor KES 200 when no revenue and no PPPoE users
        bill_empty = calculate_isp_bill(self.isp)
        self.assertEqual(bill_empty["total_due"], Decimal("200.00"))

        # 2. KES 50,000 hotspot revenue (2% = KES 1,000) + 10 active PPPoE users (10 * 20 = KES 200) -> KES 1,200
        now = timezone.now()
        Payment.objects.create(
            isp=self.isp,
            package=self.pkg_hs,
            provider="mpesa",
            reference="hs-rev-1",
            amount=Decimal("50000.00"),
            currency="KES",
            status="paid",
            paid_at=now,
        )
        for i in range(10):
            c = Customer.objects.create(isp=self.isp, pppoe_username=f"user-{i}")
            AccessGrant.objects.create(
                isp=self.isp,
                customer=c,
                package=self.pkg_ppp,
                router=self.router,
                service_type="pppoe",
                pppoe_username=f"user-{i}",
                state="active",
                started_at=now,
                expires_at=now + timedelta(days=30),
            )
        bill = calculate_isp_bill(self.isp)
        self.assertEqual(bill["hotspot_fee"], Decimal("1000.00"))
        self.assertEqual(bill["active_pppoe_users"], 10)
        self.assertEqual(bill["pppoe_fee"], Decimal("200.00"))
        self.assertEqual(bill["total_due"], Decimal("1200.00"))
