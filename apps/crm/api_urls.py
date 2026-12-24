from django.urls import path

from apps.crm import lead_views

app_name = "crm_api"

urlpatterns = [
    path("leads/intake/", lead_views.lead_intake_api, name="lead_intake"),
]
