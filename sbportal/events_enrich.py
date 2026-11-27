"""Fill in each upcoming event's own website, description and sectors, in the background.

Listing sites (AllEvents, TradeIndia...) only link to their own page. For those events we read the listing
page (TradeIndia gives the organiser's website and categories; AllEvents gives a description), then search
Bing for the event's own site. Only empty fields are filled; anything a person typed is left alone. If no
official site turns up, the listing page stays as the fallback link.
"""
import base64
import html as htmlmod
import json
import logging
import re
import threading
import time
from datetime import date, timedelta
from urllib.parse import parse_qs, urlparse

import httpx
from bs4 import BeautifulSoup
from sqlalchemy import func, or_, select

from . import config
from .db import session_scope
from .models import Event, guess_sectors, now
from .utils import is_listing_url, norm_key

log = logging.getLogger("sbportal.events_enrich")

progress = {"running": False, "done": 0, "total": 0, "found": 0}
_lock = threading.Lock()

# words that say nothing about which event it is
GENERIC = {
    "expo", "exhibition", "exhibitions", "india", "indian", "international", "intl", "fair", "fairs", "trade", "show",
    "shows", "summit", "conference", "conclave", "congress", "forum", "edition", "annual", "global", "world", "national",
    "week", "mega", "festival", "fest", "event", "events", "b2b", "the", "and", "of", "for", "in", "on", "at", "to",
    "a", "an", "with", "by", "new", "awards", "award", "meet", "asia", "south", "north", "east", "west", "central",
    "chennai", "mumbai", "delhi", "new delhi", "bengaluru", "bangalore", "hyderabad", "kolkata", "pune", "ahmedabad",
    "noida", "greater", "jaipur", "lucknow", "indore", "surat", "coimbatore", "chandigarh", "gurugram", "gurgaon",
    "kochi", "goa", "nagpur", "vadodara", "rajkot", "ludhiana", "bhubaneswar", "patna", "raipur", "visakhapatnam",
    "th", "st", "nd", "rd", "edition", "series", "tickets", "free", "pass", "visitor", "registration",
}


def _tokens(name: str) -> list[str]:
    name = re.sub(r"\(.*?\)|\b(19|20)\d{2}\b|\b\d+(st|nd|rd|th)?\b", " ", name.lower())
    return [w for w in re.findall(r"[a-z][a-z0-9&]+", name)]


def _session() -> httpx.Client:
    c = httpx.Client(headers={"User-Agent": config.BROWSER_UA, "Accept-Language": "en-IN,en;q=0.9",
                              "Accept": "text/html,application/xhtml+xml"}, timeout=25, follow_redirects=True)
    try:
        c.get("https://www.bing.com/")  # Bing serves real results only to a session that has its cookies
    except Exception:
        pass
    return c


def bing_results(c: httpx.Client, query: str) -> list[tuple[str, str]]:
    r = c.get("https://www.bing.com/search", params={"q": query, "form": "QBLH"})
    out = []
    for a in BeautifulSoup(r.text, "html.parser").select("li.b_algo h2 a"):
        href = a.get("href") or ""
        u = parse_qs(urlparse(href).query).get("u", [""])[0]
        if u.startswith("a1"):  # bing.com/ck/a?...&u=a1<base64 of the real address>
            try:
                href = base64.urlsafe_b64decode(u[2:] + "=" * (-len(u[2:]) % 4)).decode("utf-8", "replace")
            except ValueError:
                continue
        if href.startswith("http"):
            out.append((href, a.get_text(" ", strip=True)))
    return out


def short_name(name: str) -> str:
    """'Gurgaon Property Expo – Investing Under ₹5 Crore?' -> 'Gurgaon Property Expo' (drop taglines)."""
    return re.sub(r"\s+[-|–—:]\s*.*$|\s*[|–—].*$", "", name).strip() or name


def pick_official(name: str, results: list[tuple[str, str]]) -> str | None:
    """The result whose web address carries the event's name: e.g. chipconindiaexpo.com for 'Chipcon India 2027'.
    At least half of the name's distinctive words must be in the address, so a wrong site is rarely picked."""
    words = _tokens(short_name(name))
    distinct = [w for w in words if w not in GENERIC and len(w) >= 3]
    acronym = "".join(w[0] for w in words if w not in {"the", "and", "of", "for", "in", "on", "at", "&"})
    best, best_score = None, 0.0
    for url, _title in results:
        if is_listing_url(url):
            continue
        host = urlparse(url).netloc.lower().split(":")[0].removeprefix("www.")
        label = norm_key(re.sub(r"\.(co|org|gov|net|ac|edu)\.in$|\.[a-z]{2,10}$", "", host))
        hits = [w for w in distinct if norm_key(w) in label]
        score = 0.0
        if hits:
            score = len(hits) / len(distinct) + 0.1 * sum(1 for w in words if norm_key(w) in label) / len(words)
        elif len(acronym) >= 3 and label.startswith(acronym):
            score = 0.5
        if score > best_score:
            u = urlparse(url)
            best, best_score = f"{u.scheme}://{u.netloc}/", score
    return best if best_score >= 0.5 else None


def _clean_html(s: str | None) -> str | None:
    if not s:
        return None
    text = BeautifulSoup(htmlmod.unescape(s), "html.parser").get_text(" ", strip=True)
    text = re.sub(r"\s+", " ", text).strip()
    return text or None


def read_listing(c: httpx.Client, url: str) -> dict:
    """What a listing page says about the event: its own website, categories, description, exhibitor profile."""
    out: dict = {}
    try:
        r = c.get(url)
    except Exception:
        return out
    if r.status_code != 200:
        return out
    soup = BeautifulSoup(r.text, "html.parser")
    nd = soup.find("script", id="__NEXT_DATA__")
    if "tradeindia.com" in url and nd and nd.string:
        txt = nd.string
        m = re.search(r'"fair_website"\s*:\s*"([^"]+)"', txt)
        if m and m.group(1).startswith("http"):
            out["website"] = m.group(1).replace("\\/", "/")
        m = re.search(r'"categories"\s*:\s*(\[[^\]]*\])', txt)
        if m:
            try:
                cats = [x.get("name") for x in json.loads(m.group(1)) if isinstance(x, dict) and x.get("name")]
                out["industry"] = ", ".join(dict.fromkeys(cats)) or None
            except ValueError:
                pass
        for key, field in (("fair_description", "description"), ("fair_exhibitor_profile", "profile")):
            m = re.search(rf'"{key}"\s*:\s*"((?:[^"\\]|\\.)*)"', txt)
            if m:
                try:
                    out[field] = _clean_html(json.loads(f'"{m.group(1)}"'))
                except ValueError:
                    pass
    for s in soup.find_all("script", type="application/ld+json"):
        try:
            data = json.loads(s.string or "")
        except ValueError:
            continue
        for x in data if isinstance(data, list) else [data]:
            if isinstance(x, dict) and str(x.get("@type", "")).endswith("Event") and x.get("description"):
                out.setdefault("description", _clean_html(str(x["description"])))
    if "allevents.in" in url:  # organisers sometimes put their own site in the description
        links = [a["href"] for a in soup.select("[class*=description] a[href^=http], .event-description-html a[href^=http]")]
        out["links"] = [(h, "") for h in links if not is_listing_url(h)]
    return out


def enrich_one(c: httpx.Client, event_id: int) -> bool:
    """Returns True when the event's own website was found."""
    with session_scope() as db:
        e = db.get(Event, event_id)
        name, city, start = e.name, e.city, e.start_date
        url, listing = e.url, e.source_url or (e.url if is_listing_url(e.url) else None)
    info = read_listing(c, listing) if listing else {}
    website = None if not url or is_listing_url(url) else url
    if not website and info.get("website") and not is_listing_url(info["website"]):
        website = info["website"]
    if not website and info.get("links"):
        website = pick_official(name, info["links"])
    if not website:
        year = start.year if start else date.today().year
        base = short_name(name)
        query = re.sub(r"\s+", " ", f"{base} {year if str(year) not in base else ''} {city or ''}").strip()
        try:
            website = pick_official(name, bing_results(c, query))
        except Exception as ex:
            log.info("search failed for %s: %s", name, ex)
    with session_scope() as db:
        e = db.get(Event, event_id)
        if e.url and is_listing_url(e.url):
            e.source_url, e.url = e.source_url or e.url, None
        if website and not e.url:
            e.url = website[:800]
        if info.get("industry") and not e.industry:
            e.industry = info["industry"][:200]
        if info.get("description") and not e.description:
            e.description = info["description"][:4000]
        if e.sectors is None or e.sectors.startswith("~"):  # refine the guess, never a person's pick
            from .sectors import classify, pack
            guess = pack(classify(e.industry, e.name, e.description, info.get("profile")))
            e.sectors = "~" + guess if guess else e.sectors
        e.website_checked_at = now()
    return bool(website)


def _due(db):
    """Upcoming, visible events not checked yet."""
    today = date.today()
    return db.scalars(select(Event.id).where(
        Event.website_checked_at.is_(None), Event.status.not_in(("Not relevant", "Auto-hidden")),
        or_(Event.end_date >= today, Event.start_date >= today, Event.start_date.is_(None)),
        or_(Event.url.is_(None), Event.source_url.is_not(None), Event.description.is_(None)))
        .order_by(Event.start_date.is_(None), Event.start_date)).all()


def run(limit: int | None = None) -> dict:
    if not _lock.acquire(blocking=False):
        return progress
    try:
        with session_scope() as db:
            ids = _due(db)[:limit] if limit else _due(db)
        progress.update(running=True, done=0, total=len(ids), found=0)
        if not ids:
            return progress
        c = _session()
        try:
            for i, eid in enumerate(ids):
                try:
                    if enrich_one(c, eid):
                        progress["found"] += 1
                except Exception:
                    log.exception("enriching event %s failed", eid)
                progress["done"] = i + 1
                time.sleep(2.5)  # gentle on Bing and the listing sites
        finally:
            c.close()
        log.info("event websites: %s of %s found", progress["found"], progress["total"])
        return progress
    finally:
        progress["running"] = False
        _lock.release()


def start(limit: int | None = None, delay: float = 0):
    def go():
        time.sleep(delay)
        run(limit)
    threading.Thread(target=go, name="event-enrich", daemon=True).start()


def tidy_existing(db) -> dict:
    """Startup, only fills blanks: listing links move to source_url; events with no sectors get a guess."""
    moved = guessed = 0
    for e in db.scalars(select(Event).where(Event.url.is_not(None), Event.source_url.is_(None))):
        if is_listing_url(e.url):
            e.source_url, e.url = e.url, None
            moved += 1
    for e in db.scalars(select(Event).where(Event.sectors.is_(None))):
        g = guess_sectors(e)
        if g:
            e.sectors = g
            guessed += 1
    return {"moved": moved, "guessed": guessed}


def recheck_after(days: int = 30):
    """Events checked long ago without a website get another try (sites often appear closer to the date)."""
    with session_scope() as db:
        cutoff = now() - timedelta(days=days)
        for e in db.scalars(select(Event).where(Event.url.is_(None), Event.website_checked_at < cutoff,
                                                func.coalesce(Event.end_date, Event.start_date) >= date.today())):
            e.website_checked_at = None
