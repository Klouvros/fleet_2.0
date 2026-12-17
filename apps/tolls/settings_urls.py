from django.urls import path

from apps.tolls import views

app_name = "tolls_settings"

urlpatterns = [
    path("", views.toll_settings_view, name="toll_settings"),
]
