"""In-process sweeper.

One background thread per container, started once from AppConfig.ready(). A lock
file keeps it single even when gunicorn runs several workers. It does three
things on a short loop:

* close grants whose time ran out (and remove them from the router)
* retry provisioning for paid grants whose router was unreachable
* sample router health once a minute

It is deliberately not Celery: a second broker, worker container and restart
policy is a lot of moving parts for three small jobs. If the loop ever stops
being enough, set SCHEDULER_ENABLED=false and run ``python manage.py tick`` from
cron — the same code path.
"""
from __future__ import annotations

import logging
import os
import threading
import time

from django.conf import settings

log = logging.getLogger(__name__)

_started = False
_lock = threading.Lock()
#: Kept open for the life of the process; closing it would release the lock.
_singleton_handle = None

#: router id -> monotonic time before which it is not worth dialling again.
#: A router that just timed out should not be retried every tick: each attempt
#: costs a full connect timeout and starves the other routers of time.
_backoff: dict[str, float] = {}
_last_webhook_prune = 0.0
BACKOFF_BASE = 30.0
BACKOFF_MAX = 900.0
_failures: dict[str, int] = {}


def _reachable(router, now: float) -> bool:
    return _backoff.get(str(router.pk), 0.0) <= now


def _note_result(router, ok: bool, now: float) -> None:
    key = str(router.pk)
    if ok:
        _failures.pop(key, None)
        _backoff.pop(key, None)
        return
    count = _failures.get(key, 0) + 1
    _failures[key] = count
    # 30s, 60s, 120s ... capped at 15 minutes.
    delay = min(BACKOFF_BASE * (2 ** (count - 1)), BACKOFF_MAX)
    _backoff[key] = now + delay


def should_start() -> bool:
    """True only in the WSGI/Gunicorn serving process.

    ``config.wsgi`` sets ``PINGOTA_WEB_PROCESS=1``. Management commands, the
    test runner and the autoreloader import the app without that flag, so the
    sweeper no longer starts while ``migrate`` or ``collectstatic`` runs.
    """
    if not settings.SCHEDULER_ENABLED:
        return False
    if os.environ.get("RUN_SCHEDULER", "true").lower() not in {"1", "true", "yes"}:
        return False
    return os.environ.get("PINGOTA_WEB_PROCESS") == "1"


def tick() -> dict:
    """Run one pass of all jobs. Also used by the ``tick`` management command."""
    from apps.network.provisioning import (
        expire_due_grants,
        restore_missing_grants,
        retry_pending_grants,
        revoke_suspended_grants,
    )

    result = {
        "expired": 0,
        "suspended": 0,
        "recovered": 0,
        "restored": 0,
        "routers": 0,
        "webhooks_pruned": 0,
        "voucher_claims_recovered": 0,
        "sms_delivered": 0,
        "ai_conversations_pruned": 0,
    }
    try:
        result["expired"] = expire_due_grants()
    except Exception:  # noqa: BLE001 - one bad row must not kill the loop
        log.exception("expiry sweep failed")
    try:
        result["suspended"] = revoke_suspended_grants()
    except Exception:  # noqa: BLE001
        log.exception("suspension sweep failed")
    try:
        result["recovered"] = retry_pending_grants()
    except Exception:  # noqa: BLE001
        log.exception("provisioning retry failed")
    try:
        result["restored"] = restore_missing_grants()
    except Exception:  # noqa: BLE001
        log.exception("grant restore failed")
    try:
        result["routers"] = _sample_routers()
    except Exception:  # noqa: BLE001
        log.exception("router health sampling failed")
    try:
        result["webhooks_pruned"] = prune_old_webhook_events()
    except Exception:  # noqa: BLE001
        log.exception("webhook event retention cleanup failed")
    try:
        from apps.network.vouchers import recover_abandoned_claims

        result["voucher_claims_recovered"] = recover_abandoned_claims()
    except Exception:  # noqa: BLE001
        log.exception("abandoned voucher claim recovery failed")
    try:
        from apps.addons.services import drain_sms_queue

        result["sms_delivered"] = drain_sms_queue(limit=20)
    except Exception:  # noqa: BLE001
        log.exception("SMS outbox drain failed")
    try:
        from apps.addons.services import reconcile_sms_deliveries

        result["sms_delivery_checked"] = reconcile_sms_deliveries(limit=20)
    except Exception:  # noqa: BLE001
        log.exception("SMS delivery reconciliation failed")
    try:
        from apps.helpdesk.announcement_services import drain_deliveries

        drain_deliveries(limit=20)
    except Exception:  # noqa: BLE001
        log.exception("announcement delivery drain failed")
    try:
        from apps.assistant.services import purge_expired

        result["ai_conversations_pruned"] = purge_expired(limit=200)
    except Exception:  # noqa: BLE001
        log.exception("assistant retention cleanup failed")
    return result


def prune_old_webhook_events(*, retention_days: int = 90, batch_size: int = 5000) -> int:
    """Delete a bounded batch of provider payloads older than the support window."""
    global _last_webhook_prune
    now_mono = time.monotonic()
    if now_mono - _last_webhook_prune < 24 * 60 * 60:
        return 0
    from datetime import timedelta

    from django.utils import timezone
    from apps.billing.models import WebhookEvent

    cutoff = timezone.now() - timedelta(days=retention_days)
    ids = list(
        WebhookEvent.objects.filter(received_at__lt=cutoff)
        .order_by("received_at")
        .values_list("pk", flat=True)[:batch_size]
    )
    if ids:
        WebhookEvent.objects.filter(pk__in=ids).delete()
        log.info("pruned %s webhook event(s) older than %s days", len(ids), retention_days)
    _last_webhook_prune = now_mono - (24 * 60 * 60 - 60) if len(ids) == batch_size else now_mono
    return len(ids)


def _claim_singleton() -> bool:
    """One loop per container, not one per gunicorn worker.

    ``threading.Lock`` only serialises threads, and gunicorn workers are
    processes: with two workers every router was sampled twice and every alert
    was sent twice. The lock file sits on the data volume, so a second
    container sharing that volume is covered as well.
    """
    global _singleton_handle
    try:
        import fcntl
    except ImportError:  # Windows developer machine
        return True
    path = settings.DATA_DIR / "scheduler.lock"
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        handle = open(path, "a+")
        fcntl.flock(handle, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except OSError:
        return False
    _singleton_handle = handle
    return True


def start() -> None:
    """Start the loop only inside the web process."""
    global _started
    if not should_start():
        return

    with _lock:
        if _started:
            return
        _started = True

    if not _claim_singleton():
        log.info("scheduler already running in another worker of this container")
        return

    def loop():
        last_health = 0.0
        last_event_prune = 0.0
        log.info("scheduler started (expiry %ss, health %ss)", settings.EXPIRY_TICK_SECONDS, settings.SYNC_TICK_SECONDS)
        while True:
            now = time.monotonic()
            try:
                from apps.network.provisioning import (
                    expire_due_grants,
                    restore_missing_grants,
                    retry_pending_grants,
                    revoke_suspended_grants,
                )

                expire_due_grants()
                revoke_suspended_grants()
                retry_pending_grants(limit=5)
                _enforce_fup()
                from apps.network.vouchers import recover_abandoned_claims

                recover_abandoned_claims(limit=50)
                try:
                    from apps.addons.services import drain_sms_queue

                    drain_sms_queue(limit=20)
                except Exception:  # noqa: BLE001
                    log.exception("SMS outbox drain failed")
                try:
                    from apps.addons.services import reconcile_sms_deliveries

                    reconcile_sms_deliveries(limit=20)
                except Exception:  # noqa: BLE001
                    log.exception("SMS delivery reconciliation failed")
                try:
                    from apps.helpdesk.announcement_services import drain_deliveries

                    drain_deliveries(limit=20)
                except Exception:  # noqa: BLE001
                    log.exception("announcement delivery drain failed")
                if now - last_event_prune >= 24 * 60 * 60:
                    last_event_prune = now
                    prune_old_webhook_events()
                if now - last_health >= settings.SYNC_TICK_SECONDS:
                    last_health = now
                    _sample_routers()
                    restore_missing_grants(limit_routers=10)
                    try:
                        from apps.billing.service import reconcile_pending_mpesa

                        reconcile_pending_mpesa(limit=10)
                    except Exception:  # noqa: BLE001
                        log.exception("pending mpesa reconciliation failed")
            except Exception:  # noqa: BLE001
                log.exception("scheduler tick failed")
            time.sleep(settings.EXPIRY_TICK_SECONDS)

    threading.Thread(target=loop, name="pingota-sweeper", daemon=True).start()


def _enforce_fup() -> None:
    """Sample usage for capped, live grants and apply the package policy."""
    from django.utils import timezone

    from apps.network.fup import enforce
    from apps.network.models import AccessGrant
    from apps.tenants.models import Router

    now = time.monotonic()
    pairs = []
    for router in Router.objects.filter(enabled=True, status="connected").select_related("isp")[:50]:
        if router.isp.service_suspended:
            continue  # paused networks get no router calls
        if not _reachable(router, now):
            continue  # still backing off after a failed dial
        grants = list(
            AccessGrant.objects.filter(
                isp=router.isp,
                router=router,
                state="active",
                expires_at__gt=timezone.now(),
                package__data_cap_mb__isnull=False,
            ).select_related("package", "customer")[:200]
        )
        if grants:
            pairs.append((router, grants))
    try:
        acted, unreachable = enforce(pairs)
        for router, _grants in pairs:
            _note_result(router, str(router.pk) not in unreachable, now)
        return acted
    except Exception:  # noqa: BLE001 - FUP must never stop expiry
        log.exception("FUP enforcement failed")


def _sample_routers() -> int:
    """Probe due routers concurrently so one slow device cannot hold the rest.

    A router that just failed stays in its backoff window and is skipped, so a
    dead device costs one connect timeout every 30s -> 15min instead of one on
    every tick. ``record_health`` owns the transition (and the alert), while
    this function only updates the scheduler's backoff bookkeeping.
    """
    from concurrent.futures import ThreadPoolExecutor, as_completed

    from django.db import close_old_connections

    from apps.network import mikrotik
    from apps.tenants.models import Router

    now = time.monotonic()
    routers = [
        router
        for router in Router.objects.filter(enabled=True).select_related("isp")[:50]
        if not router.isp.service_suspended and _reachable(router, now)
    ]
    if not routers:
        return 0

    def probe(router):
        try:
            return router, mikrotik.record_health(router)
        finally:
            close_old_connections()

    sampled = 0
    with ThreadPoolExecutor(max_workers=min(4, len(routers))) as pool:
        futures = [pool.submit(probe, router) for router in routers]
        for future in as_completed(futures):
            try:
                router, ok = future.result()
            except Exception:  # noqa: BLE001 - one broken probe must not stop others
                log.exception("router health probe crashed")
                continue
            _note_result(router, ok, now)
            sampled += 1
    return sampled
