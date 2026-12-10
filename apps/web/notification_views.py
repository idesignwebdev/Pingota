"""ISP notifications page: message budget and own email provider (owner only).

Secrets are write-only here: a saved password or API key is shown only as
"Saved" with its last four characters, never in full, and never logged.
"""
from __future__ import annotations

import hashlib
import logging
import secrets
from datetime import timedelta

from django.conf import settings
from django.contrib import messages
from django.shortcuts import get_object_or_404, redirect, render
from django.utils import timezone
from django.views.decorators.http import require_GET, require_POST

from apps.tenants.models import AuditLog, EmailProviderConfig, NotificationLog
from apps.web.admin_views import current_isp, owner_required
from core import email_providers, notifications

log = logging.getLogger(__name__)


def _config(isp):
    config, _ = EmailProviderConfig.objects.get_or_create(isp=isp)
    return config


def _audit(request, isp, action: str, detail: str = "") -> None:
    AuditLog.objects.create(
        isp=isp, actor=request.user, action=action[:80], target="email_provider", detail=detail[:300]
    )


def _last4(value: str) -> str:
    return value[-4:] if value and len(value) >= 4 else ""


@owner_required
@require_GET
def notifications_home(request):
    isp = current_isp(request)
    config = _config(isp)
    budget = notifications.budget_snapshot(isp)
    logs = NotificationLog.objects.filter(isp=isp)[:25]
    try:
        password_last4 = _last4(config.get_password())
    except Exception:  # noqa: BLE001
        password_last4 = ""
    try:
        api_key_last4 = _last4(config.get_api_key())
    except Exception:  # noqa: BLE001
        api_key_last4 = ""

    missing = []
    if not config.last_test_ok:
        missing.append("Send a test email")
    if not config.ownership_confirmed:
        missing.append("Open the confirmation link sent to the from address")

    from_bare = email_providers.bare_from_email(config.from_email)
    domain = from_bare.rsplit("@", 1)[-1] if "@" in from_bare else ""

    test_block_reason = ""
    if config.from_email:
        if notifications.recipient_remaining("email", from_bare, isp) <= 0:
            test_block_reason = "Today's limit for this address has been reached. It resets after midnight."
        elif budget["own_exhausted"]:
            test_block_reason = "Today's limit for your own email provider has been reached. It resets after midnight."

    return render(
        request,
        "admin/notifications.html",
        {
            "active_nav": "notifications",
            "isp": isp,
            "budget": budget,
            "logs": logs,
            "blocked_today": budget["blocked_today"],
            "provider": config,
            "password_saved": bool(config.password),
            "password_last4": password_last4,
            "api_key_saved": bool(config.api_key),
            "api_key_last4": api_key_last4,
            "can_enable": config.can_enable,
            "enable_missing": missing,
            "from_domain": domain,
            "test_block_reason": test_block_reason,
        },
    )


def _parse_port(raw, fallback=587):
    try:
        return int(raw)
    except (TypeError, ValueError):
        return fallback


@owner_required
@require_POST
def email_provider_save(request):
    isp = current_isp(request)
    config = _config(isp)

    provider = (request.POST.get("provider") or "smtp").strip().lower()
    if provider not in {value for value, _ in EmailProviderConfig.PROVIDERS}:
        provider = "smtp"
    host = (request.POST.get("smtp_host") or "").strip()
    port = _parse_port(request.POST.get("smtp_port"), config.smtp_port or 587)
    tls_mode = (request.POST.get("tls_mode") or "starttls").strip().lower()
    username = (request.POST.get("username") or "").strip()
    from_email = (request.POST.get("from_email") or "").strip()
    raw_password = (request.POST.get("password") or "").strip()
    raw_api_key = (request.POST.get("api_key") or "").strip()
    daily_raw = (request.POST.get("daily_limit") or "").strip()
    daily_limit = None
    if daily_raw:
        try:
            daily_limit = int(daily_raw)
            if daily_limit <= 0:
                raise ValueError
        except ValueError:
            messages.error(request, "Enter a daily limit greater than zero, or leave it blank.")
            return redirect("panel:notifications_home")

    # A credential change resets the test and ownership proofs, and switches
    # the provider off until both pass again.
    try:
        old_password = config.get_password()
    except Exception:  # noqa: BLE001
        old_password = ""
    try:
        old_api_key = config.get_api_key()
    except Exception:  # noqa: BLE001
        old_api_key = ""
    credential_changed = (
        provider != config.provider
        or host != config.smtp_host
        or port != int(config.smtp_port or 587)
        or tls_mode != config.tls_mode
        or username != config.username
        or from_email != config.from_email
        or (raw_password and raw_password != old_password)
        or (raw_api_key and raw_api_key != old_api_key)
    )

    config.provider = provider
    config.smtp_host = host[:255]
    config.smtp_port = port
    config.tls_mode = tls_mode if tls_mode in {v for v, _ in EmailProviderConfig.TLS_MODES} else "starttls"
    config.username = username[:255]
    config.from_email = from_email[:254]
    config.daily_limit = daily_limit
    config.fallback_to_platform = request.POST.get("fallback_to_platform") == "on"
    if raw_password:
        config.set_password(raw_password)
    if raw_api_key:
        config.set_api_key(raw_api_key)

    problem = email_providers.validate_config(config)
    if problem:
        messages.error(request, problem)
        return redirect("panel:notifications_home")

    if credential_changed:
        config.last_test_ok = False
        config.ownership_confirmed_at = None
        config.ownership_token_hash = ""
        config.ownership_token_expires_at = None
        config.enabled = False
        config.healthy = True
        config.last_error = ""
        config.unhealthy_alerted_at = None
    config.save()
    _audit(request, isp, "email_provider.save", detail=f"provider={provider}")
    messages.success(request, "Email provider saved.")
    return redirect("panel:notifications_home")


def _send_through_config(request, config, *, subject, body, classification="critical"):
    """One synchronous send through the ISP provider. Returns (ok, plain_error)."""
    snap = email_providers.snapshot(config)
    decision = notifications.reserve(
        channel="email",
        recipient=snap["from_email"],
        isp=config.isp,
        classification=classification,
        via_own_provider=True,
    )
    if not decision.allowed:
        return False, "This email was not sent because today's notification limit has been reached. It resets after midnight (Africa/Nairobi)."
    ok, error = email_providers.send_via_snapshot(snap, subject, body, None, [snap["from_email"]])
    notifications.record_log(
        isp=config.isp,
        channel="email",
        classification=classification,
        recipient=snap["from_email"],
        status="sent" if ok else "failed",
        scope="" if ok else "provider_error",
        reason="" if ok else error,
        provider=f"isp_{config.provider}",
    )
    if ok:
        email_providers.mark_success(str(config.pk))
    return ok, email_providers.scrub(error, config) if error else ""


@owner_required
@require_POST
def email_test(request):
    isp = current_isp(request)
    config = _config(isp)
    problem = email_providers.validate_config(config)
    if problem:
        messages.error(request, problem)
        return redirect("panel:notifications_home")
    ok, _error = _send_through_config(
        request,
        config,
        subject=f"Pingota test email for {isp.name}",
        body=f"This is a test email from Pingota for {isp.name}. Your email provider is working.",
        classification="critical",
    )
    config.refresh_from_db()
    config.last_tested_at = timezone.now()
    config.last_test_ok = ok
    if not ok:
        config.last_error = _error[:300]
        config.last_error_at = timezone.now()
    config.save(update_fields=["last_tested_at", "last_test_ok", "last_error", "last_error_at", "updated_at"])
    _audit(request, isp, "email_provider.test", detail=f"ok={ok}")
    if ok:
        messages.success(request, f"Test email sent to {email_providers.bare_from_email(config.from_email)}.")
    else:
        messages.error(request, "The test email could not be sent. Check the provider details and try again.")
    return redirect("panel:notifications_home")


@owner_required
@require_POST
def email_ownership_send(request):
    isp = current_isp(request)
    config = _config(isp)
    problem = email_providers.validate_config(config)
    if problem:
        messages.error(request, problem)
        return redirect("panel:notifications_home")
    token = secrets.token_urlsafe(32)
    confirm_url = (
        f"{settings.PUBLIC_BASE_URL}/admin/notifications/email/confirm/{token}/"
    )
    ok, _error = _send_through_config(
        request,
        config,
        subject=f"Confirm your email provider for {isp.name}",
        body=(
            f"Open this link to confirm that {email_providers.bare_from_email(config.from_email)} "
            f"may send mail for {isp.name}:\n\n{confirm_url}\n\n"
            "This link expires in 24 hours."
        ),
        classification="critical",
    )
    if not ok:
        messages.error(request, "The confirmation email could not be sent. Check the provider details and try again.")
        return redirect("panel:notifications_home")
    config.ownership_token_hash = hashlib.sha256(token.encode("utf-8")).hexdigest()
    config.ownership_token_expires_at = timezone.now() + timedelta(hours=24)
    config.save(update_fields=["ownership_token_hash", "ownership_token_expires_at", "updated_at"])
    _audit(request, isp, "email_provider.ownership_sent")
    messages.success(request, "Confirmation email sent. Open the link in that email to finish.")
    return redirect("panel:notifications_home")


@owner_required
@require_GET
def email_ownership_confirm(request, token):
    isp = current_isp(request)
    config = _config(isp)
    digest = hashlib.sha256((token or "").encode("utf-8")).hexdigest()
    valid = (
        bool(config.ownership_token_hash)
        and secrets.compare_digest(digest, config.ownership_token_hash)
        and config.ownership_token_expires_at is not None
        and config.ownership_token_expires_at > timezone.now()
    )
    if not valid:
        messages.error(request, "That confirmation link is not valid or has expired. Send a new confirmation email.")
        return redirect("panel:notifications_home")
    config.ownership_confirmed_at = timezone.now()
    config.ownership_token_hash = ""
    config.ownership_token_expires_at = None
    config.save(
        update_fields=[
            "ownership_confirmed_at",
            "ownership_token_hash",
            "ownership_token_expires_at",
            "updated_at",
        ]
    )
    _audit(request, isp, "email_provider.ownership_confirmed")
    messages.success(request, "From address confirmed.")
    return redirect("panel:notifications_home")


@owner_required
@require_POST
def email_enable(request):
    isp = current_isp(request)
    config = _config(isp)
    problem = email_providers.validate_config(config)
    if problem:
        messages.error(request, problem)
        return redirect("panel:notifications_home")
    if not config.last_test_ok:
        messages.error(request, "Send a test email first, then switch the provider on.")
        return redirect("panel:notifications_home")
    if not config.ownership_confirmed:
        messages.error(request, "Open the confirmation link sent to the from address first, then switch the provider on.")
        return redirect("panel:notifications_home")
    config.enabled = True
    config.healthy = True
    config.save(update_fields=["enabled", "healthy", "updated_at"])
    _audit(request, isp, "email_provider.enable", detail=f"provider={config.provider}")
    messages.success(request, "Your email provider is on for this network's customer mail.")
    return redirect("panel:notifications_home")


@owner_required
@require_POST
def email_disable(request):
    isp = current_isp(request)
    config = _config(isp)
    config.enabled = False
    config.save(update_fields=["enabled", "updated_at"])
    _audit(request, isp, "email_provider.disable")
    messages.success(request, "Your email provider is off. This network uses the platform provider.")
    return redirect("panel:notifications_home")
