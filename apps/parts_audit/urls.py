from django.urls import path

from apps.parts_audit import views

app_name = "parts_audit"

urlpatterns = [
    path("", views.price_lookup_view, name="dashboard"),
    path("drift/", views.price_drift_view, name="drift"),
    path(
        "sku/<int:vendor_id>/<int:inventory_id>/history/",
        views.sku_price_history_view,
        name="sku_history",
    ),
    path(
        "baseline/<int:pk>/override/",
        views.baseline_override_view,
        name="baseline_override",
    ),
    path("exceptions/", views.exceptions_redirect_view, name="exceptions_redirect"),
    path("exceptions/group-action/", views.group_triage_view, name="group_triage"),
    path("exceptions/<int:pk>/triage/", views.triage_exception_view, name="triage_exception"),
    path("buying-guide/", views.buying_guide_redirect_view, name="buying_guide"),
    path("order-guide/<int:pk>/override/", views.order_guide_override_view, name="order_guide_override"),
    path("catalog/create/", views.catalog_create_view, name="catalog_create"),
    path("catalog/<int:pk>/quote/", views.quote_update_view, name="quote_update"),
    path("unmapped/", views.unmapped_skus_view, name="unmapped_skus"),
    path("skus/map/", views.sku_map_view, name="sku_map"),
    path(
        "suggestions/approve-high-confidence/",
        views.approve_high_confidence_suggestions_view,
        name="approve_high_confidence_suggestions",
    ),
    path(
        "suggestions/<int:pk>/action/",
        views.suggestion_action_view,
        name="suggestion_action",
    ),
    path("orders/", views.orders_ledger_view, name="orders_ledger"),
    path("orders/export/", views.orders_export_csv_view, name="orders_export_csv"),
    path("import-workbook/", views.import_workbook_view, name="import_workbook"),
]
