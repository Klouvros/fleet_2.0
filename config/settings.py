import os
import sys
from collections.abc import Mapping
from pathlib import Path

from django.core.exceptions import ImproperlyConfigured
from dotenv import load_dotenv

BASE_DIR = Path(__file__).resolve().parent.parent

# Load local development environment variables
load_dotenv(BASE_DIR / ".env")

DEFAULT_DEV_SECRET_KEY = "dev-insecure-fleet-2-0-secret-key-change-in-prod"
INSECURE_SECRET_PREFIXES = (
    "dev-insecure",
    "django-insecure",
    "change-me",
    "replace-me",
)

IS_TESTING = "pytest" in sys.modules or "test" in sys.argv

SECRET_KEY = os.getenv("DJANGO_SECRET_KEY", DEFAULT_DEV_SECRET_KEY)

DEBUG = os.getenv("DJANGO_DEBUG", "False").lower() in ("true", "1", "yes")


def validate_production_secret_key(*, debug: bool, secret_key: str) -> None:
    """Fail fast at startup when DEBUG=False and SECRET_KEY is missing or a dev placeholder."""
    if debug:
        return
    cleaned = (secret_key or "").strip()
    if (
        not cleaned
        or cleaned == DEFAULT_DEV_SECRET_KEY
        or len(cleaned) < 32
        or cleaned.lower().startswith(INSECURE_SECRET_PREFIXES)
    ):
        raise ImproperlyConfigured(
            "DJANGO_SECRET_KEY must be set to a strong production secret (>=32 chars, "
            "not a dev placeholder) when DJANGO_DEBUG=False."
        )


if not IS_TESTING:
    validate_production_secret_key(debug=DEBUG, secret_key=SECRET_KEY)

ALLOWED_HOSTS = [
    host.strip()
    for host in os.getenv("DJANGO_ALLOWED_HOSTS", "localhost,127.0.0.1").split(",")
    if host.strip()
]

CSRF_TRUSTED_ORIGINS = [
    origin.strip()
    for origin in os.getenv("DJANGO_CSRF_TRUSTED_ORIGINS", "").split(",")
    if origin.strip()
]

INSTALLED_APPS = [
    "django.contrib.admin",
    "django.contrib.auth",
    "django.contrib.contenttypes",
    "django.contrib.sessions",
    "django.contrib.messages",
    "django.contrib.staticfiles",
    "axes",
    "django_otp",
    "django_otp.plugins.otp_totp",
    "django_otp.plugins.otp_static",
    "apps.core.apps.CoreConfig",
    "apps.pos_mirror.apps.PosMirrorConfig",
    "apps.contracts.apps.ContractsConfig",
    "apps.driver_audit.apps.DriverAuditConfig",
    "apps.savings.apps.SavingsConfig",
    "apps.hack_ups.apps.HackUpsConfig",
    "apps.balances.apps.BalancesConfig",
    "apps.check_ins.apps.CheckInsConfig",
    "apps.garage_check_in.apps.GarageCheckInConfig",
    "apps.driver_requests.apps.DriverRequestsConfig",
    "apps.sms.apps.SmsConfig",
    "apps.inspections.apps.InspectionsConfig",
    "apps.tif.apps.TifConfig",
    "apps.csuite.apps.CsuiteConfig",
    "apps.insurance.apps.InsuranceConfig",
    "apps.crm.apps.CrmConfig",
    "apps.tolls.apps.TollsConfig",
    "apps.after_hours.apps.AfterHoursConfig",
    "apps.parts_audit.apps.PartsAuditConfig",
    "apps.statements.apps.StatementsConfig",
    "apps.notifications.apps.NotificationsConfig",
]

# Custom User model MUST be configured before the first migration
AUTH_USER_MODEL = "core.User"

AUTHENTICATION_BACKENDS = [
    "axes.backends.AxesStandaloneBackend",
    "django.contrib.auth.backends.ModelBackend",
]

MIDDLEWARE = [
    "django.middleware.security.SecurityMiddleware",
    "whitenoise.middleware.WhiteNoiseMiddleware",
    "django.contrib.sessions.middleware.SessionMiddleware",
    "django.middleware.common.CommonMiddleware",
    "django.middleware.csrf.CsrfViewMiddleware",
    "django.contrib.auth.middleware.AuthenticationMiddleware",
    "django_otp.middleware.OTPMiddleware",
    "apps.core.middleware.OpsStaffAccessMiddleware",
    "apps.core.middleware.PrivilegedMfaEnforcementMiddleware",
    "django.contrib.messages.middleware.MessageMiddleware",
    "django.middleware.clickjacking.XFrameOptionsMiddleware",
    "axes.middleware.AxesMiddleware",
]

ROOT_URLCONF = "config.urls"

TEMPLATES = [
    {
        "BACKEND": "django.template.backends.django.DjangoTemplates",
        "DIRS": [BASE_DIR / "templates"],
        "APP_DIRS": True,
        "OPTIONS": {
            "context_processors": [
                "django.template.context_processors.request",
                "django.contrib.auth.context_processors.auth",
                "django.contrib.messages.context_processors.messages",
                "apps.core.context_processors.pos_sync_status",
                "apps.core.context_processors.staff_access_context",
            ],
        },
    },
]

WSGI_APPLICATION = "config.wsgi.application"
ASGI_APPLICATION = "config.asgi.application"

# Django connects strictly as the least-privilege web_app role.
# search_path = ops, pos_mirror is enforced at the PostgreSQL role level.
DATABASES = {
    "default": {
        "ENGINE": "django.db.backends.postgresql",
        "NAME": os.getenv("POSTGRES_DB", "fleet_2_0"),
        "USER": os.getenv("DB_WEB_APP_USER", "web_app"),
        "PASSWORD": os.getenv("DB_WEB_APP_PASSWORD", "fleet_local_webapp_pass"),
        "HOST": os.getenv("POSTGRES_HOST", "localhost"),
        "PORT": os.getenv("POSTGRES_PORT", "5433"),
        "CONN_MAX_AGE": 0 if IS_TESTING else int(os.getenv("DJANGO_CONN_MAX_AGE", "60")),
        "CONN_HEALTH_CHECKS": True,
        "OPTIONS": {
            "sslmode": os.getenv("POSTGRES_SSLMODE", "prefer"),
        },
        "TEST": {
            "NAME": os.getenv("POSTGRES_TEST_DB", "test_fleet_2_0"),
        },
    }
}

# Shared cross-worker SSD FileBasedCache in production; isolated LocMemCache in pytest
if IS_TESTING:
    CACHES = {
        "default": {
            "BACKEND": "django.core.cache.backends.locmem.LocMemCache",
            "LOCATION": "fleet2-pytest-cache",
            "TIMEOUT": 600,
            "OPTIONS": {
                "MAX_ENTRIES": 1000,
            },
        }
    }
else:
    CACHES = {
        "default": {
            "BACKEND": "django.core.cache.backends.filebased.FileBasedCache",
            "LOCATION": str(
                Path(os.getenv("DJANGO_CACHE_DIR", "/tmp/fleet2_django_cache")).resolve()
            ),
            "TIMEOUT": 600,
            "OPTIONS": {
                "MAX_ENTRIES": 1000,
            },
        }
    }

AUTH_PASSWORD_VALIDATORS = [
    {"NAME": "django.contrib.auth.password_validation.UserAttributeSimilarityValidator"},
    {"NAME": "django.contrib.auth.password_validation.MinimumLengthValidator"},
    {"NAME": "django.contrib.auth.password_validation.CommonPasswordValidator"},
    {"NAME": "django.contrib.auth.password_validation.NumericPasswordValidator"},
]

LANGUAGE_CODE = "en-us"
TIME_ZONE = os.getenv("DJANGO_TIME_ZONE", "America/New_York")
USE_I18N = True
USE_TZ = True

STATIC_URL = "static/"
STATICFILES_DIRS = [BASE_DIR / "static"]
STATIC_ROOT = BASE_DIR / "staticfiles"

MEDIA_URL = "media/"
MEDIA_ROOT = Path(os.getenv("DJANGO_MEDIA_ROOT", str(BASE_DIR / "media")))
PUBLIC_BASE_URL = os.getenv("PUBLIC_BASE_URL", "https://ops.qmlfleet2.com").rstrip("/")

USE_SPACES = os.getenv("USE_SPACES", "false").strip().lower() in ("true", "1", "yes")


def build_storages_config(
    env: Mapping[str, str] | None = None,
    *,
    is_testing: bool = False,
) -> dict:
    """Build Django 5.2 STORAGES configuration for local FileSystemStorage or DO Spaces."""
    source = os.environ if env is None else env
    use_spaces = str(source.get("USE_SPACES", "false")).strip().lower() in (
        "true",
        "1",
        "yes",
    )

    staticfiles_backend = (
        "whitenoise.storage.CompressedStaticFilesStorage"
        if is_testing
        else "whitenoise.storage.CompressedManifestStaticFilesStorage"
    )

    if use_spaces:
        default_storage = {
            "BACKEND": "storages.backends.s3.S3Storage",
            "OPTIONS": {
                "bucket_name": str(source.get("SPACES_BUCKET_NAME", "")).strip(),
                "region_name": str(source.get("SPACES_REGION_NAME", "")).strip(),
                "endpoint_url": str(source.get("SPACES_ENDPOINT_URL", "")).strip(),
                "access_key": str(source.get("SPACES_ACCESS_KEY_ID", "")).strip(),
                "secret_key": str(source.get("SPACES_SECRET_ACCESS_KEY", "")).strip(),
                "default_acl": "private",
                "querystring_auth": True,
                "file_overwrite": False,
                "signature_version": "s3v4",
                "addressing_style": "virtual",
            },
        }
    else:
        default_storage = {
            "BACKEND": "django.core.files.storage.FileSystemStorage",
        }

    return {
        "default": default_storage,
        "staticfiles": {
            "BACKEND": staticfiles_backend,
        },
    }


# Prevent boto3>=1.36 checksum header mismatches against DigitalOcean Spaces
if USE_SPACES:
    os.environ.setdefault("AWS_REQUEST_CHECKSUM_CALCULATION", "when_required")
    os.environ.setdefault("AWS_RESPONSE_CHECKSUM_VALIDATION", "when_required")

STORAGES = build_storages_config(is_testing=IS_TESTING)

DEFAULT_AUTO_FIELD = "django.db.models.BigAutoField"

# Authentication routing (self-registration disabled)
LOGIN_URL = "/login/"
LOGIN_REDIRECT_URL = "/ops/"
LOGOUT_REDIRECT_URL = "/login/"

# 7-day bounded mobile/PWA session (non-sliding cap, zero extra DB write per request)
SESSION_COOKIE_AGE = 60 * 60 * 24 * 7  # 604800 seconds
SESSION_EXPIRE_AT_BROWSER_CLOSE = False
SESSION_SAVE_EVERY_REQUEST = False
SESSION_COOKIE_SECURE = not DEBUG
SESSION_COOKIE_HTTPONLY = True
SESSION_COOKIE_SAMESITE = "Lax"

# Required for split-screen same-origin PDF/email iframe previews
# (templates/contracts/detail.html, templates/contracts/upload.html, templates/crm/inventory_report.html)
X_FRAME_OPTIONS = "SAMEORIGIN"

# Login brute-force protection (django-axes 8.3.1, cache-backed across all Gunicorn workers)
# Disabled by default during pytest so legacy tests using Django Client.login(request=None)
# do not raise AxesBackendRequestParameterRequired; explicitly enabled in security tests.
AXES_ENABLED = not IS_TESTING
AXES_HANDLER = "axes.handlers.cache.AxesCacheHandler"
AXES_FAILURE_LIMIT = 8
AXES_COOLOFF_TIME = 0.5  # 30 minutes
AXES_LOCKOUT_PARAMETERS = [["username", "ip_address"]]
AXES_RESET_ON_SUCCESS = True
AXES_IPWARE_PROXY_COUNT = 1
AXES_IPWARE_META_PRECEDENCE_ORDER = ["HTTP_X_FORWARDED_FOR", "REMOTE_ADDR"]
AXES_CLIENT_IP_CALLABLE = "apps.core.security.get_client_ip"
AXES_LOCKOUT_TEMPLATE = "registration/lockout.html"
AXES_HTTP_RESPONSE_CODE = 429

# Mandatory TOTP MFA (django-otp 1.8.1) for privileged roles (Admin, Superuser, Finance Gate, /admin/)
OTP_TOTP_ISSUER = "Fleet 2.0 (QML)"
OTP_TOTP_THROTTLE_FACTOR = 1
OTP_STATIC_THROTTLE_FACTOR = 1
FLEET2_ENFORCE_PRIVILEGED_MFA = (
    False
    if IS_TESTING
    else os.getenv("DJANGO_ENFORCE_PRIVILEGED_MFA", "True").strip().lower()
    in ("true", "1", "yes")
)

# Production security hardening when DJANGO_DEBUG=False
if not DEBUG:
    # Caddy terminates TLS and redirects HTTP->HTTPS; keep False so local 127.0.0.1 /healthz/ returns 200
    SECURE_SSL_REDIRECT = False
    SECURE_PROXY_SSL_HEADER = ("HTTP_X_FORWARDED_PROTO", "https")
    SESSION_COOKIE_SECURE = True
    CSRF_COOKIE_SECURE = True
    SECURE_CONTENT_TYPE_NOSNIFF = True
    SECURE_HSTS_SECONDS = 31536000
    # Confirmed all qmlfleet2.com hosts run exclusively on HTTPS (ops.qmlfleet2.com via Caddy)
    SECURE_HSTS_INCLUDE_SUBDOMAINS = True

# Intentional production deploy-check silences:
# - security.W008: Caddy terminates TLS and enforces HTTP->HTTPS redirect at the edge; keeping
#   SECURE_SSL_REDIRECT=False preserves local 127.0.0.1:8000 /healthz/ HTTP 200 checks.
# - security.W019: X_FRAME_OPTIONS="SAMEORIGIN" is intentionally required for same-origin
#   PDF & email <iframe> previews (contracts/detail.html, contracts/upload.html, crm/inventory_report.html).
# - security.W021: Intentional no HSTS browser preload submission (SECURE_HSTS_PRELOAD left False).
# - axes.W001: Single-node 2 GB Droplet shares FileBasedCache (/tmp/fleet2_django_cache) across all 3
#   Gunicorn workers (and LocMemCache in pytest) to avoid Redis RAM overhead and Postgres write churn.
SILENCED_SYSTEM_CHECKS = [
    "security.W008",
    "security.W019",
    "security.W021",
    "axes.W001",
]

# Structured security & axes logging to stdout/stderr (captured by systemd journald)
LOGGING = {
    "version": 1,
    "disable_existing_loggers": False,
    "formatters": {
        "security": {
            "format": "[%(asctime)s] %(levelname)s %(name)s: %(message)s",
        },
    },
    "handlers": {
        "console": {
            "class": "logging.StreamHandler",
            "formatter": "security",
        },
    },
    "loggers": {
        "fleet2.security": {
            "handlers": ["console"],
            "level": "INFO",
            "propagate": IS_TESTING,
        },
        "axes": {
            "handlers": ["console"],
            "level": "WARNING",
            "propagate": False,
        },
    },
}

# Email / SMTP & Notification Settings
SETTINGS_ENCRYPTION_KEY = os.getenv("SETTINGS_ENCRYPTION_KEY", "")
EMAIL_HOST = os.getenv("EMAIL_HOST", "smtp.gmail.com")
EMAIL_PORT = int(os.getenv("EMAIL_PORT", "587") or "587")
EMAIL_HOST_USER = os.getenv("EMAIL_HOST_USER", "drive@qmltaxi.com")
EMAIL_HOST_PASSWORD = os.getenv("EMAIL_HOST_PASSWORD", "")
EMAIL_USE_TLS = os.getenv("EMAIL_USE_TLS", "True").lower() in ("true", "1", "yes")
DEFAULT_FROM_EMAIL = os.getenv("DEFAULT_FROM_EMAIL", "Queens Medallion Leasing <drive@qmltaxi.com>")
EMAIL_BACKEND = (
    "django.core.mail.backends.smtp.EmailBackend"
    if (EMAIL_HOST and EMAIL_HOST_PASSWORD)
    else "django.core.mail.backends.console.EmailBackend"
)

CONTRACTS_OPS_EMAILS = [
    email.strip()
    for email in os.getenv("CONTRACTS_OPS_EMAILS", "").split(",")
    if email.strip()
]
CONTRACTS_MGMT_EMAILS = [
    email.strip()
    for email in os.getenv("CONTRACTS_MGMT_EMAILS", "").split(",")
    if email.strip()
]
CONTRACTS_MGMT_SMS_NUMBERS = [
    phone.strip()
    for phone in os.getenv("CONTRACTS_MGMT_SMS_NUMBERS", "").split(",")
    if phone.strip()
]

# Optional JustCall SMS configuration for urgent contract escalations
JUSTCALL_API_KEY = os.getenv("JUSTCALL_API_KEY", "")
JUSTCALL_API_SECRET = os.getenv("JUSTCALL_API_SECRET", "")
JUSTCALL_FROM_NUMBER = os.getenv("JUSTCALL_FROM_NUMBER", "")

# Optional Retell AI webhook verification fallback key (DB AfterHoursSettings preferred)
RETELL_API_KEY = os.getenv("RETELL_API_KEY", "")

# Bearer tokens for automated Liability Policy API imports
HEREFORD_IMPORT_TOKEN = os.getenv("FLEET2_HEREFORD_IMPORT_TOKEN", "").strip()
ATIC_IMPORT_TOKEN = (
    os.getenv("ATIC_IMPORT_TOKEN", "").strip()
    or os.getenv("FLEET2_ATIC_IMPORT_TOKEN", "").strip()
)
