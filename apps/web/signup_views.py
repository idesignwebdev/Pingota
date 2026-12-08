"""ISP signup from the marketing site, and email confirmation.

Signup creates the tenant, its 24-hour trial and the owner login at once, then
emails a confirmation link. Opening that link is the only step left: the login
works from then on and no platform moderator ever has to approve the network.

Confirming before sign-in is deliberate. It is the only way to be sure the
address exists, so the welcome mail, outage alerts and password reset cannot
strand an operator who mistyped their domain.
"""
from __future__ import annotations

import logging

from django.conf import settings
from django.contrib import messages
from django.contrib.auth import get_user_model, login
from django.db import IntegrityError
from django.http import Http404
from django.shortcuts import redirect, render
from django.utils import timezone
from django.views.decorators.http import require_http_methods, require_POST, require_GET

from apps.accounts import verification
from apps.accounts.forms import SignupForm
from apps.accounts.models import SignupRequest
from apps.accounts.services import (
    SignupError,
    approve_signup,
    create_self_service_account,
)
from core.security import check_rate_limit, rate_limited, rate_limit

log = logging.getLogger(__name__)


def _send_confirmation(user, isp, signup_req) -> None:
    """Email the confirm link and tell the platform inbox a network joined.

    Best-effort: a mail problem must never lose a signup that already
    succeeded. The platform notice is sent by ``alerts.notify_signup``.
    """
    from core import mailer

    try:
        raw = verification.issue(user)
        mailer.confirm_operator(
            signup_req.email,
            business_name=isp.name,
            confirm_url=verification.confirm_url(user, raw),
            portal_url=f"{settings.PUBLIC_BASE_URL}/portal/{isp.slug}/",
            contact_name=signup_req.contact_name,
            hours=int(verification.TOKEN_LIFETIME.total_seconds() // 3600),
        )
    except Exception:
        log.exception("Signup confirmation mail failed for %s", isp.slug)


@rate_limit("signup", limit=10, window=3600, methods=("POST",), retry_url="/signup/")
@require_http_methods(["GET", "POST"])
def signup(request):
    if request.user.is_authenticated:
        return redirect("panel:overview")

    form = SignupForm(request.POST or None)
    if request.method == "POST":
        if form.is_valid():
            data = form.cleaned_data
            signup_req = SignupRequest.objects.create(
                business_name=data["business_name"],
                contact_name=data["contact_name"],
                email=data["email"],
                phone=data["phone"],
                county=data["county"],
                routers=data["routers"],
                note=data["note"],
            )
            try:
                isp, user = create_self_service_account(
                    signup_req, data["password1"]
                )
            except SignupError as exc:
                signup_req.status = "rejected"
                signup_req.save(update_fields=["status"])
                form.add_error(None, str(exc))
            except IntegrityError:
                log.exception("Self-service signup raced for %s", data["email"])
                signup_req.status = "rejected"
                signup_req.save(update_fields=["status"])
                form.add_error(
                    None,
                    "An account with this email already exists. Sign in instead.",
                )
            else:
                # The sign-in email is where outage alerts go; if the operator
                # gave a backup address, send alerts there as well.
                backup = (data.get("recovery_email") or "").strip().lower()
                if backup and backup != signup_req.email:
                    isp.alert_email = backup
                    isp.save(update_fields=["alert_email"])

                try:
                    from core import alerts

                    alerts.notify_signup(signup_req, isp)
                except Exception:
                    log.exception("Signup alert could not be sent for %s", isp.slug)

                _send_confirmation(user, isp, signup_req)

                return render(
                    request,
                    "marketing/signup_pending.html",
                    {"email": signup_req.email, "isp": isp},
                )

        return render(request, "marketing/signup.html", {"form": form}, status=400)

    return render(request, "marketing/signup.html", {"form": form})


@require_GET
def confirm(request, user_id, token):
    """Open the confirmation link: turn the login on, then sign in."""
    user = get_user_model().objects.filter(pk=user_id, is_active=True).first()
    if user is None:
        raise Http404()

    try:
        verification.confirm(user, token)
    except verification.VerificationError as exc:
        return render(
            request,
            "marketing/confirm_result.html",
            {"ok": False, "message": str(exc), "email": user.email},
            status=400,
        )

    membership = getattr(user, "membership", None)
    if membership is not None and membership.isp.plan == "trial":
        # The copy promised 24 hours "from signup"; start the clock at
        # confirmation so an operator confirming a day later still gets a full
        # 24 hours to install a router.
        from datetime import timedelta

        membership.isp.trial_ends_at = timezone.now() + timedelta(hours=24)
        membership.isp.save(update_fields=["trial_ends_at"])

    login(request, user, backend=settings.AUTHENTICATION_BACKENDS[0])
    return redirect("panel:network")


@require_POST
def resend(request):
    """Send a fresh confirmation link to an unconfirmed login."""
    allowed, retry_after = check_rate_limit(request, "confirm_resend", limit=5, window=3600)
    if not allowed:
        return rate_limited(request, retry_after, retry_url="/signup/")

    email = (request.POST.get("email") or "").strip().lower()
    user = get_user_model().objects.filter(email__iexact=email).first()
    notice = "If that address belongs to a panel that is not confirmed yet, a new link is on its way."
    if user is not None and not verification.is_verified(user):
        try:
            raw = verification.resend(user)
        except verification.VerificationError as exc:
            return render(
                request,
                "marketing/confirm_result.html",
                {"ok": False, "message": str(exc), "retry": True, "email": email},
                status=429,
            )
        from core import mailer

        isp = getattr(getattr(user, "membership", None), "isp", None)
        try:
            mailer.confirm_operator(
                user.email,
                business_name=isp.name if isp else "Pingota",
                confirm_url=verification.confirm_url(user, raw),
                portal_url=f"{settings.PUBLIC_BASE_URL}/portal/{isp.slug}/" if isp else "",
                hours=int(verification.TOKEN_LIFETIME.total_seconds() // 3600),
            )
        except Exception:
            log.exception("Resend confirmation mail failed for %s", user.pk)
    return render(
        request,
        "marketing/confirm_result.html",
        {"ok": True, "message": notice, "email": email},
    )


@require_POST
def approve(request, request_id):
    """Platform-only: turn an approved request into a working ISP account."""
    if not request.user.is_superuser or getattr(request.user, "membership", None) is not None:
        raise Http404()

    signup = SignupRequest.objects.filter(pk=request_id, status="pending").first()
    if signup is None:
        messages.error(request, "That request is gone or was already handled.")
        return redirect("/django-admin/accounts/signuprequest/")

    try:
        isp, created, password = approve_signup(signup)
    except SignupError as exc:
        messages.error(request, str(exc))
        return redirect("/django-admin/accounts/signuprequest/")

    messages.success(
        request,
        f"{isp.name} created as /portal/{isp.slug}/. "
        + (f"Temporary password for {signup.email}: {password}" if created else f"{signup.email} already had a login."),
    )
    return redirect("/django-admin/accounts/signuprequest/")
