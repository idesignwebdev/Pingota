"""ISP owner SMS add-on: enable, wallet, log, own provider, top-up.

The SMS section now lives on the Notifications page (the old SMS page is
gone); ``sms_context`` feeds templates/partials/sms_section.html there."""
from __future__ import annotations

import logging
from decimal import Decimal

from django.contrib import messages
from django.http import JsonResponse
from django.shortcuts import get_object_or_404, redirect
from django.urls import reverse
from django.views.decorators.http import require_GET, require_POST

from apps.addons.models import (
    Addon,
    SMSLog,
    SMSProviderConfig,
    SMSTopup,
    TenantAddon,
    WalletTransaction,
)
from apps.addons.services import (
    create_topup,
    get_or_create_wallet,
    send_test_sms,
)
from apps.billing import mpesa
from apps.web.admin_views import current_isp, log_staff_action, owner_required

log = logging.getLogger(__name__)


def _row(isp):
    addon = Addon.objects.filter(code="sms").first()
    row = TenantAddon.objects.filter(isp=isp, addon__code="sms").select_related("addon").first()
    return addon, row


def sms_context(isp) -> dict:
    """Context for the SMS section on the Notifications page.

    Keys are SMS-prefixed where they would collide with the email-provider
    context on that page (``sms_provider``, ``sms_logs``)."""
    addon, row = _row(isp)
    wallet = get_or_create_wallet(isp)
    provider, _ = SMSProviderConfig.objects.get_or_create(isp=isp)
    from core import notifications as notification_budget

    budget = notification_budget.budget_snapshot(isp)
    test_phone = isp.support_phone or isp.phone
    sms_test_block_reason = ""
    if test_phone and notification_budget.recipient_remaining("sms", test_phone, isp) <= 0:
        sms_test_block_reason = "Today's limit for this phone number has been reached. It resets after midnight."
    elif budget["exhausted"] and row is not None and row.mode == "platform":
        sms_test_block_reason = "Today's notification limit for this network has been reached. It resets after midnight."
    return {
        "addon": addon,
        "tenant_addon": row,
        "enabled": row.is_current if row else False,
        "wallet": wallet,
        "transactions": WalletTransaction.objects.filter(isp=isp)[:25],
        "sms_logs": SMSLog.objects.filter(isp=isp)[:40],
        "sms_provider": provider,
        "key_saved": bool(provider.api_key),
        "topups": SMSTopup.objects.filter(isp=isp)[:10],
        "min_topup": 10,
        "notification_budget": budget,
        "sms_test_block_reason": sms_test_block_reason,
        "price": addon.price if addon else Decimal("0.00"),
    }


def _back():
    return f"{reverse('panel:notifications_home')}#sms"


@owner_required
@require_POST
def sms_enable(request):
    isp = current_isp(request)
    addon, row = _row(isp)
    if addon is None or not addon.active:
        messages.error(request, "The SMS add-on is not available right now.")
        return redirect(_back())
    mode = (request.POST.get("mode") or "platform").strip()
    if mode not in {"platform", "own_provider"}:
        mode = "platform"
    row, _ = TenantAddon.objects.get_or_create(isp=isp, addon=addon)
    row.status = "active"
    row.mode = mode
    row.expires_at = None
    if request.POST.get("sender_id"):
        row.sender_id = request.POST["sender_id"].strip()[:32]
    row.save()
    log_staff_action(isp, request.user, f"SMS enabled in {mode} mode")
    from apps.tenants.models import AuditLog

    AuditLog.objects.create(
        isp=isp,
        actor=request.user,
        action="sms.enable",
        target="addon:sms",
        detail=f"mode={mode}",
    )
    messages.success(request, "SMS add-on enabled.")
    return redirect(_back())


@owner_required
@require_POST
def sms_disable(request):
    isp = current_isp(request)
    _addon, row = _row(isp)
    if row:
        row.status = "disabled"
        row.save(update_fields=["status", "updated_at"])
    from apps.tenants.models import AuditLog

    AuditLog.objects.create(isp=isp, actor=request.user, action="sms.disable", target="addon:sms")
    log_staff_action(isp, request.user, "SMS add-on disabled")
    messages.success(request, "SMS add-on disabled. No SMS will be sent until you enable it again.")
    return redirect(_back())


@owner_required
@require_POST
def sms_mode(request):
    isp = current_isp(request)
    _addon, row = _row(isp)
    if row is None:
        messages.error(request, "Enable the SMS add-on first.")
        return redirect(_back())
    mode = (request.POST.get("mode") or "").strip()
    if mode not in {"platform", "own_provider"}:
        messages.error(request, "Choose platform credits or your own provider.")
        return redirect(_back())
    row.mode = mode
    row.sender_id = (request.POST.get("sender_id") or row.sender_id or "").strip()[:32]
    row.daily_cap = max(1, int(request.POST.get("daily_cap") or row.daily_cap or 500))
    row.save(update_fields=["mode", "sender_id", "daily_cap", "updated_at"])
    log_staff_action(isp, request.user, f"SMS mode changed to {mode}")
    messages.success(request, "SMS mode saved.")
    return redirect(_back())


@owner_required
@require_POST
def sms_provider_save(request):
    isp = current_isp(request)
    config, _ = SMSProviderConfig.objects.get_or_create(isp=isp)
    config.provider = (request.POST.get("provider") or "africastalking").strip()
    if config.provider not in {value for value, _label in SMSProviderConfig.PROVIDERS}:
        config.provider = "africastalking"
    config.username = (request.POST.get("username") or "").strip()[:120]
    config.sender_id = (request.POST.get("sender_id") or "").strip()[:32]
    config.webhook_url = (request.POST.get("webhook_url") or "").strip()[:200]
    if request.POST.get("api_key"):
        config.set_api_key(request.POST["api_key"].strip())
    config.enabled = request.POST.get("enabled") == "on"
    config.save()
    log_staff_action(isp, request.user, f"Updated own SMS provider (enabled={config.enabled})")
    messages.success(request, "Provider settings saved. The key is stored encrypted and remains masked.")
    return redirect(_back())


@owner_required
@require_POST
def sms_test(request):
    isp = current_isp(request)
    try:
        result = send_test_sms(isp, actor=request.user)
    except Exception as exc:  # noqa: BLE001
        log.warning("SMS test crashed for %s: %s", isp.slug, exc)
        messages.error(request, "The test could not be sent. Check the provider details and try again.")
        return redirect(_back())
    if result.ok:
        messages.success(request, result.message)
    else:
        messages.error(request, result.message)
    return redirect(_back())


@owner_required
@require_POST
def sms_topup(request):
    isp = current_isp(request)
    try:
        topup = create_topup(isp, request.POST.get("amount"), request.POST.get("phone"))
    except Exception as exc:  # noqa: BLE001
        messages.error(request, str(exc) or "Enter a valid top-up amount and phone number.")
        return redirect(_back())
    try:
        response = mpesa.stk_push_topup(topup, topup.phone)
    except mpesa.MpesaError as exc:
        topup.status = "failed"
        topup.failure_reason = str(exc)[:200]
        topup.save(update_fields=["status", "failure_reason"])
        messages.error(request, str(exc))
        return redirect(_back())
    topup.checkout_request_id = str(response.get("CheckoutRequestID") or "")[:120]
    topup.raw_response = response or {}
    topup.save(update_fields=["checkout_request_id", "raw_response"])
    log_staff_action(isp, request.user, f"Started SMS wallet top-up {topup.reference} for KES {topup.amount}")
    messages.success(request, "Check your phone and enter your M-Pesa PIN. The wallet updates when Safaricom confirms.")
    return redirect(_back())


@owner_required
@require_GET
def sms_topup_status(request, reference):
    isp = current_isp(request)
    topup = get_object_or_404(SMSTopup, reference=reference, isp=isp)
    return JsonResponse(
        {
            "ok": True,
            "status": topup.status,
            "amount": str(topup.amount),
            "balance": str(get_or_create_wallet(isp).balance),
        },
        headers={"Cache-Control": "no-store"},
    )
