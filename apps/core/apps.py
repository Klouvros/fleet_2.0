from django.apps import AppConfig


class CoreConfig(AppConfig):
    default_auto_field = "django.db.models.BigAutoField"
    name = "apps.core"
    label = "core"
    verbose_name = "Core Operations"

    def ready(self) -> None:
        from apps.core.cache_signals import register_cache_invalidation_signals
        from apps.core.security import register_security_signals

        register_cache_invalidation_signals()
        register_security_signals()
