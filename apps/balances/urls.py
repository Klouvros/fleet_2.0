from django.urls import path

from apps.balances import views

app_name = "balances"

urlpatterns = [
    path("", views.balances_dashboard, name="dashboard"),
    path("start-week/", views.start_current_week_sheet, name="start_week"),
    path("create/", views.start_current_week_sheet, name="create_sheet"),
    path("export/", views.export_balances_csv, name="export"),
    path("print/", views.print_balances, name="print"),
    path("sheet/<int:pk>/delete/", views.delete_sheet, name="delete_sheet"),
    path("entry/<int:pk>/update/", views.update_entry, name="update_entry"),
    path("at-risk/export/", views.export_at_risk_csv, name="at_risk_export"),
    path("at-risk/send-sms/", views.send_at_risk_sms, name="at_risk_send_sms"),
    path("at-risk/settings/", views.update_at_risk_settings, name="at_risk_settings"),
]
