from django.urls import path

from apps.crm import lead_views, views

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
    # QML Driver Leasing Leads, Setter Power Queue, Appointments & Calendar Settings
    path("leads/", lead_views.lead_list, name="lead_list"),
    path("leads/create/", lead_views.lead_create_manual, name="lead_create"),
    path("leads/<int:pk>/convert/", lead_views.lead_convert_to_opportunity, name="lead_convert"),
    path("leads/clear-all/", lead_views.lead_clear_all_view, name="lead_clear_all"),
    path("leads/seed-winback/", lead_views.lead_seed_winback_view, name="lead_seed_winback"),
    path("leads/import-csv/", lead_views.lead_import_csv_view, name="lead_import_csv"),
    path("leads/bulk-assign/", lead_views.lead_bulk_assign, name="lead_bulk_assign"),
    path("leads/qr.svg", lead_views.lead_channel_qr_svg, name="lead_channel_qr_svg"),
    path("leads/qr-card/", lead_views.lead_channel_qr_card, name="lead_channel_qr_card"),
    path("leads/queue/", lead_views.lead_queue, name="lead_queue"),
    path("leads/queue/pull/", lead_views.lead_queue_pull, name="lead_queue_pull"),
    path("leads/queue/create/", lead_views.lead_queue_create, name="lead_queue_create"),
    path("leads/queue/availability/", lead_views.lead_queue_availability, name="lead_queue_availability"),
    path("leads/queue/<int:pk>/verify-tlc/", lead_views.lead_queue_verify_tlc, name="lead_queue_verify_tlc"),
    path("leads/queue/<int:pk>/disposition/", lead_views.lead_queue_disposition, name="lead_queue_disposition"),
    path("leads/queue/<int:pk>/book/", lead_views.lead_queue_book_appointment, name="lead_queue_book"),
    path("leads/scoreboard/", lead_views.lead_scoreboard, name="lead_scoreboard"),
    path("leads/scoreboard/export/", lead_views.lead_scoreboard_export, name="lead_scoreboard_export"),
    path("appointments/", lead_views.appointments_board, name="appointments_board"),
    path("appointments/<int:pk>/status/", lead_views.appointment_update_status, name="appointment_update_status"),
    path("settings/calendar/", lead_views.calendar_settings_view, name="calendar_settings"),
    path("settings/calendar/<int:user_id>/save/", lead_views.calendar_settings_save, name="calendar_settings_save"),
]
