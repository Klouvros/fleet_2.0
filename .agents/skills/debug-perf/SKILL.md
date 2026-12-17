---
name: debug-perf
description: >-
  Diagnoses slow or sluggish pages, high SQL query counts, bloated HTML
  responses, cache misses, or site-wide Droplet latency in Fleet 2.0. Use when
  any page, action, or the overall app feels slow or sluggish.
---

# Debug Performance in Fleet 2.0

Follow this 5-step workflow whenever a page, action, or the whole app feels slow or sluggish.

## Step 1: Identify Scope
Ask or determine immediately whether the slowness is:
- **Isolated** to one specific URL, tab, filter, or POST action -> go to **Step 2**.
- **Site-wide** across unrelated modules -> go to **Step 4**.

## Step 2: Profile the Single URL / View BEFORE Editing
Inspect the view (`views.py`), service builders (`services.py` / `weekly_services.py`), and templates (`templates/`). Then run a read-only local Django profiling script or test using `django.test.utils.CaptureQueriesContext(connection)` and `time.perf_counter()` BEFORE modifying any code:
- Measure **cold-cache** and **warm-cache** requests (`Client().get(url)` / `post(...)`).
- Record:
  1. Total SQL query count
  2. Duplicate SQL statements (grouped by normalized SQL)
  3. Response HTML payload size (`len(response.content) / 1024` KB)
  4. Server render time (`ms`)

## Step 3: Check the 5 Fleet 2.0 Performance Invariants
1. **N+1 Queries (`<= 10` queries target):** Fix loops executing per-row ORM queries using `select_related`, `prefetch_related`, or preloaded dict maps.
2. **`FileBasedCache` & Versioned Namespaces:** Confirm heavy builders use `apps/core/cache_utils.py` (`CACHE_NS_*`, `get_versioned_cache_key`, `bump_cache_version`) and verify cache hits on repeat renders.
3. **Pagination (`50/page`):** Ensure large tables use `apps/core/pagination.py` instead of rendering unbounded DOM rows (>500 KB HTML stalls browser layout).
4. **DB Indexes:** Confirm filtered/sorted columns have indexes via `ops` migrations (NEVER run Django DDL against `pos_mirror`).
5. **Zero Sync External APIs in `GET`:** Ensure `GET` renders never call Curb SOAP, Gmail REST, JustCall SMS, or NYC Open Data synchronously (move to background commands/timers or explicit `POST` sync actions).

## Step 4: Site-Wide Slowness Triage (Read-Only Droplet Block)
Ask the user to run this exact read-only block on the DigitalOcean Droplet and paste the output back; diagnose **strictly** from the returned numbers without guessing:

```bash
free -h
uptime
ps aux --sort=-%mem | head -n 15
systemctl list-units 'fleet2*'
sudo -u fleet2 -H bash -lc 'cd /opt/fleet_2_0 && .venv/bin/python manage.py shell -c "
from django.db import connection
with connection.cursor() as cur:
    cur.execute(\"\"\"
        SELECT pid, usename, state, wait_event_type, wait_event,
               now() - query_start AS duration, LEFT(query, 160) AS query
        FROM pg_stat_activity
        WHERE datname = current_database() AND state <> '\''idle'\''
        ORDER BY duration DESC LIMIT 20;
    \"\"\")
    for row in cur.fetchall():
        print(row)
"'
```

*(Note: Because `web_app` is a non-superuser role, `pg_stat_activity` may only show `web_app`'s own sessions. If another process such as `sync_writer` or a lock blocker is hidden, check **DigitalOcean Managed Database -> Insights** or query `pg_stat_activity` as `doadmin`.)*

## Step 5: Report Before/After Numbers & Verify
1. Present a measured comparison table (`SQL Queries | Duplicate Queries | Render Time (ms) | HTML Size (KB)`) before vs. after the fix.
2. Add or update a regression guard in `tests/test_performance.py` when fixing a recurring query/HTML-size bottleneck.
3. Run:
   ```powershell
   .\.venv\Scripts\python.exe scripts\build_tailwind.py   # if templates/classes changed
   .\.venv\Scripts\pytest.exe -v -p no:cacheprovider
   ```
