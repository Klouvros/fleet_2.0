import csv
from datetime import timedelta
from urllib.parse import urlencode

from django.contrib import messages
from django.contrib.auth import update_session_auth_hash
from django.contrib.auth.forms import PasswordChangeForm
from django.contrib.auth.models import Group
from django.core.paginator import Paginator
from django.db import DatabaseError, connection, transaction
from django.db.models import Count, Q, Subquery
from django.http import HttpResponse, HttpResponseForbidden, JsonResponse
from django.shortcuts import get_object_or_404, redirect, render
from django.template.loader import render_to_string
from django.templatetags.static import static
from django.urls import reverse
from django.utils import timezone
from django.views.decorators.http import require_GET, require_POST

from apps.balances.services import get_latest_sheet_ops_summary
from apps.check_ins.services import get_live_queue_kpis
from apps.garage_check_in.services import get_garage_live_kpis
from apps.contracts.models import OwnerContract, OwnerContractExemption
from apps.contracts.services import get_bekmans_roster_audit
from apps.core.cache_utils import (
    CACHE_NS_OPS_DASHBOARD,
    cached_call,
    invalidate_ops_dashboard_cache,
)
from apps.core.forms import (
    ALL_STAFF_ROLE_GROUPS,
    STAFF_ROLE_ADMIN,
    STAFF_ROLE_OPERATIONS,
    STAFF_ROLE_READ_ONLY,
    DashboardSettingsForm,
    OpsModuleSettingsForm,
    StaffCreateForm,
    StaffEditForm,
    StaffPasswordResetForm,
    TenantConfigForm,
    count_other_active_admins,
    get_user_staff_role,
    parse_module_matrix_from_post,
    user_is_active_admin,
)
from apps.core.models import (
    AuditLog,
    DashboardSettings,
    OpsModuleSettings,
    StaffModuleAccess,
    TenantConfig,
    User,
)
from apps.core.services import (
    build_missing_driver_contacts_report,
    user_can_view_ops_contact_alerts,
)
from apps.inspections.services import get_fleet_inspection_compliance
from apps.core.sorting import apply_table_sort
from apps.core.time_utils import eastern_today
from apps.core.modules import (
    ACCESS_EDIT,
    ACCESS_NONE,
    ACCESS_READ_ONLY,
    FINANCE_CATEGORY,
    OPERATIONS_CATEGORY,
    can_manage_tif_settings,
    can_manage_toll_settings,
    clear_user_permission_cache,
    get_finance_module_keys,
    get_finance_modules,
    get_live_modules,
    get_operations_module_keys,
    get_operations_modules,
    get_ordered_modules,
    get_user_module_keys,
    get_valid_module_keys,
    has_module_access,
    user_has_finance_access,
)
from apps.core.entity_drawer_services import (
    build_driver_drawer_data,
    build_medallion_drawer_data,
)
from apps.core.permissions import (
    ADMIN_GROUP_NAME,
    admin_required,
    require_global_search_access,
    staff_required,
)
from apps.core.search_services import run_global_omni_search
from apps.crm.services import get_crm_ops_scorecard_summary
from apps.csuite.services import get_csuite_medallion_ops_scorecard_summary
from apps.driver_audit.services import get_driver_lease_audit
from apps.driver_requests.services import (
    get_curb_reconciliation_summary,
    get_driver_requests_kpis,
    safe_reconcile_open_driver_requests,
)
from apps.hack_ups.services import get_hack_ups_kpis
from apps.insurance.services import (
    get_insurance_ops_scorecard_summary,
    get_wc_exemption_violation_summary,
)
from apps.pos_mirror.models import PosOwner
from apps.savings.services import get_driver_savings_summary
from apps.sms.services import get_sms_ops_scorecard_counts
from apps.tif.services import get_tif_ops_scorecard_summary
from apps.tolls.services import get_tolls_ops_scorecard_summary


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


PWA_SERVICE_WORKER_JS = """\
// Fleet 2.0 PWA Service Worker — Strict Zero-PII / Network-Only Security Policy
// NEVER caches /ops/*, /api/*, /accounts/*, /login/*, /logout/*, /admin/*, or HTML documents.
const STATIC_CACHE = "fleet2-pwa-static-v1";

self.addEventListener("install", function () {
  self.skipWaiting();
});

self.addEventListener("activate", function (event) {
  event.waitUntil(
    caches.keys().then(function (keys) {
      return Promise.all(
        keys
          .filter(function (key) {
            return key !== STATIC_CACHE;
          })
          .map(function (key) {
            return caches.delete(key);
          })
      );
    }).then(function () {
      return self.clients.claim();
    })
  );
});

self.addEventListener("fetch", function (event) {
  var req = event.request;
  // Early-return native browser pass-through for non-GET and all HTML navigations
  if (req.method !== "GET" || req.mode === "navigate") {
    return;
  }

  var url;
  try {
    url = new URL(req.url);
  } catch (e) {
    return;
  }

  if (url.origin !== self.location.origin) {
    return;
  }

  var path = url.pathname || "";
  // Strictly never intercept authenticated, API, or dynamic routes
  if (
    path.startsWith("/ops") ||
    path.startsWith("/api") ||
    path.startsWith("/accounts") ||
    path.startsWith("/login") ||
    path.startsWith("/logout") ||
    path.startsWith("/admin") ||
    path.startsWith("/apply")
  ) {
    return;
  }

  // Only cache static PWA manifest and app icon PNGs
  var isAllowedStatic =
    path === "/manifest.webmanifest" || path.startsWith("/static/icons/");
  if (!isAllowedStatic) {
    return;
  }

  event.respondWith(
    caches.match(req).then(function (cached) {
      if (cached) {
        return cached;
      }
      return fetch(req).then(function (resp) {
        if (resp && resp.status === 200 && resp.type === "basic") {
          var copy = resp.clone();
          caches.open(STATIC_CACHE).then(function (cache) {
            cache.put(req, copy);
          });
        }
        return resp;
      });
    })
  );
});
"""


@require_GET
def pwa_manifest(request):
    """Serve the Fleet 2.0 Web App Manifest with 0 SQL queries."""
    manifest = {
        "name": "Fleet 2.0",
        "short_name": "Fleet 2.0",
        "description": "Fleet 2.0 Internal Operations Console",
        "start_url": "/ops/",
        "scope": "/",
        "display": "standalone",
        "theme_color": "#0f172a",
        "background_color": "#f8fafc",
        "icons": [
            {
                "src": static("icons/icon-192.png"),
                "sizes": "192x192",
                "type": "image/png",
                "purpose": "any maskable",
            },
            {
                "src": static("icons/icon-512.png"),
                "sizes": "512x512",
                "type": "image/png",
                "purpose": "any maskable",
            },
        ],
    }
    response = JsonResponse(
        manifest,
        content_type="application/manifest+json; charset=utf-8",
    )
    response["Cache-Control"] = "public, max-age=3600"
    return response


@require_GET
def pwa_service_worker(request):
    """Serve the minimal network-only-for-auth Fleet 2.0 service worker with 0 SQL queries."""
    response = HttpResponse(
        PWA_SERVICE_WORKER_JS,
        content_type="application/javascript; charset=utf-8",
    )
    response["Service-Worker-Allowed"] = "/"
    response["Cache-Control"] = "no-cache"
    return response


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
    can_access_garage_check_in = "garage_check_in" in allowed_set
    can_access_driver_requests = "driver_requests" in allowed_set
    can_access_sms = "sms" in allowed_set
    can_access_tif = "tif" in allowed_set
    can_access_csuite = "csuite" in allowed_set
    can_access_insurance_finance = "insurance_finance" in allowed_set
    can_access_tolls = "tolls" in allowed_set
    can_access_insurance_ops = "insurance_ops" in allowed_set
    can_access_crm = "crm" in allowed_set
    can_access_inspections = "inspections" in allowed_set
    can_access_missing_contacts = user_can_view_ops_contact_alerts(request.user)
    has_any_module = bool(allowed_set)

    dash_cfg = DashboardSettings.get_cached_values()
    show_ops_cards = bool(dash_cfg.get("show_operations_scorecards", True))
    show_fin_cards = bool(dash_cfg.get("show_finance_scorecards", True))

    perm_sig = (
        f"su={int(bool(request.user.is_superuser))}"
        f"|fin={int(user_has_finance_access(request.user))}"
        f"|so={int(show_ops_cards)}|sf={int(show_fin_cards)}"
        f"|insp={int(can_access_inspections)}|mc={int(can_access_missing_contacts)}"
        f"|mods={','.join(allowed_keys_sorted)}"
    )

    def _build_attention_cards() -> list[dict]:
        cards: list[dict] = []

        if can_access_contracts and show_ops_cards:
            today = timezone.localdate()
            window_60 = today + timedelta(days=60)

            # 1. Missing Contracts Card (single query using Subquery exclusions)
            covered_sq = OwnerContract.objects.filter(
                status__in=[OwnerContract.Status.EXECUTED, OwnerContract.Status.EXPIRED],
                pos_owner_id__isnull=False,
            ).values("pos_owner_id")
            exempt_sq = OwnerContractExemption.objects.filter(
                pos_owner_id__isnull=False
            ).values("pos_owner_id")
            missing_count = (
                PosOwner.objects.with_active_medallions()
                .exclude(owner_id__in=Subquery(covered_sq))
                .exclude(owner_id__in=Subquery(exempt_sq))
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
            contract_agg = OwnerContract.objects.aggregate(
                expired_count=Count(
                    "id", filter=Q(status=OwnerContract.Status.EXPIRED)
                ),
                due_no_renewal_count=Count(
                    "id",
                    filter=Q(
                        status=OwnerContract.Status.EXECUTED,
                        auto_renew=False,
                    )
                    & (
                        Q(notice_cutoff_date__lte=window_60)
                        | Q(expiration_date__lte=window_60)
                    ),
                ),
            )
            expired_count = int(contract_agg["expired_count"] or 0)
            due_no_renewal_count = int(contract_agg["due_no_renewal_count"] or 0)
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

        if can_access_driver_audit and show_ops_cards:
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

        if can_access_savings and show_ops_cards:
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

        if can_access_hack_ups and show_ops_cards:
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

        if can_access_balances and show_ops_cards:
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

        if can_access_check_ins and show_ops_cards:
            try:
                ci_kpis = get_live_queue_kpis(include_completed_today=False)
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
                        "module_label": "Office Check-In",
                        "title": "Office Check-In",
                        "count": waiting_count,
                        "severity": "red" if (unassigned_count > 0 or max_wait_minutes >= 20) else "amber",
                        "details": ci_details,
                        "url": reverse("check_ins:dashboard") + "?tab=live",
                        "cta_label": "Review",
                    }
                )

        if can_access_garage_check_in and show_ops_cards:
            try:
                g_kpis = get_garage_live_kpis(include_checked_out_today=False)
            except DatabaseError:
                g_kpis = None
            if g_kpis is not None and g_kpis["in_garage_count"] > 0:
                in_garage = g_kpis["in_garage_count"]
                flagged = g_kpis["flagged_count"]
                unassigned = g_kpis["unassigned_count"]
                g_details = [f"{in_garage} in garage"]
                if flagged > 0:
                    g_details.append(f"{flagged} flagged (expired/balance)")
                if unassigned > 0:
                    g_details.append(f"{unassigned} unassigned mechanic")
                cards.append(
                    {
                        "key": "garage_check_in",
                        "module_label": "Garage Check-In",
                        "title": "Garage Check-In",
                        "count": in_garage,
                        "severity": "red" if flagged > 0 else "amber",
                        "details": g_details,
                        "url": reverse("garage_check_in:dashboard") + "?tab=live",
                        "cta_label": "Review",
                    }
                )

        if can_access_driver_requests and show_ops_cards:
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

        if can_access_sms and show_ops_cards:
            sms_counts = get_sms_ops_scorecard_counts()
            failed_today_count = int(sms_counts.get("failed_today_count", 0))
            unsub_active_count = int(sms_counts.get("active_unsubscribed_count", 0))
            sms_alert_total = failed_today_count + unsub_active_count
            if sms_alert_total > 0:
                sms_details = []
                if unsub_active_count > 0:
                    sms_details.append(
                        f"{unsub_active_count} active driver{'s' if unsub_active_count != 1 else ''} unsubscribed / DNM in JustCall"
                    )
                if failed_today_count > 0:
                    sms_details.append(
                        f"{failed_today_count} failed SMS deliver{'y' if failed_today_count == 1 else 'ies'} today"
                    )
                target_url = (
                    reverse("sms:dashboard") + "?tab=logs"
                    if unsub_active_count > 0
                    else reverse("sms:dashboard") + "?tab=logs&status=FAILED"
                )
                cards.append(
                    {
                        "key": "justcall_sms",
                        "module_label": "JustCall SMS",
                        "title": "JustCall SMS",
                        "count": sms_alert_total,
                        "severity": "red",
                        "details": sms_details,
                        "url": target_url,
                        "cta_label": "Review",
                    }
                )

        if can_access_tif and show_fin_cards:
            try:
                tif_summary = get_tif_ops_scorecard_summary()
            except DatabaseError:
                tif_summary = {
                    "pending_app_count": 0,
                    "missing_payment_count": 0,
                    "overdue_hack_up_count": 0,
                    "overdue_hack_up_days": 60,
                    "total_count": 0,
                }
            pending_app = int(tif_summary.get("pending_app_count", 0))
            missing_pay = int(tif_summary.get("missing_payment_count", 0))
            overdue_hu = int(tif_summary.get("overdue_hack_up_count", 0))
            overdue_days = int(tif_summary.get("overdue_hack_up_days", 60))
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
                        f"{overdue_hu} overdue hack-up payout{'s' if overdue_hu != 1 else ''} (>{overdue_days}d)"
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

        if can_access_csuite and show_fin_cards:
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

        if can_access_tolls and show_fin_cards:
            tolls_summary = get_tolls_ops_scorecard_summary()
            open_tolls = int(tolls_summary.get("open_count", 0))
            if open_tolls > 0:
                open_total = tolls_summary.get("open_total", "0.00")
                open_tags = int(tolls_summary.get("unique_open_tags", 0))
                lookback = int(tolls_summary.get("lookback_days", 30))
                cards.append(
                    {
                        "key": "toll_transactions",
                        "module_label": "Toll Transactions",
                        "title": "Unassigned Tolls",
                        "count": open_tolls,
                        "severity": "amber",
                        "details": [
                            f"${open_total} across {open_tags} tag{'s' if open_tags != 1 else ''} ({lookback}d window)"
                        ],
                        "url": reverse("tolls:dashboard") + "?tab=unresolved",
                        "cta_label": "Reconcile",
                    }
                )

        if (can_access_insurance_finance and show_fin_cards) or (
            can_access_insurance_ops and show_ops_cards
        ):
            wc_viol = get_wc_exemption_violation_summary()
            viol_count = int(wc_viol.get("violation_count", 0))
            if viol_count > 0:
                sample_meds = ", ".join(
                    v["medallion_no"] for v in wc_viol.get("violated_medallions", [])[:4]
                )
                target_url = (
                    reverse("insurance:finance_dashboard") + "?tab=wc&sub=allocation&filter=violation"
                    if can_access_insurance_finance
                    else reverse("insurance:ops_dashboard")
                )
                cards.append(
                    {
                        "key": "insurance_wc_exemption_violation",
                        "module_label": "Insurance Compliance",
                        "title": "MOD WC Exemption Violations",
                        "count": viol_count,
                        "severity": "red",
                        "details": [
                            f"{viol_count} MOD-exempt medallion{'s' if viol_count != 1 else ''} now violate 1-driver limit"
                            + (f" ({sample_meds})" if sample_meds else "")
                        ],
                        "url": target_url,
                        "cta_label": "Review",
                    }
                )

        if can_access_insurance_ops and show_ops_cards:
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
                    reverse("insurance:ops_dashboard") + "?tab=watch_list&filter=new_accidents"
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

        if can_access_crm and show_ops_cards:
            crm_summary = get_crm_ops_scorecard_summary()
            inv_cnt = int(crm_summary.get("in_inventory_count", 0))
            stale_cnt = int(crm_summary.get("stale_inventory_count", 0))
            sched_cnt = int(crm_summary.get("scheduled_returns_count", 0))
            fu_cnt = int(crm_summary.get("overdue_follow_ups_count", 0))
            price_val_cnt = int(crm_summary.get("pending_price_validation_count", 0))
            ret_val_cnt = int(crm_summary.get("pending_return_validation_count", 0))
            val_total = price_val_cnt + ret_val_cnt
            ins_handoff_cnt = int(crm_summary.get("pending_insurance_handoff_count", 0))
            ins_opps_cnt = int(crm_summary.get("pending_insurance_opps_count", 0))
            ins_cases_cnt = int(crm_summary.get("pending_insurance_cases_count", 0))

            crm_pipeline_total = inv_cnt + sched_cnt + fu_cnt
            if crm_pipeline_total > 0:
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
                severity = "red" if (stale_cnt > 0 or fu_cnt > 0) else "amber"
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
                        "count": crm_pipeline_total,
                        "severity": severity,
                        "details": crm_details,
                        "url": target_url,
                        "cta_label": "Review",
                    }
                )

            if val_total > 0:
                val_pills: list[dict] = []
                if price_val_cnt > 0:
                    val_pills.append(
                        {
                            "label": f"{price_val_cnt} Price Management",
                            "url": reverse("crm:dashboard") + "?tab=price_management&filter=pending",
                        }
                    )
                if ret_val_cnt > 0:
                    val_pills.append(
                        {
                            "label": f"{ret_val_cnt} Return History",
                            "url": reverse("crm:dashboard") + "?tab=return_history&filter=pending",
                        }
                    )
                val_url = (
                    reverse("crm:dashboard") + "?tab=price_management&filter=pending"
                    if price_val_cnt > 0
                    else reverse("crm:dashboard") + "?tab=return_history&filter=pending"
                )
                cards.append(
                    {
                        "key": "crm_pending_validations",
                        "module_label": "CRM",
                        "title": "CRM Validations Needed",
                        "count": val_total,
                        "subtext": "Price management & returns pending validation",
                        "severity": "amber",
                        "pills": val_pills,
                        "url": val_url,
                        "cta_label": "Review Validations",
                    }
                )

            if ins_handoff_cnt > 0:
                ins_handoff_details: list[str] = []
                if ins_opps_cnt > 0:
                    ins_handoff_details.append(
                        f"{ins_opps_cnt} add{'s' if ins_opps_cnt != 1 else ''} pending validation (Closed Won)"
                    )
                if ins_cases_cnt > 0:
                    ins_handoff_details.append(
                        f"{ins_cases_cnt} return{'s' if ins_cases_cnt != 1 else ''} pending validation (Remove Primary)"
                    )
                cards.append(
                    {
                        "key": "crm_insurance_handoff",
                        "module_label": "CRM",
                        "title": "CRM Insurance Handoff",
                        "count": ins_handoff_cnt,
                        "severity": "amber",
                        "details": ins_handoff_details,
                        "url": reverse("crm:dashboard") + "?tab=insurance_handoff&filter=pending",
                        "cta_label": "Review Insurance Handoff",
                    }
                )

        if can_access_inspections and show_ops_cards:
            try:
                comp = get_fleet_inspection_compliance()
            except DatabaseError:
                comp = None
            if comp is not None:
                summ = comp["summary"]
                tlc_od = int(summ["tlc"]["overdue"])
                tlc_ds = int(summ["tlc"]["due_soon"])
                mr_od = int(summ["mile_run"]["overdue"])
                mr_ds = int(summ["mile_run"]["due_soon"])
                st_od = int(summ["state"]["overdue"])
                st_ds = int(summ["state"]["due_soon"])
                total_od_items = tlc_od + mr_od + st_od
                total_ds_items = tlc_ds + mr_ds + st_ds
                distinct_od_cabs = int(summ["total_any_overdue"])
                distinct_ds_cabs = int(summ["total_any_due_soon"])

                if total_od_items > 0 or total_ds_items > 0:
                    if total_od_items > 0:
                        headline_count = total_od_items
                        severity = "red"
                        subtext = (
                            f"{total_od_items} overdue item{'s' if total_od_items != 1 else ''} "
                            f"across {distinct_od_cabs} cab{'s' if distinct_od_cabs != 1 else ''}"
                        )
                        target_url = reverse("inspections:dashboard") + "?type=all&status=overdue"
                    else:
                        headline_count = total_ds_items
                        severity = "amber"
                        subtext = (
                            f"{total_ds_items} due soon across {distinct_ds_cabs} "
                            f"cab{'s' if distinct_ds_cabs != 1 else ''}"
                        )
                        target_url = reverse("inspections:dashboard") + "?type=all&status=due_soon"

                    cards.append(
                        {
                            "key": "inspections_combined",
                            "module_label": "Inspections & Mile Runs",
                            "title": "Inspections & Mile Runs",
                            "count": headline_count,
                            "subtext": subtext,
                            "severity": severity,
                            "url": target_url,
                            "cta_label": "View All Inspections",
                            "sub_links": [
                                {
                                    "label": "TLC Inspection",
                                    "overdue": tlc_od,
                                    "due_soon": tlc_ds,
                                    "url": reverse("inspections:dashboard") + "?type=tlc&status=overdue",
                                },
                                {
                                    "label": "Mile Run",
                                    "overdue": mr_od,
                                    "due_soon": mr_ds,
                                    "url": reverse("inspections:dashboard") + "?type=mile_run&status=overdue",
                                },
                                {
                                    "label": "State Inspection",
                                    "overdue": st_od,
                                    "due_soon": st_ds,
                                    "url": reverse("inspections:dashboard") + "?type=state&status=overdue",
                                },
                            ],
                        }
                    )

        if can_access_missing_contacts and show_ops_cards:
            try:
                contact_report = build_missing_driver_contacts_report()
            except DatabaseError:
                contact_report = None
            if contact_report is not None and contact_report["total_flagged_drivers"] > 0:
                flagged_total = int(contact_report["total_flagged_drivers"])
                miss_phone = int(contact_report["missing_phone_count"])
                miss_email = int(contact_report["missing_email_count"])
                miss_both = int(contact_report["missing_both_count"])
                contact_pills = [
                    {
                        "label": f"{miss_phone} Missing Phone",
                        "url": reverse("missing_contacts_dashboard") + "?filter=phone",
                    },
                    {
                        "label": f"{miss_email} Missing Email",
                        "url": reverse("missing_contacts_dashboard") + "?filter=email",
                    },
                ]
                if miss_both > 0:
                    contact_pills.append(
                        {
                            "label": f"{miss_both} Missing Both",
                            "url": reverse("missing_contacts_dashboard") + "?filter=both",
                        }
                    )
                cards.append(
                    {
                        "key": "missing_driver_contacts",
                        "module_label": "Driver Contacts",
                        "title": "Missing Driver Contact Info",
                        "count": flagged_total,
                        "subtext": f"out of {contact_report['active_drivers_checked']} active drivers",
                        "severity": "red" if miss_both > 0 else "amber",
                        "url": reverse("missing_contacts_dashboard") + "?filter=all",
                        "cta_label": "Fix Driver Contacts",
                        "pills": contact_pills,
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

    from django_otp.plugins.otp_totp.models import TOTPDevice
    from apps.core.security import user_requires_mfa

    mfa_enabled_user_ids = set(
        TOTPDevice.objects.filter(
            confirmed=True,
            user_id__in=[u.pk for u in all_staff],
        ).values_list("user_id", flat=True)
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
                "mfa_required": user_requires_mfa(staff_user),
                "mfa_enabled": staff_user.pk in mfa_enabled_user_ids,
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

    from django_otp.plugins.otp_static.models import StaticDevice
    from apps.core.security import user_has_confirmed_totp, user_requires_mfa

    target_mfa_enabled = user_has_confirmed_totp(target_user)
    target_mfa_required = user_requires_mfa(target_user)
    static_dev = (
        StaticDevice.objects.filter(user=target_user, confirmed=True)
        .order_by("id")
        .first()
    )
    target_recovery_codes_left = static_dev.token_set.count() if static_dev else 0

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
            "target_mfa_enabled": target_mfa_enabled,
            "target_mfa_required": target_mfa_required,
            "target_recovery_codes_left": target_recovery_codes_left,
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


@admin_required
@require_GET
def settings_hub(request):
    """Unified Admin Settings Hub (/ops/settings/) organizing System, Modules, and Integrations."""
    from apps.after_hours.models import AfterHoursSettings
    from apps.contracts.models import ContractAlertSettings
    from apps.driver_requests.models import CurbApiSettings
    from apps.garage_check_in.models import GarageCheckInSettings
    from apps.hack_ups.models import HackUpSettings, VehicleModel
    from apps.insurance.models import InsuranceSettings
    from apps.notifications.models import SmtpSettings
    from apps.parts_audit.models import PartsAuditSettings
    from apps.sms.models import DriverEmailSettings, JustCallSettings
    from apps.statements.models import StatementSettings
    from apps.tif.models import TifSettings
    from apps.tolls.models import TollSettings

    tenant_cfg = TenantConfig.get_solo()
    dash_cfg = DashboardSettings.get_solo()
    ops_cfg = OpsModuleSettings.get_solo()
    contracts_cfg = ContractAlertSettings.get_solo()
    hu_cfg = HackUpSettings.get_solo()
    garage_cfg = GarageCheckInSettings.get_solo()
    parts_cfg = PartsAuditSettings.get_solo()
    stmt_cfg = StatementSettings.get_solo()
    ins_cfg = InsuranceSettings.get_solo()
    curb_cfg = CurbApiSettings.get_solo()
    ah_cfg = AfterHoursSettings.get_solo()
    jc_cfg = JustCallSettings.get_solo()
    drv_email_cfg = DriverEmailSettings.get_solo()
    smtp_cfg = SmtpSettings.get_solo()
    can_tif = can_manage_tif_settings(request.user)
    tif_cfg = TifSettings.get_solo() if can_tif else None
    can_tolls = can_manage_toll_settings(request.user)
    toll_cfg = TollSettings.get_solo() if can_tolls else None

    system_cards = [
        {
            "title": "Tenant & Branding Profile",
            "description": "Centralized company name, office address, support/leasing phones, emergency SMS prefix, logo, and (Superuser) domain, email fallbacks & 2FA issuer.",
            "url": reverse("tenant_settings"),
            "badge": tenant_cfg.short_name,
            "badge_tone": "indigo",
        },
        {
            "title": "Users & Permissions",
            "description": "Manage staff accounts, roles, per-module None / Read-Only / Edit access, and Finance Gate grants.",
            "url": reverse("staff_directory"),
            "badge": f"{User.objects.filter(user_type=User.UserType.STAFF, is_active=True).count()} active",
            "badge_tone": "slate",
        },
        {
            "title": "Dashboard & Alerts",
            "description": "Configure Bekman's sync stale banner threshold, Operations & Finance scorecard visibility, and announcement banner.",
            "url": reverse("dashboard_settings"),
            "badge": f"{dash_cfg.bekmans_stale_minutes}m stale cutoff",
            "badge_tone": "emerald",
        },
        {
            "title": "Sidebar Menu Order",
            "description": "Reorder Operations and Finance modules in the left sidebar navigation menu.",
            "url": reverse("navigation_settings"),
            "badge": "Custom Order" if dash_cfg.sidebar_module_order else "Default Order",
            "badge_tone": "indigo" if dash_cfg.sidebar_module_order else "slate",
        },
        {
            "title": "Operations Defaults",
            "description": "Set fleet-wide pagination page size and downstream Bekman's auto-sync pause switch.",
            "url": reverse("operations_settings"),
            "badge": f"{ops_cfg.default_page_size} rows / page",
            "badge_tone": "slate",
        },
        {
            "title": "Email (SMTP)",
            "description": "Configure Gmail REST API sender credentials and send test verification emails.",
            "url": reverse("notifications:email_settings"),
            "badge": "Configured" if smtp_cfg.has_service_account_json else "Not configured",
            "badge_tone": "emerald" if smtp_cfg.has_service_account_json else "amber",
        },
        {
            "title": "Notifications & Roster Watch",
            "description": "Configure automated email alerts when medallions are added or removed in Bekman's.",
            "url": reverse("notifications:notifications_settings"),
            "badge": "Active",
            "badge_tone": "slate",
        },
    ]

    module_cards = [
        {
            "title": "Owner Contracts Alerts",
            "description": "Configure contract expiration alert recipients (email & SMS), urgent/review windows, and Monday heartbeat.",
            "url": reverse("contracts_settings:settings"),
            "badge": f"{contracts_cfg.urgent_window_days}d / {contracts_cfg.review_window_days}d windows",
            "badge_tone": "slate",
        },
        {
            "title": "Insurance",
            "description": "Edit Bekman's lease-note surcharge keywords, test sample notes live, and (Finance Gate) configure liability base rates & commission.",
            "url": reverse("insurance_admin_settings"),
            "badge": f"{len(ins_cfg.get_bekmans_surcharge_keywords())} surcharge keywords",
            "badge_tone": "emerald",
        },
        {
            "title": "Hack Ups",
            "description": "Configure automatic WAV hack-up TIF notification trigger and default Hack Type / Vehicle Type.",
            "url": reverse("hack_up_admin_settings"),
            "badge": "Auto-notify TIF ON" if hu_cfg.auto_notify_tif_on_wav_complete else "Auto-notify TIF OFF",
            "badge_tone": "emerald" if hu_cfg.auto_notify_tif_on_wav_complete else "amber",
        },
        {
            "title": "Vehicle Models",
            "description": "Manage active vehicle model catalog and display order for Hack Ups dropdowns.",
            "url": reverse("hack_ups_settings:list"),
            "badge": f"{VehicleModel.objects.filter(is_active=True).count()} active models",
            "badge_tone": "slate",
        },
        {
            "title": "CRM",
            "description": "Manage CRM dropdown options, inventory aging threshold, and NYC TLC License Check settings.",
            "url": reverse("crm_settings:crm_settings"),
            "badge": "Active",
            "badge_tone": "slate",
        },
        {
            "title": "Garage Check-In",
            "description": "Configure editable high-installments & high-balance alert thresholds, mechanic roster, and workbook import.",
            "url": reverse("garage_check_in_settings:settings"),
            "badge": f"${int(garage_cfg.high_installments_threshold):,} inst / ${int(garage_cfg.high_balance_threshold):,} bal",
            "badge_tone": "amber",
        },
        {
            "title": "Parts & Vendor Audit",
            "description": "Configure price-breach, wrong-vendor, stock-dump, repeat-order, and SKU outlier audit thresholds.",
            "url": reverse("parts_audit_settings:settings"),
            "badge": f"+{parts_cfg.price_breach_pct}% breach / {parts_cfg.wrong_vendor_pct}% vendor",
            "badge_tone": "emerald",
        },
        {
            "title": "Weekly Statements",
            "description": "Configure Shadow Mode, 3:00 PM ET automated Gmail delivery (drive@qmltaxi.com), historical cutoff guard, and mismatch alerts.",
            "url": reverse("statements_settings:settings"),
            "badge": (
                "Shadow Mode"
                if stmt_cfg.shadow_mode_enabled
                else ("Auto-Send ON" if stmt_cfg.auto_send_enabled else "Live · Manual")
            ),
            "badge_tone": "amber" if stmt_cfg.shadow_mode_enabled else "emerald",
        },
    ]
    if can_tif and tif_cfg is not None:
        module_cards.append(
            {
                "title": "TIF Payments",
                "description": f"WAV keywords, TLC hack-up alert recipients, overdue threshold ({tif_cfg.hack_up_payment_overdue_days}d), and forecast defaults.",
                "url": reverse("tif_settings:tif_settings"),
                "badge": f"{tif_cfg.hack_up_payment_overdue_days}d overdue alert",
                "badge_tone": "indigo",
            }
        )
    if can_tolls and toll_cfg is not None:
        module_cards.append(
            {
                "title": "Toll Transactions",
                "description": f"Unassigned E-ZPass toll lookback window ({toll_cfg.lookback_days}d) from Bekman's v_ez_tran10.",
                "url": reverse("tolls_settings:toll_settings"),
                "badge": f"{toll_cfg.lookback_days}d lookback",
                "badge_tone": "indigo",
            }
        )

    integration_cards = [
        {
            "title": "Curb API",
            "description": "Encrypted Curb SOAP credentials and Read_CabDrivers / trip polling integration.",
            "url": reverse("driver_requests_settings:curb_settings"),
            "badge": "Configured" if curb_cfg.is_configured else "Not configured",
            "badge_tone": "emerald" if curb_cfg.is_configured else "amber",
        },
        {
            "title": "JustCall SMS",
            "description": "JustCall SMS / MMS credentials, sender number, and daily automation trigger schedule.",
            "url": reverse("sms_settings:justcall_settings"),
            "badge": "Configured" if jc_cfg.is_configured else "Not configured",
            "badge_tone": "emerald" if jc_cfg.is_configured else "amber",
        },
        {
            "title": "Driver Email (SMTP)",
            "description": "Google Workspace SMTP driver communications (drive@qmltaxi.com), daily send cap, and batch pacing.",
            "url": reverse("driver_email_settings:settings"),
            "badge": "Configured" if drv_email_cfg.is_smtp_configured else "Missing App Password",
            "badge_tone": "emerald" if drv_email_cfg.is_smtp_configured else "amber",
        },
        {
            "title": "Office Check-In & Slack",
            "description": "Encrypted Slack webhook alerts and Lobby Check-In representative / group assignments.",
            "url": reverse("check_ins_settings:slack_settings"),
            "badge": "Configured",
            "badge_tone": "slate",
        },
        {
            "title": "After-Hours AI (Retell)",
            "description": "Retell AI webhooks, editable towing partners, Curb/TLC/DMV contacts, emergency alerts, and driver auto-SMS templates.",
            "url": reverse("after_hours_settings:settings"),
            "badge": (
                "Enabled"
                if (ah_cfg.is_enabled and ah_cfg.is_configured)
                else ("Key Missing" if not ah_cfg.is_configured else "Alerts Paused")
            ),
            "badge_tone": (
                "emerald"
                if (ah_cfg.is_enabled and ah_cfg.is_configured)
                else "amber"
            ),
        },
    ]

    return render(
        request,
        "core/settings_hub.html",
        {
            "system_cards": system_cards,
            "module_cards": module_cards,
            "integration_cards": integration_cards,
        },
    )


@admin_required
def dashboard_settings_view(request):
    """Admin-only configuration page for Dashboard & Alerts (/ops/settings/dashboard/)."""
    cfg = DashboardSettings.get_solo()
    if request.method == "POST":
        form = DashboardSettingsForm(request.POST, instance=cfg)
        if form.is_valid():
            with transaction.atomic():
                obj = form.save(commit=False)
                obj.updated_by = request.user
                obj.save()
                AuditLog.objects.create(
                    actor=request.user,
                    module="core",
                    record_id="dashboard_settings",
                    action="DASHBOARD_SETTINGS_UPDATED",
                    diff_json={
                        "bekmans_stale_minutes": obj.bekmans_stale_minutes,
                        "tlc_inspection_warn_days": obj.tlc_inspection_warn_days,
                        "mile_run_warn_days": obj.mile_run_warn_days,
                        "state_inspection_warn_days": obj.state_inspection_warn_days,
                        "show_finance_scorecards": obj.show_finance_scorecards,
                        "show_operations_scorecards": obj.show_operations_scorecards,
                        "announcement_banner": obj.announcement_banner,
                    },
                )
            invalidate_ops_dashboard_cache()
            messages.success(request, "Saved Dashboard & Alerts settings.")
            return redirect("dashboard_settings")
    else:
        form = DashboardSettingsForm(instance=cfg)

    return render(
        request,
        "core/settings_dashboard.html",
        {"config": cfg, "form": form},
    )


@admin_required
def tenant_settings_view(request):
    """Enterprise Tenant & Branding configuration (/ops/settings/tenant/) with Superuser vs. Admin tiering."""
    cfg = TenantConfig.get_solo()
    actor_is_superuser = bool(request.user.is_superuser)

    if request.method == "POST":
        before_snapshot = {
            f: getattr(cfg, f) for f in TenantConfig.ALL_CONFIG_FIELDS
        }
        form = TenantConfigForm(
            request.POST,
            instance=cfg,
            actor_is_superuser=actor_is_superuser,
        )
        if form.is_valid():
            with transaction.atomic():
                obj = form.save(commit=False)
                if not actor_is_superuser:
                    for field_name in TenantConfig.SUPERUSER_ONLY_FIELDS:
                        setattr(obj, field_name, before_snapshot[field_name])
                obj.updated_by = request.user
                obj.save()

                diff = {}
                for field_name in TenantConfig.ALL_CONFIG_FIELDS:
                    old_val = before_snapshot[field_name]
                    new_val = getattr(obj, field_name)
                    if old_val != new_val:
                        diff[field_name] = {"old": old_val, "new": new_val}

                AuditLog.objects.create(
                    actor=request.user,
                    module="core",
                    record_id="tenant_config",
                    action="TENANT_CONFIG_UPDATED",
                    diff_json={
                        "changed_fields": diff,
                        "actor_is_superuser": actor_is_superuser,
                    },
                )
            messages.success(request, "Saved Tenant & Branding configuration.")
            return redirect("tenant_settings")
    else:
        form = TenantConfigForm(
            instance=cfg,
            actor_is_superuser=actor_is_superuser,
        )

    from apps.core.themes import THEMES

    return render(
        request,
        "core/settings_tenant.html",
        {
            "config": cfg,
            "form": form,
            "actor_is_superuser": actor_is_superuser,
            "superuser_fields": TenantConfig.SUPERUSER_ONLY_FIELDS,
            "admin_fields": TenantConfig.ADMIN_EDITABLE_FIELDS,
            "tenant_cached": TenantConfig.get_cached_values(),
            "theme_presets": THEMES,
        },
    )


@admin_required
@require_POST
def tenant_settings_reset(request):
    """1-click Reset to Default for TenantConfig (Admin resets Admin fields; Superuser resets all fields)."""
    cfg = TenantConfig.get_solo()
    actor_is_superuser = bool(request.user.is_superuser)
    fields_to_reset = (
        TenantConfig.ALL_CONFIG_FIELDS
        if actor_is_superuser
        else TenantConfig.ADMIN_EDITABLE_FIELDS
    )

    before_snapshot = {f: getattr(cfg, f) for f in fields_to_reset}
    with transaction.atomic():
        diff = {}
        for field_name in fields_to_reset:
            default_val = TenantConfig.DEFAULT_VALUES[field_name]
            old_val = before_snapshot[field_name]
            if old_val != default_val:
                diff[field_name] = {"old": old_val, "new": default_val}
            setattr(cfg, field_name, default_val)
        cfg.updated_by = request.user
        cfg.save()

        AuditLog.objects.create(
            actor=request.user,
            module="core",
            record_id="tenant_config",
            action="TENANT_CONFIG_RESET",
            diff_json={
                "scope": "all" if actor_is_superuser else "admin_only",
                "changed_fields": diff,
            },
        )

    messages.success(
        request,
        (
            "Reset all Tenant & Branding fields to QML defaults."
            if actor_is_superuser
            else "Reset Admin-editable branding & contact fields to QML defaults (Superuser infrastructure fields unchanged)."
        ),
    )
    return redirect("tenant_settings")


@admin_required
def operations_settings_view(request):
    """Admin-only configuration page for fleet-wide Operations defaults (/ops/settings/operations/)."""
    cfg = OpsModuleSettings.get_solo()
    if request.method == "POST":
        before_snapshot = {
            "default_page_size": cfg.default_page_size,
            "auto_sync_downstream_on_bekmans": cfg.auto_sync_downstream_on_bekmans,
        }
        form = OpsModuleSettingsForm(request.POST, instance=cfg)
        if form.is_valid():
            with transaction.atomic():
                obj = form.save(commit=False)
                obj.updated_by = request.user
                obj.save()
                diff = {}
                for field_name, old_val in before_snapshot.items():
                    new_val = getattr(obj, field_name)
                    if old_val != new_val:
                        diff[field_name] = {"old": old_val, "new": new_val}
                AuditLog.objects.create(
                    actor=request.user,
                    module="core",
                    record_id="ops_module_settings",
                    action="OPS_MODULE_SETTINGS_UPDATED",
                    diff_json={
                        "default_page_size": obj.default_page_size,
                        "auto_sync_downstream_on_bekmans": obj.auto_sync_downstream_on_bekmans,
                        "changed_fields": diff,
                    },
                )
            messages.success(request, "Saved Operations default settings.")
            return redirect("operations_settings")
    else:
        form = OpsModuleSettingsForm(instance=cfg)

    return render(
        request,
        "core/settings_operations.html",
        {"config": cfg, "form": form},
    )


def _sanitize_csv_cell(val) -> str:
    if val is None:
        return ""
    text = str(val)
    if text and text[0] in ("=", "+", "-", "@", "\t", "\r"):
        return f"'{text}"
    return text


def _parse_posted_module_keys(post_data, field_name: str, valid_keys: set[str]) -> list[str]:
    tokens: list[str] = []
    for raw in post_data.getlist(field_name):
        for part in str(raw or "").split(","):
            key = part.strip()
            if key in valid_keys and key not in tokens:
                tokens.append(key)
    return tokens


@admin_required
def navigation_settings_view(request):
    """Admin-only configuration page for Left Sidebar Module Order (/ops/settings/navigation/)."""
    cfg = DashboardSettings.get_solo()
    can_edit_finance = user_has_finance_access(request.user)
    ops_default_keys = [m["key"] for m in get_operations_modules()]
    fin_default_keys = [m["key"] for m in get_finance_modules()]
    ops_valid = set(ops_default_keys)
    fin_valid = set(fin_default_keys)

    if request.method == "POST":
        action = (request.POST.get("action") or "save").strip().lower()
        existing_saved = list(cfg.sidebar_module_order or [])
        existing_fin_order = [k for k in existing_saved if k in fin_valid]

        if action == "reset":
            new_ops_order = []
            new_fin_order = [] if can_edit_finance else existing_fin_order
            new_order = list(new_fin_order)
        else:
            posted_ops = _parse_posted_module_keys(request.POST, "ops_order", ops_valid)
            new_ops_order = posted_ops + [k for k in ops_default_keys if k not in posted_ops]
            if can_edit_finance:
                posted_fin = _parse_posted_module_keys(request.POST, "finance_order", fin_valid)
                new_fin_order = posted_fin + [k for k in fin_default_keys if k not in posted_fin]
            else:
                new_fin_order = existing_fin_order
            new_order = new_ops_order + new_fin_order

        old_order = list(cfg.sidebar_module_order or [])
        with transaction.atomic():
            cfg.sidebar_module_order = new_order
            cfg.updated_by = request.user
            cfg.save()
            AuditLog.objects.create(
                actor=request.user,
                module="core",
                record_id="dashboard_settings",
                action="SIDEBAR_ORDER_UPDATED",
                diff_json={
                    "action": action,
                    "old_order": old_order,
                    "new_order": new_order,
                    "operations_order": new_ops_order,
                    "finance_included": can_edit_finance,
                },
            )
        invalidate_ops_dashboard_cache()
        messages.success(
            request,
            "Reset sidebar menu order to default."
            if action == "reset"
            else "Saved sidebar menu order.",
        )
        return redirect("navigation_settings")

    ops_modules = get_ordered_modules(
        OPERATIONS_CATEGORY, saved_order=cfg.sidebar_module_order or []
    )
    finance_modules = (
        get_ordered_modules(
            FINANCE_CATEGORY, saved_order=cfg.sidebar_module_order or []
        )
        if can_edit_finance
        else ()
    )
    return render(
        request,
        "core/settings_navigation.html",
        {
            "config": cfg,
            "ops_modules": ops_modules,
            "finance_modules": finance_modules,
            "can_edit_finance": can_edit_finance,
        },
    )


def _filter_missing_contacts_rows(request) -> tuple[dict, dict]:
    req_filter = (request.GET.get("filter") or "all").strip().lower()
    if req_filter not in ("all", "phone", "email", "both"):
        req_filter = "all"
    q = (request.GET.get("q") or "").strip()
    q_lower = q.lower()

    report = build_missing_driver_contacts_report()
    filtered: list[dict] = []
    for row in report["rows"]:
        if req_filter == "phone" and not row["missing_phone"]:
            continue
        elif req_filter == "email" and not row["missing_email"]:
            continue
        elif req_filter == "both" and not row["missing_both"]:
            continue

        if q_lower:
            haystack = " ".join(
                (
                    row["driver_name"],
                    row["hack_license"],
                    row["medallions_display"],
                    row["lease_types_display"],
                    row["phone_raw"],
                    row["email_raw"],
                )
            ).lower()
            if q_lower not in haystack:
                continue

        filtered.append(row)

    filtered, sort_state = apply_table_sort(
        filtered,
        request,
        {
            "driver": "driver_name",
            "hack": "hack_license",
            "medallions": "medallions_display",
            "phone_status": "phone_status_sort",
            "email_status": "email_status_sort",
        },
    )
    return report, {
        "filters": {"filter": req_filter, "q": q},
        "rows": filtered,
        "sort_state": sort_state,
    }


@staff_required
@require_GET
def missing_contacts_dashboard(request):
    """Sortable, paginated active drivers missing phone or email drill-down (/ops/missing-contacts/)."""
    if not user_can_view_ops_contact_alerts(request.user):
        return HttpResponseForbidden("Operational module access is required.")

    report, parsed = _filter_missing_contacts_rows(request)
    rows = parsed["rows"]
    filters = parsed["filters"]
    sort_state = parsed["sort_state"]

    paginator = Paginator(rows, 50)
    page_obj = paginator.get_page(request.GET.get("page"))

    filter_params = {"filter": filters["filter"]}
    if filters["q"]:
        filter_params["q"] = filters["q"]
    sort_params = {}
    if sort_state.get("sort"):
        sort_params["sort"] = sort_state["sort"]
        sort_params["dir"] = sort_state["dir"]

    return render(
        request,
        "core/missing_contacts_dashboard.html",
        {
            "report": report,
            "filters": filters,
            "page_obj": page_obj,
            "total_filtered": len(rows),
            "sort_state": sort_state,
            "filter_qs": urlencode(filter_params),
            "sort_qs": urlencode(sort_params),
            "export_url": f"{reverse('missing_contacts_export_csv')}?{urlencode(filter_params)}",
        },
    )


@staff_required
@require_GET
def missing_contacts_export_csv(request):
    """Export filtered active drivers missing phone or email cleanly to CSV."""
    if not user_can_view_ops_contact_alerts(request.user):
        return HttpResponseForbidden("Operational module access is required.")

    _, parsed = _filter_missing_contacts_rows(request)
    today_str = eastern_today().isoformat()

    response = HttpResponse(content_type="text/csv; charset=utf-8")
    response["Content-Disposition"] = (
        f'attachment; filename="missing_driver_contacts_{today_str}.csv"'
    )
    response["X-Content-Type-Options"] = "nosniff"

    writer = csv.writer(response)
    writer.writerow(
        [
            "Driver Name",
            "Hack License",
            "Medallion(s)",
            "Lease Type(s)",
            "Bekman's Phone",
            "Phone Status",
            "CRM Phone Fallback",
            "Bekman's Email",
            "Email Status",
            "CRM Email Fallback",
        ]
    )
    for row in parsed["rows"]:
        writer.writerow(
            [
                _sanitize_csv_cell(row["driver_name"]),
                _sanitize_csv_cell(row["hack_license"]),
                _sanitize_csv_cell(row["medallions_display"]),
                _sanitize_csv_cell(row["lease_types_display"]),
                _sanitize_csv_cell(row["phone_raw"]),
                _sanitize_csv_cell("Missing" if row["missing_phone"] else "Valid"),
                _sanitize_csv_cell(row["crm_phone_fallback"]),
                _sanitize_csv_cell(row["email_raw"]),
                _sanitize_csv_cell("Missing" if row["missing_email"] else "Valid"),
                _sanitize_csv_cell(row["crm_email_fallback"]),
            ]
        )
    return response


@require_global_search_access
@require_GET
def global_omni_search(request):
    """HTMX Global Ctrl+K Omni-Search endpoint (<= 4 SQL queries, strict RBAC & Finance Gate)."""
    data = run_global_omni_search(request.user, request.GET.get("q", ""))
    html = render_to_string("core/_search_results.html", data)
    return HttpResponse(html)


@require_global_search_access
@require_GET
def entity_medallion_drawer(request, medallion_no: str):
    """Unified 360° Medallion view (HTMX slide-over partial or full-page fallback)."""
    data = build_medallion_drawer_data(request.user, medallion_no)
    is_htmx = (request.headers.get("HX-Request") or "").lower() == "true"
    if data is None:
        if is_htmx:
            return HttpResponse(
                '<div class="rounded-lg border border-red-200 bg-red-50 px-4 py-3 text-xs font-semibold text-red-800">'
                "Medallion not found in Bekman's mirror."
                "</div>",
                status=404,
            )
        return render(
            request,
            "core/entity_drawer_page.html",
            {
                "not_found": True,
                "not_found_label": f"Medallion {(medallion_no or '').strip().upper()} was not found.",
                "page_title": "Medallion Not Found",
            },
            status=404,
        )

    if is_htmx:
        html = render_to_string(
            "core/_entity_drawer_medallion.html",
            {**data, "is_full_page": False},
        )
        return HttpResponse(html)

    return render(
        request,
        "core/entity_drawer_page.html",
        {
            **data,
            "is_full_page": True,
            "partial_template": "core/_entity_drawer_medallion.html",
            "page_title": f"Medallion {data['medallion']['medallion_no']} · 360° View",
        },
    )


@require_global_search_access
@require_GET
def entity_driver_drawer(request, driver_id: int):
    """Unified 360° Driver view (HTMX slide-over partial or full-page fallback)."""
    data = build_driver_drawer_data(request.user, driver_id)
    is_htmx = (request.headers.get("HX-Request") or "").lower() == "true"
    if data is None:
        if is_htmx:
            return HttpResponse(
                '<div class="rounded-lg border border-red-200 bg-red-50 px-4 py-3 text-xs font-semibold text-red-800">'
                "Driver not found in Bekman's mirror."
                "</div>",
                status=404,
            )
        return render(
            request,
            "core/entity_drawer_page.html",
            {
                "not_found": True,
                "not_found_label": f"Driver #{driver_id} was not found.",
                "page_title": "Driver Not Found",
            },
            status=404,
        )

    if is_htmx:
        html = render_to_string(
            "core/_entity_drawer_driver.html",
            {**data, "is_full_page": False},
        )
        return HttpResponse(html)

    return render(
        request,
        "core/entity_drawer_page.html",
        {
            **data,
            "is_full_page": True,
            "partial_template": "core/_entity_drawer_driver.html",
            "page_title": f"{data['driver']['full_name']} · 360° View",
        },
    )
