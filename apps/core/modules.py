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
        "active_prefix": "/ops/contracts/",
        "icon_path": "M9 12h6m-6 4h6m2 5H7a2 2 0 01-2-2V5a2 2 0 012-2h5.586a1 1 0 01.707.293l5.414 5.414a1 1 0 01.293.707V19a2 2 0 01-2 2z",
        "category": OPERATIONS_CATEGORY,
        "is_live": True,
    },
    {
        "key": "driver_audit",
        "label": "Driver Lease Audit",
        "description": "Audits primary active Bekman's drivers and flags missing Medallion Lease charges.",
        "url_name": "driver_audit:dashboard",
        "active_prefix": "/ops/driver-audit/",
        "icon_path": "M9 5H7a2 2 0 00-2 2v12a2 2 0 002 2h10a2 2 0 002-2V7a2 2 0 00-2-2h-2M9 5a2 2 0 002 2h2a2 2 0 002-2M9 5a2 2 0 012-2h2a2 2 0 012 2m-6 9l2 2 4-4",
        "category": OPERATIONS_CATEGORY,
        "is_live": True,
    },
    {
        "key": "savings",
        "label": "Driver Savings",
        "description": "Driver savings balances, negative balance alerts, active savings presets, and printable hack license statements.",
        "url_name": "savings:dashboard",
        "active_prefix": "/ops/savings/",
        "icon_path": "M12 8c-1.657 0-3 .895-3 2s1.343 2 3 2 3 .895 3 2-1.343 2-3 2m0-8c1.11 0 2.08.402 2.599 1M12 8V7m0 1v8m0 0v1m0-1c-1.11 0-2.08-.402-2.599-1M21 12a9 9 0 11-18 0 9 9 0 0118 0z",
        "category": OPERATIONS_CATEGORY,
        "is_live": True,
    },
    {
        "key": "hack_ups",
        "label": "Hack Ups",
        "description": "Tracks new car and re-hack build stages, TLC appointments, reservations, and lease handoffs.",
        "url_name": "hack_ups:dashboard",
        "active_prefix": "/ops/hack-ups/",
        "icon_path": "M8 17h.01M16 17h.01M3 13l1.5-4.5A2 2 0 016.4 7h11.2a2 2 0 011.9 1.5L21 13m-18 0v4a1 1 0 001 1h1a2 2 0 004 0h6a2 2 0 004 0h1a1 1 0 001-1v-4m-18 0h18",
        "category": OPERATIONS_CATEGORY,
        "is_live": True,
    },
    {
        "key": "balances",
        "label": "Driver Balances",
        "description": "Weekly Monday 8 AM driver balance collections tracker enriched with live 5-minute CC, installments, and savings.",
        "url_name": "balances:dashboard",
        "active_prefix": "/ops/balances/",
        "icon_path": "M17 9V7a2 2 0 00-2-2H5a2 2 0 00-2 2v6a2 2 0 002 2h2m2 4h10a2 2 0 002-2v-6a2 2 0 00-2-2H9a2 2 0 00-2 2v6a2 2 0 002 2zm7-5a2 2 0 11-4 0 2 2 0 014 0z",
        "category": OPERATIONS_CATEGORY,
        "is_live": True,
    },
    {
        "key": "check_ins",
        "label": "Office Check-In",
        "description": "Lobby / office visitor check-in, live Bekman's hack lookup, rep/group assignment with Slack alerts, and service completion queue.",
        "url_name": "check_ins:dashboard",
        "active_prefix": "/ops/check-ins/",
        "icon_path": "M9 5H7a2 2 0 00-2 2v12a2 2 0 002 2h10a2 2 0 002-2V7a2 2 0 00-2-2h-2M9 5a2 2 0 002 2h2a2 2 0 002-2M9 5a2 2 0 012-2h2a2 2 0 012 2m-3 7h3m-3 4h3m-6-4h.01M9 16h.01",
        "category": OPERATIONS_CATEGORY,
        "is_live": True,
    },
    {
        "key": "garage_check_in",
        "label": "Garage Check-In",
        "description": "Dedicated garage intake & checkout queue with live Bekman's inspection, mile run, and balance alerts.",
        "url_name": "garage_check_in:dashboard",
        "active_prefix": "/ops/garage-check-in/",
        "icon_path": "M14.7 6.3a1 1 0 000 1.4l1.6 1.6a1 1 0 001.4 0l3.77-3.77a6 6 0 01-7.94 7.94l-6.91 6.91a2.12 2.12 0 01-3-3l6.91-6.91a6 6 0 017.94-7.94l-3.76 3.76z",
        "category": OPERATIONS_CATEGORY,
        "is_live": True,
    },
    {
        "key": "driver_requests",
        "label": "Add / Remove Drivers",
        "description": "Driver addition and removal queue with live Bekman's driver counts, MVR tracking, and fulfillment checkoffs.",
        "url_name": "driver_requests:dashboard",
        "active_prefix": "/ops/add-remove-drivers/",
        "icon_path": "M18 9v3m0 0v3m0-3h3m-3 0h-3m-2-5a4 4 0 11-8 0 4 4 0 018 0zM3 20a6 6 0 0112 0v1H3v-1z",
        "category": OPERATIONS_CATEGORY,
        "is_live": True,
    },
    {
        "key": "sms",
        "label": "SMS & Email",
        "description": "JustCall SMS/MMS, Driver Emailing (drive@qmltaxi.com), scheduled fleet sends, templates, and daily reminder automations.",
        "url_name": "sms:dashboard",
        "active_prefix": "/ops/sms/",
        "icon_path": "M8 10h.01M12 10h.01M16 10h.01M21 12c0 4.418-4.03 8-9 8a9.863 9.863 0 01-4.255-.949L3 20l1.395-3.72C3.512 15.042 3 13.574 3 12c0-4.418 4.03-8 9-8s9 3.582 9 8z",
        "category": OPERATIONS_CATEGORY,
        "is_live": True,
    },
    {
        "key": "inspections",
        "label": "Inspections & Mile Runs",
        "description": "Fleet TLC inspections, mile runs, and NY State inspections with overdue/window tracking and 1-click SMS/Email handoff.",
        "url_name": "inspections:dashboard",
        "active_prefix": "/ops/inspections/",
        "icon_path": "M9 5H7a2 2 0 00-2 2v12a2 2 0 002 2h10a2 2 0 002-2V7a2 2 0 00-2-2h-2M9 5a2 2 0 002 2h2a2 2 0 002-2M9 5a2 2 0 012-2h2a2 2 0 012 2m-6 9l2 2 4-4",
        "category": OPERATIONS_CATEGORY,
        "is_live": True,
    },
    {
        "key": "insurance_ops",
        "label": "Insurance & Surcharges",
        "description": "Medallion-first driver surcharges, Bekman's lease-note cross-checks, and carrier surcharge gap alerts.",
        "url_name": "insurance:ops_dashboard",
        "active_prefix": "/ops/insurance/",
        "icon_path": "M9 12l2 2 4-4m5.618-4.016A11.955 11.955 0 0112 2.944a11.955 11.955 0 01-8.618 3.04A12.02 12.02 0 003 9c0 5.591 3.824 10.29 9 11.622 5.176-1.332 9-6.03 9-11.622 0-1.042-.133-2.052-.382-3.016z",
        "category": OPERATIONS_CATEGORY,
        "is_live": True,
    },
    {
        "key": "crm",
        "label": "CRM",
        "description": "Leasing pipeline, vehicle returns & inventory turnover, insurance handoff validation, and driver contacts.",
        "url_name": "crm:dashboard",
        "active_prefix": "/ops/crm/",
        "icon_path": "M17 20h5v-2a3 3 0 00-5.356-1.857M17 20H7m10 0v-2c0-.656-.126-1.283-.356-1.857M7 20H2v-2a3 3 0 015.356-1.857M7 20v-2c0-.656.126-1.283.356-1.857m0 0a5.002 5.002 0 019.288 0M15 7a3 3 0 11-6 0 3 3 0 016 0z",
        "category": OPERATIONS_CATEGORY,
        "is_live": True,
    },
    {
        "key": "crm_leads_setter",
        "label": "Leasing Lead Queue",
        "description": "Sandboxed QML driver leasing setter power queue for assigned leads, TLC verification, and appointment booking.",
        "url_name": "crm:lead_queue",
        "active_prefix": "/ops/crm/leads/queue/",
        "icon_path": "M3 5a2 2 0 012-2h3.28a1 1 0 01.948.684l1.498 4.493a1 1 0 01-.502 1.21l-2.257 1.13a11.042 11.042 0 005.516 5.516l1.13-2.257a1 1 0 011.21-.502l4.493 1.498a1 1 0 01.684.949V19a2 2 0 01-2 2h-1C9.716 21 3 14.284 3 6V5z",
        "category": OPERATIONS_CATEGORY,
        "is_live": True,
    },
    {
        "key": "after_hours",
        "label": "After-Hours AI",
        "description": "Retell AI after-hours receptionist call logs, emergency escalations, transcripts, and morning review queue.",
        "url_name": "after_hours:dashboard",
        "active_prefix": "/ops/after-hours/",
        "icon_path": "M3 5a2 2 0 012-2h3.28a1 1 0 01.948.684l1.498 4.493a1 1 0 01-.502 1.21l-2.257 1.13a11.042 11.042 0 005.516 5.516l1.13-2.257a1 1 0 011.21-.502l4.493 1.498a1 1 0 01.684.949V19a2 2 0 01-2 2h-1C9.716 21 3 14.284 3 6V5z",
        "category": OPERATIONS_CATEGORY,
        "is_live": True,
    },
    {
        "key": "parts_audit",
        "label": "Parts & Vendor Audit",
        "description": "Parts pricing audits, OE vs AF buying guide with VIN fitment, SKU mapping, and Bekman's parts ledger.",
        "url_name": "parts_audit:dashboard",
        "active_prefix": "/ops/parts-audit/",
        "icon_path": "M10.325 4.317c.426-1.756 2.924-1.756 3.35 0a1.724 1.724 0 002.573 1.066c1.543-.94 3.31.826 2.37 2.37a1.724 1.724 0 001.065 2.572c1.756.426 1.756 2.924 0 3.35a1.724 1.724 0 00-1.066 2.573c.94 1.543-.826 3.31-2.37 2.37a1.724 1.724 0 00-2.572 1.065c-.426 1.756-2.924 1.756-3.35 0a1.724 1.724 0 00-2.573-1.066c-1.543.94-3.31-.826-2.37-2.37a1.724 1.724 0 00-1.065-2.572c-1.756-.426-1.756-2.924 0-3.35a1.724 1.724 0 001.066-2.573c-.94-1.543.826-3.31 2.37-2.37.996.608 2.296.07 2.572-1.065z M15 12a3 3 0 11-6 0 3 3 0 016 0z",
        "category": OPERATIONS_CATEGORY,
        "is_live": True,
    },
    {
        "key": "statements",
        "label": "Weekly Statements",
        "description": "Reconciled weekly Primary medallion & Secondary driver PDF statements with automated 3:00 PM ET Gmail delivery.",
        "url_name": "statements:dashboard",
        "active_prefix": "/ops/statements/",
        "icon_path": "M9 12h6m-6 4h6m2 5H7a2 2 0 01-2-2V5a2 2 0 012-2h5.586a1 1 0 01.707.293l5.414 5.414a1 1 0 01.293.707V19a2 2 0 01-2 2z",
        "category": OPERATIONS_CATEGORY,
        "is_live": True,
    },
    {
        "key": "tif",
        "label": "TIF Payments",
        "description": "TLC TIF WAV hack-up grants, 16-quarter operational payments, live 750-trip pace tracker, Bank ACH posting, and annual revenue forecast.",
        "url_name": "tif:dashboard",
        "active_prefix": "/ops/tif/",
        "icon_path": "M9 14l6-6m-5.5.5h.01m4.99 5h.01M19 21V5a2 2 0 00-2-2H7a2 2 0 00-2 2v16l3.5-2 3.5 2 3.5-2 3.5 2z",
        "category": FINANCE_CATEGORY,
        "is_live": True,
    },
    {
        "key": "csuite",
        "label": "C-Suite Financials",
        "description": "Executive P&L, debt portfolio, medallion distributions & cap table, run-rate budget, and fleet growth model.",
        "url_name": "csuite:dashboard",
        "active_prefix": "/ops/finance/csuite/",
        "icon_path": "M9 14l6-6m-5.5.5h.01m4.99 5h.01M19 21V5a2 2 0 00-2-2H7a2 2 0 00-2 2v16l3.5-2 3.5 2 3.5-2 3.5 2z",
        "category": FINANCE_CATEGORY,
        "is_live": True,
    },
    {
        "key": "insurance_finance",
        "label": "Insurance Financials",
        "description": "Liability & Workers' Comp policies, commission-adjusted C-Suite feeds, WC due tracker, and Hereford statement uploads.",
        "url_name": "insurance:finance_dashboard",
        "active_prefix": "/ops/finance/insurance/",
        "icon_path": "M9 14l6-6m-5.5.5h.01m4.99 5h.01M19 21V5a2 2 0 00-2-2H7a2 2 0 00-2 2v16l3.5-2 3.5 2 3.5-2 3.5 2z",
        "category": FINANCE_CATEGORY,
        "is_live": True,
    },
    {
        "key": "tolls",
        "label": "Toll Transactions",
        "description": "Monitor unassigned E-ZPass toll crossings from Bekman's, review exposure by tag, and track auto-resolution once fixed in Bekman's.",
        "url_name": "tolls:dashboard",
        "active_prefix": "/ops/finance/tolls/",
        "icon_path": "M9 14l6-6m-5.5.5h.01m4.99 5h.01M19 21V5a2 2 0 00-2-2H7a2 2 0 00-2 2v16l3.5-2 3.5 2 3.5-2 3.5 2z",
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


def get_ordered_modules(
    category: str | None = None,
    saved_order: list[str] | None = None,
) -> tuple[dict, ...]:
    """
    Return live modules sorted by Admin-saved `sidebar_module_order` within each category.
    - Operations and Finance never mix categories.
    - Unlisted live modules append gracefully at the end in default registry order.
    - Unknown/stale module keys in `saved_order` are ignored cleanly.
    """
    if saved_order is None:
        try:
            from apps.core.models import DashboardSettings

            saved_order = DashboardSettings.get_cached_values().get(
                "sidebar_module_order"
            ) or []
        except Exception:
            saved_order = []

    live_modules = [m for m in MODULE_REGISTRY if m.get("is_live")]
    live_keys = {m["key"] for m in live_modules}

    rank_map: dict[str, int] = {}
    if isinstance(saved_order, (list, tuple)):
        for raw_key in saved_order:
            key = str(raw_key or "").strip()
            if key in live_keys and key not in rank_map:
                rank_map[key] = len(rank_map)

    default_idx = {m["key"]: idx for idx, m in enumerate(live_modules)}

    def _sort_cat(cat: str) -> list[dict]:
        items = [m for m in live_modules if m.get("category") == cat]
        items.sort(
            key=lambda m: (
                rank_map.get(m["key"], 10_000),
                default_idx[m["key"]],
            )
        )
        return items

    if category == OPERATIONS_CATEGORY:
        return tuple(_sort_cat(OPERATIONS_CATEGORY))
    if category == FINANCE_CATEGORY:
        return tuple(_sort_cat(FINANCE_CATEGORY))
    return tuple(_sort_cat(OPERATIONS_CATEGORY) + _sort_cat(FINANCE_CATEGORY))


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
    for attr in (
        "_cached_module_access_map",
        "_cached_module_keys",
        "_cached_is_admin",
        "_cached_group_names",
    ):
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
    Cached per-request on `user._cached_is_admin` / `user._cached_group_names`.
    """
    if not _is_active_staff(user):
        return False
    if user.is_superuser:
        return True
    cached = getattr(user, "_cached_is_admin", None)
    if cached is not None:
        return bool(cached)
    if hasattr(user, "get_cached_group_names"):
        result = ADMIN_GROUP_NAME in user.get_cached_group_names()
    else:
        result = bool(user.groups.filter(name=ADMIN_GROUP_NAME).exists())
    user._cached_is_admin = result
    return result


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


def can_manage_toll_settings(user) -> bool:
    """
    Return True if `user` can access/modify /ops/settings/tolls/ and TollSettings:
    - Superuser always True.
    - Non-superuser Admin ONLY if has_finance_access=True AND can_edit_module(user, "tolls").
    """
    if not _is_active_staff(user):
        return False
    if user.is_superuser:
        return True
    return bool(
        is_admin_user(user)
        and user_has_finance_access(user)
        and can_edit_module(user, "tolls")
    )


def is_garage_only_user(user) -> bool:
    """
    Return True if `user` is an active non-admin STAFF user whose ONLY allowed module
    is `garage_check_in`. These accounts are locked into full-screen Garage Check-In
    mode and blocked from accessing any other module or console route.
    """
    if not _is_active_staff(user):
        return False
    if getattr(user, "is_superuser", False) or is_admin_user(user):
        return False
    return get_allowed_modules(user) == {"garage_check_in"}


def is_lead_setter_only_user(user) -> bool:
    """
    Return True if `user` is an active non-admin STAFF user whose ONLY allowed module
    is `crm_leads_setter`. These Upwork/external setter accounts are strictly sandboxed
    to `/ops/crm/leads/queue/` and blocked from all other modules and global CRM data.
    """
    if not _is_active_staff(user):
        return False
    if getattr(user, "is_superuser", False) or is_admin_user(user):
        return False
    return get_allowed_modules(user) == {"crm_leads_setter"}


SANDBOXED_ONLY_MODULES = frozenset({"garage_check_in", "crm_leads_setter"})


def user_can_use_global_search(user) -> bool:
    """
    Return True if `user` is permitted to use Global Ctrl+K Omni-Search and
    the Unified 360° Medallion & Driver Drawer:
    - Must be an authenticated, active STAFF user.
    - Strictly False for `is_garage_only_user` (kiosk) and `is_lead_setter_only_user` (sandbox).
    - True for Superusers, Ops Admins, or STAFF with at least one non-sandboxed module.
    """
    if not _is_active_staff(user):
        return False
    if getattr(user, "is_superuser", False):
        return True
    if is_garage_only_user(user) or is_lead_setter_only_user(user):
        return False
    if is_admin_user(user):
        return True
    allowed = get_allowed_modules(user)
    return bool(allowed - SANDBOXED_ONLY_MODULES)


def get_user_module_keys(user) -> set[str]:
    """Backward-compatible alias for get_allowed_modules(user)."""
    return get_allowed_modules(user)
