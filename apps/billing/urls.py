from django.urls import path

from apps.billing import views

app_name = "payments"

urlpatterns = [
    path("webhook/paystack/", views.paystack_webhook, name="paystack_webhook"),
    path("webhook/paystack/<slug:isp_slug>/", views.paystack_webhook, name="paystack_webhook_isp"),
    path("mpesa/callback/<slug:isp_slug>/", views.mpesa_callback, name="mpesa_callback"),
    path("mpesa/callback/<slug:isp_slug>/<str:token>/", views.mpesa_callback, name="mpesa_callback_token"),
    path(
        "wallet/mpesa/callback/<str:reference>/<str:token>/",
        views.wallet_mpesa_callback,
        name="wallet_mpesa_callback",
    ),
    # SMS add-on top-ups settle to the platform account, like plan payments.
    path("wallet/webhook/paystack/", views.wallet_paystack_webhook, name="wallet_paystack_webhook"),
    path("wallet/callback/", views.wallet_paystack_return, name="wallet_paystack_return"),
    path("callback/", views.checkout_return, name="checkout_return"),
    # Hosting-plan payments use the platform account, not a tenant's keys.
    path("plan/webhook/paystack/", views.plan_paystack_webhook, name="plan_paystack_webhook"),
    path(
        "plan/mpesa/callback/<str:reference>/",
        views.plan_mpesa_callback,
        name="plan_mpesa_callback",
    ),
    path("plan/callback/", views.plan_checkout_return, name="plan_checkout_return"),
]
