"""AI quick-help conversations, tool audit rows, feedback, and tenant policy."""
from django.conf import settings
from django.db import models

from core.models import UUIDModel
from core.times import format_display


class AISetting(UUIDModel):
    """The platform-wide AI switch. Created on first use; one row is read."""

    enabled = models.BooleanField(default=True)
    updated_at = models.DateTimeField(auto_now=True)

    def __str__(self):
        return f"AI {'on' if self.enabled else 'off'}"


class AIPolicy(UUIDModel):
    isp = models.OneToOneField("tenants.Isp", on_delete=models.CASCADE, related_name="ai_policy")
    enabled = models.BooleanField(default=True)
    daily_token_budget = models.IntegerField(default=60000)
    retention_days = models.IntegerField(default=30)
    updated_at = models.DateTimeField(auto_now=True)

    def __str__(self):
        return f"{self.isp.name} AI policy"


class AIConversation(UUIDModel):
    isp = models.ForeignKey("tenants.Isp", on_delete=models.CASCADE, related_name="ai_conversations")
    user = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name="ai_conversations",
    )
    title = models.CharField(max_length=160, blank=True)
    tokens_used = models.IntegerField(default=0)
    created_at = models.DateTimeField(auto_now_add=True, db_index=True)
    updated_at = models.DateTimeField(auto_now=True, db_index=True)

    class Meta:
        ordering = ["-updated_at"]

    def __str__(self):
        label = self.title or format_display(self.created_at, "%Y-%m-%d %H:%M")
        return f"{self.isp.name}: {label}"


class AIMessage(UUIDModel):
    ROLE = [("user", "User"), ("assistant", "Assistant")]

    conversation = models.ForeignKey(AIConversation, on_delete=models.CASCADE, related_name="messages")
    role = models.CharField(max_length=10, choices=ROLE)
    body = models.TextField(max_length=8000)
    tokens = models.IntegerField(default=0)
    model = models.CharField(max_length=80, blank=True)
    prompt_version = models.CharField(max_length=40, blank=True)
    created_at = models.DateTimeField(auto_now_add=True, db_index=True)

    class Meta:
        ordering = ["created_at"]

    def __str__(self):
        return f"{self.role}: {self.body[:40]}"


class AIToolCall(UUIDModel):
    conversation = models.ForeignKey(AIConversation, on_delete=models.CASCADE, related_name="tool_calls")
    isp = models.ForeignKey("tenants.Isp", on_delete=models.CASCADE, related_name="ai_tool_calls")
    user = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name="ai_tool_calls",
    )
    tool = models.CharField(max_length=60)
    args = models.JSONField(default=dict, blank=True)
    result_summary = models.CharField(max_length=500, blank=True)
    created_at = models.DateTimeField(auto_now_add=True, db_index=True)

    class Meta:
        ordering = ["-created_at"]

    def __str__(self):
        return f"{self.tool} · {self.isp.name}"


class AIFeedback(UUIDModel):
    message = models.OneToOneField(AIMessage, on_delete=models.CASCADE, related_name="feedback")
    rating = models.CharField(max_length=8, choices=[("up", "Helpful"), ("down", "Not helpful")])
    created_at = models.DateTimeField(auto_now_add=True)
