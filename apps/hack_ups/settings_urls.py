from django.urls import path

from apps.hack_ups import views

app_name = "hack_ups_settings"

urlpatterns = [
    path("", views.vehicle_models_list, name="list"),
    path("create/", views.vehicle_model_create, name="create"),
    path("<int:pk>/edit/", views.vehicle_model_edit, name="edit"),
    path("<int:pk>/toggle/", views.vehicle_model_toggle, name="toggle"),
    path("<int:pk>/delete/", views.vehicle_model_delete, name="delete"),
]
