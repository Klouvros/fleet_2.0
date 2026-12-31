from django.urls import path

from apps.insurance import views

app_name = "insurance"

urlpatterns = [
    # Finance-Gated Insurance Financials (/ops/finance/insurance/)
    path("finance/insurance/", views.finance_dashboard, name="finance_dashboard"),
    path("finance/insurance/upload/", views.upload_statements_view, name="upload_statements"),
    path("finance/insurance/atic/upload/", views.upload_atic_policy_data_view, name="upload_atic_policy_data"),
    path("finance/insurance/purge-data/", views.purge_insurance_data_view, name="purge_data"),
    path("finance/insurance/settings/save/", views.save_insurance_settings, name="save_settings"),
    path(
        "finance/insurance/settings/toggle-csuite-link/",
        views.toggle_csuite_insurance_link,
        name="toggle_csuite_link",
    ),
    path("finance/insurance/liability/new/", views.liability_policy_create, name="liability_policy_create"),
    path("finance/insurance/liability/<int:pk>/edit/", views.liability_policy_edit, name="liability_policy_edit"),
    path("finance/insurance/wc/new/", views.wc_policy_create, name="wc_policy_create"),
    path("finance/insurance/wc/<int:pk>/edit/", views.wc_policy_edit, name="wc_policy_edit"),
    path("finance/insurance/wc/exemption/<str:medallion_no>/approve/", views.wc_exemption_approve, name="wc_exemption_approve"),
    path("finance/insurance/wc/exemption/<str:medallion_no>/revoke/", views.wc_exemption_revoke, name="wc_exemption_revoke"),
    path("finance/insurance/wc-due/rebuild-batches/", views.wc_batches_rebuild, name="wc_batches_rebuild"),
    path("finance/insurance/wc-due/<int:pk>/update/", views.wc_due_item_update, name="wc_due_item_update"),
    path("finance/insurance/wc-due/<int:pk>/exclude/", views.wc_due_item_exclude, name="wc_due_item_exclude"),
    path("finance/insurance/wc-due/<int:pk>/restore/", views.wc_due_item_restore, name="wc_due_item_restore"),
    path("finance/insurance/wc-due/<int:pk>/resolve/", views.wc_due_resolve, name="wc_due_resolve"),
    path("finance/insurance/wc-batches/<int:pk>/mark-paid/", views.wc_batch_mark_paid, name="wc_batch_mark_paid"),
    path("finance/insurance/wc-batches/<int:pk>/update-date/", views.wc_batch_update_date, name="wc_batch_update_date"),
    path("finance/insurance/export/wc-batch-xlsx/", views.export_wc_batch_xlsx, name="export_wc_batch_xlsx"),
    path("finance/insurance/export/liability/", views.export_liability_csv, name="export_liability"),
    path(
        "finance/insurance/export/flagged/",
        views.export_flagged_liability_csv,
        name="export_flagged_liability",
    ),
    path(
        "finance/insurance/medallion/<str:medallion_no>/exemption/",
        views.finance_medallion_exemption_toggle,
        name="finance_medallion_exemption_toggle",
    ),
    path("finance/insurance/export/wc/", views.export_wc_csv, name="export_wc"),
    # Operations-Safe Insurance & Surcharges (/ops/insurance/)
    path("insurance/", views.ops_dashboard, name="ops_dashboard"),
    path(
        "insurance/medallion/<str:medallion_no>/reasons/add/",
        views.surcharge_reason_create,
        name="surcharge_reason_create",
    ),
    path(
        "insurance/reasons/<int:pk>/edit/",
        views.surcharge_reason_update,
        name="surcharge_reason_update",
    ),
    path(
        "insurance/reasons/<int:pk>/remove/",
        views.surcharge_reason_remove,
        name="surcharge_reason_remove",
    ),
    path(
        "insurance/medallion/<str:medallion_no>/notes/",
        views.medallion_staff_notes_save,
        name="medallion_staff_notes_save",
    ),
    path(
        "insurance/medallion/<str:medallion_no>/exemption/",
        views.medallion_admin_exemption_toggle,
        name="medallion_admin_exemption_toggle",
    ),
    path(
        "insurance/medallion/<str:medallion_no>/drawer/",
        views.surcharge_medallion_drawer,
        name="surcharge_drawer",
    ),
    path("insurance/surcharges/create/", views.surcharge_create, name="surcharge_create"),
    path("insurance/surcharges/<int:pk>/edit/", views.surcharge_edit, name="surcharge_edit"),
    path("insurance/surcharges/<int:pk>/end/", views.surcharge_end, name="surcharge_end"),
    path("insurance/export/surcharges/", views.export_surcharges_csv, name="export_surcharges"),
    # Phase 2 Ops: DDC List, Not Approved Drivers, Accidents & Watch List
    path("insurance/ddc/new/", views.ddc_create, name="ddc_create"),
    path("insurance/ddc/<int:pk>/edit/", views.ddc_edit, name="ddc_edit"),
    path("insurance/ddc/<int:pk>/outreach/", views.ddc_log_outreach, name="ddc_log_outreach"),
    path("insurance/ddc/<int:pk>/complete/", views.ddc_mark_received, name="ddc_mark_received"),
    path("insurance/export/ddc/", views.export_ddc_csv, name="export_ddc"),
    path("insurance/not-approved/new/", views.not_approved_create, name="not_approved_create"),
    path("insurance/not-approved/<int:pk>/edit/", views.not_approved_edit, name="not_approved_edit"),
    path(
        "insurance/not-approved/<int:pk>/disposition/",
        views.not_approved_set_disposition,
        name="not_approved_set_disposition",
    ),
    path("insurance/export/not-approved/", views.export_not_approved_csv, name="export_not_approved"),
    path("insurance/accidents/new/", views.accident_create, name="accident_create"),
    path("insurance/accidents/sync/", views.accidents_sync_from_bekmans, name="accidents_sync_bekmans"),
    path("insurance/accidents/upload/", views.accidents_upload_view, name="accidents_upload"),
    path("insurance/export/accidents/", views.export_accidents_csv, name="export_accidents"),
    path("insurance/watch-list/new/", views.watch_list_create, name="watch_list_create"),
    path("insurance/watch-list/<int:pk>/edit/", views.watch_list_edit, name="watch_list_edit"),
    path(
        "insurance/watch-list/<int:pk>/reset-baseline/",
        views.watch_list_reset_baseline,
        name="watch_list_reset_baseline",
    ),
    path("insurance/export/watch-list/", views.export_watch_list_csv, name="export_watch_list"),
    # Legacy peters-list path aliases (keep bookmarks/integrations working)
    path("insurance/peters-list/new/", views.watch_list_create),
    path("insurance/peters-list/<int:pk>/edit/", views.watch_list_edit),
    path("insurance/peters-list/<int:pk>/reset-baseline/", views.watch_list_reset_baseline),
    path("insurance/export/peters-list/", views.export_watch_list_csv),
]
