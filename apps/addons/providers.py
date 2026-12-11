"""SMS provider abstraction.

Two modes share one interface: the platform gateway (billed against the
tenant's prepaid wallet) and a tenant's own provider account (never billed
by Pingota): Africa's Talking, TextSMS, Mobitech, Zettatel, or a custom
webhook. The interface is deliberately small so another provider can be
added without touching the send path.
"""
from __future__ import annotations

import logging
from dataclasses import dataclass

import httpx
from core.sms import send_sms as legacy_platform_send

log = logging.getLogger(__name__)


@dataclass
class ProviderSendResult:
    ok: bool
    message: str = ""
    message_id: str = ""
    error: str = ""
    provider: str = ""
    # False when retrying the identical request cannot succeed (bad sender,
    # invalid number, no credit); the outbox then fails and refunds at once.
    retryable: bool = True


class SMSProvider:
    name = "base"

    def send(self, to: str, text: str, sender_id: str = "") -> ProviderSendResult:
        raise NotImplementedError

    def balance(self) -> str:
        return "Not available from this provider"

    def delivery_status(self, message_id: str) -> str:
        return "unknown"


class PlatformSMSProvider(SMSProvider):
    """The platform's gateway. Its balance is the tenant's prepaid wallet."""

    name = "platform"

    def __init__(self, tenant, wallet=None):
        self.tenant = tenant
        self.wallet = wallet

    def send(self, to: str, text: str, sender_id: str = "") -> ProviderSendResult:
        ok, message = legacy_platform_send(to, text, isp=self.tenant)
        # The legacy helper logs the text when no gateway is configured. That is
        # a local development convenience, not a live delivery.
        provider = "africastalking" if _at_configured() else "platform"
        if ok:
            return ProviderSendResult(ok=True, message=message, provider=provider)
        return ProviderSendResult(ok=False, message=message, error=message[:300], provider=provider)

    def balance(self) -> str:
        if self.wallet is None:
            return "Wallet not created"
        return f"KES {self.wallet.balance}"


def _at_configured() -> bool:
    import os

    return bool(os.environ.get("AT_USERNAME", "").strip() and os.environ.get("AT_API_KEY", "").strip())


class AfricaTalkingProvider(SMSProvider):
    name = "africastalking"

    def __init__(self, config):
        self.config = config

    def send(self, to: str, text: str, sender_id: str = "") -> ProviderSendResult:
        if not self.config or not self.config.username or not self.config.get_api_key():
            return ProviderSendResult(
                ok=False,
                error="Africa's Talking username or API key is missing.",
                provider=self.name,
            )
        payload = {
            "username": self.config.username,
            "to": to,
            "message": text,
        }
        sender = sender_id or self.config.sender_id
        if sender:
            payload["from"] = sender
        try:
            with httpx.Client(timeout=10.0) as client:
                resp = client.post(
                    "https://api.africastalking.com/version1/messaging",
                    data=payload,
                    headers={
                        "apiKey": self.config.get_api_key(),
                        "Accept": "application/json",
                    },
                )
            body = resp.json() if resp.content else {}
        except (httpx.HTTPError, ValueError) as exc:
            log.warning("Africa's Talking send failed: %s", exc)
            return ProviderSendResult(ok=False, error="The SMS provider could not be reached.", provider=self.name)
        if resp.status_code >= 400:
            return ProviderSendResult(
                ok=False,
                error=f"The SMS provider returned HTTP {resp.status_code}.",
                provider=self.name,
            )
        recipients = ((body or {}).get("SMSMessageData") or {}).get("Recipients") or []
        first = recipients[0] if recipients else {}
        status = str(first.get("status") or "").lower()
        if status and status not in {"success", "sent", "queued"}:
            return ProviderSendResult(
                ok=False,
                error=str(first.get("status") or "The provider rejected the message.")[:300],
                provider=self.name,
            )
        return ProviderSendResult(
            ok=True,
            message="SMS accepted by Africa's Talking.",
            message_id=str(first.get("messageId") or ""),
            provider=self.name,
        )

    def balance(self) -> str:
        if not self.config or not self.config.username or not self.config.get_api_key():
            return "Not configured"
        try:
            with httpx.Client(timeout=8.0) as client:
                resp = client.get(
                    "https://api.africastalking.com/version1/user",
                    params={"username": self.config.username},
                    headers={"apiKey": self.config.get_api_key(), "Accept": "application/json"},
                )
            data = resp.json() if resp.content else {}
            balance = ((data or {}).get("UserData") or {}).get("balance") or "Not reported"
            return str(balance)
        except (httpx.HTTPError, ValueError) as exc:
            log.warning("Africa's Talking balance check failed: %s", exc)
            return "Balance unavailable"

    def delivery_status(self, message_id: str) -> str:
        # Africa's Talking exposes delivery reports on paid plans only. Polling
        # is intentionally left to a later provider-specific adapter.
        return "unknown"


class TextSMSProvider(SMSProvider):
    """TextSMS: partnerID + apikey in the JSON body, shortcode is the sender."""

    name = "textsms"

    def __init__(self, config):
        self.config = config

    def send(self, to: str, text: str, sender_id: str = "") -> ProviderSendResult:
        if not self.config or not self.config.username or not self.config.get_api_key():
            return ProviderSendResult(
                ok=False, error="TextSMS Partner ID or API key is missing.", provider=self.name
            )
        payload = {
            "apikey": self.config.get_api_key(),
            "partnerID": self.config.username,
            "message": text,
            "mobile": to,
        }
        sender = sender_id or self.config.sender_id
        if sender:
            payload["shortcode"] = sender
        try:
            with httpx.Client(timeout=10.0) as client:
                resp = client.post(
                    "https://sms.textsms.co.ke/api/services/sendsms/",
                    json=payload,
                    headers={"Accept": "application/json"},
                )
            body = resp.json() if resp.content else {}
        except (httpx.HTTPError, ValueError) as exc:
            log.warning("TextSMS send failed: %s", exc)
            return ProviderSendResult(ok=False, error="The SMS provider could not be reached.", provider=self.name)
        if resp.status_code >= 400:
            return ProviderSendResult(
                ok=False, error=f"The SMS provider returned HTTP {resp.status_code}.", provider=self.name
            )
        rows = (body or {}).get("responses") or []
        first = rows[0] if rows else {}
        # Their docs spell the key "respose-code"; accept the corrected one too.
        code = str(first.get("respose-code", first.get("response-code", "")))
        if code != "200":
            return ProviderSendResult(
                ok=False,
                error=str(first.get("response-description") or "TextSMS rejected the message.")[:300],
                provider=self.name,
            )
        return ProviderSendResult(
            ok=True,
            message="SMS accepted by TextSMS.",
            message_id=str(first.get("messageid") or ""),
            provider=self.name,
        )


class MobitechProvider(SMSProvider):
    """Mobitech bulk SMS per https://mobitechtechnologies.com/developers/bulk-sms.

    Base URL textapi.mobitechtechnologies.com, h_api_key header, JSON body
    with mobile in international format (no +), an approved sender_name and
    service_id 0. Only status_code 1000 means accepted; every other code
    needs a request/account fix first (1005 alone is retryable). Delivery is
    confirmed later via GET /sms/getdlr with the api_key header.
    """

    name = "mobitech"
    BASE_URL = "https://textapi.mobitechtechnologies.com"

    def __init__(self, config):
        self.config = config

    def _headers(self) -> dict:
        return {
            "h_api_key": self.config.get_api_key() if self.config else "",
            "Accept": "application/json",
        }

    def send(self, to: str, text: str, sender_id: str = "") -> ProviderSendResult:
        if not self.config or not self.config.get_api_key():
            return ProviderSendResult(ok=False, error="Mobitech API key is missing.", provider=self.name)
        sender = (sender_id or self.config.sender_id or "").strip()
        if not sender:
            return ProviderSendResult(
                ok=False,
                error="Sender ID is missing. Save your approved Mobitech sender ID first.",
                provider=self.name,
                retryable=False,
            )
        payload = {
            "mobile": to,
            "response_type": "json",
            "sender_name": sender,
            "service_id": 0,
            "message": text,
        }
        try:
            with httpx.Client(timeout=10.0) as client:
                resp = client.post(
                    f"{self.BASE_URL}/sms/sendsms",
                    json=payload,
                    headers=self._headers(),
                )
            body = resp.json() if resp.content else {}
        except (httpx.HTTPError, ValueError) as exc:
            log.warning("Mobitech send failed: %s", exc)
            return ProviderSendResult(ok=False, error="The SMS provider could not be reached.", provider=self.name)
        if resp.status_code >= 400:
            return ProviderSendResult(
                ok=False, error=f"The SMS provider returned HTTP {resp.status_code}.", provider=self.name
            )
        rows = body if isinstance(body, list) else [body] if isinstance(body, dict) else []
        first = rows[0] if rows else {}
        code = str(first.get("status_code") or "")
        if code != "1000":
            return ProviderSendResult(
                ok=False,
                error=str(first.get("status_desc") or "Mobitech rejected the message.")[:300],
                provider=self.name,
                retryable=code == "1005",
            )
        return ProviderSendResult(
            ok=True,
            message="SMS accepted by Mobitech.",
            message_id=str(first.get("message_id") or ""),
            provider=self.name,
        )

    def delivery_report(self, message_id: str) -> tuple[str, str]:
        """GET /sms/getdlr by message_id: ("delivered"|"failed"|"pending"|"unknown", cause)."""
        if not self.config or not self.config.get_api_key() or not message_id:
            return "unknown", ""
        try:
            with httpx.Client(timeout=10.0) as client:
                resp = client.get(
                    f"{self.BASE_URL}/sms/getdlr",
                    params={"message_id": message_id},
                    headers={"api_key": self.config.get_api_key(), "Accept": "application/json"},
                )
            body = resp.json() if resp.content else {}
        except (httpx.HTTPError, ValueError) as exc:
            log.warning("Mobitech delivery report failed: %s", exc)
            return "unknown", ""
        if resp.status_code >= 400 or not isinstance(body, dict):
            return "unknown", ""
        data = body.get("data") if isinstance(body.get("data"), dict) else {}
        code = str(data.get("dlr_status") or "")
        cause = str(data.get("dlr_desc") or "")[:300]
        if code in {"1", "18"}:
            return "delivered", cause
        if code in {"3", "7", "10", "13", "15", "16", "17", "21", "23", "25", "27"}:
            return "failed", cause or "Delivery failed."
        if code:
            return "pending", cause
        return "unknown", cause

    def balance(self) -> str:
        # The documented API has no balance endpoint; credit_balance comes
        # back in send responses and is shown in the Mobitech portal.
        return "Not reported"


class ZetatelProvider(SMSProvider):
    """Zettatel: form POST with user ID; the key goes as form field and header."""

    name = "zetatel"

    def __init__(self, config):
        self.config = config

    def send(self, to: str, text: str, sender_id: str = "") -> ProviderSendResult:
        if not self.config or not self.config.username or not self.config.get_api_key():
            return ProviderSendResult(
                ok=False, error="Zettatel user ID or API key is missing.", provider=self.name
            )
        key = self.config.get_api_key()
        payload = {
            "userid": self.config.username,
            "apikey": key,
            "sendMethod": "quick",
            "mobile": to,
            "msg": text,
            "senderid": sender_id or self.config.sender_id or "ZETTATEL",
            "msgType": "text",
            "duplicatecheck": "true",
            "output": "json",
        }
        try:
            with httpx.Client(timeout=10.0) as client:
                resp = client.post(
                    "https://portal.zettatel.com/SMSApi/send",
                    data=payload,
                    headers={"apikey": key, "Accept": "application/json"},
                )
            body = resp.json() if resp.content else {}
        except (httpx.HTTPError, ValueError) as exc:
            log.warning("Zettatel send failed: %s", exc)
            return ProviderSendResult(ok=False, error="The SMS provider could not be reached.", provider=self.name)
        if resp.status_code >= 400:
            return ProviderSendResult(
                ok=False, error=f"The SMS provider returned HTTP {resp.status_code}.", provider=self.name
            )
        payload_body = body if isinstance(body, dict) else {}
        nested = payload_body.get("response") if isinstance(payload_body.get("response"), dict) else {}
        # A submission can be accepted yet reach nobody: Zettatel lists
        # numbers it refused in invalidMobile, and a failure status must
        # never pass just because its code field says 200.
        if payload_body.get("invalidMobile") or nested.get("invalidMobile"):
            return ProviderSendResult(
                ok=False, error="Zettatel rejected the phone number as invalid.", provider=self.name
            )
        status = str(payload_body.get("status") or nested.get("status") or "").lower()
        code = str(payload_body.get("statusCode") or nested.get("code") or "")
        reason = payload_body.get("reason") or nested.get("msg") or "Zettatel rejected the message."
        if (status and status not in {"success", "ok"}) or (code and code != "200") or (not status and not code):
            return ProviderSendResult(ok=False, error=str(reason)[:300], provider=self.name)
        message_id = (
            payload_body.get("transactionId")
            or payload_body.get("message_id")
            or payload_body.get("id")
            or ""
        )
        return ProviderSendResult(
            ok=True, message="SMS accepted by Zettatel.", message_id=str(message_id), provider=self.name
        )

    def delivery_report(self, transaction_id: str, from_date, to_date) -> tuple[str, str]:
        """MIS lookup by transaction ID: ("delivered"|"failed"|"pending"|"unknown", cause).

        A send response only means Zettatel accepted the submission; the
        handset outcome arrives here, sometimes as a failure.
        """
        if not self.config or not self.config.username or not self.config.get_api_key() or not transaction_id:
            return "unknown", ""
        key = self.config.get_api_key()
        payload = {
            "userid": self.config.username,
            "apikey": key,
            "uuid": transaction_id,
            "fromdate": from_date.isoformat(),
            "todate": to_date.isoformat(),
            "output": "json",
        }
        try:
            with httpx.Client(timeout=10.0) as client:
                resp = client.post(
                    "https://portal.zettatel.com/SMSApi/reports/status",
                    data=payload,
                    headers={"apikey": key, "Accept": "application/json"},
                )
            body = resp.json() if resp.content else {}
        except (httpx.HTTPError, ValueError) as exc:
            log.warning("Zettatel delivery report failed: %s", exc)
            return "unknown", ""
        if resp.status_code >= 400 or not isinstance(body, dict):
            return "unknown", ""
        report = body.get("response") if isinstance(body.get("response"), dict) else {}
        entries = report.get("report_statusList") or []
        chosen = {}
        for entry in entries:
            inner = entry.get("status") if isinstance(entry, dict) else None
            if not isinstance(inner, dict):
                continue
            if str(inner.get("uuId") or "") == str(transaction_id):
                chosen = inner
                break
            chosen = chosen or inner
        raw = str(chosen.get("Status") or chosen.get("status") or "").strip().upper()
        cause = str(chosen.get("Cause") or chosen.get("cause") or "")[:300]
        if raw == "DELIVERED":
            return "delivered", cause
        if raw in {"FAILED", "FAILURE", "EXPIRED", "REJECTED", "UNDELIVERABLE"}:
            return "failed", cause or "Delivery failed."
        if raw:
            return "pending", cause
        return "unknown", cause


class WebhookSMSProvider(SMSProvider):
    """A minimal adapter for an ISP that terminates SMS through its own hook."""

    name = "webhook"

    def __init__(self, config):
        self.config = config

    def send(self, to: str, text: str, sender_id: str = "") -> ProviderSendResult:
        if not self.config or not self.config.webhook_url:
            return ProviderSendResult(ok=False, error="Webhook URL is missing.", provider=self.name)
        try:
            with httpx.Client(timeout=10.0) as client:
                resp = client.post(
                    self.config.webhook_url,
                    json={"to": to, "message": text, "sender": sender_id or self.config.sender_id},
                )
            if resp.status_code >= 400:
                return ProviderSendResult(
                    ok=False,
                    error=f"The SMS webhook returned HTTP {resp.status_code}.",
                    provider=self.name,
                )
            return ProviderSendResult(ok=True, message="SMS accepted by webhook.", provider=self.name)
        except httpx.HTTPError as exc:
            log.warning("SMS webhook failed: %s", exc)
            return ProviderSendResult(ok=False, error="The SMS webhook could not be reached.", provider=self.name)


OWN_PROVIDER_CLASSES = {
    "africastalking": AfricaTalkingProvider,
    "textsms": TextSMSProvider,
    "mobitech": MobitechProvider,
    "zetatel": ZetatelProvider,
    "webhook": WebhookSMSProvider,
}


def platform_provider():
    """The platform admin's enabled provider config, or None for the env gateway."""
    from apps.addons.models import PlatformSMSConfig

    config = PlatformSMSConfig.objects.filter(enabled=True).order_by("-updated_at").first()
    if config is None:
        return None
    cls = OWN_PROVIDER_CLASSES.get(config.provider)
    return cls(config) if cls else None


def provider_for(tenant, addon=None, wallet=None) -> SMSProvider:
    """Pick the provider from the tenant's stored mode, never from request text."""
    from apps.addons.models import SMSProviderConfig

    if addon is not None and addon.mode == "own_provider":
        config = SMSProviderConfig.objects.filter(isp=tenant).first()
        if config and config.enabled:
            return OWN_PROVIDER_CLASSES.get(config.provider, AfricaTalkingProvider)(config)
        return AfricaTalkingProvider(None)
    configured = platform_provider()
    if configured is not None:
        return configured
    return PlatformSMSProvider(tenant, wallet=wallet)
