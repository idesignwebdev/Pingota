"""Platform-owner pages: SMS pricing, tenant wallets, and support inbox.

These views are for a superuser with no ISP membership. That is the same
boundary the Django admin uses: an operator with a membership can never read
another tenant from here.
"""
from __future__ import annotations

import logging
from decimal import Decimal, InvalidOperation

from django.contrib import messages
from django.contrib.auth.decorators import login_required
from django.core.exceptions import PermissionDenied
from django.db.models import Q
from django.http import Http404, JsonResponse
from django.shortcuts import get_object_or_404, redirect, render
from django.utils import timezone
from django.views.decorators.http import require_GET, require_POST

from apps.addons.models import Addon, TenantAddon, Wallet, WalletTransaction
from apps.addons.services import adjust_wallet, tenant_has_addon
from apps.tenants.models import Isp, PlatformAuditLog
from core.security import get_client_ip

log = logging.getLogger(__name__)


def platform_required(view):
    """Platform owner only: superuser and no tenant membership."""

    @login_required
    def wrapper(request, *args, **kwargs):
        if not request.user.is_superuser or getattr(request.user, "membership", None) is not None:
            raise Http404()
        return view(request, *args, **kwargs)

    return wrapper


def write_platform_audit(request, action: str, *, target: str = "", detail: str = "") -> None:
    PlatformAuditLog.objects.create(
        actor=request.user if request.user.is_authenticated else None,
        action=action[:80],
        target=target[:120],
        detail=detail[:1000],
        ip_address=get_client_ip(request)[:45],
    )


def _money(value) -> Decimal | None:
    try:
        return Decimal(str(value)).quantize(Decimal("0.01"))
    except (InvalidOperation, TypeError, ValueError):
        return None


@platform_required
def sms_overview(request):
    addon = Addon.objects.filter(code="sms").first()
    rows = (
        TenantAddon.objects.filter(addon__code="sms")
        .select_related("isp", "addon")
        .order_by("isp__name")
    )
    wallets = {wallet.isp_id: wallet for wallet in Wallet.objects.all()}
    for row in rows:
        row.wallet = wallets.get(row.isp_id)
    active_count = sum(1 for row in rows if row.is_current)
    return render(
        request,
        "admin/platform_sms.html",
        {
            "addon": addon,
            "rows": rows,
            "active_count": active_count,
            "wallet_total": sum((wallet.balance for wallet in wallets.values()), Decimal("0.00")),
            "audit": PlatformAuditLog.objects.filter(action__startswith="sms.")[:20],
        },
    )


@platform_required
@require_POST
def sms_price(request):
    addon = get_object_or_404(Addon, code="sms")
    price = _money(request.POST.get("price"))
    if price is None or price <= 0:
        messages.error(request, "Enter a price greater than zero.")
        return redirect("platform:sms")
    old = addon.price
    addon.price = price
    addon.active = request.POST.get("active") == "on"
    addon.save(update_fields=["price", "active"])
    write_platform_audit(
        request,
        "sms.price",
        target="addon:sms",
        detail=f"price {old} -> {price}; active={addon.active}",
    )
    messages.success(request, f"SMS price set to KES {price} per part.")
    return redirect("platform:sms")


@platform_required
@require_POST
def sms_tenant_action(request, isp_id):
    isp = get_object_or_404(Isp, pk=isp_id)
    addon = get_object_or_404(Addon, code="sms")
    row, _ = TenantAddon.objects.get_or_create(isp=isp, addon=addon)
    action = (request.POST.get("action") or "").strip()
    if action == "comp":
        row.status = "active"
        row.comped = True
        row.expires_at = None
        row.mode = "platform"
        row.save(update_fields=["status", "comped", "expires_at", "mode", "updated_at"])
        write_platform_audit(request, "sms.comp", target=isp.slug, detail="SMS add-on comped")
        messages.success(request, f"SMS comped for {isp.name}.")
    elif action == "disable":
        row.status = "disabled"
        row.save(update_fields=["status", "updated_at"])
        write_platform_audit(request, "sms.disable", target=isp.slug)
        messages.success(request, f"SMS disabled for {isp.name}.")
    elif action == "enable":
        row.status = "active"
        row.expires_at = None
        row.save(update_fields=["status", "expires_at", "updated_at"])
        write_platform_audit(request, "sms.enable", target=isp.slug)
        messages.success(request, f"SMS enabled for {isp.name}.")
    else:
        messages.error(request, "Unknown action.")
    return redirect("platform:sms")


@platform_required
@require_POST
def sms_wallet_adjust(request, isp_id):
    isp = get_object_or_404(Isp, pk=isp_id)
    amount = _money(request.POST.get("amount"))
    reason = (request.POST.get("reason") or "").strip()[:200]
    if amount is None:
        messages.error(request, "Enter a valid amount, for example 250 or -50.")
        return redirect("platform:sms")
    try:
        txn = adjust_wallet(isp, amount, reason=reason, actor=request.user)
    except Exception as exc:  # noqa: BLE001
        messages.error(request, str(exc) or "Could not adjust this wallet.")
        return redirect("platform:sms")
    write_platform_audit(
        request,
        "sms.wallet_adjust",
        target=isp.slug,
        detail=f"{txn.type} {txn.amount}; balance {txn.balance_after}; reason={reason}",
    )
    messages.success(request, f"Wallet updated. New balance KES {txn.balance_after}.")
    return redirect("platform:sms")
