"""Platform admin for assistant conversations and controls."""
from django.contrib import admin

from .models import AIFeedback, AIConversation, AIMessage, AIPolicy, AISetting, AIToolCall


class AIMessageInline(admin.TabularInline):
    model = AIMessage
    extra = 0
    fields = ("role", "body", "tokens", "model", "prompt_version", "created_at")
    readonly_fields = fields
    can_delete = False


@admin.register(AISetting)
class AISettingAdmin(admin.ModelAdmin):
    list_display = ("enabled", "updated_at")


@admin.register(AIPolicy)
class AIPolicyAdmin(admin.ModelAdmin):
    list_display = ("isp", "enabled", "daily_token_budget", "retention_days", "updated_at")
    list_filter = ("enabled",)
    search_fields = ("isp__name", "isp__slug")


@admin.register(AIConversation)
class AIConversationAdmin(admin.ModelAdmin):
    list_display = ("isp", "user", "title", "tokens_used", "updated_at")
    list_filter = ("isp",)
    search_fields = ("isp__name", "user__username", "title")
    readonly_fields = ("id", "tokens_used", "created_at", "updated_at")
    inlines = [AIMessageInline]


@admin.register(AIToolCall)
class AIToolCallAdmin(admin.ModelAdmin):
    list_display = ("isp", "tool", "user", "created_at")
    list_filter = ("tool", "isp")
    search_fields = ("isp__name", "tool", "result_summary")
    readonly_fields = tuple(field.name for field in AIToolCall._meta.fields)


@admin.register(AIFeedback)
class AIFeedbackAdmin(admin.ModelAdmin):
    list_display = ("message", "rating", "created_at")
    list_filter = ("rating",)
    readonly_fields = ("created_at",)
