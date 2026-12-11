"""Platform admin for add-on rows. Secrets are never form inputs."""
from django.contrib import admin

from .models import (
    Addon,
    PlatformSMSConfig,
    SMSLog,
    SMSProviderConfig,
    SMSTopup,
    TenantAddon,
    Wallet,
    WalletTransaction,
)

MASKED = "•" * 12


@admin.register(Addon)
class AddonAdmin(admin.ModelAdmin):
    list_display = ("name", "code", "price", "active")


@admin.register(TenantAddon)
class TenantAddonAdmin(admin.ModelAdmin):
    list_display = ("isp", "addon", "status", "mode", "comped", "expires_at", "daily_cap")
    list_filter = ("addon", "status", "mode", "comped")
    search_fields = ("isp__name", "isp__slug")
    actions = ["comp_addon", "disable_addon"]

    @admin.action(description="Comp selected add-ons")
    def comp_addon(self, request, queryset):
        count = queryset.update(status="active", comped=True, expires_at=None)
        self.message_user(request, f"Comped {count} add-on row(s).")

    @admin.action(description="Disable selected add-ons")
    def disable_addon(self, request, queryset):
        count = queryset.update(status="disabled")
        self.message_user(request, f"Disabled {count} add-on row(s).")


@admin.register(Wallet)
class WalletAdmin(admin.ModelAdmin):
    list_display = ("isp", "balance", "low_balance_threshold", "updated_at")
    readonly_fields = ("updated_at",)


@admin.register(WalletTransaction)
class WalletTransactionAdmin(admin.ModelAdmin):
    list_display = ("isp", "type", "amount", "balance_after", "reference", "created_at")
    list_filter = ("type",)
    search_fields = ("isp__name", "reference", "reason")
    readonly_fields = ("created_at",)


@admin.register(SMSProviderConfig)
class SMSProviderConfigAdmin(admin.ModelAdmin):
    list_display = ("isp", "provider", "username", "sender_id", "enabled", "key_state")
    exclude = ("api_key",)
    readonly_fields = ("key_state", "last_tested_at", "last_test_ok", "last_test_error")

    @admin.display(description="API key")
    def key_state(self, obj):
        return MASKED if obj.api_key else "not set"


@admin.register(PlatformSMSConfig)
class PlatformSMSConfigAdmin(admin.ModelAdmin):
    list_display = ("provider", "enabled", "sender_id", "key_state", "last_test_ok", "updated_at")
    exclude = ("api_key",)
    readonly_fields = ("key_state", "last_tested_at", "last_test_ok", "last_test_error", "updated_at")

    @admin.display(description="API key")
    def key_state(self, obj):
        return MASKED if obj.api_key else "not set"


@admin.register(SMSLog)
class SMSLogAdmin(admin.ModelAdmin):
    list_display = ("isp", "to", "purpose", "parts", "cost", "status", "provider", "created_at")
    list_filter = ("status", "mode", "purpose")
    search_fields = ("isp__name", "to", "provider_message_id")
    readonly_fields = tuple(field.name for field in SMSLog._meta.fields)


@admin.register(SMSTopup)
class SMSTopupAdmin(admin.ModelAdmin):
    list_display = ("isp", "reference", "provider", "amount", "status", "mpesa_receipt", "created_at")
    list_filter = ("status", "provider")
    search_fields = ("isp__name", "reference", "provider_reference", "mpesa_receipt", "phone")
    readonly_fields = ("reference", "callback_token", "raw_response", "created_at", "paid_at")
