from django.urls import path

from apps.contracts import views

urlpatterns = [
    path("", views.contracts_dashboard, name="contracts_dashboard"),
    path("upload/", views.upload_contract, name="contracts_upload"),
    path("upload/<int:owner_id>/", views.upload_contract, name="contracts_upload_owner"),
    path("htmx/prefill/", views.htmx_prefill, name="contracts_htmx_prefill"),
    path("documents/<int:doc_id>/pdf/", views.stream_contract_pdf, name="contracts_document_pdf"),
    path("<int:owner_id>/toggle-auto-email/", views.toggle_auto_email, name="contracts_toggle_auto_email"),
    # Keep catch-all owner_id route LAST after all static prefixes
    path("<int:owner_id>/", views.contract_detail, name="contracts_detail"),
]
