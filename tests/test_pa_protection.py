"""PA free-tier protection - regression test for the 2026-12-04 incident:
a Gmail 403 (rateLimitExceeded) storm burned the shared daily CPU quota and
the public site 502'd for 16.5 h. The guards:
  1. GmailBreaker - a 403/429 stands ALL Gmail polling down for 30 min,
     with no tight retry loop (googleapiclient retries must be 0).
  2. CPU budget - once the process burned its share of the daily quota,
     polling pauses until the next UTC day (when PA resets the quota).
  3. Socket timeouts on every Gmail call + watchdog in app.py (last resort).
"""
import threading
import time
from datetime import datetime, timedelta

import pytest

import app as appmod
import db
import gmail_client


@pytest.fixture(autouse=True)
def _clean_breaker():
    gmail_client.GmailBreaker.reset()
    db.set_setting("cpu_budget_day", "")
    yield
    gmail_client.GmailBreaker.reset()


def _fake_opener_thread(start_ts):
    t = threading.Thread(target=lambda: time.sleep(30), daemon=True)
    t._start_ts = start_ts
    t.start()
    return t


def test_saturation_guard_raises_while_threads_stuck(tenant):
    """5 FRESH openers stuck -> saturated error (fast fail), and the bricked
    counter climbs so the watchdog can opt the worker out."""
    db._failed_opens = 0
    fakes = [_fake_opener_thread(time.time()) for _ in range(5)]
    db._open_threads[:] = list(fakes)
    try:
        with pytest.raises(TimeoutError, match="saturated"):
            db.conn()
        assert db._failed_opens == 1
        for _ in range(db.DB_BROKEN_THRESHOLD - 1):
            with pytest.raises(TimeoutError, match="saturated"):
                db.conn()
        assert db.db_bricked()
    finally:
        db._open_threads[:] = []
        db._failed_opens = 0


def test_saturation_guard_recovers_from_stale_threads(tenant):
    """A stall that outlives 3x CONNECT_TIMEOUT_S is stale: the guard prunes
    it and a fresh open succeeds - no reload needed (the 2026-12-06
    outage was 8 stale openers permanently bricking the worker)."""
    db._failed_opens = 0
    fakes = [_fake_opener_thread(time.time() - 3 * db.CONNECT_TIMEOUT_S - 5)
             for _ in range(5)]
    db._open_threads[:] = list(fakes)
    try:
        c = db.conn()
        c.close()
        assert db._failed_opens == 0
        assert not db.db_bricked()
        assert not [t for t in db._open_threads if t in fakes and t.is_alive()
                    and t._start_ts < time.time() - 3 * db.CONNECT_TIMEOUT_S]
    finally:
        db._open_threads[:] = []
        db._failed_opens = 0


def test_breaker_open_blocks_all_pollers(tenant, monkeypatch):
    """Once Gmail rate-limits us, ALL pollers stand down: zero API calls,
    zero retries, until the cooldown expires."""
    def _no_api(acct):
        raise AssertionError("no Gmail API call while the breaker is open")
    monkeypatch.setattr(gmail_client, "get_service", _no_api)
    gmail_client.GmailBreaker.note_rate_limited("rateLimitExceeded")
    assert not gmail_client.gmail_polling_allowed()
    assert gmail_client.check_replies(1, [(1, "mid", "rec@example.com")]) == {}
    st = gmail_client.GmailBreaker.state()
    assert st["cool_down_s"] > 1500 and "rate" in st["reason"]
    # app-level pollers skip too (no API, no crash)
    appmod.replies_tick()
    appmod.bounces_tick()
    appmod.reads_tick()


def test_rate_error_trips_breaker_once(tenant, monkeypatch):
    # a 403 from the API layer trips the breaker (message carries the reason)
    err = Exception('403 rateLimitExceeded: quota')
    gmail_client.gmail_error_hook(err)
    assert gmail_client.GmailBreaker.state()["cool_down_s"] > 1500
    # non-rate errors must NOT trip it
    gmail_client.GmailBreaker.reset()
    gmail_client.gmail_error_hook(Exception("invalid_grant"))
    assert gmail_client.GmailBreaker.state()["cool_down_s"] == 0


def test_no_silent_library_retries_and_hard_timeout(tenant, monkeypatch):
    """get_service must pass httplib2.Http(timeout=30) and num_retries=0:
    a stuck call dies in seconds and the library cannot amplify a rate-limit
    storm with its own retry loop."""
    import googleapiclient.discovery as disc
    import httplib2
    captured = {}

    class FakeHttp:
        def __init__(self, timeout=None, **kw):
            captured["timeout"] = timeout

    def fake_build(name, version, credentials=None, http=None, num_retries=1):
        captured["http"] = http
        captured["num_retries"] = num_retries
        return object()

    monkeypatch.setattr(httplib2, "Http", FakeHttp)
    monkeypatch.setattr(disc, "build", fake_build)
    monkeypatch.setattr(gmail_client, "_creds_from", lambda acct: object())
    gmail_client.get_service(1)
    assert captured["timeout"] == 30, "every Gmail call needs a hard socket timeout"
    assert captured["num_retries"] == 0, "no silent library retry loop"
    assert captured["http"] is not None


def test_cpu_budget_exhaustion_pauses_polling(tenant, monkeypatch):
    monkeypatch.setattr(gmail_client, "_ON_PA_HOST", True)
    # pretend the process already burned the daily budget this UTC day
    import resource
    used = resource.getrusage(resource.RUSAGE_SELF).ru_utime
    day = datetime.utcnow().strftime("%Y-%m-%d")
    db.set_setting("cpu_budget_day",
                   __import__("json").dumps({"day": day, "base": used - gmail_client.CPU_BUDGET_S - 5}))
    assert not gmail_client.gmail_polling_allowed()
    st = gmail_client.cpu_budget_status()
    assert st["exhausted"] and st["used_s"] > gmail_client.CPU_BUDGET_S
    # the breaker now holds until the next UTC midnight (quota reset)
    until = gmail_client._BK["until"]
    nxt = (datetime.utcnow().replace(hour=23, minute=59, second=50) + timedelta(days=1)).timestamp()
    assert nxt - until < 5
    # and the app pollers stand down
    monkeypatch.setattr(gmail_client, "get_service", lambda acct: (_ for _ in ()).throw(AssertionError("no API when budget exhausted")))
    appmod.replies_tick()
    appmod.bounces_tick()
    appmod.reads_tick()
    assert not gmail_client.gmail_polling_allowed()


def test_cpu_budget_unlimited_off_pa(tenant, monkeypatch):
    monkeypatch.setattr(gmail_client, "_ON_PA_HOST", False)
    st = gmail_client.cpu_budget_status()
    assert st["budget_s"] == 0.0 and not st["exhausted"]
    assert gmail_client.gmail_polling_allowed()


def test_watchdog_exits_when_deadline_exceeded(tenant, monkeypatch):
    """A tick still in flight past its deadline must force an exit so PA's
    uWSGI master can respawn the worker (self-heal in seconds)."""
    import os as _os
    def fake_exit(code):
        raise SystemExit(code)
    monkeypatch.setattr(_os, "_exit", fake_exit)
    appmod._TICK_WATCHDOG["deadline"] = time.time() - 1
    with pytest.raises(SystemExit) as e:
        appmod._check_tick_deadline()
    assert e.value.code == 73
    appmod._TICK_WATCHDOG["deadline"] = 0.0


def test_hung_tick_trips_watchdog(tenant, monkeypatch):
    """Integration: a tick that outlives its deadline is caught by the next
    watchdog pass (the background thread's exact code path) while it is
    still hanging."""
    import os as _os
    def fake_exit(code):
        raise SystemExit(code)
    monkeypatch.setattr(_os, "_exit", fake_exit)
    appmod.TICK_DEADLINE_S = 0.2
    monkeypatch.setattr(appmod, "scheduler_tick", lambda: time.sleep(1.0))
    t = threading.Thread(target=appmod._run_tick_with_deadline, daemon=True)
    t.start()
    time.sleep(0.35)  # tick is now hung and past its deadline
    with pytest.raises(SystemExit) as e:
        appmod._check_tick_deadline()
    assert e.value.code == 73
    t.join(5)
    assert not t.is_alive()
    appmod.TICK_DEADLINE_S = 120
    appmod._TICK_WATCHDOG["deadline"] = 0.0


def test_watchdog_ignores_fast_tick(tenant, monkeypatch):
    appmod.TICK_DEADLINE_S = 5
    monkeypatch.setattr(appmod, "scheduler_tick", lambda: None)
    appmod._run_tick_with_deadline()  # must not exit
    appmod._check_tick_deadline()
    appmod.TICK_DEADLINE_S = 120
    appmod._TICK_WATCHDOG["deadline"] = 0.0
