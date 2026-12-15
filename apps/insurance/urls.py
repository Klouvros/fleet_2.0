from django.urls import path

from apps.insurance import views

app_name = "insurance"

urlpatterns = [
    # Finance-Gated Insurance Financials (/ops/finance/insurance/)
    path("finance/insurance/", views.finance_dashboard, name="finance_dashboard"),
    path("finance/insurance/upload/", views.upload_statements_view, name="upload_statements"),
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
    path("finance/insurance/wc-due/<int:pk>/resolve/", views.wc_due_resolve, name="wc_due_resolve"),
    path("finance/insurance/export/liability/", views.export_liability_csv, name="export_liability"),
    path("finance/insurance/export/wc/", views.export_wc_csv, name="export_wc"),
    # Operations-Safe Insurance & Surcharges (/ops/insurance/)
    path("insurance/", views.ops_dashboard, name="ops_dashboard"),
    path(
        "insurance/medallion/<str:medallion_no>/drawer/",
        views.surcharge_medallion_drawer,
        name="surcharge_drawer",
    ),
    path("insurance/surcharges/create/", views.surcharge_create, name="surcharge_create"),
    path("insurance/surcharges/<int:pk>/edit/", views.surcharge_edit, name="surcharge_edit"),
    path("insurance/surcharges/<int:pk>/end/", views.surcharge_end, name="surcharge_end"),
    path("insurance/export/surcharges/", views.export_surcharges_csv, name="export_surcharges"),
]
