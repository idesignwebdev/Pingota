"""Shared notification budget: per-ISP, per-recipient and global caps.

Called by ``core.mailer`` before every email and by
``apps.addons.services.send_sms`` before every queued SMS, so ``core.alerts``
traffic is covered through those two paths.

Counters are atomic increments on the shared cache (fixed windows, like
``core.security``) with an in-process fallback. Day windows use the
Africa/Nairobi calendar date and expire just past midnight. Every blocked
send and every successful send is logged in ``tenants.NotificationLog`` with
the recipient hash only — never the address or the body.
"""
from __future__ import annotations

import hashlib
import logging
import math
import re
import threading
import time
from dataclasses import dataclass
from datetime import datetime, time as dt_time, timedelta, timezone as dt_timezone

from django.conf import settings
from django.core.cache import cache
from django.utils import timezone

from core.times import display_tz, start_of_day, to_display

log = logging.getLogger(__name__)

CRITICAL = "critical"
NORMAL = "normal"
BULK = "bulk"
CLASSES = {CRITICAL, NORMAL, BULK}

# The display zone from settings (Africa/Nairobi by default). Kept under the
# old name: platform views and tests import ``notifications.NAIROBI``.
NAIROBI = display_tz()

_MEMORY_LOCK = threading.Lock()
_MEMORY: dict[str, tuple[int, float]] = {}
_LAST_CACHE_WARNING = 0.0


@dataclass
class Decision:
    allowed: bool
    scope: str = ""  # isp_daily / recipient_daily / global_hourly / bulk_hold
    reason: str = ""
    recipient_hash: str = ""


def _nairobi_now() -> datetime:
    """One place that reads the clock, so tests can pin the Nairobi day."""
    return to_display(timezone.now())


def limits_enabled() -> bool:
    return bool(getattr(settings, "NOTIFICATION_LIMITS_ENABLED", False))


def _setting_int(name: str, default: int) -> int:
    try:
        value = int(getattr(settings, name, default) or default)
    except (TypeError, ValueError):
        return default
    return value if value > 0 else default


def _policy_for(isp):
    if isp is None:
        return None
    try:
        from apps.tenants.models import NotificationPolicy

        return NotificationPolicy.objects.filter(isp=isp).first()
    except Exception:  # noqa: BLE001 - a missing table must not mute mail
        return None


def limits_for(isp=None, *, via_own_provider: bool = False) -> dict:
    """Effective caps for this ISP: settings defaults plus DB overrides."""
    policy = _policy_for(isp)
    isp_daily = _setting_int("NOTIFICATION_ISP_DAILY_LIMIT", 200)
    # Own-provider mail is at the ISP's cost: 0 means no per-ISP daily cap
    # unless the ISP sets one (policy or its provider config).
    try:
        own_daily = max(0, int(getattr(settings, "NOTIFICATION_OWN_PROVIDER_ISP_DAILY_LIMIT", 0) or 0))
    except (TypeError, ValueError):
        own_daily = 0
    recipient_daily = _setting_int("NOTIFICATION_RECIPIENT_DAILY_LIMIT", 20)
    if policy is not None:
        if policy.daily_limit:
            isp_daily = int(policy.daily_limit)
        if policy.own_provider_daily_limit:
            own_daily = int(policy.own_provider_daily_limit)
        if policy.recipient_daily_limit:
            recipient_daily = int(policy.recipient_daily_limit)
    if via_own_provider and isp is not None:
        # The ISP's own provider config may carry its own higher cap.
        try:
            from apps.tenants.models import EmailProviderConfig

            config = EmailProviderConfig.objects.filter(isp=isp).first()
            if config is not None and config.daily_limit:
                own_daily = int(config.daily_limit)
        except Exception:  # noqa: BLE001
            pass
    return {
        "isp_daily": own_daily if via_own_provider else isp_daily,
        "own_daily": own_daily,
        "recipient_daily": recipient_daily,
        "global_hourly": _setting_int("NOTIFICATION_GLOBAL_HOURLY_LIMIT", 150),
        "bulk_hold_percent": _setting_int("NOTIFICATION_BULK_HOLD_PERCENT", 80),
    }


# --- counter store -----------------------------------------------------------

def _warn_cache_failure(exc: Exception) -> None:
    global _LAST_CACHE_WARNING
    now = time.time()
    if now - _LAST_CACHE_WARNING < 60:
        return
    _LAST_CACHE_WARNING = now
    log.warning("notification cache unavailable, using the in-process fallback: %s", exc)


def _day_stamp(now: datetime | None = None) -> str:
    return to_display(now or _nairobi_now()).date().isoformat()


def _day_ttl(now: datetime | None = None) -> int:
    current = to_display(now or _nairobi_now())
    midnight = datetime.combine(current.date() + timedelta(days=1), dt_time.min, tzinfo=NAIROBI)
    return max(60, int((midnight - current).total_seconds()) + 60)


def _hour_bucket(now: datetime | None = None) -> int:
    current = to_display(now or _nairobi_now())
    return int(current.timestamp() // 3600)


def _incr(key: str, ttl: int) -> int:
    try:
        if cache.add(key, 1, ttl):
            return 1
        try:
            return int(cache.incr(key))
        except ValueError:
            if cache.add(key, 1, ttl):
                return 1
            return int(cache.incr(key))
    except Exception as exc:  # noqa: BLE001
        _warn_cache_failure(exc)
    now = time.time()
    with _MEMORY_LOCK:
        count, expires_at = _MEMORY.get(key, (0, now + ttl))
        if expires_at <= now:
            count, expires_at = 0, now + ttl
        count += 1
        _MEMORY[key] = (count, expires_at)
        return count


def _decr(key: str) -> None:
    try:
        cache.decr(key)
        return
    except Exception:  # noqa: BLE001 - missing/expired key: nothing to undo
        pass
    with _MEMORY_LOCK:
        entry = _MEMORY.get(key)
        if entry:
            count, expires_at = entry
            _MEMORY[key] = (max(0, count - 1), expires_at)


def _peek(key: str) -> int:
    try:
        return int(cache.get(key) or 0)
    except Exception as exc:  # noqa: BLE001
        _warn_cache_failure(exc)
    now = time.time()
    with _MEMORY_LOCK:
        entry = _MEMORY.get(key)
        if not entry or entry[1] <= now:
            return 0
        return entry[0]


def _flag_once(key: str, ttl: int) -> bool:
    """True exactly once per key: the once-only warning latch."""
    try:
        return bool(cache.add(key, 1, ttl))
    except Exception as exc:  # noqa: BLE001
        _warn_cache_failure(exc)
    now = time.time()
    with _MEMORY_LOCK:
        entry = _MEMORY.get(key)
        if entry and entry[1] > now:
            return False
        _MEMORY[key] = (1, now + ttl)
        return True


def isp_key(isp, *, via_own_provider: bool = False, day: str | None = None) -> str:
    stamp = day or _day_stamp()
    if isp is None:
        return f"notify:platform:{stamp}"
    prefix = "notify:isp-own" if via_own_provider else "notify:isp"
    return f"{prefix}:{isp.pk}:{stamp}"


def recipient_key(channel: str, recipient: str, day: str | None = None) -> str:
    stamp = day or _day_stamp()
    return f"notify:rcpt:{channel}:{recipient_hash(recipient, channel)}:{stamp}"


def global_key(hour: int | None = None) -> str:
    return f"notify:global:{hour if hour is not None else _hour_bucket()}"


# --- recipient handling ------------------------------------------------------

def _normalise_recipient(value: str, channel: str) -> str:
    clean = (value or "").strip().lower()
    if channel == "sms":
        digits = re.sub(r"\D", "", clean)
        if digits.startswith("0"):
            digits = "254" + digits[1:]
        elif len(digits) == 9 and digits[:1] in {"7", "1"}:
            digits = "254" + digits
        return digits
    return clean


def recipient_hash(value: str, channel: str = "email") -> str:
    normalised = _normalise_recipient(value, channel)
    return hashlib.sha256(normalised.encode("utf-8")).hexdigest()[:16]


# --- logging -----------------------------------------------------------------

def record_log(
    *,
    isp=None,
    channel: str,
    classification: str = NORMAL,
    recipient: str = "",
    status: str = "sent",
    scope: str = "",
    reason: str = "",
    provider: str = "",
    subject: str = "",
) -> None:
    """Write one NotificationLog row. Never raises into the send path."""
    try:
        from apps.tenants.models import NotificationLog

        NotificationLog.objects.create(
            isp=isp if isp is not None and getattr(isp, "pk", None) else None,
            channel=channel,
            classification=classification if classification in CLASSES else NORMAL,
            recipient_hash=recipient_hash(recipient, channel) if recipient else "",
            status=status,
            scope=scope[:40],
            subject=" ".join(str(subject or "").split())[:200],
            reason=reason[:200],
            provider=provider[:40],
        )
    except Exception as exc:  # noqa: BLE001
        log.warning("notification log write failed: %s", exc)


# --- operator warnings --------------------------------------------------------

def _warn_operator(isp, kind: str, used: int, limit: int) -> None:
    """Warn the ISP operator once at 80% and once when the cap is hit."""
    if isp is None or not limit:
        return
    day = _day_stamp()
    ttl = _day_ttl()
    if kind == "80":
        if not _flag_once(f"notify:warn80:{isp.pk}:{day}", ttl):
            return
        scope, subject = "budget_warning_80", f"Notification limit at 80% for {isp.name}"
        body = (
            f"{isp.name} has used {used} of {limit} notifications today "
            "(Africa/Nairobi). Normal mail and SMS stop at the limit; "
            "confirmation codes and password resets still go through. "
            "The budget resets after midnight."
        )
    else:
        if not _flag_once(f"notify:warnfull:{isp.pk}:{day}", ttl):
            return
        scope, subject = "budget_warning_exhausted", f"Notification limit reached for {isp.name}"
        body = (
            f"{isp.name} has reached today's notification limit of {limit}. "
            "Normal mail and SMS are held until the budget resets after "
            "midnight (Africa/Nairobi). Confirmation codes and password "
            "resets still go through."
        )
    record_log(
        isp=isp,
        channel="email",
        classification=CRITICAL,
        status="warning",
        scope=scope,
        reason=f"used={used} limit={limit}",
        provider="platform",
        subject=subject,
    )
    try:
        from core import mailer

        for address in mailer.alert_recipients(isp):
            mailer.send_raw(
                subject,
                body,
                address,
                isp=isp,
                classification=CRITICAL,
                force_platform=True,
                _budget_warning=True,
            )
    except Exception as exc:  # noqa: BLE001 - a failed warning must not break sends
        log.warning("budget warning email failed for %s: %s", getattr(isp, "pk", "?"), exc)


def _check_warnings(isp, used: int, limit: int, previous: int) -> None:
    if isp is None or not limit:
        return
    threshold = math.ceil(limit * 0.8)
    if previous < threshold <= used:
        _warn_operator(isp, "80", used, limit)


# --- the budget itself ---------------------------------------------------------

def reserve(
    *,
    channel: str,
    recipient: str,
    isp=None,
    classification: str = NORMAL,
    via_own_provider: bool = False,
    subject: str = "",
) -> Decision:
    """Atomically spend one unit of budget for this send, or block it.

    Order matters: the recipient cap is checked because it protects a
    stranger from being flooded by the whole platform. Critical mail skips
    the per-ISP cap entirely. Bulk mail is held at the holdback percent.
    Own-provider mail skips the platform ISP counter and the global hourly
    counter, but never the recipient cap.
    """
    classification = classification if classification in CLASSES else NORMAL
    rhash = recipient_hash(recipient, channel)
    if not limits_enabled():
        return Decision(allowed=True, recipient_hash=rhash)

    limits = limits_for(isp, via_own_provider=via_own_provider)
    now = _nairobi_now()
    day = _day_stamp(now)
    ttl = _day_ttl(now)

    isp_ckey = isp_key(isp, via_own_provider=via_own_provider, day=day)
    rcpt_ckey = recipient_key(channel, recipient, day=day)
    glob_ckey = global_key(_hour_bucket(now))
    use_global = channel == "email" and not via_own_provider
    critical = classification == CRITICAL

    def blocked(scope: str, reason: str) -> Decision:
        record_log(
            isp=isp,
            channel=channel,
            classification=classification,
            recipient=recipient,
            status="blocked",
            scope=scope,
            reason=reason,
            provider="own_provider" if via_own_provider else "platform",
            subject=subject,
        )
        log.warning(
            "notification blocked scope=%s channel=%s class=%s isp=%s recipient_hash=%s reason=%s",
            scope,
            channel,
            classification,
            getattr(isp, "slug", None) or "platform",
            rhash,
            reason,
        )
        return Decision(allowed=False, scope=scope, reason=reason, recipient_hash=rhash)

    # Bulk holdback first: it is the lowest priority whenever budget is low.
    if classification == BULK:
        hold = limits["bulk_hold_percent"]
        if isp is not None and not critical and limits["isp_daily"] > 0:
            if _peek(isp_ckey) >= math.ceil(limits["isp_daily"] * hold / 100):
                return blocked("bulk_hold", "bulk mail held: per-ISP budget at or past holdback")
        if use_global and _peek(glob_ckey) >= math.ceil(limits["global_hourly"] * hold / 100):
            return blocked("bulk_hold", "bulk mail held: global hourly budget at or past holdback")

    spent: list[str] = []

    # Per-recipient cap (all classes, own provider included).
    rcpt_count = _incr(rcpt_ckey, ttl)
    spent.append(rcpt_ckey)
    if rcpt_count > limits["recipient_daily"]:
        _decr(rcpt_ckey)
        return blocked(
            "recipient_daily",
            f"recipient daily limit {limits['recipient_daily']} reached",
        )

    isp_count = 0
    isp_previous = 0
    # Own-provider mail is at the ISP's cost: with no own daily cap set
    # (limit 0) it spends no per-ISP budget at all. A positive cap, from
    # settings or the ISP's own override, is enforced on its own counter.
    if isp is not None and not critical and limits["isp_daily"] > 0:
        isp_previous = _peek(isp_ckey)
        isp_count = _incr(isp_ckey, ttl)
        spent.append(isp_ckey)
        if isp_count > limits["isp_daily"]:
            for key in spent:
                _decr(key)
            _warn_operator(isp, "full", limits["isp_daily"], limits["isp_daily"])
            return blocked(
                "isp_daily",
                f"per-ISP daily limit {limits['isp_daily']} reached",
            )

    if use_global:
        glob_count = _incr(glob_ckey, 3600 + 60)
        spent.append(glob_ckey)
        if glob_count > limits["global_hourly"]:
            for key in spent:
                _decr(key)
            return blocked(
                "global_hourly",
                f"global hourly limit {limits['global_hourly']} reached",
            )

    if isp is not None and not critical and limits["isp_daily"] > 0:
        _check_warnings(isp, isp_count, limits["isp_daily"], isp_previous)
    return Decision(allowed=True, recipient_hash=rhash)


def budget_snapshot(isp, *, blocked_today: int | None = None, sent_today: int | None = None) -> dict:
    """Used/remaining figures for the panels. Peeks only; never spends."""
    limits = limits_for(isp)
    own_limits = limits_for(isp, via_own_provider=True)
    now = _nairobi_now()
    day = _day_stamp(now)
    used = _peek(isp_key(isp, day=day)) if isp is not None else 0
    own_used = _peek(isp_key(isp, via_own_provider=True, day=day)) if isp is not None else 0
    global_used = _peek(global_key(_hour_bucket(now)))
    # Callers rendering many ISPs pass precomputed grouped counts instead of
    # two COUNT queries per ISP (see platform notifications page).
    if blocked_today is None or sent_today is None:
        blocked_today = 0
        sent_today = 0
        if isp is not None:
            try:
                from apps.tenants.models import NotificationLog

                start = start_of_day(to_display(now).date())
                qs = NotificationLog.objects.filter(isp=isp, created_at__gte=start)
                blocked_today = qs.filter(status="blocked").count()
                sent_today = qs.filter(status="sent").count()
            except Exception:  # noqa: BLE001
                pass
    return {
        "isp_used": used,
        "isp_limit": limits["isp_daily"],
        "isp_percent": min(100, round(used * 100 / limits["isp_daily"])) if limits["isp_daily"] else 0,
        "isp_remaining": max(0, limits["isp_daily"] - used),
        "own_used": own_used,
        "own_limit": own_limits["isp_daily"],
        "own_unlimited": own_limits["isp_daily"] <= 0,
        "own_remaining": max(0, own_limits["isp_daily"] - own_used) if own_limits["isp_daily"] > 0 else -1,
        "recipient_limit": limits["recipient_daily"],
        "global_used": global_used,
        "global_limit": limits["global_hourly"],
        "global_remaining": max(0, limits["global_hourly"] - global_used),
        "blocked_today": blocked_today,
        "sent_today": sent_today,
        "day": day,
        "exhausted": isp is not None and used >= limits["isp_daily"],
        "own_exhausted": bool(
            isp is not None and own_limits["isp_daily"] > 0 and own_used >= own_limits["isp_daily"]
        ),
    }


def recipient_remaining(channel: str, recipient: str, isp=None) -> int:
    """Peek (no spend) at one recipient's remaining daily budget."""
    limits = limits_for(isp)
    used = _peek(recipient_key(channel, recipient))
    return max(0, limits["recipient_daily"] - used)
