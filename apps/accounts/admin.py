"""Platform-owner screens for ISP signup requests."""
from django.contrib import admin, messages
from django.contrib.admin.utils import unquote
from django.contrib.auth import get_user_model
from django.contrib.auth.admin import UserAdmin as BaseUserAdmin

from apps.accounts import verification

from .models import SignupRequest
from .services import SignupError, approve_signup


class OperatorUserAdmin(BaseUserAdmin):
    """Admin password changes also close the email-confirmation gate.

    A staff member setting a password has already decided the login may be
    used; leaving the account unconfirmed would make the reset look broken.
    """

    def user_change_password(self, request, id, form_url=""):
        response = super().user_change_password(request, id, form_url=form_url)
        if request.method == "POST" and response.status_code in (301, 302):
            user = get_user_model().objects.filter(pk=unquote(id)).first()
            if user is not None:
                verification.mark_verified(user)
        return response


try:
    admin.site.unregister(get_user_model())
except admin.sites.NotRegistered:
    pass
admin.site.register(get_user_model(), OperatorUserAdmin)


@admin.register(SignupRequest)
class SignupRequestAdmin(admin.ModelAdmin):
    list_display = ("business_name", "email", "phone", "routers", "status", "created_at")
    list_filter = ("status",)
    search_fields = ("business_name", "email", "phone", "county")
    readonly_fields = ("status", "created_at")
    actions = ["approve_selected"]

    @admin.action(description="Approve selected signup requests")
    def approve_selected(self, request, queryset):
        for signup in queryset.filter(status="pending"):
            try:
                isp, created, password = approve_signup(signup)
            except SignupError as exc:
                self.message_user(
                    request,
                    f"{signup.business_name}: {exc}",
                    messages.ERROR,
                )
                continue
            summary = f"{isp.name} created at /portal/{isp.slug}/."
            if created:
                summary += f" Temporary password for {signup.email}: {password}"
            else:
                summary += f" {signup.email} already had a login."
            self.message_user(request, summary, messages.SUCCESS)
