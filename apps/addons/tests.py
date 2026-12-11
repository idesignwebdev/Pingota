"""Tests for the SMS add-on: gate, wallet, retries, refunds, isolation."""
from __future__ import annotations

from datetime import timedelta
from decimal import Decimal
from unittest.mock import patch

from django.contrib.auth import get_user_model
from django.core.cache import cache
from django.test import TestCase, override_settings
from django.urls import reverse
from django.utils import timezone

from apps.accounts.models import EmailConfirmed, Membership
from apps.addons.models import (
    Addon,
    PlatformSMSConfig,
    SMSLog,
    SMSProviderConfig,
    SMSTopup,
    TenantAddon,
    Wallet,
    WalletTransaction,
)
from apps.addons.providers import ProviderSendResult
from apps.addons.services import (
    credit_wallet,
    message_parts,
    normalise_phone,
    process_sms_log,
    reconcile_sms_deliveries,
    send_sms,
    settle_topup,
)
from apps.tenants.models import Isp, PlatformAuditLog

User = get_user_model()


def make_operator(isp, username, role="owner"):
    user = User.objects.create_user(username=username, password="Password123!", email=f"{username}@example.com")
    EmailConfirmed.objects.create(user=user, email=user.email)
    Membership.objects.create(user=user, isp=isp, role=role)
    return user


class FakeProvider:
    def __init__(self, ok=True, message_id="msg-1", error=""):
        self.ok = ok
        self.message_id = message_id
        self.error = error
        self.calls = []

    def send(self, to, text, sender_id=""):
        self.calls.append((to, text, sender_id))
        if self.ok:
            return ProviderSendResult(ok=True, message="sent", message_id=self.message_id, provider="fake")
        return ProviderSendResult(ok=False, error=self.error or "provider down", provider="fake")


class SMSBase(TestCase):
    def setUp(self):
        cache.clear()
        self.isp = Isp.objects.create(name="Alpha Net", slug="alpha", status="active", support_phone="0712345678")
        self.other = Isp.objects.create(name="Beta Net", slug="beta", status="active")
        self.owner = make_operator(self.isp, "alpha-owner")
        self.other_owner = make_operator(self.other, "beta-owner")
        self.addon, _ = Addon.objects.update_or_create(
            code="sms", defaults={"name": "SMS notifications", "price": Decimal("1.00"), "active": True}
        )
        self.tenant_addon = TenantAddon.objects.create(
            isp=self.isp, addon=self.addon, status="active", mode="platform"
        )
        self.wallet = Wallet.objects.create(isp=self.isp, balance=Decimal("100.00"))

    def enable_own(self, enabled=True):
        self.tenant_addon.mode = "own_provider"
        self.tenant_addon.save(update_fields=["mode"])
        config = SMSProviderConfig.objects.create(
            isp=self.isp, provider="africastalking", username="alpha", sender_id="ALPHA", enabled=enabled
        )
        config.set_api_key("test-key")
        config.save()
        return config


class PhoneAndPartsTests(TestCase):
    def test_phone_normalisation(self):
        for raw in ("0712345678", "+254712345678", "254712345678", "0712 345 678", "712345678"):
            self.assertEqual(normalise_phone(raw), "254712345678")
        with self.assertRaises(ValueError):
            normalise_phone("12345")

    def test_parts(self):
        self.assertEqual(message_parts("a" * 160), 1)
        self.assertEqual(message_parts("a" * 161), 2)
        self.assertEqual(message_parts("a" * 306), 2)
        self.assertEqual(message_parts("a" * 307), 3)
        self.assertEqual(message_parts("你" * 70), 1)
        self.assertEqual(message_parts("你" * 71), 2)


class GateTests(SMSBase):
    def test_disabled_tenant_gets_clear_error_and_no_queue(self):
        TenantAddon.objects.filter(pk=self.tenant_addon.pk).update(status="disabled")
        result = send_sms(self.isp, "0712345678", "Hello", "voucher_resend")
        self.assertFalse(result.ok)
        self.assertEqual(result.code, "addon_disabled")
        self.assertIn("not enabled", result.message)
        self.assertEqual(SMSLog.objects.count(), 0)

    def test_expired_addon_is_disabled(self):
        TenantAddon.objects.filter(pk=self.tenant_addon.pk).update(
            expires_at=timezone.now() - timedelta(minutes=1)
        )
        result = send_sms(self.isp, "0712345678", "Hello", "test")
        self.assertFalse(result.ok)
        self.assertEqual(result.code, "addon_disabled")

    def test_own_provider_requires_configuration(self):
        self.tenant_addon.mode = "own_provider"
        self.tenant_addon.save(update_fields=["mode"])
        result = send_sms(self.isp, "0712345678", "Hello", "test")
        self.assertFalse(result.ok)
        self.assertEqual(result.code, "provider_missing")


class PlatformModeTests(SMSBase):
    @override_settings(SMS_INLINE_DELIVERY=False)
    def test_wallet_debit_and_queue(self):
        result = send_sms(self.isp, "0712345678", "A" * 161, "voucher_resend")
        self.assertTrue(result.ok)
        self.wallet.refresh_from_db()
        self.assertEqual(self.wallet.balance, Decimal("98.00"))
        row = SMSLog.objects.get()
        self.assertEqual(row.parts, 2)
        self.assertEqual(row.cost, Decimal("2.00"))
        self.assertEqual(row.status, "queued")
        self.assertEqual(row.mode, "platform")

    @override_settings(SMS_INLINE_DELIVERY=False)
    def test_low_balance_refuses_before_queue(self):
        self.wallet.balance = Decimal("0.50")
        self.wallet.save(update_fields=["balance"])
        result = send_sms(self.isp, "0712345678", "Hello", "test")
        self.assertFalse(result.ok)
        self.assertEqual(result.code, "low_balance")
        self.assertEqual(SMSLog.objects.count(), 0)

    def test_failed_send_retries_then_refunds(self):
        result = send_sms(self.isp, "0712345678", "Hello", "test")
        self.assertTrue(result.ok)
        row = result.log
        self.wallet.refresh_from_db()
        self.assertEqual(self.wallet.balance, Decimal("99.00"))

        with override_settings(SMS_INLINE_DELIVERY=False), self.settings(SMS_MAX_ATTEMPTS=2):
            from unittest.mock import patch

            with patch("apps.addons.services.provider_for", return_value=FakeProvider(ok=False)):
                process_sms_log(row.pk)
                row.refresh_from_db()
                self.assertEqual(row.status, "queued")
                self.assertEqual(row.attempts, 1)
                process_sms_log(row.pk)
                row.refresh_from_db()
        self.assertEqual(row.status, "failed")
        self.assertIsNotNone(row.refunded_at)
        self.wallet.refresh_from_db()
        self.assertEqual(self.wallet.balance, Decimal("100.00"))
        self.assertTrue(
            WalletTransaction.objects.filter(isp=self.isp, type="refund", reference=f"sms-refund:{row.pk}").exists()
        )

    def test_success_marks_sent_with_provider_id(self):
        result = send_sms(self.isp, "0712345678", "Hello", "test")
        with override_settings(SMS_INLINE_DELIVERY=False):
            from unittest.mock import patch

            with patch("apps.addons.services.provider_for", return_value=FakeProvider()):
                process_sms_log(result.log.pk)
        result.log.refresh_from_db()
        self.assertEqual(result.log.status, "sent")
        self.assertEqual(result.log.provider_message_id, "msg-1")

    def test_daily_cap(self):
        self.tenant_addon.daily_cap = 1
        self.tenant_addon.save(update_fields=["daily_cap"])
        first = send_sms(self.isp, "0712345678", "One", "test")
        self.assertTrue(first.ok)
        second = send_sms(self.isp, "0712345678", "Two", "test")
        self.assertFalse(second.ok)
        self.assertEqual(second.code, "daily_cap")

    @override_settings(SMS_RATE_PER_MINUTE=1)
    def test_rate_limit(self):
        self.tenant_addon.daily_cap = 100
        self.tenant_addon.save(update_fields=["daily_cap"])
        first = send_sms(self.isp, "0712345678", "One", "test")
        self.assertTrue(first.ok)
        second = send_sms(self.isp, "0712345678", "Two", "test")
        self.assertFalse(second.ok)
        self.assertEqual(second.code, "rate_limited")

    def test_low_balance_warning_sent_once(self):
        from unittest.mock import patch

        self.wallet.balance = Decimal("51.00")
        self.wallet.low_balance_threshold = Decimal("50.00")
        self.wallet.save(update_fields=["balance", "low_balance_threshold"])
        with patch("core.mailer.send_raw") as mock_mail:
            send_sms(self.isp, "0712345678", "Hello", "test")
            send_sms(self.isp, "0712345678", "Again", "test")
        self.assertEqual(mock_mail.call_count, 1)
        self.wallet.refresh_from_db()
        self.assertIsNotNone(self.wallet.low_balance_warned_at)


class OwnProviderTests(SMSBase):
    def test_nothing_is_charged(self):
        self.enable_own()
        result = send_sms(self.isp, "0712345678", "Hello", "test")
        self.assertTrue(result.ok)
        self.wallet.refresh_from_db()
        self.assertEqual(self.wallet.balance, Decimal("100.00"))
        row = SMSLog.objects.get()
        self.assertEqual(row.cost, Decimal("0.00"))
        self.assertEqual(row.mode, "own_provider")
        self.assertEqual(row.sender_id, "ALPHA")


class _FakeResponse:
    def __init__(self, body, status_code=200):
        self._body = body
        self.status_code = status_code
        self.content = b"{}" if body is not None else b""

    def json(self):
        return self._body


class _FakeClient:
    response = None
    calls = []

    def __init__(self, timeout=None):
        pass

    def __enter__(self):
        return self

    def __exit__(self, *args):
        return False

    def post(self, url, **kwargs):
        type(self).calls.append(("POST", url, kwargs))
        return type(self).response

    def get(self, url, **kwargs):
        type(self).calls.append(("GET", url, kwargs))
        return type(self).response


class OwnProviderAdapterTests(SMSBase):
    def _config(self, provider, username="partner-1", sender_id="ALPHA", with_key=True):
        config = SMSProviderConfig.objects.create(
            isp=self.isp, provider=provider, username=username, sender_id=sender_id, enabled=True
        )
        if with_key:
            config.set_api_key("test-key")
            config.save()
        return config

    def _send(self, provider_obj, body, status_code=200):
        _FakeClient.response = _FakeResponse(body, status_code)
        _FakeClient.calls = []
        with patch("apps.addons.providers.httpx.Client", _FakeClient):
            return provider_obj.send("254712345678", "Hello there", sender_id="ALPHA")

    def test_textsms_success_and_payload(self):
        from apps.addons.providers import TextSMSProvider

        result = self._send(
            TextSMSProvider(self._config("textsms")),
            {"responses": [{"respose-code": 200, "response-description": "Success", "messageid": 8290842}]},
        )
        self.assertTrue(result.ok)
        self.assertEqual(result.message_id, "8290842")
        self.assertEqual(result.provider, "textsms")
        _method, url, kwargs = _FakeClient.calls[0]
        self.assertIn("sms.textsms.co.ke", url)
        self.assertEqual(kwargs["json"]["partnerID"], "partner-1")
        self.assertEqual(kwargs["json"]["apikey"], "test-key")
        self.assertEqual(kwargs["json"]["shortcode"], "ALPHA")
        self.assertEqual(kwargs["json"]["mobile"], "254712345678")

    def test_textsms_error_code_is_failure(self):
        from apps.addons.providers import TextSMSProvider

        result = self._send(
            TextSMSProvider(self._config("textsms")),
            {"responses": [{"respose-code": 1006, "response-description": "Invalid credentials"}]},
        )
        self.assertFalse(result.ok)
        self.assertIn("Invalid credentials", result.error)
        self.assertFalse(result.retryable)

    def test_textsms_system_error_is_retryable(self):
        from apps.addons.providers import TextSMSProvider

        result = self._send(
            TextSMSProvider(self._config("textsms")),
            {"responses": [{"respose-code": 4090, "response-description": "Internal Error"}]},
        )
        self.assertFalse(result.ok)
        self.assertTrue(result.retryable)

    def test_textsms_missing_sender_never_calls_the_api(self):
        from apps.addons.providers import TextSMSProvider

        config = self._config("textsms", sender_id="")
        _FakeClient.calls = []
        with patch("apps.addons.providers.httpx.Client", _FakeClient):
            result = TextSMSProvider(config).send("254712345678", "Hi", sender_id="")
        self.assertEqual(_FakeClient.calls, [])
        self.assertFalse(result.ok)
        self.assertFalse(result.retryable)
        self.assertIn("Sender ID is missing", result.error)

    def test_textsms_delivery_report_and_balance(self):
        from apps.addons.providers import TextSMSProvider

        provider = TextSMSProvider(self._config("textsms"))
        _FakeClient.response = _FakeResponse(
            {
                "response-code": 200,
                "message-id": "8290842",
                "delivery-status": 32,
                "delivery-description": "DeliveredToTerminal",
            }
        )
        _FakeClient.calls = []
        with patch("apps.addons.providers.httpx.Client", _FakeClient):
            state, _cause = provider.delivery_report("8290842")
        self.assertEqual(state, "delivered")
        _method, url, kwargs = _FakeClient.calls[0]
        self.assertIn("sms.textsms.co.ke/api/services/getdlr/", url)
        self.assertEqual(kwargs["json"]["messageID"], "8290842")

        _FakeClient.response = _FakeResponse({"response-code": 1008, "response-description": "No Delivery Report"})
        with patch("apps.addons.providers.httpx.Client", _FakeClient):
            state, _cause = provider.delivery_report("8290842")
        self.assertEqual(state, "pending")

        _FakeClient.response = _FakeResponse({"response-code": 200, "credit": "545.00", "partner-id": "partner-1"})
        with patch("apps.addons.providers.httpx.Client", _FakeClient):
            self.assertEqual(provider.balance(), "545.00")

    def test_africastalking_success_status_code_and_plus_number(self):
        from apps.addons.providers import AfricaTalkingProvider

        result = self._send(
            AfricaTalkingProvider(self._config("africastalking")),
            {
                "SMSMessageData": {
                    "Message": "Sent to 1/1",
                    "Recipients": [
                        {"statusCode": 101, "status": "Sent", "messageId": "ATXid_1", "number": "+254712345678"}
                    ],
                }
            },
        )
        self.assertTrue(result.ok)
        self.assertEqual(result.message_id, "ATXid_1")
        _method, url, kwargs = _FakeClient.calls[0]
        self.assertIn("api.africastalking.com/version1/messaging", url)
        self.assertEqual(kwargs["data"]["to"], "+254712345678")
        self.assertEqual(kwargs["headers"]["apiKey"], "test-key")

    def test_africastalking_failure_code_and_empty_recipients_fail(self):
        from apps.addons.providers import AfricaTalkingProvider

        provider = AfricaTalkingProvider(self._config("africastalking"))
        low_balance = self._send(
            provider,
            {"SMSMessageData": {"Recipients": [{"statusCode": 405, "status": "InsufficientBalance"}]}},
        )
        self.assertFalse(low_balance.ok)
        self.assertFalse(low_balance.retryable)
        empty = self._send(
            provider,
            {"SMSMessageData": {"Message": "Sent to 0/1", "Recipients": []}},
        )
        self.assertFalse(empty.ok)

    def test_africastalking_sandbox_username_uses_sandbox_host(self):
        from apps.addons.providers import AfricaTalkingProvider

        result = self._send(
            AfricaTalkingProvider(self._config("africastalking", username="sandbox")),
            {"SMSMessageData": {"Recipients": [{"statusCode": 101, "status": "Sent", "messageId": "ATXid_2"}]}},
        )
        self.assertTrue(result.ok)
        _method, url, _kwargs = _FakeClient.calls[0]
        self.assertIn("api.sandbox.africastalking.com/version1/messaging", url)

    def test_zetatel_missing_sender_and_unicode_type(self):
        from apps.addons.providers import ZetatelProvider

        config = self._config("zetatel", username="myuser", sender_id="")
        _FakeClient.calls = []
        with patch("apps.addons.providers.httpx.Client", _FakeClient):
            missing = ZetatelProvider(config).send("254712345678", "Hi", sender_id="")
        self.assertEqual(_FakeClient.calls, [])
        self.assertFalse(missing.ok)
        self.assertFalse(missing.retryable)

        # _send always texts "Hello there"; verify unicode via a direct call.
        _FakeClient.response = _FakeResponse(
            {"status": "success", "transactionId": "999889", "statusCode": "200"}
        )
        _FakeClient.calls = []
        with patch("apps.addons.providers.httpx.Client", _FakeClient):
            sent = ZetatelProvider(config).send("254712345678", "Jambo 😀", sender_id="ALPHA")
        self.assertTrue(sent.ok)
        _method, _url, kwargs = _FakeClient.calls[0]
        self.assertEqual(kwargs["data"]["msgType"], "unicode")

    def test_zetatel_balance_reads_sms_balance(self):
        from apps.addons.providers import ZetatelProvider

        _FakeClient.response = _FakeResponse(
            {"response": {"status": "success", "code": "200", "account": {"smsBalance": "42"}}}
        )
        with patch("apps.addons.providers.httpx.Client", _FakeClient):
            balance = ZetatelProvider(self._config("zetatel", username="myuser")).balance()
        self.assertEqual(balance, "42")

    def test_mobitech_success_and_header(self):
        from apps.addons.providers import MobitechProvider

        result = self._send(
            MobitechProvider(self._config("mobitech", username="")),
            [{"status_code": "1000", "status_desc": "Success", "message_id": 70055777}],
        )
        self.assertTrue(result.ok)
        self.assertEqual(result.message_id, "70055777")
        self.assertEqual(result.provider, "mobitech")
        _method, url, kwargs = _FakeClient.calls[0]
        self.assertIn("textapi.mobitechtechnologies.com/sms/sendsms", url)
        self.assertEqual(kwargs["headers"]["h_api_key"], "test-key")
        self.assertEqual(kwargs["json"]["service_id"], 0)
        self.assertEqual(kwargs["json"]["sender_name"], "ALPHA")
        self.assertEqual(kwargs["json"]["mobile"], "254712345678")

    def test_mobitech_error_code_is_failure(self):
        from apps.addons.providers import MobitechProvider

        result = self._send(
            MobitechProvider(self._config("mobitech", username="")),
            [{"status_code": "1004", "status_desc": "Low bulk credits"}],
        )
        self.assertFalse(result.ok)
        self.assertIn("Low bulk credits", result.error)
        # Docs: retry only on 1005; low credit needs a top-up, not a retry.
        self.assertFalse(result.retryable)

    def test_mobitech_system_error_is_retryable(self):
        from apps.addons.providers import MobitechProvider

        result = self._send(
            MobitechProvider(self._config("mobitech", username="")),
            [{"status_code": 1005, "status_desc": "Internal system error"}],
        )
        self.assertFalse(result.ok)
        self.assertTrue(result.retryable)

    def test_mobitech_missing_sender_never_calls_the_api(self):
        from apps.addons.providers import MobitechProvider

        config = self._config("mobitech", username="", sender_id="")
        _FakeClient.calls = []
        with patch("apps.addons.providers.httpx.Client", _FakeClient):
            result = MobitechProvider(config).send("254712345678", "Hi", sender_id="")
        self.assertEqual(_FakeClient.calls, [])
        self.assertFalse(result.ok)
        self.assertFalse(result.retryable)
        self.assertIn("Sender ID is missing", result.error)

    def test_mobitech_delivery_report_uses_getdlr(self):
        from apps.addons.providers import MobitechProvider

        _FakeClient.response = _FakeResponse(
            {
                "status": "ok",
                "status_message": "record found",
                "data": {"message_id": "70055777", "dlr_status": "17", "dlr_desc": "NOT_DELIVERED"},
            }
        )
        _FakeClient.calls = []
        with patch("apps.addons.providers.httpx.Client", _FakeClient):
            state, cause = MobitechProvider(self._config("mobitech", username="")).delivery_report("70055777")
        self.assertEqual((state, cause), ("failed", "NOT_DELIVERED"))
        _method, url, kwargs = _FakeClient.calls[0]
        self.assertIn("textapi.mobitechtechnologies.com/sms/getdlr", url)
        self.assertEqual(kwargs["params"]["message_id"], "70055777")
        self.assertEqual(kwargs["headers"]["api_key"], "test-key")

    def test_mobitech_platform_delivery_failure_refunds_the_wallet(self):
        config = PlatformSMSConfig.objects.create(
            provider="mobitech", sender_id="PINGOTA", enabled=True
        )
        config.set_api_key("platform-key")
        config.save()
        row = SMSLog.objects.create(
            isp=self.isp,
            to="254712345678",
            purpose="voucher_resend",
            body="Your voucher code is TEST1.",
            parts=2,
            cost=Decimal("2.00"),
            status="sent",
            mode="platform",
            provider="mobitech",
            provider_message_id="70055777",
            sent_at=timezone.now() - timedelta(minutes=5),
        )
        with patch("apps.addons.services.MobitechProvider") as provider_cls:
            provider_cls.return_value.delivery_report.return_value = ("failed", "AbsentSubscriber")
            self.assertEqual(reconcile_sms_deliveries(), 1)
            # A second run must not refund twice.
            self.assertEqual(reconcile_sms_deliveries(), 0)
        row.refresh_from_db()
        self.assertEqual(row.delivery_status, "failed")
        self.assertIsNotNone(row.refunded_at)
        self.wallet.refresh_from_db()
        self.assertEqual(self.wallet.balance, Decimal("102.00"))

    def test_zetatel_success_and_payload(self):
        from apps.addons.providers import ZetatelProvider

        result = self._send(
            ZetatelProvider(self._config("zetatel", username="myuser")),
            {"status": "success", "transactionId": "999888", "statusCode": "200", "reason": "success"},
        )
        self.assertTrue(result.ok)
        self.assertEqual(result.message_id, "999888")
        self.assertEqual(result.provider, "zetatel")
        _method, url, kwargs = _FakeClient.calls[0]
        self.assertIn("portal.zettatel.com", url)
        self.assertEqual(kwargs["data"]["userid"], "myuser")
        self.assertEqual(kwargs["data"]["sendMethod"], "quick")
        self.assertEqual(kwargs["data"]["senderid"], "ALPHA")
        self.assertEqual(kwargs["headers"]["apikey"], "test-key")

    def test_zetatel_missing_key_is_failure(self):
        from apps.addons.providers import ZetatelProvider

        result = ZetatelProvider(self._config("zetatel", with_key=False)).send("254712345678", "Hi")
        self.assertFalse(result.ok)
        self.assertIn("missing", result.error)

    def test_zetatel_invalid_mobile_is_not_a_send(self):
        from apps.addons.providers import ZetatelProvider

        result = self._send(
            ZetatelProvider(self._config("zetatel")),
            {
                "status": "success",
                "mobile": "",
                "invalidMobile": "254712345678",
                "transactionId": "999888",
                "statusCode": "200",
                "reason": "success",
            },
        )
        self.assertFalse(result.ok)
        self.assertIn("invalid", result.error)

    def test_zetatel_failure_status_wins_over_200_code(self):
        from apps.addons.providers import ZetatelProvider

        result = self._send(
            ZetatelProvider(self._config("zetatel")),
            {"status": "failed", "statusCode": "200", "reason": "Sender not approved"},
        )
        self.assertFalse(result.ok)
        self.assertIn("Sender not approved", result.error)

    def test_zetatel_delivery_report_reads_failed_cause(self):
        import datetime as _dt

        from apps.addons.providers import ZetatelProvider

        _FakeClient.response = _FakeResponse(
            {
                "response": {
                    "status": "success",
                    "code": "200",
                    "report_statusList": [
                        {"status": {"uuId": "txn-1", "Status": "FAILED", "Cause": "Unknown User"}}
                    ],
                }
            }
        )
        _FakeClient.calls = []
        with patch("apps.addons.providers.httpx.Client", _FakeClient):
            state, cause = ZetatelProvider(self._config("zetatel")).delivery_report(
                "txn-1", _dt.date(2026, 12, 10), _dt.date(2026, 12, 12)
            )
        self.assertEqual(state, "failed")
        self.assertEqual(cause, "Unknown User")
        _method, url, _kwargs = _FakeClient.calls[0]
        self.assertIn("/SMSApi/reports/status", url)

    def test_reconcile_marks_undelivered_sms_failed_on_the_page(self):
        self._config("zetatel")
        row = SMSLog.objects.create(
            isp=self.isp,
            to="254712345678",
            purpose="voucher_resend",
            body="Your voucher code is TEST1.",
            status="sent",
            mode="own_provider",
            provider="zetatel",
            provider_message_id="txn-undelivered",
            sent_at=timezone.now() - timedelta(minutes=5),
        )
        with patch("apps.addons.services.ZetatelProvider") as provider_cls:
            provider_cls.return_value.delivery_report.return_value = ("failed", "Sender not approved")
            self.assertEqual(reconcile_sms_deliveries(), 1)
        row.refresh_from_db()
        self.assertEqual(row.delivery_status, "failed")
        self.assertEqual(row.error, "Sender not approved")
        self.client.force_login(self.owner)
        resp = self.client.get(reverse("panel:notifications_home"))
        self.assertContains(resp, "Sender not approved")

    def test_reconcile_textsms_delivery_failure(self):
        self._config("textsms")
        row = SMSLog.objects.create(
            isp=self.isp,
            to="254712345678",
            purpose="voucher_resend",
            body="Your voucher code is TEST1.",
            status="sent",
            mode="own_provider",
            provider="textsms",
            provider_message_id="8290842",
            sent_at=timezone.now() - timedelta(minutes=5),
        )
        with patch("apps.addons.services.TextSMSProvider") as provider_cls:
            provider_cls.return_value.delivery_report.return_value = ("failed", "AbsentSubscriber")
            self.assertEqual(reconcile_sms_deliveries(), 1)
        row.refresh_from_db()
        self.assertEqual(row.delivery_status, "failed")
        self.assertEqual(row.error, "AbsentSubscriber")

    def test_platform_mobitech_config_drives_platform_mode_sends(self):
        from apps.addons.providers import MobitechProvider, provider_for

        config = PlatformSMSConfig.objects.create(
            provider="mobitech", sender_id="PINGOTA", enabled=True
        )
        config.set_api_key("platform-key")
        config.save()
        provider = provider_for(self.isp, self.tenant_addon)
        self.assertIsInstance(provider, MobitechProvider)
        result = self._send(
            provider,
            [{"status_code": "1000", "status_desc": "Success", "message_id": 777}],
        )
        self.assertTrue(result.ok)
        self.assertEqual(result.provider, "mobitech")
        self.assertEqual(result.message_id, "777")
        _method, _url, kwargs = _FakeClient.calls[0]
        self.assertEqual(kwargs["headers"]["h_api_key"], "platform-key")

    def test_provider_for_dispatches_each_configured_provider(self):
        from apps.addons.providers import (
            AfricaTalkingProvider,
            MobitechProvider,
            TextSMSProvider,
            WebhookSMSProvider,
            ZetatelProvider,
            provider_for,
        )

        self.tenant_addon.mode = "own_provider"
        self.tenant_addon.save(update_fields=["mode"])
        for value, cls in [
            ("africastalking", AfricaTalkingProvider),
            ("textsms", TextSMSProvider),
            ("mobitech", MobitechProvider),
            ("zetatel", ZetatelProvider),
            ("webhook", WebhookSMSProvider),
        ]:
            with self.subTest(provider=value):
                SMSProviderConfig.objects.filter(isp=self.isp).delete()
                self._config(value)
                self.assertIsInstance(provider_for(self.isp, self.tenant_addon), cls)


class TopupTests(SMSBase):
    def test_callback_settlement_is_idempotent(self):
        topup = SMSTopup.objects.create(
            isp=self.isp, reference="SMS-TEST", amount=Decimal("250.00"), phone="254712345678"
        )
        settle_topup(topup, receipt="QK123", raw={})
        settle_topup(topup, receipt="QK123", raw={})
        self.wallet.refresh_from_db()
        self.assertEqual(self.wallet.balance, Decimal("350.00"))
        self.assertEqual(
            WalletTransaction.objects.filter(isp=self.isp, reference="topup:SMS-TEST").count(), 1
        )
        topup.refresh_from_db()
        self.assertEqual(topup.status, "paid")

    def test_wallet_callback_rejects_bad_token_and_credits_once(self):
        topup = SMSTopup.objects.create(
            isp=self.isp, reference="SMS-CB", amount=Decimal("100.00"), phone="254712345678"
        )
        bad = self.client.post(
            reverse("payments:wallet_mpesa_callback", args=[topup.reference, "wrong"]),
            data="{}",
            content_type="application/json",
        )
        self.assertEqual(bad.status_code, 403)
        payload = {
            "Body": {
                "stkCallback": {
                    "ResultCode": 0,
                    "CheckoutRequestID": "checkout-1",
                    "CallbackMetadata": {
                        "Item": [
                            {"Name": "Amount", "Value": 100},
                            {"Name": "MpesaReceiptNumber", "Value": "QK999"},
                        ]
                    },
                }
            }
        }
        url = reverse("payments:wallet_mpesa_callback", args=[topup.reference, topup.callback_token])
        for _ in range(2):
            resp = self.client.post(url, data=payload, content_type="application/json")
            self.assertEqual(resp.status_code, 200)
        self.wallet.refresh_from_db()
        self.assertEqual(self.wallet.balance, Decimal("200.00"))

    @override_settings(
        PAYSTACK_SECRET_KEY="sk_test_platform",
        MPESA_PLATFORM_SHORTCODE="",
        MPESA_PLATFORM_CONSUMER_KEY="",
        MPESA_PLATFORM_CONSUMER_SECRET="",
        MPESA_PLATFORM_PASSKEY="",
    )
    @patch("apps.web.sms_views.paystack.initialize_topup")
    def test_paystack_topup_starts_a_labelled_platform_checkout(self, initialize):
        def fake_initialize(topup, *, email, callback_url):
            return {"authorization_url": "https://checkout.paystack.com/sms", "reference": topup.reference}

        initialize.side_effect = fake_initialize
        self.client.force_login(self.owner)
        response = self.client.post(
            reverse("panel:sms_topup"),
            {"provider": "paystack", "amount": "500", "email": "ops@example.com"},
        )
        self.assertRedirects(response, "https://checkout.paystack.com/sms", fetch_redirect_response=False)
        topup = SMSTopup.objects.get()
        self.assertEqual(topup.provider, "paystack")
        self.assertEqual(topup.status, "pending")
        self.assertEqual(topup.checkout_url, "https://checkout.paystack.com/sms")
        self.assertTrue(topup.reference.startswith("SMS-"))
        _args, kwargs = initialize.call_args
        self.assertEqual(kwargs["email"], "ops@example.com")
        self.assertTrue(kwargs["callback_url"].endswith("/payments/wallet/callback/"))

    @override_settings(
        PAYSTACK_SECRET_KEY="",
        MPESA_PLATFORM_SHORTCODE="600000",
        MPESA_PLATFORM_CONSUMER_KEY="ck",
        MPESA_PLATFORM_CONSUMER_SECRET="cs",
        MPESA_PLATFORM_PASSKEY="pk",
    )
    @patch("apps.web.sms_views.mpesa.stk_push_topup")
    def test_mpesa_topup_still_uses_the_platform_till(self, stk_push):
        stk_push.return_value = {"CheckoutRequestID": "ws_CO_sms"}
        self.client.force_login(self.owner)
        response = self.client.post(
            reverse("panel:sms_topup"),
            {"provider": "mpesa", "amount": "500", "phone": "0712 345 678"},
        )
        self.assertEqual(response.status_code, 302)
        topup = SMSTopup.objects.get()
        self.assertEqual(topup.provider, "mpesa")
        self.assertEqual(topup.checkout_request_id, "ws_CO_sms")
        self.assertEqual(topup.phone, "254712345678")

    @override_settings(
        PAYSTACK_SECRET_KEY="",
        MPESA_PLATFORM_SHORTCODE="",
        MPESA_PLATFORM_CONSUMER_KEY="",
        MPESA_PLATFORM_CONSUMER_SECRET="",
        MPESA_PLATFORM_PASSKEY="",
    )
    def test_topup_with_no_platform_rail_set_up_creates_no_row(self):
        self.client.force_login(self.owner)
        response = self.client.post(
            reverse("panel:sms_topup"),
            {"provider": "mpesa", "amount": "500", "phone": "0712 345 678"},
        )
        self.assertEqual(response.status_code, 302)
        self.assertEqual(SMSTopup.objects.count(), 0)

    @override_settings(PAYSTACK_SECRET_KEY="sk_test_platform", PAYSTACK_WEBHOOK_SECRET="whsec_platform")
    @patch("apps.billing.views.paystack.verify_platform")
    def test_paystack_webhook_credits_the_wallet_once(self, verify):
        import hashlib
        import hmac
        import json as _json
        import time as _time

        topup = SMSTopup.objects.create(
            isp=self.isp, reference="SMS-PS-CB", provider="paystack", amount=Decimal("500.00")
        )
        verify.return_value = {
            "id": 4242,
            "reference": topup.reference,
            "status": "success",
            "amount": 50000,
            "currency": "KES",
        }
        payload = {
            "event": "charge.success",
            "data": {
                "id": 4242,
                "reference": topup.reference,
                "metadata": {"purpose": "sms_addon", "kind": "sms_topup", "isp": self.isp.slug},
            },
        }
        raw = _json.dumps(payload).encode()
        timestamp = int(_time.time())
        digest = hmac.new(
            b"whsec_platform", str(timestamp).encode() + b"." + raw, hashlib.sha512
        ).hexdigest()
        headers = {"paystack-signature": f"t={timestamp},v1=whk_platform:{digest}"}
        # The one platform webhook URL may point at either path; both settle.
        for url in (
            reverse("payments:wallet_paystack_webhook"),
            reverse("payments:plan_paystack_webhook"),
        ):
            resp = self.client.post(url, data=raw, content_type="application/json", headers=headers)
            self.assertEqual(resp.status_code, 200)
        self.wallet.refresh_from_db()
        self.assertEqual(self.wallet.balance, Decimal("600.00"))
        topup.refresh_from_db()
        self.assertEqual(topup.status, "paid")
        self.assertEqual(topup.provider_reference, "4242")

    @override_settings(PAYSTACK_SECRET_KEY="sk_test_platform")
    def test_paystack_topup_initialize_is_labelled_sms_addon(self):
        from apps.billing import paystack as paystack_module

        topup = SMSTopup(
            isp=self.isp, reference="SMS-LABEL", provider="paystack", amount=Decimal("500.00")
        )
        with patch("apps.billing.paystack._initialize", return_value={}) as init:
            paystack_module.initialize_topup(topup, email="ops@example.com", callback_url="https://x/callback/")
        kwargs = init.call_args.kwargs
        self.assertEqual(kwargs["secret"], "sk_test_platform")
        self.assertEqual(kwargs["metadata"]["purpose"], "sms_addon")
        self.assertEqual(kwargs["metadata"]["kind"], "sms_topup")


class SMSPageIsolationTests(SMSBase):
    def test_owner_page_only_shows_own_wallet(self):
        Wallet.objects.create(isp=self.other, balance=Decimal("999.00"))
        self.client.force_login(self.owner)
        resp = self.client.get(reverse("panel:notifications_home"))
        self.assertEqual(resp.status_code, 200)
        self.assertContains(resp, "KES 100.00")
        self.assertNotContains(resp, "999.00")

    def test_other_tenant_topup_state_is_404(self):
        topup = SMSTopup.objects.create(
            isp=self.other, reference="SMS-OTHER", amount=Decimal("50.00"), phone="254712345678"
        )
        self.client.force_login(self.owner)
        resp = self.client.get(reverse("panel:sms_topup_status", args=[topup.reference]))
        self.assertEqual(resp.status_code, 404)

    def test_staff_cannot_open_owner_billing_page(self):
        staff = make_operator(self.isp, "alpha-staff", "staff")
        self.client.force_login(staff)
        self.assertEqual(self.client.get(reverse("panel:notifications_home")).status_code, 403)

    def test_sms_section_lives_on_notifications_page(self):
        self.client.force_login(self.owner)
        resp = self.client.get(reverse("panel:notifications_home"))
        self.assertEqual(resp.status_code, 200)
        self.assertContains(resp, 'id="sms"')
        self.assertContains(resp, "Wallet transactions")
        self.assertContains(resp, "Sent messages")
        # The old standalone SMS page is gone.
        self.assertEqual(self.client.get("/admin/sms/").status_code, 404)

    @override_settings(
        PAYSTACK_SECRET_KEY="sk_test_platform",
        MPESA_PLATFORM_SHORTCODE="",
        MPESA_PLATFORM_CONSUMER_KEY="",
        MPESA_PLATFORM_CONSUMER_SECRET="",
        MPESA_PLATFORM_PASSKEY="",
    )
    def test_wallet_offers_paystack_when_only_paystack_is_set_up(self):
        self.client.force_login(self.owner)
        resp = self.client.get(reverse("panel:notifications_home"))
        self.assertContains(resp, 'id="sms-topup-form"')
        self.assertContains(resp, 'id="topup_email"')
        self.assertNotContains(resp, 'id="topup_phone"')

    @override_settings(
        PAYSTACK_SECRET_KEY="",
        MPESA_PLATFORM_SHORTCODE="600000",
        MPESA_PLATFORM_CONSUMER_KEY="ck",
        MPESA_PLATFORM_CONSUMER_SECRET="cs",
        MPESA_PLATFORM_PASSKEY="pk",
    )
    def test_wallet_offers_mpesa_when_only_daraja_is_set_up(self):
        self.client.force_login(self.owner)
        resp = self.client.get(reverse("panel:notifications_home"))
        self.assertContains(resp, 'id="topup_phone"')
        self.assertNotContains(resp, 'id="topup_email"')

    @override_settings(
        PAYSTACK_SECRET_KEY="",
        MPESA_PLATFORM_SHORTCODE="",
        MPESA_PLATFORM_CONSUMER_KEY="",
        MPESA_PLATFORM_CONSUMER_SECRET="",
        MPESA_PLATFORM_PASSKEY="",
    )
    def test_wallet_shows_no_topup_form_when_no_rail_is_set_up(self):
        self.client.force_login(self.owner)
        resp = self.client.get(reverse("panel:notifications_home"))
        self.assertContains(resp, "Payments are not set up yet")
        self.assertNotContains(resp, 'id="sms-topup-form"')

    def test_enable_and_disable_write_audit(self):
        self.client.force_login(self.owner)
        self.client.post(reverse("panel:sms_disable"))
        self.tenant_addon.refresh_from_db()
        self.assertEqual(self.tenant_addon.status, "disabled")
        from apps.tenants.models import AuditLog

        self.assertTrue(AuditLog.objects.filter(isp=self.isp, action="sms.disable").exists())
        self.client.post(reverse("panel:sms_enable"), {"mode": "platform"})
        self.tenant_addon.refresh_from_db()
        self.assertEqual(self.tenant_addon.status, "active")
        self.assertTrue(AuditLog.objects.filter(isp=self.isp, action="sms.enable").exists())

    def test_provider_key_is_never_rendered_and_masked_after_save(self):
        config = SMSProviderConfig.objects.create(isp=self.isp, username="alpha", enabled=True)
        config.set_api_key("super-secret-key")
        config.save()
        self.client.force_login(self.owner)
        resp = self.client.get(reverse("panel:notifications_home"))
        self.assertNotContains(resp, "super-secret-key")
        self.assertContains(resp, "Saved")
        self.assertNotEqual(config.api_key, "super-secret-key")


class PlatformSMSAdminTests(SMSBase):
    def test_tenant_user_cannot_reach_platform_page(self):
        self.client.force_login(self.owner)
        self.assertEqual(self.client.get(reverse("platform:sms")).status_code, 404)

    def test_platform_owner_can_adjust_and_audit(self):
        admin_user = User.objects.create_superuser(
            username="platform", email="platform@example.com", password="Password123!"
        )
        self.client.force_login(admin_user)
        resp = self.client.get(reverse("platform:sms"))
        self.assertEqual(resp.status_code, 200)
        self.assertContains(resp, "Alpha Net")
        response = self.client.post(
            reverse("platform:sms_wallet_adjust", args=[self.isp.id]),
            {"amount": "250", "reason": "Goodwill credit"},
        )
        self.assertEqual(response.status_code, 302)
        self.wallet.refresh_from_db()
        self.assertEqual(self.wallet.balance, Decimal("350.00"))
        self.assertTrue(
            PlatformAuditLog.objects.filter(action="sms.wallet_adjust", target=self.isp.slug).exists()
        )

    def test_set_price_writes_platform_audit(self):
        admin_user = User.objects.create_superuser(
            username="platform2", email="platform2@example.com", password="Password123!"
        )
        self.client.force_login(admin_user)
        resp = self.client.post(
            reverse("platform:sms_price"),
            {"price": "1.25", "active": "on", "reason": "Supplier price rose"},
        )
        self.assertEqual(resp.status_code, 302)
        self.addon.refresh_from_db()
        self.assertEqual(self.addon.price, Decimal("1.25"))
        self.assertTrue(PlatformAuditLog.objects.filter(action="sms.price").exists())
