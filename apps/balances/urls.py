from django.urls import path

from apps.balances import views

app_name = "balances"

urlpatterns = [
    path("", views.balances_dashboard, name="dashboard"),
    path("create/", views.create_sheet, name="create_sheet"),
    path("export/", views.export_balances_csv, name="export"),
    path("sheet/<int:pk>/delete/", views.delete_sheet, name="delete_sheet"),
    path("entry/<int:pk>/update/", views.update_entry, name="update_entry"),
]
