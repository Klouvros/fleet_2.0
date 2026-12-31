from django.urls import path

from apps.contracts import views

app_name = "contracts_settings"

urlpatterns = [
    path("", views.contract_alert_settings_view, name="settings"),
]
