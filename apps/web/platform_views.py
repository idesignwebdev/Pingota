"""Platform console access, roles, and SMS money controls.

Access boundary (unchanged from django-admin): a platform user has no ISP
membership. On top of that sit three role groups — ``platform owner``,
``platform finance`` and ``platform support`` — all of which also imply the
``platform staff`` group. Superusers are owners. Everyone else gets a 404,
so the console's existence is not disclosed to ISP operators.

Roles:
* owner   — everything, including user management, suspension, AI switches.
* finance — money: wallet adjustments, add-on comp/enable, SMS price,
  payments and audit (read).
* support — tickets, view-as-ISP, health and ISP/payment reads. No money.
"""
from __future__ import annotations

import csv
import logging
from decimal import Decimal, InvalidOperation

from django.contrib import messages
from django.contrib.auth.decorators import login_required
from django.core.paginator import Paginator
from django.db.models import Q
from django.http import Http404, HttpResponse
from django.shortcuts import get_object_or_404, redirect, render
from django.utils import timezone
from django.views.decorators.http import require_GET, require_POST

from apps.addons.models import (
    Addon,
    PlatformSMSConfig,
    SMSProviderConfig,
    TenantAddon,
    Wallet,
    WalletTransaction,
)
from apps.addons.services import adjust_wallet, normalise_phone, tenant_has_addon
from apps.tenants.models import Isp, PlatformAuditLog
from core.security import get_client_ip
from core.times import end_of_day, start_of_day

log = logging.getLogger(__name__)

PLATFORM_STAFF_GROUP = "platform staff"
PLATFORM_OWNER_GROUP = "platform owner"
PLATFORM_FINANCE_GROUP = "platform finance"
PLATFORM_SUPPORT_GROUP = "platform support"
ROLE_GROUPS = {
    "owner": PLATFORM_OWNER_GROUP,
    "finance": PLATFORM_FINANCE_GROUP,
    "support": PLATFORM_SUPPORT_GROUP,
}
ROLE_LEVELS = {"support": 1, "finance": 2, "owner": 3}
MIN_REASON_LENGTH = 5


def platform_role(user) -> str:
    """owner / finance / support for a console user, or '' when not platform."""
    if not getattr(user, "is_authenticated", False):
        return ""
    if _has_membership(user):
        return ""
    if user.is_superuser:
        return "owner"
    groups = set(user.groups.values_list("name", flat=True))
    if PLATFORM_OWNER_GROUP in groups:
        return "owner"
    if PLATFORM_FINANCE_GROUP in groups:
        return "finance"
    if PLATFORM_SUPPORT_GROUP in groups or PLATFORM_STAFF_GROUP in groups:
        return "support"
    return ""


def _has_membership(user) -> bool:
    try:
        return user.membership is not None
    except Exception:  # noqa: BLE001
        return False


def is_platform_user(user) -> bool:
    if not getattr(user, "is_authenticated", False) or _has_membership(user):
        return False
    return bool(platform_role(user))


def platform_required(view=None, *, min_role="support"):
    """Console gate. ``min_role`` is support (entry), finance, or owner."""

    def decorator(func):
        @login_required
        def wrapper(request, *args, **kwargs):
            if _has_membership(request.user):
                raise Http404()
            role = platform_role(request.user)
            if not role or ROLE_LEVELS[role] < ROLE_LEVELS[min_role]:
                raise Http404()
            request.platform_role = role
            return func(request, *args, **kwargs)

        return wrapper

    if view is not None:
        return decorator(view)
    return decorator


def finance_required(view):
    return platform_required(view, min_role="finance")


def owner_required(view):
    return platform_required(view, min_role="owner")


def write_platform_audit(request, action: str, *, target: str = "", detail: str = "") -> None:
    PlatformAuditLog.objects.create(
        actor=request.user if request.user.is_authenticated else None,
        action=action[:80],
        target=target[:120],
        detail=detail[:1000],
        ip_address=get_client_ip(request)[:45],
    )


def write_audit(request, action: str, *, isp=None, target: str = "", detail: str = "") -> None:
    """Platform audit row, plus the per-ISP trail when an ISP is involved."""
    write_platform_audit(request, action, target=target, detail=detail)
    if isp is not None:
        from apps.tenants.models import AuditLog

        AuditLog.objects.create(
            isp=isp,
            actor=request.user if request.user.is_authenticated else None,
            action=action[:80],
            target=target[:120],
            detail=detail[:1000],
            ip_address=get_client_ip(request)[:45],
        )


def reason_from(request) -> str:
    return (request.POST.get("reason") or "").strip()


def valid_reason(request, *, action_label="this change") -> bool:
    """Money, suspension and access changes need a usable reason."""
    if len(reason_from(request)) < MIN_REASON_LENGTH:
        messages.error(
            request,
            f"Give a reason of at least {MIN_REASON_LENGTH} characters for {action_label}.",
        )
        return False
    return True


def _money(value) -> Decimal | None:
    try:
        return Decimal(str(value)).quantize(Decimal("0.01"))
    except (InvalidOperation, TypeError, ValueError):
        return None


def paginate(request, queryset, per_page=25):
    paginator = Paginator(queryset, per_page)
    page_obj = paginator.get_page(request.GET.get("page"))
    params = request.GET.copy()
    params.pop("page", None)
    params.pop("export", None)
    return page_obj, params.urlencode()


def csv_response(filename, headers, rows):
    response = HttpResponse(content_type="text/csv")
    response["Content-Disposition"] = f'attachment; filename="{filename}"'
    writer = csv.writer(response)
    writer.writerow(headers)
    writer.writerows(rows)
    return response


def parse_date_range(request):
    """(from_dt, to_dt) aware bounds from YYYY-MM-DD GET params, else None."""
    from datetime import datetime, time, timedelta

    def bound(name, end=False):
        raw = (request.GET.get(name) or "").strip()
        if not raw:
            return None
        try:
            parsed = datetime.strptime(raw, "%Y-%m-%d").date()
        except ValueError:
            return None
        return end_of_day(parsed) if end else start_of_day(parsed)

    return bound("date_from"), bound("date_to", end=True)


@platform_required
@require_GET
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
    platform_sms = PlatformSMSConfig.objects.order_by("-updated_at").first()
    platform_balance = ""
    if (
        platform_sms is not None
        and platform_sms.enabled
        and platform_sms.api_key
        and platform_sms.provider in {"africastalking", "textsms", "zetatel"}
    ):
        try:
            from apps.addons.providers import OWN_PROVIDER_CLASSES

            platform_balance = OWN_PROVIDER_CLASSES[platform_sms.provider](platform_sms).balance()
        except Exception:  # noqa: BLE001 - the page must still render
            platform_balance = "Balance unavailable"
    return render(
        request,
        "admin/platform_sms.html",
        {
            "platform_nav": "sms",
            "addon": addon,
            "rows": rows,
            "active_count": active_count,
            "wallet_total": sum((wallet.balance for wallet in wallets.values()), Decimal("0.00")),
            "audit": PlatformAuditLog.objects.filter(action__startswith="sms.")[:20],
            "platform_sms": platform_sms,
            "platform_sms_key_saved": bool(platform_sms and platform_sms.api_key),
            "platform_providers": SMSProviderConfig.PROVIDERS,
            "platform_balance": platform_balance,
            "platform_role": platform_role(request.user),
        },
    )


@finance_required
@require_POST
def sms_price(request):
    if not valid_reason(request, action_label="changing the SMS price"):
        return redirect("platform:sms")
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
        detail=f"price {old} -> {price}; active={addon.active}; reason={reason_from(request)}",
    )
    messages.success(request, f"SMS price set to KES {price} per part.")
    return redirect("platform:sms")


@finance_required
@require_POST
def sms_platform_provider_save(request):
    if not valid_reason(request, action_label="changing the platform SMS provider"):
        return redirect("platform:sms")
    provider = (request.POST.get("provider") or "mobitech").strip()
    if provider not in {value for value, _label in SMSProviderConfig.PROVIDERS}:
        messages.error(request, "Choose a provider.")
        return redirect("platform:sms")
    config = PlatformSMSConfig.objects.order_by("-updated_at").first()
    if config is None:
        config = PlatformSMSConfig()
    config.provider = provider
    config.username = (request.POST.get("username") or "").strip()[:120]
    config.sender_id = (request.POST.get("sender_id") or "").strip()[:32]
    config.webhook_url = (request.POST.get("webhook_url") or "").strip()[:200]
    if request.POST.get("api_key"):
        config.set_api_key(request.POST["api_key"].strip())
    config.enabled = request.POST.get("enabled") == "on"
    config.save()
    write_platform_audit(
        request,
        "sms.platform_provider",
        target="platform_sms",
        detail=(
            f"provider={provider}; enabled={config.enabled}; "
            f"key_saved={bool(config.api_key)}; reason={reason_from(request)}"
        ),
    )
    messages.success(request, "Platform SMS provider saved.")
    return redirect("platform:sms")


@finance_required
@require_POST
def sms_platform_provider_test(request):
    config = PlatformSMSConfig.objects.filter(enabled=True).order_by("-updated_at").first()
    if config is None:
        messages.error(request, "Save and enable a platform provider first.")
        return redirect("platform:sms")
    try:
        phone = normalise_phone(request.POST.get("phone") or "")
    except Exception:  # noqa: BLE001 - SMSError carries the wording
        messages.error(request, "Enter a Kenyan phone number such as 0712 345 678.")
        return redirect("platform:sms")
    masked = f"{phone[:5]}****{phone[-3:]}" if len(phone) >= 8 else "that number"
    from apps.addons.providers import OWN_PROVIDER_CLASSES

    adapter = OWN_PROVIDER_CLASSES.get(config.provider)
    if adapter is None:
        messages.error(request, "That provider is not available right now.")
        return redirect("platform:sms")
    result = adapter(config).send(
        phone,
        "Pingota: this is a test SMS from the platform provider.",
        sender_id=config.sender_id,
    )
    config.last_tested_at = timezone.now()
    config.last_test_ok = result.ok
    config.last_test_error = "" if result.ok else (result.error or result.message or "Test failed.")[:300]
    config.save(update_fields=["last_tested_at", "last_test_ok", "last_test_error", "updated_at"])
    write_platform_audit(
        request,
        "sms.platform_provider_test",
        target="platform_sms",
        detail=f"provider={config.provider}; ok={result.ok}; to={masked}",
    )
    if result.ok:
        messages.success(request, f"Test SMS sent to {masked}.")
    else:
        messages.error(request, result.error or "The test SMS could not be sent. Check the provider details and try again.")
    return redirect("platform:sms")


@finance_required
@require_POST
def sms_tenant_action(request, isp_id):
    if not valid_reason(request, action_label="changing an add-on"):
        return redirect("platform:sms")
    isp = get_object_or_404(Isp, pk=isp_id)
    addon = get_object_or_404(Addon, code="sms")
    row, _ = TenantAddon.objects.get_or_create(isp=isp, addon=addon)
    action = (request.POST.get("action") or "").strip()
    reason = reason_from(request)
    if action == "comp":
        row.status = "active"
        row.comped = True
        row.expires_at = None
        row.mode = "platform"
        row.save(update_fields=["status", "comped", "expires_at", "mode", "updated_at"])
        write_audit(request, "sms.comp", isp=isp, target=isp.slug, detail=f"SMS add-on comped; reason={reason}")
        messages.success(request, f"SMS comped for {isp.name}.")
    elif action == "disable":
        row.status = "disabled"
        row.save(update_fields=["status", "updated_at"])
        write_audit(request, "sms.disable", isp=isp, target=isp.slug, detail=f"SMS disabled; reason={reason}")
        messages.success(request, f"SMS disabled for {isp.name}.")
    elif action == "enable":
        row.status = "active"
        row.expires_at = None
        row.save(update_fields=["status", "expires_at", "updated_at"])
        write_audit(request, "sms.enable", isp=isp, target=isp.slug, detail=f"SMS enabled; reason={reason}")
        messages.success(request, f"SMS enabled for {isp.name}.")
    else:
        messages.error(request, "Unknown action.")
    return redirect("platform:sms")


@finance_required
@require_POST
def sms_wallet_adjust(request, isp_id):
    if not valid_reason(request, action_label="adjusting a wallet"):
        return redirect("platform:sms")
    isp = get_object_or_404(Isp, pk=isp_id)
    amount = _money(request.POST.get("amount"))
    reason = reason_from(request)[:200]
    if amount is None:
        messages.error(request, "Enter a valid amount, for example 250 or -50.")
        return redirect("platform:sms")
    try:
        txn = adjust_wallet(isp, amount, reason=reason, actor=request.user)
    except Exception as exc:  # noqa: BLE001
        messages.error(request, str(exc) or "Could not adjust this wallet.")
        return redirect("platform:sms")
    write_audit(
        request,
        "sms.wallet_adjust",
        isp=isp,
        target=isp.slug,
        detail=f"{txn.type} {txn.amount}; balance {txn.balance_after}; reason={reason}",
    )
    messages.success(request, f"Wallet updated. New balance KES {txn.balance_after}.")
    return redirect("platform:sms")
