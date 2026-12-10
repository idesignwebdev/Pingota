"""Sign-in routing for the two kinds of account.

The platform owner is a superuser with no membership and belongs in Django
admin. ISP operators carry a membership and belong in the tenant panel.
"""
from __future__ import annotations

import logging

from django import forms
from django.conf import settings
from django.contrib import messages
from django.contrib.auth import get_user_model, logout
from django.contrib.auth.forms import SetPasswordForm
from django.contrib.auth.tokens import default_token_generator
from django.contrib.auth.views import LoginView
from django.db.models import Q
from django.shortcuts import redirect, render
from django.urls import reverse
from django.utils.encoding import force_bytes, force_str
from django.utils.http import urlsafe_base64_decode, urlsafe_base64_encode
from django.views import View
from django.views.decorators.http import require_http_methods

from core.security import (
    begin_login,
    brute_force_clear,
    enforce_identifier_limit,
    finish_login,
    get_client_ip,
    rate_limit,
)

log = logging.getLogger(__name__)

#: An address can ask for this many reset mails per hour; a shared address
#: (CGNAT) gets a more generous cap per client IP on top.
RESET_EMAIL_LIMIT = 5
RESET_WINDOW = 3600


class PasswordResetRequestForm(forms.Form):
    email = forms.EmailField(
        max_length=254,
        label="Email",
        widget=forms.EmailInput(
            attrs={"placeholder": "ops@yourisp.co.ke", "autocomplete": "email"}
        ),
    )


def _reset_user(value: str):
    """An active login for an email or username, never disclosed to the form."""
    candidates = (
        get_user_model()
        .objects.filter(
            Q(email__iexact=value) | Q(username__iexact=value), is_active=True
        )
        .order_by("pk")
    )
    for user in candidates:
        if not user.has_usable_password():
            continue
        address = (user.email or "").strip()
        if "@" not in address:
            address = user.get_username() if "@" in user.get_username() else ""
        if address:
            return user, address
    return None, ""


@require_http_methods(["GET", "POST"])
@rate_limit(
    "password_reset_ip",
    limit=10,
    window=RESET_WINDOW,
    methods=("POST",),
    retry_url="/admin/password-reset/",
    retry_label="Back to password reset",
)
def password_reset(request):
    """Ask for a reset link. The answer is the same whether the login exists."""
    form = PasswordResetRequestForm(request.POST or None)
    if request.method == "POST" and form.is_valid():
        email = form.cleaned_data["email"].strip().lower()
        blocked = enforce_identifier_limit(
            request,
            "password_reset_email",
            RESET_EMAIL_LIMIT,
            RESET_WINDOW,
            identifier=email,
            retry_url="/admin/password-reset/",
            retry_label="Back to password reset",
            reason="password reset mail budget per address",
        )
        if blocked is not None:
            return blocked

        user, address = _reset_user(email)
        if user is not None:
            uid = urlsafe_base64_encode(force_bytes(user.pk))
            token = default_token_generator.make_token(user)
            reset_url = request.build_absolute_uri(
                reverse(
                    "password_reset_confirm",
                    kwargs={"uidb64": uid, "token": token},
                )
            )
            membership = getattr(user, "membership", None)
            business_name = membership.isp.name if membership else "Pingota"
            try:
                from core import mailer

                mailer.password_reset_email(
                    address,
                    business_name=business_name,
                    reset_url=reset_url,
                    isp=membership.isp if membership else None,
                )
            except Exception:  # noqa: BLE001 - mail must not reveal or 500
                log.exception("password reset mail failed for user %s", user.pk)

        return render(
            request,
            "admin/password_reset_sent.html",
            {"email": email},
        )
    return render(request, "admin/password_reset.html", {"form": form})


@require_http_methods(["GET", "POST"])
@rate_limit(
    "password_reset_confirm",
    limit=30,
    window=RESET_WINDOW,
    methods=("POST",),
    retry_url="/admin/password-reset/",
    retry_label="Request a new link",
)
def password_reset_confirm(request, uidb64, token):
    """Choose a new password from a one-time link."""
    user = None
    try:
        user_id = force_str(urlsafe_base64_decode(uidb64))
        user = get_user_model().objects.filter(pk=user_id, is_active=True).first()
    except (ValueError, TypeError, OverflowError):
        user = None

    if user is None or not default_token_generator.check_token(user, token):
        return render(
            request,
            "admin/password_reset_confirm.html",
            {"validlink": False},
            status=400,
        )

    form = SetPasswordForm(user, request.POST or None)
    if request.method == "POST" and form.is_valid():
        form.save()
        # Opening the mailed link proves control of the address. Completing a
        # reset therefore also clears the confirmation gate, so an operator
        # who signed up but never opened the first mail is not stuck.
        from apps.accounts import verification

        verification.mark_verified(user)
        # A successful reset is proof enough to lift this browser's sign-in
        # pause; otherwise "Reset it" leads back to the same 429 page.
        ip = get_client_ip(request)
        for account in {user.get_username(), user.email}:
            if account:
                brute_force_clear("login", account.strip().lower(), ip)
        messages.success(
            request, "Password updated. Sign in with the new one."
        )
        return redirect("login")

    return render(
        request,
        "admin/password_reset_confirm.html",
        {"validlink": True, "form": form},
    )


class PanelLoginView(LoginView):
    template_name = "admin/login.html"

    def get(self, request, *args, **kwargs):
        if request.user.is_authenticated:
            return redirect(self.get_success_url())
        return super().get(request, *args, **kwargs)

    def post(self, request, *args, **kwargs):
        blocked, account, ip = begin_login(
            request,
            retry_url="/admin/login/",
            retry_label="Back to sign in",
        )
        if blocked is not None:
            return blocked

        response = super().post(request, *args, **kwargs)
        return finish_login(
            request,
            response,
            account,
            ip,
            retry_url="/admin/login/",
            retry_label="Back to sign in",
        )

    def get_context_data(self, **kwargs):
        context = super().get_context_data(**kwargs)
        context["unconfirmed"] = getattr(self.request, "email_unconfirmed", False)
        return context

    def get_success_url(self) -> str:
        user = self.request.user
        membership = getattr(user, "membership", None)
        if membership is None:
            # Platform staff land on the platform console. A deep link into
            # Django admin is still honoured for model-level edge cases.
            from apps.web.platform_views import platform_role

            if platform_role(user):
                requested = self.get_redirect_url()
                if requested and requested.startswith("/django-admin/"):
                    return requested
                return "/platform/"
        return super().get_success_url()


class PanelLogoutView(View):
    """Log out on POST, redirecting to the login page."""

    def post(self, request, *args, **kwargs):
        logout(request)
        redirect_to = getattr(settings, "LOGOUT_REDIRECT_URL", "/admin/login/")
        return redirect(redirect_to)
