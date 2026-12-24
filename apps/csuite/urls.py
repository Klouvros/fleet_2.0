from django.urls import path

from apps.csuite import views

app_name = "csuite"

urlpatterns = [
    path("", views.dashboard, name="dashboard"),
    path("import-workbook/", views.import_workbook_view, name="import_workbook"),
    path("sync-curb/", views.sync_curb_payments_view, name="sync_curb_payments"),
    path("sync-medallions/", views.sync_medallions_view, name="sync_medallions"),
    path("weeks/<str:week_end>/lock/", views.lock_week_view, name="lock_week"),
    path("weeks/<str:week_end>/relock/", views.relock_week_view, name="relock_week"),
    path("api/lookup-asset/", views.lookup_asset_api, name="lookup_asset_api"),
    path("api/loan-preview/", views.loan_preview_api, name="loan_preview_api"),
    path("weekly-report/print/", views.weekly_report_print_view, name="weekly_report_print"),
    path("driver-health/print/", views.driver_health_print_view, name="driver_health_print"),
    path("weekly-packet/print/", views.weekly_packet_print_view, name="weekly_packet_print"),
    path("report-email/settings/", views.save_report_email_settings, name="save_report_email_settings"),
    path("report-email/send/", views.send_report_email_now, name="send_report_email_now"),
    path("export/weekly-pnl/", views.export_weekly_pnl_csv, name="export_weekly_pnl"),
    path("export/curb-settlements/", views.export_curb_settlements_csv, name="export_curb_settlements"),
    path("export/medallion-pnl/", views.export_medallion_pnl_csv, name="export_medallion_pnl"),
    path("export/medallions/", views.export_medallions_csv, name="export_medallions"),
    path("settings/save/", views.save_settings, name="save_settings"),
    path("settings/toggle-tif/", views.toggle_live_tif, name="toggle_live_tif"),
    path("settings/toggle-insurance/", views.toggle_live_insurance, name="toggle_live_insurance"),
    # Recurring Run-Rate P&L CRUD & Export
    path("budget/new/", views.budget_create, name="budget_create"),
    path("budget/<int:pk>/edit/", views.budget_edit, name="budget_edit"),
    path("budget/<int:pk>/delete/", views.budget_delete, name="budget_delete"),
    path("export/budget/", views.export_budget_csv, name="export_budget"),
    # Loans CRUD & Export
    path("loans/medallion/new/", views.medallion_loan_create, name="medallion_loan_create"),
    path("loans/medallion/<int:pk>/edit/", views.medallion_loan_edit, name="medallion_loan_edit"),
    path("loans/medallion/<int:pk>/delete/", views.medallion_loan_delete, name="medallion_loan_delete"),
    path("loans/vehicle/new/", views.vehicle_loan_create, name="vehicle_loan_create"),
    path("loans/vehicle/<int:pk>/edit/", views.vehicle_loan_edit, name="vehicle_loan_edit"),
    path("loans/vehicle/<int:pk>/delete/", views.vehicle_loan_delete, name="vehicle_loan_delete"),
    path("loans/sba/new/", views.sba_loan_create, name="sba_loan_create"),
    path("loans/sba/<int:pk>/edit/", views.sba_loan_edit, name="sba_loan_edit"),
    path("loans/sba/<int:pk>/delete/", views.sba_loan_delete, name="sba_loan_delete"),
    path("export/loans/", views.export_loans_csv, name="export_loans"),
    # Distributions & Ownership CRUD & Export
    path("distributions/new/", views.distribution_create, name="distribution_create"),
    path("distributions/<int:pk>/edit/", views.distribution_edit, name="distribution_edit"),
    path("distributions/<int:pk>/delete/", views.distribution_delete, name="distribution_delete"),
    path(
        "distributions/<int:pk>/toggle-exclude/",
        views.distribution_toggle_exclude,
        name="distribution_toggle_exclude",
    ),
    path("ownership/new/", views.ownership_create, name="ownership_create"),
    path("ownership/<int:pk>/edit/", views.ownership_edit, name="ownership_edit"),
    path("ownership/<int:pk>/delete/", views.ownership_delete, name="ownership_delete"),
    path("export/ownership/", views.export_ownership_csv, name="export_ownership"),
    # Profit Flow Partner Group Mapping & CSV Export
    path("profit-flow/owner-group/", views.save_owner_partner_group, name="save_owner_partner_group"),
    path("profit-flow/budget-line-group/", views.save_budget_line_partner_group, name="save_budget_line_partner_group"),
    path("export/profit-flow/", views.export_profit_flow_csv, name="export_profit_flow"),
]
