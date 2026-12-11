from collections import Counter
from datetime import timedelta

from django.contrib import messages
from django.contrib.auth import update_session_auth_hash
from django.contrib.auth.forms import PasswordChangeForm
from django.contrib.auth.models import Group
from django.db import DatabaseError, connection, transaction
from django.db.models import Q
from django.http import JsonResponse
from django.shortcuts import get_object_or_404, redirect, render
from django.utils import timezone
from django.views.decorators.http import require_GET, require_POST

from apps.contracts.models import OwnerContract, OwnerContractExemption
from apps.contracts.permissions import user_can_write_contracts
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
    get_valid_module_keys,
    has_module_access,
)
from apps.core.permissions import admin_required, staff_required
from apps.driver_audit.services import get_driver_lease_audit
from apps.pos_mirror.models import PosMedallion, PosOwner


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
    can_access_contracts = has_module_access(request.user, "contracts")
    can_access_driver_audit = has_module_access(request.user, "driver_audit")

    context: dict = {
        "can_access_contracts": can_access_contracts,
        "can_access_driver_audit": can_access_driver_audit,
        "has_any_module": can_access_contracts or can_access_driver_audit,
        "can_write": False,
    }

    if can_access_driver_audit:
        driver_audit = get_driver_lease_audit()
        context["driver_audit"] = driver_audit
        context["driver_audit_flagged_top"] = driver_audit["flagged_drivers"][:5]

    if not can_access_contracts:
        return render(request, "ops/dashboard.html", context)

    today = timezone.localdate()
    window_60 = today + timedelta(days=60)

    medallion_counts_by_owner = Counter(
        PosMedallion.objects.active().values_list("owner_id", flat=True)
    )
    active_medallions_count = sum(medallion_counts_by_owner.values())

    active_owners = list(PosOwner.objects.with_active_medallions())
    active_owners_count = len(active_owners)

    exempt_owner_ids = set(
        OwnerContractExemption.objects.values_list("pos_owner_id", flat=True)
    )
    exempt_active_owners_count = sum(
        1 for o in active_owners if o.owner_id in exempt_owner_ids
    )
    active_non_exempt_owners = [
        o for o in active_owners if o.owner_id not in exempt_owner_ids
    ]
    active_non_exempt_ids = {o.owner_id for o in active_non_exempt_owners}

    executed_contracts_qs = OwnerContract.objects.filter(
        status=OwnerContract.Status.EXECUTED
    )
    expired_contracts_qs = OwnerContract.objects.filter(
        status=OwnerContract.Status.EXPIRED
    )

    executed_owner_ids = set(
        executed_contracts_qs.values_list("pos_owner_id", flat=True)
    )
    covered_owner_ids = executed_owner_ids | set(
        expired_contracts_qs.values_list("pos_owner_id", flat=True)
    )

    # 1. Contract Coverage (active non-exempt owners covered by an EXECUTED contract)
    coverage_covered = len(active_non_exempt_ids & executed_owner_ids)
    coverage_total = len(active_non_exempt_ids)
    coverage_pct = round((coverage_covered / coverage_total) * 100) if coverage_total else 0

    # 2. Missing Contracts (active non-exempt owners without EXECUTED or EXPIRED, sorted by active meds DESC)
    missing_owners_all = [
        {
            "owner": owner,
            "active_medallion_count": medallion_counts_by_owner.get(owner.owner_id, 0),
        }
        for owner in active_non_exempt_owners
        if owner.owner_id not in covered_owner_ids
    ]
    missing_owners_all.sort(
        key=lambda row: (
            -row["active_medallion_count"],
            (row["owner"].owner_name or "").lower(),
        )
    )
    missing_contracts_count = len(missing_owners_all)
    missing_owners_top = missing_owners_all[:8]

    # 3. Expired / Past Notice Cutoff (EXPIRED + EXECUTED non-auto-renewing past cutoff)
    expired_or_past_cutoff_count = (
        expired_contracts_qs.count()
        + executed_contracts_qs.filter(
            auto_renew=False,
            notice_cutoff_date__lt=today,
        ).count()
    )

    # 4. Coming Due (Next 60 Days): EXECUTED contracts with notice_cutoff_date or expiration_date in [today, today+60]
    coming_due_60d_count = executed_contracts_qs.filter(
        Q(notice_cutoff_date__gte=today, notice_cutoff_date__lte=window_60)
        | Q(expiration_date__gte=today, expiration_date__lte=window_60)
    ).count()

    # Left Action Card: EXPIRED first, then EXECUTED with cutoff or expiration <= today + 60 days
    attention_contracts_all = list(
        OwnerContract.objects.filter(
            Q(status=OwnerContract.Status.EXPIRED)
            | Q(
                status=OwnerContract.Status.EXECUTED,
                notice_cutoff_date__lte=window_60,
            )
            | Q(
                status=OwnerContract.Status.EXECUTED,
                expiration_date__lte=window_60,
            )
        )
    )
    attention_contracts_all.sort(
        key=lambda c: (
            0 if c.status == OwnerContract.Status.EXPIRED else 1,
            c.notice_cutoff_date,
            c.expiration_date,
            (c.counterparty_name or "").lower(),
        )
    )
    attention_contracts_total = len(attention_contracts_all)
    attention_top_slice = attention_contracts_all[:8]

    attention_owner_ids = {c.pos_owner_id for c in attention_top_slice}
    pos_owners_by_id = {
        o.owner_id: o
        for o in PosOwner.objects.filter(owner_id__in=attention_owner_ids)
    }

    attention_contracts_top = []
    for contract in attention_top_slice:
        pos_owner = pos_owners_by_id.get(contract.pos_owner_id)
        days_left = (contract.notice_cutoff_date - today).days

        if contract.status == OwnerContract.Status.EXPIRED:
            badge_label = "Expired"
            badge_tone = "red"
        elif contract.is_in_auto_renew_window:
            badge_label = "Auto-Renewing"
            badge_tone = "blue"
        elif days_left < 0:
            badge_label = f"Past Cutoff ({abs(days_left)}d)"
            badge_tone = "red"
        elif days_left == 0:
            badge_label = "Due Today"
            badge_tone = "red"
        else:
            badge_label = f"Due in {days_left}d"
            badge_tone = "red" if days_left <= 14 else "amber"

        attention_contracts_top.append(
            {
                "contract": contract,
                "active_medallion_count": medallion_counts_by_owner.get(
                    contract.pos_owner_id, 0
                ),
                "badge_label": badge_label,
                "badge_tone": badge_tone,
                "pos_owner_inactive": bool(pos_owner and not pos_owner.is_active),
            }
        )

    scorecard = {
        "coverage_covered": coverage_covered,
        "coverage_total": coverage_total,
        "coverage_pct": coverage_pct,
        "missing_contracts_count": missing_contracts_count,
        "expired_or_past_cutoff_count": expired_or_past_cutoff_count,
        "coming_due_60d_count": coming_due_60d_count,
        "active_medallions_count": active_medallions_count,
        "active_owners_count": active_owners_count,
        "exempt_active_owners_count": exempt_active_owners_count,
    }

    roster_audit = get_bekmans_roster_audit()

    context.update(
        {
            "scorecard": scorecard,
            "roster_audit": roster_audit,
            "roster_health": roster_audit["counts"],
            "attention_contracts_top": attention_contracts_top,
            "attention_contracts_total": attention_contracts_total,
            "missing_owners_top": missing_owners_top,
            "missing_contracts_count": missing_contracts_count,
            "can_write": user_can_write_contracts(request.user),
            "active_medallions_count": active_medallions_count,
            "active_owners_count": active_owners_count,
        }
    )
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
