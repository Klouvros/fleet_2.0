# Fleet 2.0 Workspace Rules (`GEMINI.md`)

For full database schema, module registry, RBAC matrix, and command reference, read `@ARCHITECTURE.md` before planning or modifying code.

## Response Style
- Always start plans, audits, and completion summaries with a concise **`TL;DR Summary`** in bullet points.
- Be direct, factual, and analytical. Flag concrete downside risks, migration impacts, and execution mechanics immediately. No fluff or appeasement.

## Planning Gate (CRITICAL)
- For any request touching **> 2 files**, changing **database schemas**, modifying **RBAC / Finance logic**, or adding a **new workflow**, inspect the relevant files first and present a short plan + edge cases + missing requirements.
- **WAIT for user confirmation** before editing files unless the user explicitly says `"implement now"`.

## Doc-Sync Rule (Gated)
- Never edit `GEMINI.md` silently mid-task.
- During `/ship-release`, automatically update `ARCHITECTURE.md` if modules, models, routes, or systemd services changed.
- Only propose a 1–2 line diff to `GEMINI.md` when a new permanent invariant/constraint is introduced, and enforce a strict `<= 6 KB` (`6,144` bytes) ceiling on `GEMINI.md` (pruning obsolete notes before adding new ones).

## Production Stack & Infrastructure Map
- **Local Dev (Windows 11):** `C:\Users\klouv\fleet_2_0` | Python: `.\.venv\Scripts\python.exe` | Tests: `.\.venv\Scripts\pytest.exe -v -p no:cacheprovider`
- **Production Web/DB Host:** DigitalOcean Ubuntu Droplet (`2 vCPU / 2 GB RAM`), `/opt/fleet_2_0`, Linux user `fleet2`.
  - App server: Gunicorn (`--workers 3 --timeout 60`, `config.wsgi:application`), reverse-proxied by **Caddy** (`encode gzip zstd`, `25MB` max upload).
  - Shared cache: `FileBasedCache` in `/tmp/fleet2_django_cache` with O(1) versioned namespace invalidation (`apps/core/cache_utils.py`).
- **POS Sync Worker (Office Windows Server):** `C:\automations\fleet_2.0\sync_worker\sync_pos.py` mirrors Bekman's MS SQL (`WEBTAXI_QM`) into Postgres `pos_mirror` schema.
  - **NEVER** write to Bekman's MS SQL.
  - **Deploy ordering rule:** Whenever `sync_pos.py` adds columns/tables to `pos_mirror`, the Office Windows Server MUST pull and run `sync_pos.py --once` **BEFORE** the Droplet pulls/restarts Django.
- **Droplet Systemd Units:** `fleet2.service` (Gunicorn), `fleet2-alerts.timer` (tracked in `deploy/`), plus production worker timers `fleet2-mirror-downstream.timer`, `fleet2-sms-worker.timer`, and `fleet2-email-worker.timer`.

## Non-Negotiable Code Invariants
1. **Two-Schema Postgres Isolation:**
   - `ops` schema: Owned by Django ORM + migrations.
   - `pos_mirror` schema: Owned exclusively by `sync_pos.py` (`sync_writer`). Every model in `apps/pos_mirror/models.py` MUST keep `managed = False`. Never run Django DDL against `pos_mirror`.
2. **RBAC & Finance Gate Enforcement:**
   - `category == "finance"` modules (`tif`, `csuite`, `insurance_finance`) are restricted strictly to `is_superuser=True` or `has_finance_access=True`.
   - Enforce `@require_module_access("<module_key>")` on every view; `READ_ONLY` must block all `POST` mutations with HTTP `403` and hide write controls in templates.
   - Protect destructive workbook imports/resets with `@superuser_required` / explicit `is_superuser` checks.
3. **Eastern Time Everywhere (`America/New_York`):**
   - Keep `USE_TZ = True` (UTC storage in Postgres), and format all UI, CSV, email, and SMS timestamps via `apps/core/time_utils.py` (`to_eastern`, `format_est_datetime`, `eastern_today`).
   - Naive local Bekman's timestamps (`tlc_inspection`, `accident_datetime`) must attach `ZoneInfo("America/New_York")` in `sync_pos.py` before Postgres upsert.
4. **Curb & TIF Business Constants:**
   - Always exclude `CURB_IGNORED_DRIVER_IDS = frozenset({"111333"})` whenever parsing or reconciling Curb driver lists.
   - Filter Curb `GET_TRIPS_LOG11` TIF trip counts strictly to `IMPTAX > 0`.
   - C-Suite `CsuiteSettings` overrides TIF growth/retirement parameters; never import or call `compute_csuite_snapshot()` inside `compute_tif_forecast()`.
5. **Email Transport & Split Senders (HTTPS 443):**
   - DigitalOcean blocks outbound SMTP port `587`. Send via Google Workspace Gmail REST API (`HTTPS 443`) using Domain-Wide Delegation in `apps/notifications/services.py` (`send_mime_message_via_gmail_api`).
   - Keep sender identities independent: `SmtpSettings` (`kosta@qmltaxi.com`) for system notifications vs `DriverEmailSettings` (`drive@qmltaxi.com`) for Driver Email (supports MIME `Content-ID` `multipart/related` inline images).
6. **UI Assets & Table Performance:**
   - **Zero runtime Tailwind CDN.** Whenever Tailwind classes are added/changed in `templates/**/*.html` or `apps/**/*.py`, run `.\.venv\Scripts\python.exe scripts\build_tailwind.py` and commit `static/css/tailwind.min.css`.
   - Paginate large tables (`apps/core/pagination.py`, 50/page) and sort uniformly (`apps/core/sorting.py::apply_table_sort`, `{% sort_th %}`).
   - Cache heavy service builders in versioned namespaces (`CACHE_NS_*`) and bump versions after writes/syncs.
7. **Secrets & Migrations Hygiene:**
   - Never commit or print `.env`, Service Account JSON keys, Curb passwords, or API tokens.
   - Use `apps/notifications/crypto.py` (`encrypt_secret`/`decrypt_secret`) for DB-stored secrets.
   - Always verify `makemigrations --check --dry-run` before finishing schema work.
