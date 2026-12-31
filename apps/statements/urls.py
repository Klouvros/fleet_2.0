from django.urls import path, register_converter

from apps.statements import views


class SignedIntConverter:
    """Path converter supporting both positive PosDriver IDs and negative fallback hack IDs."""

    regex = r"-?[0-9]+"

    def to_python(self, value: str) -> int:
        return int(value)

    def to_url(self, value: int) -> str:
        return str(int(value))


register_converter(SignedIntConverter, "sint")

app_name = "statements"

urlpatterns = [
    path("", views.statements_dashboard, name="dashboard"),
    path("reconcile/", views.statements_reconcile_now, name="reconcile_now"),
    path(
        "<int:receipt_id>/audit/",
        views.statement_audit_detail,
        name="audit_detail",
    ),
    path(
        "<int:receipt_id>/pdf/<sint:driver_id>/<str:role>/",
        views.statement_pdf_preview,
        name="pdf_preview",
    ),
    path(
        "<int:receipt_id>/send-test/",
        views.statement_send_test,
        name="send_test",
    ),
    path(
        "<int:receipt_id>/send/<sint:driver_id>/<str:role>/",
        views.statement_send_delivery,
        name="send_delivery",
    ),
]
