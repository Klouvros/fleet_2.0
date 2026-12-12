from django.urls import path

from apps.check_ins import views

app_name = "check_ins"

urlpatterns = [
    path("", views.check_ins_dashboard, name="dashboard"),
    path("new/", views.new_check_in, name="new"),
    path("lookup-hack/", views.lookup_hack, name="lookup_hack"),
    path("live-table/", views.live_table_partial, name="live_table"),
    path("export/", views.export_check_ins_csv, name="export"),
    path("<int:pk>/assign/", views.assign_check_in, name="assign"),
    path("<int:pk>/resend-slack/", views.resend_slack, name="resend_slack"),
    path("<int:pk>/complete/", views.complete_check_in, name="complete"),
    path("<int:pk>/delete/", views.delete_check_in, name="delete_record"),
]
