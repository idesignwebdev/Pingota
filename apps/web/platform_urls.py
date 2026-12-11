from django.urls import path

from apps.web import (
    platform_ai_views,
    platform_announcement_views,
    platform_console_views,
    platform_enquiry_views,
    platform_support_views,
    platform_views,
)

app_name = "platform"

urlpatterns = [
    path("", platform_console_views.dashboard, name="dashboard"),
    # ISPs
    path("isps/", platform_console_views.isp_list, name="isps"),
    path("isps/<uuid:isp_id>/", platform_console_views.isp_detail, name="isp_detail"),
    path("isps/<uuid:isp_id>/suspend/", platform_console_views.isp_suspend, name="isp_suspend"),
    path("isps/<uuid:isp_id>/addon/", platform_console_views.isp_addon_action, name="isp_addon_action"),
    path("isps/<uuid:isp_id>/wallet/", platform_console_views.isp_wallet_adjust, name="isp_wallet_adjust"),
    path("isps/<uuid:isp_id>/password-reset/", platform_console_views.isp_password_reset, name="isp_password_reset"),
    path("isps/<uuid:isp_id>/view-as/", platform_console_views.isp_view_as, name="isp_view_as"),
    # Add-ons and SMS
    path("addons/", platform_console_views.addons_page, name="addons"),
    path("addons/<uuid:addon_id>/price/", platform_console_views.addon_price, name="addon_price"),
    path("sms/", platform_views.sms_overview, name="sms"),
    path("sms/price/", platform_views.sms_price, name="sms_price"),
    path("sms/platform-provider/", platform_views.sms_platform_provider_save, name="sms_platform_provider"),
    path(
        "sms/platform-provider/test/",
        platform_views.sms_platform_provider_test,
        name="sms_platform_provider_test",
    ),
    path("sms/<uuid:isp_id>/action/", platform_views.sms_tenant_action, name="sms_tenant_action"),
    path("sms/<uuid:isp_id>/wallet/", platform_views.sms_wallet_adjust, name="sms_wallet_adjust"),
    path("sms/logs/", platform_console_views.sms_logs, name="sms_logs"),
    path("sms/logs/<uuid:log_id>/retry/", platform_console_views.sms_log_retry, name="sms_log_retry"),
    path("wallets/", platform_console_views.wallets_page, name="wallets"),
    path("providers/", platform_console_views.providers_page, name="providers"),
    path("providers/<uuid:config_id>/toggle/", platform_console_views.provider_toggle, name="provider_toggle"),
    # Health, payments, users, audit
    path("health/", platform_console_views.health_page, name="health"),
    path("notifications/", platform_console_views.notifications_page, name="notifications"),
    path("payments/", platform_console_views.payments_page, name="payments"),
    path("users/", platform_console_views.users_page, name="users"),
    # Auth users carry ObjectId keys on MongoDB, so these stay <str:>.
    path("users/<str:user_id>/role/", platform_console_views.user_role_save, name="user_role"),
    path("users/<str:user_id>/active/", platform_console_views.user_active_toggle, name="user_active"),
    path("users/<str:user_id>/password-reset/", platform_console_views.user_password_reset, name="user_password_reset"),
    path("users/signups/<uuid:signup_id>/approve/", platform_console_views.signup_approve, name="signup_approve"),
    path("audit/", platform_console_views.audit_page, name="audit"),
    # Support
    path("support/", platform_support_views.support_inbox, name="support"),
    path("support/exit/", platform_support_views.support_exit_view, name="support_exit"),
    path(
        "support/attachment/<uuid:message_id>/",
        platform_support_views.support_attachment,
        name="support_attachment",
    ),
    path(
        "support/<uuid:ticket_id>/",
        platform_support_views.support_ticket,
        name="support_ticket",
    ),
    path(
        "support/<uuid:ticket_id>/reply/",
        platform_support_views.support_reply,
        name="support_reply",
    ),
    path(
        "support/<uuid:ticket_id>/poll/",
        platform_support_views.support_poll,
        name="support_poll",
    ),
    path(
        "support/<uuid:ticket_id>/typing/",
        platform_support_views.support_typing,
        name="support_typing",
    ),
    path(
        "support/<uuid:ticket_id>/update/",
        platform_support_views.support_update,
        name="support_update",
    ),
    path(
        "support/<uuid:ticket_id>/assign/",
        platform_support_views.support_assign,
        name="support_assign",
    ),
    path(
        "support/<uuid:ticket_id>/close/",
        platform_support_views.support_close,
        name="support_close",
    ),
    path(
        "support/<uuid:ticket_id>/reopen/",
        platform_support_views.support_reopen,
        name="support_reopen",
    ),
    path(
        "support/<uuid:ticket_id>/phone-access/",
        platform_support_views.support_phone_access,
        name="support_phone_access",
    ),
    path(
        "support/<uuid:ticket_id>/view-as/",
        platform_support_views.support_view_as,
        name="support_view_as",
    ),
    path("support/canned/add/", platform_support_views.support_canned_create, name="support_canned_create"),
    path("enquiries/", platform_enquiry_views.enquiry_inbox, name="enquiries"),
    # Announcements
    path("announcements/", platform_announcement_views.announcement_list, name="announcements"),
    path("announcements/new/", platform_announcement_views.announcement_new, name="announcement_new"),
    path("announcements/create/", platform_announcement_views.announcement_create, name="announcement_create"),
    path("announcements/<uuid:announcement_id>/edit/", platform_announcement_views.announcement_edit, name="announcement_edit"),
    path("announcements/<uuid:announcement_id>/update/", platform_announcement_views.announcement_update, name="announcement_update"),
    path("announcements/<uuid:announcement_id>/action/", platform_announcement_views.announcement_action, name="announcement_action"),
    path(
        "enquiries/<uuid:enquiry_id>/status/",
        platform_enquiry_views.enquiry_update,
        name="enquiry_status",
    ),
    # AI quick help
    path("ai/", platform_ai_views.ai_overview, name="ai"),
    path("ai/global/", platform_ai_views.ai_global_toggle, name="ai_global"),
    path("ai/conversations/", platform_ai_views.ai_conversations, name="ai_conversations"),
    path("ai/conversations/<uuid:conversation_id>/", platform_ai_views.ai_conversation_detail, name="ai_conversation"),
    path("ai/feedback/", platform_ai_views.ai_feedback, name="ai_feedback"),
    path("ai/<uuid:isp_id>/toggle/", platform_ai_views.ai_tenant_toggle, name="ai_tenant_toggle"),
    path("ai/<uuid:isp_id>/policy/", platform_ai_views.ai_policy_save, name="ai_policy_save"),
]
