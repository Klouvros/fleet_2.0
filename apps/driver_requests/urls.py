from django.urls import path

from apps.driver_requests import views

app_name = "driver_requests"

urlpatterns = [
    path("", views.dashboard, name="dashboard"),
    path("new/", views.new_request, name="new"),
    path("live-queue/", views.live_queue_partial, name="live_queue"),
    path("sync-curb/", views.sync_curb_all, name="sync_curb_all"),
    path("lookup-medallion/", views.lookup_medallion, name="lookup_medallion"),
    path("lookup-driver/", views.lookup_driver, name="lookup_driver"),
    path("export/", views.export_csv, name="export"),
    path(
        "reconciliation/recheck-mismatches/",
        views.recheck_fleet_mismatches,
        name="recon_recheck_mismatches",
    ),
    path(
        "reconciliation/export/",
        views.export_reconciliation_csv,
        name="recon_export",
    ),
    path(
        "reconciliation/<str:medallion>/recheck/",
        views.recheck_fleet_medallion,
        name="recon_recheck_medallion",
    ),
    path(
        "reconciliation/<str:medallion>/toggle-exclude/",
        views.toggle_fleet_exclude,
        name="recon_toggle_exclude",
    ),
    path("<int:pk>/edit/", views.edit_request, name="edit"),
    path("<int:pk>/sync-curb/", views.sync_curb_row, name="sync_curb_row"),
    path("<int:pk>/toggle/<str:step>/", views.toggle_step, name="toggle_step"),
    path("<int:pk>/mvr/", views.update_mvr, name="update_mvr"),
    path("<int:pk>/override/", views.override_request, name="override"),
    path("<int:pk>/cancel/", views.cancel_request, name="cancel"),
    path("<int:pk>/delete/", views.delete_request, name="delete"),
]
