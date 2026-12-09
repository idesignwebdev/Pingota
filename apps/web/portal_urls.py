from django.urls import path

from apps.web import chat_views, portal_views

app_name = "portal"

urlpatterns = [
    path("", portal_views.index, name="index"),  # uses PORTAL_SLUG
    path("<slug:isp_slug>/", portal_views.index, name="isp_index"),
    path("<slug:isp_slug>/packages/", portal_views.packages, name="packages"),
    path("<slug:isp_slug>/checkout/<uuid:package_id>/", portal_views.checkout, name="checkout"),
    path("<slug:isp_slug>/pay/<uuid:package_id>/", portal_views.checkout, name="checkout_short"),
    path("<slug:isp_slug>/status/<str:reference>/", portal_views.status, name="status"),
    path("<slug:isp_slug>/status/<str:reference>/state/", portal_views.status_state, name="status_state"),
    path("<slug:isp_slug>/pass/", portal_views.my_pass, name="my_pass"),
    path("<slug:isp_slug>/hotspot/login.html", portal_views.hotspot_login, name="hotspot_login"),
    path("<slug:isp_slug>/connect/<str:token>/", portal_views.hotspot_connect, name="hotspot_connect"),
    path("<slug:isp_slug>/voucher/", portal_views.redeem_voucher, name="redeem_voucher"),
    path("<slug:isp_slug>/voucher/state/<uuid:grant_id>/", portal_views.voucher_state, name="voucher_state"),
    path("<slug:isp_slug>/reconcile/", portal_views.reconcile, name="reconcile"),
    path("<slug:isp_slug>/pppoe/", portal_views.pppoe_checkout, name="pppoe"),
    # Support chat widget (works before login)
    path("<slug:isp_slug>/chat/init/", chat_views.chat_init, name="chat_init"),
    path("<slug:isp_slug>/chat/send/", chat_views.chat_send, name="chat_send"),
    path("<slug:isp_slug>/chat/poll/", chat_views.chat_poll, name="chat_poll"),
]
