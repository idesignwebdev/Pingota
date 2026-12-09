"""Email confirmation: issue, redeem and resend confirmation links.

Signup creates the tenant, its trial and the owner login immediately; opening
the link in the confirmation mail is what turns the login on. Nothing here
needs a platform moderator, which is why :class:`VerificationError` is only
raised for client mistakes (bad or stale link, throttled resend) and never for
"wait for an admin".
"""
from __future__ import annotations

import hashlib
import logging
import secrets
from datetime import timedelta

from django.conf import settings
from django.utils import timezone

from apps.accounts.models import EmailConfirmed, EmailVerification

log = logging.getLogger(__name__)

#: How long a confirmation link stays valid. Long enough for a busy operator to
#: get to it from a phone, short enough that a leaked mailbox is not a
#: permanent way in.
TOKEN_LIFETIME = timedelta(hours=48)


class VerificationError(RuntimeError):
    """The link cannot be used; the message is safe to show to the user."""


class ResendThrottled(VerificationError):
    """A fresh link was issued too recently.

    ``retry_after`` is the remaining cooldown in seconds, so the view can send
    a ``Retry-After`` header and keep the button disabled for the right time.
    """

    def __init__(self, message: str, retry_after: int):
        super().__init__(message)
        self.retry_after = max(1, int(retry_after))


def _hash(token: str) -> str:
    return hashlib.sha256(token.encode("utf-8")).hexdigest()


def is_verified(user) -> bool:
    """Platform operators (superusers/staff) are trusted; ISP operators confirm."""
    if user.is_superuser or user.is_staff:
        return True
    return EmailConfirmed.objects.filter(user=user).exists()


def mark_verified(user) -> None:
    """Record the confirmation and close every outstanding link for the login."""
    EmailConfirmed.objects.get_or_create(user=user, defaults={"email": user.email or user.get_username()})
    EmailVerification.objects.filter(user=user, used_at__isnull=True).update(used_at=timezone.now())


def issue(user, *, replace: bool = False) -> str:
    """Create a fresh token for ``user`` and return the raw value.

    The raw token is returned once and never stored. ``replace=True`` closes any
    earlier open links, so a resend always wins.
    """
    if is_verified(user):
        return ""
    raw = secrets.token_urlsafe(32)
    if replace:
        EmailVerification.objects.filter(user=user, used_at__isnull=True).update(used_at=timezone.now())
    EmailVerification.objects.create(
        user=user,
        token_hash=_hash(raw),
        expires_at=timezone.now() + TOKEN_LIFETIME,
    )
    return raw


def confirm_url(user, raw: str) -> str:
    base = getattr(settings, "PUBLIC_BASE_URL", "").rstrip("/")
    return f"{base}/confirm/{user.pk}/{raw}/"


def confirm(user, raw: str) -> None:
    """Redeem a confirmation link. Raises :class:`VerificationError` on failure.

    Public messages stay coarse; the logs distinguish a stale link from a
    tampered one so support can help without that detail leaking to callers.
    """
    record = EmailVerification.objects.filter(token_hash=_hash(raw), user=user).first()
    if record is None:
        log.warning("email confirmation: bad token for user %s", user.pk)
        raise VerificationError("This confirmation link is not valid. Request a new one.")
    if record.used_at is not None and not is_verified(user):
        # Closed because a newer link was issued: the old one is dead.
        log.info("email confirmation: superseded token for user %s", user.pk)
        raise VerificationError("A newer confirmation link was sent. Use the most recent email.")
    if record.is_expired and record.used_at is None:
        log.info("email confirmation: token expired for user %s", user.pk)
        raise VerificationError("This confirmation link has expired. Request a new one.")
    # A link that confirmed this login stays friendly: a double click or a mail
    # scanner opening it again simply signs the operator in.
    mark_verified(user)


def resend_cooldown_left(user, *, cooldown: int = 60) -> int:
    """Seconds still to wait before another link may be issued for ``user``."""
    latest = EmailVerification.objects.filter(user=user).order_by("-created_at").first()
    if latest is None:
        return 0
    elapsed = (timezone.now() - latest.created_at).total_seconds()
    return max(0, int(cooldown - elapsed + 0.999))


def resend(user, *, cooldown: int = 60) -> str:
    """Issue a new link unless one was sent within ``cooldown`` seconds.

    Raises :class:`ResendThrottled` when throttled so the view can keep the
    button disabled for the remaining seconds and still answer identically for
    an address that has no account.
    """
    if is_verified(user):
        return ""
    left = resend_cooldown_left(user, cooldown=cooldown)
    if left:
        raise ResendThrottled(
            "We just sent a confirmation email. Check your inbox, or wait a minute before asking again.",
            left,
        )
    return issue(user, replace=True)
