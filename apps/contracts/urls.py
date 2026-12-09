from django.urls import path

from apps.contracts import views

urlpatterns = [
    path("", views.contracts_dashboard, name="contracts_dashboard"),
    path("upload/", views.upload_contract, name="contracts_upload"),
    path("upload/<str:medallion_no>/", views.upload_contract, name="contracts_upload_medallion"),
    path("htmx/prefill/", views.htmx_prefill, name="contracts_htmx_prefill"),
    path("documents/<int:doc_id>/pdf/", views.stream_contract_pdf, name="contracts_document_pdf"),
    path("<str:medallion_no>/toggle-auto-email/", views.toggle_auto_email, name="contracts_toggle_auto_email"),
    # Keep catch-all medallion route LAST after all static prefixes
    path("<str:medallion_no>/", views.contract_detail, name="contracts_detail"),
]
