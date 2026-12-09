"""Operator accounts.

Every operator belongs to exactly one ISP. A login with no membership can only
reach the platform admin (Django's own admin), never an ISP panel — so adding a
new customer is one row, not a new deployment.
"""
from django.conf import settings
from django.db import models

from core.models import UUIDModel


class Membership(UUIDModel):
    ROLE = [
        ("owner", "Owner"),
        ("technician", "Technician"),
        ("staff", "Staff"),
        ("reseller", "Reseller"),
        ("readonly", "Read only"),
    ]

    user = models.OneToOneField(settings.AUTH_USER_MODEL, on_delete=models.CASCADE, related_name="membership")
    isp = models.ForeignKey("tenants.Isp", on_delete=models.CASCADE, related_name="members")
    role = models.CharField(max_length=10, choices=ROLE, default="owner")
    created_at = models.DateTimeField(auto_now_add=True)

    def __str__(self):
        return f"{self.user.username} @ {self.isp.slug}"


class SignupRequest(UUIDModel):
    """A record of an ISP that signed up from the marketing site.

    The account is created immediately; this row stays for the platform owner's
    audit trail and for requests that predate self-service signup.
    """

    STATUS = [("pending", "Pending"), ("approved", "Approved"), ("rejected", "Rejected")]

    business_name = models.CharField(max_length=120)
    contact_name = models.CharField(max_length=120, blank=True)
    email = models.EmailField()
    phone = models.CharField(max_length=24)
    county = models.CharField(max_length=60, blank=True)
    routers = models.IntegerField(default=1)
    note = models.CharField(max_length=400, blank=True)
    status = models.CharField(max_length=10, choices=STATUS, default="pending")
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ["-created_at"]

    def __str__(self):
        return f"{self.business_name} ({self.email})"


class EmailConfirmed(UUIDModel):
    """A login that proved it owns its sign-in email.

    The *presence* of this row is the confirmation; there is no boolean to keep
    in sync. Users without a row can sign in to ask for a new link but cannot
    start a normal session, which is what stops a typo or a stolen address from
    reaching a panel.

    A separate ledger, not a column on ``auth.User``: the project owns only the
    accounts tables on MongoDB, and inserting one row is a far smaller change
    than altering Django's swapped user model.
    """

    user = models.OneToOneField(
        settings.AUTH_USER_MODEL,
        on_delete=models.CASCADE,
        related_name="email_confirmed",
    )
    email = models.EmailField()
    confirmed_at = models.DateTimeField(auto_now_add=True)

    def __str__(self):
        return f"confirmed {self.email}"


class EmailVerification(UUIDModel):
    """A single-use, time-limited confirmation link.

    The account and its 24-hour trial exist as soon as the signup form is
    accepted; opening this link is what turns the login on. That way a typo, a
    mistyped domain or someone else's address can never reach a panel, and no
    platform moderator has to approve anything.

    Only a SHA-256 of the token is stored: a database leak must not hand an
    attacker working confirmation links. A resend issues a fresh row and closes
    the previous one.
    """

    user = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.CASCADE,
        related_name="email_verifications",
    )
    token_hash = models.CharField(max_length=64, unique=True)
    expires_at = models.DateTimeField()
    used_at = models.DateTimeField(null=True, blank=True)
    created_at = models.DateTimeField(auto_now_add=True)

    def __str__(self):
        return f"verify {self.user_id} ({'used' if self.used_at else 'open'})"

    @property
    def is_expired(self) -> bool:
        from django.utils import timezone

        return self.expires_at <= timezone.now()
