from django.urls import path

from apps.check_ins import views

app_name = "check_ins_settings"

urlpatterns = [
    path("", views.slack_settings, name="slack_settings"),
    path("test/", views.slack_test, name="slack_test"),
    path("assignees/create/", views.assignee_create, name="assignee_create"),
    path("assignees/<int:pk>/edit/", views.assignee_edit, name="assignee_edit"),
    path("assignees/<int:pk>/toggle/", views.assignee_toggle, name="assignee_toggle"),
    path("assignees/<int:pk>/delete/", views.assignee_delete, name="assignee_delete"),
]
