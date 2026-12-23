from django.urls import path

from apps.tolls import views

app_name = "tolls"

urlpatterns = [
    path("", views.dashboard, name="dashboard"),
    path("sync/", views.sync_now, name="sync_now"),
    path("export/", views.export_csv, name="export_csv"),
    path("settings/", views.toll_settings_save, name="settings_save"),
]
