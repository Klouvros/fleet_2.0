from django.urls import path

from apps.contracts import views

urlpatterns = [
    path("", views.contracts_dashboard, name="contracts_dashboard"),
    path("upload/", views.upload_contract, name="contracts_upload"),
    path("upload/<int:owner_id>/", views.upload_contract, name="contracts_upload_owner"),
    path("htmx/prefill/", views.htmx_prefill, name="contracts_htmx_prefill"),
    path("documents/<int:doc_id>/pdf/", views.stream_contract_pdf, name="contracts_document_pdf"),
    path("exempt/<int:pos_owner_id>/", views.exempt_owner, name="contracts_exempt_owner"),
    path("exempt/<int:pos_owner_id>/remove/", views.remove_exemption, name="contracts_remove_exemption"),
    path("cleanup/export/", views.export_bekmans_cleanup_csv, name="contracts_cleanup_export"),
    path("<int:contract_id>/toggle-auto-email/", views.toggle_auto_email, name="contracts_toggle_auto_email"),
    path("<int:contract_id>/delete/", views.delete_contract, name="contracts_delete"),
    # Keep catch-all contract_id route LAST after all static prefixes
    path("<int:contract_id>/", views.contract_detail, name="contracts_detail"),
]
