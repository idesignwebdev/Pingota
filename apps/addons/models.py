"""Paid add-ons, tenant wallets, and the SMS delivery ledger.

Only the SMS add-on is sold today. The rows are generic enough to add another
add-on later, but every wallet and every log row belongs to exactly one ISP.
"""
from decimal import Decimal

from django.conf import settings
from django.db import models
from django.utils import timezone

from core.crypto import decrypt, encrypt
from core.models import UUIDModel


class Addon(UUIDModel):
    """A platform-priced add-on. ``price`` is the unit price (per SMS part)."""

    code = models.SlugField(max_length=40, unique=True)
    name = models.CharField(max_length=80)
    price = models.DecimalField(max_digits=10, decimal_places=2, default=Decimal("1.00"))
    active = models.BooleanField(default=True)
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ["name"]

    def __str__(self):
        return f"{self.name} ({self.code})"


class TenantAddon(UUIDModel):
    """One tenant's entitlement to one add-on."""

    MODES = [("platform", "Platform credits"), ("own_provider", "Own provider")]
    STATUS = [("active", "Active"), ("disabled", "Disabled"), ("expired", "Expired")]

    isp = models.ForeignKey("tenants.Isp", on_delete=models.CASCADE, related_name="tenant_addons")
    addon = models.ForeignKey(Addon, on_delete=models.PROTECT, related_name="tenant_addons")
    status = models.CharField(max_length=12, choices=STATUS, default="disabled", db_index=True)
    mode = models.CharField(max_length=16, choices=MODES, default="platform")
    expires_at = models.DateTimeField(null=True, blank=True)
    sender_id = models.CharField(max_length=32, blank=True)
    daily_cap = models.IntegerField(default=500)
    comped = models.BooleanField(default=False)
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        unique_together = [("isp", "addon")]
        ordering = ["isp__name"]

    def __str__(self):
        return f"{self.isp.name} · {self.addon.code} ({self.status})"

    @property
    def is_current(self) -> bool:
        return (
            self.status == "active"
            and self.addon.active
            and (self.expires_at is None or self.expires_at > timezone.now())
        )


class Wallet(UUIDModel):
    """Prepaid SMS balance in KES. One wallet per tenant."""

    isp = models.OneToOneField("tenants.Isp", on_delete=models.CASCADE, related_name="wallet")
    balance = models.DecimalField(max_digits=12, decimal_places=2, default=Decimal("0.00"))
    low_balance_threshold = models.DecimalField(
        max_digits=10, decimal_places=2, default=Decimal("50.00")
    )
    low_balance_warned_at = models.DateTimeField(null=True, blank=True)
    updated_at = models.DateTimeField(auto_now=True)

    def __str__(self):
        return f"{self.isp.name}: KES {self.balance}"

    @property
    def is_low(self) -> bool:
        return self.balance <= self.low_balance_threshold


class WalletTransaction(UUIDModel):
    TYPES = [
        ("topup", "Top-up"),
        ("debit", "SMS debit"),
        ("refund", "Refund"),
        ("adjustment", "Adjustment"),
    ]

    isp = models.ForeignKey("tenants.Isp", on_delete=models.CASCADE, related_name="wallet_transactions")
    type = models.CharField(max_length=12, choices=TYPES, db_index=True)
    amount = models.DecimalField(max_digits=12, decimal_places=2)
    balance_after = models.DecimalField(max_digits=12, decimal_places=2)
    reference = models.CharField(max_length=120, unique=True)
    reason = models.CharField(max_length=200, blank=True)
    actor = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name="wallet_transactions",
    )
    created_at = models.DateTimeField(auto_now_add=True, db_index=True)

    class Meta:
        ordering = ["-created_at"]

    def __str__(self):
        return f"{self.type} {self.amount} ({self.isp.name})"


class SMSProviderConfig(UUIDModel):
    """Per-tenant SMS provider credentials for own-provider mode.

    The key is encrypted at rest and only ever rendered as a fixed mask.
    Field meaning by provider: username is the account username / Partner ID /
    user ID, api_key the provider key, sender_id the approved sender name.
    """

    PROVIDERS = [
        ("africastalking", "Africa's Talking"),
        ("textsms", "TextSMS"),
        ("mobitech", "Mobitech"),
        ("zetatel", "Zettatel"),
        ("webhook", "Custom webhook"),
    ]

    isp = models.OneToOneField(
        "tenants.Isp", on_delete=models.CASCADE, related_name="sms_provider"
    )
    provider = models.CharField(max_length=24, choices=PROVIDERS, default="africastalking")
    username = models.CharField(max_length=120, blank=True)
    api_key = models.CharField(max_length=512, blank=True)  # encrypted
    sender_id = models.CharField(max_length=32, blank=True)
    webhook_url = models.URLField(blank=True)
    enabled = models.BooleanField(default=False)
    last_tested_at = models.DateTimeField(null=True, blank=True)
    last_test_ok = models.BooleanField(default=False)
    last_test_error = models.CharField(max_length=300, blank=True)

    def set_api_key(self, raw: str) -> None:
        self.api_key = encrypt(raw) if raw else ""

    def get_api_key(self) -> str:
        return decrypt(self.api_key)

    def __str__(self):
        return f"{self.isp.name} · {self.get_provider_display()}"


class PlatformSMSConfig(UUIDModel):
    """The platform's own SMS provider, set by the platform admin.

    When enabled, platform-credit sends (and platform notices) go through
    this provider instead of the environment gateway. One row is read; the
    key is encrypted at rest and only ever rendered as a mask.
    """

    provider = models.CharField(
        max_length=24, choices=SMSProviderConfig.PROVIDERS, default="mobitech"
    )
    username = models.CharField(max_length=120, blank=True)
    api_key = models.CharField(max_length=512, blank=True)  # encrypted
    sender_id = models.CharField(max_length=32, blank=True)
    webhook_url = models.URLField(blank=True)
    enabled = models.BooleanField(default=False)
    last_tested_at = models.DateTimeField(null=True, blank=True)
    last_test_ok = models.BooleanField(default=False)
    last_test_error = models.CharField(max_length=300, blank=True)
    updated_at = models.DateTimeField(auto_now=True)

    def set_api_key(self, raw: str) -> None:
        self.api_key = encrypt(raw) if raw else ""

    def get_api_key(self) -> str:
        return decrypt(self.api_key)

    def __str__(self):
        state = "on" if self.enabled else "off"
        return f"Platform SMS · {self.get_provider_display()} ({state})"


class SMSLog(UUIDModel):
    """Every attempted outbound SMS, including the queued payload for retry."""

    STATUS = [
        ("queued", "Queued"),
        ("sending", "Sending"),
        ("sent", "Sent"),
        ("failed", "Failed"),
        ("refunded", "Refunded"),
    ]

    isp = models.ForeignKey("tenants.Isp", on_delete=models.CASCADE, related_name="sms_logs")
    to = models.CharField(max_length=24, db_index=True)
    purpose = models.CharField(max_length=40, db_index=True)
    body = models.TextField(max_length=1000)
    parts = models.IntegerField(default=1)
    cost = models.DecimalField(max_digits=10, decimal_places=2, default=Decimal("0.00"))
    status = models.CharField(max_length=12, choices=STATUS, default="queued", db_index=True)
    # Handset outcome reported later by the provider. Blank until checked;
    # "sent" alone only ever meant the provider accepted the submission.
    delivery_status = models.CharField(max_length=12, blank=True, db_index=True)
    delivery_checked_at = models.DateTimeField(null=True, blank=True)
    mode = models.CharField(max_length=16, default="platform")
    sender_id = models.CharField(max_length=32, blank=True)
    provider = models.CharField(max_length=40, blank=True)
    provider_message_id = models.CharField(max_length=120, blank=True, db_index=True)
    error = models.TextField(blank=True)
    attempts = models.IntegerField(default=0)
    next_attempt_at = models.DateTimeField(null=True, blank=True, db_index=True)
    refunded_at = models.DateTimeField(null=True, blank=True)
    created_at = models.DateTimeField(auto_now_add=True, db_index=True)
    sent_at = models.DateTimeField(null=True, blank=True)

    class Meta:
        ordering = ["-created_at"]

    def __str__(self):
        return f"{self.to} · {self.purpose} · {self.status}"


class SMSTopup(UUIDModel):
    """SMS add-on wallet top-up intent, settled to the platform account.

    Separate from guest-pass ``Payment`` rows (money received on behalf of an
    ISP) and ``PlanPayment`` rows (hosting subscriptions): the ``SMS-``
    reference, ``provider`` and platform-only credentials are what tell an
    SMS top-up apart in Paystack/Daraja and in the platform console.
    Reference is the idempotency anchor.
    """

    PROVIDERS = [("mpesa", "M-Pesa"), ("paystack", "Paystack")]
    STATUS = [
        ("pending", "Pending"),
        ("paid", "Paid"),
        ("failed", "Failed"),
        ("abandoned", "Abandoned"),
    ]

    isp = models.ForeignKey("tenants.Isp", on_delete=models.CASCADE, related_name="sms_topups")
    reference = models.CharField(max_length=80, unique=True)
    provider = models.CharField(max_length=12, choices=PROVIDERS, default="mpesa", db_index=True)
    amount = models.DecimalField(max_digits=10, decimal_places=2)
    currency = models.CharField(max_length=8, default="KES")
    phone = models.CharField(max_length=24, blank=True)
    status = models.CharField(max_length=10, choices=STATUS, default="pending", db_index=True)
    checkout_url = models.URLField(blank=True)
    checkout_request_id = models.CharField(max_length=120, blank=True, db_index=True)
    provider_reference = models.CharField(max_length=120, blank=True, db_index=True)
    mpesa_receipt = models.CharField(max_length=120, null=True, blank=True, unique=True)
    callback_token = models.CharField(max_length=64, blank=True)
    raw_response = models.JSONField(default=dict, blank=True)
    failure_reason = models.CharField(max_length=200, blank=True)
    created_at = models.DateTimeField(auto_now_add=True, db_index=True)
    paid_at = models.DateTimeField(null=True, blank=True)

    class Meta:
        ordering = ["-created_at"]

    def __str__(self):
        return f"{self.reference} · {self.status}"

    def save(self, *args, **kwargs):
        if not self.callback_token:
            import secrets

            self.callback_token = secrets.token_urlsafe(24)
        super().save(*args, **kwargs)
