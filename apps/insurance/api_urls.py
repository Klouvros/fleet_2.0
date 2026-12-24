from django.urls import path

from apps.insurance import views

app_name = "insurance_api"

urlpatterns = [
    path(
        "hereford-import/",
        views.hereford_liability_import_api,
        name="hereford_import",
    ),
]
