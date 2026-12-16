from django.urls import include, path
from django.views.generic import RedirectView

from apps.core import views

urlpatterns = [
    path("", views.ops_dashboard, name="ops_dashboard"),
    path("staff/", views.staff_directory, name="staff_directory"),
    path("staff/create/", views.staff_create, name="staff_create"),
    path("staff/<int:user_id>/edit/", views.staff_edit, name="staff_edit"),
    path("staff/<int:user_id>/reset-password/", views.staff_reset_password, name="staff_reset_password"),
    path("staff/<int:user_id>/toggle-active/", views.staff_toggle_active, name="staff_toggle_active"),
    path("account/password/", views.account_password_change, name="account_password_change"),
    path("settings/vehicle-models/", include("apps.hack_ups.settings_urls")),
    path("settings/slack/", include("apps.check_ins.settings_urls")),
    path("settings/curb/", include("apps.driver_requests.settings_urls")),
    path("settings/justcall/", include("apps.sms.settings_urls")),
    path("settings/tif/", include("apps.tif.settings_urls")),
    path("settings/crm/", include("apps.crm.settings_urls")),
    path("settings/", include("apps.notifications.urls")),
    path("contracts/", include("apps.contracts.urls")),
    path("driver-audit/", include("apps.driver_audit.urls")),
    path("savings/", include("apps.savings.urls")),
    path("hack-ups/", include("apps.hack_ups.urls")),
    path("balances/", include("apps.balances.urls")),
    path("check-ins/", include("apps.check_ins.urls")),
    path("add-remove-drivers/", include("apps.driver_requests.urls")),
    path("driver-requests/", RedirectView.as_view(url="/ops/add-remove-drivers/", query_string=True)),
    path("crm/", include("apps.crm.urls")),
    path("sms/", include("apps.sms.urls")),
    path("tif/", include("apps.tif.urls")),
    path("finance/csuite/", include("apps.csuite.urls")),
    path("", include("apps.insurance.urls")),
]
