from django.urls import path

from apps.sms import views

app_name = "sms"

urlpatterns = [
    path("", views.dashboard, name="dashboard"),
    path("recipients/resolve/", views.resolve_recipients, name="resolve_recipients"),
    path("batch/create/", views.batch_create, name="batch_create"),
    path("batch/jobs/", views.batch_jobs_partial, name="batch_jobs_partial"),
    path("batch/<int:pk>/cancel/", views.batch_cancel, name="batch_cancel"),
    path("batch/<int:pk>/reschedule/", views.batch_reschedule, name="batch_reschedule"),
    path("batch/<int:pk>/retry/", views.batch_retry_failed, name="batch_retry_failed"),
    path("batch/<int:pk>/resolve-stuck/", views.batch_resolve_stuck, name="batch_resolve_stuck"),
    path("email/create/", views.email_campaign_create, name="email_campaign_create"),
    path("email/preview-send/", views.email_preview_send, name="email_preview_send"),
    path("email/image/<str:kind>/<int:pk>/", views.email_inline_image_view, name="email_inline_image"),
    path("email/campaigns/", views.email_campaigns_partial, name="email_campaigns_partial"),
    path("email/<int:pk>/cancel/", views.email_campaign_cancel, name="email_campaign_cancel"),
    path("email/<int:pk>/reschedule/", views.email_campaign_reschedule, name="email_campaign_reschedule"),
    path("email/templates/create/", views.email_template_create, name="email_template_create"),
    path("email/templates/<int:pk>/edit/", views.email_template_edit, name="email_template_edit"),
    path("email/templates/<int:pk>/delete/", views.email_template_delete, name="email_template_delete"),
    path("email/logs/export/", views.export_email_logs_csv, name="export_email_logs"),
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
    path("logs/export/", views.export_logs_csv, name="export_logs"),
]
