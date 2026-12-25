from django.urls import path

from apps.crm import views

app_name = "crm_settings"

urlpatterns = [
    path("", views.crm_settings_view, name="crm_settings"),
    path("save/", views.crm_settings_save, name="crm_settings_save"),
    path(
        "scoreboard/send-test/",
        views.crm_scoreboard_send_test,
        name="scoreboard_send_test",
    ),
    path(
        "inventory-report/save/",
        views.crm_inventory_report_settings_save,
        name="inventory_report_save",
    ),
    path("dropdown/create/", views.crm_dropdown_create, name="dropdown_create"),
    path("dropdown/<int:pk>/update/", views.crm_dropdown_update, name="dropdown_update"),
    path("dropdown/<int:pk>/toggle/", views.crm_dropdown_toggle, name="dropdown_toggle"),
]
