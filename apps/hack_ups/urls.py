from django.urls import path

from apps.hack_ups import views

app_name = "hack_ups"

urlpatterns = [
    path("", views.hack_ups_dashboard, name="dashboard"),
    path("create/", views.hack_up_create, name="create"),
    path("import-workbook/", views.import_hack_ups_workbook_view, name="import_workbook"),
    path("purge-data/", views.purge_hack_ups_data_view, name="purge_data"),
    path("export/", views.export_hack_ups_csv, name="export"),
    path("<int:pk>/edit/", views.hack_up_edit, name="edit"),
    path("<int:pk>/tlc-appt/", views.update_tlc_appt, name="update_tlc_appt"),
    path("<int:pk>/toggle/<str:milestone>/", views.toggle_milestone, name="toggle_milestone"),
    path("<int:pk>/delete/", views.hack_up_delete, name="delete"),
]
