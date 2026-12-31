from django import forms
from django.contrib.auth.password_validation import validate_password
from django.contrib.auth.validators import UnicodeUsernameValidator
from django.db.models import Q

from apps.core.models import (
    DashboardSettings,
    OpsModuleSettings,
    TenantConfig,
    User,
    normalize_public_base_url,
    validate_emergency_sms_prefix,
    validate_safe_logo_path,
)
from apps.core.modules import (
    ACCESS_EDIT,
    ACCESS_NONE,
    ACCESS_READ_ONLY,
    VALID_ACCESS_LEVELS,
    get_finance_module_keys,
    get_live_modules,
    get_operations_module_keys,
    get_valid_module_keys,
)
from apps.core.permissions import ADMIN_GROUP_NAME
from apps.core.themes import DEFAULT_THEME_KEY, THEME_CHOICES, THEME_KEYS

STAFF_ROLE_ADMIN = "Admin"
STAFF_ROLE_OPERATIONS = "Operations"
STAFF_ROLE_READ_ONLY = "Read-Only"

MANAGED_ROLE_GROUPS = (
    STAFF_ROLE_ADMIN,
    STAFF_ROLE_OPERATIONS,
    STAFF_ROLE_READ_ONLY,
)

ALL_STAFF_ROLE_GROUPS = (
    STAFF_ROLE_ADMIN,
    STAFF_ROLE_OPERATIONS,
    STAFF_ROLE_READ_ONLY,
    "Customer Service",
    "Executive",
)

STAFF_ROLE_CHOICES = [
    (STAFF_ROLE_ADMIN, "Admin"),
    (STAFF_ROLE_OPERATIONS, "Operations"),
    (STAFF_ROLE_READ_ONLY, "Read-Only"),
]

_username_validator = UnicodeUsernameValidator()


def get_user_staff_role(user: User) -> str:
    """Return the user's primary managed staff role label for display and editing."""
    group_names = {g.name for g in user.groups.all()}
    if STAFF_ROLE_ADMIN in group_names:
        return STAFF_ROLE_ADMIN
    if STAFF_ROLE_OPERATIONS in group_names:
        return STAFF_ROLE_OPERATIONS
    if STAFF_ROLE_READ_ONLY in group_names:
        return STAFF_ROLE_READ_ONLY
    if user.is_superuser:
        return STAFF_ROLE_ADMIN
    if "Customer Service" in group_names or "Executive" in group_names:
        return STAFF_ROLE_READ_ONLY
    return STAFF_ROLE_READ_ONLY


def user_is_active_admin(user: User) -> bool:
    """Return True if target user is an active STAFF user with Admin group or superuser flag."""
    if not user.is_active or user.user_type != User.UserType.STAFF:
        return False
    return bool(user.is_superuser or user.groups.filter(name=ADMIN_GROUP_NAME).exists())


def count_other_active_admins(exclude_user_id: int) -> int:
    """Count active STAFF Admin/superuser accounts excluding a given user ID."""
    return (
        User.objects.filter(user_type=User.UserType.STAFF, is_active=True)
        .filter(Q(is_superuser=True) | Q(groups__name=ADMIN_GROUP_NAME))
        .exclude(pk=exclude_user_id)
        .distinct()
        .count()
    )


def parse_module_matrix_from_post(
    post_data,
    *,
    role: str,
    actor_is_superuser: bool,
    existing_ops_map: dict[str, str] | None = None,
    existing_finance_access: bool = False,
    existing_finance_map: dict[str, str] | None = None,
) -> tuple[dict[str, str], bool, dict[str, str]]:
    """
    Parse per-module 3-state permissions (NONE / READ_ONLY / EDIT) and Finance Gate from POST.

    Supports both:
    - Modern 3-state matrix inputs: `mod_<key>` in {NONE, READ_ONLY, EDIT} + `has_finance_access`
    - Legacy checkbox fallback (`modules=[...]` when no `mod_<key>` keys are submitted)

    Enforces strict anti-escalation:
    - Non-superusers can NEVER change `has_finance_access` or any Finance module permissions
      (existing values are preserved untouched on edit; False / {} on create).
    - When `has_finance_access` is False, all Finance module permissions are cleared to {}.
    """
    ops_keys = get_operations_module_keys()
    fin_keys = get_finance_module_keys()

    has_matrix_ops_inputs = any(f"mod_{k}" in post_data for k in ops_keys)
    has_legacy_modules = "modules" in post_data

    ops_map: dict[str, str] = {}
    if has_matrix_ops_inputs:
        for key in sorted(ops_keys):
            raw = (post_data.get(f"mod_{key}") or ACCESS_NONE).strip().upper()
            if raw not in VALID_ACCESS_LEVELS:
                raw = ACCESS_NONE
            if raw in (ACCESS_READ_ONLY, ACCESS_EDIT):
                ops_map[key] = raw
    elif has_legacy_modules:
        if role == STAFF_ROLE_ADMIN:
            ops_map = {k: ACCESS_EDIT for k in sorted(ops_keys)}
        else:
            default_level = (
                ACCESS_READ_ONLY if role == STAFF_ROLE_READ_ONLY else ACCESS_EDIT
            )
            selected = set(post_data.getlist("modules")) & ops_keys
            for key in sorted(selected):
                ops_map[key] = default_level
    else:
        if role == STAFF_ROLE_ADMIN:
            ops_map = {k: ACCESS_EDIT for k in sorted(ops_keys)}
        elif existing_ops_map is not None:
            # Preserve existing ops modules when only profile/role changed without matrix inputs
            if role == STAFF_ROLE_READ_ONLY:
                ops_map = {
                    k: ACCESS_READ_ONLY
                    for k in sorted(set(existing_ops_map.keys()) & ops_keys)
                }
            else:
                ops_map = {
                    k: v
                    for k, v in existing_ops_map.items()
                    if k in ops_keys and v in (ACCESS_READ_ONLY, ACCESS_EDIT)
                }
        else:
            ops_map = {}

    if not actor_is_superuser:
        # Strict anti-escalation: preserve existing finance state untouched
        preserved_fin_access = bool(existing_finance_access)
        preserved_fin_map = (
            {
                k: v
                for k, v in (existing_finance_map or {}).items()
                if k in fin_keys and v in (ACCESS_READ_ONLY, ACCESS_EDIT)
            }
            if preserved_fin_access
            else {}
        )
        return ops_map, preserved_fin_access, preserved_fin_map

    # Superuser may grant or revoke Finance Gate and Finance module levels
    raw_fin_flag = (post_data.get("has_finance_access") or "").strip().lower()
    new_finance_access = raw_fin_flag in ("1", "true", "on", "yes")
    fin_map: dict[str, str] = {}
    if new_finance_access:
        for key in sorted(fin_keys):
            raw = (post_data.get(f"mod_{key}") or ACCESS_NONE).strip().upper()
            if raw in (ACCESS_READ_ONLY, ACCESS_EDIT):
                fin_map[key] = raw

    return ops_map, new_finance_access, fin_map


class StaffCreateForm(forms.Form):
    username = forms.CharField(max_length=150)
    first_name = forms.CharField(max_length=150, required=False)
    last_name = forms.CharField(max_length=150, required=False)
    email = forms.EmailField(required=False)
    role = forms.ChoiceField(choices=STAFF_ROLE_CHOICES, initial=STAFF_ROLE_OPERATIONS)
    modules = forms.MultipleChoiceField(
        choices=(),
        widget=forms.CheckboxSelectMultiple,
        required=False,
    )
    password = forms.CharField(max_length=128)

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        live_modules = get_live_modules()
        self.fields["modules"].choices = [(m["key"], m["label"]) for m in live_modules]

    def clean_modules(self):
        selected = self.cleaned_data.get("modules") or []
        valid_keys = get_valid_module_keys()
        invalid = [k for k in selected if k not in valid_keys]
        if invalid:
            raise forms.ValidationError(f"Unknown module(s): {', '.join(invalid)}")
        return sorted(set(selected))

    def clean_username(self):
        raw = (self.cleaned_data.get("username") or "").strip().lower()
        if not raw:
            raise forms.ValidationError("Username is required.")
        _username_validator(raw)
        if User.objects.filter(username__iexact=raw).exists():
            raise forms.ValidationError(
                f"A user with username '{raw}' already exists."
            )
        return raw

    def clean_first_name(self):
        return (self.cleaned_data.get("first_name") or "").strip()

    def clean_last_name(self):
        return (self.cleaned_data.get("last_name") or "").strip()

    def clean_email(self):
        return (self.cleaned_data.get("email") or "").strip().lower()

    def clean(self):
        cleaned = super().clean()
        password = cleaned.get("password")
        if password:
            candidate = User(
                username=cleaned.get("username") or "",
                first_name=cleaned.get("first_name") or "",
                last_name=cleaned.get("last_name") or "",
                email=cleaned.get("email") or "",
            )
            try:
                validate_password(password, user=candidate)
            except forms.ValidationError as exc:
                self.add_error("password", exc)
        return cleaned


class StaffEditForm(forms.Form):
    first_name = forms.CharField(max_length=150, required=False)
    last_name = forms.CharField(max_length=150, required=False)
    email = forms.EmailField(required=False)
    role = forms.ChoiceField(choices=STAFF_ROLE_CHOICES)
    modules = forms.MultipleChoiceField(
        choices=(),
        widget=forms.CheckboxSelectMultiple,
        required=False,
    )

    def __init__(self, *args, actor: User, target_user: User, **kwargs):
        self.actor = actor
        self.target_user = target_user
        super().__init__(*args, **kwargs)
        live_modules = get_live_modules()
        self.fields["modules"].choices = [(m["key"], m["label"]) for m in live_modules]

    def clean_modules(self):
        selected = self.cleaned_data.get("modules") or []
        valid_keys = get_valid_module_keys()
        invalid = [k for k in selected if k not in valid_keys]
        if invalid:
            raise forms.ValidationError(f"Unknown module(s): {', '.join(invalid)}")
        return sorted(set(selected))

    def clean_first_name(self):
        return (self.cleaned_data.get("first_name") or "").strip()

    def clean_last_name(self):
        return (self.cleaned_data.get("last_name") or "").strip()

    def clean_email(self):
        return (self.cleaned_data.get("email") or "").strip().lower()

    def clean_role(self):
        new_role = self.cleaned_data.get("role")
        old_role = get_user_staff_role(self.target_user)

        if old_role == STAFF_ROLE_ADMIN and new_role != STAFF_ROLE_ADMIN:
            if self.target_user.pk == self.actor.pk:
                raise forms.ValidationError(
                    "You cannot remove your own Admin role."
                )
            if (
                user_is_active_admin(self.target_user)
                and count_other_active_admins(self.target_user.pk) == 0
            ):
                raise forms.ValidationError(
                    "Cannot demote the last active Admin account."
                )

        return new_role


class StaffPasswordResetForm(forms.Form):
    new_password = forms.CharField(max_length=128)

    def __init__(self, *args, target_user: User, **kwargs):
        self.target_user = target_user
        super().__init__(*args, **kwargs)

    def clean_new_password(self):
        password = self.cleaned_data.get("new_password") or ""
        validate_password(password, user=self.target_user)
        return password


_SETTINGS_INPUT_CSS = (
    "w-full rounded-lg border border-slate-300 bg-white px-3 py-2 text-sm "
    "text-slate-900 focus:outline-none focus:ring-2 focus:ring-slate-900"
)
_SETTINGS_CHECKBOX_CSS = "h-4 w-4 rounded border-slate-300 text-slate-900 focus:ring-slate-900"


class DashboardSettingsForm(forms.ModelForm):
    tlc_inspection_warn_days = forms.IntegerField(
        required=False,
        min_value=1,
        max_value=365,
        widget=forms.NumberInput(
            attrs={"class": _SETTINGS_INPUT_CSS, "min": 1, "max": 365}
        ),
    )
    mile_run_warn_days = forms.IntegerField(
        required=False,
        min_value=1,
        max_value=365,
        widget=forms.NumberInput(
            attrs={"class": _SETTINGS_INPUT_CSS, "min": 1, "max": 365}
        ),
    )
    state_inspection_warn_days = forms.IntegerField(
        required=False,
        min_value=1,
        max_value=365,
        widget=forms.NumberInput(
            attrs={"class": _SETTINGS_INPUT_CSS, "min": 1, "max": 365}
        ),
    )

    class Meta:
        model = DashboardSettings
        fields = [
            "bekmans_stale_minutes",
            "tlc_inspection_warn_days",
            "mile_run_warn_days",
            "state_inspection_warn_days",
            "show_finance_scorecards",
            "show_operations_scorecards",
            "announcement_banner",
        ]
        widgets = {
            "bekmans_stale_minutes": forms.NumberInput(
                attrs={"class": _SETTINGS_INPUT_CSS, "min": 1, "max": 1440}
            ),
            "show_finance_scorecards": forms.CheckboxInput(
                attrs={"class": _SETTINGS_CHECKBOX_CSS}
            ),
            "show_operations_scorecards": forms.CheckboxInput(
                attrs={"class": _SETTINGS_CHECKBOX_CSS}
            ),
            "announcement_banner": forms.TextInput(
                attrs={
                    "class": _SETTINGS_INPUT_CSS,
                    "placeholder": "Optional staff-wide alert banner shown below the header",
                }
            ),
        }

    def clean_bekmans_stale_minutes(self):
        val = self.cleaned_data.get("bekmans_stale_minutes")
        if val is None or int(val) < 1 or int(val) > 1440:
            raise forms.ValidationError("Stale threshold must be between 1 and 1440 minutes.")
        return int(val)

    def _clean_warn_days(self, field_name: str, label: str, fallback: int) -> int:
        val = self.cleaned_data.get(field_name)
        if val is None:
            existing = getattr(self.instance, field_name, None)
            return int(existing) if existing is not None else fallback
        if int(val) < 1 or int(val) > 365:
            raise forms.ValidationError(f"{label} warn days must be between 1 and 365.")
        return int(val)

    def clean_tlc_inspection_warn_days(self):
        return self._clean_warn_days("tlc_inspection_warn_days", "TLC Inspection", 14)

    def clean_mile_run_warn_days(self):
        return self._clean_warn_days("mile_run_warn_days", "Mile Run", 14)

    def clean_state_inspection_warn_days(self):
        return self._clean_warn_days("state_inspection_warn_days", "State Inspection", 30)

    def clean_announcement_banner(self):
        return (self.cleaned_data.get("announcement_banner") or "").strip()[:255]


class OpsModuleSettingsForm(forms.ModelForm):
    PAGE_SIZE_CHOICES = [
        (25, "25 rows / page"),
        (50, "50 rows / page (Recommended)"),
        (100, "100 rows / page"),
    ]
    default_page_size = forms.TypedChoiceField(
        choices=PAGE_SIZE_CHOICES,
        coerce=int,
        widget=forms.Select(attrs={"class": _SETTINGS_INPUT_CSS}),
    )

    class Meta:
        model = OpsModuleSettings
        fields = [
            "default_page_size",
            "auto_sync_downstream_on_bekmans",
        ]
        widgets = {
            "auto_sync_downstream_on_bekmans": forms.CheckboxInput(
                attrs={"class": _SETTINGS_CHECKBOX_CSS}
            ),
        }


class TenantConfigForm(forms.ModelForm):
    """
    Enterprise Tenant & Branding configuration form with strict Superuser vs. Full Admin tiering.
    Non-superuser Admins can edit operational branding/contact fields; Superuser-only infra fields
    are disabled in UI AND locked server-side in clean() against forged POST payloads.
    """

    public_base_url = forms.URLField(
        max_length=255,
        assume_scheme="https",
        widget=forms.URLInput(
            attrs={
                "class": _SETTINGS_INPUT_CSS,
                "placeholder": "https://ops.qmlfleet2.com",
            }
        ),
    )
    default_theme = forms.ChoiceField(
        choices=THEME_CHOICES,
        required=False,
        widget=forms.RadioSelect,
    )

    class Meta:
        model = TenantConfig
        fields = list(TenantConfig.ALL_CONFIG_FIELDS)
        widgets = {
            "company_name": forms.TextInput(attrs={"class": _SETTINGS_INPUT_CSS}),
            "short_name": forms.TextInput(attrs={"class": _SETTINGS_INPUT_CSS}),
            "public_base_url": forms.URLInput(
                attrs={
                    "class": _SETTINGS_INPUT_CSS,
                    "placeholder": "https://ops.qmlfleet2.com",
                }
            ),
            "support_phone": forms.TextInput(
                attrs={"class": _SETTINGS_INPUT_CSS, "placeholder": "(718) 784-9292"}
            ),
            "leasing_phone": forms.TextInput(
                attrs={"class": _SETTINGS_INPUT_CSS, "placeholder": "917-310-0331"}
            ),
            "office_address_full": forms.TextInput(attrs={"class": _SETTINGS_INPUT_CSS}),
            "office_address_short": forms.TextInput(attrs={"class": _SETTINGS_INPUT_CSS}),
            "default_system_email": forms.EmailInput(attrs={"class": _SETTINGS_INPUT_CSS}),
            "default_driver_email": forms.EmailInput(attrs={"class": _SETTINGS_INPUT_CSS}),
            "emergency_alert_email": forms.EmailInput(attrs={"class": _SETTINGS_INPUT_CSS}),
            "otp_totp_issuer": forms.TextInput(attrs={"class": _SETTINGS_INPUT_CSS}),
            "emergency_sms_prefix": forms.TextInput(
                attrs={
                    "class": _SETTINGS_INPUT_CSS + " font-mono",
                    "maxlength": 20,
                    "placeholder": "QML",
                }
            ),
            "logo_path": forms.TextInput(
                attrs={
                    "class": _SETTINGS_INPUT_CSS + " font-mono",
                    "placeholder": "icons/icon-192.png (optional)",
                }
            ),
        }

    def __init__(self, *args, actor_is_superuser: bool = False, **kwargs):
        super().__init__(*args, **kwargs)
        self.actor_is_superuser = bool(actor_is_superuser)
        if not self.actor_is_superuser:
            for field_name in TenantConfig.SUPERUSER_ONLY_FIELDS:
                if field_name in self.fields:
                    self.fields[field_name].disabled = True
                    self.fields[field_name].required = False

    def clean_public_base_url(self):
        if not self.actor_is_superuser and self.instance and self.instance.pk:
            return normalize_public_base_url(self.instance.public_base_url)
        val = (self.cleaned_data.get("public_base_url") or "").strip().rstrip("/")
        if not val or not val.startswith(("http://", "https://")):
            raise forms.ValidationError("Public Base URL must start with https:// or http://.")
        return val

    def clean_emergency_sms_prefix(self):
        return validate_emergency_sms_prefix(
            self.cleaned_data.get("emergency_sms_prefix") or ""
        )

    def clean_logo_path(self):
        return validate_safe_logo_path(
            self.cleaned_data.get("logo_path") or "",
            require_exists=True,
        )

    def clean_default_theme(self):
        raw = (self.cleaned_data.get("default_theme") or "").strip().lower()
        if not raw:
            if self.instance and self.instance.pk and self.instance.default_theme in THEME_KEYS:
                return self.instance.default_theme
            return DEFAULT_THEME_KEY
        if raw not in THEME_KEYS:
            raise forms.ValidationError("Select a valid Fleet 2.0 color theme.")
        return raw

    def clean(self):
        cleaned = super().clean()
        if not self.actor_is_superuser and self.instance and self.instance.pk:
            # Defense-in-depth: restore all Superuser-only fields verbatim from DB instance
            for field_name in TenantConfig.SUPERUSER_ONLY_FIELDS:
                cleaned[field_name] = getattr(self.instance, field_name)
        return cleaned
