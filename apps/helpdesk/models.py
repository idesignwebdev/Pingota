"""Support tickets between an ISP and the Pingota platform team."""
from django.conf import settings
from django.db import models

from core.models import UUIDModel


class Ticket(UUIDModel):
    CATEGORIES = [
        ("routers", "Routers and network"),
        ("packages", "Packages and vouchers"),
        ("payments", "Payments and M-Pesa"),
        ("sms", "SMS add-on"),
        ("account", "Account and team"),
        ("other", "Other"),
    ]
    STATUS = [
        ("open", "Open"),
        ("pending", "Waiting on you"),
        ("closed", "Closed"),
    ]
    PRIORITY = [
        ("low", "Low"),
        ("normal", "Normal"),
        ("high", "High"),
        ("urgent", "Urgent"),
    ]

    isp = models.ForeignKey("tenants.Isp", on_delete=models.CASCADE, related_name="tickets")
    requester = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name="support_tickets",
    )
    subject = models.CharField(max_length=160)
    category = models.CharField(max_length=16, choices=CATEGORIES, default="other")
    status = models.CharField(max_length=10, choices=STATUS, default="open", db_index=True)
    priority = models.CharField(max_length=10, choices=PRIORITY, default="normal")
    assigned_to = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name="assigned_tickets",
    )
    contact_phone = models.CharField(
        max_length=24,
        blank=True,
        help_text="Optional. Only used to send an SMS reply when the SMS add-on is active.",
    )
    share_phone = models.BooleanField(
        default=False,
        help_text="Allow the platform team to see customer phone numbers for this ticket.",
    )
    context = models.JSONField(default=dict, blank=True)
    transcript = models.TextField(blank=True)
    last_reply_at = models.DateTimeField(null=True, blank=True)
    last_viewed_by_tenant_at = models.DateTimeField(null=True, blank=True)
    last_viewed_by_platform_at = models.DateTimeField(null=True, blank=True)
    closed_at = models.DateTimeField(null=True, blank=True)
    created_at = models.DateTimeField(auto_now_add=True, db_index=True)
    updated_at = models.DateTimeField(auto_now=True, db_index=True)

    class Meta:
        ordering = ["-updated_at"]

    def __str__(self):
        return f"#{str(self.id)[:8]} {self.subject}"

    @property
    def tenant_unread(self) -> int:
        qs = self.messages.filter(author_type="platform", is_internal=False)
        if self.last_viewed_by_tenant_at:
            qs = qs.filter(created_at__gt=self.last_viewed_by_tenant_at)
        return qs.count()

    @property
    def platform_unread(self) -> int:
        qs = self.messages.filter(author_type="tenant")
        if self.last_viewed_by_platform_at:
            qs = qs.filter(created_at__gt=self.last_viewed_by_platform_at)
        return qs.count()


class TicketMessage(UUIDModel):
    TYPES = [
        ("tenant", "ISP"),
        ("platform", "Pingota"),
        ("system", "System"),
    ]

    ticket = models.ForeignKey(Ticket, on_delete=models.CASCADE, related_name="messages")
    author = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name="ticket_messages",
    )
    author_type = models.CharField(max_length=10, choices=TYPES)
    body = models.TextField(max_length=5000)
    is_internal = models.BooleanField(default=False)
    attachment = models.CharField(max_length=300, blank=True)
    attachment_name = models.CharField(max_length=200, blank=True)
    created_at = models.DateTimeField(auto_now_add=True, db_index=True)

    class Meta:
        ordering = ["created_at"]

    def __str__(self):
        return f"{self.author_type}: {self.body[:40]}"


class CannedReply(UUIDModel):
    title = models.CharField(max_length=80)
    body = models.TextField(max_length=2000)
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ["title"]

    def __str__(self):
        return self.title


class Enquiry(UUIDModel):
    """A pre-sales or general message from the public website."""

    STATUS = [
        ("new", "New"),
        ("handled", "Handled"),
        ("closed", "Closed"),
    ]

    name = models.CharField(max_length=120)
    email = models.EmailField(max_length=254)
    company = models.CharField(max_length=160, blank=True)
    phone = models.CharField(max_length=24, blank=True)
    message = models.TextField(max_length=3000)
    source = models.CharField(max_length=40, default="website")
    status = models.CharField(max_length=10, choices=STATUS, default="new", db_index=True)
    handled_by = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name="handled_enquiries",
    )
    handled_at = models.DateTimeField(null=True, blank=True)
    created_at = models.DateTimeField(auto_now_add=True, db_index=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        ordering = ["-created_at"]

    def __str__(self):
        return f"{self.name} <{self.email}>"


class SupportSession(UUIDModel):
    """A time-boxed, read-only platform view of one tenant panel."""

    isp = models.ForeignKey("tenants.Isp", on_delete=models.CASCADE, related_name="support_sessions")
    platform_user = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.CASCADE,
        related_name="support_view_sessions",
    )
    ticket = models.ForeignKey(
        Ticket,
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name="support_sessions",
    )
    reason = models.CharField(max_length=300)
    ticket_grants_phone = models.BooleanField(default=False)
    expires_at = models.DateTimeField(db_index=True)
    ended_at = models.DateTimeField(null=True, blank=True)
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ["-created_at"]

    def __str__(self):
        return f"{self.platform_user} viewing {self.isp.slug}"


class Announcement(UUIDModel):
    """A platform announcement shown in the ISP panel.

    Body text is plain text only: templates must escape it (no raw HTML).
    Delivery channel flags are per announcement; in-app is the panel
    banner/bell, email and SMS create AnnouncementDelivery rows.
    """

    TYPES = [
        ("info", "Information"),
        ("maintenance", "Maintenance"),
        ("incident", "Incident"),
        ("feature", "New feature"),
        ("billing", "Billing"),
    ]
    SEVERITIES = [
        ("normal", "Normal"),
        ("important", "Important"),
        ("critical", "Critical"),
    ]
    AUDIENCES = [
        ("all", "All ISPs"),
        ("selected", "Selected ISPs"),
        ("plan", "By plan"),
    ]
    STATUSES = [
        ("draft", "Draft"),
        ("scheduled", "Scheduled"),
        ("published", "Published"),
        ("archived", "Archived"),
    ]
    SEVERITY_RANK = {"critical": 0, "important": 1, "normal": 2}

    title = models.CharField(max_length=160)
    body = models.TextField(max_length=5000, help_text="Plain text only. Line breaks are kept; HTML is never rendered.")
    type = models.CharField(max_length=16, choices=TYPES, default="info", db_index=True)
    severity = models.CharField(max_length=16, choices=SEVERITIES, default="normal", db_index=True)
    audience_type = models.CharField(max_length=16, choices=AUDIENCES, default="all", db_index=True)
    audience_isps = models.ManyToManyField(
        "tenants.Isp", blank=True, related_name="targeted_announcements"
    )
    audience_plans = models.JSONField(default=list, blank=True, help_text="Plan codes when audience is by plan.")
    owners_only = models.BooleanField(
        default=False, help_text="When on, only ISP owners see this announcement."
    )
    starts_at = models.DateTimeField(null=True, blank=True, db_index=True)
    ends_at = models.DateTimeField(null=True, blank=True)
    pinned = models.BooleanField(default=False)
    dismissible = models.BooleanField(default=True)
    status = models.CharField(max_length=16, choices=STATUSES, default="draft", db_index=True)
    channel_in_app = models.BooleanField(default=True)
    channel_email = models.BooleanField(default=False)
    channel_sms = models.BooleanField(
        default=False,
        help_text="Send by SMS from the platform gateway at platform cost, one per ISP.",
    )
    created_by = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name="announcements",
    )
    created_at = models.DateTimeField(auto_now_add=True, db_index=True)
    updated_at = models.DateTimeField(auto_now=True)
    published_at = models.DateTimeField(null=True, blank=True)
    edited_at = models.DateTimeField(null=True, blank=True)
    deliveries_queued_at = models.DateTimeField(null=True, blank=True)

    class Meta:
        ordering = ["-created_at"]

    def __str__(self):
        return self.title

    @property
    def is_edited(self) -> bool:
        return self.edited_at is not None

    def effective_status(self, now=None) -> str:
        from django.utils import timezone

        current = now or timezone.now()
        if self.status == "draft":
            return "draft"
        if self.status == "archived":
            return "archived"
        if self.ends_at is not None and self.ends_at <= current:
            return "ended"
        if self.starts_at is not None and self.starts_at > current:
            return "scheduled"
        return "published"

    def is_active(self, now=None) -> bool:
        return self.effective_status(now) == "published"

    def targets_isp(self, isp) -> bool:
        if isp is None:
            return False
        if self.audience_type == "all":
            return True
        if self.audience_type == "selected":
            return self.audience_isps.filter(pk=isp.pk).exists()
        if self.audience_type == "plan":
            return isp.plan in (self.audience_plans or [])
        return False

    def audience_label(self) -> str:
        if self.audience_type == "all":
            suffix = " · owners only" if self.owners_only else ""
            return f"All ISPs{suffix}"
        if self.audience_type == "selected":
            count = self.audience_isps.count()
            suffix = " · owners only" if self.owners_only else ""
            return f"{count} selected ISP{'s' if count != 1 else ''}{suffix}"
        plans = ", ".join(self.audience_plans or []) or "no plan chosen"
        suffix = " · owners only" if self.owners_only else ""
        return f"Plan: {plans}{suffix}"


class AnnouncementRead(UUIDModel):
    announcement = models.ForeignKey(Announcement, on_delete=models.CASCADE, related_name="reads")
    isp = models.ForeignKey("tenants.Isp", on_delete=models.CASCADE, related_name="announcement_reads")
    user = models.ForeignKey(
        settings.AUTH_USER_MODEL, on_delete=models.CASCADE, related_name="announcement_reads"
    )
    read_at = models.DateTimeField(null=True, blank=True)
    dismissed_at = models.DateTimeField(null=True, blank=True)
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        unique_together = [("announcement", "user")]
        ordering = ["-created_at"]

    def __str__(self):
        return f"{self.user} · {self.announcement.title[:30]}"


class AnnouncementDelivery(UUIDModel):
    """One email/SMS send attempt per recipient, deduplicated by recipient."""

    CHANNELS = [("email", "Email"), ("sms", "SMS")]
    STATUSES = [
        ("queued", "Queued"),
        ("sent", "Sent"),
        ("failed", "Failed"),
        ("skipped", "Skipped"),
    ]

    announcement = models.ForeignKey(Announcement, on_delete=models.CASCADE, related_name="deliveries")
    isp = models.ForeignKey(
        "tenants.Isp", on_delete=models.SET_NULL, null=True, blank=True, related_name="announcement_deliveries"
    )
    user = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name="announcement_deliveries",
    )
    channel = models.CharField(max_length=12, choices=CHANNELS, db_index=True)
    recipient = models.CharField(max_length=254)
    status = models.CharField(max_length=12, choices=STATUSES, default="queued", db_index=True)
    error = models.CharField(max_length=300, blank=True)
    attempts = models.IntegerField(default=0)
    created_at = models.DateTimeField(auto_now_add=True, db_index=True)
    updated_at = models.DateTimeField(auto_now=True)
    sent_at = models.DateTimeField(null=True, blank=True)

    class Meta:
        unique_together = [("announcement", "channel", "recipient")]
        ordering = ["created_at"]

    def __str__(self):
        return f"{self.channel} to {self.recipient} ({self.status})"
