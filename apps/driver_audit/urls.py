from django.urls import path

from apps.driver_audit import views

app_name = "driver_audit"

urlpatterns = [
    path("", views.driver_audit_dashboard, name="dashboard"),
    path("export/", views.export_missing_leases_csv, name="export"),
]
