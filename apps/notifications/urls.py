from django.urls import path

from apps.notifications import views

app_name = "notifications"

urlpatterns = [
    path("", views.settings_index, name="settings_index"),
    path("email/", views.email_settings, name="email_settings"),
    path("email/test/", views.send_test_email, name="send_test_email"),
    path("notifications/", views.notifications_settings, name="notifications_settings"),
    path("notifications/run-now/", views.run_notifications_now, name="run_notifications_now"),
    path(
        "notifications/<str:rule_key>/toggle/",
        views.toggle_notification_rule,
        name="toggle_notification_rule",
    ),
    path(
        "notifications/<str:rule_key>/update/",
        views.update_notification_rule,
        name="update_notification_rule",
    ),
]
