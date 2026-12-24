from django.urls import path

from apps.after_hours import views

app_name = "after_hours"

urlpatterns = [
    path("", views.after_hours_dashboard, name="dashboard"),
    path("<int:pk>/detail/", views.call_detail_drawer, name="call_detail"),
    path("<int:pk>/status/", views.call_update_status, name="call_update_status"),
]
