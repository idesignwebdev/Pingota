from django.urls import path

from apps.web import (
    platform_ai_views,
    platform_enquiry_views,
    platform_support_views,
    platform_views,
)

app_name = "platform"

urlpatterns = [
    path("sms/", platform_views.sms_overview, name="sms"),
    path("sms/price/", platform_views.sms_price, name="sms_price"),
    path("sms/<uuid:isp_id>/action/", platform_views.sms_tenant_action, name="sms_tenant_action"),
    path("sms/<uuid:isp_id>/wallet/", platform_views.sms_wallet_adjust, name="sms_wallet_adjust"),
    path("support/", platform_support_views.support_inbox, name="support"),
    path("support/exit/", platform_support_views.support_exit_view, name="support_exit"),
    path(
        "support/attachment/<uuid:message_id>/",
        platform_support_views.support_attachment,
        name="support_attachment",
    ),
    path(
        "support/<uuid:ticket_id>/reply/",
        platform_support_views.support_reply,
        name="support_reply",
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
    path(
        "enquiries/<uuid:enquiry_id>/status/",
        platform_enquiry_views.enquiry_update,
        name="enquiry_status",
    ),
    path("ai/", platform_ai_views.ai_overview, name="ai"),
    path("ai/global/", platform_ai_views.ai_global_toggle, name="ai_global"),
    path("ai/<uuid:isp_id>/toggle/", platform_ai_views.ai_tenant_toggle, name="ai_tenant_toggle"),
    path("ai/<uuid:isp_id>/policy/", platform_ai_views.ai_policy_save, name="ai_policy_save"),
]
