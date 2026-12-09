from django.urls import path

from apps.core import views

urlpatterns = [
    path("", views.ops_dashboard, name="ops_dashboard"),
]
