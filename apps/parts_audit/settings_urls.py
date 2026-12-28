from django.urls import path

from apps.parts_audit import views

app_name = "parts_audit_settings"

urlpatterns = [
    path("", views.parts_audit_settings_view, name="settings"),
    path("reconcile/", views.run_reconcile_now_view, name="reconcile_now"),
    path("send-test-digest/", views.send_test_digest_view, name="send_test_digest"),
]
