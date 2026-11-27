"""Store tracking: re-read each tracked brand's store page every 15 days and log openings and closures.

* A store on the page that wasn't there before = opened (not on the very first read, which is the baseline).
* A store from that page missing twice in a row = closed (once could be a glitch on their site).
* If the page suddenly lists far fewer stores than last time, nothing is marked closed: that's their site, not 40%
  of stores shutting overnight.
* With a Google Maps key, each refresh also searches Google across 42 cities and adds stores found there.
"""
import logging
import re
import threading
import time
from datetime import timedelta
from urllib.parse import urlparse

from sqlalchemy import or_, select
from sqlalchemy.orm import selectinload

from . import config, geo
from .db import session_scope
from .models import Company, CompanyGroup, Location, Project, StoreChange, now
from .utils import norm_key, phone_key

log = logging.getLogger("sbportal.store_watch")
REFRESH_DAYS = 15
progress = {"running": False, "current": None, "last": None}
_lock = threading.Lock()


def _keys(name, address, phone, lat, lng, pincode) -> set[str]:
    keys = set()
    a = norm_key(address)[:50]
    if len(a) >= 15:
        keys.add("a:" + a)
    p = phone_key(phone)
    if p and pincode:  # one dealer's number often covers several showrooms: only the same pincode is the same store
        keys.add(f"p:{p}:{pincode}")
    if lat and lng:
        keys.add(f"g:{round(float(lat), 4)},{round(float(lng), 4)}")
    n = norm_key(name)
    if n and pincode:
        keys.add(f"n:{n[:30]}:{pincode}")
    return keys


_NUM = re.compile(r"\b\d+[a-z]?(?:[/-]\d+[a-z]?)*\b")


def same_place(a: str | None, b: str | None) -> bool:
    """Two addresses for the same shop: same plot / shop number (when both have one) and mostly the same words.
    Keeps 'Plot No 15, Baraf Khana Rd' and 'Plot No 25, Baraf Khana Rd' apart."""
    a, b = (a or "").lower(), (b or "").lower()
    na, nb = _NUM.search(a), _NUM.search(b)
    if na and nb and na.group(0) != nb.group(0):
        return False
    ta = {w for w in re.findall(r"[a-z0-9]{2,}", re.sub(r"\(?landmark\s*:[^)]*\)?", " ", a))}
    tb = {w for w in re.findall(r"[a-z0-9]{2,}", re.sub(r"\(?landmark\s*:[^)]*\)?", " ", b))}
    # overlap with the shorter one: "1261, Avinashi Road (Landmark: …), Navaindia" = "1261, Avinashi Road, Navaindia"
    return bool(ta and tb) and len(ta & tb) / min(len(ta), len(tb)) >= 0.6


def _metres(a, b) -> float:
    from math import asin, cos, radians, sin, sqrt
    lat1, lng1, lat2, lng2 = map(radians, (a[0], a[1], b[0], b[1]))
    h = sin((lat2 - lat1) / 2) ** 2 + cos(lat1) * cos(lat2) * sin((lng2 - lng1) / 2) ** 2
    return 12742000 * asin(sqrt(h))


class Index:
    """Existing stores, findable by exact keys, by pincode and by map area."""

    def __init__(self):
        self.keys: dict[str, Location] = {}
        self.by_pin: dict[str, list[Location]] = {}
        self.by_cell: dict[tuple, list[Location]] = {}

    def add(self, loc: Location):
        for k in _keys(loc.name, loc.address, loc.phone, loc.lat, loc.lng, loc.pincode):
            self.keys.setdefault(k, loc)
        if loc.pincode:
            self.by_pin.setdefault(loc.pincode, []).append(loc)
        if loc.lat and loc.lng:
            self.by_cell.setdefault((round(loc.lat, 2), round(loc.lng, 2)), []).append(loc)

    def match(self, s: dict) -> Location | None:
        """Same address or map point = same store; same phone / name in a pincode only if the address agrees too;
        otherwise within 150 m on the map, or the same pincode with mostly the same address."""
        keys = _keys(s["name"], s["address"], s.get("phone"), s.get("lat"), s.get("lng"), s.get("pincode"))
        for k in sorted(keys, key=lambda k: "agpn".index(k[0])):
            loc = self.keys.get(k)
            if loc is not None and (k[0] in "ag" or same_place(loc.address, s["address"])):
                return loc
        if s.get("lat") and s.get("lng"):
            la, ln = round(float(s["lat"]), 2), round(float(s["lng"]), 2)
            near = [l for dx in (-0.01, 0, 0.01) for dy in (-0.01, 0, 0.01)
                    for l in self.by_cell.get((round(la + dx, 2), round(ln + dy, 2)), [])]
            near = [(d, l) for l in near if (d := _metres((l.lat, l.lng), (float(s["lat"]), float(s["lng"])))) <= 150]
            if near:
                return min(near, key=lambda x: x[0])[1]
        for l in self.by_pin.get(s.get("pincode") or "", []):
            if same_place(l.address, s["address"]):
                return l
        return None


def sync(db, company: Company, stores: list[dict], source: str) -> dict:
    """Merge a fresh read of the brand's page into the company's stores. Returns counts."""
    baseline = company.last_store_refresh_at is None
    t = now()
    index = Index()
    for loc in company.locations:
        index.add(loc)
    host = urlparse(company.store_url or "").netloc.removeprefix("www.")
    from_page = [l for l in company.locations if l.source and host and host in l.source]
    expected = sum(1 for l in from_page if l.closed_at is None)
    seen: set[int] = set()
    counts = {"listed": len(stores), "opened": 0, "closed": 0, "reopened": 0, "baseline": baseline}
    if not baseline and expected and len(stores) > 1.5 * expected + 5:
        # e.g. 13 -> 57: the site (or a better reader) now shows the full list; that isn't 44 openings in 15 days
        baseline = True
        counts["note"] = f"list grew from {expected} to {len(stores)}: taken as a fuller list, not as openings"
    brand_key = norm_key(company.name)[:6]
    for s in stores:
        match = index.match(s)
        if match is not None:
            if match.id in seen:
                continue
            seen.add(match.id)
            match.last_seen_at, match.missed_count = t, 0
            match.first_seen_at = match.first_seen_at or t
            if match.closed_at:
                match.closed_at = None
                counts["reopened"] += 1
                db.add(StoreChange(company_id=company.id, location_id=match.id, kind="reopened", name=match.name,
                                   city=match.city, state=match.state, source=source, at=t))
            continue
        cat = (s.get("category") or "").strip()
        own = not cat or brand_key in norm_key(cat) or "brand" in cat.lower() or "exclusive" in cat.lower()
        loc = Location(name=s["name"][:250], kind="Store" if own else "Retailer", address=s["address"],
                       city=s.get("city"), state=s.get("state"), pincode=s.get("pincode"), phone=s.get("phone"),
                       lat=s.get("lat"), lng=s.get("lng"), geocode_status="source" if s.get("lat") else None,
                       source=source, first_seen_at=t, last_seen_at=t, missed_count=0,
                       notes=f"Listed as: {cat}" if cat else None)
        company.locations.append(loc)
        db.flush()
        seen.add(loc.id)
        index.add(loc)
        if not baseline:
            counts["opened"] += 1
            db.add(StoreChange(company_id=company.id, location_id=loc.id, kind="opened", name=loc.name,
                               city=loc.city, state=loc.state, source=source, at=t))
    # closures: only stores that came from this page, and only when the page looks complete
    if stores and (expected == 0 or len(stores) >= 0.6 * expected):
        for l in from_page:
            if l.id in seen or l.closed_at is not None:
                continue
            l.missed_count = (l.missed_count or 0) + 1
            if l.missed_count >= 2:
                l.closed_at = t
                counts["closed"] += 1
                db.add(StoreChange(company_id=company.id, location_id=l.id, kind="closed", name=l.name,
                                   city=l.city, state=l.state, source=source, at=t))
    elif stores:
        counts["note"] = f"page listed {len(stores)} vs {expected} before, so no closures were marked"
    return counts


def refresh_company(company_id: int) -> str:
    from .store_pages import PageBlocked, read_store_site
    with session_scope() as db:
        c = db.get(Company, company_id)
        name, url = c.name, c.store_url
    progress["current"] = name
    notes = []
    if url:
        try:
            stores = read_store_site(url, name)
            with session_scope() as db:
                c = db.scalars(select(Company).options(selectinload(Company.locations))
                               .where(Company.id == company_id)).one()
                r = sync(db, c, stores, f"Brand site {urlparse(url).netloc.removeprefix('www.')}")
            if r["baseline"]:
                notes.append(f"first read: {r['listed']} stores on {urlparse(url).netloc}")
            else:
                notes.append(f"{r['listed']} on the website: {r['opened']} new, {r['closed']} closed"
                             + (f", {r['reopened']} back" if r["reopened"] else ""))
            if r.get("note"):
                notes.append(r["note"])
            if not stores:
                notes.append("the page listed no stores this time (site may load them only in a browser)")
        except PageBlocked:
            notes.append(f"{urlparse(url).netloc} blocks automated reading")
        except Exception as e:
            notes.append(f"website read failed: {str(e)[:80]}")
    else:
        notes.append("no store page saved (add it on the company page)")
    if config.GOOGLE_MAPS_API_KEY:
        with session_scope() as db:
            before = set(db.scalars(select(Location.id).where(Location.company_id == company_id)))
            baseline = db.get(Company, company_id).last_store_refresh_at is None
        res = geo.find_stores(company_id, deep=True, keyword="store", kind="Store")
        with session_scope() as db:
            new = db.scalars(select(Location).where(Location.company_id == company_id, Location.id.not_in(before))).all()
            for l in new:
                l.first_seen_at = l.last_seen_at = now()
                if not baseline:
                    db.add(StoreChange(company_id=company_id, location_id=l.id, kind="opened", name=l.name, city=l.city,
                                       state=l.state, source="Google Maps"))
            for l in db.scalars(select(Location).where(Location.company_id == company_id, Location.closed_at.is_(None),
                                                       Location.business_status == "CLOSED_PERMANENTLY")):
                l.closed_at = now()
                db.add(StoreChange(company_id=company_id, location_id=l.id, kind="closed", name=l.name, city=l.city,
                                   state=l.state, source="Google Maps"))
        notes.append(f"Google: {res.get('added', 0)} new" if not res.get("error") else f"Google: {res['error'][:60]}")
    summary = "; ".join(notes)
    with session_scope() as db:
        c = db.get(Company, company_id)
        c.last_store_refresh_at = now()
        c.last_store_refresh_note = summary[:300]
    geo.wake_geocoder()
    return summary


def tracked_ids(db) -> list[int]:
    """Companies in any group, plus open / recurring idea companies that have a store page."""
    in_groups = {c.id for g in db.scalars(select(CompanyGroup).options(selectinload(CompanyGroup.companies)))
                 for c in g.companies}
    ideas = set(db.scalars(select(Project.company_id).join(Company, Company.id == Project.company_id).where(
        Project.section == "ideas", Company.store_url.is_not(None), or_(
            (Project.start_date.is_not(None)) & (Project.end_date.is_(None)),
            (Project.recurring_since.is_not(None)) & (Project.recurring_until.is_(None))))))
    return sorted(in_groups | ideas)


def due_ids(db) -> list[int]:
    cutoff = now() - timedelta(days=REFRESH_DAYS)
    ids = tracked_ids(db)
    return [c.id for c in db.scalars(select(Company).where(Company.id.in_(ids)))
            if c.last_store_refresh_at is None or c.last_store_refresh_at < cutoff]


def run(ids: list[int] | None = None) -> dict:
    if not _lock.acquire(blocking=False):
        return {"error": "already running"}
    progress["running"] = True
    done = {}
    try:
        with session_scope() as db:
            ids = ids if ids is not None else due_ids(db)
        for cid in ids:
            try:
                done[cid] = refresh_company(cid)
            except Exception as e:
                log.exception("store refresh failed for %s", cid)
                done[cid] = f"failed: {e}"
            time.sleep(2)
        return done
    finally:
        progress.update(running=False, current=None, last=now())
        _lock.release()


def start(ids: list[int] | None = None):
    threading.Thread(target=run, args=(ids,), name="store-refresh", daemon=True).start()


def _loop():
    time.sleep(300)  # let startup jobs finish first
    while True:
        try:
            run()
        except Exception:
            log.exception("store refresh loop")
        time.sleep(6 * 3600)  # checks 4x a day; each company is re-read only when 15 days have passed


def start_background():
    threading.Thread(target=_loop, name="store-refresh-loop", daemon=True).start()


def changes(db, company_ids: list[int] | None = None, days: int = 90, kind: str | None = None, limit: int = 300):
    q = select(StoreChange).options(selectinload(StoreChange.company)).where(StoreChange.at >= now() - timedelta(days=days))
    if company_ids is not None:
        q = q.where(StoreChange.company_id.in_(company_ids))
    if kind:
        q = q.where(StoreChange.kind == kind)
    return db.scalars(q.order_by(StoreChange.at.desc(), StoreChange.id.desc()).limit(limit)).all()


def guess_store_url(url: str) -> bool:
    return bool(re.search(r"(?i)store|locat|dealer|showroom|outlet|experience|station|network|find", url or ""))
