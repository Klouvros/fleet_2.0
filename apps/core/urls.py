from django.urls import include, path
from django.views.generic import RedirectView

from apps.core import views
from apps.hack_ups import views as hack_up_views
from apps.inspections import views as inspections_views
from apps.insurance import views as insurance_views

urlpatterns = [
    path("", views.ops_dashboard, name="ops_dashboard"),
    path("inspections/", include("apps.inspections.urls")),
    path("inspections/", inspections_views.inspections_dashboard, name="inspections_dashboard"),
    path("inspections/export/", inspections_views.inspections_export_csv, name="inspections_export_csv"),
    path("missing-contacts/", views.missing_contacts_dashboard, name="missing_contacts_dashboard"),
    path("missing-contacts/export/", views.missing_contacts_export_csv, name="missing_contacts_export_csv"),
    path("staff/", views.staff_directory, name="staff_directory"),
    path("staff/create/", views.staff_create, name="staff_create"),
    path("staff/<int:user_id>/edit/", views.staff_edit, name="staff_edit"),
    path("staff/<int:user_id>/reset-password/", views.staff_reset_password, name="staff_reset_password"),
    path("staff/<int:user_id>/toggle-active/", views.staff_toggle_active, name="staff_toggle_active"),
    path("account/password/", views.account_password_change, name="account_password_change"),
    path("settings/", views.settings_hub, name="settings_hub"),
    path("settings/users/", RedirectView.as_view(pattern_name="staff_directory", permanent=False), name="settings_users_redirect"),
    path("settings/dashboard/", views.dashboard_settings_view, name="dashboard_settings"),
    path("settings/navigation/", views.navigation_settings_view, name="navigation_settings"),
    path("settings/operations/", views.operations_settings_view, name="operations_settings"),
    path("settings/hack-ups/", hack_up_views.hack_up_settings_view, name="hack_up_admin_settings"),
    path("settings/insurance/", insurance_views.insurance_admin_settings_view, name="insurance_admin_settings"),
    path("settings/insurance/test-note/", insurance_views.test_bekmans_surcharge_note_view, name="insurance_test_surcharge_note"),
    path("settings/vehicle-models/", include("apps.hack_ups.settings_urls")),
    path("settings/slack/", include("apps.check_ins.settings_urls")),
    path("settings/curb/", include("apps.driver_requests.settings_urls")),
    path("settings/justcall/", include("apps.sms.settings_urls")),
    path("settings/driver-email/", include("apps.sms.driver_email_settings_urls")),
    path("settings/tif/", include("apps.tif.settings_urls")),
    path("settings/tolls/", include("apps.tolls.settings_urls")),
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
    path("finance/tolls/", include("apps.tolls.urls")),
    path("", include("apps.insurance.urls")),
]
