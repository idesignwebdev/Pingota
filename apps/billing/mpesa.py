"""Safaricom Daraja (STK Push) for ISPs that want settlements in their own till.

Each ISP supplies their own Consumer Key/Secret, shortcode and passkey, so
money never passes through the platform. The platform only receives the
callback and flips the payment — that keeps this a software product rather than
a payments intermediary.
"""
from __future__ import annotations

import base64
import logging
from decimal import Decimal

import httpx
from django.conf import settings

from core.times import daraja_timestamp

log = logging.getLogger(__name__)

SANDBOX = "https://sandbox.safaricom.co.ke"
PRODUCTION = "https://api.safaricom.co.ke"
TIMEOUT = httpx.Timeout(10.0, connect=5.0)


class MpesaError(RuntimeError):
    pass


def _response_json(resp, action: str) -> dict:
    try:
        data = resp.json() if resp.content else {}
    except ValueError as exc:
        raise MpesaError(f"Daraja returned an unreadable response while {action}") from exc
    return data if isinstance(data, dict) else {}


def _base_url(env: str) -> str:
    return SANDBOX if (env or "").lower() == "sandbox" else PRODUCTION


def access_token(cfg) -> str:
    auth = base64.b64encode(f"{cfg.get_consumer_key()}:{cfg.get_secret()}".encode()).decode()
    try:
        resp = httpx.get(
            f"{_base_url(settings.MPESA_ENV)}/oauth/v1/generate",
            params={"grant_type": "client_credentials"},
            headers={"Authorization": f"Basic {auth}"},
            timeout=TIMEOUT,
        )
    except httpx.HTTPError as exc:
        raise MpesaError("Could not reach Daraja to get an access token") from exc
    if resp.status_code >= 400:
        raise MpesaError(f"Daraja auth failed: HTTP {resp.status_code}")
    token = _response_json(resp, "getting an access token").get("access_token", "")
    if not token:
        raise MpesaError("Daraja did not return an access token")
    return token


class PlatformMpesaConfig:
    """The platform till used for hosting plans, not a tenant's shortcode."""

    enabled = True

    def get_consumer_key(self) -> str:
        return settings.MPESA_PLATFORM_CONSUMER_KEY

    def get_secret(self) -> str:
        return settings.MPESA_PLATFORM_CONSUMER_SECRET

    def get_shortcode(self) -> str:
        return settings.MPESA_PLATFORM_SHORTCODE

    def get_passkey(self) -> str:
        return settings.MPESA_PLATFORM_PASSKEY


def platform_configured() -> bool:
    return all(
        [
            settings.MPESA_PLATFORM_SHORTCODE,
            settings.MPESA_PLATFORM_CONSUMER_KEY,
            settings.MPESA_PLATFORM_CONSUMER_SECRET,
            settings.MPESA_PLATFORM_PASSKEY,
        ]
    )


def configured_for(isp) -> bool:
    """True when this ISP has the four credentials an STK push needs.

    Guest sales always use the ISP's own till, so the platform keys do not
    count here.
    """
    cfg = getattr(isp, "mpesa", None)
    if not cfg or not cfg.enabled:
        return False
    return all(
        [
            cfg.get_shortcode(),
            cfg.get_consumer_key(),
            cfg.get_secret(),
            cfg.get_passkey(),
        ]
    )


def normalise_phone(phone: str) -> str:
    """Normalise Kenyan phone numbers to 2547XXXXXXXX / 2541XXXXXXXX."""
    cleaned = (phone or "").replace("+", "").replace(" ", "").replace("-", "").strip()
    if cleaned.startswith("0"):
        cleaned = "254" + cleaned[1:]
    if not cleaned.startswith("254") or len(cleaned) != 12 or not cleaned.isdigit():
        raise MpesaError("Phone number must be in the form 2547XXXXXXXX")
    return cleaned


def _stk_push(cfg, payment, phone: str, *, callback_url: str, description: str) -> dict:
    if not cfg or not cfg.enabled:
        raise MpesaError("M-Pesa is not configured")

    phone = normalise_phone(phone)

    shortcode = cfg.get_shortcode()
    if not shortcode:
        raise MpesaError("M-Pesa shortcode is not configured")

    amount = Decimal(payment.amount)
    if amount != amount.to_integral_value():
        raise MpesaError("This payment must be a whole shilling amount for M-Pesa")

    timestamp = daraja_timestamp()
    password = base64.b64encode(f"{shortcode}{cfg.get_passkey()}{timestamp}".encode()).decode()

    payload = {
        "BusinessShortCode": shortcode,
        "Password": password,
        "Timestamp": timestamp,
        "TransactionType": "CustomerPayBillOnline",
        "Amount": int(amount),
        "PartyA": phone,
        "PartyB": shortcode,
        "PhoneNumber": phone,
        "CallBackURL": callback_url,
        "AccountReference": payment.reference[:12],
        "TransactionDesc": description[:60],
    }
    try:
        resp = httpx.post(
            f"{_base_url(settings.MPESA_ENV)}/mpesa/stkpush/v1/processrequest",
            json=payload,
            headers={"Authorization": f"Bearer {access_token(cfg)}"},
            timeout=TIMEOUT,
        )
    except httpx.HTTPError as exc:
        raise MpesaError("Could not reach Daraja to send the payment prompt") from exc
    body = _response_json(resp, "sending the payment prompt")
    if resp.status_code >= 400 or body.get("ResponseCode") not in ("0", 0):
        raise MpesaError(body.get("errorMessage") or "STK push was rejected")
    return body


def stk_push(payment, phone: str) -> dict:
    """Guest pass sale: settled to the ISP's own till first, then platform till fallback."""
    token_part = f"{payment.callback_token}/" if getattr(payment, "callback_token", "") else ""
    callback_url = f"{settings.PUBLIC_BASE_URL}/payments/mpesa/callback/{payment.isp.slug}/{token_part}"
    cfg = getattr(payment.isp, "mpesa", None)
    if cfg and cfg.enabled and cfg.get_shortcode():
        return _stk_push(
            cfg,
            payment,
            phone,
            callback_url=callback_url,
            description=f"{payment.isp.name} {payment.package.name}",
        )
    if platform_configured():
        return _stk_push(
            PlatformMpesaConfig(),
            payment,
            phone,
            callback_url=callback_url,
            description=f"{payment.isp.name} {payment.package.name}",
        )
    raise MpesaError("M-Pesa is not configured")


def stk_push_platform(payment, phone: str) -> dict:
    """Hosting-plan sale, settled to the platform till."""
    if not platform_configured():
        raise MpesaError("M-Pesa is not configured")
    return _stk_push(
        PlatformMpesaConfig(),
        payment,
        phone,
        callback_url=(
            f"{settings.PUBLIC_BASE_URL}/payments/plan/mpesa/callback/{payment.reference}/"
        ),
        description=f"Pingota {payment.plan.name}",
    )


def stk_push_topup(topup, phone: str) -> dict:
    """SMS add-on wallet top-up, settled to the platform till.

    The SMS reference/description and the wallet callback URL separate this
    prompt from a hosting-plan payment and from a guest pass.
    """
    if not platform_configured():
        raise MpesaError("M-Pesa is not configured")
    return _stk_push(
        PlatformMpesaConfig(),
        topup,
        phone,
        callback_url=(
            f"{settings.PUBLIC_BASE_URL}/payments/wallet/mpesa/callback/"
            f"{topup.reference}/{topup.callback_token}/"
        ),
        description=f"Pingota SMS add-on {topup.reference}",
    )


def query_stk_status(payment) -> dict:
    """Query Safaricom Daraja for the status of a pending STK push."""
    cfg = getattr(payment.isp, "mpesa", None)
    if not (cfg and cfg.enabled and cfg.get_shortcode()) and platform_configured():
        cfg = PlatformMpesaConfig()
    if not cfg:
        raise MpesaError("M-Pesa is not configured")
    checkout_id = getattr(payment, "checkout_request_id", None) or payment.provider_reference
    if not checkout_id:
        raise MpesaError("No checkout request ID recorded")

    shortcode = cfg.get_shortcode()
    timestamp = daraja_timestamp()
    password = base64.b64encode(f"{shortcode}{cfg.get_passkey()}{timestamp}".encode()).decode()

    payload = {
        "BusinessShortCode": shortcode,
        "Password": password,
        "Timestamp": timestamp,
        "CheckoutRequestID": checkout_id,
    }
    try:
        resp = httpx.post(
            f"{_base_url(settings.MPESA_ENV)}/mpesa/stkpushquery/v1/query",
            json=payload,
            headers={"Authorization": f"Bearer {access_token(cfg)}"},
            timeout=TIMEOUT,
        )
    except httpx.HTTPError as exc:
        raise MpesaError("Could not reach Daraja to confirm the payment") from exc
    if resp.status_code >= 400:
        raise MpesaError(f"Daraja payment query failed: HTTP {resp.status_code}")
    return _response_json(resp, "confirming the payment")


def parse_callback(payload: dict) -> dict:
    """Flatten Safaricom's callback into the fields we store."""
    stk = (payload or {}).get("Body", {}).get("stkCallback", {})
    items = (stk.get("CallbackMetadata") or {}).get("Item") or []
    meta = {item.get("Name"): item.get("Value") for item in items}
    return {
        "result_code": stk.get("ResultCode"),
        "checkout_request_id": stk.get("CheckoutRequestID", ""),
        "merchant_request_id": stk.get("MerchantRequestID", ""),
        "receipt": meta.get("MpesaReceiptNumber", ""),
        "amount": meta.get("Amount"),
        "phone": str(meta.get("PhoneNumber", "")),
        "description": stk.get("ResultDesc", ""),
    }
