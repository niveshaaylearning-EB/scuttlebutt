"""Automatic discovery of expos / conferences in India from public event listings."""
import html
import json
import logging
import re
import threading
import time
from datetime import date, datetime, timedelta
from urllib.parse import urljoin

import httpx
from bs4 import BeautifulSoup
from sqlalchemy import select

from . import config
from .db import session_scope
from .models import Event, EventSource, Setting, now
from .utils import canonical_state, is_listing_url, norm_key, parse_date_range, state_from_city, to_date

log = logging.getLogger("sbportal.events")

_CITIES = ["new-delhi", "mumbai", "bangalore", "chennai", "hyderabad", "ahmedabad", "kolkata",
           "gurgaon", "noida", "jaipur", "surat", "chandigarh", "kochi", "indore", "lucknow", "coimbatore"]

DEFAULT_SOURCES = (
    [("India Expo Mart (Greater Noida)", "https://indiaexpomart.com/events/", "jsonld"),
     ("TradeIndia - upcoming trade shows", "https://www.tradeindia.com/tradeshows/", "tradeindia")]
    + [(f"AllEvents - {c.replace('-', ' ').title()} exhibitions", f"https://allevents.in/{c}/exhibitions", "jsonld")
       for c in _CITIES]
    + [(f"AllEvents - {c.replace('-', ' ').title()} business", f"https://allevents.in/{c}/business", "jsonld")
       for c in _CITIES[:8]]
)


def ensure_default_sources(db):
    if db.scalar(select(EventSource.id).limit(1)):
        return
    for name, url, parser in DEFAULT_SOURCES:
        db.add(EventSource(name=name, url=url, parser=parser, enabled=True))


def get_setting(db, key, default=None):
    s = db.get(Setting, key)
    return s.value if s and s.value is not None else default


def set_setting(db, key, value):
    s = db.get(Setting, key)
    if s:
        s.value = value
    else:
        db.add(Setting(key=key, value=value))


def exclude_keywords(db) -> list[str]:
    raw = get_setting(db, "event_exclude_keywords")
    if raw is None:
        return list(config.DEFAULT_EXCLUDE_KEYWORDS)
    return [k.strip().lower() for k in raw.splitlines() if k.strip()]


def match_exclusion(name: str, keywords: list[str]) -> str | None:
    low = f" {name.lower()} "
    for k in keywords:
        if re.search(rf"(?<![a-z]){re.escape(k.strip())}(?![a-z])", low):
            return k.strip()
    return None


# ------------------------------------------------------------------ parsers

def _ld_events(html: str) -> list[dict]:
    soup = BeautifulSoup(html, "html.parser")
    found = []
    for s in soup.find_all("script", type="application/ld+json"):
        txt = s.string or s.get_text() or ""
        try:
            data = json.loads(txt)
        except ValueError:
            try:
                data = json.loads(re.sub(r"[\x00-\x1f]", " ", txt))
            except ValueError:
                continue
        stack = [data]
        while stack:
            x = stack.pop()
            if isinstance(x, list):
                stack.extend(x)
            elif isinstance(x, dict):
                t = x.get("@type")
                types = t if isinstance(t, list) else [t]
                if any(isinstance(tt, str) and tt.endswith("Event") for tt in types):
                    found.append(x)
                for k in ("@graph", "itemListElement", "item", "subEvent"):
                    if k in x:
                        stack.append(x[k])
    return found


def _first(v):
    if isinstance(v, list):
        return v[0] if v else None
    return v


def _from_ld(x: dict, base_url: str, source: str) -> dict | None:
    name = x.get("name") or (_first(x.get("organizer")) or {}).get("name")
    if not name:
        return None
    start = to_date((x.get("startDate") or "")[:10])
    end = to_date((x.get("endDate") or "")[:10]) or start
    loc = _first(x.get("location")) or {}
    venue = loc.get("name") if isinstance(loc, dict) else str(loc)
    addr = loc.get("address") if isinstance(loc, dict) else None
    city = state = None
    if isinstance(addr, dict):
        city = addr.get("addressLocality")
        state = canonical_state(addr.get("addressRegion"))
    elif isinstance(addr, str) and addr:
        venue = f"{venue}, {addr}" if venue else addr
    offers = _first(x.get("offers")) or {}
    url = x.get("url") or (offers.get("url") if isinstance(offers, dict) else None) or base_url
    org = _first(x.get("organizer"))
    organiser = org.get("name") if isinstance(org, dict) else None
    if organiser == name:
        organiser = None
    if "indiaexpomart" in base_url:
        city, state = city or "Greater Noida", state or "Uttar Pradesh"
        venue = venue or "India Expo Centre & Mart"
    return {"name": re.sub(r"\s+", " ", name).strip(), "start": start, "end": end, "venue": venue,
            "city": city, "state": state, "url": urljoin(base_url, url), "organiser": organiser, "source": source}


def _parse_tradeindia(html: str, base_url: str, source: str) -> list[dict]:
    soup = BeautifulSoup(html, "html.parser")
    nd = soup.find("script", id="__NEXT_DATA__")
    if not nd:
        return []
    data = json.loads(nd.string)
    lists = []

    def walk(x, depth=0):
        if depth > 12:
            return
        if isinstance(x, dict):
            for v in x.values():
                walk(v, depth + 1)
        elif isinstance(x, list):
            if x and isinstance(x[0], dict) and "fair_name" in x[0]:
                lists.append(x)
            for v in x:
                walk(v, depth + 1)
    walk(data)
    by_id: dict = {}
    for lst in lists:
        for f in lst:
            # only lists that say where the fair is - skips TradeIndia's own global participation list
            if (f.get("country_name") or "").strip().lower() != "india":
                continue
            cats = ", ".join(c.get("cat_name") or c.get("name") or "" for c in (f.get("categories") or [])
                             if isinstance(c, dict)).strip(", ") or None
            fid = f.get("fair_id")
            if fid in by_id:  # same fair in several lists: keep the richest record
                if cats and not by_id[fid]["industry"]:
                    by_id[fid]["industry"] = cats
                continue
            start, end = parse_date_range(f.get("date"))
            by_id[fid] = {"name": (f.get("fair_name") or "").strip(), "start": start, "end": end,
                          "venue": f.get("venue"), "city": f.get("city"), "state": None,
                          "url": urljoin("https://www.tradeindia.com", f.get("fair_url") or ""),
                          "organiser": None, "source": source, "date_text": f.get("date"), "industry": cats}
    return list(by_id.values())


def fetch_source(src: EventSource) -> list[dict]:
    r = httpx.get(src.url, headers={"User-Agent": config.BROWSER_UA, "Accept-Language": "en-IN,en"},
                  timeout=40, follow_redirects=True)
    r.raise_for_status()
    if src.parser == "tradeindia":
        return _parse_tradeindia(r.text, src.url, src.name)
    return [e for e in (_from_ld(x, src.url, src.name) for x in _ld_events(r.text)) if e]


# ------------------------------------------------------------------ storing

def event_key(name: str, start: date | None) -> str:
    n = norm_key(re.sub(r"\b20\d{2}\b", "", name or ""))[:60]
    return f"{n}|{start.isoformat() if start else ''}"


def _base_name(name: str) -> str:
    """'Gurgaon Property Expo 2026 — Explore…' -> 'Gurgaon Property Expo 2026' (same expo, different tagline)."""
    return re.split(r"\s+[—–|]\s+", name)[0]


def upsert_event(db, e: dict, keywords: list[str]) -> str:
    """Insert or enrich. Returns 'new', 'hidden', 'updated' or 'skip'."""
    if not e.get("name"):
        return "skip"
    for k in ("name", "venue", "organiser", "city"):
        if e.get(k):
            e[k] = re.sub(r"\s+", " ", html.unescape(str(e[k]))).strip()
    start = e.get("start")
    if start and (e.get("end") or start) < date.today():
        return "skip"
    key = event_key(e["name"], start)
    existing = db.scalar(select(Event).where(Event.source_key == key))
    if existing is None and start:
        # same event listed by two sources with slightly different names but same start/city
        # same event listed by another source / re-listed with a new tagline within a week
        cands = db.scalars(select(Event).where(Event.start_date >= start - timedelta(days=7),
                                               Event.start_date <= start + timedelta(days=7))).all()
        nk = norm_key(_base_name(e["name"]))[:25]
        for c in cands:
            ck = norm_key(_base_name(c.name))[:25]
            same_day = c.start_date == start and nk and ck and (nk in norm_key(c.name) or ck in norm_key(e["name"]))
            same_prefix = len(nk) >= 20 and nk[:20] == ck[:20]
            if same_day or same_prefix:
                existing = c
                break
    if existing:
        changed = False
        link_attr = "source_url" if is_listing_url(e.get("url")) else "url"
        for attr, val in (("venue", e.get("venue")), ("city", e.get("city")), (link_attr, e.get("url")),
                          ("organiser", e.get("organiser")), ("end_date", e.get("end")),
                          ("industry", e.get("industry"))):
            if val and not getattr(existing, attr):
                setattr(existing, attr, val)
                changed = True
        return "updated" if changed else "skip"
    hit = match_exclusion(e["name"], keywords)
    city = (e.get("city") or "").strip() or None
    ev = Event(
        name=e["name"][:300], industry=e.get("industry"), start_date=start, end_date=e.get("end") or start,
        date_text=e.get("date_text"), venue=(e.get("venue") or None), city=city,
        state=e.get("state") or state_from_city(city), url=e.get("url"), organiser=e.get("organiser"),
        source=e.get("source"), source_key=key, event_type=guess_event_type(e["name"]),
        status="Auto-hidden" if hit else "To review", hidden_reason=f"keyword: {hit}" if hit else None,
    )
    db.add(ev)
    return "hidden" if hit else "new"


def guess_event_type(name: str) -> str:
    n = name.lower()
    if re.search(r"broker|investor conference|investor conf", n):
        return "Broker conference"
    if re.search(r"investor|ipo|analyst meet", n):
        return "Investor meet"
    if re.search(r"\bagm\b|annual general", n):
        return "AGM"
    if re.search(r"summit|conference|conclave|forum|congress|symposium|convention|week\b", n):
        return "Conference / Summit"
    if re.search(r"expo|exhibition|fair|show|mart", n):
        return "Expo / Trade fair"
    return "Other"


_fetch_lock = threading.Lock()
fetch_progress = {"running": False, "last_summary": "", "last_run": None}


def run_fetch(source_ids: list[int] | None = None) -> dict:
    if not _fetch_lock.acquire(blocking=False):
        return {"error": "A fetch is already running"}
    fetch_progress["running"] = True
    totals = {"new": 0, "hidden": 0, "updated": 0, "errors": 0, "sources": 0}
    try:
        with session_scope() as db:
            q = select(EventSource).where(EventSource.enabled.is_(True))
            if source_ids:
                q = select(EventSource).where(EventSource.id.in_(source_ids))
            sources = db.scalars(q).all()
            for s in sources:
                db.expunge(s)
        for src in sources:
            totals["sources"] += 1
            status = ""
            try:
                items = fetch_source(src)
                counts = {"new": 0, "hidden": 0, "updated": 0, "skip": 0}
                with session_scope() as db:
                    kws = exclude_keywords(db)
                    for it in items:
                        counts[upsert_event(db, it, kws)] += 1
                        db.flush()
                for k in ("new", "hidden", "updated"):
                    totals[k] += counts[k]
                status = f"OK - {len(items)} listed, {counts['new']} new, {counts['hidden']} auto-hidden"
            except Exception as e:
                totals["errors"] += 1
                status = f"Error: {str(e)[:200]}"
                log.warning("event source %s failed: %s", src.name, e)
            with session_scope() as db:
                s = db.get(EventSource, src.id)
                s.last_run_at = now()
                s.last_status = status
            time.sleep(1.0)  # be polite to the sites
        summary = (f"{totals['new']} new events, {totals['hidden']} auto-hidden, "
                   f"{totals['updated']} updated from {totals['sources']} sources ({totals['errors']} errors)")
        with session_scope() as db:
            set_setting(db, "events_last_fetch", datetime.now().isoformat(timespec="seconds"))
            set_setting(db, "events_last_summary", summary)
        fetch_progress["last_summary"] = summary
        fetch_progress["last_run"] = datetime.now()
        from . import events_enrich
        events_enrich.recheck_after(30)
        events_enrich.start()  # find the new events' own websites, descriptions and sectors
        return totals
    finally:
        fetch_progress["running"] = False
        _fetch_lock.release()


def start_fetch_thread(source_ids=None):
    t = threading.Thread(target=run_fetch, args=(source_ids,), name="event-fetch", daemon=True)
    t.start()


def _daily_loop():
    time.sleep(20)
    while True:
        try:
            with session_scope() as db:
                last = get_setting(db, "events_last_fetch")
            due = True
            if last:
                due = datetime.fromisoformat(last) < datetime.now() - timedelta(hours=24)
            if due:
                run_fetch()
        except Exception:
            log.exception("daily event fetch failed")
        time.sleep(3600)


def start_daily_fetcher():
    threading.Thread(target=_daily_loop, name="event-daily", daemon=True).start()
