"""ISP signup from the marketing site.

The account is created immediately: tenant, owner login and a 24-hour trial.
The operator is signed in and sent to router onboarding.
"""
from __future__ import annotations

import logging

from django.conf import settings
from django.contrib import messages
from django.contrib.auth import login
from django.db import IntegrityError
from django.shortcuts import redirect, render
from django.views.decorators.http import require_http_methods, require_POST

from apps.accounts.forms import SignupForm
from apps.accounts.models import SignupRequest
from apps.accounts.services import (
    SignupError,
    approve_signup,
    create_self_service_account,
)
from core.security import rate_limit

log = logging.getLogger(__name__)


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
                try:
                    from core import alerts

                    alerts.notify_signup(signup_req, isp)
                except Exception:
                    log.exception("Signup alert could not be sent for %s", isp.slug)

                login(request, user, backend=settings.AUTHENTICATION_BACKENDS[0])
                messages.success(
                    request,
                    f"{isp.name} is ready. Add your first router to start selling access.",
                )
                return redirect("panel:network")

        return render(request, "marketing/signup.html", {"form": form}, status=400)

    return render(request, "marketing/signup.html", {"form": form})


@require_POST
def approve(request, request_id):
    """Platform-only: turn an approved request into a working ISP account."""
    if not request.user.is_superuser or getattr(request.user, "membership", None) is not None:
        from django.http import Http404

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
