from pathlib import Path
import json
import re

from django.conf import settings
from django.contrib.auth.models import AbstractUser
from django.core.exceptions import ValidationError
from django.db import connection, models

from apps.core.themes import (
    DEFAULT_THEME_KEY,
    THEME_CHOICES,
    get_theme_spec,
    normalize_theme_key,
)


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
            and (self.is_superuser or "Admin" in self.get_cached_group_names())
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
    def _build_payload_from_row(cls, row: dict | None) -> dict:
        if row is not None:
            raw_order = row.get("sidebar_module_order")
            if isinstance(raw_order, str):
                try:
                    raw_order = json.loads(raw_order)
                except Exception:
                    raw_order = []
            clean_order = (
                [str(k).strip() for k in raw_order if str(k).strip()]
                if isinstance(raw_order, list)
                else []
            )
            return {
                "bekmans_stale_minutes": int(row["bekmans_stale_minutes"] or 15),
                "tlc_inspection_warn_days": int(row["tlc_inspection_warn_days"] or 14),
                "mile_run_warn_days": int(row["mile_run_warn_days"] or 14),
                "state_inspection_warn_days": int(row["state_inspection_warn_days"] or 30),
                "show_finance_scorecards": bool(row["show_finance_scorecards"]),
                "show_operations_scorecards": bool(row["show_operations_scorecards"]),
                "announcement_banner": row["announcement_banner"] or "",
                "sidebar_module_order": clean_order,
            }
        return {
            "bekmans_stale_minutes": 15,
            "tlc_inspection_warn_days": 14,
            "mile_run_warn_days": 14,
            "state_inspection_warn_days": 30,
            "show_finance_scorecards": True,
            "show_operations_scorecards": True,
            "announcement_banner": "",
            "sidebar_module_order": [],
        }

    @classmethod
    def get_cached_values(cls) -> dict:
        from django.core.cache import cache

        cached = cache.get(DASHBOARD_SETTINGS_CACHE_KEY)
        if cached is not None:
            return cached
        dash_payload, _ = _prime_core_singletons_cache(prime_tenant=True)
        return dash_payload

    def save(self, *args, **kwargs):
        self.pk = 1
        super().save(*args, **kwargs)
        from django.core.cache import cache

        from apps.core.cache_utils import invalidate_ops_dashboard_cache

        cache.delete(DASHBOARD_SETTINGS_CACHE_KEY)
        invalidate_ops_dashboard_cache()

    def __str__(self) -> str:
        return "Dashboard Settings"


OPS_MODULE_SETTINGS_CACHE_KEY = "fleet2:ops_module_settings:v1"


class OpsModuleSettings(models.Model):
    """Singleton (pk=1) for fleet-wide Operations defaults (pagination and downstream sync)."""

    default_page_size = models.PositiveSmallIntegerField(default=50)
    auto_sync_downstream_on_bekmans = models.BooleanField(default=True)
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

    @classmethod
    def clear_cache(cls) -> None:
        from django.core.cache import cache

        cache.delete(OPS_MODULE_SETTINGS_CACHE_KEY)

    @classmethod
    def get_cached_values(cls) -> dict:
        from django.core.cache import cache

        cached = cache.get(OPS_MODULE_SETTINGS_CACHE_KEY)
        if cached is not None:
            return cached
        try:
            row = (
                cls.objects.filter(pk=1)
                .values("default_page_size", "auto_sync_downstream_on_bekmans")
                .first()
            )
            if row is not None:
                raw_size = int(row["default_page_size"] or 50)
                page_size = max(25, min(100, raw_size))
                payload = {
                    "default_page_size": page_size,
                    "auto_sync_downstream_on_bekmans": bool(
                        row["auto_sync_downstream_on_bekmans"]
                    ),
                }
            else:
                payload = {
                    "default_page_size": 50,
                    "auto_sync_downstream_on_bekmans": True,
                }
        except Exception:
            payload = {
                "default_page_size": 50,
                "auto_sync_downstream_on_bekmans": True,
            }
        cache.set(OPS_MODULE_SETTINGS_CACHE_KEY, payload, timeout=300)
        return payload

    def save(self, *args, **kwargs):
        self.pk = 1
        self.default_page_size = max(25, min(100, int(self.default_page_size or 50)))
        super().save(*args, **kwargs)
        self.clear_cache()

    def __str__(self) -> str:
        return "Operations Settings"


TENANT_CONFIG_CACHE_KEY = "fleet2:tenant_config:v1"
EMERGENCY_SMS_PREFIX_RE = re.compile(r"^[A-Za-z0-9 _.-]{1,20}$")
ALLOWED_LOGO_EXTENSIONS = frozenset({".png", ".svg", ".jpg", ".jpeg"})


def _format_display_phone_parens(raw: str) -> str:
    digits = "".join(ch for ch in (raw or "") if ch.isdigit())
    if len(digits) == 11 and digits.startswith("1"):
        digits = digits[1:]
    if len(digits) == 10:
        return f"({digits[:3]}) {digits[3:6]}-{digits[6:]}"
    return (raw or "").strip()


def normalize_public_base_url(raw: str | None, *, fallback: str = "https://ops.qmlfleet2.com") -> str:
    cleaned = (raw or "").strip().rstrip("/")
    if cleaned:
        return cleaned
    return (fallback or "https://ops.qmlfleet2.com").strip().rstrip("/")


def validate_emergency_sms_prefix(value: str) -> str:
    cleaned = (value or "").strip()
    if not EMERGENCY_SMS_PREFIX_RE.fullmatch(cleaned):
        raise ValidationError(
            "Emergency SMS prefix must be 1–20 strict GSM-7 ASCII characters "
            "(letters, digits, spaces, '.', '_', '-') with no emojis or special Unicode."
        )
    return cleaned


def validate_safe_logo_path(raw: str | None, *, require_exists: bool = True) -> str:
    """
    Validate an optional static-relative image path (e.g. 'icons/icon-192.png')
    strictly confined under BASE_DIR/static/ with zero path traversal.
    Returns normalized POSIX relative path (no leading slash) or ''.
    """
    text = (raw or "").strip()
    if not text:
        return ""
    if "\\" in text or text.startswith("/") or ":" in text or "\x00" in text:
        raise ValidationError(
            "Logo path must be a relative path inside static/ (e.g. 'icons/icon-192.png') with no leading slash or drive letter."
        )
    parts = [p for p in text.split("/") if p != ""]
    if not parts or any(p in (".", "..") for p in parts):
        raise ValidationError("Logo path must not contain '.' or '..' traversal segments.")
    norm = "/".join(parts)
    if norm.lower().startswith("static/"):
        norm = norm[7:]
        if not norm:
            raise ValidationError("Logo path must point to an image file inside static/.")
    suffix = Path(norm).suffix.lower()
    if suffix not in ALLOWED_LOGO_EXTENSIONS:
        raise ValidationError(
            "Logo file must be a .png, .svg, .jpg, or .jpeg image inside static/."
        )
    static_dir = (Path(settings.BASE_DIR) / "static").resolve()
    candidate = (static_dir / norm).resolve()
    try:
        candidate.relative_to(static_dir)
    except ValueError as exc:
        raise ValidationError("Logo path resolves outside static/.") from exc
    if require_exists and not candidate.is_file():
        raise ValidationError(
            f"Logo file 'static/{norm}' was not found on disk."
        )
    return norm


class TenantConfig(models.Model):
    """
    Singleton (pk=1) Enterprise Tenant & Branding Profile stored in ops schema.
    Cached in FileBasedCache (0 warm SQL queries) and invalidated immediately on save.
    """

    SUPERUSER_ONLY_FIELDS: tuple[str, ...] = (
        "short_name",
        "public_base_url",
        "default_system_email",
        "default_driver_email",
        "otp_totp_issuer",
    )
    ADMIN_EDITABLE_FIELDS: tuple[str, ...] = (
        "company_name",
        "support_phone",
        "leasing_phone",
        "office_address_full",
        "office_address_short",
        "emergency_alert_email",
        "emergency_sms_prefix",
        "logo_path",
        "default_theme",
    )
    ALL_CONFIG_FIELDS: tuple[str, ...] = SUPERUSER_ONLY_FIELDS + ADMIN_EDITABLE_FIELDS

    DEFAULT_VALUES: dict[str, str] = {
        "company_name": "Queens Medallion Leasing",
        "short_name": "QML",
        "public_base_url": "https://ops.qmlfleet2.com",
        "support_phone": "(718) 784-9292",
        "leasing_phone": "917-310-0331",
        "office_address_full": "21-03 44th Avenue, Long Island City, NY 11101",
        "office_address_short": "21-03 44th Ave LIC",
        "default_system_email": "kosta@qmltaxi.com",
        "default_driver_email": "drive@qmltaxi.com",
        "emergency_alert_email": "answerforceemergency@qmltaxi.com",
        "otp_totp_issuer": "Fleet 2.0 (QML)",
        "emergency_sms_prefix": "QML",
        "logo_path": "",
        "default_theme": DEFAULT_THEME_KEY,
    }

    # Full Admin editable operational branding & contacts
    company_name = models.CharField(max_length=120, default=DEFAULT_VALUES["company_name"])
    support_phone = models.CharField(max_length=40, default=DEFAULT_VALUES["support_phone"])
    leasing_phone = models.CharField(max_length=40, default=DEFAULT_VALUES["leasing_phone"])
    office_address_full = models.CharField(
        max_length=255, default=DEFAULT_VALUES["office_address_full"]
    )
    office_address_short = models.CharField(
        max_length=120, default=DEFAULT_VALUES["office_address_short"]
    )
    emergency_alert_email = models.EmailField(
        default=DEFAULT_VALUES["emergency_alert_email"]
    )
    emergency_sms_prefix = models.CharField(
        max_length=24,
        default=DEFAULT_VALUES["emergency_sms_prefix"],
        help_text="Strict GSM-7 ASCII tag used in emergency SMS headers (e.g. [QML EMERGENCY]).",
    )
    logo_path = models.CharField(
        max_length=255,
        blank=True,
        default="",
        help_text="Optional relative image path under static/ (e.g. icons/icon-192.png) for Typst PDFs and print headers.",
    )
    default_theme = models.CharField(
        max_length=32,
        choices=THEME_CHOICES,
        default=DEFAULT_THEME_KEY,
        help_text="Org-wide default color theme inherited by login, /apply/, kiosk, QR cards, and first-time staff sessions.",
    )

    # Superuser-only infrastructure & identity fields
    short_name = models.CharField(max_length=24, default=DEFAULT_VALUES["short_name"])
    public_base_url = models.URLField(
        max_length=255, default=DEFAULT_VALUES["public_base_url"]
    )
    default_system_email = models.EmailField(
        default=DEFAULT_VALUES["default_system_email"]
    )
    default_driver_email = models.EmailField(
        default=DEFAULT_VALUES["default_driver_email"]
    )
    otp_totp_issuer = models.CharField(
        max_length=64, default=DEFAULT_VALUES["otp_totp_issuer"]
    )

    updated_at = models.DateTimeField(auto_now=True)
    updated_by = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        null=True,
        blank=True,
        on_delete=models.SET_NULL,
        related_name="+",
    )

    class Meta:
        verbose_name = "Tenant Configuration"
        verbose_name_plural = "Tenant Configuration"

    @classmethod
    def get_solo(cls) -> "TenantConfig":
        obj, _ = cls.objects.get_or_create(pk=1)
        return obj

    @classmethod
    def clear_cache(cls) -> None:
        from django.core.cache import cache

        cache.delete(TENANT_CONFIG_CACHE_KEY)

    @classmethod
    def _build_payload(cls, raw: dict) -> dict:
        env_base = normalize_public_base_url(
            getattr(settings, "PUBLIC_BASE_URL", cls.DEFAULT_VALUES["public_base_url"])
        )
        company_name = (raw.get("company_name") or cls.DEFAULT_VALUES["company_name"]).strip()
        short_name = (raw.get("short_name") or cls.DEFAULT_VALUES["short_name"]).strip()
        public_base_url = normalize_public_base_url(
            raw.get("public_base_url"), fallback=env_base
        )
        support_phone = (raw.get("support_phone") or cls.DEFAULT_VALUES["support_phone"]).strip()
        leasing_phone = (raw.get("leasing_phone") or cls.DEFAULT_VALUES["leasing_phone"]).strip()
        office_address_full = (
            raw.get("office_address_full") or cls.DEFAULT_VALUES["office_address_full"]
        ).strip()
        office_address_short = (
            raw.get("office_address_short") or cls.DEFAULT_VALUES["office_address_short"]
        ).strip()
        default_system_email = (
            raw.get("default_system_email") or cls.DEFAULT_VALUES["default_system_email"]
        ).strip()
        default_driver_email = (
            raw.get("default_driver_email") or cls.DEFAULT_VALUES["default_driver_email"]
        ).strip()
        emergency_alert_email = (
            raw.get("emergency_alert_email") or cls.DEFAULT_VALUES["emergency_alert_email"]
        ).strip()
        otp_totp_issuer = (
            raw.get("otp_totp_issuer")
            or getattr(settings, "OTP_TOTP_ISSUER", cls.DEFAULT_VALUES["otp_totp_issuer"])
        ).strip()

        raw_prefix = (raw.get("emergency_sms_prefix") or cls.DEFAULT_VALUES["emergency_sms_prefix"]).strip()
        try:
            emergency_sms_prefix = validate_emergency_sms_prefix(raw_prefix)
        except ValidationError:
            emergency_sms_prefix = cls.DEFAULT_VALUES["emergency_sms_prefix"]

        raw_logo = (raw.get("logo_path") or "").strip()
        try:
            safe_logo = validate_safe_logo_path(raw_logo, require_exists=True)
        except ValidationError:
            safe_logo = ""

        # Typst root=BASE_DIR requires a leading-slash POSIX path (e.g. "/static/icons/icon-192.png")
        logo_typst_path = f"/static/{safe_logo}" if safe_logo else ""
        logo_static_url = f"/static/{safe_logo}" if safe_logo else ""

        default_theme = normalize_theme_key(
            raw.get("default_theme"), fallback=DEFAULT_THEME_KEY
        )
        theme_spec = get_theme_spec(default_theme)

        return {
            "company_name": company_name,
            "short_name": short_name,
            "public_base_url": public_base_url,
            "support_phone": support_phone,
            "leasing_phone": leasing_phone,
            "support_contact": (
                f"Office {_format_display_phone_parens(support_phone)} · "
                f"Text {_format_display_phone_parens(leasing_phone)}"
            ),
            "office_address_full": office_address_full,
            "office_address_short": office_address_short,
            "default_system_email": default_system_email,
            "default_driver_email": default_driver_email,
            "emergency_alert_email": emergency_alert_email,
            "otp_totp_issuer": otp_totp_issuer,
            "emergency_sms_prefix": emergency_sms_prefix,
            "logo_path": safe_logo,
            "logo_typst_path": logo_typst_path,
            "logo_static_url": logo_static_url,
            "default_theme": default_theme,
            "pdf_accent_hex": theme_spec["pdf_accent_hex"],
        }

    @classmethod
    def get_cached_values(cls) -> dict:
        from django.core.cache import cache

        cached = cache.get(TENANT_CONFIG_CACHE_KEY)
        if cached is not None:
            return dict(cached)
        try:
            row = cls.objects.filter(pk=1).values(*cls.ALL_CONFIG_FIELDS).first()
            payload = cls._build_payload(row if row is not None else cls.DEFAULT_VALUES)
        except Exception:
            payload = cls._build_payload(cls.DEFAULT_VALUES)
        cache.set(TENANT_CONFIG_CACHE_KEY, payload, timeout=300)
        return dict(payload)

    def clean(self):
        super().clean()
        self.public_base_url = normalize_public_base_url(self.public_base_url)
        self.emergency_sms_prefix = validate_emergency_sms_prefix(self.emergency_sms_prefix)
        self.logo_path = validate_safe_logo_path(self.logo_path, require_exists=True)
        self.default_theme = normalize_theme_key(self.default_theme, fallback=DEFAULT_THEME_KEY)

    def save(self, *args, **kwargs):
        self.pk = 1
        self.public_base_url = normalize_public_base_url(self.public_base_url)
        self.emergency_sms_prefix = (self.emergency_sms_prefix or self.DEFAULT_VALUES["emergency_sms_prefix"]).strip()
        self.logo_path = (self.logo_path or "").strip()
        self.default_theme = normalize_theme_key(self.default_theme, fallback=DEFAULT_THEME_KEY)
        super().save(*args, **kwargs)
        self.clear_cache()

    def __str__(self) -> str:
        return f"Tenant Configuration ({self.short_name})"


def _prime_core_singletons_cache(*, prime_tenant: bool = True) -> tuple[dict, dict | None]:
    """
    Fetch both core_dashboardsettings (pk=1) and core_tenantconfig (pk=1) in a SINGLE
    1-row LEFT JOIN SQL query on cold cache so rendering base.html with TenantConfig
    default_theme adds strictly ZERO extra SQL queries on both cold and warm caches.
    """
    from django.core.cache import cache

    dash_payload = DashboardSettings._build_payload_from_row(None)
    tenant_payload = None
    try:
        with connection.cursor() as cursor:
            cursor.execute(
                """
                SELECT
                    d.id,
                    d.bekmans_stale_minutes,
                    d.tlc_inspection_warn_days,
                    d.mile_run_warn_days,
                    d.state_inspection_warn_days,
                    d.show_finance_scorecards,
                    d.show_operations_scorecards,
                    d.announcement_banner,
                    d.sidebar_module_order,
                    t.id,
                    t.short_name,
                    t.public_base_url,
                    t.default_system_email,
                    t.default_driver_email,
                    t.otp_totp_issuer,
                    t.company_name,
                    t.support_phone,
                    t.leasing_phone,
                    t.office_address_full,
                    t.office_address_short,
                    t.emergency_alert_email,
                    t.emergency_sms_prefix,
                    t.logo_path,
                    t.default_theme
                FROM (SELECT 1 AS pk) AS _k
                LEFT OUTER JOIN core_dashboardsettings AS d ON d.id = _k.pk
                LEFT OUTER JOIN core_tenantconfig AS t ON t.id = _k.pk
                """
            )
            row = cursor.fetchone()
        if row is not None:
            if row[0] is not None:
                dash_payload = DashboardSettings._build_payload_from_row(
                    {
                        "bekmans_stale_minutes": row[1],
                        "tlc_inspection_warn_days": row[2],
                        "mile_run_warn_days": row[3],
                        "state_inspection_warn_days": row[4],
                        "show_finance_scorecards": row[5],
                        "show_operations_scorecards": row[6],
                        "announcement_banner": row[7],
                        "sidebar_module_order": row[8],
                    }
                )
            if prime_tenant:
                if row[9] is not None:
                    tenant_raw = {
                        "short_name": row[10],
                        "public_base_url": row[11],
                        "default_system_email": row[12],
                        "default_driver_email": row[13],
                        "otp_totp_issuer": row[14],
                        "company_name": row[15],
                        "support_phone": row[16],
                        "leasing_phone": row[17],
                        "office_address_full": row[18],
                        "office_address_short": row[19],
                        "emergency_alert_email": row[20],
                        "emergency_sms_prefix": row[21],
                        "logo_path": row[22],
                        "default_theme": row[23],
                    }
                else:
                    tenant_raw = TenantConfig.DEFAULT_VALUES
                tenant_payload = TenantConfig._build_payload(tenant_raw)
    except Exception:
        dash_payload = DashboardSettings._build_payload_from_row(None)
        if prime_tenant:
            tenant_payload = TenantConfig._build_payload(TenantConfig.DEFAULT_VALUES)

    cache.set(DASHBOARD_SETTINGS_CACHE_KEY, dash_payload, timeout=300)
    if prime_tenant and tenant_payload is not None and cache.get(TENANT_CONFIG_CACHE_KEY) is None:
        cache.set(TENANT_CONFIG_CACHE_KEY, tenant_payload, timeout=300)
    return dash_payload, tenant_payload
