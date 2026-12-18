from django.urls import path

from apps.inspections import views

app_name = "inspections"

urlpatterns = [
    path("", views.inspections_dashboard, name="dashboard"),
    path("export/", views.inspections_export_csv, name="export_csv"),
]
