# Fleet 2.0 Production Deployment Runbook (DigitalOcean + Office POS Sync)

This runbook deploys **Fleet 2.0** (Phase 0 + Owner Contracts + Read-Only POS Mirror) to:
- **DigitalOcean Managed PostgreSQL 16** (two-schema `ops` / `pos_mirror` isolation)
- **DigitalOcean Spaces** (private S3-compatible bucket for contract PDFs)
- **DigitalOcean Ubuntu 24.04 Droplet** (Gunicorn + WhiteNoise + Caddy HTTPS + systemd timer)
- **Office Windows Host** (5-minute read-only SQL Server -> Postgres `sync_worker/sync_pos.py`)

---

## 1. Provision DigitalOcean Infrastructure

1. **Managed PostgreSQL 16**:
   - Create a PostgreSQL 16 cluster in the same region as your Droplet (e.g., `nyc3`).
   - Create database `fleet_2_0` in the Databases & Users tab.
   - Restrict **Trusted Sources** to:
     - Your Fleet 2.0 Ubuntu Droplet.
     - Your office static outbound IP (for the Windows POS sync worker).
2. **DigitalOcean Spaces**:
   - Create a **private** Space bucket (e.g., `fleet2-contracts-prod` in `nyc3`, File Listing disabled).
   - Generate a Spaces Access Key ID & Secret Access Key scoped to that bucket.
3. **Ubuntu 24.04 Droplet**:
   - Create a Droplet in `nyc3` and point your DNS `A` record (`ops.yourdomain.com`) to its IP.
   - Allow inbound TCP `22` (SSH), `80` (HTTP redirect), and `443` (HTTPS) in the Cloud Firewall.

---

## 2. Bootstrap Two-Schema Managed PostgreSQL

1. Make a local copy of `db/prod_bootstrap.sql` (do **not** commit real passwords!) and replace:
   - `CHANGE_ME_STRONG_SYNC_WRITER_PASSWORD`
   - `CHANGE_ME_STRONG_WEB_APP_PASSWORD`
2. Run the bootstrap script as `doadmin` against `fleet_2_0`:
   ```bash
   psql "postgresql://doadmin:<DOADMIN_PASSWORD>@<DO_PG_HOST>:<DO_PG_PORT>/fleet_2_0?sslmode=require" \
       -v ON_ERROR_STOP=1 -f prod_bootstrap_filled.sql
   ```
3. Verify the security boundary:
   - `web_app` can `SELECT` from `pos_mirror.pos_owners`, gets `permission denied` on `INSERT`/`UPDATE`, and can create tables in `ops`.
   - `sync_writer` can `INSERT`/`UPDATE` in `pos_mirror.*` and gets `permission denied` on `ops`.

---

## 3. Deploy Django App on the Ubuntu Droplet

```bash
# System packages & non-root service user
sudo apt update && sudo apt install -y python3.12 python3.12-venv git caddy
sudo useradd --system --create-home --shell /bin/bash fleet2

# Clone repo into /opt/fleet_2_0
sudo mkdir -p /opt/fleet_2_0
sudo chown fleet2:fleet2 /opt/fleet_2_0
sudo -u fleet2 git clone <YOUR_REPO_URL> /opt/fleet_2_0
cd /opt/fleet_2_0

# Virtual environment & dependencies (no pyodbc on the Droplet)
sudo -u fleet2 python3.12 -m venv .venv
sudo -u fleet2 .venv/bin/pip install --upgrade pip
sudo -u fleet2 .venv/bin/pip install -r requirements.txt
```

Create `/opt/fleet_2_0/.env` (`chmod 600`, owned by `fleet2:fleet2`) from `.env.example`:
- `DJANGO_DEBUG=False`
- `DJANGO_SECRET_KEY=<generate with: python3 -c "import secrets; print(secrets.token_urlsafe(50))">`
- `DJANGO_ALLOWED_HOSTS=ops.yourdomain.com,127.0.0.1` *(include `127.0.0.1` so local `/healthz/` checks pass!)*
- `DJANGO_CSRF_TRUSTED_ORIGINS=https://ops.yourdomain.com`
- `POSTGRES_HOST=<DO_PG_HOST>`, `POSTGRES_PORT=<DO_PG_PORT>`, `POSTGRES_DB=fleet_2_0`, `POSTGRES_SSLMODE=require`
- `DB_WEB_APP_USER=web_app`, `DB_WEB_APP_PASSWORD=<STRONG_WEB_APP_PASSWORD>`
- `USE_SPACES=true`
- `SPACES_BUCKET_NAME=<bucket>`, `SPACES_REGION_NAME=nyc3`, `SPACES_ENDPOINT_URL=https://nyc3.digitaloceanspaces.com`
- `SPACES_ACCESS_KEY_ID=<key>`, `SPACES_SECRET_ACCESS_KEY=<secret>`
- `AWS_REQUEST_CHECKSUM_CALCULATION=when_required`
- `AWS_RESPONSE_CHECKSUM_VALIDATION=when_required`
- Configure `EMAIL_*`, `CONTRACTS_OPS_EMAILS`, `CONTRACTS_MGMT_EMAILS`, and optional `JUSTCALL_*` values.

Initialize static files, database schema, role groups, and initial Admin account:
```bash
sudo -u fleet2 .venv/bin/python manage.py check --deploy
sudo -u fleet2 .venv/bin/python manage.py collectstatic --noinput
sudo -u fleet2 .venv/bin/python manage.py migrate
sudo -u fleet2 .venv/bin/python manage.py init_roles
sudo -u fleet2 .venv/bin/python manage.py createsuperuser
```
*(Never run `seed_phase0` in production — it is blocked when `DEBUG=False`. Assign your superuser and staff users to the `Admin`, `Operations`, `Customer Service`, or `Executive` groups in `/admin/`.)*

---

## 4. Configure Gunicorn, Caddy & Daily Alerts Timer

```bash
# Install systemd units
sudo cp /opt/fleet_2_0/deploy/fleet2.service /etc/systemd/system/
sudo cp /opt/fleet_2_0/deploy/fleet2-alerts.service /etc/systemd/system/
sudo cp /opt/fleet_2_0/deploy/fleet2-alerts.timer /etc/systemd/system/
sudo systemctl daemon-reload
sudo systemctl enable --now fleet2.service
sudo systemctl enable --now fleet2-alerts.timer

# Configure Caddy reverse proxy
sudo cp /opt/fleet_2_0/deploy/Caddyfile /etc/caddy/Caddyfile
# Replace {$APP_DOMAIN} in /etc/caddy/Caddyfile or set APP_DOMAIN in systemd drop-in
sudo systemctl reload caddy
```

Verify the deployment:
```bash
curl -fsS http://127.0.0.1:8000/healthz/
# Expected: {"status": "ok"}

curl -fsS https://ops.yourdomain.com/healthz/
# Expected: {"status": "ok"}

systemctl status fleet2.service
systemctl list-timers fleet2-alerts.timer
```
*(Once initial contract backfill is verified and alert recipients are confirmed, remove `--dry-run` from `/etc/systemd/system/fleet2-alerts.service` and run `sudo systemctl daemon-reload`.)*

---

## 5. Schedule 5-Minute POS Sync on Office Windows Host

The office Windows host has network access to the legacy SQL Server POS database and outbound TCP access to DigitalOcean Managed PostgreSQL.

1. **Install prerequisites** on the Windows host:
   - Python 3.12+ and **Microsoft ODBC Driver 18 for SQL Server**.
   - Clone/copy the repo (e.g., `C:\fleet_2_0_sync`) and create a dedicated sync venv:
     ```powershell
     cd C:\fleet_2_0_sync
     python -m venv .venv-sync
     .venv-sync\Scripts\pip.exe install -r sync_worker\requirements-sync.txt
     ```
2. **Configure `C:\fleet_2_0_sync\.env`** (strictly `sync_writer` + read-only SQL Server credentials):
   - `POS_SQLSERVER_DRIVER=ODBC Driver 18 for SQL Server`
   - `POS_SQLSERVER_HOST`, `POS_SQLSERVER_PORT=1433`, `POS_SQLSERVER_DB`, `POS_SQLSERVER_USER`, `POS_SQLSERVER_PASSWORD`
   - `POS_SQLSERVER_ENCRYPT=yes`, `POS_SQLSERVER_TRUST_CERT=yes`
   - `POSTGRES_HOST=<DO_PG_HOST>`, `POSTGRES_PORT=<DO_PG_PORT>`, `POSTGRES_DB=fleet_2_0`, `POSTGRES_SSLMODE=require`
   - `DB_SYNC_WRITER_USER=sync_writer`, `DB_SYNC_WRITER_PASSWORD=<STRONG_SYNC_WRITER_PASSWORD>`
3. **Verify read-only fetch before writing**:
   ```powershell
   .venv-sync\Scripts\python.exe sync_worker\sync_pos.py --dry-run
   ```
   Confirm owner/medallion/driver/preset counts look right, then run one live sync:
   ```powershell
   .venv-sync\Scripts\python.exe sync_worker\sync_pos.py --once
   ```
   Confirm the topbar badge on `https://ops.yourdomain.com/ops/` turns green (`POS Synced: 0m ago`).
4. **Schedule every 5 minutes** (choose one option):
   - **Option A — Windows Task Scheduler** (recommended standalone):
     - Create a task running whether user is logged on or not, triggered daily and repeating every **5 minutes** indefinitely.
     - Action: Start program `C:\fleet_2_0_sync\.venv-sync\Scripts\python.exe`, Arguments: `sync_worker\sync_pos.py --once`, Start in: `C:\fleet_2_0_sync`.
     - Settings: "Do not start a new instance" if already running; stop task if it runs longer than 4 minutes.
   - **Option B — Existing Office Scheduler (`jobs.json` / APScheduler)**:
     - Register a 5-minute interval job (`minutes=5`, `max_instances=1`, `coalesce=True`) invoking `C:\fleet_2_0_sync\.venv-sync\Scripts\python.exe sync_worker\sync_pos.py --once` with working directory `C:\fleet_2_0_sync`.
     - Check exit code (`0` = success, non-zero = failure recorded in `pos_mirror.pos_sync_heartbeat` without overwriting `last_success_at`).
