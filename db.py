"""SQLite storage for CampusMail AI. Stdlib only - no ORM, works on Python 3.9+."""
import contextlib
import csv
import json
import os
import sqlite3
import threading
import time
from contextvars import ContextVar
from datetime import datetime, timezone
from pathlib import Path

BASE = Path(__file__).resolve().parent
DATA_DIR = BASE / "data"
DB_PATH = DATA_DIR / "campusmail_ai.db"
PINNED_ADMIN = "f20230611@goa.bits-pilani.ac.in"

_TENANT_DB = ContextVar("campusmail_tenant_db", default=DB_PATH)


def tenant_db():
    return _TENANT_DB.get()


def set_tenant_db(path):
    """Point all db calls at `path` for the current request/thread context."""
    return _TENANT_DB.set(Path(path))


def reset_tenant_db():
    """Back to the team database."""
    _TENANT_DB.set(DB_PATH)


@contextlib.contextmanager
def tenant(path):
    tok = _TENANT_DB.set(Path(path))
    try:
        yield
    finally:
        _TENANT_DB.reset(tok)


@contextlib.contextmanager
def team_context():
    tok = _TENANT_DB.set(DB_PATH)
    try:
        yield
    finally:
        _TENANT_DB.reset(tok)

SCHEMA = """
CREATE TABLE IF NOT EXISTS settings(key TEXT PRIMARY KEY, value TEXT);
CREATE TABLE IF NOT EXISTS contacts(
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  serial TEXT, company TEXT, hr_name TEXT, hr_email TEXT,
  status TEXT DEFAULT 'new',
  error TEXT DEFAULT '',
  extra TEXT DEFAULT '{}',
  notes TEXT DEFAULT '',
  created_at TEXT,
  updated_at TEXT
);
CREATE TABLE IF NOT EXISTS email_templates(
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  name TEXT, type TEXT, subject TEXT, body_html TEXT, fields TEXT,
  is_active INTEGER DEFAULT 0,
  created_at TEXT,
  updated_at TEXT
);
CREATE TABLE IF NOT EXISTS batches(
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  name TEXT, template_id INTEGER, mapping TEXT, account_id INTEGER DEFAULT 0,
  attachments TEXT DEFAULT '',
  reminder_days INTEGER DEFAULT 0,
  reminder_template_id INTEGER DEFAULT 0,
  reminder_max INTEGER DEFAULT 1,
  append_signature INTEGER DEFAULT 0,
  cc TEXT DEFAULT '',
  created_at TEXT,
  created_by TEXT DEFAULT '',
  updated_at TEXT
);
CREATE TABLE IF NOT EXISTS emails(
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  batch_id INTEGER, contact_id INTEGER, serial TEXT,
  to_addr TEXT, subject TEXT, body_html TEXT,
  status TEXT DEFAULT 'pending',
  scheduled_at TEXT, sent_at TEXT, error TEXT DEFAULT '',
  account_id INTEGER DEFAULT 0,
  message_id TEXT DEFAULT '',
  replied_at TEXT,
  bounced_at TEXT,
  bounce_reason TEXT DEFAULT '',
  reminder_count INTEGER DEFAULT 0,
  is_reminder INTEGER DEFAULT 0,
  created_at TEXT,
  updated_at TEXT
);
CREATE TABLE IF NOT EXISTS processed_dsn(
  account_id INTEGER NOT NULL,
  message_id TEXT NOT NULL,
  processed_at TEXT,
  PRIMARY KEY (account_id, message_id)
);
CREATE TABLE IF NOT EXISTS tick_state(
  key TEXT PRIMARY KEY,
  value TEXT
);
CREATE TABLE IF NOT EXISTS user_settings(
  user_id INTEGER, key TEXT, value TEXT,
  PRIMARY KEY (user_id, key)
);
CREATE TABLE IF NOT EXISTS activity(
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  ts TEXT, actor TEXT, action TEXT, detail TEXT
);
CREATE TABLE IF NOT EXISTS users(
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  email TEXT UNIQUE, display_name TEXT,
  role TEXT DEFAULT 'user',          -- admin | user
  status TEXT DEFAULT 'pending',     -- active | pending | denied
  request_note TEXT DEFAULT '',
  created_at TEXT
);
CREATE TABLE IF NOT EXISTS gmail_accounts(
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  label TEXT, email TEXT, owner_id INTEGER,
  visibility TEXT DEFAULT 'private',
  token_json TEXT,
  created_at TEXT
);
CREATE TABLE IF NOT EXISTS campaigns(
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  name TEXT, description TEXT DEFAULT '',
  created_by TEXT, created_at TEXT,
  updated_at TEXT
);
CREATE TABLE IF NOT EXISTS sheets(
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  name TEXT, campaign_id INTEGER DEFAULT 0, filename TEXT DEFAULT '',
  headers TEXT DEFAULT '[]', rows TEXT DEFAULT '[]', n_rows INTEGER DEFAULT 0,
  created_by TEXT, created_at TEXT,
  updated_at TEXT
);
CREATE INDEX IF NOT EXISTS idx_emails_status ON emails(status);
CREATE INDEX IF NOT EXISTS idx_contacts_status ON contacts(status);
CREATE TABLE IF NOT EXISTS sync_deletes(
  table_name TEXT NOT NULL,
  row_id INTEGER NOT NULL,
  deleted_at TEXT NOT NULL,
  PRIMARY KEY (table_name, row_id)
);
CREATE TABLE IF NOT EXISTS sync_pushed(
  table_name TEXT NOT NULL,
  row_id INTEGER NOT NULL,
  kind TEXT NOT NULL DEFAULT 'row',
  version_ms INTEGER NOT NULL DEFAULT 0,
  PRIMARY KEY (table_name, row_id, kind)
);
"""

DEFAULT_SETTINGS = {
    "safe_mode": "1",
    "max_sends_per_day": "100",
    "default_stagger_min": "0",
    "catchup_policy": "send_now",
    "ai_base_url": "https://api.openai.com/v1",
    "ai_api_key": "",
    "ai_model": "gpt-4o-mini",
    "ai_enabled": "0",
    "google_client_id": "",
    "google_client_secret": "",
    "admin_email": "",
    "cloud_relay_url": "",
    "cloud_relay_secret": "",
    "storage_backend": "local",
    "supabase_url": "",
    "supabase_service_key": "",
    "supabase_bucket": "campusmail-files",
    "brand_team_name": "",
    "brand_tagline": "Local tool - your data stays on this machine.",
    "send_undo_seconds": "20",
    "bulk_confirm_threshold": "50",
    "ai_thinking_budget": "",
}

COLUMN_ALIASES = {
    "serial no.": "serial", "serial no": "serial", "serial": "serial", "sn": "serial",
    "company": "company", "company name": "company", "organization": "company",
    "organisation": "company", "organization name": "company", "organisation name": "company",
    "hr name": "hr_name", "hr": "hr_name", "recruiter name": "hr_name",
    "recruiter": "hr_name", "name": "hr_name", "person name": "hr_name",
    "hr email": "hr_email", "email": "hr_email", "emails": "hr_email",
    "email address": "hr_email", "hr email id": "hr_email", "mail": "hr_email",
}


def now_iso():
    return datetime.now().astimezone().strftime("%Y-%m-%d %H:%M:%S")


def app_secret():
    v = get_setting("app_secret")
    if not v:
        v = os.urandom(24).hex()
        set_setting("app_secret", v)
    return v


# ---------- users ----------

def upsert_google_user(email, display_name, note=""):
    """First contact from a Google login. First user or the pinned admin email becomes admin."""
    c = conn()
    existing = c.execute("SELECT * FROM users WHERE email=?", (email,)).fetchone()
    if existing:
        c.close()
        return dict(existing)
    first = c.execute("SELECT COUNT(*) n FROM users").fetchone()["n"] == 0
    is_admin = first or email.strip().lower() == PINNED_ADMIN
    role = "admin" if is_admin else "user"
    status = "active" if is_admin else "pending"
    c.execute("INSERT INTO users(email, display_name, role, status, request_note, created_at) "
              "VALUES(?,?,?,?,?,?)",
              (email, display_name or email, role, status, note if not first else "first account", now_iso()))
    c.commit()
    uid = c.execute("SELECT last_insert_rowid() id").fetchone()["id"]
    c.close()
    log_activity("user_first" if first else "user_request",
                 f"{email} ({display_name}) - " + ("first login, made admin" if first
                                                  else ("pinned admin" if is_admin else "request created")),
                 "system")
    return get_user_by_email(email)


def get_user_by_email(email):
    c = conn()
    r = c.execute("SELECT * FROM users WHERE email=?", (email,)).fetchone()
    c.close()
    return dict(r) if r else None


def get_user(uid):
    c = conn()
    r = c.execute("SELECT * FROM users WHERE id=?", (uid,)).fetchone()
    c.close()
    return dict(r) if r else None


def set_user_status(uid, status):
    c = conn()
    c.execute("UPDATE users SET status=? WHERE id=?", (status, uid))
    c.commit()
    c.close()


def set_user_role(uid, role):
    c = conn()
    c.execute("UPDATE users SET role=? WHERE id=?", (role, uid))
    c.commit()
    c.close()


def remove_user(uid):
    c = conn()
    c.execute("DELETE FROM users WHERE id=?", (uid,))
    c.commit()
    c.close()
    try:
        import sync_relay
        sync_relay.record_delete("users", uid)
    except Exception:
        pass


def invite_member(email, display_name=""):
    """Pre-approve a member: they get access immediately on first Google login."""
    c = conn()
    r = c.execute("SELECT * FROM users WHERE email=?", (email,)).fetchone()
    if r:
        c.execute("UPDATE users SET status='active' WHERE id=?", (r["id"],))
        c.commit()
        c.close()
        return dict(r), "updated"
    c.execute("INSERT INTO users(email, display_name, role, status, request_note, created_at) "
              "VALUES(?,?, 'user', 'active', 'invited by admin', ?)",
              (email, display_name or email, now_iso()))
    c.commit()
    c.close()
    log_activity("user_invite", f"Invited {email}")
    return get_user_by_email(email), "created"


def user_count():
    c = conn()
    n = c.execute("SELECT COUNT(*) n FROM users").fetchone()["n"]
    c.close()
    return n


def list_users():
    c = conn()
    rows = [dict(r) for r in c.execute("SELECT * FROM users ORDER BY id").fetchall()]
    c.close()
    return rows


# ---------- gmail accounts ----------

def list_accounts(owner_id, include_private_of=0):
    c = conn()
    rows = c.execute(
        "SELECT id, label, email, owner_id, visibility, created_at FROM gmail_accounts "
        "WHERE owner_id IN (?, ?) OR visibility='shared' ORDER BY id",
        (owner_id, include_private_of)).fetchall()
    owners = {r["id"]: dict(r) for r in c.execute("SELECT id, display_name FROM users").fetchall()}
    out = []
    for r in rows:
        d = dict(r)
        d["owner_name"] = owners.get(d["owner_id"], {}).get("display_name", "unknown")
        out.append(d)
    c.close()
    return out


def account_for(user_id, account_id):
    """Fetch an account if the user may use it (own or shared)."""
    c = conn()
    r = c.execute("SELECT * FROM gmail_accounts WHERE id=? AND (owner_id=? OR visibility='shared')",
                  (account_id, user_id)).fetchone()
    c.close()
    return dict(r) if r else None


def save_account_token(account_id, token_json):
    c = conn()
    c.execute("UPDATE gmail_accounts SET token_json=? WHERE id=?", (token_json, account_id))
    c.commit()
    c.close()


def set_account_visibility(account_id, visibility):
    c = conn()
    c.execute("UPDATE gmail_accounts SET visibility=? WHERE id=?", (visibility, account_id))
    c.commit()
    c.close()


def delete_account(account_id):
    c = conn()
    c.execute("DELETE FROM gmail_accounts WHERE id=?", (account_id,))
    c.commit()
    c.close()


def account_token_json(account_id):
    c = conn()
    r = c.execute("SELECT token_json FROM gmail_accounts WHERE id=?", (account_id,)).fetchone()
    c.close()
    return r["token_json"] if r and r["token_json"] else None


# On PA the data dir lives on NFS, where opening a DB file (and the first
# open's WAL recovery) can occasionally stall for minutes. A stalled open
# inside the single web worker freezes every request until it clears, so we
# open in a side thread and give up after a short cap: the request fails
# fast and the worker stays free instead of wedging the whole site.
CONNECT_TIMEOUT_S = 10
QUERY_TIMEOUT_S = 20
# If the DB is still bricked after this many consecutive failed opens, the
# worker opts itself out (os._exit) so the uWSGI master respawns a fresh
# process with a clean guard - a wedged process must never 500 forever.
DB_BROKEN_THRESHOLD = 5
# Gap between progress-handler calls that indicates a statement boundary:
# an executing statement invokes the callback every ~ms, while Python-level
# gaps between statements are much larger.
_PROGRESS_GAP_S = 0.5
# Canaries run on the first connection only (None = untested). Some Python
# builds have a broken sqlite3 progress-handler callback (any invocation
# interrupts the statement); the canary detects that and we then skip the
# per-query timeout instead of taking the risk.
_QUERY_HANDLER_OK = None
_open_threads = []
# Consecutive failed opens (saturation/timeout). Reset on any success.
_failed_opens = 0


def _install_query_timeout(c):
    """Abort any single statement that runs longer than QUERY_TIMEOUT_S.

    A statement stalled in storage I/O (NFS lag on PA) would otherwise block
    the calling thread - and with a single web worker, the whole site - for
    minutes. The handler runs every 10k VM instructions; a call arriving more
    than _PROGRESS_GAP_S after the previous one starts a new statement clock.
    """
    global _QUERY_HANDLER_OK
    if _QUERY_HANDLER_OK is False:
        return
    state = {"t0": 0.0, "last": 0.0}

    def _handler(instr_count):
        now = time.time()
        if now - state["last"] > _PROGRESS_GAP_S:
            state["t0"] = now
        state["last"] = now
        if now - state["t0"] > QUERY_TIMEOUT_S:
            return 1
        return 0

    c.set_progress_handler(_handler, 10000)
    if _QUERY_HANDLER_OK is None:
        try:
            # Forces several progress-handler invocations (30k+ VM steps).
            c.execute("SELECT COUNT(*) FROM (WITH RECURSIVE c(i) AS "
                      "(SELECT 1 UNION ALL SELECT i + 1 FROM c WHERE i < 30000) SELECT i)")
        except sqlite3.OperationalError:
            c.set_progress_handler(None, 0)
            _QUERY_HANDLER_OK = False
            return
        _QUERY_HANDLER_OK = True


def _connect_guarded(path):
    global _failed_opens
    # Drop openers that outlived 3x the connect timeout, UNCONDITIONALLY.
    # On PA's NFS a stalled sqlite open can park its thread for minutes, so
    # a handful of stale threads would otherwise permanently brick the guard
    # (2026-12-06 incident: "database open saturated" on every request).
    # Pruning here lets the guard recover on its own - no reload required.
    now = time.time()
    stale = [t for t in _open_threads
             if t.is_alive() and now - getattr(t, "_start_ts", 0.0) > CONNECT_TIMEOUT_S * 3]
    if stale:
        _open_threads[:] = [t for t in _open_threads if t not in stale]
    # Cap at 5 live openers (was 8): fail the request fast instead of letting
    # the single web worker's thread pool wedge behind slow storage.
    stuck = [t for t in _open_threads if t.is_alive()]
    if len(stuck) >= 5:
        _failed_opens += 1
        raise TimeoutError("database open saturated (storage slow); retry shortly")
    box = {}

    def opener():
        try:
            c = sqlite3.connect(str(path), timeout=30, check_same_thread=False)
            c.row_factory = sqlite3.Row
            c.execute("PRAGMA journal_mode=WAL")
            _install_query_timeout(c)
            box["conn"] = c
        except Exception as e:
            box["err"] = e

    th = threading.Thread(target=opener, daemon=True)
    th._start_ts = time.time()
    _open_threads.append(th)
    th.start()
    th.join(CONNECT_TIMEOUT_S)
    _open_threads[:] = [t for t in _open_threads if t.is_alive() and
                        time.time() - getattr(t, "_start_ts", 0.0) <= CONNECT_TIMEOUT_S * 3]
    if th.is_alive():
        _failed_opens += 1
        raise TimeoutError("database open timed out (storage slow); retry shortly")
    if "err" in box:
        _failed_opens += 1
        raise box["err"]
    _failed_opens = 0
    return box["conn"]


def db_bricked():
    """True when consecutive DB opens have failed so often that this worker
    process is likely permanently wedged (stalled NFS openers). The app's
    watchdog uses this to opt the process out so it gets respawned."""
    return _failed_opens >= DB_BROKEN_THRESHOLD


def conn():
    p = tenant_db()
    p.parent.mkdir(parents=True, exist_ok=True)
    return _connect_guarded(p)


def _parse_ts_ms(s):
    """Naive 'YYYY-MM-DD HH:MM:SS' (or ISO) string -> epoch ms, parsed as UTC. 0 if unset."""
    s = (s or "").strip()
    if not s:
        return 0
    for fmt in ("%Y-%m-%dT%H:%M:%S.%f", "%Y-%m-%dT%H:%M:%S",
                "%Y-%m-%d %H:%M:%S.%f", "%Y-%m-%d %H:%M:%S"):
        try:
            return int(datetime.strptime(s, fmt).replace(
                tzinfo=timezone.utc).timestamp() * 1000)
        except ValueError:
            continue
    return 0


def _migrate(c):
    cols = {r["name"] for r in c.execute("PRAGMA table_info(emails)").fetchall()}
    for col, decl in (
            ("message_id", "TEXT DEFAULT ''"),
            ("replied_at", "TEXT"),
            ("bounced_at", "TEXT"),
            ("bounce_reason", "TEXT DEFAULT ''"),
            ("reminder_count", "INTEGER DEFAULT 0"),
            ("is_reminder", "INTEGER DEFAULT 0"),
            ("handled_at", "TEXT"),
            ("opened_at", "TEXT"),
            ("open_count", "INTEGER DEFAULT 0"),
            ("is_test", "INTEGER DEFAULT 0")):
        if col not in cols:
            c.execute("ALTER TABLE emails ADD COLUMN " + col + " " + decl)
    bcols = {r["name"] for r in c.execute("PRAGMA table_info(batches)").fetchall()}
    for col, decl in (
            ("attachments", "TEXT DEFAULT ''"),
            ("reminder_days", "INTEGER DEFAULT 0"),
            ("reminder_template_id", "INTEGER DEFAULT 0"),
            ("reminder_max", "INTEGER DEFAULT 1"),
            ("append_signature", "INTEGER DEFAULT 0"),
            ("cc", "TEXT DEFAULT ''"),
            ("campaign_id", "INTEGER DEFAULT 0"),
            ("sheet_id", "INTEGER DEFAULT 0")):
        if col not in bcols:
            c.execute("ALTER TABLE batches ADD COLUMN " + col + " " + decl)
    kcols = {r["name"] for r in c.execute("PRAGMA table_info(contacts)").fetchall()}
    for col, decl in (("sheet_id", "INTEGER DEFAULT 0"), ("updated_at", "TEXT")):
        if col not in kcols:
            c.execute("ALTER TABLE contacts ADD COLUMN " + col + " " + decl)
    for tbl, cols in (
            ("emails", (("updated_at", "TEXT"),)),
            ("batches", (("created_by", "TEXT DEFAULT ''"), ("updated_at", "TEXT"))),
            ("campaigns", (("updated_at", "TEXT"),)),
            ("sheets", (("updated_at", "TEXT"),)),
            ("email_templates", (("updated_at", "TEXT"), ("kind", "TEXT DEFAULT 'outreach'")))):
        tcols = {r["name"] for r in c.execute("PRAGMA table_info(%s)" % tbl).fetchall()}
        for col, decl in cols:
            if col not in tcols:
                c.execute("ALTER TABLE %s ADD COLUMN %s %s" % (tbl, col, decl))
    # epoch-ms version column for sync (monotonic; display keeps using updated_at)
    for tbl in ("contacts", "emails", "batches", "campaigns", "email_templates", "sheets"):
        tcols = {r["name"] for r in c.execute("PRAGMA table_info(%s)" % tbl).fetchall()}
        if "updated_at_ms" not in tcols:
            c.execute("ALTER TABLE %s ADD COLUMN updated_at_ms INTEGER DEFAULT 0" % tbl)
    # ensure the push-watermark table exists on upgraded databases
    c.execute("CREATE TABLE IF NOT EXISTS sync_pushed("
              "table_name TEXT NOT NULL, row_id INTEGER NOT NULL, "
              "kind TEXT NOT NULL DEFAULT 'row', version_ms INTEGER NOT NULL DEFAULT 0, "
              "PRIMARY KEY (table_name, row_id, kind))")
    # Backfills must run with the stamping triggers dropped: the backfill UPDATEs
    # would otherwise fire trg_*_upd and re-stamp updated_at, clobbering legacy
    # display strings.
    for tbl in ("contacts", "emails", "batches", "campaigns", "email_templates", "sheets"):
        c.execute("DROP TRIGGER IF EXISTS trg_%s_bfins" % tbl)
        c.execute("DROP TRIGGER IF EXISTS trg_%s_ins" % tbl)
        c.execute("DROP TRIGGER IF EXISTS trg_%s_upd" % tbl)
    # backfill updated_at for existing rows (so first sync has sane versions)
    for tbl in ("contacts", "emails", "batches", "campaigns", "email_templates", "sheets"):
        c.execute("UPDATE %s SET updated_at=datetime('now') WHERE updated_at IS NULL OR updated_at=''" % tbl)
    # backfill the epoch-ms version. Strings are parsed as UTC (display-time base);
    # anything that parses into the future (e.g. wall-clock demo strings) is clamped
    # to just now, so real trigger stamps always sort after legacy rows.
    now_ms = int(time.time() * 1000)
    for tbl in ("contacts", "emails", "batches", "campaigns", "email_templates", "sheets"):
        for r in c.execute("SELECT id, updated_at FROM %s WHERE updated_at_ms IS NULL OR updated_at_ms=0" % tbl):
            ms = _parse_ts_ms(r["updated_at"])
            if ms > now_ms - 1000:
                ms = now_ms - 1000
            c.execute("UPDATE %s SET updated_at_ms=? WHERE id=?" % tbl, (ms, r["id"]))
    # users + activity join the two-way sync: team members and per-user activity
    # must be visible on every instance. Version column for LWW, plus a one-time
    # rebase of legacy activity ids (small AUTOINCREMENT values that both
    # instances would otherwise reuse and clobber each other).
    for tbl in ("users", "activity"):
        tcols = {r["name"] for r in c.execute("PRAGMA table_info(%s)" % tbl).fetchall()}
        if "updated_at_ms" not in tcols:
            c.execute("ALTER TABLE %s ADD COLUMN updated_at_ms INTEGER DEFAULT 0" % tbl)
    for r in c.execute("SELECT id FROM users WHERE updated_at_ms IS NULL OR updated_at_ms=0"):
        c.execute("UPDATE users SET updated_at_ms=? WHERE id=?", (now_ms, r["id"]))
    if c.execute("SELECT 1 FROM settings WHERE key='activity_rebased_v1'").fetchone() is None:
        used = {r["id"] for r in c.execute("SELECT id FROM activity")}
        seq_by_ms = {}
        for r in c.execute("SELECT id, ts FROM activity WHERE id < 1000000000000 ORDER BY id"):
            ms = _parse_ts_ms(r["ts"]) or now_ms
            seq = seq_by_ms.get(ms, 0)
            seq_by_ms[ms] = seq + 1
            new_id = ms * 1000 + seq
            while new_id in used:
                new_id += 1
            used.add(new_id)
            c.execute("UPDATE activity SET id=?, updated_at_ms=? WHERE id=?", (new_id, ms, r["id"]))
        c.execute("INSERT OR REPLACE INTO settings(key, value) VALUES('activity_rebased_v1', '1')")
    # auto-stamp updated_at + epoch-ms version on every insert/update of synced tables.
    # INSERT trigger only fires when updated_at is empty, so rows inserted with an
    # explicit legacy timestamp keep their display string (ms already backfilled).
    EPOCH_MS = ("CAST(strftime('%s','now') AS INTEGER)*1000"
                "+CAST(substr(strftime('%f','now'),10,3) AS INTEGER)")
    for tbl in ("contacts", "emails", "batches", "campaigns", "email_templates", "sheets"):
        c.execute("CREATE TRIGGER trg_%s_ins AFTER INSERT ON %s BEGIN "
                  "UPDATE %s SET updated_at=datetime('now'), updated_at_ms=%s "
                  "WHERE id=NEW.id AND (updated_at IS NULL OR updated_at=''); END"
                  % (tbl, tbl, tbl, EPOCH_MS))
        c.execute("CREATE TRIGGER trg_%s_upd AFTER UPDATE ON %s "
                  "BEGIN UPDATE %s SET updated_at=datetime('now'), updated_at_ms=%s "
                  "WHERE id=NEW.id; END" % (tbl, tbl, tbl, EPOCH_MS))
    # Users are synced too: stamp the version column on every change. The INSERT
    # trigger keeps an explicitly supplied stamp (remote apply), UPDATE re-stamps.
    c.execute("DROP TRIGGER IF EXISTS trg_users_ins")
    c.execute("DROP TRIGGER IF EXISTS trg_users_upd")
    c.execute("CREATE TRIGGER trg_users_ins AFTER INSERT ON users BEGIN "
              "UPDATE users SET updated_at_ms=%s WHERE id=NEW.id "
              "AND (updated_at_ms IS NULL OR updated_at_ms=0); END" % EPOCH_MS)
    c.execute("CREATE TRIGGER trg_users_upd AFTER UPDATE ON users BEGIN "
              "UPDATE users SET updated_at_ms=%s WHERE id=NEW.id; END" % EPOCH_MS)
    # ---- Ask AI upgrade: non-synced local tables (never in SYNC_COLUMNS) ----
    c.execute("CREATE TABLE IF NOT EXISTS approvals("
              "approval_id TEXT PRIMARY KEY, conv_id TEXT, uid INTEGER,"
              " action TEXT, params_json TEXT, params_hash TEXT,"
              " render_hash TEXT, preview_hash TEXT,"
              " expires_at REAL, used INTEGER DEFAULT 0, voided INTEGER DEFAULT 0,"
              " created_at TEXT)")
    c.execute("CREATE TABLE IF NOT EXISTS card_responses("
              "card_id TEXT, idempotency_key TEXT, result_json TEXT,"
              " PRIMARY KEY (card_id, idempotency_key))")
    c.execute("CREATE TABLE IF NOT EXISTS ai_usage("
              "user_id INTEGER, day TEXT, calls INTEGER DEFAULT 0,"
              " prompt_tokens INTEGER DEFAULT 0, completion_tokens INTEGER DEFAULT 0,"
              " last_call_ts REAL DEFAULT 0, minute_calls INTEGER DEFAULT 0,"
              " minute_ts REAL DEFAULT 0,"
              " PRIMARY KEY (user_id, day))")
    for _col, _decl in (("minute_calls", "INTEGER DEFAULT 0"), ("minute_ts", "REAL DEFAULT 0")):
        try:
            c.execute("ALTER TABLE ai_usage ADD COLUMN %s %s" % (_col, _decl))
        except Exception:
            pass
    c.execute("CREATE TABLE IF NOT EXISTS template_test_sends("
              "id INTEGER PRIMARY KEY AUTOINCREMENT,"
              " template_id INTEGER, content_hash TEXT, user_id INTEGER,"
              " sent_at TEXT)")
    c.execute("CREATE TABLE IF NOT EXISTS undo_holds("
              "batch_id INTEGER PRIMARY KEY, release_at TEXT, user_id INTEGER,"
              " created_at TEXT)")
    c.execute("CREATE TABLE IF NOT EXISTS email_snoozes("
              "email_id INTEGER PRIMARY KEY, snoozed_until TEXT,"
              " snoozed_by TEXT, updated_at TEXT)")
    c.execute("CREATE TABLE IF NOT EXISTS link_check_cache("
              "url_hash TEXT PRIMARY KEY, result_json TEXT, checked_at REAL)")
    c.execute("CREATE TABLE IF NOT EXISTS ask_ai_convs("
              "conv_id TEXT PRIMARY KEY, uid INTEGER, state_json TEXT,"
              " created_at REAL, last_used REAL)")
    c.execute("CREATE TABLE IF NOT EXISTS ask_ai_cards("
              "card_id TEXT PRIMARY KEY, conv_id TEXT, type TEXT, status TEXT DEFAULT 'pending',"
              " payload_json TEXT, step_id TEXT, flow_id TEXT, result_json TEXT,"
              " created_at REAL, expires_at REAL)")
    c.execute("CREATE TABLE IF NOT EXISTS campaign_meta("
              "campaign_id INTEGER PRIMARY KEY, template_id INTEGER DEFAULT 0, updated_at TEXT)")
    c.commit()


def dev_user(email):
    # DEV LOGIN: creates/returns an active admin row for the given email.
    c = conn()
    r = c.execute("SELECT * FROM users WHERE email=?", (email,)).fetchone()
    if not r:
        c.execute("INSERT INTO users(email, display_name, role, status, request_note, created_at) "
                  "VALUES(?,?,?,?,?,?)", (email, "Developer Login", "admin", "active",
                                         "dev login", now_iso()))
        c.commit()
    c.close()
    return get_user_by_email(email)


def init_db(seed=True):
    c = conn()
    c.executescript(SCHEMA)
    _migrate(c)
    for k, v in DEFAULT_SETTINGS.items():
        c.execute("INSERT OR IGNORE INTO settings(key, value) VALUES(?, ?)", (k, v))
    c.commit()
    if seed:
        seed_if_empty(c)
    c.close()


def get_setting(key, default=None):
    c = conn()
    row = c.execute("SELECT value FROM settings WHERE key=?", (key,)).fetchone()
    c.close()
    if row is None:
        return DEFAULT_SETTINGS.get(key, default)
    return row["value"]


def set_setting(key, value):
    c = conn()
    c.execute("INSERT INTO settings(key, value) VALUES(?, ?) "
              "ON CONFLICT(key) DO UPDATE SET value=excluded.value", (key, str(value)))
    c.commit()
    c.close()


def open_tenant_ns():
    """Namespace of the CURRENT tenant DB: '' for the team DB, or the 16-hex
    workspace key for a personal DB (so an open-pixel resolves to the right DB)."""
    p = Path(tenant_db())
    if p == Path(DB_PATH):
        return ""
    return p.stem


def _open_secret():
    """Secret for open-tracking tokens. Shared between local + public so the
    pixel (fetched on the public instance) can be resolved. Defaults to the
    relay secret; falls back to a constant so same-instance tracking works."""
    v = (get_setting("open_track_secret", "") or "").strip()
    if v:
        return v
    v = (get_setting("cloud_relay_secret", "") or "").strip()
    if v:
        return v
    return "campusmail-open-track-v1"


def open_token_for(email_id, ns=""):
    """Stateless, verifiable open-tracking token. ns = tenant namespace:
    '' for the team DB, or a 16-hex workspace key for a personal DB."""
    import base64, hashlib, hmac
    payload = (ns + ":" + str(int(email_id))).encode()
    b64 = base64.urlsafe_b64encode(payload).decode().rstrip("=")
    mac = hmac.new(_open_secret().encode(), b64.encode(), hashlib.sha256).hexdigest()[:24]
    return b64 + "." + mac


def open_token_decode(token):
    """Return (namespace, email_id) from a token, or None if MAC is invalid."""
    import base64, hashlib, hmac
    if not token or "." not in token:
        return None
    b64, _, mac = token.partition(".")
    expect = hmac.new(_open_secret().encode(), b64.encode(), hashlib.sha256).hexdigest()[:24]
    if not hmac.compare_digest(expect, mac):
        return None
    pad = b64 + "=" * (-len(b64) % 4)
    try:
        ns, _, eid = base64.urlsafe_b64decode(pad.encode()).decode().partition(":")
        return ns, int(eid)
    except Exception:
        return None


def mark_opened(email_id):
    """Record an open. Returns (was_first_open, row_or_None). First open sets
    opened_at; repeats only bump open_count."""
    eid = int(email_id)
    c = conn()
    row = c.execute("SELECT opened_at, open_count FROM emails WHERE id=?", (eid,)).fetchone()
    if not row:
        c.close()
        return False, None
    was_first = not row["opened_at"]
    if was_first:
        c.execute("UPDATE emails SET opened_at=?, open_count=COALESCE(open_count,0)+1 WHERE id=?",
                  (now_iso(), eid))
    else:
        c.execute("UPDATE emails SET open_count=COALESCE(open_count,0)+1 WHERE id=?", (eid,))
    c.commit()
    c.close()
    return True, None


def get_user_setting(user_id, key, default=None):
    c = conn()
    r = c.execute("SELECT value FROM user_settings WHERE user_id=? AND key=?", (int(user_id), key)).fetchone()
    c.close()
    return r["value"] if r else default


def set_user_setting(user_id, key, value):
    c = conn()
    c.execute("INSERT INTO user_settings(user_id, key, value) VALUES(?,?,?) "
              "ON CONFLICT(user_id, key) DO UPDATE SET value=excluded.value",
              (int(user_id), key, str(value)))
    c.commit()
    c.close()


def all_settings():
    out = dict(DEFAULT_SETTINGS)
    c = conn()
    for r in c.execute("SELECT key, value FROM settings"):
        out[r["key"]] = r["value"]
    c.close()
    return out


def log_activity(action, detail="", actor="user", throttle=0):
    """Log an activity row. With throttle>0 (seconds), skip if the same action
    was logged less than that long ago - keeps transient failures from spamming the feed."""
    c = conn()
    if throttle:
        last = c.execute("SELECT ts FROM activity WHERE action=? ORDER BY id DESC LIMIT 1",
                         (action,)).fetchone()
        if last and last["ts"]:
            try:
                from datetime import datetime
                if (datetime.now() - datetime.fromisoformat(last["ts"])).total_seconds() < throttle:
                    c.close()
                    return False
            except (ValueError, TypeError):
                pass
    ts = now_iso()
    now_ms = int(time.time() * 1000)
    base = now_ms * 1000
    # Globally-unique id (ms*1000+seq): rows from both instances never collide,
    # so activity syncs both ways without one side clobbering the other.
    for _ in range(8):
        n = c.execute("SELECT COUNT(*) n FROM activity WHERE id BETWEEN ? AND ?",
                      (base, base + 999)).fetchone()["n"]
        try:
            c.execute("INSERT INTO activity(id, ts, actor, action, detail, updated_at_ms) "
                      "VALUES(?,?,?,?,?,?)", (base + n, ts, actor, action, detail, now_ms))
            c.commit()
            c.close()
            return True
        except sqlite3.IntegrityError:
            c.rollback()
    c.close()
    return False


def seed_if_empty(c):
    """First run: import the bundled Diwali sheet + campus invite template if present."""
    n = c.execute("SELECT COUNT(*) n FROM contacts").fetchone()["n"]
    if n == 0:
        csv_path = BASE / "data" / "companies.csv"
        if csv_path.exists():
            import_sheet_csv(c, str(csv_path), log=False)
    t = c.execute("SELECT COUNT(*) n FROM email_templates").fetchone()["n"]
    if t == 0:
        tpl_dir = BASE / "seed_template"
        body_file = tpl_dir / "body.html"
        subj_file = tpl_dir / "subject.txt"
        if body_file.exists() and subj_file.exists():
            body = body_file.read_text(encoding="utf-8")
            # point the image at the bundled copy
            img_src = tpl_dir / "image1.png"
            if img_src.exists():
                target = BASE / "template_images" / "signature.png"
                target.parent.mkdir(exist_ok=True)
                target.write_bytes(img_src.read_bytes())
                import filestore
                if filestore.configured():
                    filestore.put("signature.png", target.read_bytes(), ns="images")
                    target.unlink()
                body = body.replace('src="image1.png"', 'src="local:signature.png"')
            subject = subj_file.read_text(encoding="utf-8").strip()
            fields = json.dumps(["recruiter_name", "company_name"])
            c.execute("INSERT INTO email_templates(name, type, subject, body_html, fields, is_active) "
                      "VALUES(?,?,?,?,?,1)",
                      ("Campus Recruiter Invite (Sem 2)", "html", subject, body, fields))
            c.commit()
            log_activity("system", "Seeded campus invite template", "system")


def import_sheet_csv(c, path, log=True):
    """Import a CSV with flexible headers. Returns (added, skipped)."""
    added = skipped = 0
    with open(path, newline="", encoding="utf-8-sig") as fh:
        reader = csv.DictReader(fh)
        header_map = {}
        for k in reader.fieldnames or []:
            key = (k or "").strip().lower()
            header_map[k] = COLUMN_ALIASES.get(key, key)
        for row in reader:
            mapped = {header_map.get(k, k): (v or "").strip() for k, v in row.items() if k}
            company = mapped.get("company", "")
            hr_name = mapped.get("hr_name", "")
            emails = mapped.get("hr_email", "")
            if not company or not hr_name or not emails:
                skipped += 1
                continue
            serial = mapped.get("serial", "")
            extra = {k: v for k, v in mapped.items()
                     if k not in ("serial", "company", "hr_name", "hr_email") and v}
            c.execute("INSERT INTO contacts(serial, company, hr_name, hr_email, status, extra, created_at) "
                      "VALUES(?,?,?,?, 'new', ?, ?)",
                      (serial, company, hr_name, emails, json.dumps(extra), now_iso()))
            added += 1
    c.commit()
    if log:
        log_activity("import", f"Imported {added} contacts ({skipped} skipped)")
    return added, skipped


def counts():
    c = conn()
    out = {}
    for r in c.execute("SELECT status, COUNT(*) n FROM contacts GROUP BY status"):
        out[r["status"]] = r["n"]
    for r in c.execute("SELECT status, COUNT(*) n FROM emails GROUP BY status"):
        out["email_" + r["status"]] = r["n"]
    out["total_contacts"] = sum(v for k, v in out.items() if not k.startswith("email_"))
    c.close()
    return out
