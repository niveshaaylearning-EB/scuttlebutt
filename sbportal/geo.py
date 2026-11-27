"""Geocoding (OpenStreetMap Nominatim) and store discovery (Google Places or OpenStreetMap)."""
import logging
import re
import threading
import time
from dataclasses import dataclass, field

import httpx
from sqlalchemy import or_, select

from . import config
from .db import session_scope
from .models import Company, GeocodeCache, Location, now
from .utils import (
    MAJOR_CITIES, canonical_state, extract_pincode, guess_city, guess_state, norm_key, phone_key,
    state_from_pincode,
)

log = logging.getLogger("sbportal.geo")

NOMINATIM = "https://nominatim.openstreetmap.org/search"
_nominatim_lock = threading.Lock()
_last_call = [0.0]


def _nominatim(params: dict) -> list:
    """Nominatim allows max 1 request/second - enforce it globally."""
    with _nominatim_lock:
        wait = 1.1 - (time.time() - _last_call[0])
        if wait > 0:
            time.sleep(wait)
        try:
            r = httpx.get(
                NOMINATIM,
                params={"format": "jsonv2", "countrycodes": "in", "addressdetails": 1, **params},
                headers={"User-Agent": config.HTTP_USER_AGENT, "Accept-Language": "en"},
                timeout=25,
            )
            r.raise_for_status()
            return r.json()
        except Exception as e:  # network issues should never break the app
            log.warning("nominatim failed: %s", e)
            return []
        finally:
            _last_call[0] = time.time()


def _addr_parts(a: dict) -> tuple[str | None, str | None, str | None]:
    city = a.get("city") or a.get("town") or a.get("city_district") or a.get("county") or a.get("state_district")
    state = canonical_state(a.get("state")) or a.get("state")
    return city, state, a.get("postcode")


def geocode(query: str) -> GeocodeCache | None:
    """Geocode a free-text query with a DB cache. Returns cache row (found or not)."""
    q = re.sub(r"\s+", " ", query).strip()[:590]
    if not q:
        return None
    with session_scope() as db:
        hit = db.get(GeocodeCache, q)
        if hit:
            db.expunge(hit)
            return hit
    res = _nominatim({"q": q, "limit": 1})
    row = GeocodeCache(query=q, found=False)
    if res:
        x = res[0]
        city, state, pin = _addr_parts(x.get("address", {}))
        row = GeocodeCache(query=q, lat=float(x["lat"]), lng=float(x["lon"]), city=city, state=state,
                           pincode=pin, found=True)
    with session_scope() as db:
        db.merge(row)
    return row


def _clean_address(addr: str) -> str:
    a = re.sub(r"(?i)^address\s*:\s*", "", addr)
    a = re.sub(r"^[A-Z0-9]{4}\+[A-Z0-9]{2,3},?\s*", "", a)  # Google plus-codes
    a = a.replace("\n", ", ").replace("|", ",")
    return a


def geocode_location(loc: Location) -> bool:
    """Try address -> area+city -> pincode -> city. Updates loc in place. Returns True if found."""
    tries = []
    if loc.address:
        a = _clean_address(loc.address)
        tries.append((a + ("" if "india" in a.lower() else ", India"), "exact"))
        # drop the first (often shop-number) segment
        segs = [s.strip() for s in a.split(",") if s.strip()]
        if len(segs) > 3:
            tries.append((", ".join(segs[-4:]) + ", India", "approx"))
    if loc.area and loc.city:
        tries.append((f"{loc.area}, {loc.city}, India", "approx"))
    pin = loc.pincode or extract_pincode(loc.address)
    if pin:
        tries.append((f"{pin}, India", "approx"))
    if loc.city:
        tries.append((f"{loc.city}, {loc.state or ''}, India".replace(", ,", ","), "city"))
    for q, quality in tries:
        g = geocode(q)
        if g and g.found:
            loc.lat, loc.lng = g.lat, g.lng
            loc.geocode_status = quality
            if not loc.state and g.state:
                loc.state = g.state
            if not loc.city and g.city:
                loc.city = g.city
            if not loc.pincode and g.pincode and quality == "exact":
                loc.pincode = g.pincode
            return True
    loc.geocode_status = "failed"
    return False


# ------------------------------------------------------------------ background geocoder

_geo_thread: threading.Thread | None = None
_geo_wakeup = threading.Event()
geo_progress = {"running": False, "done": 0, "remaining": 0, "last": ""}


def _pending_ids(db) -> list[int]:
    return list(db.scalars(
        select(Location.id).where(Location.lat.is_(None), or_(Location.geocode_status.is_(None),
                                                            Location.geocode_status == "")).limit(500)
    ))


def _geo_worker():
    while True:
        try:
            with session_scope() as db:
                ids = _pending_ids(db)
                geo_progress["remaining"] = db.query(Location).filter(
                    Location.lat.is_(None), or_(Location.geocode_status.is_(None), Location.geocode_status == "")
                ).count()
            if not ids:
                geo_progress["running"] = False
                _geo_wakeup.wait(timeout=600)
                _geo_wakeup.clear()
                continue
            geo_progress["running"] = True
            for lid in ids:
                # read -> geocode (network, own cache sessions) -> write; never hold a session across calls
                with session_scope() as db:
                    loc = db.get(Location, lid)
                    if loc is None or loc.lat is not None:
                        continue
                    db.expunge(loc)
                geocode_location(loc)
                with session_scope() as db:
                    row = db.get(Location, lid)
                    if row is not None:
                        for f in ("lat", "lng", "geocode_status", "state", "city", "pincode"):
                            setattr(row, f, getattr(loc, f))
                geo_progress["done"] += 1
                geo_progress["remaining"] = max(0, geo_progress["remaining"] - 1)
                geo_progress["last"] = f"{loc.name} ({loc.geocode_status})"
        except Exception:
            log.exception("geocode worker error")
            time.sleep(30)


def start_background_geocoder():
    global _geo_thread
    if _geo_thread and _geo_thread.is_alive():
        _geo_wakeup.set()
        return
    _geo_thread = threading.Thread(target=_geo_worker, name="geocoder", daemon=True)
    _geo_thread.start()


def wake_geocoder():
    _geo_wakeup.set()


# ------------------------------------------------------------------ store finder

@dataclass
class FoundPlace:
    name: str
    address: str | None = None
    city: str | None = None
    state: str | None = None
    pincode: str | None = None
    phone: str | None = None
    website: str | None = None
    lat: float | None = None
    lng: float | None = None
    rating: float | None = None
    reviews: int | None = None
    business_status: str | None = None
    external_id: str | None = None
    source: str = ""
    extra: dict = field(default_factory=dict)


def _name_matches(company: str, place_name: str) -> bool:
    """Keep only places whose name contains the brand (avoids random nearby shops)."""
    c = norm_key(re.sub(r"(?i)\b(ltd|limited|pvt|private|india|industries|inc|llp|co)\b\.?", "", company))
    p = norm_key(place_name)
    if not c:
        return True
    return c in p or (len(c) > 5 and c[:6] in p)


GOOGLE_TEXT_SEARCH = "https://places.googleapis.com/v1/places:searchText"
GOOGLE_FIELDS = ",".join([
    "places.id", "places.displayName", "places.formattedAddress", "places.location",
    "places.nationalPhoneNumber", "places.internationalPhoneNumber", "places.websiteUri",
    "places.addressComponents", "places.rating", "places.userRatingCount", "places.businessStatus",
    "nextPageToken",
])


def _google_query(text: str, max_pages: int = 3) -> list[FoundPlace]:
    out, token = [], None
    for _ in range(max_pages):
        body = {"textQuery": text, "regionCode": "IN", "languageCode": "en", "pageSize": 20}
        if token:
            body["pageToken"] = token
        r = httpx.post(GOOGLE_TEXT_SEARCH, json=body, timeout=30, headers={
            "X-Goog-Api-Key": config.GOOGLE_MAPS_API_KEY, "X-Goog-FieldMask": GOOGLE_FIELDS,
        })
        if r.status_code != 200:
            raise RuntimeError(f"Google Places error {r.status_code}: {r.text[:300]}")
        data = r.json()
        for p in data.get("places", []):
            comps = {t: c.get("longText") for c in p.get("addressComponents", []) for t in c.get("types", [])}
            loc = p.get("location") or {}
            out.append(FoundPlace(
                name=(p.get("displayName") or {}).get("text", ""),
                address=p.get("formattedAddress"),
                city=comps.get("locality") or comps.get("administrative_area_level_3")
                or comps.get("administrative_area_level_2"),
                state=canonical_state(comps.get("administrative_area_level_1")) or comps.get("administrative_area_level_1"),
                pincode=comps.get("postal_code"),
                phone=p.get("nationalPhoneNumber") or p.get("internationalPhoneNumber"),
                website=p.get("websiteUri"),
                lat=loc.get("latitude"), lng=loc.get("longitude"),
                rating=p.get("rating"), reviews=p.get("userRatingCount"),
                business_status=p.get("businessStatus"),
                external_id="google:" + p.get("id", ""), source="Google Places",
            ))
        token = data.get("nextPageToken")
        if not token:
            break
        time.sleep(1.5)
    return out


def search_google(company: str, cities: list[str] | None, keyword: str = "store") -> list[FoundPlace]:
    queries = [f"{company} {keyword} in India"]
    for c in cities or []:
        queries.append(f"{company} {keyword} in {c}")
    found = []
    for q in queries:
        found.extend(_google_query(q, max_pages=3 if q.endswith("India") else 1))
    return found


def search_osm(company: str, cities: list[str] | None) -> list[FoundPlace]:
    queries = [{"q": company, "limit": 50}]
    for c in cities or []:
        queries.append({"q": f"{company}, {c}", "limit": 20})
    out = []
    for params in queries:
        for x in _nominatim(params):
            # only shops / offices: "Galaxy" must not return cinemas, "Harmony" not parks or clinics
            if x.get("category") not in ("shop", "office", "craft"):
                continue
            a = x.get("address", {})
            city, state, pin = _addr_parts(a)
            out.append(FoundPlace(
                name=x.get("name") or x.get("display_name", "").split(",")[0],
                address=x.get("display_name"), city=city, state=state, pincode=pin,
                lat=float(x["lat"]), lng=float(x["lon"]),
                external_id=f"osm:{x.get('osm_type')}:{x.get('osm_id')}", source="OpenStreetMap",
            ))
    return out


def find_stores(company_id: int, cities: list[str] | None = None, deep: bool = False,
                keyword: str = "store", kind: str = "Store") -> dict:
    """Search for a company's outlets and add new ones as Locations. Returns a summary."""
    with session_scope() as db:
        company = db.get(Company, company_id)
        name = company.name
    if deep and not cities:
        cities = MAJOR_CITIES
    provider = "Google Places" if config.GOOGLE_MAPS_API_KEY else "OpenStreetMap"
    try:
        if config.GOOGLE_MAPS_API_KEY:
            places = search_google(name, cities, keyword)
        else:
            places = search_osm(name, cities)
    except Exception as e:
        log.exception("store search failed")
        return {"provider": provider, "error": str(e), "added": 0, "found": 0, "skipped": 0}

    places = [p for p in places if _name_matches(name, p.name)]
    added = skipped = 0
    with session_scope() as db:
        company = db.get(Company, company_id)
        by_id = {l.external_id: l for l in company.locations if l.external_id}
        by_key = {norm_key(l.address)[:40]: l for l in company.locations if l.address}
        by_phone = {phone_key(l.phone): l for l in company.locations if l.phone and phone_key(l.phone)}
        seen = set()
        for p in places:
            key = p.external_id or norm_key(p.address)[:40]
            if key in seen:
                continue
            seen.add(key)
            known = (by_id.get(p.external_id) if p.external_id else None) or by_key.get(norm_key(p.address)[:40]) \
                or (by_phone.get(phone_key(p.phone)) if p.phone else None)
            if known is not None:
                # already listed: keep its Google numbers fresh (review counts feed the brand tracker)
                if p.reviews is not None:
                    known.rating, known.reviews_count = p.rating, p.reviews
                if p.business_status:
                    known.business_status = p.business_status
                known.external_id = known.external_id or p.external_id
                skipped += 1
                continue
            city = p.city or guess_city(p.address)
            company.locations.append(Location(
                name=p.name, kind=kind, address=p.address, city=city,
                state=p.state or guess_state(p.address, city), pincode=p.pincode or extract_pincode(p.address),
                phone=p.phone, website=p.website, lat=p.lat, lng=p.lng,
                geocode_status="source" if p.lat else None, rating=p.rating, reviews_count=p.reviews,
                business_status=p.business_status, source=p.source, external_id=p.external_id,
            ))
            added += 1
        company.last_store_search_at = now()
        company.last_store_search_note = f"{provider}: {len(seen)} found, {added} new, {skipped} already listed"
    return {"provider": provider, "found": len(seen), "added": added, "skipped": skipped, "error": None}


def fill_location_fields(loc: Location):
    """Derive pincode/state/city from the address where missing (no network)."""
    if not loc.pincode:
        loc.pincode = extract_pincode(loc.address)
    if not loc.city:
        loc.city = guess_city(loc.address)
    if not loc.state:
        loc.state = state_from_pincode(loc.pincode) or guess_state(loc.address, loc.city)
