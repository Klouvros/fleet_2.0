from django.urls import path

from apps.driver_requests import views

app_name = "driver_requests_settings"

urlpatterns = [
    path("", views.curb_settings, name="curb_settings"),
    path("test/", views.curb_settings_test, name="curb_settings_test"),
]
