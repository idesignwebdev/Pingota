"""Platform admin for tickets. Tenant-facing templates never include internals."""
from django.contrib import admin

from .models import CannedReply, Enquiry, SupportSession, Ticket, TicketMessage


class TicketMessageInline(admin.TabularInline):
    model = TicketMessage
    extra = 0
    fields = ("author_type", "author", "body", "is_internal", "attachment", "created_at")
    readonly_fields = ("created_at",)
    raw_id_fields = ("author",)


@admin.register(Ticket)
class TicketAdmin(admin.ModelAdmin):
    list_display = ("id", "isp", "subject", "category", "status", "assigned_to", "updated_at")
    list_filter = ("status", "category", "isp")
    search_fields = ("subject", "isp__name", "requester__username")
    readonly_fields = ("context", "transcript", "created_at", "updated_at", "closed_at")
    inlines = [TicketMessageInline]


@admin.register(CannedReply)
class CannedReplyAdmin(admin.ModelAdmin):
    list_display = ("title", "created_at")


@admin.register(SupportSession)
class SupportSessionAdmin(admin.ModelAdmin):
    list_display = ("isp", "platform_user", "reason", "expires_at", "ended_at", "created_at")
    readonly_fields = tuple(field.name for field in SupportSession._meta.fields)
    search_fields = ("isp__name", "platform_user__username", "reason")


@admin.register(Enquiry)
class EnquiryAdmin(admin.ModelAdmin):
    list_display = ("name", "email", "company", "status", "handled_by", "created_at")
    list_filter = ("status",)
    search_fields = ("name", "email", "company", "message")
    readonly_fields = ("created_at", "updated_at")

