from django.urls import path

from apps.sms import views

app_name = "sms"

urlpatterns = [
    path("", views.dashboard, name="dashboard"),
    path("recipients/resolve/", views.resolve_recipients, name="resolve_recipients"),
    path("batch/create/", views.batch_create, name="batch_create"),
    path("batch/jobs/", views.batch_jobs_partial, name="batch_jobs_partial"),
    path("batch/<int:pk>/cancel/", views.batch_cancel, name="batch_cancel"),
    path("batch/<int:pk>/retry/", views.batch_retry_failed, name="batch_retry_failed"),
    path("direct/", views.send_direct_sms, name="send_direct"),
    path("templates/create/", views.template_create, name="template_create"),
    path("templates/<int:pk>/edit/", views.template_edit, name="template_edit"),
    path("templates/<int:pk>/delete/", views.template_delete, name="template_delete"),
    path("automations/preview/", views.automations_preview, name="automations_preview"),
    path("automations/run/", views.automations_run, name="automations_run"),
    path("automations/schedule/", views.automations_schedule_update, name="automations_schedule"),
    path("automations/create/", views.rule_create, name="rule_create"),
    path("automations/<int:pk>/edit/", views.rule_edit, name="rule_edit"),
    path("automations/<int:pk>/toggle/", views.rule_toggle, name="rule_toggle"),
    path("automations/<int:pk>/delete/", views.rule_delete, name="rule_delete"),
    path("optouts/create/", views.optout_create, name="optout_create"),
    path("optouts/<int:pk>/delete/", views.optout_delete, name="optout_delete"),
    path("logs/export/", views.export_logs_csv, name="export_logs"),
]
