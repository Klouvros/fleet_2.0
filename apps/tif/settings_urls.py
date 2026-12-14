from django.urls import path

from apps.tif import views

app_name = "tif_settings"

urlpatterns = [
    path("", views.tif_settings_view, name="tif_settings"),
]
