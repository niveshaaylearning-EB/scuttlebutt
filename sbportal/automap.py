"""Automatic mapping: when a company enters the ideas tracker (or is listed as a competitor), find its
website, read its store / dealer / distributor pages, and search maps - all in the background.
"""
import logging
import queue
import re
import threading
import time
from urllib.parse import urljoin, urlparse

import httpx
from bs4 import BeautifulSoup
from sqlalchemy import func, select

from . import config, geo
from .db import session_scope
from .models import Company, Project, now
from .store_pages import PageBlocked, read_store_site
from .utils import norm_key

log = logging.getLogger("sbportal.automap")

LINK_RE = re.compile(r"(?i)store|locator|outlet|boutique|showroom|dealer|distributor|where-?to-?buy|find-?us|"
                     r"our-?shops|retail-?partners|stockist|branches|network")
KIND_OF = [(re.compile(r"(?i)distribut"), "Distributor"), (re.compile(r"(?i)dealer|partner|stockist"), "Dealer")]
# e.g. "Ather/Ola/Simple" or "Construction Equip" are themes, not single companies
SKIP_IDEA = re.compile(r"/|\btheme\b|\bindustry\b|\bsector\b|\bequip\b|\bgensets\b|\bev 2w\b", re.I)

status: dict[int, dict] = {}  # company_id -> {"running": bool, "message": str}
_q: "queue.Queue[int]" = queue.Queue()
_worker: threading.Thread | None = None


def is_company_name(name: str) -> bool:
    return bool(name) and not SKIP_IDEA.search(name)


# ------------------------------------------------------------------ website discovery

def _ok_brand_page(r: httpx.Response, token: str) -> bool:
    host = urlparse(str(r.url)).netloc.lower()
    if r.status_code in (403, 429) and token in norm_key(host):
        return True  # bot-protected brand site (e.g. Shopify): the address itself is the match
    if r.status_code != 200 or len(r.text) < 500:
        return False
    title = (BeautifulSoup(r.text[:20000], "html.parser").title or "")
    title = title.get_text() if hasattr(title, "get_text") else ""
    return token in norm_key(host) or token in norm_key(title)


def find_website(name: str) -> str | None:
    import unicodedata
    ascii_name = unicodedata.normalize("NFKD", name).encode("ascii", "ignore").decode()
    base = re.sub(r"(?i)\b(ltd|limited|pvt|private|india|industries|the)\b\.?", "", ascii_name)
    slug = norm_key(base)
    if len(slug) < 3:
        return None
    hy = re.sub(r"[^a-z0-9]+", "-", base.lower()).strip("-")
    words = [w for w in re.split(r"\W+", base.lower()) if w]
    first = words[0] if len(words) > 1 and len(words[0]) >= 4 else None  # "Bgauss Auto" -> bgauss
    token = slug[:6]
    seen = set()
    for s in dict.fromkeys([x for x in (slug, hy, first) if x]):
        if s == first:
            token = first[:6]
        for tld in (".com", ".in", ".co.in", ".co", ".xyz", ".store"):
            for pre in ("https://www.", "https://"):
                url = f"{pre}{s}{tld}"
                if url in seen:
                    continue
                seen.add(url)
                try:
                    r = httpx.get(url, headers={"User-Agent": config.BROWSER_UA}, timeout=10, follow_redirects=True)
                except Exception:
                    continue
                if _ok_brand_page(r, token):
                    # a first-word guess ("bluebird.com" for "Bluebird Corner") must mention every word of the name
                    if s == first and not all(w in r.text.lower() for w in words):
                        continue
                    u = urlparse(str(r.url))
                    return f"{u.scheme}://{u.netloc}/"
    return None


def find_store_pages(website: str) -> list[tuple[str, str]]:
    try:
        r = httpx.get(website, headers={"User-Agent": config.BROWSER_UA}, timeout=20, follow_redirects=True)
    except Exception:
        return []
    if r.status_code != 200:
        return []
    root = urlparse(str(r.url)).netloc.split(":")[0].removeprefix("www.")
    soup = BeautifulSoup(r.text, "html.parser")
    found: dict[str, str] = {}
    for a in soup.find_all("a", href=True):
        href, text = a["href"], a.get_text(" ", strip=True)
        if not (LINK_RE.search(href) or LINK_RE.search(text)):
            continue
        url = urljoin(str(r.url), href).split("#")[0]
        host = urlparse(url).netloc.split(":")[0].removeprefix("www.")
        if not host.endswith(root) or re.search(r"(?i)\.(jpg|png|pdf|svg)$|/products?/|/collections?/|app-?store|play\.google", url):
            continue
        kind = next((k for rx, k in KIND_OF if rx.search(href + " " + text)), "Store")
        found.setdefault(url, kind)
    # the store locator itself usually sits at the root of its section - keep the shortest URLs per kind
    ranked = sorted(found.items(), key=lambda kv: (len(kv[0]), kv[0]))[:5]
    # many sites only link stores from JS menus: try the usual addresses and keep pages that list pincodes
    base = f"{urlparse(str(r.url)).scheme}://{urlparse(str(r.url)).netloc}"
    have = {u for u, _ in ranked}
    for path, kind in COMMON_PATHS:
        if len(ranked) >= 8:
            break
        url = base + path
        if url in have:
            continue
        try:
            rr = httpx.get(url, headers={"User-Agent": config.BROWSER_UA}, timeout=10, follow_redirects=True)
        except Exception:
            continue
        final = str(rr.url).split("#")[0]
        if rr.status_code == 200 and final not in have and len(PIN_ANY.findall(rr.text)) >= 3:
            ranked.append((final, kind))
            have.add(final)
    return ranked


PIN_ANY = re.compile(r"(?<!\d)[1-8]\d{5}(?!\d)")
COMMON_PATHS = [
    ("/stores", "Store"), ("/store-locator", "Store"), ("/pages/store-locator", "Store"), ("/pages/stores", "Store"),
    ("/pages/our-stores", "Store"), ("/store", "Store"), ("/locate-store", "Store"), ("/store-locations", "Store"),
    ("/experience-centres", "Store"), ("/experience-centers", "Store"), ("/showrooms", "Store"),
    ("/dealer-locator", "Dealer"), ("/dealers", "Dealer"), ("/find-a-dealer", "Dealer"),
    ("/distributors", "Distributor"), ("/where-to-buy", "Retailer"),
]


# ------------------------------------------------------------------ the mapping job

def auto_map(company_id: int) -> str:
    from .routes.companies import save_brand_stores
    with session_scope() as db:
        c = db.get(Company, company_id)
        name, website = c.name, c.website
    status[company_id] = {"running": True, "message": f"Finding {name}'s website…"}
    notes = []
    if not website:
        website = find_website(name)
        if website:
            with session_scope() as db:
                db.get(Company, company_id).website = website
    if website:
        pages = find_store_pages(website)
        if not pages:
            notes.append(f"website {urlparse(website).netloc}: no store/dealer page found")
        best = (0, None)
        for url, kind in pages:
            status[company_id] = {"running": True, "message": f"Reading {url}…"}
            try:
                stores = read_store_site(url, name)
            except PageBlocked:
                notes.append(f"{urlparse(url).netloc} blocks automated reading (save the page and upload it)")
                break
            except Exception as e:
                log.info("store page %s failed: %s", url, e)
                continue
            if stores:
                with session_scope() as db:
                    added, _ = save_brand_stores(db, db.get(Company, company_id), stores, f"Brand site {urlparse(url).netloc}",
                                                 default_kind=kind)
                notes.append(f"{added} from {urlparse(url).path or '/'}")
                if kind == "Store" and len(stores) > best[0]:
                    best = (len(stores), url)
            time.sleep(1)
        if best[1]:
            with session_scope() as db:
                c = db.get(Company, company_id)
                c.store_url = c.store_url or best[1]  # re-read every 15 days for openings / closures
    else:
        notes.append("website not found (add it on the company page)")
    status[company_id] = {"running": True, "message": "Searching maps…"}
    searches = [("store", "Store")]
    if config.GOOGLE_MAPS_API_KEY:
        searches += [("dealer", "Dealer"), ("distributor", "Distributor")]
    for keyword, kind in searches:
        res = geo.find_stores(company_id, keyword=keyword, kind=kind)
        if res.get("error"):
            notes.append(f"maps: {res['error'][:80]}")
            break
        notes.append(f"{res['added']} {kind.lower()}s from {res['provider']}")
    summary = "Auto-mapped: " + "; ".join(notes)
    with session_scope() as db:
        c = db.get(Company, company_id)
        c.last_store_search_at = now()
        c.last_store_search_note = summary[:300]
    geo.wake_geocoder()
    status[company_id] = {"running": False, "message": summary}
    return summary


def _work():
    while True:
        cid = _q.get()
        try:
            auto_map(cid)
        except Exception as e:
            log.exception("auto-map failed for %s", cid)
            status[cid] = {"running": False, "message": f"Auto-mapping failed: {e}"}
        finally:
            _q.task_done()


def enqueue(company_id: int):
    global _worker
    if status.get(company_id, {}).get("running"):
        return
    status[company_id] = {"running": True, "message": "Queued for automatic mapping…"}
    _q.put(company_id)
    if _worker is None or not _worker.is_alive():
        _worker = threading.Thread(target=_work, name="automap", daemon=True)
        _worker.start()


def ensure_company_for_idea(db, project: Project) -> Company | None:
    """Create / link the Sampling company for an idea. Returns it only if it's newly created or has no stores yet."""
    if project.company is None:
        if not is_company_name(project.title):
            return None
        comp = db.scalar(select(Company).where(func.lower(Company.name) == project.title.lower()))
        if comp is None:
            comp = Company(name=project.title, kind="Company", industry=project.industry, source="Ideas tracker")
            db.add(comp)
            db.flush()
        project.company = comp
    return project.company if not project.company.locations else None


_pending: list[int] = []


def backfill_ideas(db) -> str:
    """One-time: give every open new idea / active recurring idea a Sampling company and map those with no stores."""
    from sqlalchemy import or_
    rows = db.scalars(select(Project).where(Project.section == "ideas", or_(
        (Project.start_date.is_not(None)) & (Project.end_date.is_(None)),
        (Project.recurring_since.is_not(None)) & (Project.recurring_until.is_(None))))).all()
    for p in rows:
        comp = ensure_company_for_idea(db, p)
        if comp is not None:
            db.flush()
            _pending.append(comp.id)
    return f"Auto-map catch-up: {len(_pending)} idea companies queued for mapping"


def start_pending():
    while _pending:
        enqueue(_pending.pop(0))


def add_competitors(db, company: Company, names: list[str]) -> list[int]:
    """Create competitor companies and return the ids that should be auto-mapped."""
    ids = []
    for n in names:
        n = n.strip()
        if not n or n.lower() == company.name.lower():
            continue
        comp = db.scalar(select(Company).where(func.lower(Company.name) == n.lower()))
        if comp is None:
            comp = Company(name=n, kind="Company", industry=company.industry, source=f"Competitor of {company.name}",
                           notes=f"Competitor of {company.name}")
            db.add(comp)
            db.flush()
        if not comp.locations:
            ids.append(comp.id)
    return ids
