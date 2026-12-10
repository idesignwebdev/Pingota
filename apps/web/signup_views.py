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
from django.db.models import Q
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
from core.security import enforce_identifier_limit, rate_limit

log = logging.getLogger(__name__)

#: One address may trigger this many signup/resend emails per hour. Both
#: actions share the budget so abandoning signup cannot multiply mail.
RECIPIENT_EMAIL_LIMIT = 5
RECIPIENT_EMAIL_WINDOW = 3600
#: The visible resend countdown mirrors verification.resend's cooldown.
RESEND_COOLDOWN = 60


def _existing_login(email: str):
    return (
        get_user_model()
        .objects.filter(Q(username__iexact=email) | Q(email__iexact=email))
        .order_by("pk")
        .first()
    )


def _confirm_mail(
    user,
    business_name: str,
    portal_url: str,
    contact_name: str = "",
    email: str = "",
    isp=None,
) -> None:
    """Send a confirmation link. Never raises; a mail fault must not lose a signup."""
    from core import mailer

    try:
        raw = verification.issue(user, replace=True)
        mailer.confirm_operator(
            email or user.email,
            business_name=business_name,
            confirm_url=verification.confirm_url(user, raw),
            portal_url=portal_url,
            contact_name=contact_name,
            hours=int(verification.TOKEN_LIFETIME.total_seconds() // 3600),
            isp=isp,
        )
    except Exception:
        log.exception("Signup confirmation mail failed for user %s", user.pk)


def _send_confirmation(user, isp, signup_req) -> None:
    _confirm_mail(
        user,
        business_name=isp.name,
        portal_url=f"{settings.PUBLIC_BASE_URL}/portal/{isp.slug}/",
        contact_name=signup_req.contact_name,
        isp=isp,
    )


def _address_budget(request, email: str):
    """The address budget shared by signup and resend, independent of client IP."""
    return enforce_identifier_limit(
        request,
        "signup_recipient",
        RECIPIENT_EMAIL_LIMIT,
        RECIPIENT_EMAIL_WINDOW,
        identifier=email,
        retry_url="/signup/",
        retry_label="Back to signup",
        reason="signup and resend share a per-address email budget",
    )


def _resend_for_existing(user, email: str = "") -> int:
    """Send another link when due; return the remaining/next cooldown."""
    if verification.is_verified(user):
        return RESEND_COOLDOWN
    left = verification.resend_cooldown_left(user, cooldown=RESEND_COOLDOWN)
    if left:
        return left
    isp = getattr(getattr(user, "membership", None), "isp", None)
    _confirm_mail(
        user,
        business_name=isp.name if isp else "Pingota",
        portal_url=f"{settings.PUBLIC_BASE_URL}/portal/{isp.slug}/" if isp else "",
        email=email,
        isp=isp,
    )
    return RESEND_COOLDOWN


def _pending_page(request, email: str, cooldown: int = RESEND_COOLDOWN):
    """The one answer for a new signup, an unconfirmed one and an existing one."""
    return render(
        request,
        "marketing/signup_pending.html",
        {"email": email, "cooldown": max(0, int(cooldown))},
    )


@rate_limit(
    "signup",
    limit=30,
    window=3600,
    methods=("POST",),
    retry_url="/signup/",
    retry_label="Back to signup",
)
@require_http_methods(["GET", "POST"])
def signup(request):
    if request.user.is_authenticated:
        return redirect("panel:overview")

    form = SignupForm(request.POST or None)
    if request.method == "POST":
        if form.is_valid():
            data = form.cleaned_data
            email = data["email"]

            blocked = _address_budget(request, email)
            if blocked is not None:
                return blocked

            # An abandoned signup must be resumable, not duplicated: the same
            # address gets another confirmation link for the existing account.
            # A confirmed address gets the identical page and no mail, so the
            # form never reveals whether an email is registered.
            existing = _existing_login(email)
            if existing is not None:
                cooldown = _resend_for_existing(existing)
                return _pending_page(request, email, cooldown)

            signup_req = SignupRequest.objects.create(
                business_name=data["business_name"],
                contact_name=data["contact_name"],
                email=email,
                phone=data["phone"],
                county=data["county"],
                routers=data["routers"],
                note=data["note"],
            )
            try:
                isp, user = create_self_service_account(
                    signup_req, data["password1"]
                )
            except SignupError:
                # Usually a platform login or a network that won a race. Do not
                # echo which; try a confirmation for an unconfirmed login.
                signup_req.status = "rejected"
                signup_req.save(update_fields=["status"])
                raced = _existing_login(email)
                return _pending_page(
                    request,
                    email,
                    _resend_for_existing(raced) if raced is not None else RESEND_COOLDOWN,
                )
            except IntegrityError:
                log.exception("Self-service signup raced for %s", email)
                signup_req.status = "rejected"
                signup_req.save(update_fields=["status"])
                raced = _existing_login(email)
                return _pending_page(
                    request,
                    email,
                    _resend_for_existing(raced) if raced is not None else RESEND_COOLDOWN,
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
                return _pending_page(request, email, RESEND_COOLDOWN)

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


@rate_limit(
    "confirm_resend_ip",
    limit=30,
    window=3600,
    methods=("POST",),
    retry_url="/signup/",
    retry_label="Back to signup",
)
@require_POST
def resend(request):
    """Send a fresh confirmation link to an unconfirmed login.

    The answer is intentionally identical for a known address, an unknown one
    and one still inside its 60-second cooldown. The button keeps a countdown
    and the server sends no second mail until the cooldown has passed.
    """
    email = (request.POST.get("email") or "").strip().lower()

    blocked = _address_budget(request, email)
    if blocked is not None:
        return blocked

    user = _existing_login(email)
    cooldown = _resend_for_existing(user) if user is not None else RESEND_COOLDOWN
    notice = "If that address belongs to a panel that is not confirmed yet, a new link is on its way."
    return render(
        request,
        "marketing/confirm_result.html",
        {"ok": True, "message": notice, "email": email, "cooldown": cooldown},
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
