from django.urls import include, path

from apps.core import views

urlpatterns = [
    path("", views.ops_dashboard, name="ops_dashboard"),
    path("contracts/", include("apps.contracts.urls")),
]
