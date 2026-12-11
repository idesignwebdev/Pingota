"""Tests for the per-ISP data backup (panel download and the cron command)."""
from __future__ import annotations

import json
import tempfile
from decimal import Decimal
from pathlib import Path

from django.contrib.auth import get_user_model
from django.core.cache import cache
from django.core.management import call_command
from django.test import TestCase
from django.urls import reverse

from apps.accounts.models import EmailConfirmed, Membership
from apps.billing.models import Payment
from apps.network.models import Customer, Package, Voucher
from apps.tenants.models import AuditLog, Isp, Router

User = get_user_model()


def _make_operator(isp, username, role):
    user = User.objects.create_user(username=username, email=f"{username}@example.com", password="Password123!")
    EmailConfirmed.objects.create(user=user, email=user.email)
    Membership.objects.create(user=user, isp=isp, role=role)
    return user


class IspBackupTests(TestCase):
    def setUp(self):
        cache.clear()
        self.isp = Isp.objects.create(name="TestNet", slug="testnet", status="active", currency="KES")
        self.other = Isp.objects.create(name="OtherNet", slug="othernet", status="active")
        self.owner = _make_operator(self.isp, "backup-owner", "owner")
        self.tech = _make_operator(self.isp, "backup-tech", "technician")
        self.staff = _make_operator(self.isp, "backup-staff", "staff")
        self.reseller = _make_operator(self.isp, "backup-reseller", "reseller")
        self.router = Router.objects.create(
            isp=self.isp,
            name="Core-A",
            host="10.70.0.2",
            api_user="pingota",
            api_password="router-secret-value",
            install_token="install-token-value",
            tunnel_private_key="tunnel-private-value",
            site_name="Kasarani",
            status="connected",
        )
        Router.objects.create(isp=self.other, name="Foreign-Router", host="10.80.0.2")
        package = Package.objects.create(isp=self.isp, name="Daily", price=Decimal("20.00"), duration_minutes=1440)
        self.customer = Customer.objects.create(
            isp=self.isp,
            mac_address="AA:BB:CC:DD:EE:FF",
            phone="+254700000001",
            pppoe_password="customer-secret-value",
        )
        Voucher.objects.create(isp=self.isp, code="VCH-1111", package=package, state="unused")
        Payment.objects.create(
            isp=self.isp,
            package=package,
            customer=self.customer,
            provider="mpesa",
            reference="REF-1",
            amount=Decimal("20.00"),
            currency="KES",
            status="paid",
            phone="+254700000001",
        )

    def _download(self):
        return self.client.post(reverse("panel:isp_backup"))

    def test_owner_downloads_json_attachment_for_own_isp_only(self):
        self.client.force_login(self.owner)
        resp = self._download()

        self.assertEqual(resp.status_code, 200)
        self.assertIn("application/json", resp["Content-Type"])
        self.assertIn("attachment;", resp["Content-Disposition"])
        self.assertIn("pingota-testnet-", resp["Content-Disposition"])
        self.assertEqual(resp["Cache-Control"], "no-store")

        payload = json.loads(resp.content.decode("utf-8"))
        self.assertEqual(payload["meta"]["isp"]["slug"], "testnet")
        self.assertEqual(payload["meta"]["counts"]["routers"], 1)
        self.assertEqual(payload["meta"]["counts"]["customers"], 1)
        self.assertEqual(payload["meta"]["counts"]["payments"], 1)
        self.assertEqual(payload["meta"]["counts"]["vouchers"], 1)
        self.assertEqual([row["name"] for row in payload["routers"]], ["Core-A"])
        self.assertTrue(
            AuditLog.objects.filter(isp=self.isp, action="isp.backup_download", actor=self.owner).exists()
        )

    def test_payload_carries_no_credentials(self):
        self.client.force_login(self.owner)
        body = self._download().content.decode("utf-8")

        for secret in (
            "router-secret-value",
            "install-token-value",
            "tunnel-private-value",
            "customer-secret-value",
        ):
            self.assertNotIn(secret, body)

    def test_only_owner_may_download(self):
        for user in (self.tech, self.staff, self.reseller):
            self.client.force_login(user)
            self.assertEqual(self._download().status_code, 403)

    def test_anonymous_is_redirected_and_post_is_required(self):
        self.assertEqual(self._download().status_code, 302)
        self.client.force_login(self.owner)
        self.assertEqual(self.client.get(reverse("panel:isp_backup")).status_code, 405)

    def test_object_id_values_serialize(self):
        """Django's User key is an ObjectId on MongoDB; the actor column holds one."""
        from apps.tenants.backup import dump_isp_backup

        class ObjectId:
            def __str__(self):
                return "65f1a2b3c4d5e6f708192a3b"

        body = dump_isp_backup({"audit_log": [{"actor": ObjectId(), "action": "router.reboot"}]})

        self.assertIn("65f1a2b3c4d5e6f708192a3b", body)
        self.assertEqual(json.loads(body)["audit_log"][0]["actor"], "65f1a2b3c4d5e6f708192a3b")

    def test_command_writes_one_file_per_isp(self):
        with tempfile.TemporaryDirectory() as tmp:
            call_command("backup_isp", "--all", "--out", tmp)
            written = sorted(path.name for path in Path(tmp).glob("*.json"))
            self.assertEqual(len(written), 2)
            self.assertTrue(written[0].startswith("pingota-othernet-"))
            self.assertTrue(written[1].startswith("pingota-testnet-"))
            document = json.loads((Path(tmp) / written[1]).read_text(encoding="utf-8"))
            self.assertEqual(document["meta"]["isp"]["slug"], "testnet")
