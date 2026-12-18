from django.urls import path

from apps.garage_check_in import views

app_name = "garage_check_in"

urlpatterns = [
    path("", views.garage_dashboard, name="dashboard"),
    path("new/", views.new_garage_check_in, name="new"),
    path("lookup-medallion/", views.lookup_medallion, name="lookup_medallion"),
    path("live-table/", views.live_table_partial, name="live_table"),
    path("export/", views.export_garage_csv, name="export"),
    path("<int:pk>/assign-mechanic/", views.assign_mechanic, name="assign_mechanic"),
    path("<int:pk>/checkout/", views.checkout_record, name="checkout"),
    path("<int:pk>/delete/", views.delete_garage_record, name="delete_record"),
]
