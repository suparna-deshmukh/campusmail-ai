#!/usr/bin/env python
"""PythonAnywhere self-service - keeps the public site from going offline.

Runs as a PA *scheduled task* (daily) via the PA API + plain code, NO LLM:

  1. SELF-HEAL   - (a) if the webapp is disabled, re-enable + reload it;
                   (b) if the webapp is enabled but NOT answering /healthz
                   (the 2026-12-06 outage: PA reported enabled=true while
                   every request 500'd because the uWSGI master had died),
                   trigger an API reload. A reload is cheap and idempotent.
  2. INTEGRITY   - verifies the deployed code == the pushed GitHub commit.
                   Pulls the pushed commit and flags (loud activity entries,
                   never force-resets) if files were hand-edited on PA.
  3. BEST-BEFORE - the free tier disables the site unless "Run until 1 month
                   from today" is clicked at least once a month. We re-click
                   it automatically (headless login to the /extend form,
                   which the PA API cannot do) whenever the expiry is within
                   BEST_BEFORE_WINDOW_DAYS of now. Needs PA_EMAIL +
                   PA_PASSWORD; without them it logs extend_skipped and
                   everything else still works.

CPU budget: a single run is a handful of small HTTPS calls + one git pull
check (< 1-2 s CPU). It is deliberately NOT imported by the web worker, so
it can never touch the web process's 100 s/day quota.

Config (env wins over the team DB settings; on PA a scheduled task already
gets $API_TOKEN pre-populated - map it as PA_API_TOKEN or just use it):
  PA_USERNAME / PA_API_TOKEN / PA_WEBAPP_DOMAIN
  PA_EMAIL / PA_PASSWORD            (only needed for the best-before step)
  GITHUB_TOKEN / GITHUB_REPO        (for the integrity step)
"""
import datetime
import html
import json
import os
import re
import subprocess
import sys
import time
import urllib.error
import urllib.parse
import urllib.request

BASE = os.path.dirname(os.path.abspath(__file__))
WEBAPP_DOMAIN = os.environ.get("PA_WEBAPP_DOMAIN") or "aicampusmail.pythonanywhere.com"
PA_HOST = os.environ.get("PA_HOST") or "www.pythonanywhere.com"
BEST_BEFORE_WINDOW_DAYS = int(os.environ.get("PA_BEST_BEFORE_WINDOW_DAYS", "25"))
GIT_TIMEOUT = int(os.environ.get("PA_GIT_TIMEOUT_S", "60"))
HTTP_TIMEOUT = 20
LIVE_URL = "https://%s/healthz" % WEBAPP_DOMAIN


# --------------------------------------------------------------------------
# config helpers (env -> team DB settings)
# --------------------------------------------------------------------------
def _cfg(env_key, setting_key):
    v = (os.environ.get(env_key) or "").strip()
    if v:
        return v
    try:
        sys.path.insert(0, BASE)
        import db
        v = (db.get_setting(setting_key, "") or "").strip()
        return v
    except Exception:
        return ""


def get_config():
    token = (os.environ.get("PA_API_TOKEN") or os.environ.get("API_TOKEN")
             or _cfg("PA_API_TOKEN", "pa_api_token"))
    return {
        "username": os.environ.get("PA_USERNAME") or _cfg("PA_USERNAME", "pa_username") or "aicampusmail",
        "token": token,
        "email": os.environ.get("PA_EMAIL") or _cfg("PA_EMAIL", "pa_email"),
        "password": os.environ.get("PA_PASSWORD") or _cfg("PA_PASSWORD", "pa_password"),
        "domain": WEBAPP_DOMAIN,
        "github_token": os.environ.get("GITHUB_TOKEN") or _cfg("GITHUB_TOKEN", "github_deploy_token"),
        "github_repo": os.environ.get("GITHUB_REPO") or _cfg("GITHUB_REPO", "github_repo")
                       or "suparna-deshmukh/campusmail-ai",
    }


def _log(activity, detail):
    """Best-effort activity-log entry so the admin UI shows what happened."""
    try:
        sys.path.insert(0, BASE)
        import db
        db.log_activity(activity, (detail or "")[:280], "pa-selfservice", throttle=1800)
    except Exception:
        pass


# --------------------------------------------------------------------------
# tiny HTTP helper
# --------------------------------------------------------------------------
def _req(method, url, headers=None, data=None, timeout=HTTP_TIMEOUT, follow=True):
    req = urllib.request.Request(url, data=data, headers=headers or {}, method=method)
    try:
        with urllib.request.urlopen(req, timeout=timeout) as r:
            return r.status, r.read().decode("utf-8", "replace"), dict(r.headers)
    except urllib.error.HTTPError as e:
        return e.code, e.read().decode("utf-8", "replace"), dict(e.headers or {})
    except Exception as e:
        return -1, str(e), {}


def _api(method, path, cfg, body=None, timeout=90):
    url = "https://%s/api/v0/user/%s/%s" % (PA_HOST, cfg["username"], path)
    headers = {"Authorization": "Token %s" % cfg["token"]}
    data = None
    if body is not None:
        data = json.dumps(body).encode("utf-8")
        headers["Content-Type"] = "application/json"
    return _req(method, url, headers, data, timeout=timeout)


# --------------------------------------------------------------------------
# 1. SELF-HEAL
# --------------------------------------------------------------------------
def webapp_state(cfg):
    status, text, _ = _api("GET", "webapps/%s/" % cfg["domain"], cfg)
    if status != 200:
        return None
    try:
        return json.loads(text)
    except Exception:
        return None


def site_alive(timeout=25):
    """True when the public site answers /healthz with 200."""
    status, _, _ = _req("GET", LIVE_URL,
                        {"User-Agent": "campusmail-pa-selfservice"}, timeout=timeout)
    return status == 200


def reload_webapp(cfg):
    """POST the reload. PA's reload call can take a long time to answer;
    treat 'server never answered' as inconclusive, not as failure."""
    status, text, _ = _api("POST", "webapps/%s/reload/" % cfg["domain"], cfg)
    return status in (200, 202, 204) or status == -1, status, text[:200]


def self_heal(cfg):
    """Re-enable a disabled webapp; reload an enabled-but-silent one.
    Returns a short status string for the run report."""
    state = webapp_state(cfg)
    if state is None:
        _log("selfservice_no_api", "could not read webapp config (token/host issue?)")
        return "no_api"
    if not state.get("enabled", False):
        _log("selfservice_reenable", "webapp was DISABLED - re-enabling now")
        _api("POST", "webapps/%s/enable/" % cfg["domain"], cfg)
        time.sleep(2)
        _api("POST", "webapps/%s/reload/" % cfg["domain"], cfg)
        _log("selfservice_reenabled", "webapp re-enabled + reloaded")
        return "reenabled"
    if site_alive():
        return "ok"
    # Enabled on PA's books but not serving: the 2026-12-06 failure mode
    # (uWSGI master dead, nginx has no upstream -> 502/hang, every request
    # fails, PA dashboard still says enabled). A reload restarts the whole
    # server stack; cheap and idempotent.
    _log("selfservice_dead_site", "site enabled but not answering /healthz - reloading")
    ok, status, body = reload_webapp(cfg)
    time.sleep(20)
    alive = site_alive()
    _log("selfservice_reload_done",
         "reload_http=%s alive_after=%s" % (status, alive))
    return "reloaded_alive" if alive else "reload_inconclusive"


# --------------------------------------------------------------------------
# 2. INTEGRITY  (deployed code must equal the pushed commit)
# --------------------------------------------------------------------------
def git_head():
    return subprocess.check_output(
        ["git", "rev-parse", "HEAD"], cwd=BASE, timeout=GIT_TIMEOUT,
        stderr=subprocess.DEVNULL).decode().strip()


def _current_branch():
    try:
        return subprocess.check_output(
            ["git", "rev-parse", "--abbrev-ref", "HEAD"], cwd=BASE,
            timeout=GIT_TIMEOUT, stderr=subprocess.DEVNULL).decode().strip() or "redesign"
    except Exception:
        return "redesign"


def git_status_porcelain():
    out = subprocess.check_output(
        ["git", "status", "--porcelain"], cwd=BASE, timeout=GIT_TIMEOUT,
        stderr=subprocess.DEVNULL).decode().strip()
    return [l for l in out.splitlines() if l.strip()]


def github_head(cfg, branch="redesign"):
    api = "https://api.github.com/repos/%s/commits/%s" % (cfg["github_repo"], branch)
    headers = {"Accept": "application/vnd.github+json",
               "User-Agent": "campusmail-pa-selfservice"}
    if cfg["github_token"]:
        headers["Authorization"] = "Bearer %s" % cfg["github_token"]
    status, text, _ = _req("GET", api, headers)
    if status != 200:
        return None
    try:
        return json.loads(text).get("sha")
    except Exception:
        return None


def check_integrity(cfg, pull=True):
    """Return (ok, detail). Pulls the pushed commit, then confirms the tree
    is clean. A dirty tree or a moving HEAD means someone hand-edited files
    on PA - we log it loudly (we do NOT force-reset live code, that is for
    a human)."""
    try:
        local_before = git_head()
    except Exception as e:
        _log("integrity_git_error", "rev-parse failed: %r" % e)
        return False, "git error"
    if pull:
        try:
            res = subprocess.run(
                ["git", "pull", "--ff-only", "origin", "redesign"], cwd=BASE,
                timeout=GIT_TIMEOUT, capture_output=True, text=True)
            _log("integrity_pull", (res.stdout or res.stderr or "").strip()[-200:])
        except Exception as e:
            _log("integrity_git_error", "pull failed: %r" % e)
            return False, "pull error"
    dirty = git_status_porcelain()
    remote = github_head(cfg)
    local = git_head()
    if dirty and remote:
        # If every dirty tracked file already matches the remote blob, the
        # tree was updated out-of-band (e.g. file upload) - reconcile the git
        # index without touching any content (reset --soft + checkout of the
        # remote tree is NOT safe here, so we just sync the index files).
        try:
            status = subprocess.run(
                ["git", "status", "--porcelain"], cwd=BASE, timeout=GIT_TIMEOUT,
                capture_output=True, text=True).stdout
            ok_all = True
            for line in status.splitlines():
                if not line.strip():
                    continue
                code, path = line[:2], line[3:].strip()
                if code == "??":
                    ok_all = False
                    continue
                blob = subprocess.run(
                    ["git", "ls-tree", remote, "--", path], cwd=BASE,
                    timeout=GIT_TIMEOUT, capture_output=True, text=True).stdout
                if not blob.strip():
                    ok_all = False
                    continue
                remote_hash = blob.split()[1]
                local_blob = subprocess.run(
                    ["git", "hash-object", path], cwd=BASE,
                    timeout=GIT_TIMEOUT, capture_output=True, text=True).stdout.strip()
                if remote_hash != local_blob:
                    ok_all = False
                    break
            if ok_all:
                _log("integrity_reconcile",
                     "dirty tree matches remote %s - re-pointing HEAD (no content change)" % remote[:10])
                subprocess.run(["git", "update-ref", "refs/heads/%s" % _current_branch(), remote],
                               cwd=BASE, timeout=GIT_TIMEOUT, check=False)
                subprocess.run(["git", "read-tree", remote], cwd=BASE,
                               timeout=GIT_TIMEOUT, check=False)
                local = git_head()
        except Exception as e:
            _log("integrity_reconcile_error", str(e)[:200])
    if dirty:
        _log("integrity_dirty_tree",
             "deployed tree has %d uncommitted change(s) after pull:\n%s"
             % (len(dirty), "\n".join(dirty[:10])))
        return False, "dirty tree"
    if remote and local and remote != local:
        _log("integrity_head_mismatch",
             "local HEAD %s != GitHub %s (branch redesign)" % (local[:10], remote[:10]))
        return False, "head mismatch"
    _log("integrity_ok", "HEAD %s == GitHub redesign%s" % (local[:10],
           "" if not remote else " " + remote[:10]))
    return True, "ok"


# --------------------------------------------------------------------------
# 3. BEST-BEFORE  (re-click "Run until 1 month from today")
# --------------------------------------------------------------------------
def _csrf_from(page):
    m = re.search(r'name="csrfmiddlewaretoken"\s+value="([^"]+)"', page, re.I)
    if not m:
        m = re.search(r'value="([^"]+)"\s+name="csrfmiddlewaretoken"', page, re.I)
    return html.unescape(m.group(1)) if m else None


def _cookie_header(headers):
    """urllib collapses repeat Set-Cookie headers; recover them if present
    as a list (http.client) or comma-join (dict)."""
    raw = headers.get("Set-Cookie")
    if not raw:
        return ""
    if isinstance(raw, (list, tuple)):
        return "; ".join(x.split(";")[0] for x in raw)
    out = []
    for part in str(raw).split(","):
        first = part.split(";", 1)[0].strip()
        if "=" in first:
            out.append(first)
    return "; ".join(out)


def extend_best_before(cfg):
    """Headless: log in, GET the webapp page for a fresh CSRF, POST the
    /extend form ("Run until 1 month from today"). Returns (ok, new_expiry)."""
    if not (cfg["email"] and cfg["password"]):
        _log("extend_skipped",
             "PA_EMAIL / PA_PASSWORD not configured - best-before NOT auto-extended")
        return False, "no_creds"
    try:
        hdrs = {"User-Agent": "campusmail-pa-selfservice"}
        # 1) GET the login page first to seed the CSRF cookie (Django
        #    sets csrftoken on the GET and validates it on the POST)
        st0, page0, h0 = _req("GET", "https://%s/accounts/login/" % PA_HOST, hdrs)
        cookie = _cookie_header(h0)
        csrf = _csrf_from(page0)
        body = urllib.parse.urlencode({
            "login": cfg["email"], "password": cfg["password"],
            "csrfmiddlewaretoken": csrf or "",
        }).encode()
        st1, page1, h1 = _req("POST", "https://%s/accounts/login/" % PA_HOST,
                              dict(hdrs, **{"Content-Type": "application/x-www-form-urlencoded",
                                            "Referer": "https://%s/accounts/login/" % PA_HOST,
                                            "Cookie": cookie}), body)
        if st1 not in (301, 302, 303):
            raise RuntimeError("login failed status=%s" % st1)
        cookie2 = _cookie_header(h1)
        if cookie2:
            cookie = cookie2 if not cookie else cookie + "; " + cookie2
        # follow to the webapps page to get a fresh page CSRF + session cookie
        follow = h1.get("Location", "https://%s/user/%s/webapps/" % (PA_HOST, cfg["username"]))
        if not follow.startswith("http"):
            follow = "https://%s" % PA_HOST + follow
        st2, page2, h2 = _req("GET", follow,
                              dict(hdrs, **{"Referer": "https://%s/accounts/login/" % PA_HOST,
                                            "Cookie": cookie}))
        csrf2 = _csrf_from(page2) or csrf
        cookie3 = _cookie_header(h2)
        if cookie3:
            cookie = cookie3 if not cookie else cookie + "; " + cookie3
        # 2) POST the extend form
        ext_url = "https://%s/user/%s/webapps/%s/extend" % (PA_HOST, cfg["username"], cfg["domain"])
        ext_body = urllib.parse.urlencode({
            "csrfmiddlewaretoken": csrf2 or "",
            "extend": "Run until 1 month from today",
        }).encode()
        st3, page3, _ = _req("POST", ext_url,
                             dict(hdrs, **{"Content-Type": "application/x-www-form-urlencoded",
                                           "Referer": follow, "Cookie": cookie}), ext_body)
        # 3) confirm via the API (authoritative)
        time.sleep(1.5)
        state = webapp_state(cfg)
        expiry = state.get("expiry") if state else None
        ok = st3 in (200, 301, 302, 303) and expiry is not None
        _log("extend_attempt", "form_status=%s new_expiry=%s" % (st3, expiry))
        return ok, expiry or "unknown"
    except Exception as e:
        _log("extend_error", str(e)[:200])
        return False, str(e)[:200]


# --------------------------------------------------------------------------
# entrypoint
# --------------------------------------------------------------------------
def main():
    cfg = get_config()
    results = {}
    try:
        head_before = git_head()
    except Exception:
        head_before = None
    # 1) keep the site up (self-heal)
    results["self_heal"] = self_heal(cfg)
    # 2) code integrity (+ pull)
    ok, detail = check_integrity(cfg, pull=True)
    results["integrity"] = "ok" if ok else detail
    # 2b) if the pull landed new code, reload the webapp so the running
    #     worker picks it up (the pull only happens in THIS process, so a
    #     reload is what actually deploys it).
    try:
        if head_before and git_head() != head_before:
            _log("deploy_reload", "HEAD moved %s -> %s: reloading webapp"
                 % (head_before[:10], git_head()[:10]))
            time.sleep(5)  # let the worker's open connections drain
            reload_webapp(cfg)
            results["deploy_reload"] = True
    except Exception as e:
        _log("deploy_reload_error", str(e)[:200])
    # 3) best-before
    state = webapp_state(cfg)
    expiry = state.get("expiry") if state else None
    if expiry:
        try:
            exp_dt = datetime.datetime.strptime(expiry, "%Y-%m-%d")
        except Exception:
            exp_dt = None
        days_left = (exp_dt - datetime.datetime.utcnow()).days if exp_dt else None
        results["best_before"] = {"expiry": expiry, "days_left": days_left}
        if days_left is not None and days_left <= BEST_BEFORE_WINDOW_DAYS:
            ok, new_exp = extend_best_before(cfg)
            results["best_before"]["extended"] = ok
            results["best_before"]["new_expiry"] = new_exp
    else:
        results["best_before"] = "no expiry in api"
    report = {"ok": True, "ran_at": time.strftime("%Y-%m-%d %H:%M:%S"),
              "results": results}
    print(json.dumps(report, indent=2))
    try:
        with open(os.path.join(BASE, "pa_selfservice_last.json"), "w") as f:
            json.dump(report, f, indent=2)
    except Exception:
        pass
    return 0


if __name__ == "__main__":
    sys.exit(main())
