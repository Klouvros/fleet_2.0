---
name: ship-release
description: >-
  Runs pre-flight checks, builds static Tailwind CSS, validates Django
  migrations, runs the pytest suite, commits/pushes cleanly, and prints exact
  Office Windows Server and DigitalOcean Droplet deploy steps. Use when preparing
  to ship, test, or deploy Fleet 2.0 changes.
---

# Ship a Fleet 2.0 Release

Execute these steps in exact order when verifying, committing, or preparing a deployment.

## 1. Local Pre-Flight Verification (Windows 11)
Run all checks using the repo `.venv`:

1. **Rebuild Static Tailwind CSS** (mandatory if any HTML template or Python view/badge string changed):
   ```powershell
   .\.venv\Scripts\python.exe scripts\build_tailwind.py
   ```
   Verify `static/css/tailwind.min.css` is up to date and staged if modified.

2. **Django System & Migration Checks:**
   ```powershell
   .\.venv\Scripts\python.exe manage.py check
   .\.venv\Scripts\python.exe manage.py makemigrations --check --dry-run
   ```
   Confirm zero pending unmigrated model changes and zero `pos_mirror` DDL in migrations.

3. **Doc-Sync Gate (`ARCHITECTURE.md` & `GEMINI.md`):**
   - Check `git diff --name-only` for changes to modules (`apps/core/modules.py`), models (`apps/*/models.py`, `apps/pos_mirror/models.py`), routes (`urls.py`), or `deploy/` systemd services.
   - If any changed, automatically update `ARCHITECTURE.md` to stay in sync and stage it for commit.
   - Never edit `GEMINI.md` silently mid-task; only propose a 1–2 line diff to the user when a new permanent invariant or constraint is introduced, keeping `GEMINI.md <= 6 KB` (`6,144` bytes — prune obsolete notes before adding new ones).

4. **Security / Secrets Hygiene Scan:**
   Run `git status -s` and `git diff --cached` (or `git diff`) to confirm `.env`, Service Account JSON keys, passwords, and `.tools/` binaries are NOT tracked or committed.

5. **Run Pytest Suite:**
   ```powershell
   .\.venv\Scripts\pytest.exe -v -p no:cacheprovider
   ```
   (Do not skip or relax failing assertions; report exact pass/fail counts.)

## 2. Production Deployment Runbook (Output to User)
After local checks pass, present exact copy-paste deploy commands, respecting **strict infrastructure ordering**:

### Step A — Office Windows Server FIRST (ONLY if `sync_worker/sync_pos.py` changed)
```powershell
cd C:\automations\fleet_2.0
git pull origin main
.\.venv\Scripts\python.exe sync_worker\sync_pos.py --once
```
*(Optional backfill flags if new historical windows were added: `--receipt-days`, `--fares-days`, `--accident-days`.)*

### Step B — DigitalOcean Ubuntu Droplet (`/opt/fleet_2_0`, user `fleet2`)
```bash
sudo -u fleet2 -H bash -lc '
  cd /opt/fleet_2_0 &&
  git pull origin main &&
  .venv/bin/pip install -r requirements.txt &&
  .venv/bin/python manage.py migrate &&
  .venv/bin/python manage.py collectstatic --noinput &&
  .venv/bin/python manage.py check
'
sudo systemctl restart fleet2.service
sudo systemctl restart fleet2-alerts.timer fleet2-mirror-downstream.timer fleet2-sms-worker.timer fleet2-email-worker.timer
sudo -u fleet2 /opt/fleet_2_0/.venv/bin/python /opt/fleet_2_0/manage.py sync_mirror_downstream --flush-caches
```
*(Note: Check active unit names on the Droplet with `systemctl list-timers 'fleet2*'` if any timer was added/renamed.)*
