"""Turning signup requests into tenant accounts."""
from __future__ import annotations

import secrets
from datetime import timedelta

from django.contrib.auth import get_user_model
from django.contrib.auth.base_user import AbstractBaseUser
from django.db import transaction
from django.db.models import Q
from django.utils import timezone
from django.utils.text import slugify

from apps.accounts.models import Membership
from apps.tenants.models import Isp


class SignupError(RuntimeError):
    pass


def _normalise_email(email: str) -> str:
    return email.strip().lower()


def _existing_login(email: str):
    return (
        get_user_model()
        .objects.filter(Q(username__iexact=email) | Q(email__iexact=email))
        .order_by("pk")
        .first()
    )


def _create_isp(signup) -> Isp:
    base_slug = slugify(signup.business_name)[:60] or f"isp-{secrets.token_hex(3)}"
    slug = base_slug
    suffix = 1
    while Isp.objects.filter(slug=slug).exists():
        suffix += 1
        slug = f"{base_slug[:56]}-{suffix}"

    return Isp.objects.create(
        name=signup.business_name,
        slug=slug,
        phone=signup.phone,
        plan="trial",
        trial_ends_at=timezone.now() + timedelta(hours=24),
        support_phone=signup.phone,
    )


def _validate_operator_login(user, email: str) -> None:
    """Reject logins that must stay outside an ISP membership."""
    if user.is_superuser or user.is_staff:
        raise SignupError(
            f"{email} belongs to a platform account. Use a different email for the ISP."
        )
    if Membership.objects.filter(user=user).exists():
        raise SignupError(
            f"{email} is already attached to another network. "
            "Use a different email or move the existing account first."
        )


def create_self_service_account(
    signup, password: str
) -> tuple[Isp, AbstractBaseUser]:
    """Create a tenant and its owner login from the marketing signup form."""
    if signup.status != "pending":
        raise SignupError("That request was already handled.")

    email = _normalise_email(signup.email)
    # Validate before creating the ISP: MongoDB's atomic() is a no-op unless
    # the cluster runs as a replica set, so a late error would leave an orphan.
    if _existing_login(email) is not None:
        raise SignupError("An account with this email already exists. Sign in instead.")

    with transaction.atomic():
        isp = _create_isp(signup)
        user = get_user_model().objects.create_user(
            username=email, email=email, password=password
        )
        Membership.objects.create(user=user, isp=isp, role="owner")
        signup.email = email
        signup.status = "approved"
        signup.save(update_fields=["email", "status"])

    return isp, user


def approve_signup(signup) -> tuple[Isp, bool, str]:
    """Create the ISP, its first login and a 24-hour trial.

    Returns ``(isp, user_was_created, temporary_password)``. The password is
    empty when the email already had a login.
    """
    if signup.status != "pending":
        raise SignupError("That request was already handled.")

    email = _normalise_email(signup.email)
    existing = _existing_login(email)
    if existing is not None:
        _validate_operator_login(existing, email)

    password = ""
    with transaction.atomic():
        isp = _create_isp(signup)
        if existing is not None:
            user, created = existing, False
        else:
            password = secrets.token_urlsafe(12)
            user = get_user_model().objects.create_user(
                username=email, email=email, password=password
            )
            created = True
        Membership.objects.create(user=user, isp=isp, role="owner")
        signup.email = email
        signup.status = "approved"
        signup.save(update_fields=["email", "status"])
        # A platform operator approved this request by hand, so the address is
        # already vetted; do not also send the operator to a confirm page.
        from apps.accounts import verification

        verification.mark_verified(user)

    return isp, created, password
