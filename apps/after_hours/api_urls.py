from django.urls import path

from apps.after_hours import views

app_name = "after_hours_api"

urlpatterns = [
    path("inbound/", views.retell_inbound_webhook, name="inbound"),
    path("webhook/", views.retell_post_call_webhook, name="webhook"),
]
