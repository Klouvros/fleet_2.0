from django.contrib import admin
from django.contrib.auth import views as auth_views
from django.urls import include, path
from django.views.generic import RedirectView

from apps.core import views as core_views
from apps.crm import lead_views as crm_lead_views
from apps.sms import views as sms_views

urlpatterns = [
    path("", RedirectView.as_view(url="/ops/", permanent=False), name="root"),
    path("healthz/", core_views.healthz, name="healthz"),
    path("manifest.webmanifest", core_views.pwa_manifest, name="pwa_manifest"),
    path("sw.js", core_views.pwa_service_worker, name="pwa_service_worker"),
    path("apply/", crm_lead_views.public_lead_apply, name="public_lead_apply"),
    path("api/voice/after-hours/", include("apps.after_hours.api_urls")),
    path("api/insurance/", include("apps.insurance.api_urls")),
    path("api/crm/", include("apps.crm.api_urls")),
    path(
        "sms-media/<uuid:token>/",
        sms_views.sms_media_public_view,
        name="sms_media_public",
    ),
    path(
        "login/",
        auth_views.LoginView.as_view(
            template_name="registration/login.html",
            redirect_authenticated_user=False,
        ),
        name="login",
    ),
    path("logout/", auth_views.LogoutView.as_view(), name="logout"),
    path("ops/", include("apps.core.urls")),
    path("admin/", admin.site.urls),
]
