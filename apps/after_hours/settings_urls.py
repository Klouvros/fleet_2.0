from django.urls import path

from apps.after_hours import views

app_name = "after_hours_settings"

urlpatterns = [
    path("", views.after_hours_settings_view, name="settings"),
    path("test-lookup/", views.after_hours_test_lookup_view, name="test_lookup"),
]
