from django.conf import settings
from django.contrib.auth.models import AbstractUser
from django.db import models


class User(AbstractUser):
    class UserType(models.TextChoices):
        STAFF = "STAFF", "Staff"
        DRIVER = "DRIVER", "Driver"
        OWNER = "OWNER", "Owner"

    user_type = models.CharField(
        max_length=20,
        choices=UserType.choices,
        default=UserType.STAFF,
        db_index=True,
    )
    pos_driver_id = models.CharField(
        max_length=50,
        null=True,
        blank=True,
        db_index=True,
    )
    pos_owner_id = models.CharField(
        max_length=50,
        null=True,
        blank=True,
        db_index=True,
    )
    has_finance_access = models.BooleanField(
        default=False,
        db_index=True,
        help_text="Explicit Superuser-only grant allowing access to Finance-gated modules.",
    )

    def get_cached_group_names(self) -> list[str]:
        cached = getattr(self, "_cached_group_names", None)
        if cached is not None:
            return list(cached)
        names = list(self.groups.order_by("id").values_list("name", flat=True))
        self._cached_group_names = names
        return list(names)

    @property
    def primary_role_group(self) -> str:
        names = self.get_cached_group_names()
        return names[0] if names else "Unassigned"

    @property
    def is_ops_admin(self) -> bool:
        return bool(
            self.is_active
            and self.user_type == self.UserType.STAFF
            and (self.is_superuser or self.groups.filter(name="Admin").exists())
        )


class AuditLog(models.Model):
    actor = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name="audit_logs",
    )
    timestamp = models.DateTimeField(auto_now_add=True, db_index=True)
    module = models.CharField(max_length=100, db_index=True)
    record_id = models.CharField(max_length=100, db_index=True)
    action = models.CharField(max_length=50, db_index=True)
    diff_json = models.JSONField(default=dict, blank=True)

    class Meta:
        ordering = ["-timestamp"]

    def __str__(self) -> str:
        return f"{self.module}:{self.record_id} ({self.action})"


class StaffModuleAccess(models.Model):
    class AccessLevel(models.TextChoices):
        READ_ONLY = "READ_ONLY", "Read-Only"
        EDIT = "EDIT", "Edit"

    user = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.CASCADE,
        related_name="module_access",
    )
    module_key = models.CharField(max_length=50, db_index=True)
    access_level = models.CharField(
        max_length=12,
        choices=AccessLevel.choices,
        default=AccessLevel.EDIT,
    )
    granted_by = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        null=True,
        blank=True,
        on_delete=models.SET_NULL,
        related_name="granted_module_access",
    )
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ["module_key"]
        constraints = [
            models.UniqueConstraint(
                fields=["user", "module_key"],
                name="uniq_staff_module_access_user_module",
            ),
        ]

    def __str__(self) -> str:
        return f"{self.user_id}:{self.module_key} ({self.access_level})"


DASHBOARD_SETTINGS_CACHE_KEY = "fleet2:dashboard_settings:v1"


class DashboardSettings(models.Model):
    """Singleton (pk=1) storing Bekman's stale threshold, scorecard visibility, and staff banner."""

    bekmans_stale_minutes = models.PositiveSmallIntegerField(default=15)
    tlc_inspection_warn_days = models.PositiveSmallIntegerField(default=14)
    mile_run_warn_days = models.PositiveSmallIntegerField(default=14)
    state_inspection_warn_days = models.PositiveSmallIntegerField(default=30)
    show_finance_scorecards = models.BooleanField(default=True)
    show_operations_scorecards = models.BooleanField(default=True)
    announcement_banner = models.CharField(max_length=255, blank=True, default="")
    sidebar_module_order = models.JSONField(default=list, blank=True)
    updated_at = models.DateTimeField(auto_now=True)
    updated_by = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        null=True,
        blank=True,
        on_delete=models.SET_NULL,
        related_name="+",
    )

    class Meta:
        verbose_name = "Dashboard Settings"
        verbose_name_plural = "Dashboard Settings"

    @classmethod
    def get_solo(cls) -> "DashboardSettings":
        obj, _ = cls.objects.get_or_create(pk=1)
        return obj

    @classmethod
    def get_cached_values(cls) -> dict:
        from django.core.cache import cache

        cached = cache.get(DASHBOARD_SETTINGS_CACHE_KEY)
        if cached is not None:
            return cached
        try:
            row = (
                cls.objects.filter(pk=1)
                .values(
                    "bekmans_stale_minutes",
                    "tlc_inspection_warn_days",
                    "mile_run_warn_days",
                    "state_inspection_warn_days",
                    "show_finance_scorecards",
                    "show_operations_scorecards",
                    "announcement_banner",
                    "sidebar_module_order",
                )
                .first()
            )
            if row is not None:
                raw_order = row.get("sidebar_module_order")
                clean_order = (
                    [str(k).strip() for k in raw_order if str(k).strip()]
                    if isinstance(raw_order, list)
                    else []
                )
                payload = {
                    "bekmans_stale_minutes": int(row["bekmans_stale_minutes"] or 15),
                    "tlc_inspection_warn_days": int(row["tlc_inspection_warn_days"] or 14),
                    "mile_run_warn_days": int(row["mile_run_warn_days"] or 14),
                    "state_inspection_warn_days": int(row["state_inspection_warn_days"] or 30),
                    "show_finance_scorecards": bool(row["show_finance_scorecards"]),
                    "show_operations_scorecards": bool(row["show_operations_scorecards"]),
                    "announcement_banner": row["announcement_banner"] or "",
                    "sidebar_module_order": clean_order,
                }
            else:
                payload = {
                    "bekmans_stale_minutes": 15,
                    "tlc_inspection_warn_days": 14,
                    "mile_run_warn_days": 14,
                    "state_inspection_warn_days": 30,
                    "show_finance_scorecards": True,
                    "show_operations_scorecards": True,
                    "announcement_banner": "",
                    "sidebar_module_order": [],
                }
        except Exception:
            payload = {
                "bekmans_stale_minutes": 15,
                "tlc_inspection_warn_days": 14,
                "mile_run_warn_days": 14,
                "state_inspection_warn_days": 30,
                "show_finance_scorecards": True,
                "show_operations_scorecards": True,
                "announcement_banner": "",
                "sidebar_module_order": [],
            }
        cache.set(DASHBOARD_SETTINGS_CACHE_KEY, payload, timeout=300)
        return payload

    def save(self, *args, **kwargs):
        self.pk = 1
        super().save(*args, **kwargs)
        from django.core.cache import cache

        from apps.core.cache_utils import invalidate_ops_dashboard_cache

        cache.delete(DASHBOARD_SETTINGS_CACHE_KEY)
        invalidate_ops_dashboard_cache()

    def __str__(self) -> str:
        return "Dashboard Settings"


class OpsModuleSettings(models.Model):
    """Singleton (pk=1) for fleet-wide Operations defaults (pagination, downstream sync, override notes)."""

    default_page_size = models.PositiveSmallIntegerField(default=50)
    auto_sync_downstream_on_bekmans = models.BooleanField(default=True)
    require_audit_notes_on_override = models.BooleanField(default=False)
    updated_at = models.DateTimeField(auto_now=True)
    updated_by = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        null=True,
        blank=True,
        on_delete=models.SET_NULL,
        related_name="+",
    )

    class Meta:
        verbose_name = "Operations Settings"
        verbose_name_plural = "Operations Settings"

    @classmethod
    def get_solo(cls) -> "OpsModuleSettings":
        obj, _ = cls.objects.get_or_create(pk=1)
        return obj

    def save(self, *args, **kwargs):
        self.pk = 1
        super().save(*args, **kwargs)

    def __str__(self) -> str:
        return "Operations Settings"
