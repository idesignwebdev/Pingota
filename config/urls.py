from django.contrib import admin
from django.contrib.auth import views as auth_views
from django.urls import include, path, reverse_lazy
from django.views.generic import RedirectView, TemplateView

from apps.web import marketing_views, onboarding_views, signup_views
from apps.web import public_support_views
from apps.web.auth_views import (
    PanelLoginView,
    PanelLogoutView,
    password_reset,
    password_reset_confirm,
)

admin.site.site_header = "Pingota"
admin.site.site_title = "Pingota admin"
admin.site.index_title = "Platform administration"

health_view = TemplateView.as_view(template_name="healthz.txt")

urlpatterns = [
    # Marketing site
    path("", TemplateView.as_view(template_name="marketing/home.html"), name="home"),
    path("pricing/", marketing_views.pricing, name="pricing"),
    path("docs/", TemplateView.as_view(template_name="marketing/docs.html"), name="docs"),
    path("support/", public_support_views.support_page, name="public_support"),
    path("support/message/", public_support_views.enquiry_submit, name="public_enquiry"),
    path(
        "support/quick-help/",
        public_support_views.public_assistant_send,
        name="public_assistant",
    ),
    path("signup/", signup_views.signup, name="signup"),
    path("signup/resend/", signup_views.resend, name="signup_resend"),
    # The link in the confirmation email. Short and top-level so a phone mail
    # client does not wrap it onto a second line. The user id is ``str``, not
    # ``uuid``: MongoDB gives Django's User an ObjectId primary key.
    path("confirm/<str:user_id>/<str:token>/", signup_views.confirm, name="signup_confirm"),
    path(
        "signup/done/",
        RedirectView.as_view(pattern_name="signup", permanent=False),
    ),
    path("signup/<uuid:request_id>/approve/", signup_views.approve, name="signup_approve"),
    # Router call-home after its install script runs (no session, token auth).
    path("routers/<str:token>/report/", onboarding_views.router_report, name="router_report"),
    # Captive portal (served by MikroTik or the hotspot itself)
    path("portal/", include("apps.web.portal_urls")),
    # Operator panel
    path("admin/login/", PanelLoginView.as_view(), name="login"),
    path("admin/password-reset/", password_reset, name="password_reset"),
    path(
        "admin/password-reset/<str:uidb64>/<str:token>/",
        password_reset_confirm,
        name="password_reset_confirm",
    ),

    path("admin/logout/", PanelLogoutView.as_view(), name="logout"),
    path(
        "admin/password-change/",
        auth_views.PasswordChangeView.as_view(
            template_name="admin/password_change.html",
            success_url=reverse_lazy("password_change_done"),
        ),
        name="password_change",
    ),
    path(
        "admin/password-change/done/",
        auth_views.PasswordChangeDoneView.as_view(template_name="admin/password_change_done.html"),
        name="password_change_done",
    ),
    path("", include("apps.web.admin_urls")),
    path("platform/", include("apps.web.platform_urls")),
    path("payments/", include("apps.billing.urls")),
    path("healthz/", health_view, name="healthz"),
    # Hosting health checks use either spelling; both must answer 200.
    path("health", health_view, name="health"),
    path("health/", health_view),
    # Browsers still ask for /favicon.ico even when an SVG icon is declared.
    path(
        "favicon.ico",
        RedirectView.as_view(url="/static/favicon.svg", permanent=True),
        name="favicon",
    ),
    # Django's own admin kept for model-level support work.
    path("django-admin/", admin.site.urls),
]
