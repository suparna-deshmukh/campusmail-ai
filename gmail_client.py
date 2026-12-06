"""Gmail OAuth + API for multiple accounts. Tokens live in the DB.

Scope: gmail.compose (create drafts + send). Never reads mail.
Client secret: pasted in Settings (stored in DB), or client_secret.json file.
"""
import base64
import json
import os
import re
import time
import urllib.parse
import urllib.request
from datetime import datetime, timedelta
from pathlib import Path

import db

SCOPES = ["https://www.googleapis.com/auth/gmail.compose",
         "https://www.googleapis.com/auth/gmail.readonly"]
REDIRECT_URI = "http://localhost:5001/api/auth/callback"

# ---------------------------------------------------------------------------
# PA free-tier protection (incident 2026-12-04: site 502 for 16.5 h)
#
# PythonAnywhere free tier = ONE uWSGI worker (1 CPU core) plus a *daily* CPU
# quota (100 s/day) shared by the web server and the in-process scheduler.
# A Gmail rate-limit storm (403 rateLimitExceeded) made the scheduler retry in
# tight loops, burned the whole daily quota, and PA throttled the entire
# process to ~0 CPU until the next day's reset - the public site 502'd for
# 16.5 h. The guards below make that structurally impossible:
#
#   1. GmailBreaker - a 403/429 from Gmail pauses ALL Gmail polling for
#      GMAIL_COOLDOWN_S. No tight retry loop; nothing is lost (the next tick
#      re-checks the same mails).
#   2. CPU budget - once this process has used its share of the daily quota
#      (CPU_BUDGET_S of the 100 s/day; the web path keeps the rest), Gmail
#      polling stands down until the next UTC day, which is also when the
#      quota resets. Sends are NOT gated - they stay business-critical.
#   3. Timeouts below give every Gmail call a hard socket timeout, so a stuck
#      network call can no longer hold a thread (or the GIL) for hours.
#   4. num_retries=0 stops the googleapiclient library's own silent retry
#      loop (it amplified every 403 storm by an order of magnitude).
# ---------------------------------------------------------------------------
GMAIL_COOLDOWN_S = int(os.environ.get("CAMPUSMAIL_GMAIL_COOLDOWN_S", 1800))
CPU_BUDGET_S = float(os.environ.get("CAMPUSMAIL_CPU_BUDGET_S", 90))
# PA sets PYTHONANYWHERE_USERNAME in web-app envs; /home/<user> is the PA home.
_ON_PA_HOST = (os.environ.get("PYTHONANYWHERE_USERNAME") is not None
               or str(Path(__file__)).startswith("/home/"))

_BK = {"until": 0.0, "reason": ""}


class GmailBreaker:
    """Tripwire shared by every Gmail poller (replies/bounces/reads/sends)."""

    @staticmethod
    def is_open():
        return time.time() < _BK["until"]

    @staticmethod
    def open(reason="", until=None):
        _BK["reason"] = (reason or "rate limited")[:80]
        _BK["until"] = float(until if until is not None else time.time() + GMAIL_COOLDOWN_S)

    @staticmethod
    def note_rate_limited(reason=""):
        GmailBreaker.open(reason)

    @staticmethod
    def reset():
        _BK["until"] = 0.0
        _BK["reason"] = ""

    @staticmethod
    def state():
        remain = max(0, int(_BK["until"] - time.time()))
        return {"cool_down_s": remain, "reason": _BK["reason"] if remain else ""}


def _next_utc_midnight_ts():
    return (datetime.utcnow().replace(hour=23, minute=59, second=50)
            + timedelta(days=1)).timestamp()


def cpu_budget_status():
    """CPU seconds used this UTC day vs the scheduler's share of PA's
    100 s/day quota. Non-PA hosts have no quota: budget 0 = unlimited."""
    day = datetime.utcnow().strftime("%Y-%m-%d")
    used, exhausted = 0.0, False
    if _ON_PA_HOST:
        try:
            import resource
            total = resource.getrusage(resource.RUSAGE_SELF).ru_utime
        except Exception:
            total = None
        if total is not None:
            try:
                rec = json.loads(db.get_setting("cpu_budget_day", "") or "{}")
            except Exception:
                rec = {}
            if rec.get("day") != day:
                rec = {"day": day, "base": total}
                db.set_setting("cpu_budget_day", json.dumps(rec))
            used = max(0.0, total - float(rec.get("base") or 0.0))
            exhausted = used >= CPU_BUDGET_S
    return {"day": day, "used_s": round(used, 1),
            "budget_s": CPU_BUDGET_S if _ON_PA_HOST else 0.0, "exhausted": exhausted}

# In-memory baseline for the DB-free variant (see cpu_budget_status_nodb):
# set on import and on every worker respawn, so /healthz never needs the DB.
_MEM_CPU_BASE = None


def reset_cpu_baseline():
    global _MEM_CPU_BASE
    try:
        import resource
        _MEM_CPU_BASE = (datetime.utcnow().strftime("%Y-%m-%d"),
                         resource.getrusage(resource.RUSAGE_SELF).ru_utime)
    except Exception:
        _MEM_CPU_BASE = None


reset_cpu_baseline()


def cpu_budget_status_nodb():
    """Like cpu_budget_status() but never touches the database - for the
    liveness probe. Uses an in-process baseline (reset at boot and on every
    worker respawn), so it stays accurate across respawns without the DB."""
    global _MEM_CPU_BASE
    day = datetime.utcnow().strftime("%Y-%m-%d")
    used, exhausted = 0.0, False
    if _ON_PA_HOST:
        try:
            import resource
            total = resource.getrusage(resource.RUSAGE_SELF).ru_utime
            if _MEM_CPU_BASE is None or _MEM_CPU_BASE[0] != day:
                _MEM_CPU_BASE = (day, total)
            used = max(0.0, total - _MEM_CPU_BASE[1])
            exhausted = used >= CPU_BUDGET_S
        except Exception:
            pass
    return {"day": day, "used_s": round(used, 1),
            "budget_s": CPU_BUDGET_S if _ON_PA_HOST else 0.0, "exhausted": exhausted}


def gmail_polling_allowed():
    """Gate for every Gmail *poll* (not sends). Open breaker or exhausted
    CPU budget -> False; the poller then does zero API work this tick."""
    if GmailBreaker.is_open():
        return False
    if not _ON_PA_HOST:
        return True
    st = cpu_budget_status()
    if st["exhausted"]:
        GmailBreaker.open("cpu budget %ss reached for %s" % (int(CPU_BUDGET_S), st["day"]),
                          until=_next_utc_midnight_ts())
    return not GmailBreaker.is_open()


def gmail_error_hook(exc):
    """Feed a Gmail API exception into the breaker. Only rate-limit/quota
    errors trip it - auth or network errors must not stand polling down."""
    status = None
    try:
        status = getattr(getattr(exc, "resp", None), "status", None)
    except Exception:
        pass
    msg = str(exc)
    if status in (403, 429) or "rateLimitExceeded" in msg or "quotaExceeded" in msg:
        GmailBreaker.note_rate_limited(msg[:80])


class _TimeoutRequest:
    """google-auth refresh-call adapter with a hard timeout: token refresh
    can no longer block forever on a half-open TCP connection."""

    def __init__(self, timeout=20):
        import requests
        self._session = requests.Session()
        self._timeout = timeout

    def __call__(self, url, method="GET", body=None, headers=None, timeout=None, **kwargs):
        return self._session.request(url, method, data=body, headers=headers,
                                     timeout=timeout if timeout is not None else self._timeout,
                                     **kwargs)


def _client_secret_path():
    from pathlib import Path
    return Path(__file__).resolve().parent / "client_secret.json"


def oauth_ready():
    if db.get_setting("client_secret_json", "").strip():
        return True
    return _client_secret_path().exists()


def _client_secret_file():
    """Return a usable client_secret.json path (pasted one materialized)."""
    from pathlib import Path
    pasted = db.get_setting("client_secret_json", "").strip()
    if pasted:
        p = _client_secret_path()
        if not p.exists() or p.read_text() != pasted:
            p.write_text(pasted)
        return str(p)
    return str(_client_secret_path())


def token_exists(account_id):
    return bool(db.account_token_json(account_id))


def account_connected(accounts):
    return [a["id"] for a in accounts if db.account_token_json(a["id"])]


AUTH_ENDPOINT = "https://accounts.google.com/o/oauth2/v2/auth"
TOKEN_ENDPOINT = "https://oauth2.googleapis.com/token"


def _client_config():
    return json.loads(open(_client_secret_file()).read())["web"]


def start_auth(account_id):
    if not oauth_ready():
        raise RuntimeError("No OAuth client configured yet. Paste the client secret JSON in Settings first.")
    cfg = _client_config()
    params = {
        "client_id": cfg["client_id"],
        "redirect_uri": REDIRECT_URI,
        "response_type": "code",
        "scope": " ".join(SCOPES),
        "access_type": "offline",
        "prompt": "consent",
        "state": str(account_id),
    }
    return AUTH_ENDPOINT + "?" + urllib.parse.urlencode(params), None


def complete_auth(code, account_id):
    cfg = _client_config()
    data = urllib.parse.urlencode({
        "code": code,
        "client_id": cfg["client_id"],
        "client_secret": cfg["client_secret"],
        "grant_type": "authorization_code",
        "redirect_uri": REDIRECT_URI,
    }).encode()
    req = urllib.request.Request(TOKEN_ENDPOINT, data=data,
                                 headers={"Content-Type": "application/x-www-form-urlencoded"})
    tok = json.loads(urllib.request.urlopen(req, timeout=30).read())
    from datetime import datetime, timedelta, timezone
    expiry = None
    if tok.get("expires_in"):
        expiry = (datetime.now(timezone.utc) + timedelta(seconds=int(tok["expires_in"]))).isoformat()
    d = {"token": tok["access_token"], "refresh_token": tok.get("refresh_token"),
         "token_uri": TOKEN_ENDPOINT, "client_id": cfg["client_id"],
         "client_secret": cfg["client_secret"], "expiry": expiry}
    db.save_account_token(account_id, json.dumps(d))
    # learn the account email lazily via API
    try:
        from google.oauth2.credentials import Credentials
        from googleapiclient.discovery import build
        svc = build("gmail", "v1", credentials=Credentials(d["token"],
                  token_uri=TOKEN_ENDPOINT, client_id=cfg["client_id"],
                  client_secret=cfg["client_secret"], refresh_token=d.get("refresh_token")))
        email = svc.users().getProfile(userId="me").execute().get("emailAddress")
        c = db.conn()
        c.execute("UPDATE gmail_accounts SET email=?, label=COALESCE(NULLIF(label,''), ?) WHERE id=?",
                  (email, email, account_id))
        c.commit()
        c.close()
        return email
    except Exception:
        return None


def _creds_from(account_id):
    from google.oauth2.credentials import Credentials
    raw = db.account_token_json(account_id)
    if not raw:
        raise RuntimeError("This Gmail account has no stored login yet.")
    d = json.loads(raw)
    expiry = None
    if d.get("expiry"):
        try:
            from datetime import datetime, timezone
            expiry = datetime.fromisoformat(d["expiry"])
            if expiry.tzinfo is not None:
                expiry = expiry.astimezone(timezone.utc).replace(tzinfo=None)
        except Exception:
            expiry = None
    c = Credentials(d["token"], token_uri=d.get("token_uri"),
                    client_id=d.get("client_id"), client_secret=d.get("client_secret"),
                    refresh_token=d.get("refresh_token"), expiry=expiry)
    if c.expired and c.refresh_token:
        c.refresh(_TimeoutRequest(20))
        d["token"] = c.token
        if c.expiry:
            d["expiry"] = c.expiry.isoformat()
        db.save_account_token(account_id, json.dumps(d))
    return c


def get_service(account_id, num_retries=0):
    """Build a Gmail service. Hard 30 s socket timeout on every call and
    num_retries=0: a stuck call dies in seconds (caller handles the error),
    and the library no longer amplifies rate-limit storms with its own
    retry loop. send_with_retry keeps its own explicit, bounded retries."""
    from googleapiclient.discovery import build
    import httplib2
    return build("gmail", "v1", credentials=_creds_from(account_id),
                 http=httplib2.Http(timeout=30), num_retries=num_retries)


def current_email(account_id):
    try:
        c = db.conn()
        r = c.execute("SELECT email FROM gmail_accounts WHERE id=?", (account_id,)).fetchone()
        c.close()
        if r and r["email"]:
            return r["email"]
        return get_service(account_id).users().getProfile(userId="me").execute().get("emailAddress")
    except Exception:
        return None


def inline_local_images(body_html):
    """Replace src="local:file.png" with base64 data URIs.
    Resolves the image through filestore (local disk or Supabase Storage),
    then falls back to the legacy template_images/ directory."""
    if body_html is None:
        return body_html
    from pathlib import Path
    import filestore
    img_dir = Path(__file__).resolve().parent / "template_images"

    def _sub(match):
        quote, name = match.group(1), match.group(2)
        if not name.startswith("local:"):
            return match.group(0)
        fname = name[len("local:"):]
        data = None
        try:
            data = filestore.get(fname, ns="images")
        except Exception:
            data = None
        if data is None:
            f = (img_dir / fname).resolve()
            if not str(f).startswith(str(img_dir.resolve())) or not f.exists():
                return match.group(0)
            data = f.read_bytes()
        ext = Path(fname).suffix.lower()
        mime = {".png": "image/png", ".jpg": "image/jpeg", ".jpeg": "image/jpeg",
                ".gif": "image/gif", ".webp": "image/webp"}.get(ext, "image/png")
        b64 = base64.b64encode(data).decode("ascii")
        return "src=" + quote + "data:" + mime + ";base64," + b64 + quote

    q1, q2 = chr(39), chr(34)
    pattern = "src=([" + q1 + q2 + "])([^" + q1 + q2 + "]+)"
    return re.sub(pattern, _sub, body_html)


def build_raw(to_addr, subject, body_html, attachments=None, cc=None,
              in_reply_to=None, references=None):
    """Build a MIME message. attachments: list of (filename, bytes, content_type). cc: list of emails.
    in_reply_to/references: original Message-Id(s) for threaded replies (F-42)."""
    NL = chr(10)
    cc_line = ("Cc: " + ", ".join(cc) + NL) if cc else ""
    ref_line = ""
    if in_reply_to:
        ref_line += "In-Reply-To: <%s>" % in_reply_to.strip("<>") + NL
    if references:
        ref_line += "References: " + " ".join("<%s>" % m.strip("<>") for m in references) + NL
    headers = "To: " + to_addr + NL + "Subject: " + subject + NL + cc_line + ref_line
    headers += "MIME-Version: 1.0" + NL
    if not attachments:
        headers += "Content-Type: text/html; charset=utf-8" + NL
        raw = (headers + NL + body_html).encode("utf-8")
        return base64.urlsafe_b64encode(raw).decode("ascii")
    import uuid
    from email.mime.multipart import MIMEMultipart
    from email.mime.text import MIMEText
    from email.mime.base import MIMEBase
    from email import encoders
    outer = MIMEMultipart("mixed")
    outer["To"] = to_addr
    if cc:
        outer["Cc"] = ", ".join(cc)
    outer["Subject"] = subject
    inner = MIMEMultipart("alternative")
    inner.attach(MIMEText(body_html, "html", "utf-8"))
    outer.attach(inner)
    for fname, data, ctype in attachments:
        maintype, subtype = ctype.split("/", 1) if "/" in ctype else ("application", "octet-stream")
        part = MIMEBase(maintype, subtype)
        part.set_payload(data)
        encoders.encode_base64(part)
        part.add_header("Content-Disposition", "attachment", filename=fname)
        outer.attach(part)
    raw = outer.as_bytes()
    return base64.urlsafe_b64encode(raw).decode("ascii")


def create_draft(account_id, to_addr, subject, body_html, attachments=None, cc=None,
                 in_reply_to=None, references=None):
    svc = get_service(account_id)
    msg = {"raw": build_raw(to_addr, subject, inline_local_images(body_html), attachments, cc,
                            in_reply_to=in_reply_to, references=references)}
    return svc.users().drafts().create(userId="me", body={"message": msg}).execute()


def _message_id_of(svc, msg_id):
    try:
        meta = svc.users().messages().get(userId="me", id=msg_id,
                                          format="metadata",
                                          metadataHeaders=["Message-Id"]).execute()
        for h in meta.get("payload", {}).get("headers", []):
            if h.get("name", "").lower() == "message-id":
                return h.get("value", "").strip("<>")
    except Exception:
        pass
    return ""


def send_message(account_id, to_addr, subject, body_html, attachments=None, cc=None,
                 in_reply_to=None, references=None):
    svc = get_service(account_id)
    payload = {"raw": build_raw(to_addr, subject, inline_local_images(body_html), attachments, cc,
                                in_reply_to=in_reply_to, references=references)}
    res = svc.users().messages().send(userId="me", body=payload).execute()
    return {"id": res.get("id", ""), "message_id": _message_id_of(svc, res.get("id", ""))}




def send_with_retry(account_id, to_addr, subject, body_html, attachments=None, cc=None,
                    in_reply_to=None, references=None):
    from googleapiclient.errors import HttpError
    import time
    last = None
    for attempt in range(4):
        try:
            return send_message(account_id, to_addr, subject, body_html, attachments, cc,
                                in_reply_to=in_reply_to, references=references)
        except HttpError as e:
            last = e
            if e.resp.status in (403, 429):
                gmail_error_hook(e)
                if attempt < 3:
                    time.sleep(5 * (attempt + 1))
                    continue
            raise
    raise last


def _headers_of(svc, msg_id):
    """Header dict (lowercase names -> value) for one message, or {} on error."""
    try:
        meta = svc.users().messages().get(userId="me", id=msg_id,
                                          format="metadata").execute()
        return {h.get("name", "").lower(): h.get("value", "")
                for h in meta.get("payload", {}).get("headers", [])}
    except Exception as e:
        gmail_error_hook(e)
        return {}


def is_auto_reply(headers):
    """True for machine-generated mail (out-of-office / auto-forward receipts).
    An OOO bounce-back proves the mailbox got the mail (a read signal) but is
    not a human response, so it must not count as a recruiter reply."""
    auto = (headers.get("auto-submitted") or "").strip().lower()
    if auto in ("auto-replied", "auto-generated", "autoreply"):
        return True
    subj = (headers.get("subject") or "").strip().lower()
    return subj.startswith(("automatic reply", "auto-reply", "autoforward",
                            "out of office", "out-of-office", "o.o.o.",
                            "traveling notice", "travel notice"))


def open_pixel_url(public_base, email_id, ns=""):
    """1x1 tracking-pixel URL for open-tracking; empty when unconfigured."""
    base = (public_base or "").strip().rstrip("/")
    if not base:
        return ""
    if not base.startswith("http://") and not base.startswith("https://"):
        base = "https://" + base
    return "%s/t/px/%s" % (base, db.open_token_for(email_id, ns))


def inject_open_pixel(body_html, pixel_url):
    """Hide a tracking pixel in the HTML body so opens can be counted.
    Idempotent: a body that already carries a pixel is returned unchanged."""
    if not pixel_url or "/t/px/" in (body_html or ""):
        return body_html
    tag = '<img width="1" height="1" border="0" src="%s" alt="" style="width:1px;height:1px;">' % pixel_url
    if re.search(r"(?is)</(html|body)>", body_html):
        return re.sub(r"(?is)</(html|body)>", tag + r"</\1>", body_html, count=1)
    return body_html + tag


def check_replies(account_id, pairs):
    """Check which of the given sent messages got a reply.
    pairs: list of (local_email_id, message_id, recipient_addr). Returns
    dict local_email_id -> True.

    Gmail search does NOT index the In-Reply-To / References headers, so the
    old '"in-reply-to: <mid>"' queries could never match a real reply (the
    reply counter stayed at 0). Reliable detection: pull the recent mail from
    the recipient, then match the sent Message-Id against each header on the
    client side. Recipient-scoped queries keep the volume small."""
    if not gmail_polling_allowed():
        return {}
    import time
    svc = get_service(account_id)
    found = {}
    for local_id, mid, to_addr in pairs:
        to_addr = (to_addr or "").strip()
        if not mid and not to_addr:
            continue
        mid_clean = (mid or "").strip("<>")
        window = 45
        for label in ("INBOX", "SPAM"):
            if len(found) >= len(pairs):
                break
            q = "newer_than:%dd" % window
            if to_addr:
                q += " from:%s" % to_addr
            try:
                r = svc.users().messages().list(userId="me", q=q,
                                                labelIds=label, maxResults=50).execute()
            except Exception as e:
                gmail_error_hook(e)
                break
            for m in r.get("messages", []):
                h = _headers_of(svc, m["id"])
                refs = (h.get("references") or "") + " " + (h.get("in-reply-to") or "")
                if mid_clean and mid_clean in refs and not is_auto_reply(h):
                    found[str(local_id)] = True
                    break
            time.sleep(0.1)
        time.sleep(0.1)
    return found


# ---------------- bounce (delivery failure) detection ----------------

BOUNCE_QUERY = ('(in:inbox OR in:spam) newer_than:30d '
                '(subject:"Undelivered Mail Returned to Sender" '
                'OR subject:"Mail Delivery Subsystem" '
                'OR subject:"Delivery Status Notification (Failure)" '
                'OR subject:"Delivery Failure" '
                'OR header:Auto-Submitted:auto-replied)')

# phrases that mean the recipient address itself is wrong / does not exist
HARD_BOUNCE_RE = re.compile(
    r"does not exist|no such user|unknown user|user unknown|user unknown here|"
    r"mailbox (not found|unavailable|unknown|does not exist)|"
    r"address (rejected|does not exist|unrecognized)|"
    r"not a (valid )?(deliverable )?(mailbox|recipient)|"
    r"recipient (unknown|rejected|refused|not found)|"
    r"no such (mailbox|host)",
    re.I)


def _dsn_text(msg):
    """Plain text (html fallback) of a Gmail API message payload."""
    import base64 as _b64

    def dec(node):
        data = (node.get("body") or {}).get("data") or ""
        if not data:
            return ""
        pad = data + "=" * (-len(data) % 4)
        try:
            return _b64.urlsafe_b64decode(pad).decode("utf-8", "replace")
        except Exception:
            return ""

    plain, html = [], []

    def walk(node):
        mime = (node.get("mimeType") or "").lower()
        if (node.get("body") or {}).get("data") and mime.startswith("text/"):
            (html if "html" in mime else plain).append(dec(node))
        for part in node.get("parts", []):
            walk(part)

    walk(msg.get("payload") or {})
    return "\n".join(plain) or "\n".join(html)


def list_bounce_notices(account_id, limit=30):
    """Fetch delivery-failure notifications from this account's inbox.
    Returns a list of {message_id, subject, text}."""
    if not gmail_polling_allowed():
        return []
    import time
    svc = get_service(account_id)
    r = svc.users().messages().list(userId="me", q=BOUNCE_QUERY, maxResults=limit).execute()
    out = []
    for m in r.get("messages", []):
        try:
            msg = svc.users().messages().get(userId="me", id=m["id"], format="full").execute()
        except Exception as e:
            gmail_error_hook(e)
            continue
        headers = {h.get("name", "").lower(): h.get("value", "")
                   for h in (msg.get("payload") or {}).get("headers", [])}
        out.append({"message_id": (headers.get("message-id") or m["id"]).strip("<>"),
                    "subject": headers.get("subject", ""),
                    "text": _dsn_text(msg)})
        time.sleep(0.1)
    return out


def _dsn_recipients(text):
    """Failed addresses named in a DSN, sorted and lower-cased."""
    recips = set()
    for m in re.finditer(r"Final-Recipient:\s*[^;\n]+;\s*<?([^<>\s;]+@[^<>\s;]+)>?", text, re.I):
        recips.add(m.group(1).strip().strip("'\"").lower())
    if not recips:
        m = re.search(r"(?:failed|couldn'?t deliver|unable to deliver|not delivered)\n*\s*<?([A-Za-z0-9._%+-]+@[A-Za-z0-9.-]+)>?", text, re.I)
        if m:
            recips.add(m.group(1).strip().lower())
    return sorted(recips)


def _dsn_status(text):
    m = re.search(r"Status:\s*([0-9]\.[0-9](?:\.[0-9])?)", text, re.I)
    return m.group(1) if m else ""


def _dsn_diag(text):
    d = re.search(r"Diagnostic-Code:.*", text, re.I | re.S)
    if not d:
        return ""
    diag = re.sub(r"\s+", " ", d.group(0)).replace("Diagnostic-Code:", "", 1).strip()
    return re.sub(r"^(SMTP|SMTPError)\s*;\s*", "", diag)[:240]


def parse_bounce_notice(text, subject=""):
    """Parse a delivery-failure notice. Returns [(failed_addr, reason)] for
    PERMANENT failures only (RFC 3463 status 5xx: Gmail has given up retrying,
    so the mail will never arrive - bad address, policy block, or any other
    final failure). Temporary failures (4xx) are still being retried by Gmail
    and are NOT bounces; use parse_retry_notice for those. Notices without a
    machine status count as permanent only when the wording clearly says the
    address is wrong."""
    recips = _dsn_recipients(text)
    if not recips:
        return []
    code = _dsn_status(text)
    diag = _dsn_diag(text)
    permanent = bool(code.startswith("5")) or (
        not code and HARD_BOUNCE_RE.search(text + " " + diag))
    if not permanent:
        return []
    reason = (" - ".join(x for x in (code, diag) if x))[:300] or "Delivery failed"
    return [(a, reason) for a in recips]


def parse_retry_notice(text, subject=""):
    """Parse a TEMPORARY delivery problem (RFC 3463 status 4xx): Gmail is
    still retrying, so the mail stays 'verifying' - but the problem is real
    and must be visible in the activity log. Returns [(failed_addr, status)]."""
    recips = _dsn_recipients(text)
    if not recips:
        return []
    code = _dsn_status(text)
    if not code.startswith("4"):
        return []
    return [(a, code) for a in recips]


