from django.urls import path

from apps.statements import views

app_name = "statements"

urlpatterns = [
    path("", views.statements_dashboard, name="dashboard"),
    path("reconcile/", views.statements_reconcile_now, name="reconcile_now"),
    path(
        "<int:receipt_id>/pdf/<int:driver_id>/<str:role>/",
        views.statement_pdf_preview,
        name="pdf_preview",
    ),
    path(
        "<int:receipt_id>/send-test/",
        views.statement_send_test,
        name="send_test",
    ),
    path(
        "<int:receipt_id>/send/<int:driver_id>/<str:role>/",
        views.statement_send_delivery,
        name="send_delivery",
    ),
]
