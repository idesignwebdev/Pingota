"""Turning a settled payment into working internet access.

Order of operations, and why:

1. Record the grant as ``active`` **only after** the router accepted it. If the
   router is down the payment stays paid and the grant stays pending, so the
   sweeper retries instead of the customer losing money silently.
2. Router calls happen outside the request that took the payment. A webhook
   returns in milliseconds; provisioning is idempotent because the hotspot
   username is derived from the MAC.
"""
from __future__ import annotations

import logging
from datetime import timedelta

from django.utils import timezone

from apps.network import mikrotik
from apps.network.models import AccessGrant, Customer, SessionEvent

log = logging.getLogger(__name__)


class ProvisioningDeferred(RuntimeError):
    """Router did not accept the grant; leave it queued for the sweeper."""


def _log(isp, event, detail="", level="info", grant=None, router=None):
    SessionEvent.objects.create(isp=isp, grant=grant, router=router, event=event, level=level, detail=detail[:400])


def pick_router(isp):
    routers = [r for r in isp.routers.filter(enabled=True) if r.get_password()]
    return routers[0] if routers else None


def activate_grant(grant: AccessGrant, *, extend: bool = False) -> AccessGrant:
    """Enable the device on its router and persist the resulting state.

    ``extend`` appends the package duration to an existing live grant instead
    of restarting the clock — used when a customer buys a second pass.
    """
    if grant.isp.service_suspended:
        # A callback can arrive after the trial or plan ends. Keep the payment
        # record, but do not put the guest online for a paused network.
        grant.revoked_reason = "network paused"
        grant.save(update_fields=["revoked_reason"])
        _log(
            grant.isp,
            "payment_error",
            "Network paused; access was held",
            "warn",
            grant,
        )
        raise ProvisioningDeferred("Network paused")

    router = grant.router or pick_router(grant.isp)
    if router is None:
        # Deliberately stays "active": the sweeper retries it. The customer has
        # paid, so the grant must not be closed because of our misconfiguration.
        grant.revoked_reason = "waiting for router"
        grant.save(update_fields=["revoked_reason"])
        _log(grant.isp, "router_error", "No usable router configured; access queued", "error", grant)
        raise ProvisioningDeferred("No router configured")

    grant.router = router
    now = timezone.now()
    is_extension = bool(
        extend
        and (grant.hotspot_username or grant.pppoe_username)
        and grant.state == "active"
        and grant.expires_at
        and grant.expires_at > now
    )
    if is_extension:
        start = grant.expires_at
        expires_at = start + timedelta(minutes=grant.package.duration_minutes)
        router_minutes = max(1, int((expires_at - now).total_seconds() // 60))
    else:
        start = now
        expires_at = now + timedelta(minutes=grant.package.duration_minutes)
        router_minutes = grant.package.duration_minutes

    is_pppoe = (grant.service_type == "pppoe") or (grant.package.service_type == "pppoe")
    if is_pppoe:
        pppoe_user = grant.pppoe_username or grant.customer.pppoe_username
        pppoe_pass = grant.customer.get_pppoe_password()
        if not pppoe_user or not pppoe_pass:
            raise ProvisioningDeferred("PPPoE credentials missing")
        try:
            mikrotik.add_pppoe_secret(
                router,
                pppoe_user,
                pppoe_pass,
                profile=grant.package.fup_profile or "default",
                comment=f"pingota {grant.package.name}",
            )
        except (mikrotik.RouterError, ValueError) as exc:
            grant.revoked_reason = "waiting for router"
            grant.save(update_fields=["router", "revoked_reason"])
            _log(grant.isp, "router_error", f"{router.name}: {exc}", "error", grant, router)
            raise ProvisioningDeferred(str(exc)) from exc

        grant.state = "active"
        grant.service_type = "pppoe"
        grant.pppoe_username = pppoe_user
        grant.started_at = start if is_extension else now
        grant.expires_at = expires_at
        grant.revoked_reason = ""
        grant.save(
            update_fields=["state", "service_type", "pppoe_username", "started_at", "expires_at", "router", "revoked_reason"]
        )
        router.last_seen_at = timezone.now()
        router.last_status = "online"
        router.save(update_fields=["last_seen_at", "last_status"])
        _log(grant.isp, "connected", f"PPPoE {pppoe_user} · {grant.package.name}", grant=grant, router=router)
        return grant

    try:
        mikrotik.add_hotspot_user(
            router,
            grant.customer.mac_address,
            profile=router.hotspot_profile,
            minutes=router_minutes,
            comment=f"pingota {grant.package.name}",
        )
    except (mikrotik.RouterError, ValueError) as exc:
        # Stays ``active`` with the queued marker so the sweeper picks it up;
        # the customer has paid and must get access once the router returns.
        grant.revoked_reason = "waiting for router"
        grant.save(update_fields=["router", "revoked_reason"])
        _log(grant.isp, "router_error", f"{router.name}: {exc}", "error", grant, router)
        raise ProvisioningDeferred(str(exc)) from exc

    grant.state = "active"
    grant.started_at = start if is_extension else now
    grant.expires_at = expires_at
    grant.revoked_reason = ""
    grant.hotspot_username = mikrotik.hotspot_user_name(grant.customer.mac_address)
    grant.save(
        update_fields=["state", "started_at", "expires_at", "router", "hotspot_username", "revoked_reason"]
    )
    router.last_seen_at = timezone.now()
    router.last_status = "online"
    router.save(update_fields=["last_seen_at", "last_status"])
    _log(grant.isp, "connected", f"{grant.customer.mac_address} · {grant.package.name}", grant=grant, router=router)
    return grant


def open_pppoe_grant(
    isp, username: str, package, router=None, phone: str = "", password: str = ""
) -> AccessGrant:
    """Create or extend the grant row for a PPPoE subscriber."""
    import secrets

    username = username.strip()
    customer = Customer.objects.filter(isp=isp, pppoe_username=username).first()
    if customer is None:
        customer = Customer.objects.create(isp=isp, pppoe_username=username, phone=phone)
        customer.set_pppoe_password(password or secrets.token_urlsafe(8))
        customer.save()
    else:
        changed = []
        if phone and customer.phone != phone:
            customer.phone = phone
            changed.append("phone")
        if password:
            customer.set_pppoe_password(password)
            changed.append("pppoe_password")
        elif not customer.pppoe_password:
            customer.set_pppoe_password(secrets.token_urlsafe(8))
            changed.append("pppoe_password")
        if changed:
            customer.save(update_fields=changed)

    now = timezone.now()
    existing = (
        AccessGrant.objects.filter(
            isp=isp, customer=customer, service_type="pppoe", state="active", expires_at__gt=now
        )
        .order_by("-expires_at")
        .first()
    )
    if existing:
        existing.package = package
        existing.save(update_fields=["package"])
        return existing

    return AccessGrant.objects.create(
        isp=isp,
        customer=customer,
        package=package,
        router=router or pick_router(isp),
        service_type="pppoe",
        pppoe_username=username,
        state="active",
        started_at=now,
        expires_at=now + timedelta(minutes=package.duration_minutes),
    )


def open_grant(isp, mac: str, package, router=None, phone: str = "") -> AccessGrant:
    """Create the grant row for a paid package. Caller activates it."""
    mac = mikrotik.normalise_mac(mac)
    customer, _ = Customer.objects.get_or_create(isp=isp, mac_address=mac, defaults={"phone": phone})
    if phone and customer.phone != phone:
        customer.phone = phone
        customer.save(update_fields=["phone"])

    now = timezone.now()
    existing = (
        AccessGrant.objects.filter(isp=isp, customer=customer, state="active", expires_at__gt=now)
        .order_by("-expires_at")
        .first()
    )
    if existing:
        # Customer topped up or renewed while still online: extend the existing grant.
        # activate_grant will extend expires_at and update the router uptime limit.
        existing.package = package
        existing.save(update_fields=["package"])
        return existing

    return AccessGrant.objects.create(
        isp=isp,
        customer=customer,
        package=package,
        router=router or pick_router(isp),
        state="active",
        started_at=now,
        # Provisional clock, reset by activate_grant on success. It must not be
        # ``now``: the sweeper would expire a queued grant before it ever got
        # its retry, so a guest whose router was briefly down lost the pass.
        expires_at=now + timedelta(minutes=package.duration_minutes),
    )


def revoke_grant(grant: AccessGrant, reason: str, *, keep_row: bool = True) -> None:
    """Remove access on the router, then mark the grant revoked/expired."""
    if grant.router:
        try:
            if grant.service_type == "pppoe":
                pppoe_user = grant.pppoe_username or grant.customer.pppoe_username
                if pppoe_user:
                    mikrotik.remove_pppoe_secret(grant.router, pppoe_user)
            else:
                mikrotik.remove_access(grant.router, grant.customer.mac_address)
        except (mikrotik.RouterError, ValueError) as exc:
            _log(grant.isp, "router_error", f"{grant.router.name}: {exc}", "error", grant, grant.router)
            # The router-side timer still expires on its own, so do not block
            # the database transition on an unreachable router.
    is_revocation = reason in {"revoked", "network paused"}
    event = "revoked" if is_revocation else "expired"
    grant.revoked_reason = reason[:120]
    if keep_row:
        grant.state = "revoked" if is_revocation else "expired"
        grant.save(update_fields=["state", "revoked_reason"])
    _log(grant.isp, event, reason, "info" if event == "expired" else "warn", grant, grant.router)


def revoke_suspended_grants(limit: int = 200) -> int:
    """Close live guest access for every paused network.

    The scheduler calls this even when nobody opens the panel, so a trial that
    ends at 03:00 stops serving guests without waiting for a request.
    """
    from django.db.models import Q

    from apps.tenants.models import Isp

    now = timezone.now()
    suspended_ids = list(
        Isp.objects.filter(
            Q(status="suspended")
            | Q(plan="trial", trial_ends_at__lte=now)
            | Q(plan_ends_at__lte=now)
        ).values_list("pk", flat=True)
    )
    if not suspended_ids:
        return 0

    grants = (
        AccessGrant.objects.filter(state="active", isp_id__in=suspended_ids)
        .select_related("customer", "router", "isp")[:limit]
    )
    count = 0
    for grant in grants:
        revoke_grant(grant, "network paused")
        count += 1
    return count


def expire_due_grants(now=None) -> int:
    """Sweeper body: close every grant whose clock ran out."""
    now = now or timezone.now()
    due = AccessGrant.objects.filter(state="active", expires_at__lte=now).select_related(
        "customer", "router", "isp"
    )[:200]
    count = 0
    for grant in due:
        revoke_grant(grant, "package ended")
        count += 1
    return count


def retry_pending_grants(limit: int = 20) -> int:
    """Grants paid for but never activated because the router was down."""
    queued = AccessGrant.objects.filter(
        state="active", revoked_reason="waiting for router", expires_at__gt=timezone.now()
    ).select_related("isp", "customer", "package", "router")[:limit]
    recovered = 0
    unreachable_routers = set()
    unavailable_isps = set()
    for grant in queued:
        if grant.isp_id in unavailable_isps or grant.router_id in unreachable_routers:
            continue
        try:
            activate_grant(grant)
            recovered += 1
        except ProvisioningDeferred:
            if grant.revoked_reason == "waiting for router":
                if grant.router_id:
                    # One failed router should not hold up paid guests on a
                    # different router in the same ISP.
                    unreachable_routers.add(grant.router_id)
                else:
                    unavailable_isps.add(grant.isp_id)
            elif grant.revoked_reason == "network paused":
                unavailable_isps.add(grant.isp_id)
    return recovered


def restore_missing_grants(limit_routers: int = 20) -> int:
    """Restore live DB grants missing from a router (e.g. after reboot or power cut)."""
    from apps.tenants.models import Router

    now = timezone.now()
    restored = 0
    for router in Router.objects.filter(enabled=True, status="connected").select_related("isp")[:limit_routers]:
        if router.isp.service_suspended:
            continue
        live_grants = list(
            AccessGrant.objects.filter(
                isp=router.isp,
                router=router,
                state="active",
                expires_at__gt=now,
            )
            .exclude(revoked_reason="waiting for router")
            .select_related("customer", "package")[:200]
        )
        if not live_grants:
            continue
        hotspot_live = [g for g in live_grants if g.service_type != "pppoe"]
        pppoe_live = [g for g in live_grants if g.service_type == "pppoe"]
        if hotspot_live:
            try:
                present = mikrotik.hotspot_usernames(router)
                for grant in hotspot_live:
                    username = grant.hotspot_username or mikrotik.hotspot_user_name(grant.customer.mac_address)
                    if username in present:
                        continue
                    minutes_left = max(1, int((grant.expires_at - now).total_seconds() // 60))
                    mikrotik.add_hotspot_user(
                        router,
                        grant.customer.mac_address,
                        profile=router.hotspot_profile,
                        minutes=minutes_left,
                        comment=f"pingota {grant.package.name}",
                    )
                    restored += 1
                    _log(
                        grant.isp,
                        "connected",
                        f"Restored {grant.customer.mac_address} after router sync ({minutes_left}m left)",
                        grant=grant,
                        router=router,
                    )
            except (mikrotik.RouterError, ValueError, OSError) as exc:
                log.warning("restore hotspot grant failed on %s: %s", router, exc)
        if pppoe_live:
            try:
                present_ppp = mikrotik.pppoe_usernames(router)
                for grant in pppoe_live:
                    username = grant.pppoe_username or grant.customer.pppoe_username
                    pwd = grant.customer.get_pppoe_password()
                    if not username or not pwd or username in present_ppp:
                        continue
                    mikrotik.add_pppoe_secret(
                        router,
                        username,
                        pwd,
                        profile=grant.package.fup_profile or "default",
                        comment=f"pingota {grant.package.name}",
                    )
                    restored += 1
                    _log(
                        grant.isp,
                        "connected",
                        f"Restored PPPoE {username} after router sync",
                        grant=grant,
                        router=router,
                    )
            except (mikrotik.RouterError, ValueError, OSError) as exc:
                log.warning("restore pppoe grant failed on %s: %s", router, exc)
    return restored
