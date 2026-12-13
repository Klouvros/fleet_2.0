from apps.driver_requests.models import DriverChangeRequest

VALID_ADD_TIMINGS = {choice[0] for choice in DriverChangeRequest.AddTiming.choices}
VALID_REMOVE_TIMINGS = {choice[0] for choice in DriverChangeRequest.RemoveTiming.choices}
VALID_MVR_STATUSES = {choice[0] for choice in DriverChangeRequest.MvrPaymentStatus.choices}

ADMIN_OVERRIDE_POST_KEYS = (
    "bekmans_override",
    "net_change_override",
    "lrc_count_override",
    "override_reason",
    "clear_override",
)


def parse_bekmans_override_value(raw) -> tuple[bool | None, str | None]:
    """
    Parse Admin Bekman's override form value into (None | True | False, error_message).
    """
    if raw is None:
        return None, None
    cleaned = str(raw).strip().lower()
    if cleaned in ("", "auto", "none"):
        return None, None
    if cleaned in ("done", "true", "1", "force_done"):
        return True, None
    if cleaned in ("pending", "false", "0", "force_pending"):
        return False, None
    return None, "Invalid Bekman's Override selection."


def post_contains_override_fields(post_data) -> bool:
    """Return True if POST payload attempts to set or clear any Admin override field."""
    if post_data.get("clear_override"):
        return True
    for key in ("bekmans_override", "net_change_override", "lrc_count_override", "override_reason"):
        raw = post_data.get(key)
        if raw is not None and str(raw).strip() != "":
            return True
    return False


def _extract_driver_pairs(post_data, hack_key: str, name_key: str) -> list[tuple[str, str]]:
    """Extract deduplicated (HACK_LICENSE, optional_name) pairs from multi-row form inputs."""
    raw_hacks = post_data.getlist(hack_key)
    raw_names = post_data.getlist(name_key)

    pairs: list[tuple[str, str]] = []
    seen: set[str] = set()
    for idx, raw_hack in enumerate(raw_hacks):
        hack = (raw_hack or "").strip().upper()
        if not hack or hack in seen:
            continue
        seen.add(hack)
        name = (raw_names[idx] if idx < len(raw_names) else "").strip()
        pairs.append((hack, name))
    return pairs


def parse_and_validate_driver_request(
    post_data,
    *,
    is_create: bool = False,
    allow_admin_overrides: bool = False,
) -> tuple[dict | None, list[str]]:
    """
    Validate Add / Remove Drivers form submission.
    Returns (cleaned_dict, errors_list).
    """
    errors: list[str] = []

    medallion_no = (post_data.get("medallion_no") or "").strip().upper()
    if not medallion_no:
        errors.append("Medallion number is required.")
    elif len(medallion_no) > 20:
        errors.append("Medallion number must be 20 characters or fewer.")

    adds = _extract_driver_pairs(post_data, "add_hack_license", "add_driver_name")
    removes = _extract_driver_pairs(post_data, "remove_hack_license", "remove_driver_name")

    if not adds and not removes:
        errors.append("Enter at least one Hack License to Add or Remove.")

    add_hacks = {h for h, _ in adds}
    remove_hacks = {h for h, _ in removes}
    overlap = sorted(add_hacks & remove_hacks)
    if overlap:
        errors.append(
            f"Cannot both Add and Remove the same Hack License on one request: {', '.join(overlap)}."
        )

    add_timing = (post_data.get("add_timing") or "").strip()
    if add_timing not in VALID_ADD_TIMINGS:
        errors.append("Invalid Add timing selection.")
    if adds and not add_timing:
        errors.append("Please select When to Add for driver addition(s).")
    if not adds:
        add_timing = ""

    remove_timing = (post_data.get("remove_timing") or "").strip()
    if remove_timing not in VALID_REMOVE_TIMINGS:
        errors.append("Invalid Remove timing selection.")
    if removes and not remove_timing:
        errors.append("Please select When to Remove for driver removal(s).")
    if not removes:
        remove_timing = ""

    mvr_payment_status = (post_data.get("mvr_payment_status") or "").strip()
    if mvr_payment_status not in VALID_MVR_STATUSES:
        errors.append("Invalid MVR Payment Status selection.")
    if is_create and not mvr_payment_status and removes and not adds:
        mvr_payment_status = DriverChangeRequest.MvrPaymentStatus.NO_CHARGE

    notes = (post_data.get("notes") or "").strip()

    cleaned: dict = {
        "medallion_no": medallion_no,
        "adds": adds,
        "removes": removes,
        "add_timing": add_timing,
        "remove_timing": remove_timing,
        "mvr_payment_status": mvr_payment_status,
        "notes": notes,
    }

    if allow_admin_overrides:
        clear_override = bool(post_data.get("clear_override"))
        raw_bekmans = post_data.get("bekmans_override")
        raw_net = (post_data.get("net_change_override") or "").strip()
        raw_lrc = (post_data.get("lrc_count_override") or "").strip()
        override_reason = (post_data.get("override_reason") or "").strip()[:200]

        bekmans_override = None
        net_override = None
        lrc_override = None
        if not clear_override:
            bekmans_override, bekmans_err = parse_bekmans_override_value(raw_bekmans)
            if bekmans_err:
                errors.append(bekmans_err)
            if raw_net != "":
                try:
                    net_override = int(raw_net)
                except ValueError:
                    errors.append("Net +/- Override must be a whole number (e.g. -1, 0, 1).")
            if raw_lrc != "":
                try:
                    lrc_override = int(raw_lrc)
                    if lrc_override < 0:
                        errors.append("# on LRC Override cannot be negative.")
                except ValueError:
                    errors.append("# on LRC Override must be a non-negative whole number.")

        cleaned.update(
            {
                "clear_override": clear_override,
                "bekmans_override": bekmans_override,
                "net_change_override": net_override,
                "lrc_count_override": lrc_override,
                "override_reason": "" if clear_override else override_reason,
            }
        )

    if errors:
        return None, errors
    return cleaned, []
