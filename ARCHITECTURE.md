# Fleet 2.0 Architecture Specification (Source of Truth)

## 1. System Overview & Infrastructure
- **Framework:** Django + HTMX (`static/js/htmx.min.js`) + pre-compiled Tailwind CSS v3.4 (`static/css/tailwind.min.css` via `scripts/build_tailwind.py`). No Node.js required in production.
- **Database:** PostgreSQL with two isolated schemas (`search_path = ops, pos_mirror, public`):
  - `ops`: Django-managed tables, migrations, RBAC, workflows, financials, and audit logs.
  - `pos_mirror`: Read-only mirror populated from Bekman's MS SQL (`WEBTAXI_QM`) by `sync_worker/sync_pos.py` (running on Office Windows Server). Every ORM model in `apps/pos_mirror/models.py` has `managed = False`.
- **Caching:** Cross-worker `FileBasedCache` (`/tmp/fleet2_django_cache` in prod, `LocMemCache` in pytest) keyed with O(1) namespace versions in `apps/core/cache_utils.py` (`CACHE_NS_CSUITE`, `CACHE_NS_INSURANCE`, `CACHE_NS_TIF`, `CACHE_NS_CRM`, `CACHE_NS_TOLLS`, `CACHE_NS_OPS_DASHBOARD`).
- **Timekeeping:** `USE_TZ = True` (UTC in DB), `TIME_ZONE = "America/New_York"`. Use `apps/core/time_utils.py` (`eastern_today`, `to_eastern`, `format_est_datetime`, `format_est_csv_datetime`) everywhere.

## 2. Live Module Registry (`apps/core/modules.py`)
### Operations (`category = "operations"`)
1. `contracts` (`apps/contracts/`, `/ops/contracts/`) — Lease contracts & e-sign tracking
2. `driver_audit` (`apps/driver_audit/`, `/ops/driver-audit/`) — Driver compliance & license audits
3. `savings` (`apps/savings/`, `/ops/savings/`) — Driver savings ledger & payouts
4. `hack_ups` (`apps/hack_ups/`, `/ops/hack-ups/`) — Vehicle hack-ups, milestones & workbook preloader
5. `balances` (`apps/balances/`, `/ops/balances/`) — Weekly driver balances & collections
6. `check_ins` (`apps/check_ins/`, `/ops/check-ins/`) — Office Check-In visitor intake, live Bekman's hack lookup, rep/group assignment with Slack alerts, and declined-driver alerts
7. `garage_check_in` (`apps/garage_check_in/`, `/ops/garage-check-in/`, `/ops/settings/garage-check-in/`) — Garage Check-In intake & checkout queue with live Bekman's medallion lookup, automated red flags (expired TLC Inspection, Mile Run, NY State Inspection, and dual editable high-installments & high-balance thresholds), `WKLY` highlighting, mechanic assignment, 1-click checkout, full-screen locked single-module kiosk mode (`is_garage_only_user`), and Superuser workbook preloader (`import_garage_check_in_workbook`)
8. `driver_requests` (`apps/driver_requests/`, `/ops/driver-requests/`) — Add/Remove Drivers, Bekman's Rate Card & Curb SOAP (`Read_CabDrivers`) fleet reconciliation (`CURB_IGNORED_DRIVER_IDS = {"111333"}`)
9. `sms` (`apps/sms/`, `/ops/sms/`) — JustCall SMS dispatch, MMS (`media_url`, `3` seg-equiv), atomic `select_for_update(skip_locked=True)` `SENDING` queue claiming, default phone deduplication + 24h `(phone, body_hash)` duplicate guard, GSM-7 sanitization + `max_segments_per_job`/`daily_segment_cap` caps, Admin stuck-`SENDING` recovery (`/ops/sms/batch/<pk>/resolve-stuck/`), scheduled send-time fleet refresh, expanded inspection `due_filter` audience filtering (with `/ops/sms/?tab=upcoming` redirecting to `/ops/inspections/`), daily automation rules, and Driver Email (`drive@qmltaxi.com`, MIME CID inline images)
10. `inspections` (`apps/inspections/`, `/ops/inspections/`) — Fleet TLC inspections (with Eastern appointment times), mile runs, NY State inspections, Primary/Secondary driver visibility, overdue/window (`7d`/`14d`/`30d`)/missing filters, CSV export, and 1-click SMS/Email `due_filter` handoff
11. `insurance_ops` (`apps/insurance/`, `/ops/insurance/`) — Surcharges, WC MOD 1-driver exemptions (`EXEMPTION_VIOLATION` on `>=2` active drivers), DDC List, Not Approved Drivers, Bekman's Accidents (`pos_accidents`), and Peter's Watch List
12. `crm` (`apps/crm/`, `/ops/crm/`) — 6-tab CRM (`Returns & Inventory`, `Return History`, `Opportunities`, `Price Management`, `Insurance Handoff`, `Contacts`), stage-gated Opportunities, manager validation queues, batched automatic NYC Open Data (`jb3k-j3gp`) TLC verification (`CrmTlcStatus`), strict `CRM Prospects` filtering (TLC Active & not currently driving in Bekman's `PosDriver`/`PosDriverLeaseCard`), and concise Executive Inventory & Upcoming Returns summary email (`/ops/crm/inventory-report/`, `/ops/settings/crm/inventory-report/save/`, `CrmInventoryReportEmailConfig`/`CrmInventoryReportEmailLog` via Gmail API)

### Finance Gate (`category = "finance"` — Superuser or `has_finance_access=True` only)
13. `tif` (`apps/tif/`, `/ops/finance/tif/` or `/ops/tif/`) — WAV TIF hack-up & quarterly tracking, Curb `GET_TRIPS_LOG11` (`IMPTAX > 0`), `Owner Direct TIF`, Bank ACH posting, and C-Suite-linked annual forecast
14. `csuite` (`apps/csuite/`, `/ops/finance/csuite/`) — Balance sheet, Operating Debt Service (Vehicle/SBA loans) vs. Owner Personal Medallion Loans (base-lease normalized in Operating Net Profit) with live autofill, Base-Lease-anchored per-medallion distributions & excess lease waterfall (`MedallionDistribution.exclude_from_excess`, automatic 100% `Public` exclusion, actual cash outflow `max(dist, |loan|)` in Per-Medallion P&L) & ownership cap table, run-rate P&L with `Add Backs` profit adjustments, immutable locked weekly snapshots (`WeeklyFinancialHistory` with `operating_loans`/`medallion_loans`/`medallion_loan_over_base_weekly` & `WeeklyMedallionPnlSnapshot`) across Weekly P&L, Weekly Report, Driver Health, and Per-Medallion P&L, printable Brief / Driver Health / Combined Packet views, editable automated & on-demand executive email delivery (`CsuiteReportEmailConfig` / `CsuiteReportEmailLog` via Gmail REST API), Curb Daily CC Settlements (`Get_Payments` / `Get_Manual_Payments`), and `Fleet Medallions` matrix
15. `insurance_finance` (`apps/insurance/`, `/ops/finance/insurance/`) — Liability & WC policies, Hereford statements, commission/rate settings, and C-Suite P&L feeds
16. `tolls` (`apps/tolls/`, `/ops/finance/tolls/` & `/ops/settings/tolls/`) — Unassigned E-ZPass tolls (`v_ez_tran10` / `V_EZPASS_TAG`, `assigndate IS NULL`), lookback window (`TollSettings`, default `30d`), and reconciliation queue

## 3. Core Platform Services (`apps/core/`, `apps/notifications/`)
- **RBAC:** Per-module `NONE` / `READ_ONLY` / `EDIT` permissions enforced via `@require_module_access("<key>")`; `Finance` access and destructive workbook preloaders gated to authorized users / Superusers.
- **Dashboard & Alerts (`/ops/`):** Standalone `inspections` module alert card (`TLC_INSPECTION`, `MILERUN`, `STATEINSPDT` at `/ops/inspections/`), active drivers missing phone/email (`/ops/missing-contacts/`), Curb mismatches, and Finance scorecards.
- **Admin Navigation & Settings:** Unified `/ops/settings/` hub and `/ops/settings/navigation/` (`DashboardSettings.sidebar_module_order`, cached via `get_ordered_modules()`).
- **Email Transport (HTTPS 443):** `apps/notifications/services.py` sends base64url MIME payloads via Gmail API (`users/me/messages/send`) using encrypted Service Account JSON (`apps/notifications/crypto.py`), separating `SmtpSettings` (`kosta@qmltaxi.com`) from `DriverEmailSettings` (`drive@qmltaxi.com`).
- **Sorting & Pagination:** Reusable `apps/core/sorting.py::apply_table_sort`, `{% sort_th %}`, and `apps/core/pagination.py` (50 rows/page).

## 4. `pos_mirror` Tables (`apps/pos_mirror/models.py`)
`pos_owners`, `pos_medallions` (with `tlc_inspection`, `mile_run`, `state_inspection`, `ins_policy`, `wcomp_policy`, `lease_type`), `pos_drivers`, `pos_driver_presets`, `pos_sync_heartbeat`, `pos_savings_transactions`, `pos_driver_balances`, `pos_driver_live_metrics`, `pos_driver_lease_cards` (active `DRIVER_LEASE_CARD` only), `pos_receipt_summaries` (chunked `RECEIPTID` fetch, native negative payout sign), `pos_weekly_fares`, `pos_accidents`, `pos_unassigned_tolls` (`v_ez_tran10` + `V_EZPASS_TAG` where `assigndate IS NULL`).

## 5. Key Management Commands
- **Sync & Cache:** `sync_mirror_downstream`, `init_roles`
- **Workers & Alerts:** `process_sms_queue`, `process_email_queue`, `run_daily_sms_automations`, `check_notifications`, `run_contract_alerts`, `create_weekly_balances`, `sync_crm_tlc_statuses`, `send_crm_inventory_report` (`deploy/` tracks `fleet2-sms-worker.{service,timer}` via `/tmp/fleet2_sms_worker.lock` and `fleet2-email-worker.{service,timer}` via `/tmp/fleet2_email_worker.lock`, every `30s` with `flock -n` as the sole queue drainers — no Gunicorn background subprocess spawning)
- **Curb & Bekman's:** `sync_curb_driver_requests`, `reconcile_fleet_curb`, `sync_tif_trips`, `sync_csuite_curb_payments`, `lock_csuite_weeks`, `send_csuite_weekly_reports`, `sync_bekmans_accidents`
- **Workbook Preloaders (Superuser/CLI):** `import_csuite_workbook`, `import_tif_workbook`, `import_insurance_workbook`, `import_wc_workbook`, `import_hack_ups_workbook`, `import_crm_workbook`, `import_garage_check_in_workbook`
