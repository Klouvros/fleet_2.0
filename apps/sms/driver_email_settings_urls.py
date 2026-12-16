from django.urls import path

from apps.sms import views

app_name = "driver_email_settings"

urlpatterns = [
    path("", views.driver_email_settings, name="settings"),
    path("test/", views.driver_email_settings_test, name="test"),
]
