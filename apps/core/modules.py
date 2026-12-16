from apps.core.models import StaffModuleAccess, User

ADMIN_GROUP_NAME = "Admin"

FINANCE_CATEGORY = "finance"
OPERATIONS_CATEGORY = "operations"

ACCESS_NONE = "NONE"
ACCESS_READ_ONLY = StaffModuleAccess.AccessLevel.READ_ONLY
ACCESS_EDIT = StaffModuleAccess.AccessLevel.EDIT
VALID_ACCESS_LEVELS = (ACCESS_NONE, ACCESS_READ_ONLY, ACCESS_EDIT)

MODULE_REGISTRY = (
    {
        "key": "contracts",
        "label": "Medallion Owner Contracts",
        "description": "Owner contracts, PDF uploads, exemptions, and Bekman's Cleanup.",
        "url_name": "contracts_dashboard",
        "category": OPERATIONS_CATEGORY,
        "is_live": True,
    },
    {
        "key": "driver_audit",
        "label": "Driver Lease Audit",
        "description": "Audits primary active Bekman's drivers and flags missing Medallion Lease charges.",
        "url_name": "driver_audit:dashboard",
        "category": OPERATIONS_CATEGORY,
        "is_live": True,
    },
    {
        "key": "savings",
        "label": "Driver Savings",
        "description": "Driver savings balances, negative balance alerts, active savings presets, and printable hack license statements.",
        "url_name": "savings:dashboard",
        "category": OPERATIONS_CATEGORY,
        "is_live": True,
    },
    {
        "key": "hack_ups",
        "label": "Hack Ups",
        "description": "Tracks new car and re-hack build stages, TLC appointments, reservations, and lease handoffs.",
        "url_name": "hack_ups:dashboard",
        "category": OPERATIONS_CATEGORY,
        "is_live": True,
    },
    {
        "key": "balances",
        "label": "Driver Balances",
        "description": "Weekly Monday 8 AM driver balance collections tracker enriched with live 5-minute CC, installments, and savings.",
        "url_name": "balances:dashboard",
        "category": OPERATIONS_CATEGORY,
        "is_live": True,
    },
    {
        "key": "check_ins",
        "label": "Check-In",
        "description": "Visitor check-in, live Bekman's hack lookup, rep/group assignment with Slack alerts, and service completion queue.",
        "url_name": "check_ins:dashboard",
        "category": OPERATIONS_CATEGORY,
        "is_live": True,
    },
    {
        "key": "driver_requests",
        "label": "Add / Remove Drivers",
        "description": "Driver addition and removal queue with live Bekman's driver counts, MVR tracking, and fulfillment checkoffs.",
        "url_name": "driver_requests:dashboard",
        "category": OPERATIONS_CATEGORY,
        "is_live": True,
    },
    {
        "key": "sms",
        "label": "SMS & Email",
        "description": "JustCall SMS/MMS, Driver Emailing (drive@qmltaxi.com), scheduled fleet sends, templates, and inspection automations.",
        "url_name": "sms:dashboard",
        "category": OPERATIONS_CATEGORY,
        "is_live": True,
    },
    {
        "key": "insurance_ops",
        "label": "Insurance & Surcharges",
        "description": "Medallion-first driver surcharges, Bekman's lease-note cross-checks, and carrier surcharge gap alerts.",
        "url_name": "insurance:ops_dashboard",
        "category": OPERATIONS_CATEGORY,
        "is_live": True,
    },
    {
        "key": "crm",
        "label": "CRM",
        "description": "Leasing pipeline, vehicle returns & inventory turnover, insurance handoff validation, and driver contacts.",
        "url_name": "crm:dashboard",
        "category": OPERATIONS_CATEGORY,
        "is_live": True,
    },
    {
        "key": "tif",
        "label": "TIF Payments",
        "description": "TLC TIF WAV hack-up grants, 16-quarter operational payments, live 750-trip pace tracker, Bank ACH posting, and annual revenue forecast.",
        "url_name": "tif:dashboard",
        "category": FINANCE_CATEGORY,
        "is_live": True,
    },
    {
        "key": "csuite",
        "label": "C-Suite Financials",
        "description": "Executive P&L, debt portfolio, medallion distributions & cap table, run-rate budget, and fleet growth model.",
        "url_name": "csuite:dashboard",
        "category": FINANCE_CATEGORY,
        "is_live": True,
    },
    {
        "key": "insurance_finance",
        "label": "Insurance Financials",
        "description": "Liability & Workers' Comp policies, commission-adjusted C-Suite feeds, WC due tracker, and Hereford statement uploads.",
        "url_name": "insurance:finance_dashboard",
        "category": FINANCE_CATEGORY,
        "is_live": True,
    },
)

MODULE_BY_KEY = {m["key"]: m for m in MODULE_REGISTRY}


def get_live_modules() -> tuple[dict, ...]:
    """Return all live modules across Operations and Finance."""
    return tuple(m for m in MODULE_REGISTRY if m.get("is_live"))


def get_operations_modules() -> tuple[dict, ...]:
    """Return live Operations modules."""
    return tuple(
        m
        for m in MODULE_REGISTRY
        if m.get("is_live") and m.get("category") == OPERATIONS_CATEGORY
    )


def get_finance_modules() -> tuple[dict, ...]:
    """Return live Finance-gated modules."""
    return tuple(
        m
        for m in MODULE_REGISTRY
        if m.get("is_live") and m.get("category") == FINANCE_CATEGORY
    )


def get_valid_module_keys() -> set[str]:
    """Return the set of all valid module keys from MODULE_REGISTRY."""
    return {m["key"] for m in MODULE_REGISTRY}


def is_finance_module(module_key: str) -> bool:
    """Return True if `module_key` belongs to the Finance-gated category."""
    mod = MODULE_BY_KEY.get(module_key)
    return bool(mod and mod.get("category") == FINANCE_CATEGORY)


def get_finance_module_keys() -> set[str]:
    """Return the set of live module keys in the Finance category."""
    return {m["key"] for m in get_finance_modules()}


def get_operations_module_keys() -> set[str]:
    """Return the set of live module keys in the Operations category."""
    return {m["key"] for m in get_operations_modules()}


def clear_user_permission_cache(user) -> None:
    """Clear per-request cached permission structures on a User instance."""
    for attr in ("_cached_module_access_map", "_cached_module_keys"):
        if hasattr(user, attr):
            delattr(user, attr)


def _is_active_staff(user) -> bool:
    if not getattr(user, "is_authenticated", False):
        return False
    if not getattr(user, "is_active", False):
        return False
    return getattr(user, "user_type", None) == User.UserType.STAFF


def is_admin_user(user) -> bool:
    """
    Return True if authenticated, active STAFF user is in Admin group or is_superuser.
    NOTE: Admin role does NOT bypass the Finance Gate unless user_has_finance_access(user) is True.
    """
    if not _is_active_staff(user):
        return False
    return bool(user.is_superuser or user.groups.filter(name=ADMIN_GROUP_NAME).exists())


def user_has_finance_access(user) -> bool:
    """
    Hard Finance Gate check:
    - False if unauthenticated, inactive, or not STAFF.
    - True if user.is_superuser.
    - Else True ONLY if explicitly granted has_finance_access=True by a Superuser.
    """
    if not _is_active_staff(user):
        return False
    if user.is_superuser:
        return True
    return bool(getattr(user, "has_finance_access", False))


def get_user_module_access_map(user) -> dict[str, str]:
    """
    Return a dict mapping each accessible live module_key -> access_level ("READ_ONLY" or "EDIT").
    Cached once per request on `user._cached_module_access_map`.
    """
    if not _is_active_staff(user):
        return {}

    live_keys = {m["key"] for m in get_live_modules()}
    if user.is_superuser:
        return {k: ACCESS_EDIT for k in live_keys}

    cached = getattr(user, "_cached_module_access_map", None)
    if cached is not None:
        return dict(cached)

    finance_allowed = user_has_finance_access(user)
    rows = StaffModuleAccess.objects.filter(
        user_id=user.pk,
        module_key__in=live_keys,
    ).values_list("module_key", "access_level")

    access_map: dict[str, str] = {}
    for key, level in rows:
        # Hard Finance Gate: ignore any finance row if user lacks Finance Gate authorization
        if is_finance_module(key) and not finance_allowed:
            continue
        if level in (ACCESS_READ_ONLY, ACCESS_EDIT):
            access_map[key] = level

    user._cached_module_access_map = access_map
    return dict(access_map)


def get_module_access_level(user, module_key: str) -> str:
    """
    Return "EDIT", "READ_ONLY", or "NONE" for `user` on `module_key`.
    - NONE if unauthenticated, inactive, non-STAFF, or unknown/non-live module_key.
    - EDIT if user.is_superuser.
    - Hard Finance Gate: NONE if Finance module and not user_has_finance_access(user).
    - Otherwise returns the user's explicit StaffModuleAccess level or NONE.
    """
    if not _is_active_staff(user):
        return ACCESS_NONE
    mod = MODULE_BY_KEY.get(module_key)
    if not mod or not mod.get("is_live"):
        return ACCESS_NONE
    if user.is_superuser:
        return ACCESS_EDIT
    if is_finance_module(module_key) and not user_has_finance_access(user):
        return ACCESS_NONE
    return get_user_module_access_map(user).get(module_key, ACCESS_NONE)


def has_module_access(user, module_key: str) -> bool:
    """Return True if user has READ_ONLY or EDIT access to `module_key`."""
    return get_module_access_level(user, module_key) in (ACCESS_READ_ONLY, ACCESS_EDIT)


def can_edit_module(user, module_key: str) -> bool:
    """Return True if user has EDIT access to `module_key`."""
    return get_module_access_level(user, module_key) == ACCESS_EDIT


def get_allowed_modules(user) -> set[str]:
    """Return the set of all live module keys accessible (READ_ONLY or EDIT) to `user`."""
    return set(get_user_module_access_map(user).keys())


def get_editable_modules(user) -> set[str]:
    """Return the set of live module keys where `user` has EDIT access."""
    return {
        k for k, lvl in get_user_module_access_map(user).items() if lvl == ACCESS_EDIT
    }


def get_allowed_operations_modules(user) -> set[str]:
    """Return accessible Operations module keys for `user`."""
    ops_keys = get_operations_module_keys()
    return get_allowed_modules(user) & ops_keys


def get_allowed_finance_modules(user) -> set[str]:
    """Return accessible Finance module keys for `user` (empty unless Finance Gate is authorized)."""
    if not user_has_finance_access(user):
        return set()
    fin_keys = get_finance_module_keys()
    return get_allowed_modules(user) & fin_keys


def can_manage_tif_settings(user) -> bool:
    """
    Return True if `user` can access/modify /ops/settings/tif/:
    - Superuser always True.
    - Non-superuser Admin ONLY if has_finance_access=True AND can_edit_module(user, "tif").
    """
    if not _is_active_staff(user):
        return False
    if user.is_superuser:
        return True
    return bool(
        is_admin_user(user)
        and user_has_finance_access(user)
        and can_edit_module(user, "tif")
    )


def get_user_module_keys(user) -> set[str]:
    """Backward-compatible alias for get_allowed_modules(user)."""
    return get_allowed_modules(user)
