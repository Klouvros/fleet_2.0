from django.apps import AppConfig


class PosMirrorConfig(AppConfig):
    default_auto_field = "django.db.models.BigAutoField"
    name = "apps.pos_mirror"
    label = "pos_mirror"
    verbose_name = "POS Mirror (Read-Only)"
