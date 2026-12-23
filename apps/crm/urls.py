from django.urls import path

from apps.crm import views

app_name = "crm"

urlpatterns = [
    path("", views.dashboard, name="dashboard"),
    path("cases/new/", views.case_create, name="case_create"),
    path("cases/<int:pk>/edit/", views.case_edit, name="case_edit"),
    path("cases/<int:pk>/mark-returned/", views.case_mark_returned, name="case_mark_returned"),
    path("cases/<int:pk>/toggle-validated/", views.case_toggle_validated, name="case_toggle_validated"),
    path(
        "cases/<int:pk>/toggle-insurance-validated/",
        views.case_toggle_insurance_validated,
        name="case_toggle_insurance_validated",
    ),
    path("cases/<int:pk>/delete/", views.case_delete, name="case_delete"),
    path("opportunities/new/", views.opportunity_create, name="opportunity_create"),
    path("opportunities/<int:pk>/edit/", views.opportunity_edit, name="opportunity_edit"),
    path(
        "opportunities/<int:pk>/toggle-validated/",
        views.opportunity_toggle_validated,
        name="opportunity_toggle_validated",
    ),
    path(
        "opportunities/<int:pk>/toggle-insurance-validated/",
        views.opportunity_toggle_insurance_validated,
        name="opportunity_toggle_insurance_validated",
    ),
    path("opportunities/<int:pk>/delete/", views.opportunity_delete, name="opportunity_delete"),
    path("contacts/new/", views.contact_create, name="contact_create"),
    path("contacts/<int:pk>/edit/", views.contact_edit, name="contact_edit"),
    path("api/lookup-driver/", views.api_lookup_driver, name="api_lookup_driver"),
    path("api/lookup-medallion/", views.api_lookup_medallion, name="api_lookup_medallion"),
    path("inventory-report/", views.inventory_report_view, name="inventory_report"),
    path("inventory-report/send/", views.inventory_report_send_now, name="inventory_report_send"),
    path("export/", views.export_csv, name="export"),
    path("import-workbook/", views.import_workbook_view, name="import_workbook"),
    path("purge-data/", views.purge_crm_data_view, name="purge_data"),
]
