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
