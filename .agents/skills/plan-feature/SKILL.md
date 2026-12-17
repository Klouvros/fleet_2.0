---
name: plan-feature
description: >-
  Plans Fleet 2.0 changes systematically before editing files. Use when designing
  multi-file features, schema migrations, RBAC/Finance Gate updates, Bekman's
  pos_mirror sync changes, or Curb/Gmail API integrations.
---

# Plan a Fleet 2.0 Feature

Follow this workflow whenever a request touches > 2 files, alters models/migrations, touches `pos_mirror`, or modifies RBAC/Finance behavior.

## 1. Inspect Live Code First
1. Read `ARCHITECTURE.md` and `GEMINI.md` for invariants.
2. Inspect the target app's `models.py`, `services.py`, `views.py`, `urls.py`, `apps/core/modules.py`, and existing templates/tests (`tests/`).
3. If POS data is involved, inspect `sync_worker/sync_pos.py` and `apps/pos_mirror/models.py` to confirm exact column names, types, and timezones (`ZoneInfo("America/New_York")` for naive Bekman's local datetimes).

## 2. Architecture & Invariant Checklist
Verify the design against every gate before proposing edits:
- **Schema Split:** Django migrations target `ops` only; `pos_mirror` models remain `managed = False`.
- **Deploy Order:** If `sync_pos.py` adds columns or tables, flag that the Office Windows Server must pull and run `sync_pos.py --once` **before** the Droplet pulls/migrates.
- **RBAC & Finance Gate:** Confirm whether the route belongs in `category = "finance"` (`tif`, `csuite`, `insurance_finance`) or `category = "operations"`, enforces `@require_module_access(...)`, blocks `POST` on `READ_ONLY` with `403`, and gates destructive actions to `is_superuser`.
- **Performance & Caching:** Identify which `CACHE_NS_*` namespace needs `bump_cache_version(...)` on write/sync, and keep tables paginated (`50/page`) and sortable (`apply_table_sort` + `{% sort_th %}`).
- **Domain Rules:** Preserve `CURB_IGNORED_DRIVER_IDS = {"111333"}`, `IMPTAX > 0` for TIF trips, `CsuiteSettings` growth/retirement override in TIF (no circular `compute_csuite_snapshot()` call), and split Gmail API senders (`kosta@` vs `drive@`).
- **UI Assets:** Flag if Tailwind CSS needs rebuilding (`scripts/build_tailwind.py`).

## 3. Present the Plan & Wait
Respond starting with **`TL;DR Summary`** bullets, then list:
1. Affected files and schema migrations.
2. Edge cases, failure modes, and Office/Droplet deploy ordering risks.
3. Exact verification plan (`manage.py check`, `makemigrations --check`, pytest targets, and Tailwind rebuild if applicable).

Stop and **wait for user confirmation** unless the user explicitly instructed `"implement now"`.
