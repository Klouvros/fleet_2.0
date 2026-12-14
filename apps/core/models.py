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

    @property
    def primary_role_group(self) -> str:
        group = self.groups.first()
        return group.name if group else "Unassigned"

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
