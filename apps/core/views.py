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
    user_is_active_admin,
)
from apps.core.models import AuditLog, StaffModuleAccess, User
from apps.core.modules import (
    MODULE_BY_KEY,
    get_live_modules,
    get_user_module_keys,
    get_valid_module_keys,
    has_module_access,
)
from apps.core.permissions import admin_required, staff_required
from apps.driver_audit.services import get_driver_lease_audit
from apps.driver_requests.services import (
    get_curb_reconciliation_summary,
    get_driver_requests_kpis,
    safe_reconcile_open_driver_requests,
)
from apps.hack_ups.services import get_hack_ups_kpis
from apps.pos_mirror.models import PosOwner
from apps.savings.services import get_driver_savings_summary
from apps.sms.services import get_sms_failed_today_count
from apps.tif.services import (
    get_tif_ops_scorecard_summary,
    safe_sync_tif_enrollments_from_bekmans,
)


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
    can_access_contracts = has_module_access(request.user, "contracts")
    can_access_driver_audit = has_module_access(request.user, "driver_audit")
    can_access_savings = has_module_access(request.user, "savings")
    can_access_hack_ups = has_module_access(request.user, "hack_ups")
    can_access_balances = has_module_access(request.user, "balances")
    can_access_check_ins = has_module_access(request.user, "check_ins")
    can_access_driver_requests = has_module_access(request.user, "driver_requests")
    can_access_sms = has_module_access(request.user, "sms")
    can_access_tif = has_module_access(request.user, "tif")
    has_any_module = bool(get_user_module_keys(request.user))

    attention_cards: list[dict] = []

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
            attention_cards.append(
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
            attention_cards.append(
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
            attention_cards.append(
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
            attention_cards.append(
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
            attention_cards.append(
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
            attention_cards.append(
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
                attention_cards.append(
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
            attention_cards.append(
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
            attention_cards.append(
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
            attention_cards.append(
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
        safe_sync_tif_enrollments_from_bekmans()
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
            attention_cards.append(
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
    }
    return render(request, "ops/dashboard.html", context)


def _assign_single_staff_role(user: User, role_name: str) -> None:
    """Replace any existing staff role group memberships with strictly the chosen role."""
    existing_role_groups = Group.objects.filter(name__in=ALL_STAFF_ROLE_GROUPS)
    if existing_role_groups.exists():
        user.groups.remove(*existing_role_groups)
    target_group, _ = Group.objects.get_or_create(name=role_name)
    user.groups.add(target_group)


def _sync_user_modules(
    user: User,
    desired_keys: list[str],
    *,
    granted_by: User,
) -> tuple[list[str], list[str]]:
    """Atomically sync StaffModuleAccess rows for `user` to match `desired_keys`."""
    valid_keys = get_valid_module_keys()
    old_keys = sorted(
        StaffModuleAccess.objects.filter(user=user).values_list("module_key", flat=True)
    )
    new_keys = sorted(set(desired_keys) & valid_keys)

    to_remove = set(old_keys) - set(new_keys)
    to_add = set(new_keys) - set(old_keys)

    if to_remove:
        StaffModuleAccess.objects.filter(user=user, module_key__in=to_remove).delete()
    for key in sorted(to_add):
        StaffModuleAccess.objects.get_or_create(
            user=user,
            module_key=key,
            defaults={"granted_by": granted_by},
        )

    if hasattr(user, "_cached_module_keys"):
        delattr(user, "_cached_module_keys")

    return old_keys, new_keys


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
        .order_by("-is_active", "username")
    )

    live_key_order = [m["key"] for m in get_live_modules()]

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

        is_admin_role = role_label == STAFF_ROLE_ADMIN or staff_user.is_superuser
        granted_keys = {m.module_key for m in staff_user.module_access.all()}
        module_labels = [
            MODULE_BY_KEY[k]["label"]
            for k in live_key_order
            if k in granted_keys and k in MODULE_BY_KEY
        ]

        enriched_rows.append(
            {
                "user": staff_user,
                "full_name": staff_user.get_full_name().strip(),
                "role": role_label,
                "is_admin_role": is_admin_role,
                "module_labels": module_labels,
                "is_self": staff_user.pk == request.user.pk,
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
    live_modules = get_live_modules()
    if request.method == "POST":
        form = StaffCreateForm(request.POST)
        if form.is_valid():
            data = form.cleaned_data
            role = data["role"]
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
                )
                _assign_single_staff_role(new_user, role)
                if role == STAFF_ROLE_ADMIN:
                    assigned_modules = ["ALL (Admin)"]
                else:
                    _, assigned_modules = _sync_user_modules(
                        new_user,
                        data.get("modules") or [],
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
                        "modules": assigned_modules,
                        "user_type": new_user.user_type,
                    },
                )
            messages.success(
                request,
                f"Created staff account '{new_user.username}' with role {role}.",
            )
            return redirect("staff_directory")
    else:
        form = StaffCreateForm()

    selected_modules = set(form["modules"].value() or [])
    return render(
        request,
        "core/staff_create.html",
        {
            "form": form,
            "live_modules": live_modules,
            "selected_modules": selected_modules,
        },
    )


@admin_required
def staff_edit(request, user_id: int):
    target_user = get_object_or_404(
        User.objects.prefetch_related("groups", "module_access"),
        pk=user_id,
        user_type=User.UserType.STAFF,
    )
    old_role = get_user_staff_role(target_user)
    live_modules = get_live_modules()
    current_explicit_modules = sorted(
        m.module_key for m in target_user.module_access.all()
    )

    if request.method == "POST":
        form = StaffEditForm(
            request.POST,
            actor=request.user,
            target_user=target_user,
        )
        if form.is_valid():
            data = form.cleaned_data
            new_role = data["role"]
            diff: dict = {"username": target_user.username}

            if target_user.first_name != data["first_name"]:
                diff["first_name"] = {"old": target_user.first_name, "new": data["first_name"]}
            if target_user.last_name != data["last_name"]:
                diff["last_name"] = {"old": target_user.last_name, "new": data["last_name"]}
            if target_user.email != data["email"]:
                diff["email"] = {"old": target_user.email, "new": data["email"]}
            diff["role"] = {"old": old_role, "new": new_role}

            with transaction.atomic():
                target_user.first_name = data["first_name"]
                target_user.last_name = data["last_name"]
                target_user.email = data["email"]
                target_user.save(update_fields=["first_name", "last_name", "email"])
                _assign_single_staff_role(target_user, new_role)

                if new_role == STAFF_ROLE_ADMIN:
                    old_mods, _ = _sync_user_modules(
                        target_user,
                        [],
                        granted_by=request.user,
                    )
                    old_modules_log = ["ALL (Admin)"] if old_role == STAFF_ROLE_ADMIN else old_mods
                    new_modules_log = ["ALL (Admin)"]
                else:
                    old_mods, new_mods = _sync_user_modules(
                        target_user,
                        data.get("modules") or [],
                        granted_by=request.user,
                    )
                    old_modules_log = ["ALL (Admin)"] if old_role == STAFF_ROLE_ADMIN else old_mods
                    new_modules_log = new_mods

                modules_changed = old_modules_log != new_modules_log
                if modules_changed:
                    diff["old_modules"] = old_modules_log
                    diff["new_modules"] = new_modules_log

                if old_role != new_role:
                    action = "STAFF_ROLE_CHANGED"
                elif modules_changed:
                    action = "STAFF_MODULES_UPDATED"
                else:
                    action = "STAFF_UPDATED"

                AuditLog.objects.create(
                    actor=request.user,
                    module="core",
                    record_id=str(target_user.pk),
                    action=action,
                    diff_json=diff,
                )

            messages.success(
                request,
                f"Updated staff account '{target_user.username}' (Role: {new_role}).",
            )
            return redirect("staff_directory")
    else:
        initial_modules = (
            [m["key"] for m in live_modules]
            if old_role == STAFF_ROLE_ADMIN
            else current_explicit_modules
        )
        form = StaffEditForm(
            initial={
                "first_name": target_user.first_name,
                "last_name": target_user.last_name,
                "email": target_user.email,
                "role": old_role,
                "modules": initial_modules,
            },
            actor=request.user,
            target_user=target_user,
        )

    selected_modules = set(form["modules"].value() or [])
    return render(
        request,
        "core/staff_edit.html",
        {
            "form": form,
            "target_user": target_user,
            "current_role": old_role,
            "live_modules": live_modules,
            "selected_modules": selected_modules,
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
