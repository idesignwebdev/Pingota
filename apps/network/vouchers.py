"""Voucher codes for counter sales and printed sheets.

Codes avoid 0/O/1/I/L so a cashier reading one aloud cannot create a support
call. Redemption is a single conditional update on ``state='unused'``: two people
typing the same code at the same second cannot both get internet.
"""
from __future__ import annotations

import secrets
import logging

from django.utils import timezone

from apps.network.models import AccessGrant, Customer, Voucher
from apps.network.provisioning import ProvisioningDeferred, activate_grant, open_grant
from core.times import today_local

ALPHABET = "23456789ABCDEFGHJKMNPQRSTUVWXYZ"
log = logging.getLogger(__name__)


class VoucherError(ValueError):
    """Redeemable problem with a code; message is shown to the guest."""


def new_code(groups: int = 2, size: int = 4) -> str:
    parts = ["".join(secrets.choice(ALPHABET) for _ in range(size)) for _ in range(groups)]
    return "-".join(parts)


def generate(isp, package, count: int, batch: str = "", expires_on=None) -> list[Voucher]:
    """Create ``count`` unused codes with the same pass and print label."""
    count = max(1, min(int(count), 500))
    existing = set(isp.vouchers.values_list("code", flat=True))
    made: list[Voucher] = []
    for _ in range(count):
        for _attempt in range(12):
            code = new_code()
            if code not in existing:
                break
        else:
            raise VoucherError("Could not allocate unique codes; try a smaller batch")
        existing.add(code)
        made.append(
            Voucher.objects.create(
                isp=isp, package=package, code=code, batch=batch[:40], expires_on=expires_on
            )
        )
    return made


def normalise(code: str) -> str:
    cleaned = "".join(ch for ch in (code or "").upper() if ch.isalnum())
    if len(cleaned) != 8:
        raise VoucherError("Voucher codes are 8 characters, for example K7QM-3XPD.")
    return f"{cleaned[:4]}-{cleaned[4:]}"


def redeem(isp, raw_code: str, mac: str, phone: str = ""):
    """Turn a code into an active grant. Returns (voucher, grant)."""
    code = normalise(raw_code)
    voucher = Voucher.objects.filter(isp=isp, code=code).select_related("package").first()
    if not voucher:
        raise VoucherError("That code is not valid on this network. Check the letters and try again.")
    if voucher.state == "void":
        raise VoucherError("That code was cancelled. Ask the operator for a replacement.")
    if voucher.state == "redeemed":
        raise VoucherError("That code has already been used. Each voucher works once.")
    if voucher.state == "redeeming":
        raise VoucherError("That code is being activated. Wait a moment and check again.")
    if voucher.expires_on and voucher.expires_on < today_local():
        raise VoucherError("That code expired. Ask the operator for a new one.")

    # Conditional update is the lock: only one request can flip unused -> redeemed.
    now = timezone.now()
    claimed = Voucher.objects.filter(pk=voucher.pk, state="unused").update(
        state="redeeming", redeeming_at=now
    )
    if not claimed:
        raise VoucherError("That code has already been used. Each voucher works once.")

    grant = None
    created_pending_grant = False
    try:
        customer, _ = Customer.objects.get_or_create(isp=isp, mac_address=mac, defaults={"phone": phone})
        grant = open_grant(isp, mac=mac, package=voucher.package, phone=phone, claim_pending=True)
        created_pending_grant = grant.revoked_reason == "voucher claim pending"
        updated = Voucher.objects.filter(pk=voucher.pk, state="redeeming").update(
            state="redeemed",
            redeemed_at=timezone.now(),
            redeeming_at=None,
            redeemed_by=customer,
            grant=grant,
        )
        if not updated:
            raise VoucherError("This code is being redeemed. Please try again.")
        if created_pending_grant:
            grant.revoked_reason = ""
            grant.save(update_fields=["revoked_reason"])
        voucher.refresh_from_db()
    except Exception as exc:
        try:
            released = Voucher.objects.filter(pk=voucher.pk, state="redeeming").update(
                state="unused", redeeming_at=None, redeemed_at=None, redeemed_by=None, grant=None
            )
        except Exception:
            released = 0
            log.exception("could not release failed voucher reservation %s", voucher.pk)
        if released and created_pending_grant and grant:
            grant.delete()
        if isinstance(exc, VoucherError):
            raise
        log.exception("voucher redemption failed for voucher %s", voucher.pk)
        raise VoucherError("We could not finish activating that code. Wait a moment, then enter it again.") from exc

    try:
        activate_grant(grant, extend=True)
    except ProvisioningDeferred:
        # The code is spent and the grant is queued; the guest is told to wait.
        pass
    return voucher, grant


def recover_abandoned_claims(*, older_than_minutes: int = 10, limit: int = 500) -> int:
    """Release interrupted single-document voucher reservations safely."""
    from datetime import timedelta

    cutoff = timezone.now() - timedelta(minutes=older_than_minutes)
    stale = list(
        Voucher.objects.filter(state="redeeming", redeeming_at__lt=cutoff)
        .select_related("grant")[:limit]
    )
    for voucher in stale:
        if voucher.grant_id and voucher.grant and voucher.grant.revoked_reason == "voucher claim pending":
            voucher.grant.delete()
        Voucher.objects.filter(pk=voucher.pk, state="redeeming").update(
            state="unused", redeeming_at=None, redeemed_at=None, redeemed_by=None, grant=None
        )

    # A crash after saving the redeemed voucher but before releasing its
    # provisioning marker must not strand a successfully claimed pass.
    pending = AccessGrant.objects.filter(
        revoked_reason="voucher claim pending", created_at__lt=cutoff
    ).order_by("created_at")[:limit]
    for grant in pending:
        if Voucher.objects.filter(grant=grant, state="redeemed").exists():
            grant.revoked_reason = ""
            grant.save(update_fields=["revoked_reason"])
        else:
            grant.delete()
    return len(stale)
