"""Manners for every request the portal makes to an outside website (share prices, results, news, Vahan, store
pages, Google Trends…), so no site takes the office's internet address for a bot and blocks it. A colleague's
address was blocked for good by NSE / BSE after repeated fetches (Rohit, 27 Nov 2026).

* NSE and BSE are never called at all: prices come from Yahoo Finance, results and filings from Screener.
* One request at a time per site, with a pause between them (2-3 seconds for Yahoo, Screener, Vahan, Google, Bing).
* A daily ceiling per site; past it the site is left alone until the next day.
* A "slow down" answer (429 Too Many Requests, 403 Forbidden, 503 Unavailable) pauses that site: 30 minutes the
  first time, doubling each time it happens again, up to a day, or longer if the site asks (Retry-After).
  Pauses are kept in a file on this computer, so a restart doesn't undo them (the limits are per internet address,
  so each computer running the portal keeps its own).
Our own services that work with a key (the WhatsApp gateway, OpenRouter, Microsoft and Google APIs) aren't limited.

Every httpx request goes through httpx.HTTPTransport, so wrapping that once here covers every module.
"""
import json
import logging
import random
import threading
import time
from datetime import date, datetime, timedelta
from email.utils import parsedate_to_datetime

import httpx

from . import config

log = logging.getLogger("sbportal.polite")

NEVER = {"nseindia.com", "bseindia.com"}
GAP = {"yahoo.com": 2.0, "screener.in": 3.0, "parivahan.gov.in": 2.0, "google.com": 3.0, "bing.com": 2.0,
       "duckduckgo.com": 2.0}  # seconds between two requests to the site
DEFAULT_GAP = 1.0
DAILY = {"yahoo.com": 2500, "screener.in": 1000}  # requests a day
DEFAULT_DAILY = 1500
SLOW_DOWN = {403, 429, 503}
FIRST_PAUSE, LONGEST_PAUSE = timedelta(minutes=30), timedelta(hours=24)
_KEYED = ("openrouter.ai", "graph.microsoft.com", "login.microsoftonline.com", "googleapis.com", "accounts.google.com",
          "doubletick.io", "zoho.in", "zoho.com", "zeptomail.in", "zeptomail.com")
_FILE = config.DATA_DIR / "outside_sites.json"


class Refused(RuntimeError):
    """Not sent at all (a site never called, paused, or at its ceiling for the day)."""


_lock = threading.Lock()
_site_locks: dict[str, threading.Lock] = {}
_last: dict[str, float] = {}  # site -> when its last request ended (monotonic clock)
_state = {"day": "", "count": {}, "paused": {}, "strikes": {}, "last": {}}
_saved = {"at": 0.0}


def _load():
    try:
        _state.update(json.loads(_FILE.read_text()))
    except (OSError, ValueError):
        pass


def _save(force: bool = False):
    if not force and time.time() - _saved["at"] < 60:
        return
    _saved["at"] = time.time()
    try:
        _FILE.write_text(json.dumps(_state, indent=1))
    except OSError as e:
        log.warning("couldn't save %s: %s", _FILE, e)


def site(host: str) -> str:
    """'query1.finance.yahoo.com' -> 'yahoo.com', 'vahan.parivahan.gov.in' -> 'parivahan.gov.in'."""
    host = (host or "").lower().rstrip(".")
    parts = host.split(".")
    if host.replace(".", "").isdigit() or len(parts) < 3:
        return host
    if len(parts[-1]) == 2 and parts[-2] in ("co", "gov", "nic", "org", "net", "ac", "com", "edu", "res", "ind"):
        return ".".join(parts[-3:])
    return ".".join(parts[-2:])


def _exempt(host: str) -> bool:
    host = (host or "").lower()
    own = httpx.URL(config.EVOLUTION_API_URL).host if config.EVOLUTION_API_URL else None
    return host in ("localhost", "127.0.0.1", "::1", "testserver") or host == own \
        or any(host == k or host.endswith("." + k) for k in _KEYED)


def _new_day():
    today = date.today().isoformat()
    if _state["day"] != today:
        _state.update(day=today, count={})


def _paused_until(s: str) -> datetime | None:
    until = _state["paused"].get(s)
    if until and datetime.fromisoformat(until) > datetime.now():
        return datetime.fromisoformat(until)
    return None


def _check(s: str):
    if s in NEVER:
        raise Refused(f"{s} is never fetched: it blocks addresses that read it often")
    until = _paused_until(s)
    if until:
        raise Refused(f"{s} is paused until {until:%d %b %H:%M}: it asked us to slow down")
    if _state["count"].get(s, 0) >= DAILY.get(s, DEFAULT_DAILY):
        raise Refused(f"{s} has had its {DAILY.get(s, DEFAULT_DAILY)} requests for today")


def _retry_after(r: httpx.Response) -> timedelta:
    v = (r.headers.get("retry-after") or "").strip()
    try:
        return timedelta(seconds=int(v))
    except ValueError:
        pass
    try:
        return parsedate_to_datetime(v).astimezone().replace(tzinfo=None) - datetime.now()
    except (TypeError, ValueError, IndexError):
        return timedelta(0)


def _strike(s: str, r: httpx.Response):
    n = _state["strikes"].get(s, 0) + 1
    pause = min(LONGEST_PAUSE, FIRST_PAUSE * 2 ** (n - 1))
    pause = max(pause, min(_retry_after(r), timedelta(days=3)))
    _state["strikes"][s] = n
    _state["paused"][s] = (datetime.now() + pause).replace(microsecond=0).isoformat()
    log.warning("%s answered %s: leaving it alone for %s", s, r.status_code, pause)
    _save(force=True)


_send = httpx.HTTPTransport.handle_request


def _handle(self, request: httpx.Request) -> httpx.Response:
    host = request.url.host
    if _exempt(host):
        return _send(self, request)
    s = site(host)
    with _lock:
        _new_day()
        _check(s)
        site_lock = _site_locks.setdefault(s, threading.Lock())
    with site_lock:  # one request at a time per site
        with _lock:
            _check(s)  # paused by another thread meanwhile
        gap = GAP.get(s, DEFAULT_GAP) * (1 + random.random() / 2)
        wait = _last.get(s, 0) + gap - time.monotonic()
        if wait > 0:
            time.sleep(wait)
        try:
            r = _send(self, request)
        finally:
            _last[s] = time.monotonic()
            with _lock:
                _new_day()
                _state["count"][s] = _state["count"].get(s, 0) + 1
    with _lock:
        _state["last"][s] = {"at": datetime.now().replace(microsecond=0).isoformat(), "status": r.status_code}
        if r.status_code in SLOW_DOWN:
            _strike(s, r)
        elif r.status_code < 400 and _state["strikes"].pop(s, None):
            _save(force=True)
        else:
            _save()
    return r


def report() -> list[dict]:
    """Admin > Outside websites: each site read today (or paused), busiest first."""
    with _lock:
        _new_day()
        sites = set(_state["count"]) | {s for s in _state["paused"] if _paused_until(s)}
        rows = [{"site": s, "today": _state["count"].get(s, 0), "ceiling": DAILY.get(s, DEFAULT_DAILY),
                 "gap": GAP.get(s, DEFAULT_GAP), "paused_until": _paused_until(s),
                 "last": (_state["last"].get(s) or {}).get("status"),
                 "last_at": (_state["last"].get(s) or {}).get("at")} for s in sites]
    return sorted(rows, key=lambda r: (r["paused_until"] is None, -r["today"]))


def resume(s: str):
    """Admin: lift a pause by hand."""
    with _lock:
        _state["paused"].pop(s, None)
        _state["strikes"].pop(s, None)
        _save(force=True)


_load()
httpx.HTTPTransport.handle_request = _handle
