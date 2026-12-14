from django.urls import path

from apps.tif import views

app_name = "tif"

urlpatterns = [
    path("", views.dashboard, name="dashboard"),
    path("sync-wavs/", views.sync_wavs_view, name="sync_wavs"),
    path("import-workbook/", views.import_workbook_view, name="import_workbook"),
    path("new/", views.enrollment_create, name="enrollment_create"),
    path("<int:pk>/", views.enrollment_detail, name="enrollment_detail"),
    path("<int:pk>/mark-app-sent/", views.mark_app_sent, name="mark_app_sent"),
    path("<int:pk>/confirm-hack-up-paid/", views.confirm_hack_up_paid, name="confirm_hack_up_paid"),
    path("<int:pk>/toggle-owner-direct/", views.toggle_owner_direct, name="toggle_owner_direct"),
    path("<int:pk>/resend-app-email/", views.resend_app_email, name="resend_app_email"),
    path("<int:pk>/mark-removed/", views.mark_enrollment_removed, name="mark_removed"),
    path("<int:pk>/delete/", views.enrollment_delete, name="enrollment_delete"),
    path("quarters/<int:q_pk>/update/", views.quarter_update, name="quarter_update"),
    path("trips/sync/", views.sync_trips_view, name="sync_trips"),
    path("payments/single/", views.payment_create_single, name="payment_single"),
    path("payments/import-preview/", views.payment_import_preview, name="payment_import_preview"),
    path("payments/import-commit/", views.payment_import_commit, name="payment_import_commit"),
    path("payments/<int:pk>/delete/", views.payment_delete, name="payment_delete"),
    path("forecast/save-defaults/", views.forecast_save_defaults, name="forecast_save_defaults"),
    path("export/tracker/", views.export_tracker_csv, name="export_tracker"),
    path("export/payments/", views.export_payments_csv, name="export_payments"),
]
