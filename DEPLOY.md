# Hosting CampusMail AI on PythonAnywhere (free, no domain)

Hosts the platform as a public website: `https://<your-username>.pythonanywhere.com`.
Google login gates it; the shared workspace is for the team, and everyone else who
signs in gets their own personal, separate workspace (clean slate).

**Access model**
- `f20230611@goa.bits-pilani.ac.in` is the pinned admin (hardcoded in `db.py` as
  `PINNED_ADMIN`). The first login on a fresh deployment does NOT become admin.
- Admins invite/approve members (Team admin). Approved members share the team workspace.
- Anyone else (pending or declined request) automatically gets a personal workspace:
  own database file, own uploads/attachments/images, neutral branding. They can still
  use the full platform; their data never mixes with the team's.

## One-time setup

1. Create a **free** account at https://www.pythonanywhere.com - note your subdomain
   (`<you>.pythonanywhere.com`).
2. In the **Bash console**:
   ```
   git clone https://github.com/suparna-deshmukh/campusmail-ai.git
   cd campusmail-ai
   pip install --user -r requirements.txt
   ```
3. **Web** tab -> *Add a new web app* -> **Manual configuration** -> Python 3.12 (or
   newest available).
4. Set the **WSGI configuration file** path to:
   `/home/<you>/campusmail-ai/wsgi.py` (its contents are already correct).
5. *Reload* the web app. The site is now live at your subdomain.
6. **Google Cloud Console** -> your OAuth client -> *Authorized redirect URIs*: add
   ```
   https://<you>.pythonanywhere.com/api/google/callback
   ```
   (the app builds the redirect URI from its own host, so no code change is needed
   when moving hosts).
7. Open your subdomain, sign in with the admin account, then in **Settings** paste the
   Google sign-in client ID/secret and the Gmail client JSON, and set the team name.
8. **Team admin** -> invite teammates by email (or approve their access requests).

## Notes

- The built-in scheduler runs as a background thread of the web app - scheduled emails
  and follow-up reminders fire on the minute; the laptop no longer matters.
- Non-team sign-ins land in `data/workspaces/<hash>.db` + a matching folder for their
  files. The team's data lives in `data/campusmail_ai.db` as before.
- Free tier storage is **512 MB total** (including installed packages). The database
  itself stays small for years (a rendered email is a few KB). Uploaded sheets/templates
  are deleted right after processing; what grows is batch attachments + images, and
  **that is exactly what can move to Supabase**: Settings -> *File storage* -> switch the
  backend to Supabase Storage (~1 GB free bucket), then *Move existing files*. With the
  switch on, PA disk usage stays flat (packages + code + small DBs) and file traffic is
  effectively uncapped up to the 1 GB bucket. New uploads go straight to the bucket.
- To back up: zip `data/` from the Bash console and download it.
- To tear everything down: delete the web app + the folder; nothing leaves PythonAnywhere.

## Laptop <-> cloud sync (the relay)

The laptop and the PA site exchange changes through the Supabase relay
(`cloud_relay_url`). Each side identifies itself with a **relay instance
id** stored in the database as `sync_instance_id`.

**The two instances must never share an instance id.** The relay only shows
each side the *other* side's changes, so two hosts with the same id silently
stop seeing each other (mails/replies sent on one side never appear on the
other). The id is generated randomly the first time sync runs - so **never
copy `data/` between instances** (a backup/restore carries the id along).

Symptoms if the ids collide or sync stalls (visible in Settings -> sync
status, or `curl https://<you>.pythonanywhere.com/api/sync/status`):

- *"instance 24h row budget exhausted"* (429) - one id pushed >5,000 rows in
  24 h (two hosts sharing one id double the count). It clears on its own when
  the 24 h window rolls, or immediately with a fresh id (below).
- `fail_count` climbing - the client backs off (up to 30 min) after failed
  ticks; it resets once a tick succeeds.
- Pending rows not moving - the other side never applies them; check both
  sides report the **same** `relay` block and different `instance` values.

### Resyncing one side (full-state re-bootstrap)

Admin only. Resets the instance id, clears the failure backoff, wipes the
push watermarks (so the next tick pushes the whole current state), and forces
a tick immediately:

```
curl -X POST -H "Cookie: <session>" https://<you>.pythonanywhere.com/api/admin/sync/reset-identity
```

or, from a signed-in browser console: `fetch('/api/admin/sync/reset-identity',
{method:'POST'}).then(r=>r.json())`. Then run the same on the other side
(localhost:5001). Within a minute or two both sides converge; verify with
`/api/sync/status` on each (pending_rows -> 0, both instance ids distinct,
no `last_error`).

Quick manual trigger of one tick (no reset): `POST /api/admin/sync/force`.

### Production note

`CAMPUSMAIL_AI_DEV_LOGIN` auto-logs every visitor in as an **admin** without
Google sign-in. It is for throwaway local instances only - **never set it on
the deployed PA web app** (Web tab -> environment variables).

## Protection against worker starvation (added 2026-12-06)

Incident 2026-12-04: a Gmail `403 rateLimitExceeded` storm made the in-process
scheduler retry in tight loops and burn the PA free-tier daily CPU quota
(100 s/day, shared by web + scheduler). PA then throttled the entire process
to ~0 CPU and the public site 502'd for **16.5 h** until the quota reset.

The code now makes that class of incident structurally impossible:

1. **Gmail circuit breaker** (`gmail_client.GmailBreaker`) - any 403/429
   (`rateLimitExceeded`/`quotaExceeded`) from Gmail stands **all** Gmail
   polling (replies/reads/bounces) down for 30 min (`CAMPUSMAIL_GMAIL_COOLDOWN_S`).
   No tight retry loops; the next tick re-checks the same mails, nothing is lost.
2. **No silent library retries** - `get_service(..., num_retries=0)`; the
   `googleapiclient` retry amplifier is off. `send_with_retry` keeps its own
   explicit, bounded (4-attempt) retry, also breaker-aware.
3. **Hard socket timeouts** - every Gmail API call runs on `httplib2.Http(timeout=30)`
   and token refreshes on a 20 s `requests` adapter. A stuck TCP connect can
   no longer hold a thread (or the GIL) for hours.
4. **Daily CPU budget** (`CAMPUSMAIL_CPU_BUDGET_S`, default 90 s of the 100 s
   quota) - on PA, once the worker process has used its share of the day's
   CPU, Gmail polling pauses until the next UTC day (exactly when the quota
   resets). Sends are never gated - they stay business-critical. The
   baseline is reset automatically on every worker respawn.
5. **Tick watchdog** (`CAMPUSMAIL_TICK_DEADLINE_S`, default 120 s) - a
   background thread force-exits the process if a scheduler tick outlives its
   deadline (hung API call, deadlocked DB write, ...). On PA the uWSGI master
   respawns the worker in seconds, so the site self-heals instead of
   502-ing for hours.

Monitor it:
- `curl https://aicampusmail.pythonanywhere.com/healthz` now includes
  `gmail_polling`, `gmail_breaker` and `cpu` (budget) without auth.
- Settings -> (admin) `GET /api/scheduler/status` for the full guard state.
- Activity log entries: `tick_hang_detected`, `worker_respawned`,
  `cpu_budget_paused`.

## Keep-alive (no more cold starts)


The PA free-tier worker is recycled when idle, so the first visit after quiet
periods waits out a worker start (can be minutes). A Supabase cron job pings
the app every 5 min so the worker is always warm:

1. Supabase (relay project) -> SQL editor -> run
   `supabase/migrations/0007_keepalive.sql` once (it's idempotent).
2. It adds a `pa-keepalive` cron job that pings
   `https://aicampusmail.pythonanywhere.com/healthz` (no auth, no DB).

Cost: ~288 tiny HTTP calls/day, no edge-function invocations, no egress
impact. Inspect recent pings:

```sql
SELECT start_time, status, return_message, duration
FROM cron.job_run_details
WHERE jobid = (SELECT jobid FROM cron.job WHERE jobname='pa-keepalive')
ORDER BY start_time DESC LIMIT 10;
```

Verify warmness any time: `curl https://aicampusmail.pythonanywhere.com/healthz`
- `uptime_s` growing between two calls a few minutes apart = worker stayed up.
- To stop: `SELECT cron.unschedule('pa-keepalive');`

## Self-service maintenance (added 2026-12-06)

`pa_selfservice.py` runs **daily from the web worker itself** (PA free
tier has no scheduled or always-on tasks - both 403; no LLM, ~2 s CPU,
in its own thread so it can't trip the tick watchdog) and keeps the site
alive on its own. Each run:

1. **Self-heal** - if the webapp is *disabled* in PA, re-enable + reload it.
   If it is *enabled but not answering* `/healthz` (the 2026-12-06 failure
   mode: uWSGI master dead while PA still reports `enabled: true`, every
   request 500s/502s and PA's own "Reload" button can fail to restart the
   stack), it triggers an **API reload**, which reliably brings the stack
   back. Result shows as `self_heal: ok | reenabled | reloaded_alive | ...`.
2. **Integrity** - `git pull --ff-only origin redesign` then confirms the
   deployed tree is clean and matches GitHub. If the pull landed new code
   it reloads the webapp (deploys it). Hand-edited-on-PA files are flagged
   in the activity log (`integrity_dirty_tree` / `integrity_head_mismatch`)
   but never force-reset.
3. **Best-before** - if the "Run until 1 month from today" expiry is within
   25 days, it logs into PA headlessly and re-clicks it (the API cannot do
   this). Requires `PA_EMAIL`/`PA_PASSWORD` in the team DB settings (or
   env); without them it logs `extend_skipped` and everything else still
   works.

Setup (one time):
1. Set the PA API token in the team DB: in the admin **Settings** (or
   `db.set_setting`) store `pa_api_token` (Account -> API Token tab),
   optionally `pa_username`, `pa_email`, `pa_password` (the latter two
   only for the best-before step). The token is also picked up from
   `PA_API_TOKEN` / `$API_TOKEN` env if present.
2. Watch the activity log (`pa-selfservice` actor) for
   `selfservice_*`, `integrity_*`, `deploy_reload`, `extend_*` entries,
   and the `pa_selfservice` DB setting for the last run's report
   (day / running / results). The worker logs `selfservice_error` on
   any failure.

Incident reference: 2026-12-06 - the worker's SQLite open-guard saturated
(8 threads stalled on PA NFS) and **every** request 500'd instantly until a
reload; PA's UI reload button did not restart the dead uWSGI master. Fixed
in code (`db.py` now prunes stale openers and the worker opts itself out
after 5 consecutive failed DB opens so uWSGI respawns it; DB errors return
503 + Retry-After instead of 500) and covered by this self-heal loop.
