from __future__ import annotations

import json
import logging
import secrets
from decimal import Decimal, InvalidOperation
from urllib.parse import quote

from django.http import JsonResponse
from django.shortcuts import get_object_or_404, redirect, render
from django.urls import reverse
from django.views.decorators.csrf import csrf_exempt
from django.views.decorators.http import require_POST

from apps.billing import mpesa, paystack
from apps.billing.models import Payment, PlanPayment, WebhookEvent
from apps.billing.service import (
    amount_matches,
    fail_payment,
    settle_payment,
    settle_plan_payment,
)
from apps.addons.models import SMSTopup
from apps.addons.services import fail_topup, settle_topup
from apps.tenants.models import Isp

log = logging.getLogger(__name__)


def _record_webhook_event(provider: str, event_id: str, payload: dict) -> None:
    """Keep distinct deliveries but avoid storing byte-for-byte duplicate retries."""
    if not WebhookEvent.objects.filter(provider=provider, event_id=event_id, payload=payload).exists():
        WebhookEvent.objects.create(provider=provider, event_id=event_id, payload=payload)


def _as_dict(value) -> dict:
    """Paystack usually returns metadata as an object, but can return a string."""
    if isinstance(value, dict):
        return value
    if isinstance(value, str):
        try:
            parsed = json.loads(value)
        except json.JSONDecodeError:
            return {}
        return parsed if isinstance(parsed, dict) else {}
    return {}


def _apply_verification(payment: Payment, verified: dict) -> str:
    """Turn a verify response into a settlement decision.

    Only a successful, matching payment provisions access. A mismatch is left
    pending for a human: the money may have left the customer even though the
    amount or currency is wrong.
    """
    status = str(verified.get("status") or "").lower()
    if status in {"failed", "abandoned", "reversed"}:
        fail_payment(payment, str(verified.get("gateway_response") or status))
        return "failed"
    if status != "success":
        return "pending"
    if not paystack.matches_payment(payment, verified):
        log.error(
            "paystack verification mismatch for %s: expected %s %s, got %s %s (reference %s)",
            payment.reference,
            payment.amount,
            payment.currency,
            verified.get("amount"),
            verified.get("currency"),
            verified.get("reference"),
        )
        return "mismatch"

    settle_payment(payment, provider_reference=str(verified.get("id", "")), raw=verified)
    return "paid"


@csrf_exempt
@require_POST
def paystack_webhook(request, isp_slug: str | None = None):
    """Paystack delivery. Signature is checked against the ISP's own keys.

    The tenant is resolved from the slug in the URL, or from event metadata
    for a single shared endpoint.
    """
    raw = request.body
    try:
        payload = json.loads(raw or b"{}")
    except (json.JSONDecodeError, UnicodeDecodeError):
        return JsonResponse({"status": "invalid json"}, status=400)
    if not isinstance(payload, dict):
        return JsonResponse({"status": "invalid json"}, status=400)

    event = payload.get("event", "")
    data = payload.get("data")
    data = data if isinstance(data, dict) else {}
    metadata = _as_dict(data.get("metadata"))

    if isp_slug:
        isp = get_object_or_404(Isp, slug=isp_slug)
    else:
        isp = Isp.objects.filter(slug=metadata.get("isp", "")).first()
        if isp is None:
            return JsonResponse({"status": "ignored", "reason": "unknown ISP"}, status=202)

    if not paystack.valid_signature(raw, request.headers, isp):
        return JsonResponse({"status": "invalid signature"}, status=401)

    if event != "charge.success":
        return JsonResponse({"status": "ignored"})

    payment = Payment.objects.filter(reference=data.get("reference"), isp=isp).first()
    if not payment:
        return JsonResponse({"status": "unknown reference"}, status=202)

    _record_webhook_event("paystack", str(data.get("id") or payment.reference), payload)

    # Re-verify server-side; a webhook alone is not proof of payment.
    try:
        verified = paystack.verify(payment.reference, isp)
    except paystack.PaystackError as exc:
        log.warning("paystack verify failed: %s", exc)
        return JsonResponse({"status": "verify failed"}, status=502)

    outcome = _apply_verification(payment, verified)
    # A mismatch is not retryable; 200 stops Paystack resending it forever.
    return JsonResponse({"status": outcome})


@csrf_exempt
@require_POST
def mpesa_callback(request, isp_slug: str, token: str = ""):
    from django.conf import settings
    from django.db.models import Q
    from core.security import get_client_ip

    isp = get_object_or_404(Isp, slug=isp_slug)
    try:
        payload = json.loads(request.body or b"{}")
    except (json.JSONDecodeError, UnicodeDecodeError):
        return JsonResponse({"ResultCode": 1, "ResultDesc": "Invalid request"})
    payload = payload if isinstance(payload, dict) else {}
    parsed = mpesa.parse_callback(payload)
    checkout_id = parsed["checkout_request_id"]
    if not checkout_id:
        return JsonResponse({"ResultCode": 0, "ResultDesc": "Accepted"})

    payment = (
        Payment.objects.filter(isp=isp, provider="mpesa")
        .filter(Q(checkout_request_id=checkout_id) | Q(provider_reference=checkout_id))
        .first()
    )
    if not payment:
        return JsonResponse({"ResultCode": 0, "ResultDesc": "Accepted"})

    # Verify callback authenticity:
    # 1. Unguessable per-payment callback_token in the URL, OR
    # 2. Explicitly allowlisted Safaricom IP (MPESA_CALLBACK_IPS), OR
    # 3. Server-side STK Query confirmation with Daraja.
    token_ok = bool(
        token and payment.callback_token and secrets.compare_digest(token, payment.callback_token)
    )
    allowed_ips = getattr(settings, "MPESA_CALLBACK_IPS", []) or []
    ip_ok = bool(allowed_ips and get_client_ip(request) in allowed_ips)

    if not (token_ok or ip_ok):
        if str(parsed["result_code"]) == "0":
            try:
                verified = mpesa.query_stk_status(payment)
            except mpesa.MpesaError as exc:
                log.warning("unauthenticated mpesa callback rejected for %s (stk query unavailable: %s)", payment.reference, exc)
                return JsonResponse({"ResultCode": 1, "ResultDesc": "Unauthorized"}, status=403)
            if str(verified.get("ResultCode")) != "0":
                log.warning("unauthenticated mpesa callback rejected for %s (stk query ResultCode=%s)", payment.reference, verified.get("ResultCode"))
                return JsonResponse({"ResultCode": 1, "ResultDesc": "Unauthorized"}, status=403)
        else:
            log.warning("unauthenticated mpesa failure callback ignored for %s", payment.reference)
            return JsonResponse({"ResultCode": 1, "ResultDesc": "Unauthorized"}, status=403)

    # Keep only callbacks tied to a real checkout and authenticated by the
    # payment token, allowlist, or server-side STK verification.
    _record_webhook_event("mpesa", checkout_id, payload)

    if str(parsed["result_code"]) != "0":
        fail_payment(payment, parsed.get("description", "cancelled"))
        return JsonResponse({"ResultCode": 0, "ResultDesc": "Accepted"})

    if not amount_matches(payment, parsed.get("amount")):
        log.error(
            "mpesa callback amount mismatch for %s: expected %s, got %s",
            payment.reference,
            payment.amount,
            parsed.get("amount"),
        )
        # Do not fail the payment: the customer may have paid a different
        # amount, and an operator needs to reconcile it by hand.
        return JsonResponse({"ResultCode": 0, "ResultDesc": "Accepted"})

    settle_payment(payment, provider_reference=parsed["receipt"], raw=parsed)
    return JsonResponse({"ResultCode": 0, "ResultDesc": "Accepted"})


@csrf_exempt
@require_POST
def wallet_mpesa_callback(request, reference: str, token: str = ""):
    """Idempotent M-Pesa callback for an SMS wallet top-up."""
    topup = SMSTopup.objects.filter(reference=reference).first()
    if topup is None:
        return JsonResponse({"ResultCode": 0, "ResultDesc": "Accepted"})
    if not (token and topup.callback_token and secrets.compare_digest(token, topup.callback_token)):
        log.warning("wallet top-up callback rejected for %s: token mismatch", reference)
        return JsonResponse({"ResultCode": 1, "ResultDesc": "Unauthorized"}, status=403)
    try:
        payload = json.loads(request.body or b"{}")
    except (json.JSONDecodeError, UnicodeDecodeError):
        return JsonResponse({"ResultCode": 1, "ResultDesc": "Invalid request"})
    parsed = mpesa.parse_callback(payload if isinstance(payload, dict) else {})
    if str(parsed["result_code"]) != "0":
        fail_topup(topup, parsed.get("description", "cancelled"))
        return JsonResponse({"ResultCode": 0, "ResultDesc": "Accepted"})
    try:
        amount = Decimal(str(parsed.get("amount")))
    except (InvalidOperation, TypeError, ValueError):
        amount = None
    if amount is None or amount != topup.amount:
        log.error(
            "wallet top-up amount mismatch for %s: expected %s, got %s",
            topup.reference,
            topup.amount,
            parsed.get("amount"),
        )
        return JsonResponse({"ResultCode": 0, "ResultDesc": "Accepted"})
    settle_topup(topup, receipt=parsed.get("receipt", ""), raw=parsed)
    log.info("SMS wallet credited for %s", topup.reference)
    return JsonResponse({"ResultCode": 0, "ResultDesc": "Accepted"})


def _apply_topup_verification(topup: SMSTopup, verified: dict) -> str:
    """SMS add-on equivalent of ``_apply_plan_verification`` (platform account)."""
    status = str(verified.get("status") or "").lower()
    if status in {"failed", "abandoned", "reversed"}:
        fail_topup(topup, str(verified.get("gateway_response") or status))
        return "failed"
    if status != "success":
        return "pending"
    if not paystack.matches_topup(topup, verified):
        log.error(
            "sms top-up paystack verification mismatch for %s: expected %s %s, got %s %s (reference %s)",
            topup.reference,
            topup.amount,
            topup.currency,
            verified.get("amount"),
            verified.get("currency"),
            verified.get("reference"),
        )
        return "mismatch"
    settle_topup(topup, provider_reference=str(verified.get("id", "")), raw=verified)
    return "paid"


@csrf_exempt
@require_POST
def wallet_paystack_webhook(request):
    """Paystack delivery for a platform-account charge.

    The platform account has one webhook URL in Paystack's dashboard, and it
    may point at this path or at the plan path, so both platform webhooks
    dispatch by reference: an ``SMS-`` top-up credits a wallet, a ``plan-``
    payment activates a plan, and neither can settle the other.
    """
    raw = request.body
    if not paystack.valid_platform_signature(raw, request.headers):
        return JsonResponse({"status": "invalid signature"}, status=401)
    try:
        payload = json.loads(raw or b"{}")
    except (json.JSONDecodeError, UnicodeDecodeError):
        return JsonResponse({"status": "invalid json"}, status=400)
    if not isinstance(payload, dict):
        return JsonResponse({"status": "invalid json"}, status=400)

    if payload.get("event", "") != "charge.success":
        return JsonResponse({"status": "ignored"})
    data = payload.get("data")
    data = data if isinstance(data, dict) else {}

    topup = SMSTopup.objects.filter(reference=data.get("reference"), provider="paystack").first()
    if topup:
        _record_webhook_event("paystack", str(data.get("id") or topup.reference), payload)
        try:
            verified = paystack.verify_platform(topup.reference)
        except paystack.PaystackError as exc:
            log.warning("sms top-up paystack verify failed: %s", exc)
            return JsonResponse({"status": "verify failed"}, status=502)
        return JsonResponse({"status": _apply_topup_verification(topup, verified)})

    payment = PlanPayment.objects.filter(reference=data.get("reference")).first()
    if payment:
        _record_webhook_event("paystack", str(data.get("id") or payment.reference), payload)
        try:
            verified = paystack.verify_platform(payment.reference)
        except paystack.PaystackError as exc:
            log.warning("plan paystack verify failed: %s", exc)
            return JsonResponse({"status": "verify failed"}, status=502)
        return JsonResponse({"status": _apply_plan_verification(payment, verified)})

    return JsonResponse({"status": "unknown reference"}, status=202)


def wallet_paystack_return(request):
    """Where Paystack sends the browser after an SMS top-up checkout."""
    from django.contrib import messages

    reference = request.GET.get("reference", "")
    topup = SMSTopup.objects.filter(reference=reference, provider="paystack").first()
    status_url = reverse("panel:notifications_home") + "#sms"
    if topup is not None and topup.status == "pending":
        try:
            verified = paystack.verify_platform(topup.reference)
        except paystack.PaystackError as exc:
            log.warning("sms top-up paystack callback verify failed for %s: %s", topup.reference, exc)
        else:
            _apply_topup_verification(topup, verified)
            topup.refresh_from_db()
    if topup is not None:
        if topup.status == "paid":
            messages.success(request, f"SMS wallet topped up by KES {topup.amount}.")
        elif topup.status == "failed":
            messages.error(request, "That SMS top-up did not go through. Top up again to try.")
    if not request.user.is_authenticated:
        return redirect(f"/admin/login/?next={quote(status_url)}")
    return redirect(status_url)


def checkout_return(request):
    """Where Paystack sends the browser after checkout closes.

    Webhooks are the primary confirmation, but the customer's browser can get
    here first. Verifying here closes the gap instead of leaving a paid guest
    staring at a pending screen until the webhook retries.
    """
    reference = request.GET.get("reference", "")
    payment = Payment.objects.filter(reference=reference).first()
    if not payment:
        return render(
            request,
            "portal/error.html",
            {"message": "We could not find that payment. Return to the capture page and try again."},
            status=404,
        )

    if payment.status == "pending":
        try:
            verified = paystack.verify(payment.reference, payment.isp)
        except paystack.PaystackError as exc:
            # The webhook is still the backstop; do not show a payment error
            # to a guest whose money may well have gone through.
            log.warning("paystack callback verify failed for %s: %s", payment.reference, exc)
        else:
            _apply_verification(payment, verified)

    return redirect(f"/portal/{payment.isp.slug}/status/{payment.reference}/")


def _apply_plan_verification(payment: PlanPayment, verified: dict) -> str:
    """Hosting-plan equivalent of ``_apply_verification``."""
    status = str(verified.get("status") or "").lower()
    if status in {"failed", "abandoned", "reversed"}:
        fail_payment(payment, str(verified.get("gateway_response") or status))
        return "failed"
    if status != "success":
        return "pending"
    if not paystack.matches_payment(payment, verified):
        log.error(
            "plan paystack verification mismatch for %s: expected %s %s, got %s %s (reference %s)",
            payment.reference,
            payment.amount,
            payment.currency,
            verified.get("amount"),
            verified.get("currency"),
            verified.get("reference"),
        )
        return "mismatch"

    settle_plan_payment(payment, provider_reference=str(verified.get("id", "")), raw=verified)
    return "paid"


@csrf_exempt
@require_POST
def plan_paystack_webhook(request):
    """Paystack delivery for a platform-account charge (plan or SMS top-up).

    Only the platform account can sign these events, so a tenant key can never
    mark another network's plan as paid. Dispatch is by reference, matching
    ``wallet_paystack_webhook``, because the dashboard URL may point here.
    """
    raw = request.body
    if not paystack.valid_platform_signature(raw, request.headers):
        return JsonResponse({"status": "invalid signature"}, status=401)
    try:
        payload = json.loads(raw or b"{}")
    except (json.JSONDecodeError, UnicodeDecodeError):
        return JsonResponse({"status": "invalid json"}, status=400)
    if not isinstance(payload, dict):
        return JsonResponse({"status": "invalid json"}, status=400)

    event = payload.get("event", "")
    data = payload.get("data")
    data = data if isinstance(data, dict) else {}
    if event != "charge.success":
        return JsonResponse({"status": "ignored"})

    payment = PlanPayment.objects.filter(reference=data.get("reference")).first()
    if payment:
        _record_webhook_event("paystack", str(data.get("id") or payment.reference), payload)
        try:
            verified = paystack.verify_platform(payment.reference)
        except paystack.PaystackError as exc:
            log.warning("plan paystack verify failed: %s", exc)
            return JsonResponse({"status": "verify failed"}, status=502)
        return JsonResponse({"status": _apply_plan_verification(payment, verified)})

    topup = SMSTopup.objects.filter(reference=data.get("reference"), provider="paystack").first()
    if topup:
        _record_webhook_event("paystack", str(data.get("id") or topup.reference), payload)
        try:
            verified = paystack.verify_platform(topup.reference)
        except paystack.PaystackError as exc:
            log.warning("sms top-up paystack verify failed: %s", exc)
            return JsonResponse({"status": "verify failed"}, status=502)
        return JsonResponse({"status": _apply_topup_verification(topup, verified)})

    return JsonResponse({"status": "unknown reference"}, status=202)


@csrf_exempt
@require_POST
def plan_mpesa_callback(request, reference: str):
    """Safaricom's callback for a platform plan payment.

    No signature scheme is available, so the unguessable reference in the URL
    and the CheckoutRequestID stored from the STK response are the checks, plus
    the amount.
    """
    try:
        payload = json.loads(request.body or b"{}")
    except (json.JSONDecodeError, UnicodeDecodeError):
        return JsonResponse({"ResultCode": 1, "ResultDesc": "Invalid request"})
    payload = payload if isinstance(payload, dict) else {}
    parsed = mpesa.parse_callback(payload)
    payment = PlanPayment.objects.filter(reference=reference, provider="mpesa").first()
    if not payment:
        return JsonResponse({"ResultCode": 0, "ResultDesc": "Accepted"})
    if not payment.provider_reference or parsed["checkout_request_id"] != payment.provider_reference:
        log.warning("plan mpesa callback did not match the stored checkout for %s", reference)
        return JsonResponse({"ResultCode": 0, "ResultDesc": "Accepted"})

    _record_webhook_event("mpesa", parsed["checkout_request_id"], payload)

    if str(parsed["result_code"]) != "0":
        fail_payment(payment, parsed.get("description", "cancelled"))
        return JsonResponse({"ResultCode": 0, "ResultDesc": "Accepted"})

    if not amount_matches(payment, parsed.get("amount")):
        log.error(
            "plan mpesa callback amount mismatch for %s: expected %s, got %s",
            payment.reference,
            payment.amount,
            parsed.get("amount"),
        )
        return JsonResponse({"ResultCode": 0, "ResultDesc": "Accepted"})

    settle_plan_payment(payment, provider_reference=parsed["receipt"], raw=parsed)
    return JsonResponse({"ResultCode": 0, "ResultDesc": "Accepted"})


def plan_checkout_return(request):
    """Where Paystack sends the browser after a hosting-plan checkout."""
    reference = request.GET.get("reference", "")
    payment = PlanPayment.objects.filter(reference=reference).first()
    if not payment:
        return render(request, "admin/plan_error.html", status=404)

    if payment.status == "pending":
        try:
            verified = paystack.verify_platform(payment.reference)
        except paystack.PaystackError as exc:
            log.warning("plan paystack callback verify failed for %s: %s", payment.reference, exc)
        else:
            _apply_plan_verification(payment, verified)

    status_url = reverse("panel:plan_status", args=[payment.reference])
    if not request.user.is_authenticated:
        return redirect(f"/admin/login/?next={quote(status_url)}")
    return redirect(status_url)
