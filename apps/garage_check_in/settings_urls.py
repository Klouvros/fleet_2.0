from django.urls import path

from apps.garage_check_in import views

app_name = "garage_check_in_settings"

urlpatterns = [
    path("", views.garage_settings, name="settings"),
    path("import/", views.import_workbook_view, name="import_workbook"),
    path("mechanics/create/", views.mechanic_create, name="mechanic_create"),
    path("mechanics/<int:pk>/edit/", views.mechanic_edit, name="mechanic_edit"),
    path("mechanics/<int:pk>/toggle/", views.mechanic_toggle, name="mechanic_toggle"),
    path("mechanics/<int:pk>/delete/", views.mechanic_delete, name="mechanic_delete"),
]
