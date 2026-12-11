"""Platform console sections: dashboard, ISPs, add-ons/SMS, health,
payments, users and audit. Reuses existing models/services; no duplicates.
"""
from __future__ import annotations

import logging
from datetime import timedelta
from decimal import Decimal

from django.conf import settings
from django.contrib import messages
from django.contrib.auth import get_user_model
from django.contrib.auth.models import Group
from django.contrib.auth.tokens import default_token_generator
from django.db.models import Q, Sum
from django.shortcuts import get_object_or_404, redirect, render
from django.utils import timezone
from django.utils.encoding import force_bytes
from django.utils.http import urlsafe_base64_encode
from django.views.decorators.http import require_GET, require_POST

from apps.accounts.models import Membership, SignupRequest
from apps.addons.models import (
    Addon,
    SMSLog,
    SMSProviderConfig,
    SMSTopup,
    TenantAddon,
    Wallet,
    WalletTransaction,
)
from apps.addons.services import adjust_wallet, send_sms
from core.times import iso_utc, start_of_day, to_display
from apps.billing.models import Payment, PlanPayment, WebhookEvent
from apps.helpdesk.models import Enquiry, Ticket
from apps.helpdesk.services import unread_counts
from apps.network.models import Customer, Package, SessionEvent, Voucher
from apps.tenants.models import (
    AuditLog,
    EmailProviderConfig,
    Isp,
    NotificationLog,
    PlatformAuditLog,
    Router,
    RouterAction,
    SubscriptionPlan,
)
from apps.web.platform_views import (
    ROLE_GROUPS,
    csv_response,
    finance_required,
    owner_required,
    paginate,
    parse_date_range,
    platform_required,
    reason_from,
    valid_reason,
    write_audit,
    write_platform_audit,
)
from apps.web.platform_support_views import start_support_view

log = logging.getLogger(__name__)
User = get_user_model()
MASKED = "•" * 12


# --- helpers -----------------------------------------------------------------

def send_password_reset(request, user) -> bool:
    address = (user.email or "").strip()
    if not address or not user.is_active:
        messages.error(request, "That account has no email address, so no reset link can be sent.")
        return False
    uid = urlsafe_base64_encode(force_bytes(user.pk))
    token = default_token_generator.make_token(user)
    from django.urls import reverse

    reset_url = request.build_absolute_uri(
        reverse("password_reset_confirm", kwargs={"uidb64": uid, "token": token})
    )
    membership = getattr(user, "membership", None)
    business_name = membership.isp.name if membership else "Pingota"
    try:
        from core import mailer

        mailer.password_reset_email(
            address, business_name=business_name, reset_url=reset_url, isp=membership.isp if membership else None
        )
    except Exception:  # noqa: BLE001 - report plainly, never fail the page
        log.exception("platform password reset mail failed for user %s", user.pk)
        messages.error(request, "The reset email could not be sent. Try again in a few minutes.")
        return False
    messages.success(request, f"Password reset email sent to {address}.")
    return True


def _ticket_message_rows(tickets):
    """(ticket_id, author_type, is_internal, created_at) for many tickets in
    one query, oldest first per ticket. Replaces a ``ticket.messages.all()``
    per ticket (300 queries and every message row on the dashboard)."""
    from apps.helpdesk.models import TicketMessage

    ids = [t.pk for t in tickets]
    if not ids:
        return []
    return list(
        TicketMessage.objects.filter(ticket_id__in=ids)
        .order_by("ticket_id", "created_at")
        .values_list("ticket_id", "author_type", "is_internal", "created_at")
    )


def _waiting_over_24h():
    cutoff = timezone.now() - timedelta(hours=24)
    waiting = []
    tickets = list(
        Ticket.objects.filter(status="open")
        .select_related("isp")
        .order_by("updated_at")[:300]
    )
    last_tenant: dict = {}
    last_platform: dict = {}
    for ticket_id, author_type, is_internal, created_at in _ticket_message_rows(tickets):
        if author_type == "tenant":
            last_tenant[ticket_id] = created_at
        elif author_type == "platform" and not is_internal:
            last_platform[ticket_id] = created_at
    for ticket in tickets:
        tenant_at = last_tenant.get(ticket.pk)
        if tenant_at is None or tenant_at >= cutoff:
            continue
        platform_at = last_platform.get(ticket.pk)
        if platform_at is not None and platform_at >= tenant_at:
            continue
        waiting.append(ticket)
    return waiting


def _avg_first_response_hours():
    since = timezone.now() - timedelta(days=90)
    tickets = list(Ticket.objects.filter(created_at__gte=since).order_by("created_at")[:300])
    first_tenant: dict = {}
    first_platform: dict = {}
    for ticket_id, author_type, is_internal, created_at in _ticket_message_rows(tickets):
        if author_type == "tenant":
            first_tenant.setdefault(ticket_id, created_at)
        elif author_type == "platform" and not is_internal:
            first_platform.setdefault(ticket_id, created_at)
    samples = []
    for ticket_id, tenant_at in first_tenant.items():
        platform_at = first_platform.get(ticket_id)
        if platform_at is not None and platform_at >= tenant_at:
            samples.append((platform_at - tenant_at).total_seconds() / 3600)
    if not samples:
        return None
    return round(sum(samples) / len(samples), 1)


# --- Dashboard ----------------------------------------------------------------

@platform_required
@require_GET
def dashboard(request):
    now = timezone.now()
    month_start = now - timedelta(days=30)
    waiting = _waiting_over_24h()
    low_wallets = [w for w in Wallet.objects.select_related("isp")[:500] if w.is_low]
    return render(
        request,
        "admin/platform_dashboard.html",
        {
            "platform_nav": "dashboard",
            "open_tickets": Ticket.objects.filter(status="open").count(),
            "pending_tickets": Ticket.objects.filter(status="pending").count(),
            "unread_tickets": sum(
                1
                for n in unread_counts(
                    Ticket.objects.filter(status__in=["open", "pending"]).only(
                        "id", "last_viewed_by_platform_at"
                    )[:200],
                    "platform",
                ).values()
                if n > 0
            ),
            "waiting_24h": waiting,
            "waiting_24h_count": len(waiting),
            "avg_first_response": _avg_first_response_hours(),
            "new_isps_30d": Isp.objects.filter(created_at__gte=month_start).count(),
            "new_isps": Isp.objects.order_by("-created_at")[:5],
            "revenue_total": PlanPayment.objects.filter(status="paid").aggregate(t=Sum("amount"))["t"] or Decimal("0"),
            "revenue_30d": PlanPayment.objects.filter(status="paid", paid_at__gte=month_start).aggregate(t=Sum("amount"))["t"] or Decimal("0"),
            "attention": {
                "low_wallets": low_wallets,
                "failed_sms_24h": SMSLog.objects.filter(status="failed", created_at__gte=now - timedelta(hours=24)).count(),
                "offline_routers": Router.objects.filter(status="error").count(),
                "failed_plan_payments_24h": PlanPayment.objects.filter(status="failed", created_at__gte=now - timedelta(hours=24)).count(),
                "pending_signups": SignupRequest.objects.filter(status="pending").count(),
                "new_enquiries": Enquiry.objects.filter(status="new").count(),
                "unprocessed_webhooks": WebhookEvent.objects.filter(processed=False).count(),
                "suspended_isps": Isp.objects.filter(status="suspended").count(),
            },
        },
    )


# --- ISPs ---------------------------------------------------------------------

def _isp_summary(isp):
    isp.router_count = isp.routers.count()
    isp.customer_count = Customer.objects.filter(isp=isp).count()
    isp.revenue = (
        PlanPayment.objects.filter(isp=isp, status="paid").aggregate(t=Sum("amount"))["t"]
        or Decimal("0")
    )
    return isp


@platform_required
@require_GET
def isp_list(request):
    q = (request.GET.get("q") or "").strip()
    status = (request.GET.get("status") or "").strip()
    plan = (request.GET.get("plan") or "").strip()
    isps = Isp.objects.order_by("name")
    if status in {v for v, _ in Isp.STATUS_CHOICES}:
        isps = isps.filter(status=status)
    if plan:
        isps = isps.filter(plan=plan)
    if q:
        isps = isps.filter(Q(name__icontains=q) | Q(slug__icontains=q) | Q(phone__icontains=q))
    if request.GET.get("export") == "csv":
        rows = []
        for isp in isps[:1000]:
            _isp_summary(isp)
            rows.append([isp.name, isp.slug, isp.plan_label, isp.status, isp.router_count, isp.customer_count, str(isp.revenue), iso_utc(isp.created_at)])
        return csv_response("platform-isps.csv", ["Name", "Slug", "Plan", "Status", "Routers", "Customers", "Revenue KES", "Created"], rows)
    page_obj, querystring = paginate(request, isps, per_page=25)
    for isp in page_obj:
        _isp_summary(isp)
    return render(
        request,
        "admin/platform_isps.html",
        {
            "platform_nav": "isps",
            "isps": page_obj,
            "page_obj": page_obj,
            "querystring": querystring,
            "q": q,
            "status": status,
            "plan_filter": plan,
            "plans": SubscriptionPlan.objects.order_by("code"),
            "statuses": Isp.STATUS_CHOICES,
        },
    )


@platform_required
@require_GET
def isp_detail(request, isp_id):
    isp = get_object_or_404(Isp, pk=isp_id)
    _isp_summary(isp)
    wallet = Wallet.objects.filter(isp=isp).first()
    paystack = getattr(isp, "paystack", None)
    mpesa = getattr(isp, "mpesa", None)
    return render(
        request,
        "admin/platform_isp_detail.html",
        {
            "platform_nav": "isps",
            "isp": isp,
            "addons_rows": TenantAddon.objects.filter(isp=isp).select_related("addon"),
            "all_addons": Addon.objects.order_by("name"),
            "wallet": wallet,
            "routers": isp.routers.all(),
            "members": Membership.objects.filter(isp=isp).select_related("user"),
            "package_count": Package.objects.filter(isp=isp).count(),
            "voucher_unused": Voucher.objects.filter(isp=isp, state="unused").count(),
            "guest_revenue": Payment.objects.filter(isp=isp, status="paid").aggregate(t=Sum("amount"))["t"] or Decimal("0"),
            "plan_payments": PlanPayment.objects.filter(isp=isp).order_by("-created_at")[:10],
            "topups": SMSTopup.objects.filter(isp=isp).order_by("-created_at")[:10],
            "tickets": Ticket.objects.filter(isp=isp).order_by("-updated_at")[:10],
            "recent_audit": AuditLog.objects.filter(isp=isp).order_by("-created_at")[:15],
            "paystack_state": {
                "exists": paystack is not None,
                "enabled": bool(paystack and paystack.enabled),
                "public_key": paystack.public_key if paystack else "",
                "subaccount": paystack.subaccount_code if paystack else "",
                "secret": MASKED if (paystack and paystack.secret_key) else "not set",
            },
            "mpesa_state": {
                "exists": mpesa is not None,
                "enabled": bool(mpesa and mpesa.enabled),
                "shortcode": MASKED if (mpesa and mpesa.shortcode) else "not set",
                "secret": MASKED if (mpesa and mpesa.consumer_secret) else "not set",
                "passkey": MASKED if (mpesa and mpesa.passkey) else "not set",
            },
        },
    )


@owner_required
@require_POST
def isp_suspend(request, isp_id):
    isp = get_object_or_404(Isp, pk=isp_id)
    action = (request.POST.get("action") or "").strip()
    if action not in {"suspend", "unsuspend"}:
        messages.error(request, "Choose suspend or unsuspend.")
        return redirect("platform:isp_detail", isp_id=isp.id)
    if not valid_reason(request, action_label=f"{action}ing {isp.name}"):
        return redirect("platform:isp_detail", isp_id=isp.id)
    isp.status = "suspended" if action == "suspend" else "active"
    isp.save(update_fields=["status"])
    verb = "suspended" if action == "suspend" else "unsuspended"
    write_audit(request, f"isp.{action}", isp=isp, target=isp.slug, detail=f"reason={reason_from(request)}")
    messages.success(request, f"{isp.name} {verb}.")
    if action == "unsuspend" and isp.service_suspended:
        messages.warning(request, f"{isp.name} is still suspended because its trial or paid plan has ended.")
    return redirect("platform:isp_detail", isp_id=isp.id)


@finance_required
@require_POST
def isp_addon_action(request, isp_id):
    isp = get_object_or_404(Isp, pk=isp_id)
    if not valid_reason(request, action_label="changing an add-on"):
        return redirect("platform:isp_detail", isp_id=isp.id)
    addon = get_object_or_404(Addon, pk=(request.POST.get("addon_id") or "").strip())
    row, _ = TenantAddon.objects.get_or_create(isp=isp, addon=addon)
    action = (request.POST.get("action") or "").strip()
    reason = reason_from(request)
    if action == "comp":
        row.status, row.comped, row.expires_at, row.mode = "active", True, None, "platform"
        row.save(update_fields=["status", "comped", "expires_at", "mode", "updated_at"])
    elif action == "enable":
        row.status, row.expires_at = "active", None
        row.save(update_fields=["status", "expires_at", "updated_at"])
    elif action == "disable":
        row.status = "disabled"
        row.save(update_fields=["status", "updated_at"])
    else:
        messages.error(request, "Unknown add-on action.")
        return redirect("platform:isp_detail", isp_id=isp.id)
    write_audit(request, f"addon.{action}", isp=isp, target=isp.slug, detail=f"addon={addon.code}; reason={reason}")
    messages.success(request, f"{addon.name} {action}d for {isp.name}." if action != "comp" else f"{addon.name} comped for {isp.name}.")
    return redirect("platform:isp_detail", isp_id=isp.id)


@finance_required
@require_POST
def isp_wallet_adjust(request, isp_id):
    isp = get_object_or_404(Isp, pk=isp_id)
    if not valid_reason(request, action_label="adjusting a wallet"):
        return redirect("platform:isp_detail", isp_id=isp.id)
    from apps.web.platform_views import _money

    amount = _money(request.POST.get("amount"))
    if amount is None or amount == 0:
        messages.error(request, "Enter a non-zero amount, for example 250 or -50.")
        return redirect("platform:isp_detail", isp_id=isp.id)
    try:
        txn = adjust_wallet(isp, amount, reason=reason_from(request)[:200], actor=request.user)
    except Exception as exc:  # noqa: BLE001
        messages.error(request, str(exc) or "Could not adjust this wallet.")
        return redirect("platform:isp_detail", isp_id=isp.id)
    write_audit(request, "wallet.adjust", isp=isp, target=isp.slug, detail=f"{txn.type} {txn.amount}; balance {txn.balance_after}; reason={reason_from(request)}")
    messages.success(request, f"Wallet updated. New balance KES {txn.balance_after}.")
    return redirect("platform:isp_detail", isp_id=isp.id)


@owner_required
@require_POST
def isp_password_reset(request, isp_id):
    isp = get_object_or_404(Isp, pk=isp_id)
    if not valid_reason(request, action_label="sending a password reset"):
        return redirect("platform:isp_detail", isp_id=isp.id)
    user_id = (request.POST.get("user_id") or "").strip()
    if user_id:
        user = get_object_or_404(User, pk=user_id)
    else:
        membership = Membership.objects.filter(isp=isp, role="owner").select_related("user").first()
        if membership is None:
            messages.error(request, f"{isp.name} has no owner login to reset.")
            return redirect("platform:isp_detail", isp_id=isp.id)
        user = membership.user
    if send_password_reset(request, user):
        write_audit(request, "user.password_reset_sent", isp=isp, target=user.username, detail=f"reason={reason_from(request)}")
    return redirect("platform:isp_detail", isp_id=isp.id)


@platform_required
@require_POST
def isp_view_as(request, isp_id):
    isp = get_object_or_404(Isp, pk=isp_id)
    if not valid_reason(request, action_label="starting a view of the ISP panel"):
        return redirect("platform:isp_detail", isp_id=isp.id)
    _, minutes = start_support_view(request, isp=isp, ticket=None, reason=reason_from(request))
    messages.warning(request, f"Read-only support view for {isp.name} started. It ends in {minutes} minutes. Customer phone numbers are hidden.")
    return redirect("/admin/")


# --- Add-ons & SMS --------------------------------------------------------------

@platform_required
@require_GET
def addons_page(request):
    q = (request.GET.get("q") or "").strip()
    status = (request.GET.get("status") or "").strip()
    addon_code = (request.GET.get("addon") or "").strip()
    rows = TenantAddon.objects.select_related("isp", "addon").order_by("isp__name")
    if status in {v for v, _ in TenantAddon.STATUS}:
        rows = rows.filter(status=status)
    if addon_code:
        rows = rows.filter(addon__code=addon_code)
    if q:
        rows = rows.filter(Q(isp__name__icontains=q) | Q(isp__slug__icontains=q))
    page_obj, querystring = paginate(request, rows, per_page=25)
    return render(
        request,
        "admin/platform_addons.html",
        {
            "platform_nav": "addons",
            "catalogue": Addon.objects.order_by("name"),
            "rows": page_obj,
            "page_obj": page_obj,
            "querystring": querystring,
            "q": q,
            "status": status,
            "addon_filter": addon_code,
            "statuses": TenantAddon.STATUS,
        },
    )


@finance_required
@require_POST
def addon_price(request, addon_id):
    addon = get_object_or_404(Addon, pk=addon_id)
    if not valid_reason(request, action_label="changing an add-on price"):
        return redirect("platform:addons")
    from apps.web.platform_views import _money

    price = _money(request.POST.get("price"))
    if price is None or price < 0:
        messages.error(request, "Enter a valid price.")
        return redirect("platform:addons")
    old = addon.price
    addon.price = price
    addon.active = request.POST.get("active") == "on"
    addon.save(update_fields=["price", "active"])
    write_platform_audit(request, "addon.price", target=f"addon:{addon.code}", detail=f"price {old} -> {price}; active={addon.active}; reason={reason_from(request)}")
    messages.success(request, f"{addon.name} price set to KES {price}.")
    return redirect("platform:addons")


@platform_required
@require_GET
def sms_logs(request):
    q = (request.GET.get("q") or "").strip()
    status = (request.GET.get("status") or "").strip()
    purpose = (request.GET.get("purpose") or "").strip()
    logs = SMSLog.objects.select_related("isp").order_by("-created_at")
    if status in {v for v, _ in SMSLog.STATUS}:
        logs = logs.filter(status=status)
    if purpose:
        logs = logs.filter(purpose=purpose)
    if q:
        logs = logs.filter(Q(isp__name__icontains=q) | Q(to__icontains=q) | Q(provider_message_id__icontains=q))
    if request.GET.get("export") == "csv":
        rows = [[log.isp.slug, log.to, log.purpose, log.parts, str(log.cost), log.status, log.provider, iso_utc(log.created_at)] for log in logs[:2000]]
        return csv_response("platform-sms-logs.csv", ["ISP", "To", "Purpose", "Parts", "Cost KES", "Status", "Provider", "Created"], rows)
    page_obj, querystring = paginate(request, logs, per_page=25)
    return render(
        request,
        "admin/platform_sms_logs.html",
        {
            "platform_nav": "sms",
            "logs": page_obj,
            "page_obj": page_obj,
            "querystring": querystring,
            "q": q,
            "status": status,
            "purpose": purpose,
            "statuses": SMSLog.STATUS,
            "purposes": SMSLog.objects.values_list("purpose", flat=True).distinct().order_by("purpose")[:50],
        },
    )


@finance_required
@require_POST
def sms_log_retry(request, log_id):
    row = get_object_or_404(SMSLog, pk=log_id)
    if row.status != "failed":
        messages.error(request, "Only failed SMS messages can be retried.")
        return redirect("platform:sms_logs")
    result = send_sms(row.isp, row.to, row.body, row.purpose)
    if result.ok:
        write_audit(request, "sms.retry", isp=row.isp, target=row.isp.slug, detail=f"original_log={row.pk}; to={row.to}")
        messages.success(request, "SMS queued again. It will be charged as a new send.")
    else:
        messages.error(request, result.message or "This SMS could not be queued again.")
    return redirect("platform:sms_logs")


@platform_required
@require_GET
def wallets_page(request):
    q = (request.GET.get("q") or "").strip()
    txn_type = (request.GET.get("type") or "").strip()
    from django.core.paginator import Paginator

    wallets = Wallet.objects.select_related("isp").order_by("isp__name")
    if q:
        wallets = wallets.filter(Q(isp__name__icontains=q) | Q(isp__slug__icontains=q))
    txns = WalletTransaction.objects.select_related("isp").order_by("-created_at")
    if txn_type in {v for v, _ in WalletTransaction.TYPES}:
        txns = txns.filter(type=txn_type)
    if q:
        txns = txns.filter(Q(isp__name__icontains=q) | Q(reference__icontains=q) | Q(reason__icontains=q))
    if request.GET.get("export") == "csv":
        rows = [[t.isp.slug, t.type, str(t.amount), str(t.balance_after), t.reference, t.reason, iso_utc(t.created_at)] for t in txns[:2000]]
        return csv_response("platform-wallet-transactions.csv", ["ISP", "Type", "Amount KES", "Balance after", "Reference", "Reason", "Created"], rows)
    page_obj, querystring = paginate(request, txns, per_page=25)
    topups = SMSTopup.objects.select_related("isp").order_by("-created_at")
    topup_q = (request.GET.get("topup_status") or "").strip()
    if topup_q in {v for v, _ in SMSTopup.STATUS}:
        topups = topups.filter(status=topup_q)
    topup_page = Paginator(topups, 25).get_page(request.GET.get("topup_page"))
    return render(
        request,
        "admin/platform_wallets.html",
        {
            "platform_nav": "addons",
            "wallets": list(wallets[:200]),
            "transactions": page_obj,
            "page_obj": page_obj,
            "querystring": querystring,
            "topups": topup_page,
            "topup_status": topup_q,
            "q": q,
            "txn_type": txn_type,
            "types": WalletTransaction.TYPES,
            "topup_statuses": SMSTopup.STATUS,
        },
    )


@platform_required
@require_GET
def providers_page(request):
    q = (request.GET.get("q") or "").strip()
    configs = SMSProviderConfig.objects.select_related("isp").order_by("isp__name")
    if q:
        configs = configs.filter(Q(isp__name__icontains=q) | Q(username__icontains=q))
    page_obj, querystring = paginate(request, configs, per_page=25)
    return render(
        request,
        "admin/platform_providers.html",
        {
            "platform_nav": "addons",
            "configs": page_obj,
            "page_obj": page_obj,
            "querystring": querystring,
            "q": q,
            "masked": MASKED,
        },
    )


@owner_required
@require_POST
def provider_toggle(request, config_id):
    config = get_object_or_404(SMSProviderConfig, pk=config_id)
    config.enabled = not config.enabled
    config.save(update_fields=["enabled"])
    write_audit(request, "sms_provider.toggle", isp=config.isp, target=config.isp.slug, detail=f"enabled={config.enabled}")
    messages.success(request, f"SMS provider {'enabled' if config.enabled else 'disabled'} for {config.isp.name}.")
    return redirect("platform:providers")


# --- Health ---------------------------------------------------------------------

@platform_required
@require_GET
def health_page(request):
    now = timezone.now()
    q = (request.GET.get("q") or "").strip()
    status = (request.GET.get("status") or "").strip()
    routers = Router.objects.select_related("isp").order_by("-last_seen_at")
    if status in {v for v, _ in Router.STATUS}:
        routers = routers.filter(status=status)
    if q:
        routers = routers.filter(Q(name__icontains=q) | Q(isp__name__icontains=q) | Q(tunnel_address__icontains=q))
    page_obj, querystring = paginate(request, routers, per_page=25)
    queued = SMSLog.objects.filter(status="queued")
    oldest_queued = queued.order_by("created_at").first()
    return render(
        request,
        "admin/platform_health.html",
        {
            "platform_nav": "health",
            "routers": page_obj,
            "page_obj": page_obj,
            "querystring": querystring,
            "q": q,
            "status": status,
            "router_statuses": Router.STATUS,
            "low_wallets": [w for w in Wallet.objects.select_related("isp")[:500] if w.is_low],
            "failed_plan_payments": PlanPayment.objects.filter(status="failed").select_related("isp").order_by("-created_at")[:15],
            "failed_payments": Payment.objects.filter(status="failed").select_related("isp", "package").order_by("-created_at")[:15],
            "failed_sms": SMSLog.objects.filter(status="failed").select_related("isp").order_by("-created_at")[:15],
            "recent_errors": SessionEvent.objects.select_related("isp", "router").filter(level="error").order_by("-created_at")[:20],
            "queue": {
                "backend": getattr(settings, "SMS_QUEUE_BACKEND", "scheduler"),
                "queued": queued.count(),
                "oldest_queued_at": oldest_queued.created_at if oldest_queued else None,
                "actions_pending": RouterAction.objects.filter(status__in=["pending", "running"]).count(),
                "actions_failed_24h": RouterAction.objects.filter(status="failed", created_at__gte=now - timedelta(hours=24)).count(),
                "unprocessed_webhooks": WebhookEvent.objects.filter(processed=False).count(),
            },
        },
    )


# --- Payments ---------------------------------------------------------------------

@platform_required
@require_GET
def payments_page(request):
    q = (request.GET.get("q") or "").strip()
    status = (request.GET.get("status") or "").strip()
    provider = (request.GET.get("provider") or "").strip()
    payments = PlanPayment.objects.select_related("isp", "plan").order_by("-created_at")
    if status in {v for v, _ in Payment.STATUS}:
        payments = payments.filter(status=status)
    if provider in {v for v, _ in Payment.PROVIDERS}:
        payments = payments.filter(provider=provider)
    if q:
        payments = payments.filter(Q(reference__icontains=q) | Q(provider_reference__icontains=q) | Q(isp__name__icontains=q))
    if request.GET.get("export") == "csv":
        rows = [[p.reference, p.isp.slug, p.plan.code, p.provider, str(p.amount), p.currency, p.status, iso_utc(p.paid_at)] for p in payments[:2000]]
        return csv_response("platform-plan-payments.csv", ["Reference", "ISP", "Plan", "Provider", "Amount", "Currency", "Status", "Paid at"], rows)
    page_obj, querystring = paginate(request, payments, per_page=25)
    now = timezone.now()
    issues = []
    for p in PlanPayment.objects.filter(status="pending", created_at__lt=now - timedelta(hours=24)).select_related("isp")[:20]:
        issues.append(f"Plan payment {p.reference} for {p.isp.name} has been pending over 24 hours (KES {p.amount}).")
    for p in PlanPayment.objects.filter(status="paid", period_end__isnull=True).select_related("isp")[:20]:
        issues.append(f"Paid plan payment {p.reference} for {p.isp.name} has no period end recorded.")
    paid_topups = SMSTopup.objects.filter(status="paid").select_related("isp")[:200]
    for topup in paid_topups:
        if not WalletTransaction.objects.filter(reference=f"topup:{topup.reference}").exists():
            issues.append(f"SMS top-up {topup.reference} for {topup.isp.name} is paid but no wallet credit was found.")
    return render(
        request,
        "admin/platform_payments.html",
        {
            "platform_nav": "payments",
            "payments": page_obj,
            "page_obj": page_obj,
            "querystring": querystring,
            "q": q,
            "status": status,
            "provider": provider,
            "statuses": Payment.STATUS,
            "providers": Payment.PROVIDERS,
            "revenue_total": PlanPayment.objects.filter(status="paid").aggregate(t=Sum("amount"))["t"] or Decimal("0"),
            "revenue_30d": PlanPayment.objects.filter(status="paid", paid_at__gte=now - timedelta(days=30)).aggregate(t=Sum("amount"))["t"] or Decimal("0"),
            "addon_revenue_topups": SMSTopup.objects.filter(status="paid").aggregate(t=Sum("amount"))["t"] or Decimal("0"),
            "addon_revenue_debits": WalletTransaction.objects.filter(type="debit").aggregate(t=Sum("amount"))["t"] or Decimal("0"),
            "platform_payments": Payment.objects.filter(settlement_rail="platform").select_related("isp", "package").order_by("-created_at")[:15],
            "sms_topups": SMSTopup.objects.select_related("isp").order_by("-created_at")[:15],
            "issues": issues,
            "plans": SubscriptionPlan.objects.order_by("code"),
        },
    )


# --- Users & roles ------------------------------------------------------------------

def _user_role_label(user):
    from apps.web.platform_views import platform_role

    role = platform_role(user)
    if role:
        return role
    membership = getattr(user, "membership", None)
    return membership.get_role_display() if membership else "No access"


@platform_required
@require_GET
def users_page(request):
    q = (request.GET.get("q") or "").strip()
    isp_slug = (request.GET.get("tenant") or "").strip()
    member_role = (request.GET.get("role") or "").strip()
    members = Membership.objects.select_related("user", "isp").order_by("isp__name", "user__username")
    if isp_slug:
        members = members.filter(isp__slug=isp_slug)
    if member_role in {v for v, _ in Membership.ROLE}:
        members = members.filter(role=member_role)
    if q:
        members = members.filter(Q(user__username__icontains=q) | Q(user__email__icontains=q) | Q(isp__name__icontains=q))
    page_obj, querystring = paginate(request, members, per_page=25)
    staff = (
        User.objects.filter(
            Q(is_superuser=True)
            | Q(groups__name__in=["platform staff", "platform owner", "platform finance", "platform support"])
        )
        .exclude(membership__isnull=False)
        .distinct()
        .order_by("username")[:100]
    )
    for user in staff:
        user.platform_label = _user_role_label(user)
    signup_status = (request.GET.get("signup_status") or "pending").strip()
    signups = SignupRequest.objects.order_by("-created_at")
    if signup_status in {v for v, _ in SignupRequest.STATUS}:
        signups = signups.filter(status=signup_status)
    return render(
        request,
        "admin/platform_users.html",
        {
            "platform_nav": "users",
            "members": page_obj,
            "page_obj": page_obj,
            "querystring": querystring,
            "q": q,
            "tenant_slug": isp_slug,
            "member_role": member_role,
            "member_roles": Membership.ROLE,
            "staff": staff,
            "signups": signups[:25],
            "signup_status": signup_status,
            "signup_statuses": SignupRequest.STATUS,
            "tenants": Isp.objects.order_by("name"),
        },
    )


@owner_required
@require_POST
def user_role_save(request, user_id):
    user = get_object_or_404(User, pk=user_id)
    if getattr(user, "membership", None) is not None:
        messages.error(request, "ISP logins get their role in the ISP panel, not here.")
        return redirect("platform:users")
    if not valid_reason(request, action_label="changing a platform role"):
        return redirect("platform:users")
    role = (request.POST.get("role") or "").strip()
    group_names = [ROLE_GROUPS[g] for g in ROLE_GROUPS] + ["platform staff"]
    user.groups.remove(*Group.objects.filter(name__in=group_names))
    if role in ROLE_GROUPS:
        for name in ["platform staff", ROLE_GROUPS[role]]:
            group, _ = Group.objects.get_or_create(name=name)
            user.groups.add(group)
        if not user.is_staff:
            user.is_staff = True
            user.save(update_fields=["is_staff"])
    elif not user.is_superuser and user.is_staff:
        user.is_staff = False
        user.save(update_fields=["is_staff"])
    write_platform_audit(request, "user.platform_role", target=user.username, detail=f"role={role or 'none'}; reason={reason_from(request)}")
    messages.success(request, f"{user.username} platform role set to {role or 'none'}.")
    return redirect("platform:users")


@owner_required
@require_POST
def user_active_toggle(request, user_id):
    user = get_object_or_404(User, pk=user_id)
    if user.pk == request.user.pk:
        messages.error(request, "You cannot deactivate your own login.")
        return redirect("platform:users")
    if not valid_reason(request, action_label="changing account access"):
        return redirect("platform:users")
    user.is_active = not user.is_active
    user.save(update_fields=["is_active"])
    membership = getattr(user, "membership", None)
    write_audit(
        request,
        "user.deactivate" if not user.is_active else "user.reactivate",
        isp=membership.isp if membership else None,
        target=user.username,
        detail=f"active={user.is_active}; reason={reason_from(request)}",
    )
    messages.success(request, f"{user.username} {'deactivated' if not user.is_active else 'reactivated'}.")
    return redirect("platform:users")


@owner_required
@require_POST
def user_password_reset(request, user_id):
    user = get_object_or_404(User, pk=user_id)
    if not valid_reason(request, action_label="sending a password reset"):
        return redirect("platform:users")
    if send_password_reset(request, user):
        membership = getattr(user, "membership", None)
        write_audit(request, "user.password_reset_sent", isp=membership.isp if membership else None, target=user.username, detail=f"reason={reason_from(request)}")
    return redirect("platform:users")


@owner_required
@require_POST
def signup_approve(request, signup_id):
    from apps.accounts.services import SignupError, approve_signup

    signup = get_object_or_404(SignupRequest, pk=signup_id)
    if not valid_reason(request, action_label="approving a signup"):
        return redirect("platform:users")
    try:
        isp, created, password = approve_signup(signup)
    except SignupError as exc:
        messages.error(request, f"{signup.business_name}: {exc}")
        return redirect("platform:users")
    write_audit(request, "signup.approve", isp=isp, target=isp.slug, detail=f"reason={reason_from(request)}")
    if created:
        messages.success(request, f"{isp.name} created. Temporary password for {signup.email}: {password}")
    else:
        messages.success(request, f"{isp.name} created for {signup.email}, who already had a login.")
    return redirect("platform:users")


# --- Audit --------------------------------------------------------------------------

@platform_required
@require_GET
def audit_page(request):
    q = (request.GET.get("q") or "").strip()
    action = (request.GET.get("action") or "").strip()
    actor = (request.GET.get("actor") or "").strip()
    isp_q = (request.GET.get("isp") or "").strip()
    date_from, date_to = parse_date_range(request)

    entries = PlatformAuditLog.objects.select_related("actor").order_by("-created_at")
    if action:
        entries = entries.filter(action__icontains=action)
    if actor:
        entries = entries.filter(actor__username__icontains=actor)
    if isp_q:
        entries = entries.filter(Q(target__icontains=isp_q) | Q(detail__icontains=isp_q))
    if q:
        entries = entries.filter(Q(action__icontains=q) | Q(target__icontains=q) | Q(detail__icontains=q))
    if date_from:
        entries = entries.filter(created_at__gte=date_from)
    if date_to:
        entries = entries.filter(created_at__lte=date_to)
    if request.GET.get("export") == "csv":
        rows = [[e.action, e.target, e.actor.username if e.actor else "", iso_utc(e.created_at), e.detail] for e in entries[:2000]]
        return csv_response("platform-audit-log.csv", ["Action", "Target", "Actor", "Created", "Detail"], rows)
    page_obj, querystring = paginate(request, entries, per_page=25)

    tenant_entries = AuditLog.objects.select_related("actor", "isp").order_by("-created_at")
    if action:
        tenant_entries = tenant_entries.filter(action__icontains=action)
    if actor:
        tenant_entries = tenant_entries.filter(actor__username__icontains=actor)
    if isp_q:
        tenant_entries = tenant_entries.filter(Q(isp__slug__icontains=isp_q) | Q(isp__name__icontains=isp_q))
    if q:
        tenant_entries = tenant_entries.filter(Q(action__icontains=q) | Q(target__icontains=q) | Q(detail__icontains=q))
    if date_from:
        tenant_entries = tenant_entries.filter(created_at__gte=date_from)
    if date_to:
        tenant_entries = tenant_entries.filter(created_at__lte=date_to)
    from django.core.paginator import Paginator

    tenant_page = Paginator(tenant_entries, 25).get_page(request.GET.get("tenant_page"))
    return render(
        request,
        "admin/platform_audit.html",
        {
            "platform_nav": "audit",
            "entries": page_obj,
            "page_obj": page_obj,
            "tenant_entries": tenant_page,
            "querystring": querystring,
            "q": q,
            "action": action,
            "actor": actor,
            "isp_q": isp_q,
            "date_from": request.GET.get("date_from", ""),
            "date_to": request.GET.get("date_to", ""),
        },
    )


# --- Notifications -------------------------------------------------------------

@platform_required
@require_GET
def notifications_page(request):
    from core import notifications as notification_budget

    from datetime import time as dt_time

    nairobi_now = notification_budget._nairobi_now()
    day_start = start_of_day(to_display(nairobi_now).date())
    isps = list(Isp.objects.order_by("name")[:200])
    # One grouped query for every ISP's log counts and one for providers,
    # instead of per-ISP queries inside the loop.
    from django.db.models import Count as _Count

    log_counts = {
        (row["isp_id"], row["status"]): int(row["n"])
        for row in NotificationLog.objects.filter(
            isp_id__in=[i.pk for i in isps], created_at__gte=day_start
        )
        .values("isp_id", "status")
        .annotate(n=_Count("id"))
    }
    providers = {
        p.isp_id: p for p in EmailProviderConfig.objects.filter(isp__in=isps)
    }
    rows = []
    for isp in isps:
        budget = notification_budget.budget_snapshot(
            isp,
            blocked_today=log_counts.get((isp.pk, "blocked"), 0),
            sent_today=log_counts.get((isp.pk, "sent"), 0),
        )
        provider = providers.get(isp.pk)
        rows.append(
            {
                "isp": isp,
                "used": budget["isp_used"],
                "limit": budget["isp_limit"],
                "remaining": budget["isp_remaining"],
                "blocked_today": budget["blocked_today"],
                "provider": provider,
                "provider_status": provider.status_label if provider else "Not set up",
            }
        )
    blocked = NotificationLog.objects.filter(status="blocked", created_at__gte=day_start)
    scope_counts = {
        (row["scope"] or "unknown"): int(row["n"])
        for row in blocked.values("scope").annotate(n=_Count("id"))
    }
    any_budget = notification_budget.budget_snapshot(None)
    return render(
        request,
        "admin/platform_notifications.html",
        {
            "platform_nav": "notifications",
            "rows": rows,
            "global_used": any_budget["global_used"],
            "global_limit": any_budget["global_limit"],
            "global_remaining": any_budget["global_remaining"],
            "blocked_total": sum(scope_counts.values()),
            "scope_counts": sorted(scope_counts.items(), key=lambda item: -item[1]),
            "recent_blocked": blocked.select_related("isp").order_by("-created_at")[:25],
        },
    )
