"""SMS provider abstraction.

Two modes share one interface: the platform gateway (billed against the
tenant's prepaid wallet) and a tenant's own Africa's Talking account (never
billed by Pingota). The interface is deliberately small so another provider can
be added without touching the send path.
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


def provider_for(tenant, addon=None, wallet=None) -> SMSProvider:
    """Pick the provider from the tenant's stored mode, never from request text."""
    from apps.addons.models import SMSProviderConfig

    if addon is not None and addon.mode == "own_provider":
        config = SMSProviderConfig.objects.filter(isp=tenant).first()
        if config and config.enabled:
            if config.provider == "webhook":
                return WebhookSMSProvider(config)
            return AfricaTalkingProvider(config)
        return AfricaTalkingProvider(None)
    return PlatformSMSProvider(tenant, wallet=wallet)
