from django.urls import path

from apps.sms import views

app_name = "sms_settings"

urlpatterns = [
    path("", views.justcall_settings, name="justcall_settings"),
    path("test/", views.justcall_settings_test, name="justcall_settings_test"),
]
