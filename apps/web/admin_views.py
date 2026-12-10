"""Operator panel, one tenant per login.

The ISP comes from the signed-in user's membership, never from a URL or a
setting. Every query below filters on it: there is no view in this module that
can read another ISP's payments, routers or customers.
"""
from __future__ import annotations

import json
import logging
import re
from datetime import datetime, time, timedelta
from decimal import Decimal, InvalidOperation
from functools import wraps

from django.conf import settings
from django.contrib import messages
from django.core.cache import cache
from django.core.paginator import Paginator
from django.contrib.auth.decorators import login_required
from django.core.exceptions import PermissionDenied, ValidationError
from django.db.models import Count, Q, Sum
from django.http import Http404, JsonResponse
from django.shortcuts import get_object_or_404, redirect, render
from django.urls import reverse
from django.utils import timezone
from django.utils.http import url_has_allowed_host_and_scheme
from django.views.decorators.http import require_GET, require_POST

from apps.network import mikrotik
from apps.network.models import AccessGrant, Customer, Package, RouterMetric, SessionEvent
from apps.network.provisioning import revoke_grant
from apps.tenants.models import Router
from core.times import format_display, iso_display, start_of_day, to_display, today_local

log = logging.getLogger(__name__)


def _paginate(request, queryset, per_page=50):
    paginator = Paginator(queryset, per_page)
    page_obj = paginator.get_page(request.GET.get("page"))
    params = request.GET.copy()
    params.pop("page", None)

    def page_url(number):
        query = params.copy()
        query["page"] = number
        return f"?{query.urlencode()}"

    return page_obj, {
        "page": page_obj.number,
        "pages": paginator.num_pages,
        "total": paginator.count,
        "previous_url": page_url(page_obj.previous_page_number()) if page_obj.has_previous() else "",
        "next_url": page_url(page_obj.next_page_number()) if page_obj.has_next() else "",
    }


#: Higher roles include the permissions of the roles below them.
ROLE_RANK = {"readonly": 0, "reseller": 1, "staff": 2, "technician": 2, "owner": 3}


def current_membership(request):
    """The signed-in operator's membership. It is the only source of tenant."""
    membership = getattr(request, "membership", None)
    if membership is None:
        membership = getattr(request.user, "membership", None)
    if membership is None:
        raise Http404("This account is not attached to a network. Ask the platform owner to invite it.")
    return membership


def current_isp(request):
    """The signed-in operator's ISP. Membership is the only source of truth."""
    return current_membership(request).isp


def panel_required(view):
    """Tenant-panel guard: membership first, then service state.

    A superuser without a membership is the platform owner, not an ISP
    operator. Send them to Django admin instead of showing the tenant 404.
    """

    @wraps(view)
    @login_required
    def wrapper(request, *args, **kwargs):
        membership = getattr(request.user, "membership", None)
        support_view = getattr(request, "support_view", None)
        if membership is None and support_view:
            # Read-only platform support view: behave as a read-only member, but
            # never grant owner/staff mutations. The middleware already blocks
            # every non-GET request under /admin/.
            from types import SimpleNamespace

            membership = SimpleNamespace(
                isp=support_view["tenant"],
                role="readonly",
                user=request.user,
                get_role_display=lambda: "Support view (read-only)",
            )
        request.membership = membership
        if membership is None:
            from apps.web.platform_views import platform_role

            if platform_role(request.user):
                return redirect("/platform/")
            raise Http404("This account is not attached to a network. Ask the platform owner to invite it.")
        if membership.isp.service_suspended:
            from apps.web.plan_views import purchasable_plans

            return render(
                request,
                "admin/trial_ended.html",
                {"isp": membership.isp, "plans": purchasable_plans()},
                status=403,
            )
        return view(request, *args, **kwargs)

    return wrapper


def role_required(minimum: str):
    """Require at least ``minimum`` within the current ISP."""

    def decorator(view):
        @wraps(view)
        @panel_required
        def wrapper(request, *args, **kwargs):
            if ROLE_RANK.get(request.membership.role, -1) < ROLE_RANK[minimum]:
                raise PermissionDenied("Your role cannot make this change.")
            return view(request, *args, **kwargs)

        return wrapper

    return decorator


staff_required = role_required("staff")
owner_required = role_required("owner")


def router_manager_required(view):
    """Allow only owner and technician roles to manage routers."""

    @wraps(view)
    @panel_required
    def wrapper(request, *args, **kwargs):
        if request.membership.role not in {"owner", "technician"}:
            raise PermissionDenied("Only owners and technicians can manage routers.")
        return view(request, *args, **kwargs)

    return wrapper


def visible_routers(request):
    """Return routers visible to the current operator (resellers see only their own)."""
    isp = current_isp(request)
    qs = isp.routers.all()
    if request.membership.role == "reseller":
        qs = qs.filter(reseller=request.user)
    return qs


def platform_only(request):
    """Guard for pages that manage tenants themselves (not ISP data)."""
    if not request.user.is_superuser or getattr(request.user, "membership", None) is not None:
        raise Http404()


def log_staff_action(isp, user, detail: str, *, grant=None, router=None) -> None:
    """Record an operator/staff mutation with the acting username."""
    actor = user.get_username() if user and getattr(user, "is_authenticated", False) else "system"
    SessionEvent.objects.create(
        isp=isp,
        grant=grant,
        router=router,
        event="staff_action",
        level="info",
        detail=f"{actor}: {detail}"[:400],
    )


def _pct(numerator, denominator) -> int:
    if not denominator:
        return 0
    return int(round(numerator * 100 / denominator))


def _daily_totals(isp, *, days: int, fmt: str) -> list[dict]:
    """Settled revenue for exactly ``days`` local calendar days, ending today.

    Bucketed in Python rather than with TruncDate: MongoDB does not support
    date truncation with a timezone, and the row counts here (a few thousand at
    most) are cheaper to group in the app than to pre-aggregate. Days without a
    sale stay in the list with zero so the chart keeps its shape.
    """
    first_day = today_local() - timedelta(days=days - 1)
    start = start_of_day(first_day)
    totals = {first_day + timedelta(days=index): Decimal("0") for index in range(days)}
    for paid_at, amount in isp.payments.filter(status="paid", paid_at__gte=start).values_list(
        "paid_at", "amount"
    ):
        if not paid_at:
            continue
        day = to_display(paid_at).date()
        if day in totals:
            totals[day] += amount
    return [
        {"day": day.strftime(fmt), "total": float(total)}
        for day, total in sorted(totals.items())
    ]


@panel_required
def overview(request):
    isp = current_isp(request)
    now = timezone.now()
    day_ago = now - timedelta(hours=24)
    week_ago = now - timedelta(days=7)

    paid_today = isp.payments.filter(status="paid", paid_at__gte=day_ago)
    revenue_today = paid_today.aggregate(total=Sum("amount"))["total"] or Decimal("0")
    revenue_week = (
        isp.payments.filter(status="paid", paid_at__gte=week_ago).aggregate(total=Sum("amount"))["total"]
        or Decimal("0")
    )

    live = AccessGrant.objects.filter(isp=isp, state="active", expires_at__gt=now)
    expiring = live.filter(expires_at__lte=now + timedelta(minutes=30)).count()

    attempts = isp.payments.filter(created_at__gte=day_ago).count()
    settled = paid_today.count()
    # Compare like for like: only settled or failed attempts are a success rate.
    # A pending checkout is not a failure yet.
    decided = isp.payments.filter(created_at__gte=day_ago, status__in=["paid", "failed"]).count()
    success_rate = _pct(settled, decided)

    routers = list(isp.routers.all())
    chart = _daily_totals(isp, days=7, fmt="%a")

    by_package = (
        paid_today.values("package__name").annotate(count=Count("id"), total=Sum("amount")).order_by("-total")[:5]
    )

    context = {
        "active_nav": "overview",
        "isp": isp,
        "revenue_today": revenue_today,
        "revenue_week": revenue_week,
        "online_count": live.count(),
        "expiring_soon": expiring,
        "success_rate": success_rate,
        "attempts": attempts,
        "decided": decided,
        "settled": settled,
        "routers": routers,
        "chart": json.dumps(chart),
        "chart_max": max([row["total"] for row in chart], default=0) or 1,
        "by_package": by_package,
        "recent_payments": isp.payments.select_related("package").order_by("-created_at")[:6],
        "events": SessionEvent.objects.filter(isp=isp).select_related("grant")[:8],
    }
    return render(request, "admin/overview.html", context)


@panel_required
def live(request):
    isp = current_isp(request)
    now = timezone.now()
    q = (request.GET.get("q") or "").strip()
    grants = (
        AccessGrant.objects.filter(isp=isp, state="active", expires_at__gt=now)
        .select_related("customer", "package", "router")
        .order_by("expires_at")
    )
    if q:
        clean_q = re.sub(r"[^A-Za-z0-9_-]", "", q)
        grants = grants.filter(
            Q(customer__mac_address__icontains=q)
            | Q(customer__phone__icontains=q)
            | Q(support_code__icontains=clean_q)
            | Q(hotspot_username__icontains=clean_q.lower())
        )
    # The router's live sessions are NOT dialled here: that blocked every
    # page load for up to the socket timeout when a router was unreachable.
    # The template fetches them async from live_sessions (cached, short
    # timeout), so this page renders from the database alone.
    page_obj, pagination = _paginate(request, grants, 100)
    router = visible_routers(request).filter(enabled=True).first()
    return render(
        request,
        "admin/live.html",
        {
            "active_nav": "live",
            "isp": isp,
            "grants": page_obj.object_list,
            "pagination": pagination,
            "router": router,
            "q": q,
        },
    )


@panel_required
@require_GET
def live_sessions(request):
    """Router's currently connected devices, fetched async by live.html.

    Positive results cache for 10s and failures for 20s per router, so a
    dead router costs one short dial per window instead of one per refresh.
    """
    routers = visible_routers(request).filter(enabled=True)
    router_id = (request.GET.get("router") or "").strip()
    if router_id:
        try:
            router = routers.get(pk=router_id)
        except (Router.DoesNotExist, ValueError, ValidationError):
            return JsonResponse(
                {"ok": False, "error": "That router is not available on this network."},
                headers={"Cache-Control": "no-store"},
            )
    else:
        router = routers.first()
    if router is None:
        return JsonResponse(
            {"ok": True, "router": None, "devices": [], "message": "No enabled router on this network yet."},
            headers={"Cache-Control": "no-store"},
        )
    cache_key = f"pingota:live-sessions:{router.pk}"
    failed_key = f"pingota:live-sessions-failed:{router.pk}"
    devices = cache.get(cache_key)
    if devices is None and cache.get(failed_key):
        return JsonResponse(
            {
                "ok": False,
                "router_name": router.name,
                "error": "The router did not answer just now. Wait a few seconds, then refresh.",
            },
            headers={"Cache-Control": "no-store"},
        )
    if devices is None:
        try:
            result = mikrotik.online_users(router, timeout=3.0)
            devices = result.data or []
        except (mikrotik.RouterError, ValueError, OSError):
            cache.set(failed_key, 1, timeout=20)
            return JsonResponse(
                {
                    "ok": False,
                    "router_name": router.name,
                    "error": "The router did not answer just now. Wait a few seconds, then refresh.",
                },
                headers={"Cache-Control": "no-store"},
            )
        cache.set(cache_key, devices, timeout=10)
    return JsonResponse(
        {
            "ok": True,
            "router_name": router.name,
            "devices": devices,
            "can_disconnect": request.membership.role != "readonly",
            "checked_at": iso_display(timezone.now()),
        },
        headers={"Cache-Control": "no-store"},
    )


@panel_required
def network(request):
    isp = current_isp(request)
    routers = visible_routers(request)
    cards = []
    for router in routers:
        metrics = list(RouterMetric.objects.filter(router=router).order_by("-recorded_at")[:24])
        cards.append({"router": router, "latest": metrics[0] if metrics else None, "spark": list(reversed(metrics))})
    can_manage = request.membership.role in {"owner", "technician"}
    return render(
        request,
        "admin/network.html",
        {"active_nav": "network", "isp": isp, "cards": cards, "can_manage": can_manage},
    )


@panel_required
def customers(request):
    isp = current_isp(request)
    query = (request.GET.get("q") or "").strip()
    qs = Customer.objects.filter(isp=isp)
    matching_payments = []

    if query:
        clean_q = re.sub(r"[^A-Za-z0-9_-]", "", query)
        payment_cust_ids = set(
            isp.payments.filter(
                Q(reference__icontains=query)
                | Q(provider_reference__icontains=query)
                | Q(raw_response__icontains=query)
            )
            .exclude(customer=None)
            .values_list("customer_id", flat=True)
        )
        voucher_cust_ids = set(
            isp.vouchers.filter(code__icontains=clean_q)
            .exclude(redeemed_by=None)
            .values_list("redeemed_by_id", flat=True)
        )
        grant_cust_ids = set(
            AccessGrant.objects.filter(isp=isp)
            .filter(
                Q(support_code__icontains=clean_q)
                | Q(hotspot_username__icontains=clean_q.lower())
            )
            .values_list("customer_id", flat=True)
        )
        all_matched_ids = payment_cust_ids | voucher_cust_ids | grant_cust_ids

        qs = qs.filter(
            Q(mac_address__icontains=query)
            | Q(phone__icontains=query)
            | Q(pk__in=all_matched_ids)
        )

        matching_payments = list(
            isp.payments.filter(
                Q(reference__icontains=query) | Q(provider_reference__icontains=query)
            )
            .select_related("package", "customer")
            .order_by("-created_at")[:10]
        )

    now = timezone.now()
    rows = []
    page_obj, pagination = _paginate(request, qs.order_by("-last_seen", "id"), 50)
    # Bulk-fetch the page's related rows (was five queries per customer).
    customer_ids = [c.pk for c in page_obj.object_list]

    def _first_by_customer(qs, key="customer_id"):
        found = {}
        for obj in qs:
            found.setdefault(getattr(obj, key), obj)
        return found

    live_grants = _first_by_customer(
        AccessGrant.objects.filter(
            customer_id__in=customer_ids, state="active", expires_at__gt=now
        )
        .select_related("package", "router")
        .order_by("-started_at")
    )
    latest_grants = _first_by_customer(
        AccessGrant.objects.filter(customer_id__in=customer_ids)
        .select_related("package", "router")
        .order_by("-started_at")
    )
    latest_payments = _first_by_customer(
        isp.payments.filter(customer_id__in=customer_ids).order_by("-created_at")
    )
    latest_vouchers = _first_by_customer(
        isp.vouchers.filter(redeemed_by_id__in=customer_ids).order_by("-redeemed_at"),
        key="redeemed_by_id",
    )
    spent_by_customer = {
        row["customer_id"]: (row["total"] or 0)
        for row in isp.payments.filter(customer_id__in=customer_ids, status="paid")
        .values("customer_id")
        .annotate(total=Sum("amount"))
    }
    for customer in page_obj.object_list:
        grant = live_grants.get(customer.pk)
        rows.append(
            {
                "customer": customer,
                "grant": grant,
                "latest_grant": grant or latest_grants.get(customer.pk),
                "latest_payment": latest_payments.get(customer.pk),
                "latest_voucher": latest_vouchers.get(customer.pk),
                "spent": spent_by_customer.get(customer.pk, 0),
            }
        )
    return render(
        request,
        "admin/customers.html",
        {
            "active_nav": "customers",
            "isp": isp,
            "rows": rows,
            "q": query,
            "matching_payments": matching_payments,
            "pagination": pagination,
        },
    )


@panel_required
def pppoe_list(request):
    isp = current_isp(request)
    now = timezone.now()
    subs = Customer.objects.filter(isp=isp).exclude(pppoe_username="").order_by("pppoe_username")
    rows = []
    page_obj, pagination = _paginate(request, subs, 50)
    # Bulk-fetch the page's grants (was two queries per subscriber). Meta
    # ordering is -started_at, matching the old per-row .first() calls.
    sub_ids = [s.pk for s in page_obj.object_list]

    def _firsts(qs):
        found = {}
        for obj in qs:
            found.setdefault(obj.customer_id, obj)
        return found

    live_grants = _firsts(
        AccessGrant.objects.filter(
            customer_id__in=sub_ids, service_type="pppoe", state="active", expires_at__gt=now
        ).select_related("package", "router")
    )
    latest_grants = _firsts(
        AccessGrant.objects.filter(customer_id__in=sub_ids, service_type="pppoe")
        .select_related("package", "router")
        .order_by("-started_at")
    )
    for sub in page_obj.object_list:
        grant = live_grants.get(sub.pk)
        rows.append({"customer": sub, "grant": grant, "latest": grant or latest_grants.get(sub.pk)})
    return render(
        request,
        "admin/pppoe.html",
        {
            "active_nav": "pppoe",
            "isp": isp,
            "rows": rows,
            "pagination": pagination,
            "pppoe_packages": isp.packages.filter(service_type="pppoe", is_active=True),
            "routers": isp.routers.filter(enabled=True),
        },
    )


@staff_required
@require_POST
def pppoe_add(request):
    from apps.network.provisioning import ProvisioningDeferred, activate_grant, open_pppoe_grant

    isp = current_isp(request)
    username = (request.POST.get("username") or "").strip()[:60]
    password = (request.POST.get("password") or "").strip()[:80]
    phone = (request.POST.get("phone") or "").strip()[:24]
    package = get_object_or_404(Package, pk=request.POST.get("package_id"), isp=isp, service_type="pppoe")
    router = None
    if request.POST.get("router_id"):
        router = isp.routers.filter(pk=request.POST.get("router_id"), enabled=True).first()

    if not username or not re.match(r"^[A-Za-z0-9._-]{2,60}$", username):
        messages.error(request, "Enter a valid PPPoE username (letters, digits, ., _, -).")
        return redirect("panel:pppoe")

    grant = open_pppoe_grant(isp, username=username, package=package, router=router, phone=phone, password=password)
    try:
        activate_grant(grant, extend=True)
        messages.success(request, f"PPPoE account '{username}' activated on router.")
    except ProvisioningDeferred as exc:
        messages.warning(request, f"PPPoE account '{username}' saved and queued: {exc}")
    log_staff_action(isp, request.user, f"Provisioned PPPoE user '{username}' ({package.name})", grant=grant, router=grant.router)
    return redirect("panel:pppoe")


@panel_required
def packages(request):
    isp = current_isp(request)
    items = isp.packages.all()
    return render(request, "admin/packages.html", {"active_nav": "packages", "isp": isp, "items": items})


@staff_required
def package_form(request, package_id=None):
    isp = current_isp(request)
    package = get_object_or_404(Package, pk=package_id, isp=isp) if package_id else None

    if request.method == "POST":
        data = request.POST
        instance = package or Package(isp=isp)
        pppoe_device_limit_error = False
        try:
            instance.name = (data.get("name") or "").strip()[:80]
            svc = data.get("service_type", "hotspot")
            instance.service_type = svc if svc in {"hotspot", "pppoe"} else "hotspot"
            instance.kind = data.get("kind", "hourly")
            instance.price = Decimal(data.get("price") or "0")
            units = data.get("duration_units", "hours")
            value = int(data.get("duration_value") or "0")
            instance.duration_minutes = value * {"minutes": 1, "hours": 60, "days": 1440}[units]
            instance.download_kbps = int(data.get("download_kbps") or 0)
            instance.upload_kbps = int(data.get("upload_kbps") or 0)
            instance.device_limit = int(data.get("device_limit") or 1)
            if not 1 <= instance.device_limit <= 20:
                raise ValueError("device limit outside supported range")
            if instance.service_type == "pppoe" and instance.device_limit != 1:
                pppoe_device_limit_error = True
                raise ValueError("PPPoE device limit is not configurable")
            instance.is_active = data.get("is_active") == "on"
            if not package:
                instance.sort_order = (isp.packages.count() + 1) * 10
            cap = (data.get("data_cap_mb") or "").strip()
            instance.data_cap_mb = int(cap) if cap and int(cap) > 0 else None
            instance.fup_action = data.get("fup_action") or "throttle"
            instance.fup_download_kbps = int(data.get("fup_download_kbps") or 256)
            instance.fup_upload_kbps = max(64, instance.fup_download_kbps // 2)
            instance.fup_profile = (data.get("fup_profile") or "").strip()[:60]
            if not instance.price.is_finite():
                raise InvalidOperation
        except (InvalidOperation, ValueError, KeyError, TypeError):
            message = "Check the price, duration, speed, device limit and data allowance values and try again."
            if pppoe_device_limit_error:
                message = "PPPoE accounts are limited to one login device. Set the device limit to 1."
            messages.error(request, message)
            if package:
                return redirect("panel:package_edit", package_id=package.id)
            return redirect("panel:package_add")
        if not instance.name or instance.duration_minutes <= 0:
            messages.error(request, "Give the package a name and a duration longer than zero.")
        else:
            instance.save()
            log_staff_action(
                isp,
                request.user,
                f"{'Updated' if package else 'Created'} package '{instance.name}' ({isp.currency} {instance.price}, {instance.duration_minutes}m)",
            )
            messages.success(request, "Saved" if package else "Package created")
            return redirect("panel:packages")

    # Split the stored minutes back into the form's number + unit pair.
    duration_value, duration_units = 1, "hours"
    if package:
        if package.duration_minutes % 1440 == 0:
            duration_value, duration_units = package.duration_minutes // 1440, "days"
        elif package.duration_minutes % 60 == 0:
            duration_value, duration_units = package.duration_minutes // 60, "hours"
        else:
            duration_value, duration_units = package.duration_minutes, "minutes"

    return render(
        request,
        "admin/package_form.html",
        {
            "active_nav": "packages",
            "isp": isp,
            "package": package,
            "packages_list": isp.packages.all(),
            "duration_value": duration_value,
            "duration_units": duration_units,
        },
    )


@staff_required
@require_POST
def package_reorder(request):
    from django.http import JsonResponse

    isp = current_isp(request)
    try:
        payload = json.loads(request.body or b"{}")
        order = payload.get("order") or []
    except (json.JSONDecodeError, TypeError, ValueError):
        return JsonResponse({"ok": False, "error": "invalid json"}, status=400)
    for idx, pkg_id in enumerate(order):
        Package.objects.filter(pk=pkg_id, isp=isp).update(sort_order=idx * 10)
    return JsonResponse({"ok": True})


@panel_required
def revenue(request):
    isp = current_isp(request)
    q = (request.GET.get("q") or "").strip()
    rows = _daily_totals(isp, days=30, fmt="%d %b")
    payments_qs = isp.payments.select_related("package", "customer").order_by("-created_at")
    if q:
        payments_qs = payments_qs.filter(
            Q(reference__icontains=q)
            | Q(provider_reference__icontains=q)
            | Q(mpesa_receipt__icontains=q)
            | Q(customer__mac_address__icontains=q)
            | Q(customer__phone__icontains=q)
        )
    page_obj, pagination = _paginate(request, payments_qs, 50)
    payments = page_obj.object_list
    since_30d = timezone.now() - timedelta(days=30)
    paid_30d = isp.payments.filter(status="paid", paid_at__gte=since_30d)
    own_total = paid_30d.filter(settlement_rail="isp").aggregate(total=Sum("amount"))["total"] or Decimal("0")
    platform_total = paid_30d.filter(settlement_rail="platform").aggregate(total=Sum("amount"))["total"] or Decimal("0")
    from core.plans import calculate_isp_bill

    bill = calculate_isp_bill(isp)
    return render(
        request,
        "admin/revenue.html",
        {
            "active_nav": "revenue",
            "isp": isp,
            "paystack": getattr(isp, "paystack", None),
            "mpesa": getattr(isp, "mpesa", None),
            "mpesa_till": (getattr(isp, "mpesa", None) and isp.mpesa.get_shortcode()) or "not set",
            "chart": json.dumps(rows),
            "chart_max": max([float(r["total"]) for r in rows], default=0) or 1,
            "total": sum(float(r["total"]) for r in rows),
            "own_total": own_total,
            "platform_total": platform_total,
            "bill": bill,
            "payments": payments,
            "pagination": pagination,
            "q": q,
        },
    )


@owner_required
def settings_view(request):
    isp = current_isp(request)
    if request.method == "POST":
        section = request.POST.get("section")
        if section == "brand":
            isp.name = (request.POST.get("name") or isp.name)[:120]
            isp.support_phone = (request.POST.get("support_phone") or "")[:24]
            isp.currency = (request.POST.get("currency") or isp.currency)[:8]
            isp.alert_email = (request.POST.get("alert_email") or "").strip().lower()[:254]
            isp.save(update_fields=["name", "support_phone", "currency", "alert_email"])
            log_staff_action(isp, request.user, "Updated brand settings")
            messages.success(request, "Saved")
        elif section == "paystack":
            from apps.tenants.models import PaystackConfig

            cfg, _ = PaystackConfig.objects.get_or_create(isp=isp)
            cfg.public_key = (request.POST.get("public_key") or "").strip()[:255]
            cfg.subaccount_code = (request.POST.get("subaccount_code") or "").strip()[:60]
            cfg.enabled = request.POST.get("enabled") == "on"
            if request.POST.get("secret_key"):
                cfg.set_secret(request.POST["secret_key"].strip())
            if request.POST.get("webhook_secret"):
                cfg.set_webhook_secret(request.POST["webhook_secret"].strip())
            cfg.save()
            log_staff_action(isp, request.user, f"Updated Paystack settings (enabled={cfg.enabled})")
            messages.success(request, "Paystack settings saved")
        elif section == "mpesa":
            from apps.tenants.models import MpesaConfig

            cfg, _ = MpesaConfig.objects.get_or_create(isp=isp)
            # Blank means "keep what is stored" - same rule as the secret fields,
            # so an operator can toggle M-Pesa without retyping the credentials.
            shortcode = (request.POST.get("shortcode") or "").strip()
            if shortcode:
                cfg.set_shortcode(shortcode[:12])
            consumer_key = (request.POST.get("consumer_key") or "").strip()
            if consumer_key:
                cfg.set_consumer_key(consumer_key[:255])
            cfg.enabled = request.POST.get("enabled") == "on"
            if request.POST.get("consumer_secret"):
                cfg.set_secret(request.POST["consumer_secret"].strip())
            if request.POST.get("passkey"):
                cfg.set_passkey(request.POST["passkey"].strip())
            cfg.save()
            log_staff_action(isp, request.user, f"Updated M-Pesa settings (enabled={cfg.enabled})")
            messages.success(request, "M-Pesa settings saved")
        elif section == "router":
            from apps.tenants.models import Router

            router = get_object_or_404(Router, pk=request.POST.get("router_id"), isp=isp)
            router.name = (request.POST.get("router_name") or router.name)[:80]
            router.host = (request.POST.get("host") or router.host)[:120]
            router.port = int(request.POST.get("port") or router.port)
            router.api_user = (request.POST.get("api_user") or "")[:60]
            router.hotspot_profile = (request.POST.get("hotspot_profile") or router.hotspot_profile)[:60]
            if request.POST.get("api_password"):
                router.set_password(request.POST["api_password"])
            router.save()
            log_staff_action(isp, request.user, f"Updated router '{router.name}'", router=router)
            messages.success(request, "Router saved")
        return redirect("panel:settings")

    paystack_cfg = getattr(isp, "paystack", None)
    return render(
        request,
        "admin/settings.html",
        {
            "active_nav": "settings",
            "isp": isp,
            "routers": isp.routers.all(),
            "paystack": paystack_cfg,
            "mpesa": getattr(isp, "mpesa", None),
            "webhook_secret_ready": bool(
                (paystack_cfg and paystack_cfg.webhook_secret) or settings.PAYSTACK_WEBHOOK_SECRET
            ),
            "webhook_url": f"{settings.PUBLIC_BASE_URL}/payments/webhook/paystack/{isp.slug}/",
            "mpesa_callback_url": f"{settings.PUBLIC_BASE_URL}/payments/mpesa/callback/{isp.slug}/",
            "announcement_email_optout": bool(getattr(isp, "announcement_email_optout", False)),
        },
    )


# --- actions ---------------------------------------------------------------
@staff_required
@require_POST
def extend_grant(request, grant_id):
    from apps.network.provisioning import pick_router

    isp = current_isp(request)
    grant = get_object_or_404(AccessGrant, pk=grant_id, isp=isp)
    minutes = int(request.POST.get("minutes") or 0)
    if minutes <= 0:
        messages.error(request, "Enter how many minutes to add.")
        return redirect("panel:live")
    router = grant.router or pick_router(isp)
    if not router:
        messages.error(request, "No router configured for this grant.")
        return redirect("panel:live")
    try:
        mikrotik.add_hotspot_user(
            router,
            grant.customer.mac_address,
            profile=router.hotspot_profile,
            minutes=grant.seconds_left // 60 + minutes,
            comment=f"pingota {grant.package.name}",
        )
        grant.router = router
        grant.expires_at = grant.expires_at + timedelta(minutes=minutes)
        grant.state = "active"
        grant.save(update_fields=["router", "expires_at", "state"])
        SessionEvent.objects.create(
            isp=isp,
            grant=grant,
            event="extended",
            detail=f"{request.user.get_username()}: +{minutes} minutes",
            router=router,
        )
        messages.success(request, f"Added {minutes} minutes")
    except (mikrotik.RouterError, ValueError) as exc:
        log.warning("extend grant failed for %s: %s", grant.id, exc)
        messages.error(
            request,
            "Could not add time. The router did not accept the change. Check the router connection and try again.",
        )
    return redirect("panel:live")


@staff_required
@require_POST
def revoke_grant_view(request, grant_id):
    isp = current_isp(request)
    grant = get_object_or_404(AccessGrant, pk=grant_id, isp=isp)
    revoke_grant(grant, "revoked")
    log_staff_action(isp, request.user, f"Revoked grant for {grant.customer.mac_address}", grant=grant, router=grant.router)
    messages.success(request, "Access revoked")
    return redirect("panel:live")


@router_manager_required
@require_POST
def test_router(request, router_id):
    isp = current_isp(request)
    router = get_object_or_404(visible_routers(request), pk=router_id)
    try:
        result = mikrotik.health(router)
        router.last_status = "online"
        router.last_seen_at = timezone.now()
        router.save(update_fields=["last_status", "last_seen_at"])
        messages.success(request, f"Connected to {result.message}")
    except (mikrotik.RouterError, ValueError) as exc:
        log.warning("router test failed for %s: %s", router.id, exc)
        router.last_status = str(exc)[:120]
        router.save(update_fields=["last_status"])
        messages.error(
            request,
            "The router did not answer. Check that it is powered on and connected, then try again.",
        )
    # Staff can test from Network, where Settings is not available to them.
    next_url = request.POST.get("next") or ""
    if not url_has_allowed_host_and_scheme(
        next_url,
        allowed_hosts={request.get_host()},
        require_https=request.is_secure(),
    ):
        next_url = reverse("panel:network")
    return redirect(next_url)


@staff_required
@require_POST
def disconnect_device(request):
    isp = current_isp(request)
    mac = (request.POST.get("mac") or "").strip()
    router = isp.routers.filter(enabled=True).first()
    if not router:
        messages.error(request, "No router configured.")
        return redirect("panel:live")
    try:
        mikrotik.disconnect_only(router, mac)
        messages.success(request, f"Disconnected {mac}")
    except (mikrotik.RouterError, ValueError) as exc:
        log.warning("disconnect failed for %s: %s", mac, exc)
        messages.error(
            request,
            "The router did not accept the disconnect. Check the router connection and try again.",
        )
    return redirect("panel:live")


def csrf_failure(request, reason=""):
    return render(request, "portal/error.html", {"message": "Your session expired. Reload the page and try again."}, status=403)


@router_manager_required
@require_POST
def router_action(request, router_id):
    from apps.network.router_actions import dispatch_router_action, write_audit_log
    from core.security import enforce_request_limit

    blocked = enforce_request_limit(request, "router_action", limit=20, window=60, json=True)
    if blocked:
        return blocked

    isp = current_isp(request)
    wants_json = (
        request.headers.get("X-Requested-With") == "XMLHttpRequest"
        or "application/json" in request.headers.get("Accept", "")
    )
    try:
        router = get_object_or_404(visible_routers(request), pk=router_id)
    except Http404:
        if wants_json:
            return JsonResponse(
                {"ok": False, "error": "This router could not be found. Reload the page and try again."},
                status=404,
            )
        raise
    action_name = (request.POST.get("action") or "").strip()
    allowed = {
        "enable_hotspot",
        "disable_hotspot",
        "kick_all",
        "reboot",
        "suspend",
        "unsuspend",
        "refetch_login",
        "firmware_update",
    }
    if action_name not in allowed:
        return JsonResponse({"ok": False, "error": "Invalid router action."}, status=400)

    payload = {}
    if action_name == "suspend":
        payload["notice"] = (request.POST.get("maintenance_notice") or "").strip()[:240]

    action_obj = dispatch_router_action(isp, router, request.user, action_name, payload)
    write_audit_log(
        isp,
        request.user,
        f"router.{action_name}",
        router=router,
        target=router.name,
        detail=payload.get("notice", ""),
        request=request,
    )
    log_staff_action(isp, request.user, f"{action_name} on {router.name}", router=router)

    if wants_json:
        return JsonResponse(
            {
                "ok": True,
                "action_id": str(action_obj.id),
                "status": action_obj.status,
                "state_url": reverse("panel:router_action_state", args=[router.id, action_obj.id]),
            }
        )
    messages.info(request, f"Action '{action_obj.get_action_display()}' queued for {router.name}.")
    return redirect("panel:router_detail", router_id=router.id)


@router_manager_required
@require_GET
def router_action_state(request, router_id, action_id):
    from apps.tenants.models import RouterAction

    isp = current_isp(request)
    try:
        router = get_object_or_404(visible_routers(request), pk=router_id)
        action_obj = get_object_or_404(RouterAction, pk=action_id, router=router, isp=isp)
    except Http404:
        return JsonResponse({"ok": False, "error": "Action not found."}, status=404)
    return JsonResponse(
        {
            "ok": True,
            "id": str(action_obj.id),
            "action": action_obj.action,
            "status": action_obj.status,
            "attempts": action_obj.attempts,
            "result_message": action_obj.result_message,
        },
        headers={"Cache-Control": "no-store"},
    )


@router_manager_required
@require_POST
def router_config_push(request, router_id):
    from apps.network.router_actions import dispatch_router_action, write_audit_log
    from core.security import enforce_request_limit

    blocked = enforce_request_limit(request, "router_config_push", limit=15, window=60, json=False)
    if blocked:
        return blocked

    isp = current_isp(request)
    router = get_object_or_404(visible_routers(request), pk=router_id)
    template_key = (request.POST.get("template_key") or "").strip()
    params = {
        "idle_timeout": (request.POST.get("idle_timeout") or "").strip(),
        "keepalive_timeout": (request.POST.get("keepalive_timeout") or "").strip(),
        "shared_users": (request.POST.get("shared_users") or "").strip(),
        "servers": (request.POST.get("servers") or "").strip(),
        "dst_host": (request.POST.get("dst_host") or "").strip(),
    }
    try:
        clean_params = mikrotik._validate_template_params(template_key, params)
    except ValueError as exc:
        messages.error(request, str(exc))
        return redirect("panel:router_detail", router_id=router.id)

    action_obj = dispatch_router_action(
        isp,
        router,
        request.user,
        "config_push",
        {"template_key": template_key, "params": clean_params},
    )
    write_audit_log(
        isp,
        request.user,
        "router.config_push",
        router=router,
        target=template_key,
        detail=str(clean_params),
        request=request,
    )
    log_staff_action(isp, request.user, f"config push {template_key} on {router.name}", router=router)
    messages.info(request, f"Config template '{template_key}' queued (backup will be exported first).")
    return redirect(f"{reverse('panel:router_detail', args=[router.id])}?action={action_obj.id}")


@router_manager_required
@require_POST
def router_config_rollback(request, router_id, backup_id):
    from apps.network.router_actions import dispatch_router_action, write_audit_log
    from apps.tenants.models import RouterConfigBackup
    from core.security import enforce_request_limit

    blocked = enforce_request_limit(request, "router_config_rollback", limit=15, window=60, json=False)
    if blocked:
        return blocked

    isp = current_isp(request)
    router = get_object_or_404(visible_routers(request), pk=router_id)
    backup = get_object_or_404(RouterConfigBackup, pk=backup_id, router=router, isp=isp)
    action_obj = dispatch_router_action(
        isp,
        router,
        request.user,
        "config_rollback",
        {"backup_id": str(backup.id)},
    )
    write_audit_log(
        isp,
        request.user,
        "router.config_rollback",
        router=router,
        target=backup.template_key,
        detail=f"backup={backup.id}",
        request=request,
    )
    log_staff_action(isp, request.user, f"rollback {backup.template_key} on {router.name}", router=router)
    messages.info(request, f"Rollback for '{backup.template_key}' queued.")
    return redirect(f"{reverse('panel:router_detail', args=[router.id])}?action={action_obj.id}")


@router_manager_required
@require_POST
def router_location(request, router_id):
    from decimal import Decimal, InvalidOperation
    from django.core.exceptions import ValidationError as DjangoValidationError
    from apps.network.router_actions import write_audit_log
    from core.security import enforce_request_limit

    blocked = enforce_request_limit(request, "router_location", limit=30, window=60, json=False)
    if blocked:
        return blocked

    isp = current_isp(request)
    router = get_object_or_404(visible_routers(request), pk=router_id)
    site_name = (request.POST.get("site_name") or "").strip()[:120]
    lat_raw = (request.POST.get("latitude") or "").strip()
    lon_raw = (request.POST.get("longitude") or "").strip()

    try:
        lat = Decimal(lat_raw) if lat_raw else None
        lon = Decimal(lon_raw) if lon_raw else None
    except InvalidOperation:
        messages.error(request, "Latitude and longitude must be valid decimal numbers.")
        return redirect("panel:router_detail", router_id=router.id)

    if (lat is None) != (lon is None):
        messages.error(request, "Provide both latitude and longitude, or leave both blank.")
        return redirect("panel:router_detail", router_id=router.id)

    router.site_name = site_name
    router.latitude = lat
    router.longitude = lon
    try:
        # Validate only what this action writes. full_clean() would also check
        # untouched fields (credentials, tunnel keys) and block location edits
        # for a reason the operator cannot see or fix here.
        for field_name in ("site_name", "latitude", "longitude"):
            router._meta.get_field(field_name).clean(getattr(router, field_name), router)
        router.clean()
    except DjangoValidationError as exc:
        msg = "; ".join(exc.messages)
        messages.error(request, msg or "Invalid location coordinates.")
        return redirect("panel:router_detail", router_id=router.id)

    router.save(update_fields=["site_name", "latitude", "longitude"])
    write_audit_log(
        isp,
        request.user,
        "router.location_update",
        router=router,
        target=router.name,
        detail=f"site={site_name}, lat={lat}, lon={lon}",
        request=request,
    )
    messages.success(request, f"Location saved for {router.name}.")
    return redirect("panel:router_detail", router_id=router.id)


@panel_required
@require_GET
def network_map(request):
    import json

    isp = current_isp(request)
    routers = visible_routers(request)
    markers = []
    for router in routers:
        if router.latitude is None or router.longitude is None:
            continue
        state = router.health_state
        color = "green" if state == "online" else ("red" if state == "offline" else "grey")
        markers.append(
            {
                "id": str(router.id),
                "name": router.name,
                "site": router.site_name or "-",
                "lat": float(router.latitude),
                "lng": float(router.longitude),
                "status": router.health_label,
                "color": color,
                "active_users": router.active_users_count,
                "last_seen": format_display(router.last_seen_at) if router.last_seen_at else "Never",
                "detail_url": reverse("panel:router_detail", args=[router.id]),
            }
        )
    return render(
        request,
        "admin/network_map.html",
        {
            "active_nav": "network",
            "isp": isp,
            "markers_json": json.dumps(markers),
            "total_routers": routers.count(),
            "mapped_count": len(markers),
        },
    )
