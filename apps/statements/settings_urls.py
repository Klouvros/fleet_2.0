from django.urls import path

from apps.statements import views

app_name = "statements_settings"

urlpatterns = [
    path("", views.statement_settings_view, name="settings"),
    path("run-dispatch/", views.statement_settings_run_dispatch, name="run_dispatch"),
]
