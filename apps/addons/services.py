"""The one SMS send path: add-on gate, wallet, caps, queue, retries, refunds."""
from __future__ import annotations

import logging
import re
import threading
import uuid
from dataclasses import dataclass
from datetime import datetime, time, timedelta
from decimal import Decimal, InvalidOperation

from django.conf import settings
from django.core.cache import cache
from django.db import IntegrityError, transaction
from django.db.models import F, Q
from django.utils import timezone

from apps.addons.models import (
    Addon,
    PlatformSMSConfig,
    SMSLog,
    SMSProviderConfig,
    SMSTopup,
    TenantAddon,
    Wallet,
    WalletTransaction,
)
from apps.addons.providers import MobitechProvider, TextSMSProvider, ZetatelProvider, provider_for
from core.times import start_of_day, to_display

log = logging.getLogger(__name__)

PHONE_RE = re.compile(r"^254(7|1)\d{8}$")
GSM_BASIC = set(
    "@£$¥èéùìòÇ\nØø\rÅåΔ_ΦΓΛΩΠΨΣΘΞÆæßÉ !\"#¤%&'()*+,-./0123456789:;<=>?"
    "¡ABCDEFGHIJKLMNOPQRSTUVWXYZÄÖÑÜ§¿abcdefghijklmnopqrstuvwxyzäöñüà"
)
GSM_EXT = set("^{}\\[~]|€")


class SMSError(ValueError):
    pass


@dataclass
class SMSResult:
    ok: bool
    message: str
    log: SMSLog | None = None
    code: str = ""

    def __iter__(self):
        # Keeps older call sites that unpack ``(ok, message)`` working.
        yield self.ok
        yield self.message


def normalise_phone(phone: str) -> str:
    """Return 254XXXXXXXXX or raise a message an operator can act on."""
    cleaned = re.sub(r"[\s\-().+]", "", (phone or "").strip())
    if cleaned.startswith("00"):
        cleaned = cleaned[2:]
    if cleaned.startswith("0"):
        cleaned = "254" + cleaned[1:]
    elif cleaned.startswith("7") or cleaned.startswith("1"):
        if len(cleaned) == 9:
            cleaned = "254" + cleaned
    if not PHONE_RE.fullmatch(cleaned):
        raise SMSError("Enter a Kenyan phone number such as 0712 345 678 or 254712345678.")
    return cleaned


def message_parts(text: str) -> int:
    """Count GSM or Unicode parts, the unit the wallet is charged in."""
    body = text or ""
    if not body:
        return 0
    unicode_mode = any(char not in GSM_BASIC and char not in GSM_EXT for char in body)
    single, multipart = (70, 67) if unicode_mode else (160, 153)
    if len(body) <= single:
        return 1
    return (len(body) + multipart - 1) // multipart


def tenant_has_addon(tenant, code: str) -> bool:
    """The single entitlement gate. Unknown/disabled/expired all return False."""
    if tenant is None:
        return False
    now = timezone.now()
    return (
        TenantAddon.objects.filter(
            isp=tenant,
            addon__code=code,
            addon__active=True,
            status="active",
        )
        .filter(Q(expires_at__isnull=True) | Q(expires_at__gt=now))
        .exists()
    )


def tenant_addon(tenant, code: str = "sms"):
    return (
        TenantAddon.objects.filter(isp=tenant, addon__code=code)
        .select_related("addon")
        .first()
    )


def get_or_create_wallet(tenant) -> Wallet:
    wallet, _ = Wallet.objects.get_or_create(isp=tenant)
    return wallet


def _rate_key(tenant) -> str:
    return f"sms:rate:{tenant.pk}:{int(timezone.now().timestamp() // 60)}"


def _rate_allowed(tenant) -> tuple[bool, int]:
    if not getattr(settings, "SMS_LIMITS_ENABLED", True):
        return True, 0
    limit = int(getattr(settings, "SMS_RATE_PER_MINUTE", 30))
    key = _rate_key(tenant)
    if cache.add(key, 1, 70):
        return True, limit - 1
    try:
        count = int(cache.incr(key))
    except ValueError:
        cache.add(key, 1, 70)
        count = 1
    return count <= limit, max(0, limit - count)


def _daily_used(tenant) -> int:
    start = start_of_day()
    return (
        SMSLog.objects.filter(isp=tenant, created_at__gte=start)
        .exclude(status__in=["failed", "refunded"])
        .count()
    )


def _default_sender(tenant) -> str:
    config = SMSProviderConfig.objects.filter(isp=tenant).first()
    return (
        (config.sender_id if config else "")
        or getattr(settings, "SMS_DEFAULT_SENDER_ID", "")
        or ""
    )


def credit_wallet(
    tenant,
    amount: Decimal,
    *,
    reference: str,
    kind: str = "topup",
    reason: str = "",
    actor=None,
) -> WalletTransaction | None:
    """Credit once per reference. A replayed callback returns the first row."""
    amount = Decimal(amount)
    if amount <= 0:
        raise SMSError("The amount must be greater than zero.")
    existing = WalletTransaction.objects.filter(reference=reference).first()
    if existing:
        return existing
    wallet = get_or_create_wallet(tenant)
    with transaction.atomic():
        Wallet.objects.filter(pk=wallet.pk).update(balance=F("balance") + amount)
        wallet.refresh_from_db()
        txn = WalletTransaction.objects.create(
            isp=tenant,
            type=kind,
            amount=amount,
            balance_after=wallet.balance,
            reference=reference,
            reason=reason[:200],
            actor=actor if getattr(actor, "is_authenticated", False) else None,
        )
    if kind == "topup":
        Wallet.objects.filter(pk=wallet.pk).update(low_balance_warned_at=None)
    return txn


def debit_wallet(
    tenant,
    amount: Decimal,
    *,
    reference: str,
    kind: str = "debit",
    reason: str = "",
    actor=None,
) -> WalletTransaction:
    """Debit only if the full amount is available. The row count is the lock."""
    amount = Decimal(amount)
    if amount <= 0:
        raise SMSError("The amount must be greater than zero.")
    existing = WalletTransaction.objects.filter(reference=reference).first()
    if existing:
        return existing
    wallet = get_or_create_wallet(tenant)
    updated = Wallet.objects.filter(pk=wallet.pk, balance__gte=amount).update(
        balance=F("balance") - amount
    )
    if not updated:
        wallet.refresh_from_db()
        raise SMSError(
            f"The SMS wallet has KES {wallet.balance} but this message needs KES {amount}. Top up to send."
        )
    wallet.refresh_from_db()
    return WalletTransaction.objects.create(
        isp=tenant,
        type=kind,
        amount=amount,
        balance_after=wallet.balance,
        reference=reference,
        reason=reason[:200],
        actor=actor if getattr(actor, "is_authenticated", False) else None,
    )


def adjust_wallet(tenant, amount: Decimal, *, reason: str, actor=None) -> WalletTransaction:
    """Platform adjustment. ``amount`` may be negative; a reason is mandatory."""
    if not (reason or "").strip():
        raise SMSError("Give a reason for the adjustment.")
    amount = Decimal(amount)
    if amount == 0:
        raise SMSError("The adjustment cannot be zero.")
    reference = f"adjust:{uuid.uuid4().hex}"
    if amount > 0:
        return credit_wallet(
            tenant, amount, reference=reference, kind="adjustment", reason=reason, actor=actor
        )
    return debit_wallet(
        tenant, abs(amount), reference=reference, kind="adjustment", reason=reason, actor=actor
    )


def _low_balance_notice(tenant, wallet: Wallet) -> None:
    if not wallet.is_low:
        return
    if wallet.low_balance_warned_at and wallet.low_balance_warned_at > timezone.now() - timedelta(hours=24):
        return
    Wallet.objects.filter(pk=wallet.pk).update(low_balance_warned_at=timezone.now())
    recipients = []
    if tenant.alert_email:
        recipients.append(tenant.alert_email)
    if not recipients:
        from apps.accounts.models import Membership

        recipients = list(
            Membership.objects.filter(isp=tenant, role="owner")
            .exclude(user__email="")
            .values_list("user__email", flat=True)[:3]
        )
    for address in recipients:
        try:
            from core.mailer import send_raw

            send_raw(
                f"SMS balance low for {tenant.name}",
                (
                    f"{tenant.name} has KES {wallet.balance} left for SMS. "
                    f"The warning threshold is KES {wallet.low_balance_threshold}. "
                    "Top up in Settings > SMS."
                ),
                address,
                isp=tenant,
                classification="normal",
                force_platform=True,
            )
        except Exception as exc:  # noqa: BLE001
            log.warning("low SMS balance email failed for %s: %s", tenant.pk, exc)


def _normalise_text(text: str) -> str:
    body = (text or "").strip()
    if not body:
        raise SMSError("The SMS text is empty.")
    if len(body) > 1000:
        raise SMSError("Keep the SMS under 1000 characters.")
    return body


def send_sms(
    tenant,
    to: str,
    text: str,
    purpose: str = "general",
    *,
    actor=None,
    classification: str = "",
) -> SMSResult:
    """Queue one message. This is the only entry point callers should use."""
    if not tenant_has_addon(tenant, "sms"):
        return SMSResult(
            ok=False,
            code="addon_disabled",
            message="SMS is not enabled for this network. Enable the SMS add-on in Settings > SMS.",
        )
    try:
        phone = normalise_phone(to)
        body = _normalise_text(text)
    except SMSError as exc:
        return SMSResult(ok=False, code="bad_request", message=str(exc))

    addon = tenant_addon(tenant, "sms")
    if addon is None:
        return SMSResult(ok=False, code="addon_disabled", message="SMS is not enabled for this network.")

    if addon.mode == "own_provider":
        config = SMSProviderConfig.objects.filter(isp=tenant, enabled=True).first()
        if config is None:
            return SMSResult(
                ok=False,
                code="provider_missing",
                message="Own provider is selected but no SMS provider is configured. Add your provider keys first.",
            )

    parts = message_parts(body)
    allowed, remaining = _rate_allowed(tenant)
    if not allowed:
        return SMSResult(
            ok=False,
            code="rate_limited",
            message="This network is sending SMS too quickly. Wait a minute and try again.",
        )
    used = _daily_used(tenant)
    if addon.daily_cap and used + 1 > addon.daily_cap:
        return SMSResult(
            ok=False,
            code="daily_cap",
            message=(
                f"The daily SMS limit for this network is {addon.daily_cap}. "
                "Raise the limit with Pingota support or try again tomorrow."
            ),
        )

    # Shared notification budget (per-ISP daily, per-recipient daily).
    # Critical purposes (router alerts) skip the per-ISP cap inside reserve().
    budget_class = classification or ("critical" if purpose == "router_alert" else "normal")
    from core import notifications as _notifications

    decision = _notifications.reserve(
        channel="sms",
        recipient=phone,
        isp=tenant,
        classification=budget_class,
        via_own_provider=addon.mode == "own_provider",
        subject=f"SMS · {(purpose or 'general').replace('_', ' ')}",
    )
    if not decision.allowed:
        return SMSResult(
            ok=False,
            code="notification_budget",
            message=(
                "This message was not sent because today's notification limit has been reached. "
                "It resets after midnight (Africa/Nairobi)."
            ),
        )

    cost = Decimal("0.00")
    wallet = None
    if addon.mode == "platform":
        wallet = get_or_create_wallet(tenant)
        cost = (addon.addon.price * parts).quantize(Decimal("0.01"))
        if wallet.balance < cost:
            return SMSResult(
                ok=False,
                code="low_balance",
                message=(
                    f"The SMS wallet has KES {wallet.balance} but this message needs KES {cost}. "
                    "Top up to send."
                ),
            )

    log_row = SMSLog.objects.create(
        isp=tenant,
        to=phone,
        purpose=(purpose or "general")[:40],
        body=body,
        parts=parts,
        cost=cost,
        status="queued",
        mode=addon.mode,
        sender_id=(addon.sender_id or _default_sender(tenant))[:32],
        next_attempt_at=timezone.now(),
    )

    if addon.mode == "platform":
        try:
            debit_wallet(
                tenant,
                cost,
                reference=f"sms-debit:{log_row.pk}",
                reason=f"{purpose} to {phone}"[:200],
            )
        except SMSError as exc:
            SMSLog.objects.filter(pk=log_row.pk).update(status="failed", error=str(exc)[:1000])
            return SMSResult(ok=False, code="low_balance", message=str(exc), log=log_row)
        wallet.refresh_from_db()
        _low_balance_notice(tenant, wallet)

    _notifications.record_log(
        isp=tenant,
        channel="sms",
        classification=budget_class,
        recipient=phone,
        status="sent",
        provider=addon.mode,
        subject=f"SMS · {(purpose or 'general').replace('_', ' ')}",
    )
    dispatch_sms(log_row.pk)
    return SMSResult(ok=True, message=f"SMS queued for {phone}.", log=log_row, code="queued")


def dispatch_sms(log_id) -> None:
    """Hand the row to the configured worker; the outbox row is the source of truth."""
    if getattr(settings, "TESTING", False):
        return
    backend = getattr(settings, "SMS_QUEUE_BACKEND", "scheduler").lower()
    if backend == "celery":
        try:
            from apps.addons.tasks import deliver_sms_task

            deliver_sms_task.delay(str(log_id))
            return
        except Exception as exc:  # noqa: BLE001 - fall back to the scheduler outbox
            log.warning("celery SMS dispatch unavailable, leaving row for scheduler: %s", exc)
            return
    if getattr(settings, "SMS_INLINE_DELIVERY", True):
        threading.Thread(target=process_sms_log, args=(log_id,), daemon=True).start()


def process_sms_log(log_id) -> str:
    """Deliver one row, retry with backoff, and refund a terminal platform failure."""
    row = SMSLog.objects.filter(pk=log_id).first()
    if row is None or row.status not in {"queued", "sending"}:
        return "skipped"
    SMSLog.objects.filter(pk=row.pk).update(status="sending", attempts=F("attempts") + 1)
    row.refresh_from_db()

    addon = tenant_addon(row.isp, "sms")
    wallet = get_or_create_wallet(row.isp)
    provider = provider_for(row.isp, addon, wallet=wallet)
    result = provider.send(row.to, row.body, sender_id=row.sender_id)
    if result.ok:
        SMSLog.objects.filter(pk=row.pk).update(
            status="sent",
            provider=result.provider[:40],
            provider_message_id=result.message_id[:120],
            sent_at=timezone.now(),
            error="",
            next_attempt_at=None,
        )
        return "sent"

    attempts = row.attempts
    max_attempts = int(getattr(settings, "SMS_MAX_ATTEMPTS", 4))
    if attempts >= max_attempts or not getattr(result, "retryable", True):
        SMSLog.objects.filter(pk=row.pk).update(
            status="failed",
            error=(result.error or result.message or "Delivery failed.")[:1000],
            next_attempt_at=None,
        )
        if row.mode == "platform" and row.cost > 0:
            try:
                refund = credit_wallet(
                    row.isp,
                    row.cost,
                    reference=f"sms-refund:{row.pk}",
                    kind="refund",
                    reason=f"Refund for failed {row.purpose} SMS",
                )
                if refund:
                    SMSLog.objects.filter(pk=row.pk).update(refunded_at=timezone.now())
            except Exception as exc:  # noqa: BLE001
                log.exception("SMS refund failed for %s: %s", row.pk, exc)
        return "failed"

    delay = min(60 * (2 ** (attempts - 1)), 900)
    SMSLog.objects.filter(pk=row.pk).update(
        status="queued",
        error=(result.error or result.message or "Delivery failed.")[:1000],
        next_attempt_at=timezone.now() + timedelta(seconds=delay),
    )
    return "retry"


def drain_sms_queue(limit: int = 20) -> int:
    """Scheduler entry point for the durable outbox."""
    now = timezone.now()
    ids = list(
        SMSLog.objects.filter(status="queued")
        .filter(Q(next_attempt_at__isnull=True) | Q(next_attempt_at__lte=now))
        .order_by("created_at")
        .values_list("pk", flat=True)[:limit]
    )
    done = 0
    for log_id in ids:
        try:
            process_sms_log(log_id)
            done += 1
        except Exception:  # noqa: BLE001
            log.exception("SMS outbox row %s crashed", log_id)
    return done


def reconcile_sms_deliveries(limit: int = 20) -> int:
    """Check handset delivery for provider submissions still marked sent.

    A send response only means accepted: Zettatel's MIS report, Mobitech's
    getdlr and TextSMS's getdlr can later say failed with a cause. Platform-
    mode failures refund the wallet debit (once, by reference); own-provider
    sends carry no Pingota debit and only record the verdict.
    """
    now = timezone.now()
    rows = list(
        SMSLog.objects.filter(
            status="sent",
            provider__in=["zetatel", "mobitech", "textsms"],
            provider_message_id__gt="",
            delivery_status__in=["", "pending"],
            sent_at__isnull=False,
            sent_at__lte=now - timedelta(seconds=45),
            sent_at__gte=now - timedelta(hours=48),
        ).order_by("sent_at")[:limit]
    )
    checked = 0
    for row in rows:
        if row.mode == "platform":
            config = (
                PlatformSMSConfig.objects.filter(provider=row.provider, enabled=True)
                .order_by("-updated_at")
                .first()
            )
        else:
            config = SMSProviderConfig.objects.filter(isp=row.isp, provider=row.provider).first()
        if config is None or not config.get_api_key():
            continue
        if row.provider == "mobitech":
            state, cause = MobitechProvider(config).delivery_report(row.provider_message_id)
        elif row.provider == "textsms":
            if not config.username:
                continue
            state, cause = TextSMSProvider(config).delivery_report(row.provider_message_id)
        else:
            if not config.username:
                continue
            sent_day = to_display(row.sent_at).date()
            state, cause = ZetatelProvider(config).delivery_report(
                row.provider_message_id,
                sent_day - timedelta(days=1),
                sent_day + timedelta(days=1),
            )
        updates = {"delivery_checked_at": now}
        if state in {"delivered", "failed", "pending"}:
            updates["delivery_status"] = state
        if state == "failed":
            updates["error"] = (cause or "Delivery failed.")[:1000]
            if row.mode == "platform" and row.cost > 0 and not row.refunded_at:
                try:
                    refund = credit_wallet(
                        row.isp,
                        row.cost,
                        reference=f"sms-refund:{row.pk}",
                        kind="refund",
                        reason=f"Refund for undelivered {row.purpose} SMS",
                    )
                    if refund:
                        updates["refunded_at"] = now
                except Exception as exc:  # noqa: BLE001
                    log.exception("SMS delivery refund failed for %s: %s", row.pk, exc)
        SMSLog.objects.filter(pk=row.pk).update(**updates)
        checked += 1
    return checked


def send_test_sms(tenant, *, actor=None) -> SMSResult:
    """Validate own-provider credentials with one free, direct message."""
    addon = tenant_addon(tenant, "sms")
    if addon is None or addon.mode != "own_provider":
        return SMSResult(
            ok=False,
            code="not_own_provider",
            message="Switch this network to Own provider before testing keys.",
        )
    config = SMSProviderConfig.objects.filter(isp=tenant).first()
    if config is None:
        return SMSResult(ok=False, code="provider_missing", message="Save your provider keys first.")
    try:
        phone = normalise_phone(tenant.support_phone or tenant.phone)
    except SMSError as exc:
        return SMSResult(ok=False, code="bad_request", message=str(exc))
    text = f"{tenant.name}: this is a test SMS from Pingota. Your provider is working."
    from core import notifications as _notifications

    decision = _notifications.reserve(
        channel="sms",
        recipient=phone,
        isp=tenant,
        classification="normal",
        via_own_provider=True,
        subject="SMS test",
    )
    if not decision.allowed:
        return SMSResult(
            ok=False,
            code="notification_budget",
            message="The test was not sent because today's notification limit has been reached. It resets after midnight (Africa/Nairobi).",
        )
    provider = provider_for(tenant, addon)
    result = provider.send(phone, text, sender_id=addon.sender_id or config.sender_id)
    SMSLog.objects.create(
        isp=tenant,
        to=phone,
        purpose="test",
        body=text,
        parts=message_parts(text),
        cost=Decimal("0.00"),
        status="sent" if result.ok else "failed",
        mode="own_provider",
        sender_id=(addon.sender_id or config.sender_id)[:32],
        provider=result.provider[:40],
        provider_message_id=result.message_id[:120],
        error="" if result.ok else (result.error or result.message)[:1000],
        attempts=1,
        sent_at=timezone.now() if result.ok else None,
    )
    _notifications.record_log(
        isp=tenant,
        channel="sms",
        classification="normal",
        recipient=phone,
        status="sent" if result.ok else "failed",
        scope="" if result.ok else "provider_error",
        provider=result.provider or "own_provider",
        subject="SMS test",
    )
    if result.ok:
        return SMSResult(ok=True, message=f"Test SMS sent to {phone}.", code="sent")
    return SMSResult(
        ok=False,
        code="provider_error",
        message=f"The provider rejected the test: {result.error or result.message}",
    )


def create_topup(tenant, amount, phone: str = "", provider: str = "mpesa") -> SMSTopup:
    provider = (provider or "mpesa").strip().lower()
    if provider not in {"mpesa", "paystack"}:
        raise SMSError("Choose M-Pesa or Paystack.")
    try:
        value = Decimal(str(amount)).quantize(Decimal("0.01"))
    except (InvalidOperation, TypeError, ValueError) as exc:
        raise SMSError("Enter a whole-shilling top-up amount.") from exc
    if value < Decimal("10"):
        raise SMSError("The minimum top-up is KES 10.")
    if value > Decimal("50000"):
        raise SMSError("The maximum top-up is KES 50,000.")
    if value != value.to_integral_value():
        raise SMSError("Top-up amounts must be whole shillings.")
    # Only the Daraja prompt needs a phone; Paystack collects its own details.
    clean_phone = normalise_phone(phone) if phone and str(phone).strip() else ""
    if provider == "mpesa" and not clean_phone:
        raise SMSError("Enter a Kenyan phone number such as 0712 345 678 or 254712345678.")
    topup = SMSTopup.objects.create(
        isp=tenant,
        reference=f"SMS-{uuid.uuid4().hex[:16].upper()}",
        provider=provider,
        amount=value,
        currency=getattr(settings, "PAYMENT_DEFAULT_CURRENCY", "KES") or "KES",
        phone=clean_phone,
    )
    return topup


def settle_topup(
    topup: SMSTopup,
    *,
    receipt: str = "",
    provider_reference: str = "",
    raw: dict | None = None,
) -> SMSTopup:
    """Idempotent: the pending -> paid update happens once, then credits once."""
    from django.utils import timezone as tz

    updates = {
        "status": "paid",
        "paid_at": tz.now(),
        "raw_response": raw or {},
    }
    if topup.provider == "mpesa":
        updates["mpesa_receipt"] = receipt or None
    updates["provider_reference"] = (
        provider_reference or (receipt if topup.provider == "paystack" else "") or topup.provider_reference
    )[:120]
    updated = SMSTopup.objects.filter(pk=topup.pk, status="pending").update(**updates)
    topup.refresh_from_db()
    if not updated:
        return topup
    provider_label = topup.get_provider_display()
    try:
        credit_wallet(
            topup.isp,
            topup.amount,
            reference=f"topup:{topup.reference}",
            kind="topup",
            reason=f"SMS add-on top-up via {provider_label} {receipt or provider_reference or topup.reference}",
        )
    except IntegrityError:
        # A duplicate receipt reached us in a race; the unique wallet reference
        # keeps the credit single.
        log.warning("duplicate wallet top-up ignored for %s", topup.reference)
    return topup


def fail_topup(topup: SMSTopup, reason: str) -> SMSTopup:
    SMSTopup.objects.filter(pk=topup.pk, status="pending").update(
        status="failed", failure_reason=(reason or "")[:200]
    )
    topup.refresh_from_db()
    return topup
