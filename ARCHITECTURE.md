# Fleet 2.0 Architecture Specification (Source of Truth)

## 1. Core Stack
- Backend: Python 3.12+, Django 5.2 LTS
- Frontend: Server-rendered Django Templates + HTMX + Tailwind CSS (no separate SPA/React repo)
- Database: PostgreSQL 16 (two-schema separation)
- Testing: pytest + pytest-django
- File Storage: Local media folder in dev; S3-compatible DigitalOcean Spaces via django-storages in prod

## 2. Database Schema & Security Boundary (Non-Negotiable)
PostgreSQL MUST enforce two schemas and two database roles:
1. `pos_mirror` schema:
   - Owned/written ONLY by the `sync_writer` PostgreSQL role (used by the 5-minute POS sync worker).
   - Django's `web_app` role has strictly `USAGE` on schema and `SELECT` on all tables (including default privileges for future tables).
   - All Django models mapping to `pos_mirror` MUST set `managed = False`.
   - Django views/forms MUST NEVER attempt to write to `pos_mirror`.
2. `ops` schema:
   - Owned/written by the `web_app` PostgreSQL role.
   - `web_app` default search_path is `ops, pos_mirror`.
   - All `pos_mirror` table names start with `pos_` (`pos_medallions`, `pos_drivers`, `pos_sync_heartbeat`).
   - All Django-managed tables live in `ops`.

## 3. Authentication & Future Portal Isolation
- Custom User model (`apps.core.models.User`, extending `AbstractUser`) MUST be configured in `AUTH_USER_MODEL` before the first migration.
- Required User fields:
  - `user_type`: TextChoices (`STAFF`, `DRIVER`, `OWNER`), default `STAFF`, indexed.
  - `pos_driver_id`: CharField(max_length=50, null=True, blank=True, db_index=True).
  - `pos_owner_id`: CharField(max_length=50, null=True, blank=True, db_index=True).
- URL isolation:
  - All internal back-office views live under `/ops/` and enforce `user.is_authenticated and user.user_type == "STAFF"`.
  - Self-registration is disabled.
  - External `/portal/` routes are reserved for future phases and must remain unused in Phase 0.

## 4. Staff Role Groups (Seeded Idempotently)
- `Admin`: Full access, user/role management, override controls.
- `Operations`: Contracts, onboarding, JustCall comms, CRM.
- `Customer Service`: Check-in, CRM notes, single-driver comms, read-only contracts/balances.
- `Executive`: Read-only across all modules and insights dashboards.

## 5. Audit & Freshness Standards
- `apps.core.models.AuditLog` records every create/update/delete across ops modules (`actor`, `timestamp`, `module`, `record_id`, `action`, `diff_json`).
- Global base template displays a live navbar badge reading `pos_mirror.pos_sync_heartbeat`:
  - Green if last successful sync is within 15 minutes.
  - Red warning banner if older than 15 minutes or missing.

## 6. Modular Layout
- `config/` — settings, root urls, wsgi/asgi
- `apps/core/` — Custom User, role middleware/decorators, AuditLog, auth views, dashboard home
- `apps/pos_mirror/` — read-only unmanaged models (`managed = False`)
- `apps/contracts/` — Phase 1 (do not build in Phase 0)
- `sync_worker/` — standalone Python script (mock local seeder in Phase 0; live POS connector later)