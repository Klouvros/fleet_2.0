from django.urls import path

from apps.savings import views

app_name = "savings"

urlpatterns = [
    path("", views.savings_dashboard, name="dashboard"),
    path("export/", views.export_savings_csv, name="export"),
    path("ledger/lookup/", views.ledger_lookup, name="ledger_lookup"),
    path("ledger/<str:hack_license>/", views.savings_ledger, name="ledger"),
    path("ledger/<str:hack_license>/export/", views.export_ledger_csv, name="ledger_export"),
    path("ledger/<str:hack_license>/print/", views.print_savings_statement, name="ledger_print"),
]
