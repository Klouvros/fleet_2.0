from datetime import timedelta

from django.contrib import messages
from django.contrib.auth import update_session_auth_hash
from django.contrib.auth.forms import PasswordChangeForm
from django.contrib.auth.models import Group
from django.db import DatabaseError, connection, transaction
from django.db.models import Q
from django.http import JsonResponse
from django.shortcuts import get_object_or_404, redirect, render
from django.urls import reverse
from django.utils import timezone
from django.views.decorators.http import require_GET, require_POST

from apps.balances.services import get_latest_sheet_ops_summary
from apps.check_ins.services import get_live_queue_kpis
from apps.contracts.models import OwnerContract, OwnerContractExemption
from apps.contracts.services import get_bekmans_roster_audit
from apps.core.cache_utils import CACHE_NS_OPS_DASHBOARD, cached_call
from apps.core.forms import (
    ALL_STAFF_ROLE_GROUPS,
    STAFF_ROLE_ADMIN,
    STAFF_ROLE_OPERATIONS,
    STAFF_ROLE_READ_ONLY,
    StaffCreateForm,
    StaffEditForm,
    StaffPasswordResetForm,
    count_other_active_admins,
    get_user_staff_role,
    parse_module_matrix_from_post,
    user_is_active_admin,
)
from apps.core.models import AuditLog, StaffModuleAccess, User
from apps.core.modules import (
    ACCESS_EDIT,
    ACCESS_NONE,
    ACCESS_READ_ONLY,
    clear_user_permission_cache,
    get_finance_module_keys,
    get_finance_modules,
    get_live_modules,
    get_operations_module_keys,
    get_operations_modules,
    get_user_module_keys,
    get_valid_module_keys,
    has_module_access,
    user_has_finance_access,
)
from apps.core.permissions import admin_required, staff_required
from apps.crm.services import get_crm_ops_scorecard_summary
from apps.csuite.services import get_csuite_medallion_ops_scorecard_summary
from apps.driver_audit.services import get_driver_lease_audit
from apps.driver_requests.services import (
    get_curb_reconciliation_summary,
    get_driver_requests_kpis,
    safe_reconcile_open_driver_requests,
)
from apps.hack_ups.services import get_hack_ups_kpis
from apps.insurance.services import get_insurance_ops_scorecard_summary
from apps.pos_mirror.models import PosOwner
from apps.savings.services import get_driver_savings_summary
from apps.sms.services import get_sms_failed_today_count
from apps.tif.services import get_tif_ops_scorecard_summary


@require_GET
def healthz(request):
    """Unauthenticated liveness/readiness check verifying PostgreSQL connectivity."""
    try:
        with connection.cursor() as cursor:
            cursor.execute("SELECT 1;")
            cursor.fetchone()
    except DatabaseError:
        return JsonResponse({"status": "error"}, status=503)
    return JsonResponse({"status": "ok"}, status=200)


@staff_required
@require_GET
def ops_dashboard(request):
    """Exception-only Operations Dashboard displaying only open items requiring attention."""
    allowed_keys_sorted = sorted(get_user_module_keys(request.user))
    allowed_set = set(allowed_keys_sorted)
    can_access_contracts = "contracts" in allowed_set
    can_access_driver_audit = "driver_audit" in allowed_set
    can_access_savings = "savings" in allowed_set
    can_access_hack_ups = "hack_ups" in allowed_set
    can_access_balances = "balances" in allowed_set
    can_access_check_ins = "check_ins" in allowed_set
    can_access_driver_requests = "driver_requests" in allowed_set
    can_access_sms = "sms" in allowed_set
    can_access_tif = "tif" in allowed_set
    can_access_csuite = "csuite" in allowed_set
    can_access_insurance_ops = "insurance_ops" in allowed_set
    can_access_crm = "crm" in allowed_set
    has_any_module = bool(allowed_set)

    perm_sig = (
        f"su={int(bool(request.user.is_superuser))}"
        f"|fin={int(user_has_finance_access(request.user))}"
        f"|mods={','.join(allowed_keys_sorted)}"
    )

    def _build_attention_cards() -> list[dict]:
        cards: list[dict] = []

        if can_access_contracts:
            today = timezone.localdate()
            window_60 = today + timedelta(days=60)

            # 1. Missing Contracts Card
            covered_owner_ids = set(
                OwnerContract.objects.filter(
                    status__in=[OwnerContract.Status.EXECUTED, OwnerContract.Status.EXPIRED]
                ).values_list("pos_owner_id", flat=True)
            )
            exempt_owner_ids = set(
                OwnerContractExemption.objects.values_list("pos_owner_id", flat=True)
            )
            missing_count = (
                PosOwner.objects.with_active_medallions()
                .exclude(owner_id__in=covered_owner_ids)
                .exclude(owner_id__in=exempt_owner_ids)
                .count()
            )
            if missing_count > 0:
                cards.append(
                    {
                        "key": "missing_contracts",
                        "module_label": "Medallion Owner Contracts",
                        "title": "Missing Contracts",
                        "count": missing_count,
                        "severity": "red",
                        "details": [
                            "Active owners with active medallions missing a contract"
                        ],
                        "url": reverse("contracts_dashboard") + "?tab=missing",
                        "cta_label": "Review",
                    }
                )

            # 2. Expired / Coming Due (No Renewal) Card — excludes auto_renew=True contracts
            expired_count = OwnerContract.objects.filter(
                status=OwnerContract.Status.EXPIRED
            ).count()
            due_no_renewal_count = (
                OwnerContract.objects.filter(
                    status=OwnerContract.Status.EXECUTED,
                    auto_renew=False,
                )
                .filter(
                    Q(notice_cutoff_date__lte=window_60)
                    | Q(expiration_date__lte=window_60)
                )
                .count()
            )
            due_total = expired_count + due_no_renewal_count
            if due_total > 0:
                due_details = []
                if expired_count > 0:
                    due_details.append(f"{expired_count} Expired")
                if due_no_renewal_count > 0:
                    due_details.append(f"{due_no_renewal_count} Coming Due (No Auto-Renew)")
                cards.append(
                    {
                        "key": "contracts_due_no_renewal",
                        "module_label": "Medallion Owner Contracts",
                        "title": "Expired / Coming Due (No Renewal)",
                        "count": due_total,
                        "severity": "red" if expired_count > 0 else "amber",
                        "details": due_details,
                        "url": reverse("contracts_dashboard") + "?tab=tracked",
                        "cta_label": "Review",
                    }
                )

            # 3. Bekman's Roster Health Card
            roster_audit = get_bekmans_roster_audit()
            roster_counts = roster_audit["counts"]
            if roster_counts["total_issues"] > 0:
                roster_details = []
                if roster_counts["inactive_with_meds_count"] > 0:
                    roster_details.append(
                        f"{roster_counts['inactive_with_meds_count']} Inactive w/ Active Meds"
                    )
                if roster_counts["orphan_meds_count"] > 0:
                    roster_details.append(
                        f"{roster_counts['orphan_meds_count']} Orphan Active Meds"
                    )
                if roster_counts["ready_to_archive_count"] > 0:
                    roster_details.append(
                        f"{roster_counts['ready_to_archive_count']} Active w/ 0 Meds to Archive"
                    )
                cards.append(
                    {
                        "key": "bekmans_roster_health",
                        "module_label": "Medallion Owner Contracts",
                        "title": "Bekman's Roster Health",
                        "count": roster_counts["total_issues"],
                        "severity": "red" if roster_counts["critical_count"] > 0 else "amber",
                        "details": roster_details,
                        "url": reverse("contracts_dashboard") + "?tab=cleanup",
                        "cta_label": "Review",
                    }
                )

        if can_access_driver_audit:
            driver_audit = get_driver_lease_audit()
            missing_count = driver_audit["missing_count"]
            paused_presets_count = driver_audit["paused_presets_count"]
            paused_drivers_count = driver_audit["paused_drivers_count"]
            if missing_count > 0 or paused_presets_count > 0:
                driver_details = []
                if missing_count > 0:
                    driver_details.append(f"{missing_count} Missing Medallion Lease")
                if paused_presets_count > 0:
                    preset_word = "Preset" if paused_presets_count == 1 else "Presets"
                    driver_word = "driver" if paused_drivers_count == 1 else "drivers"
                    driver_details.append(
                        f"{paused_presets_count} Paused {preset_word} ({paused_drivers_count} {driver_word})"
                    )
                cards.append(
                    {
                        "key": "driver_lease_audit",
                        "module_label": "Driver Lease Audit",
                        "title": "Driver Lease Audit",
                        "count": driver_audit["flagged_count"],
                        "severity": "red" if missing_count > 0 else "amber",
                        "details": driver_details,
                        "url": reverse("driver_audit:dashboard") + "?tab=flagged",
                        "cta_label": "Review",
                    }
                )

        if can_access_savings:
            savings_summary = get_driver_savings_summary()
            neg_count = savings_summary["negative_count"]
            if neg_count > 0:
                driver_word = "driver" if neg_count == 1 else "drivers"
                cards.append(
                    {
                        "key": "negative_driver_savings",
                        "module_label": "Driver Savings",
                        "title": "Negative Driver Savings",
                        "count": neg_count,
                        "severity": "red",
                        "details": [
                            f"{neg_count} {driver_word} with negative balance",
                            f"Total negative exposure: {savings_summary['negative_exposure_formatted']}",
                        ],
                        "url": reverse("savings:dashboard") + "?tab=negative",
                        "cta_label": "Review",
                    }
                )

        if can_access_hack_ups:
            hack_kpis = get_hack_ups_kpis()
            overdue_appts = hack_kpis["overdue_appt_count"]
            onsite_unreserved = hack_kpis["onsite_unreserved_count"]
            hack_total = overdue_appts + onsite_unreserved
            if hack_total > 0:
                hack_details = []
                if overdue_appts > 0:
                    hack_details.append(
                        f"{overdue_appts} Overdue TLC Appt{'s' if overdue_appts != 1 else ''}"
                    )
                if onsite_unreserved > 0:
                    hack_details.append(
                        f"{onsite_unreserved} On-Site Ready & Unreserved"
                    )
                cards.append(
                    {
                        "key": "hack_ups",
                        "module_label": "Hack Ups",
                        "title": "Hack Ups",
                        "count": hack_total,
                        "severity": "red" if overdue_appts > 0 else "amber",
                        "details": hack_details,
                        "url": reverse("hack_ups:dashboard") + "?tab=active",
                        "cta_label": "Review",
                    }
                )

        if can_access_balances:
            try:
                bal_summary = get_latest_sheet_ops_summary()
            except DatabaseError:
                bal_summary = None
            if bal_summary is not None:
                bal_kpis = bal_summary["kpis"]
                unpaid_count = bal_kpis["unpaid_count"]
                if unpaid_count > 0:
                    not_covered = bal_kpis["unpaid_not_covered_count"]
                    bal_details = [
                        f"{bal_summary['sheet'].title}: {unpaid_count} unpaid ({bal_kpis['open_balance_total_formatted']})",
                    ]
                    if not_covered > 0:
                        bal_details.append(f"{not_covered} not covered by Open CC")
                    else:
                        bal_details.append("All unpaid drivers covered by Open CC")
                    cards.append(
                        {
                            "key": "driver_balances",
                            "module_label": "Driver Balances",
                            "title": "Driver Balances",
                            "count": unpaid_count,
                            "severity": "red" if not_covered > 0 else "amber",
                            "details": bal_details,
                            "url": reverse("balances:dashboard"),
                            "cta_label": "Review",
                        }
                    )

        if can_access_check_ins:
            try:
                ci_kpis = get_live_queue_kpis()
            except DatabaseError:
                ci_kpis = None
            if ci_kpis is not None and ci_kpis["waiting_count"] > 0:
                waiting_count = ci_kpis["waiting_count"]
                unassigned_count = ci_kpis["unassigned_count"]
                max_wait_minutes = ci_kpis["max_wait_minutes"]
                ci_details = [f"{waiting_count} waiting in lobby"]
                if unassigned_count > 0:
                    ci_details.append(f"{unassigned_count} unassigned")
                if max_wait_minutes > 0:
                    ci_details.append(f"Longest wait: {ci_kpis['max_wait_display']}")
                cards.append(
                    {
                        "key": "check_in",
                        "module_label": "Check-In",
                        "title": "Check-In",
                        "count": waiting_count,
                        "severity": "red" if (unassigned_count > 0 or max_wait_minutes >= 20) else "amber",
                        "details": ci_details,
                        "url": reverse("check_ins:dashboard") + "?tab=live",
                        "cta_label": "Review",
                    }
                )

        if can_access_driver_requests:
            safe_reconcile_open_driver_requests()
            try:
                dr_kpis = get_driver_requests_kpis()
            except DatabaseError:
                dr_kpis = None
            try:
                recon_summary = get_curb_reconciliation_summary()
                unaddressed_mismatches = int(recon_summary.get("unaddressed_mismatch_count", 0))
            except DatabaseError:
                unaddressed_mismatches = 0

            open_count = int(dr_kpis["open_count"]) if dr_kpis is not None else 0
            urgent_count = int(dr_kpis["urgent_open_count"]) if dr_kpis is not None else 0

            if open_count > 0 or unaddressed_mismatches > 0:
                dr_details = []
                if urgent_count > 0:
                    dr_details.append(
                        f"{urgent_count} urgent add{'s' if urgent_count != 1 else ''} waiting"
                    )
                if open_count > 0:
                    dr_details.append(
                        f"{open_count} open request{'s' if open_count != 1 else ''} pending checkoff"
                    )
                if unaddressed_mismatches > 0:
                    dr_details.append(
                        f"{unaddressed_mismatches} Curb vs. Bekman's mismatch{'es' if unaddressed_mismatches != 1 else ''}"
                    )
                target_tab = (
                    "reconciliation"
                    if (open_count == 0 and unaddressed_mismatches > 0)
                    else "open"
                )
                cards.append(
                    {
                        "key": "driver_requests",
                        "module_label": "Add / Remove Drivers",
                        "title": "Add / Remove Drivers",
                        "count": open_count + unaddressed_mismatches,
                        "severity": "red" if (urgent_count > 0 or unaddressed_mismatches > 0) else "amber",
                        "details": dr_details,
                        "url": reverse("driver_requests:dashboard") + f"?tab={target_tab}",
                        "cta_label": "Review",
                    }
                )

        if can_access_sms:
            try:
                failed_today_count = int(get_sms_failed_today_count())
            except DatabaseError:
                failed_today_count = 0
            if failed_today_count > 0:
                cards.append(
                    {
                        "key": "justcall_sms",
                        "module_label": "JustCall SMS",
                        "title": "JustCall SMS",
                        "count": failed_today_count,
                        "severity": "red",
                        "details": [
                            f"{failed_today_count} failed SMS deliver{'y' if failed_today_count == 1 else 'ies'} today"
                        ],
                        "url": reverse("sms:dashboard") + "?tab=logs&status=FAILED",
                        "cta_label": "Review",
                    }
                )

        if can_access_tif:
            try:
                tif_summary = get_tif_ops_scorecard_summary()
            except DatabaseError:
                tif_summary = {
                    "pending_app_count": 0,
                    "missing_payment_count": 0,
                    "overdue_hack_up_count": 0,
                    "total_count": 0,
                }
            pending_app = int(tif_summary.get("pending_app_count", 0))
            missing_pay = int(tif_summary.get("missing_payment_count", 0))
            overdue_hu = int(tif_summary.get("overdue_hack_up_count", 0))
            tif_total = pending_app + missing_pay + overdue_hu
            if tif_total > 0:
                tif_details: list[str] = []
                if pending_app > 0:
                    tif_details.append(
                        f"{pending_app} WAV{'s' if pending_app != 1 else ''} pending TIF application"
                    )
                if missing_pay > 0:
                    tif_details.append(
                        f"{missing_pay} missing quarterly payment{'s' if missing_pay != 1 else ''} (>=750 trips)"
                    )
                if overdue_hu > 0:
                    tif_details.append(
                        f"{overdue_hu} overdue hack-up payout{'s' if overdue_hu != 1 else ''} (>45d)"
                    )
                cards.append(
                    {
                        "key": "tif_payments",
                        "module_label": "TIF Payments",
                        "title": "TIF Payments",
                        "count": tif_total,
                        "severity": "red" if (missing_pay > 0 or overdue_hu > 0) else "amber",
                        "details": tif_details,
                        "url": reverse("tif:dashboard") + "?tab=tracker",
                        "cta_label": "Review",
                    }
                )

        if can_access_csuite:
            csuite_summary = get_csuite_medallion_ops_scorecard_summary()
            csuite_gaps = int(csuite_summary.get("total_gaps", 0))
            if csuite_gaps > 0:
                csuite_details: list[str] = []
                dist_setup = int(csuite_summary.get("dist_needs_setup", 0))
                miss_own = int(csuite_summary.get("missing_ownership", 0))
                bad_shares = int(csuite_summary.get("bad_ownership_shares", 0))
                tif_miss = int(csuite_summary.get("tif_missing_wav", 0))
                dep_open = int(csuite_summary.get("departed_open_records", 0))
                if dist_setup > 0:
                    csuite_details.append(
                        f"{dist_setup} medallion{'s' if dist_setup != 1 else ''} need distribution setup"
                    )
                if miss_own > 0:
                    csuite_details.append(
                        f"{miss_own} missing ownership split{'s' if miss_own != 1 else ''}"
                    )
                if bad_shares > 0:
                    csuite_details.append(
                        f"{bad_shares} ownership share mismatch{'es' if bad_shares != 1 else ''}"
                    )
                if tif_miss > 0:
                    csuite_details.append(
                        f"{tif_miss} active WAV{'s' if tif_miss != 1 else ''} missing TIF enrollment"
                    )
                if dep_open > 0:
                    csuite_details.append(
                        f"{dep_open} departed medallion{'s' if dep_open != 1 else ''} with open records"
                    )
                cards.append(
                    {
                        "key": "csuite_medallion_sync",
                        "module_label": "C-Suite Financials",
                        "title": "C-Suite Medallion Sync",
                        "count": csuite_gaps,
                        "severity": "red" if csuite_summary.get("is_critical") else "amber",
                        "details": csuite_details,
                        "url": reverse("csuite:dashboard") + "?tab=medallions&filter=gaps",
                        "cta_label": "Review",
                    }
                )

        if can_access_insurance_ops:
            ins_ops_summary = get_insurance_ops_scorecard_summary()
            declined_active = int(ins_ops_summary.get("declined_still_active_count", 0))
            open_ddc = int(ins_ops_summary.get("open_ddc_count", 0))
            watch_new = int(ins_ops_summary.get("watch_list_new_accidents_count", 0))

            if declined_active > 0:
                cards.append(
                    {
                        "key": "insurance_declined_active",
                        "module_label": "Insurance & Surcharges",
                        "title": "Declined Drivers Active in Fleet",
                        "count": declined_active,
                        "severity": "red",
                        "details": [
                            f"{declined_active} carrier-declined driver{'s' if declined_active != 1 else ''} still driving in Bekman's"
                        ],
                        "url": reverse("insurance:ops_dashboard") + "?tab=not_approved&filter=still_active",
                        "cta_label": "Review",
                    }
                )

            if open_ddc > 0 or watch_new > 0:
                ins_details: list[str] = []
                if open_ddc > 0:
                    ins_details.append(
                        f"{open_ddc} open DDC follow-up{'s' if open_ddc != 1 else ''}"
                    )
                if watch_new > 0:
                    ins_details.append(
                        f"{watch_new} watch-list driver{'s' if watch_new != 1 else ''} with new accidents"
                    )
                target_url = (
                    reverse("insurance:ops_dashboard") + "?tab=peters_list&filter=new_accidents"
                    if watch_new > 0
                    else reverse("insurance:ops_dashboard") + "?tab=ddc&filter=open"
                )
                cards.append(
                    {
                        "key": "insurance_ops_alerts",
                        "module_label": "Insurance & Surcharges",
                        "title": "Insurance Ops Alerts",
                        "count": open_ddc + watch_new,
                        "severity": "amber",
                        "details": ins_details,
                        "url": target_url,
                        "cta_label": "Review",
                    }
                )

        if can_access_crm:
            crm_summary = get_crm_ops_scorecard_summary()
            inv_cnt = int(crm_summary.get("in_inventory_count", 0))
            stale_cnt = int(crm_summary.get("stale_inventory_count", 0))
            sched_cnt = int(crm_summary.get("scheduled_returns_count", 0))
            fu_cnt = int(crm_summary.get("overdue_follow_ups_count", 0))
            ins_handoff_cnt = int(crm_summary.get("pending_insurance_handoff_count", 0))
            crm_total = inv_cnt + sched_cnt + fu_cnt + ins_handoff_cnt
            if crm_total > 0:
                crm_details: list[str] = []
                if inv_cnt > 0:
                    inv_txt = f"{inv_cnt} vehicle{'s' if inv_cnt != 1 else ''} in inventory"
                    if stale_cnt > 0:
                        inv_txt += f" ({stale_cnt} aging)"
                    crm_details.append(inv_txt)
                if sched_cnt > 0:
                    crm_details.append(
                        f"{sched_cnt} scheduled return{'s' if sched_cnt != 1 else ''}"
                    )
                if fu_cnt > 0:
                    crm_details.append(
                        f"{fu_cnt} overdue follow-up{'s' if fu_cnt != 1 else ''}"
                    )
                if ins_handoff_cnt > 0:
                    crm_details.append(
                        f"{ins_handoff_cnt} pending insurance validation{'s' if ins_handoff_cnt != 1 else ''}"
                    )
                if stale_cnt > 0 or fu_cnt > 0:
                    severity = "red"
                else:
                    severity = "amber"
                target_url = (
                    reverse("crm:dashboard") + "?tab=opportunities&filter=follow_up_due"
                    if (fu_cnt > 0 and inv_cnt == 0 and sched_cnt == 0)
                    else reverse("crm:dashboard")
                )
                cards.append(
                    {
                        "key": "crm_ops_alerts",
                        "module_label": "CRM",
                        "title": "CRM Pipeline & Inventory",
                        "count": crm_total,
                        "severity": severity,
                        "details": crm_details,
                        "url": target_url,
                        "cta_label": "Review",
                    }
                )

        return cards

    attention_cards = cached_call(
        CACHE_NS_OPS_DASHBOARD,
        f"cards:{perm_sig}",
        _build_attention_cards,
        timeout=600,
    )

    context = {
        "attention_cards": attention_cards,
        "has_any_module": has_any_module,
        "can_access_contracts": can_access_contracts,
        "can_access_driver_audit": can_access_driver_audit,
        "can_access_savings": can_access_savings,
        "can_access_hack_ups": can_access_hack_ups,
        "can_access_balances": can_access_balances,
        "can_access_check_ins": can_access_check_ins,
        "can_access_driver_requests": can_access_driver_requests,
        "can_access_sms": can_access_sms,
        "can_access_tif": can_access_tif,
        "can_access_csuite": can_access_csuite,
        "can_access_insurance_ops": can_access_insurance_ops,
        "can_access_crm": can_access_crm,
    }
    return render(request, "ops/dashboard.html", context)


def _assign_single_staff_role(user: User, role_name: str) -> None:
    """Replace any existing staff role group memberships with strictly the chosen role."""
    existing_role_groups = Group.objects.filter(name__in=ALL_STAFF_ROLE_GROUPS)
    if existing_role_groups.exists():
        user.groups.remove(*existing_role_groups)
    target_group, _ = Group.objects.get_or_create(name=role_name)
    user.groups.add(target_group)


def _get_explicit_category_maps(user: User) -> tuple[dict[str, str], dict[str, str]]:
    """Return (ops_map, fin_map) of explicit StaffModuleAccess rows for `user`."""
    ops_keys = get_operations_module_keys()
    fin_keys = get_finance_module_keys()
    ops_map: dict[str, str] = {}
    fin_map: dict[str, str] = {}
    for row in StaffModuleAccess.objects.filter(user=user):
        if row.module_key in ops_keys:
            ops_map[row.module_key] = row.access_level
        elif row.module_key in fin_keys:
            fin_map[row.module_key] = row.access_level
    return ops_map, fin_map


def _sync_user_module_permissions(
    user: User,
    desired_map: dict[str, str],
    *,
    granted_by: User,
) -> tuple[dict[str, str], dict[str, str]]:
    """Atomically sync StaffModuleAccess rows + access_level for `user`."""
    valid_keys = get_valid_module_keys()
    existing_rows = {
        row.module_key: row
        for row in StaffModuleAccess.objects.filter(user=user)
    }
    old_map = {k: r.access_level for k, r in sorted(existing_rows.items())}
    new_map = {
        k: lvl
        for k, lvl in sorted(desired_map.items())
        if k in valid_keys and lvl in (ACCESS_READ_ONLY, ACCESS_EDIT)
    }

    to_remove = set(existing_rows.keys()) - set(new_map.keys())
    if to_remove:
        StaffModuleAccess.objects.filter(user=user, module_key__in=to_remove).delete()

    for key, level in new_map.items():
        existing = existing_rows.get(key)
        if existing is None:
            StaffModuleAccess.objects.create(
                user=user,
                module_key=key,
                access_level=level,
                granted_by=granted_by,
            )
        elif existing.access_level != level:
            existing.access_level = level
            existing.granted_by = granted_by
            existing.save(update_fields=["access_level", "granted_by"])

    clear_user_permission_cache(user)
    return old_map, new_map


def _build_matrix_rows(modules: tuple[dict, ...], level_map: dict[str, str]) -> list[dict]:
    """Attach selected `level` (NONE / READ_ONLY / EDIT) to each module dict for template rendering."""
    return [
        {
            **mod,
            "level": level_map.get(mod["key"], ACCESS_NONE),
        }
        for mod in modules
    ]


@admin_required
@require_GET
def staff_directory(request):
    query = request.GET.get("q", "").strip()
    status_filter = request.GET.get("status", "active").strip().lower()
    if status_filter not in ("active", "disabled", "all"):
        status_filter = "active"

    all_staff = list(
        User.objects.filter(user_type=User.UserType.STAFF)
        .prefetch_related("groups", "module_access")
        .order_by("-is_active", "-is_superuser", "username")
    )

    ops_keys = get_operations_module_keys()
    fin_keys = get_finance_module_keys()

    summary = {
        "total_staff": len(all_staff),
        "active_staff": 0,
        "admins": 0,
        "operations": 0,
        "read_only": 0,
        "disabled": 0,
    }
    enriched_rows = []
    for staff_user in all_staff:
        role_label = get_user_staff_role(staff_user)
        if staff_user.is_active:
            summary["active_staff"] += 1
        else:
            summary["disabled"] += 1

        if role_label == STAFF_ROLE_ADMIN:
            summary["admins"] += 1
        elif role_label == STAFF_ROLE_OPERATIONS:
            summary["operations"] += 1
        else:
            summary["read_only"] += 1

        finance_authorized = user_has_finance_access(staff_user)
        if staff_user.is_superuser:
            edit_count = len(get_live_modules())
            readonly_count = 0
        else:
            edit_count = 0
            readonly_count = 0
            for m in staff_user.module_access.all():
                if m.module_key in fin_keys and not finance_authorized:
                    continue
                if m.module_key not in ops_keys and m.module_key not in fin_keys:
                    continue
                if m.access_level == ACCESS_EDIT:
                    edit_count += 1
                elif m.access_level == ACCESS_READ_ONLY:
                    readonly_count += 1

        enriched_rows.append(
            {
                "user": staff_user,
                "full_name": staff_user.get_full_name().strip(),
                "role": role_label,
                "is_superuser": staff_user.is_superuser,
                "has_finance_access": finance_authorized,
                "edit_count": edit_count,
                "readonly_count": readonly_count,
                "total_module_count": edit_count + readonly_count,
                "is_self": staff_user.pk == request.user.pk,
                "can_manage": request.user.is_superuser or not staff_user.is_superuser,
            }
        )

    filtered_rows = enriched_rows
    if status_filter == "active":
        filtered_rows = [r for r in filtered_rows if r["user"].is_active]
    elif status_filter == "disabled":
        filtered_rows = [r for r in filtered_rows if not r["user"].is_active]

    if query:
        q_lower = query.lower()
        filtered_rows = [
            r
            for r in filtered_rows
            if q_lower in (r["user"].username or "").lower()
            or q_lower in (r["user"].first_name or "").lower()
            or q_lower in (r["user"].last_name or "").lower()
            or q_lower in (r["full_name"] or "").lower()
            or q_lower in (r["user"].email or "").lower()
        ]

    context = {
        "query": query,
        "status_filter": status_filter,
        "summary": summary,
        "staff_rows": filtered_rows,
    }
    return render(request, "core/staff_directory.html", context)


@admin_required
def staff_create(request):
    ops_modules = get_operations_modules()
    fin_modules = get_finance_modules()
    actor_is_superuser = bool(request.user.is_superuser)

    if request.method == "POST":
        form = StaffCreateForm(request.POST)
        raw_role = request.POST.get("role") or STAFF_ROLE_OPERATIONS
        ops_map, new_finance_access, fin_map = parse_module_matrix_from_post(
            request.POST,
            role=raw_role,
            actor_is_superuser=actor_is_superuser,
            existing_ops_map=None,
            existing_finance_access=False,
            existing_finance_map={},
        )
        if form.is_valid():
            data = form.cleaned_data
            role = data["role"]
            ops_map, new_finance_access, fin_map = parse_module_matrix_from_post(
                request.POST,
                role=role,
                actor_is_superuser=actor_is_superuser,
                existing_ops_map=None,
                existing_finance_access=False,
                existing_finance_map={},
            )
            combined_map = {**ops_map, **fin_map}
            with transaction.atomic():
                new_user = User.objects.create_user(
                    username=data["username"],
                    email=data["email"],
                    password=data["password"],
                    first_name=data["first_name"],
                    last_name=data["last_name"],
                    user_type=User.UserType.STAFF,
                    is_active=True,
                    is_staff=False,
                    is_superuser=False,
                    has_finance_access=new_finance_access,
                )
                _assign_single_staff_role(new_user, role)
                _, assigned_map = _sync_user_module_permissions(
                    new_user,
                    combined_map,
                    granted_by=request.user,
                )
                AuditLog.objects.create(
                    actor=request.user,
                    module="core",
                    record_id=str(new_user.pk),
                    action="STAFF_CREATED",
                    diff_json={
                        "username": new_user.username,
                        "first_name": new_user.first_name,
                        "last_name": new_user.last_name,
                        "email": new_user.email,
                        "role": role,
                        "has_finance_access": new_finance_access,
                        "modules": assigned_map,
                        "user_type": new_user.user_type,
                    },
                )
                if new_finance_access or fin_map:
                    AuditLog.objects.create(
                        actor=request.user,
                        module="core",
                        record_id=str(new_user.pk),
                        action="USER_FINANCE_ACCESS_CHANGED",
                        diff_json={
                            "username": new_user.username,
                            "has_finance_access": {"old": False, "new": new_finance_access},
                            "finance_modules": {"old": {}, "new": fin_map},
                        },
                    )
            messages.success(
                request,
                f"Created staff account '{new_user.username}' with role {role}.",
            )
            return redirect("staff_directory")
    else:
        form = StaffCreateForm()
        ops_map = {"contracts": ACCESS_EDIT}
        new_finance_access = False
        fin_map = {}

    return render(
        request,
        "core/staff_create.html",
        {
            "form": form,
            "ops_module_rows": _build_matrix_rows(ops_modules, ops_map),
            "finance_module_rows": _build_matrix_rows(fin_modules, fin_map),
            "has_finance_access_checked": new_finance_access,
            "actor_is_superuser": actor_is_superuser,
        },
    )


@admin_required
def staff_edit(request, user_id: int):
    target_user = get_object_or_404(
        User.objects.prefetch_related("groups", "module_access"),
        pk=user_id,
        user_type=User.UserType.STAFF,
    )
    if target_user.is_superuser and not request.user.is_superuser:
        return render(
            request,
            "403.html",
            {"denied_reason": "Only Superusers can edit Superuser accounts."},
            status=403,
        )

    actor_is_superuser = bool(request.user.is_superuser)
    old_role = get_user_staff_role(target_user)
    ops_modules = get_operations_modules()
    fin_modules = get_finance_modules()
    old_ops_map, old_fin_map = _get_explicit_category_maps(target_user)
    old_finance_access = bool(target_user.has_finance_access)

    if request.method == "POST":
        form = StaffEditForm(
            request.POST,
            actor=request.user,
            target_user=target_user,
        )
        raw_role = request.POST.get("role") or old_role
        ops_map, new_finance_access, fin_map = parse_module_matrix_from_post(
            request.POST,
            role=raw_role,
            actor_is_superuser=actor_is_superuser,
            existing_ops_map=old_ops_map,
            existing_finance_access=old_finance_access,
            existing_finance_map=old_fin_map,
        )
        if form.is_valid():
            data = form.cleaned_data
            new_role = data["role"]
            ops_map, new_finance_access, fin_map = parse_module_matrix_from_post(
                request.POST,
                role=new_role,
                actor_is_superuser=actor_is_superuser,
                existing_ops_map=old_ops_map,
                existing_finance_access=old_finance_access,
                existing_finance_map=old_fin_map,
            )

            diff: dict = {"username": target_user.username}
            if target_user.first_name != data["first_name"]:
                diff["first_name"] = {"old": target_user.first_name, "new": data["first_name"]}
            if target_user.last_name != data["last_name"]:
                diff["last_name"] = {"old": target_user.last_name, "new": data["last_name"]}
            if target_user.email != data["email"]:
                diff["email"] = {"old": target_user.email, "new": data["email"]}
            diff["role"] = {"old": old_role, "new": new_role}

            ops_changed = old_ops_map != ops_map
            finance_changed = (
                actor_is_superuser
                and not target_user.is_superuser
                and (old_finance_access != new_finance_access or old_fin_map != fin_map)
            )

            with transaction.atomic():
                target_user.first_name = data["first_name"]
                target_user.last_name = data["last_name"]
                target_user.email = data["email"]
                update_fields = ["first_name", "last_name", "email"]
                if actor_is_superuser and not target_user.is_superuser:
                    target_user.has_finance_access = new_finance_access
                    update_fields.append("has_finance_access")
                target_user.save(update_fields=update_fields)
                _assign_single_staff_role(target_user, new_role)

                if not target_user.is_superuser:
                    combined_map = {**ops_map, **fin_map}
                    _sync_user_module_permissions(
                        target_user,
                        combined_map,
                        granted_by=request.user,
                    )

                if ops_changed and not target_user.is_superuser:
                    AuditLog.objects.create(
                        actor=request.user,
                        module="core",
                        record_id=str(target_user.pk),
                        action="USER_PERMISSIONS_UPDATED",
                        diff_json={
                            "username": target_user.username,
                            "old_operations_modules": old_ops_map,
                            "new_operations_modules": ops_map,
                        },
                    )

                if finance_changed:
                    AuditLog.objects.create(
                        actor=request.user,
                        module="core",
                        record_id=str(target_user.pk),
                        action="USER_FINANCE_ACCESS_CHANGED",
                        diff_json={
                            "username": target_user.username,
                            "has_finance_access": {
                                "old": old_finance_access,
                                "new": new_finance_access,
                            },
                            "finance_modules": {
                                "old": old_fin_map,
                                "new": fin_map,
                            },
                        },
                    )

                if old_role != new_role:
                    AuditLog.objects.create(
                        actor=request.user,
                        module="core",
                        record_id=str(target_user.pk),
                        action="STAFF_ROLE_CHANGED",
                        diff_json=diff,
                    )
                elif not ops_changed and not finance_changed:
                    AuditLog.objects.create(
                        actor=request.user,
                        module="core",
                        record_id=str(target_user.pk),
                        action="STAFF_UPDATED",
                        diff_json=diff,
                    )

            messages.success(
                request,
                f"Updated staff account '{target_user.username}' (Role: {new_role}).",
            )
            return redirect("staff_directory")
    else:
        form = StaffEditForm(
            initial={
                "first_name": target_user.first_name,
                "last_name": target_user.last_name,
                "email": target_user.email,
                "role": old_role,
            },
            actor=request.user,
            target_user=target_user,
        )
        ops_map = (
            {m["key"]: ACCESS_EDIT for m in ops_modules}
            if target_user.is_superuser
            else old_ops_map
        )
        new_finance_access = True if target_user.is_superuser else old_finance_access
        fin_map = (
            {m["key"]: ACCESS_EDIT for m in fin_modules}
            if target_user.is_superuser
            else old_fin_map
        )

    return render(
        request,
        "core/staff_edit.html",
        {
            "form": form,
            "target_user": target_user,
            "current_role": old_role,
            "ops_module_rows": _build_matrix_rows(ops_modules, ops_map),
            "finance_module_rows": _build_matrix_rows(fin_modules, fin_map),
            "has_finance_access_checked": new_finance_access,
            "actor_is_superuser": actor_is_superuser,
            "is_self": target_user.pk == request.user.pk,
        },
    )


@admin_required
def staff_reset_password(request, user_id: int):
    target_user = get_object_or_404(
        User,
        pk=user_id,
        user_type=User.UserType.STAFF,
    )
    if target_user.is_superuser and not request.user.is_superuser:
        return render(
            request,
            "403.html",
            {"denied_reason": "Only Superusers can reset a Superuser's password."},
            status=403,
        )

    if request.method == "POST":
        form = StaffPasswordResetForm(request.POST, target_user=target_user)
        if form.is_valid():
            with transaction.atomic():
                target_user.set_password(form.cleaned_data["new_password"])
                target_user.save(update_fields=["password"])
                AuditLog.objects.create(
                    actor=request.user,
                    module="core",
                    record_id=str(target_user.pk),
                    action="STAFF_PASSWORD_RESET",
                    diff_json={
                        "username": target_user.username,
                    },
                )
            if target_user.pk == request.user.pk:
                update_session_auth_hash(request, target_user)
            messages.success(
                request,
                f"Reset password for '{target_user.username}'. Share the temporary password securely.",
            )
            return redirect("staff_directory")
    else:
        form = StaffPasswordResetForm(target_user=target_user)

    return render(
        request,
        "core/staff_reset_password.html",
        {
            "form": form,
            "target_user": target_user,
        },
    )


@admin_required
@require_POST
def staff_toggle_active(request, user_id: int):
    with transaction.atomic():
        target_user = get_object_or_404(
            User.objects.select_for_update(),
            pk=user_id,
            user_type=User.UserType.STAFF,
        )
        if target_user.is_superuser and not request.user.is_superuser:
            return render(
                request,
                "403.html",
                {"denied_reason": "Only Superusers can disable or reactivate Superuser accounts."},
                status=403,
            )

        if target_user.is_active:
            if target_user.pk == request.user.pk:
                messages.error(request, "You cannot disable your own account.")
                return redirect("staff_directory")
            if user_is_active_admin(target_user) and count_other_active_admins(target_user.pk) == 0:
                messages.error(request, "Cannot disable the last active Admin account.")
                return redirect("staff_directory")

            target_user.is_active = False
            target_user.save(update_fields=["is_active"])
            AuditLog.objects.create(
                actor=request.user,
                module="core",
                record_id=str(target_user.pk),
                action="STAFF_DISABLED",
                diff_json={
                    "username": target_user.username,
                    "is_active": {"old": True, "new": False},
                },
            )
            messages.success(request, f"Disabled staff account '{target_user.username}'.")
        else:
            target_user.is_active = True
            target_user.save(update_fields=["is_active"])
            AuditLog.objects.create(
                actor=request.user,
                module="core",
                record_id=str(target_user.pk),
                action="STAFF_REACTIVATED",
                diff_json={
                    "username": target_user.username,
                    "is_active": {"old": False, "new": True},
                },
            )
            messages.success(request, f"Reactivated staff account '{target_user.username}'.")

    return redirect("staff_directory")


@staff_required
def account_password_change(request):
    if request.method == "POST":
        form = PasswordChangeForm(user=request.user, data=request.POST)
        if form.is_valid():
            with transaction.atomic():
                user = form.save()
                AuditLog.objects.create(
                    actor=request.user,
                    module="core",
                    record_id=str(user.pk),
                    action="SELF_PASSWORD_CHANGED",
                    diff_json={
                        "username": user.username,
                    },
                )
            update_session_auth_hash(request, user)
            messages.success(request, "Your password has been updated.")
            return redirect("ops_dashboard")
    else:
        form = PasswordChangeForm(user=request.user)

    return render(request, "core/password_change.html", {"form": form})
