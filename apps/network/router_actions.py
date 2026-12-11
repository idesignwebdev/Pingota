"""Background router management actions, audit logging, and safe config push."""
from __future__ import annotations

import logging
import threading

from django.db import close_old_connections
from django.utils import timezone

from apps.network import mikrotik
from apps.network.onboarding import API_POLICY
from apps.tenants.models import AuditLog, RouterAction
from core.security import get_client_ip

log = logging.getLogger(__name__)


def write_audit_log(
    isp,
    actor,
    action: str,
    *,
    router=None,
    target: str = "",
    detail: str = "",
    request=None,
) -> AuditLog:
    """Record a privileged or destructive action in AuditLog."""
    ip = get_client_ip(request) if request is not None else ""
    return AuditLog.objects.create(
        isp=isp,
        actor=actor if getattr(actor, "is_authenticated", False) else None,
        router=router,
        action=action[:80],
        target=target[:120],
        detail=detail[:1000],
        ip_address=ip[:45],
    )


def _run_action_once(action_obj: RouterAction) -> mikrotik.RouterResult:
    router = action_obj.router
    payload = action_obj.payload or {}
    act = action_obj.action

    if act == "enable_hotspot":
        return mikrotik.set_hotspot_enabled(router, True)
    if act == "disable_hotspot":
        return mikrotik.set_hotspot_enabled(router, False)
    if act == "kick_all":
        return mikrotik.kick_all_users(router)
    if act == "reboot":
        return mikrotik.reboot_router(router)
    if act == "refetch_login":
        return mikrotik.refetch_portal_login(router)
    if act == "repair_hotspot":
        return mikrotik.repair_hotspot(router)
    if act == "firmware_update":
        return mikrotik.update_routeros(router)
    if act == "suspend":
        notice = (payload.get("notice") or "").strip()[:240]
        try:
            mikrotik.set_hotspot_enabled(router, False)
        except mikrotik.RouterError:
            # Portal login blocking still applies even if router is temporarily unreachable.
            pass
        router.is_suspended = True
        router.maintenance_notice = notice
        router.save(update_fields=["is_suspended", "maintenance_notice"])
        return mikrotik.RouterResult(ok=True, message="Router suspended; portal logins blocked.")
    if act == "unsuspend":
        try:
            mikrotik.set_hotspot_enabled(router, True)
        except mikrotik.RouterError:
            pass
        router.is_suspended = False
        router.maintenance_notice = ""
        router.save(update_fields=["is_suspended", "maintenance_notice"])
        return mikrotik.RouterResult(ok=True, message="Router unsuspended; portal logins restored.")
    raise ValueError(f"Unknown router action: {act}")


def plain_action_error(exc: Exception) -> str:
    """Turn a router trap into a sentence that names the cause and the fix."""
    text = str(exc or "").strip()
    low = text.lower()
    if "cannot open file" in low or "permission denied" in low:
        lead = (
            "RouterOS could not save the file: the router's API user is not "
            "allowed to write files."
        )
    elif "not enough permissions" in low:
        lead = (
            "RouterOS refused the command: the router's API user is not allowed "
            "to run it."
        )
    else:
        return text
    return (
        f"{lead} On the router run "
        f'/user/group/set [find name="pingota"] policy="{API_POLICY}" '
        "and then run this action again."
    )


def execute_router_action(action_id) -> RouterAction:
    """Execute a RouterAction, retrying once on RouterUnreachable (timeout)."""
    action_obj = RouterAction.objects.select_related("router", "isp", "actor").get(pk=action_id)
    action_obj.status = "running"
    action_obj.save(update_fields=["status"])

    max_attempts = 2
    last_exc: Exception | None = None
    for attempt in range(1, max_attempts + 1):
        action_obj.attempts = attempt
        try:
            result = _run_action_once(action_obj)
            action_obj.status = "success" if result.ok else "failed"
            action_obj.result_message = (result.message or "")[:400]
            action_obj.finished_at = timezone.now()
            action_obj.save(update_fields=["status", "attempts", "result_message", "finished_at"])
            return action_obj
        except mikrotik.RouterUnreachable as exc:
            last_exc = exc
            log.warning(
                "Router action %s on %s timed out (attempt %s/%s): %s",
                action_obj.action,
                action_obj.router_id,
                attempt,
                max_attempts,
                exc,
            )
            continue
        except (mikrotik.RouterError, ValueError) as exc:
            last_exc = exc
            break
        except Exception as exc:  # noqa: BLE001
            last_exc = exc
            log.exception("Unexpected failure in router action %s", action_obj.pk)
            break

    action_obj.status = "failed"
    action_obj.result_message = plain_action_error(last_exc or Exception("Action failed"))[:400]
    action_obj.finished_at = timezone.now()
    action_obj.save(update_fields=["status", "attempts", "result_message", "finished_at"])
    return action_obj


def dispatch_router_action(
    isp,
    router,
    actor,
    action_name: str,
    payload: dict | None = None,
    *,
    background: bool = True,
) -> RouterAction:
    """Create a RouterAction row and run it in a background thread."""
    action_obj = RouterAction.objects.create(
        isp=isp,
        router=router,
        actor=actor if getattr(actor, "is_authenticated", False) else None,
        action=action_name,
        payload=payload or {},
        status="pending",
    )
    if not background:
        return execute_router_action(action_obj.pk)

    def _worker():
        try:
            execute_router_action(action_obj.pk)
        finally:
            close_old_connections()

    threading.Thread(target=_worker, name=f"router-action-{action_obj.pk}", daemon=True).start()
    return action_obj
