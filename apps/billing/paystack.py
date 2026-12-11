"""Paystack integration.

Flow: create a pending Payment -> POST /transaction/initialize -> redirect the
customer to ``authorization_url`` -> Paystack calls our webhook -> we verify the
signature, re-confirm the amount with GET /transaction/verify/:ref, then
provision. Settlement: the ISP's own secret key + subaccount when configured,
otherwise the platform account from the environment.

Two signature schemes are accepted. Paystack's current scheme signs
``<timestamp>.<raw body>`` with the webhook signing secret (``whsec_...``) and
sends ``Paystack-Signature``; the legacy scheme signs the raw body with the
account secret key and sends ``x-paystack-signature``. Both are checked so an
account can move to a signing secret without dropping deliveries.
"""
from __future__ import annotations

import hashlib
import hmac
import logging
import secrets
import time
from decimal import Decimal

import httpx
from django.conf import settings

log = logging.getLogger(__name__)

TIMEOUT = httpx.Timeout(10.0, connect=5.0)
SIGNATURE_TOLERANCE_SECONDS = 300


class PaystackError(RuntimeError):
    pass


def _secret_for(isp) -> str:
    """Per-ISP key first, then the optional platform-wide key."""
    cfg = getattr(isp, "paystack", None)
    if cfg and cfg.enabled and cfg.get_secret():
        return cfg.get_secret()
    return settings.PAYSTACK_SECRET_KEY


def _subaccount_for(isp) -> str:
    """A subaccount only belongs to the account that created it.

    When the ISP supplies its own secret key, the money already settles to that
    account, so sending a subaccount code from another account would be wrong.
    """
    cfg = getattr(isp, "paystack", None)
    if not cfg or not cfg.enabled or cfg.get_secret():
        return ""
    return cfg.subaccount_code


def _webhook_secrets_for(isp) -> list[str]:
    """Signing secrets that may have signed an event for this ISP."""
    secrets_found = []
    cfg = getattr(isp, "paystack", None)
    if cfg:
        secret = cfg.get_webhook_secret()
        if secret:
            secrets_found.append(secret)
    if settings.PAYSTACK_WEBHOOK_SECRET:
        secrets_found.append(settings.PAYSTACK_WEBHOOK_SECRET)
    return list(dict.fromkeys(secrets_found))


def new_reference(prefix: str = "pg") -> str:
    return f"{prefix}-{secrets.token_hex(8)}"


def platform_configured() -> bool:
    return bool(settings.PAYSTACK_SECRET_KEY)


def configured_for(isp) -> bool:
    """True when a guest checkout can be started for this network."""
    return bool(_secret_for(isp))


def _initialize(
    payment,
    *,
    secret: str,
    email: str,
    callback_url: str,
    metadata: dict | None = None,
    subaccount: str = "",
) -> dict:
    """Ask Paystack for a checkout URL. Amount is sent in the minor unit."""
    if not secret:
        raise PaystackError("Paystack is not configured")

    payload = {
        "email": email,
        "amount": int(Decimal(payment.amount) * 100),
        "currency": payment.currency,
        "reference": payment.reference,
        "callback_url": callback_url,
        "metadata": {"isp": payment.isp.slug, **(metadata or {})},
    }
    if subaccount:
        payload["subaccount"] = subaccount

    try:
        resp = httpx.post(
            f"{settings.PAYSTACK_BASE_URL}/transaction/initialize",
            json=payload,
            headers={"Authorization": f"Bearer {secret}"},
            timeout=TIMEOUT,
        )
    except httpx.HTTPError as exc:
        raise PaystackError("Could not reach Paystack to start checkout") from exc
    if resp.status_code >= 400:
        raise PaystackError(f"Paystack returned HTTP {resp.status_code}")
    try:
        body = resp.json() if resp.content else {}
    except ValueError as exc:
        raise PaystackError("Paystack returned an unreadable checkout response") from exc
    if not isinstance(body, dict):
        raise PaystackError("Paystack returned an invalid checkout response")
    if not body.get("status"):
        raise PaystackError(body.get("message") or f"Paystack returned HTTP {resp.status_code}")
    return body["data"]


def initialize(payment, *, email: str, callback_url: str, metadata: dict | None = None) -> dict:
    """Guest pass checkout: the ISP's own key first, then the platform key."""
    return _initialize(
        payment,
        secret=_secret_for(payment.isp),
        email=email,
        callback_url=callback_url,
        metadata={"package": payment.package.name, **(metadata or {})},
        subaccount=_subaccount_for(payment.isp),
    )


def initialize_platform(payment, *, email: str, callback_url: str, metadata: dict | None = None) -> dict:
    """Hosting-plan checkout: always the platform account, never a tenant key."""
    return _initialize(
        payment,
        secret=settings.PAYSTACK_SECRET_KEY,
        email=email,
        callback_url=callback_url,
        metadata={"plan": payment.plan.code, **(metadata or {})},
    )


def initialize_topup(topup, *, email: str, callback_url: str) -> dict:
    """SMS add-on wallet top-up: platform account, labelled as an add-on sale.

    The metadata and the ``SMS-`` reference are what separate this charge
    from a hosting-plan payment and from a guest pass collected for an ISP.
    """
    return _initialize(
        topup,
        secret=settings.PAYSTACK_SECRET_KEY,
        email=email,
        callback_url=callback_url,
        metadata={"purpose": "sms_addon", "kind": "sms_topup", "addon": "sms"},
    )


def _verify(reference: str, secret: str) -> dict:
    try:
        resp = httpx.get(
            f"{settings.PAYSTACK_BASE_URL}/transaction/verify/{reference}",
            headers={"Authorization": f"Bearer {secret}"},
            timeout=TIMEOUT,
        )
    except httpx.HTTPError as exc:
        raise PaystackError("Could not reach Paystack to verify the payment") from exc
    if resp.status_code >= 400:
        raise PaystackError(f"Paystack verification returned HTTP {resp.status_code}")
    try:
        body = resp.json() if resp.content else {}
    except ValueError as exc:
        raise PaystackError("Paystack returned an unreadable verification response") from exc
    if not isinstance(body, dict):
        raise PaystackError("Paystack returned an invalid verification response")
    if not body.get("status"):
        raise PaystackError(body.get("message") or "Verification failed")
    return body["data"]


def verify(reference: str, isp) -> dict:
    return _verify(reference, _secret_for(isp))


def verify_platform(reference: str) -> dict:
    return _verify(reference, settings.PAYSTACK_SECRET_KEY)


def _parse_signature_header(header: str) -> tuple[int | None, list[str]]:
    """Read ``t=...,v1=<key id>:<hex>[,v1=...]`` into a timestamp and hashes."""
    timestamp = None
    signatures = []
    for part in (header or "").split(","):
        key, separator, value = part.strip().partition("=")
        if not separator:
            continue
        if key == "t":
            if value.isdigit():
                timestamp = int(value)
        elif key == "v1":
            _key_id, separator, digest = value.partition(":")
            candidate = digest if separator else value
            if len(candidate) == 128 and all(char in "0123456789abcdef" for char in candidate):
                signatures.append(candidate)
    return timestamp, signatures


def _valid_new_signature(raw_body: bytes, header: str, signing_secrets: list[str]) -> bool:
    timestamp, signatures = _parse_signature_header(header)
    if timestamp is None or not signatures:
        return False
    if abs(int(time.time()) - timestamp) > SIGNATURE_TOLERANCE_SECONDS:
        return False

    message = str(timestamp).encode() + b"." + raw_body
    for secret in signing_secrets:
        expected = hmac.new(secret.encode(), message, hashlib.sha512).hexdigest()
        for signature in signatures:
            if hmac.compare_digest(expected, signature):
                return True
    return False


def valid_signature(raw_body: bytes, headers, isp) -> bool:
    """True when either Paystack signature scheme validates this delivery."""
    signing_secrets = _webhook_secrets_for(isp)
    new_header = headers.get("paystack-signature") or headers.get("Paystack-Signature") or ""
    if new_header and _valid_new_signature(raw_body, new_header, signing_secrets):
        return True

    legacy_signature = headers.get("x-paystack-signature") or ""
    secret = _secret_for(isp)
    if legacy_signature and secret:
        expected = hmac.new(secret.encode(), raw_body, hashlib.sha512).hexdigest()
        if hmac.compare_digest(expected, legacy_signature):
            return True
    return False


def valid_platform_signature(raw_body: bytes, headers) -> bool:
    """Validate a hosting-plan delivery against the platform account only."""
    signing_secrets = [secret for secret in (settings.PAYSTACK_WEBHOOK_SECRET,) if secret]
    new_header = headers.get("paystack-signature") or headers.get("Paystack-Signature") or ""
    if new_header and _valid_new_signature(raw_body, new_header, signing_secrets):
        return True

    legacy_signature = headers.get("x-paystack-signature") or ""
    secret = settings.PAYSTACK_SECRET_KEY
    if legacy_signature and secret:
        expected = hmac.new(secret.encode(), raw_body, hashlib.sha512).hexdigest()
        if hmac.compare_digest(expected, legacy_signature):
            return True
    return False


def matches_payment(payment, verified: dict) -> bool:
    """Check the verified amount, currency and reference against the intent.

    Paystack returns the amount in the minor unit. A verify call that does not
    match the pass that was priced must never provision access.
    """
    try:
        amount_minor = int(verified.get("amount"))
        expected_minor = int(Decimal(str(payment.amount)) * 100)
    except (ArithmeticError, TypeError, ValueError):
        return False
    if amount_minor != expected_minor:
        return False

    currency = str(verified.get("currency") or "").upper()
    if currency and currency != str(payment.currency).upper():
        return False

    reference = str(verified.get("reference") or "")
    return not reference or reference == payment.reference


def matches_topup(topup, verified: dict) -> bool:
    """Same amount/currency/reference check as a payment, for an SMS top-up."""
    return matches_payment(topup, verified)
