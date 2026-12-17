---
name: audit-workbook
description: >-
  Reconciles Fleet 2.0 calculations, dry-run previews, and database snapshots
  against master Excel workbooks (.xlsx) across C-Suite Financials, TIF
  Payments, Insurance, and Hack Ups. Use when auditing formula parity,
  discrepancies, sign flips, or workbook importers.
---

# Audit Fleet 2.0 vs. Master Workbook

Follow this systematic procedure whenever reconciling Fleet 2.0 math or preloader output against an `.xlsx` source of truth (`QML - CSUITE FINANCIALS.xlsx`, `TIF Payments.xlsx`, `Insurance.xlsx`, `Workers Comp Policies.xlsx`, `Hack Ups.xlsx`, `QML CRM.xlsx`).

## 1. Inspect Importer & Service Parity
1. Read the module's `importers.py`, `services.py` (and `weekly_services.py` / `curb.py` / `curb_trips.py` if applicable), and corresponding tests (`tests/test_csuite.py`, `tests/test_tif.py`, `tests/test_insurance.py`, `tests/test_hack_ups.py`, `tests/test_crm.py`).
2. Inspect workbook formulas directly using `openpyxl` (`data_only=False` for formulas, `data_only=True` for cached Excel values) inside a non-destructive read-only inspection script—never mutate production rows during discovery.

## 2. Check Known Fleet 2.0 Reconciliation Failure Modes
Explicitly verify every one of these common discrepancy sources:
- **Week Boundary & Timezone Alignment:** Bekman's/Curb timestamps stored in UTC vs Eastern (`America/New_York`) week windows (`eastern_today()`, no `+1 week` forward shift on `CurbSettlementDay`).
- **Sign Conventions:** Driver payouts in `pos_mirror.pos_receipt_summaries.payment_amount` preserve their raw negative sign (`-1253.02`); fixed recurring weekly expenses (`weekly_amount = annual / 52`) preserve negative signs cleanly.
- **Live Override Dependencies:**
  - `TIF`: Uses `CsuiteSettings.target_growth_rate_pct` and `CsuiteSettings.retirement_years` (without calling `compute_csuite_snapshot()`). Curb TIF trips require `IMPTAX > 0` and exclude `111333`.
  - `Insurance WC`: Checks active driver count from live `pos_driver_lease_cards`; `wc_exempt_approved` requires `MOD` + `<= 1` driver (flags `EXEMPTION_VIOLATION` if `>= 2`).
  - `C-Suite Growth / Future Cars / CC Processing`: Confirm `cars_running = current_cars - inventory_cars` and latest completed week baselines (skip `#DIV/0!` partial current week).
- **Incomplete / Blank Rows & Trailing Spaces:** Handle trailing header spaces (e.g. `"HACK UP "`), positional indices where headers repeat, and skip blank trailing Excel rows.

## 3. Output Variance Table & Minimal Fix
Start your response with **`TL;DR Summary`** bullets, followed by:
1. **Variance Table:** `Metric | Workbook Value | Fleet 2.0 Value | Delta | Root Cause`
2. **Exact Fix & Verification:** Pinpoint the file/function causing each delta, verify idempotency and cache invalidation (`bump_cache_version`), and run the module's pytest suite + `manage.py check` before reporting parity.
