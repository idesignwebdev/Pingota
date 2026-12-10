"""Tenant (ISP) configuration.

Every other model belongs to exactly one ISP. Nothing in the app reads router
or payment credentials from environment variables, which is what allows one
deployment to serve many ISPs safely.
"""
from decimal import Decimal

from django.conf import settings
from django.core.exceptions import ValidationError
from django.db import models
from django.utils import timezone

from core.crypto import decrypt, encrypt
from core.models import UUIDModel


class Isp(UUIDModel):
    """An internet service provider operating one or more hotspots."""

    PLAN_CHOICES = [
        ("trial", "Trial"),
        ("standard", "Standard"),
        ("starter", "Starter"),
        ("growth", "Growth"),
        ("scale", "Scale"),
    ]
    STATUS_CHOICES = [("active", "Active"), ("suspended", "Suspended")]

    name = models.CharField(max_length=120)
    slug = models.SlugField(max_length=60, unique=True)
    phone = models.CharField(max_length=24, blank=True)
    currency = models.CharField(max_length=8, default="KES")
    plan = models.CharField(max_length=40, choices=PLAN_CHOICES, default="trial")
    trial_ends_at = models.DateTimeField(
        null=True,
        blank=True,
        help_text="End of the self-service trial. Blank means no trial expiry (legacy and demo networks).",
    )
    plan_ends_at = models.DateTimeField(
        null=True,
        blank=True,
        help_text="End of the paid hosting plan. Blank means no expiry (legacy and demo networks).",
    )
    status = models.CharField(max_length=16, choices=STATUS_CHOICES, default="active")

    # Branding used by the captive portal.
    brand_color = models.CharField(max_length=9, default="#1F6FEB")
    support_phone = models.CharField(max_length=24, blank=True)
    terms_url = models.URLField(blank=True)
    alert_email = models.EmailField(
        blank=True,
        help_text=(
            "Where router outage and payment notices go. Leave blank to use the "
            "owner logins' email addresses. Set it to an address off your own "
            "network so an outage does not silence the alert."
        ),
    )

    announcement_email_optout = models.BooleanField(
        default=False,
        help_text="When on, non-critical platform announcement emails are skipped for this network.",
    )

    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        verbose_name = "ISP"
        verbose_name_plural = "ISPs"

    def __str__(self):
        return self.name

    @property
    def trial_has_ended(self) -> bool:
        """True only for a dated trial.

        Rows created before trials had an end date, and the demo network, keep
        ``trial_ends_at`` empty and stay usable.
        """
        return (
            self.plan == "trial"
            and self.trial_ends_at is not None
            and self.trial_ends_at <= timezone.now()
        )

    @property
    def plan_has_ended(self) -> bool:
        """True only for a dated paid plan; blank dates stay grandfathered."""
        return self.plan_ends_at is not None and self.plan_ends_at <= timezone.now()

    @property
    def manually_suspended(self) -> bool:
        """A platform decision, not something a payment should silently undo."""
        return self.status == "suspended"

    @property
    def service_suspended(self) -> bool:
        """The single switch every service surface checks."""
        return self.manually_suspended or self.trial_has_ended or self.plan_has_ended

    @property
    def suspension_reason(self) -> str:
        if self.manually_suspended:
            return "manual"
        if self.trial_has_ended:
            return "trial"
        if self.plan_has_ended:
            return "plan"
        return ""

    @property
    def plan_label(self) -> str:
        """The display name of the current plan, including custom plan codes."""
        plan = SubscriptionPlan.objects.filter(code=self.plan).first()
        return plan.name if plan else self.get_plan_display()


class Router(UUIDModel):
    """A MikroTik device this ISP owns, plus its onboarding state.

    Onboarding is self-service. Creating a router generates:

    * a tunnel identity (private key stored encrypted, public key registered
      with TunGuard) and a reserved address in the tunnel subnet, so a router
      behind CGNAT needs no port forwarding;
    * a restricted API user and a random password;
    * a single install command the ISP pastes into the router terminal.

    The result is written back by the router itself (``report`` endpoint), so
    the panel only shows "connected" when the router proved it applied the config.
    """

    STATUS = [
        ("pending", "Waiting for install"),
        ("connected", "Connected"),
        ("error", "Last check failed"),
        ("disabled", "Disabled"),
    ]

    isp = models.ForeignKey(Isp, on_delete=models.CASCADE, related_name="routers")
    name = models.CharField(max_length=80)

    # --- credentials -----------------------------------------------------
    host = models.CharField(max_length=120, blank=True, help_text="Tunnel address (generated) or a public IP")
    port = models.IntegerField(default=8728)
    api_user = models.CharField(max_length=60, default="pingota")
    api_password = models.CharField(max_length=512, blank=True)  # encrypted
    hotspot_profile = models.CharField(
        max_length=60,
        default="default",
        help_text="Hotspot user profile that carries the default bandwidth limit",
    )
    hotspot_interface = models.CharField(
        max_length=60,
        default="bridge",
        help_text="Bridge or wireless interface the captive portal runs on",
    )
    hotspot_ok = models.BooleanField(
        default=True,
        help_text="The last install report found an enabled pingota-hs hotspot",
    )

    # --- onboarding -------------------------------------------------------
    status = models.CharField(max_length=12, choices=STATUS, default="pending")
    install_token = models.CharField(max_length=64, unique=True, blank=True)  # proves a report came from this router
    tunnel_private_key = models.CharField(max_length=255, blank=True)  # encrypted (Fernet: ~140 chars)
    tunnel_public_key = models.CharField(max_length=120, blank=True)
    tunnel_address = models.GenericIPAddressField(null=True, blank=True, unique=True)
    routeros_version = models.CharField(max_length=40, blank=True)
    board_name = models.CharField(max_length=80, blank=True)
    installed_at = models.DateTimeField(null=True, blank=True)

    enabled = models.BooleanField(default=True)
    is_suspended = models.BooleanField(default=False)
    maintenance_notice = models.CharField(max_length=240, blank=True)
    reseller = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name="reseller_routers",
        help_text="Optional reseller login that owns/views this router.",
    )
    last_seen_at = models.DateTimeField(null=True, blank=True)
    last_status = models.CharField(max_length=120, blank=True)

    # --- latest polled snapshot (updated by scheduler, never by web views) -
    uptime = models.CharField(max_length=60, blank=True)
    cpu_percent = models.IntegerField(default=0)
    ram_total_mb = models.IntegerField(default=0)
    ram_used_mb = models.IntegerField(default=0)
    active_users_count = models.IntegerField(default=0)
    wan_interface = models.CharField(max_length=60, blank=True, default="ether1")
    wan_rx_bytes = models.BigIntegerField(default=0)
    wan_tx_bytes = models.BigIntegerField(default=0)
    snapshot_at = models.DateTimeField(null=True, blank=True)

    # --- physical location (Phase 2: Location) ----------------------------
    site_name = models.CharField(max_length=120, blank=True)
    latitude = models.DecimalField(max_digits=9, decimal_places=6, null=True, blank=True)
    longitude = models.DecimalField(max_digits=9, decimal_places=6, null=True, blank=True)

    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        unique_together = [("isp", "name")]
        ordering = ["name"]

    def __str__(self):
        return f"{self.name} ({self.host or 'not connected'})"

    def save(self, *args, **kwargs):
        if not self.install_token:
            import secrets
            self.install_token = secrets.token_urlsafe(32)
        super().save(*args, **kwargs)

    def set_password(self, raw: str) -> None:
        self.api_password = encrypt(raw) if raw else ""

    def set_tunnel_private_key(self, raw: str) -> None:
        self.tunnel_private_key = encrypt(raw) if raw else ""

    def get_tunnel_private_key(self) -> str:
        return decrypt(self.tunnel_private_key)

    def get_password(self) -> str:
        return decrypt(self.api_password)

    def clean(self):
        super().clean()
        if self.latitude is not None and not (-90 <= float(self.latitude) <= 90):
            raise ValidationError({"latitude": "Latitude must be between -90 and 90."})
        if self.longitude is not None and not (-180 <= float(self.longitude) <= 180):
            raise ValidationError({"longitude": "Longitude must be between -180 and 180."})

    @property
    def ram_label(self) -> str:
        if not self.ram_total_mb:
            return "-"
        return f"{self.ram_used_mb} / {self.ram_total_mb} MB"

    @property
    def wan_traffic_label(self) -> str:
        total = (self.wan_rx_bytes or 0) + (self.wan_tx_bytes or 0)
        if total <= 0:
            return "-"
        if total >= 1024 ** 3:
            return f"{total / (1024 ** 3):.2f} GB"
        if total >= 1024 ** 2:
            return f"{total / (1024 ** 2):.1f} MB"
        return f"{total / 1024:.0f} KB"

    @property
    def health_state(self) -> str:
        """One health answer for every panel page.

        ``status`` is the onboarding state (waiting, installed, disabled);
        ``last_status`` is what the latest probe returned. Reading both in the
        templates produced contradictory badges, so they are combined here.
        """
        if self.is_suspended:
            return "suspended"
        if not self.enabled or self.status == "disabled":
            return "disabled"
        if self.status == "pending":
            return "pending"
        if self.last_status == "online":
            return "online"
        if self.last_status or self.status == "error":
            return "offline"
        return "unchecked"

    @property
    def health_label(self) -> str:
        return {
            "suspended": "Suspended",
            "disabled": "Disabled",
            "pending": "Waiting for install",
            "online": "Online",
            "offline": "Last check failed",
            "unchecked": "Not checked",
        }[self.health_state]

    @property
    def health_badge_class(self) -> str:
        return {
            "suspended": "badge--off",
            "disabled": "badge--off",
            "pending": "badge--warn",
            "online": "badge--ok",
            "offline": "badge--danger",
            "unchecked": "badge--off",
        }[self.health_state]

    @property
    def health_description(self) -> str:
        if self.health_state == "suspended":
            return self.maintenance_notice or "Router is suspended for maintenance. Customer logins are blocked."
        if self.health_state == "pending":
            return "Waiting for the install script to run on the router."
        if self.health_state == "disabled":
            return "This router is disabled, so Pingota does not check or use it."
        if self.health_state == "offline":
            return "The last check failed. Open the event log at the bottom for details."
        if self.health_state == "unchecked":
            return "Installed, but health has not been sampled yet."
        details = []
        if self.routeros_version:
            details.append(f"RouterOS {self.routeros_version}")
        if self.board_name:
            details.append(self.board_name)
        return " · ".join(["Connected", *details])


class PaystackConfig(UUIDModel):
    """Paystack merchant credentials, one per ISP.

    An ISP can point at the platform account (leave blank) or bring its own
    subaccount so card and mobile-money settlements reach them directly.
    """

    isp = models.OneToOneField(Isp, on_delete=models.CASCADE, related_name="paystack")
    secret_key = models.CharField(max_length=512, blank=True)  # encrypted
    public_key = models.CharField(max_length=255, blank=True)
    subaccount_code = models.CharField(max_length=60, blank=True)
    webhook_secret = models.CharField(max_length=512, blank=True)  # encrypted, whsec_...
    enabled = models.BooleanField(default=False)

    def set_secret(self, raw: str) -> None:
        self.secret_key = encrypt(raw) if raw else ""

    def get_secret(self) -> str:
        return decrypt(self.secret_key)

    def set_webhook_secret(self, raw: str) -> None:
        self.webhook_secret = encrypt(raw) if raw else ""

    def get_webhook_secret(self) -> str:
        return decrypt(self.webhook_secret)


class MpesaConfig(UUIDModel):
    """Safaricom Daraja credentials so payments land in the ISP's own till."""

    isp = models.OneToOneField(Isp, on_delete=models.CASCADE, related_name="mpesa")
    # All four credentials are encrypted: Safaricom treats key+secret as one
    # credential pair, and a shortcode reveals which till an attacker should
    # target.
    shortcode = models.CharField(max_length=512, blank=True)  # encrypted
    consumer_key = models.CharField(max_length=512, blank=True)  # encrypted
    consumer_secret = models.CharField(max_length=512, blank=True)  # encrypted
    passkey = models.CharField(max_length=512, blank=True)  # encrypted
    enabled = models.BooleanField(default=False)

    def set_secret(self, raw: str) -> None:
        self.consumer_secret = encrypt(raw) if raw else ""

    def get_secret(self) -> str:
        return decrypt(self.consumer_secret)

    def set_consumer_key(self, raw: str) -> None:
        self.consumer_key = encrypt(raw) if raw else ""

    def get_consumer_key(self) -> str:
        return decrypt(self.consumer_key)

    def set_shortcode(self, raw: str) -> None:
        self.shortcode = encrypt(raw) if raw else ""

    def get_shortcode(self) -> str:
        return decrypt(self.shortcode)

    def set_passkey(self, raw: str) -> None:
        self.passkey = encrypt(raw) if raw else ""

    def get_passkey(self) -> str:
        return decrypt(self.passkey)


class SubscriptionPlan(UUIDModel):
    """What the ISP pays Pingota for hosting. Billed by Paystack too."""

    INTERVAL = [("monthly", "Monthly"), ("yearly", "Yearly")]

    code = models.SlugField(max_length=40, unique=True)
    name = models.CharField(max_length=60)
    monthly_price = models.DecimalField(max_digits=10, decimal_places=2, default=Decimal("0"))
    interval = models.CharField(max_length=10, choices=INTERVAL, default="monthly")
    max_routers = models.IntegerField(default=1)
    max_active_users = models.IntegerField(default=0, help_text="0 means unlimited")
    features = models.JSONField(default=list, blank=True)

    def __str__(self):
        return self.name

    @property
    def period_days(self) -> int:
        """Days added by one payment. Kept here so billing cannot drift from the row."""
        return 365 if self.interval == "yearly" else 30


class AuditLog(UUIDModel):
    """Immutable audit trail for destructive & privileged operator actions."""

    isp = models.ForeignKey(Isp, on_delete=models.CASCADE, related_name="audit_logs")
    actor = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name="audit_logs",
    )
    router = models.ForeignKey(
        Router,
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name="audit_logs",
    )
    action = models.CharField(max_length=80, db_index=True)
    target = models.CharField(max_length=120, blank=True)
    detail = models.TextField(blank=True)
    ip_address = models.CharField(max_length=45, blank=True)
    created_at = models.DateTimeField(auto_now_add=True, db_index=True)

    class Meta:
        ordering = ["-created_at"]

    def __str__(self):
        return f"{self.action} · {self.target or self.isp_id}"


class PlatformAuditLog(UUIDModel):
    """Platform-wide decisions that do not belong to one tenant (price, AI switch)."""

    actor = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name="platform_audit_logs",
    )
    action = models.CharField(max_length=80, db_index=True)
    target = models.CharField(max_length=120, blank=True)
    detail = models.TextField(blank=True)
    ip_address = models.CharField(max_length=45, blank=True)
    created_at = models.DateTimeField(auto_now_add=True, db_index=True)

    class Meta:
        ordering = ["-created_at"]

    def __str__(self):
        return f"{self.action} · {self.target or 'platform'}"


class RouterAction(UUIDModel):
    """Tracked background action dispatched to a MikroTik router."""

    STATUS = [
        ("pending", "Pending"),
        ("running", "Running"),
        ("success", "Success"),
        ("failed", "Failed"),
    ]
    ACTIONS = [
        ("enable_hotspot", "Enable hotspot"),
        ("disable_hotspot", "Disable hotspot"),
        ("kick_all", "Kick all users"),
        ("reboot", "Reboot router"),
        ("suspend", "Suspend router"),
        ("unsuspend", "Unsuspend router"),
        ("refetch_login", "Refetch portal login.html"),
        ("firmware_update", "Update RouterOS firmware"),
        ("config_push", "Push config template"),
        ("config_rollback", "Rollback config"),
    ]

    isp = models.ForeignKey(Isp, on_delete=models.CASCADE, related_name="router_actions")
    router = models.ForeignKey(Router, on_delete=models.CASCADE, related_name="actions")
    actor = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name="router_actions",
    )
    action = models.CharField(max_length=32, choices=ACTIONS)
    payload = models.JSONField(default=dict, blank=True)
    status = models.CharField(max_length=16, choices=STATUS, default="pending", db_index=True)
    attempts = models.IntegerField(default=0)
    result_message = models.CharField(max_length=400, blank=True)
    created_at = models.DateTimeField(auto_now_add=True, db_index=True)
    finished_at = models.DateTimeField(null=True, blank=True)

    class Meta:
        ordering = ["-created_at"]

    def __str__(self):
        return f"{self.router.name}: {self.action} ({self.status})"


class NotificationPolicy(UUIDModel):
    """Per-ISP overrides for the shared notification budget.

    Blank fields mean "use the settings default". The global hourly cap and
    the per-recipient cap normally stay platform-wide; an ISP may only raise
    or lower its own daily caps here (and, for broken setups, its recipient
    cap for mail triggered by this ISP).
    """

    isp = models.OneToOneField(Isp, on_delete=models.CASCADE, related_name="notification_policy")
    daily_limit = models.PositiveIntegerField(null=True, blank=True)
    own_provider_daily_limit = models.PositiveIntegerField(null=True, blank=True)
    recipient_daily_limit = models.PositiveIntegerField(null=True, blank=True)
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    def __str__(self):
        return f"{self.isp.name} · notification policy"


class NotificationLog(UUIDModel):
    """One row per budget decision side effect: a send, a block, or a warning.

    Only the recipient hash is stored — never the address, phone, or body.
    """

    CHANNELS = [("email", "Email"), ("sms", "SMS")]
    CLASSES = [("critical", "Critical"), ("normal", "Normal"), ("bulk", "Bulk")]
    STATUSES = [
        ("sent", "Sent"),
        ("blocked", "Blocked"),
        ("failed", "Failed"),
        ("warning", "Warning"),
    ]

    isp = models.ForeignKey(
        Isp, on_delete=models.SET_NULL, null=True, blank=True, related_name="notification_logs"
    )
    channel = models.CharField(max_length=12, choices=CHANNELS, default="email", db_index=True)
    classification = models.CharField(max_length=16, choices=CLASSES, default="normal", db_index=True)
    recipient_hash = models.CharField(max_length=64, db_index=True)
    status = models.CharField(max_length=12, choices=STATUSES, default="sent", db_index=True)
    scope = models.CharField(max_length=40, blank=True, db_index=True)
    reason = models.CharField(max_length=200, blank=True)
    provider = models.CharField(max_length=40, blank=True)
    created_at = models.DateTimeField(auto_now_add=True, db_index=True)

    class Meta:
        ordering = ["-created_at"]

    def __str__(self):
        return f"{self.channel} {self.classification} {self.status} ({self.scope or 'sent'})"


class EmailProviderConfig(UUIDModel):
    """An ISP's own email provider (SMTP or Brevo), opt-in per ISP.

    Secrets are Fernet-encrypted and never rendered or logged. The provider
    can only be enabled after a successful test send and after the operator
    opens a confirmation link sent to the from address; changing any
    credential resets both proofs.
    """

    PROVIDERS = [("smtp", "SMTP"), ("brevo", "Brevo")]
    TLS_MODES = [("starttls", "STARTTLS"), ("ssl", "SSL/TLS"), ("none", "No encryption")]

    isp = models.OneToOneField(Isp, on_delete=models.CASCADE, related_name="email_provider")
    provider = models.CharField(max_length=16, choices=PROVIDERS, default="smtp")
    enabled = models.BooleanField(default=False)
    healthy = models.BooleanField(default=True)
    fallback_to_platform = models.BooleanField(
        default=False,
        help_text="When on, mail falls back to the platform provider if this provider fails.",
    )

    smtp_host = models.CharField(max_length=255, blank=True)
    smtp_port = models.IntegerField(default=587)
    tls_mode = models.CharField(max_length=16, choices=TLS_MODES, default="starttls")
    username = models.CharField(max_length=255, blank=True)
    password = models.CharField(max_length=1024, blank=True)  # encrypted
    api_key = models.CharField(max_length=1024, blank=True)  # encrypted (Brevo)

    from_email = models.EmailField(blank=True)
    daily_limit = models.PositiveIntegerField(
        null=True,
        blank=True,
        help_text="Daily cap for mail through this provider. Blank uses the settings default.",
    )

    last_tested_at = models.DateTimeField(null=True, blank=True)
    last_test_ok = models.BooleanField(default=False)
    last_success_at = models.DateTimeField(null=True, blank=True)
    last_error = models.CharField(max_length=300, blank=True)
    last_error_at = models.DateTimeField(null=True, blank=True)
    unhealthy_alerted_at = models.DateTimeField(null=True, blank=True)

    ownership_token_hash = models.CharField(max_length=64, blank=True)
    ownership_token_expires_at = models.DateTimeField(null=True, blank=True)
    ownership_confirmed_at = models.DateTimeField(null=True, blank=True)

    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    def __str__(self):
        return f"{self.isp.name} · {self.get_provider_display()} email"

    def set_password(self, raw: str) -> None:
        self.password = encrypt(raw) if raw else ""

    def get_password(self) -> str:
        return decrypt(self.password)

    def set_api_key(self, raw: str) -> None:
        self.api_key = encrypt(raw) if raw else ""

    def get_api_key(self) -> str:
        return decrypt(self.api_key)

    @property
    def ownership_confirmed(self) -> bool:
        return self.ownership_confirmed_at is not None

    @property
    def can_enable(self) -> bool:
        return bool(self.last_test_ok and self.ownership_confirmed)

    @property
    def status_label(self) -> str:
        if not self.enabled:
            return "Off"
        if not self.healthy:
            return "Unhealthy"
        return "On"


class RouterConfigBackup(UUIDModel):
    """Timestamped config snapshot exported before a whitelisted remote config push."""

    isp = models.ForeignKey(Isp, on_delete=models.CASCADE, related_name="router_backups")
    router = models.ForeignKey(Router, on_delete=models.CASCADE, related_name="config_backups")
    actor = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name="router_backups",
    )
    template_key = models.CharField(max_length=60)
    snapshot_json = models.JSONField(default=dict)
    created_at = models.DateTimeField(auto_now_add=True, db_index=True)
    restored_at = models.DateTimeField(null=True, blank=True)

    class Meta:
        ordering = ["-created_at"]

    def __str__(self):
        return f"{self.router.name} · {self.template_key} @ {self.created_at:%Y-%m-%d %H:%M}"
