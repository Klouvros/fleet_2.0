from apps.core.models import StaffModuleAccess, User

ADMIN_GROUP_NAME = "Admin"

MODULE_REGISTRY = (
    {
        "key": "contracts",
        "label": "Medallion Owner Contracts",
        "description": "Owner contracts, PDF uploads, exemptions, and Bekman's Cleanup.",
        "url_name": "contracts_dashboard",
        "is_live": True,
    },
    {
        "key": "driver_audit",
        "label": "Driver Lease Audit",
        "description": "Audits primary active Bekman's drivers and flags missing Medallion Lease charges.",
        "url_name": "driver_audit:dashboard",
        "is_live": True,
    },
    {
        "key": "savings",
        "label": "Driver Savings",
        "description": "Driver savings balances, negative balance alerts, active savings presets, and printable hack license statements.",
        "url_name": "savings:dashboard",
        "is_live": True,
    },
    {
        "key": "hack_ups",
        "label": "Hack Ups",
        "description": "Tracks new car and re-hack build stages, TLC appointments, reservations, and lease handoffs.",
        "url_name": "hack_ups:dashboard",
        "is_live": True,
    },
    {
        "key": "balances",
        "label": "Driver Balances",
        "description": "Weekly Monday 8 AM driver balance collections tracker enriched with live 5-minute CC, installments, and savings.",
        "url_name": "balances:dashboard",
        "is_live": True,
    },
    {
        "key": "check_ins",
        "label": "Check-In",
        "description": "Visitor check-in, live Bekman's hack lookup, rep/group assignment with Slack alerts, and service completion queue.",
        "url_name": "check_ins:dashboard",
        "is_live": True,
    },
    {
        "key": "driver_requests",
        "label": "Add / Remove Drivers",
        "description": "Driver addition and removal queue with live Bekman's driver counts, MVR tracking, and fulfillment checkoffs.",
        "url_name": "driver_requests:dashboard",
        "is_live": True,
    },
    {
        "key": "sms",
        "label": "JustCall SMS",
        "description": "Fleet batch SMS dispatch, direct texts, templates, opt-outs, upcoming inspection radar, and automated daily reminders.",
        "url_name": "sms:dashboard",
        "is_live": True,
    },
    {
        "key": "tif",
        "label": "TIF Payments",
        "description": "TLC TIF WAV hack-up grants, 16-quarter operational payments, live 750-trip pace tracker, Bank ACH posting, and annual revenue forecast.",
        "url_name": "tif:dashboard",
        "is_live": True,
    },
)

MODULE_BY_KEY = {m["key"]: m for m in MODULE_REGISTRY}


def get_live_modules() -> tuple[dict, ...]:
    """Return live operational modules shown in navigation and Staff & Access checkboxes."""
    return tuple(m for m in MODULE_REGISTRY if m.get("is_live"))


def get_valid_module_keys() -> set[str]:
    """Return the set of all valid module keys from MODULE_REGISTRY."""
    return {m["key"] for m in MODULE_REGISTRY}


def is_admin_user(user) -> bool:
    """Return True if authenticated, active STAFF user is in Admin group or is_superuser."""
    if not getattr(user, "is_authenticated", False):
        return False
    if not getattr(user, "is_active", False):
        return False
    if getattr(user, "user_type", None) != User.UserType.STAFF:
        return False
    return bool(user.is_superuser or user.groups.filter(name=ADMIN_GROUP_NAME).exists())


def get_user_module_keys(user) -> set[str]:
    """
    Return the set of live module keys accessible to `user`.
    - Admins/superusers automatically receive all live module keys.
    - Non-admin STAFF accounts query StaffModuleAccess once and cache the set
      on `user._cached_module_keys` for the request lifecycle.
    """
    if not getattr(user, "is_authenticated", False):
        return set()
    if not getattr(user, "is_active", False):
        return set()
    if getattr(user, "user_type", None) != User.UserType.STAFF:
        return set()

    if is_admin_user(user):
        return {m["key"] for m in get_live_modules()}

    cached = getattr(user, "_cached_module_keys", None)
    if cached is not None:
        return set(cached)

    live_keys = {m["key"] for m in get_live_modules()}
    granted = set(
        StaffModuleAccess.objects.filter(
            user_id=user.pk,
            module_key__in=live_keys,
        ).values_list("module_key", flat=True)
    )
    user._cached_module_keys = granted
    return set(granted)


def has_module_access(user, module_key: str) -> bool:
    """Return True if user is an active STAFF Admin or has explicit access to module_key."""
    if not getattr(user, "is_authenticated", False):
        return False
    if not getattr(user, "is_active", False):
        return False
    if getattr(user, "user_type", None) != User.UserType.STAFF:
        return False
    if is_admin_user(user):
        return True
    return module_key in get_user_module_keys(user)
