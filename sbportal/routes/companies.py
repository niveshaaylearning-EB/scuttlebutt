import os
import random
import re
import threading
from collections import Counter, defaultdict

from fastapi import APIRouter, Depends, HTTPException, Request
from fastapi.responses import JSONResponse
from sqlalchemy import case, func, or_, select, update
from sqlalchemy.orm import Session, selectinload

from .. import automap, config, geo
from ..auth import admin_user, audit, current_user
from ..db import get_db
from ..exports import save_upload_temp, stamp, xlsx_response
from ..importers import import_locations_file, summarize
from ..models import Company, CompanyGroup, Contact, Location, Project, User, now
from ..utils import STATES, extract_pincode, normalize_phone
from ..web import back, flash, read_form, redirect, render

router = APIRouter()

_jobs: dict[int, dict] = {}  # company_id -> store-search job status


@router.get("/companies")
def list_companies(request: Request, user: User = Depends(current_user), db: Session = Depends(get_db)):
    p = request.query_params
    loc_count = (select(Location.company_id, func.count(Location.id).label("n"),
                        func.sum(case((Location.in_sample.is_(True), 1), else_=0)).label("s"),
                        func.count(func.distinct(Location.state)).label("states"))
                 .where(Location.closed_at.is_(None)).group_by(Location.company_id).subquery())
    q = select(Company, loc_count.c.n, loc_count.c.s, loc_count.c.states).outerjoin(
        loc_count, loc_count.c.company_id == Company.id)
    if p.get("q"):
        like = f"%{p['q'].strip()}%"
        q = q.where(or_(Company.name.ilike(like), Company.industry.ilike(like), Company.ticker.ilike(like)))
    view = p.get("view", "list")
    # Companies tab = real companies only; industry-wide dealer lists live under "Sector lists"
    q = q.where(Company.kind == ("Sector list" if view == "sectors" else "Company"))
    # usable rows: stores/dealers on file, a number/address, or a company we're researching as an idea
    idea_company = select(Project.company_id).where(Project.section == "ideas", Project.company_id.is_not(None))
    q = q.where(or_(loc_count.c.n > 0, func.coalesce(Company.phone, "") != "",
                    func.coalesce(Company.hq_address, "") != "", Company.id.in_(idea_company)))
    sort = p.get("sort", "locations")
    q = q.order_by(loc_count.c.n.desc().nulls_last(), Company.name) if sort == "locations" else q.order_by(Company.name)
    rows = db.execute(q).all()
    n_sectors = db.scalar(select(func.count()).select_from(Company).where(Company.kind == "Sector list"))
    idea_ids = set(db.scalars(idea_company))
    map_companies = []
    if view == "map":
        map_companies = db.execute(
            select(Company.id, Company.name, func.count(Location.id)).join(Location)
            .where(Location.closed_at.is_(None)).group_by(Company.id).order_by(Company.name)).all()
    groups = db.scalars(select(CompanyGroup).order_by(CompanyGroup.name)).all()
    return render(request, "companies/list.html", rows=rows, view=view, map_companies=map_companies, states=STATES,
                  n_sectors=n_sectors, idea_ids=idea_ids, groups=groups)


@router.post("/companies/new")
async def create_company(request: Request, user: User = Depends(current_user), db: Session = Depends(get_db)):
    f = await read_form(request)
    name = f.str("name")
    if not name:
        flash(request, "Company name is required.", "error")
        return redirect("/companies")
    existing = db.scalar(select(Company).where(func.lower(Company.name) == name.lower()))
    if existing:
        flash(request, f"{existing.name} already exists - opened it for you.", "warn")
        return redirect(f"/companies/{existing.id}")
    c = Company(name=name, kind=f.str("kind") or "Company", industry=f.str("industry"), ticker=f.str("ticker"),
                website=f.str("website"), created_by_id=user.id, source="Portal")
    db.add(c)
    db.flush()
    audit(db, user, "create", "company", c.id, c.name)
    db.commit()
    if c.kind == "Company":
        automap.enqueue(c.id)  # its website's store pages, then maps
        flash(request, f"Added {c.name}. Finding its stores now (website first, then maps)...")
    else:
        flash(request, f"Added {c.name}.")
    return redirect(f"/companies/{c.id}")


def _get(db, cid) -> Company:
    c = db.get(Company, cid)
    if not c:
        raise HTTPException(404, "Company not found")
    return c


def _loc_query(cid: int, p):
    q = select(Location).where(Location.company_id == cid)
    if p.get("state"):
        q = q.where(Location.state == p["state"]) if p["state"] != "-" else q.where(Location.state.is_(None))
    if p.get("city"):
        q = q.where(Location.city == p["city"])
    if p.get("kind"):
        q = q.where(Location.kind == p["kind"])
    if p.get("sample") == "1":
        q = q.where(Location.in_sample.is_(True))
    if p.get("q"):
        like = f"%{p['q'].strip()}%"
        q = q.where(or_(Location.name.ilike(like), Location.address.ilike(like), Location.area.ilike(like)))
    return q.order_by(Location.state, Location.city, Location.name)


def loc_json(l: Location, with_company=False):
    d = {"id": l.id, "name": l.name, "kind": l.kind, "lat": l.lat, "lng": l.lng, "city": l.city,
         "state": l.state, "address": l.address, "phone": l.phone, "sample": l.in_sample,
         "visited": l.visited, "rating": l.rating, "reviews": l.reviews_count, "quality": l.geocode_status}
    if with_company:
        d["company"] = l.company.name
        d["company_id"] = l.company_id
    return d


@router.get("/companies/{cid}")
def view_company(cid: int, request: Request, user: User = Depends(current_user), db: Session = Depends(get_db)):
    c = _get(db, cid)
    p = request.query_params
    locs = db.scalars(_loc_query(cid, p)).all()
    all_locs = [l for l in c.locations if l.closed_at is None]
    by_state = Counter(l.state or "-" for l in all_locs)
    by_city = Counter((l.city or "-") for l in all_locs if not p.get("state") or (l.state or "-") == p.get("state"))
    sampled_by_state = Counter(l.state or "-" for l in all_locs if l.in_sample)
    projects = db.scalars(select(Project).where(Project.company_id == cid).order_by(Project.start_date.desc())).all()
    contacts = db.scalars(select(Contact).where(Contact.company_id == cid).order_by(Contact.name)).all()
    pending_geo = sum(1 for l in all_locs if l.lat is None and l.geocode_status in (None, ""))
    competitor_rows = []
    for n in [x.strip() for x in (c.competitors or "").split(",") if x.strip()]:
        co = db.scalar(select(Company).where(func.lower(Company.name) == n.lower()))
        if co:
            competitor_rows.append((co, len(co.locations)))
    from .. import store_watch
    groups = db.scalars(select(CompanyGroup).where(CompanyGroup.companies.any(Company.id == cid))).all()
    store_changes = store_watch.changes(db, [cid], days=180, limit=30)
    new_ids = {ch.location_id for ch in store_watch.changes(db, [cid], days=30, kind="opened", limit=500)}
    return render(request, "companies/view.html", c=c, locs=locs, by_state=by_state.most_common(),
                  by_city=by_city.most_common(), sampled_by_state=sampled_by_state, projects=projects,
                  contacts=contacts, competitor_rows=competitor_rows, groups=groups,
                  store_changes=store_changes, new_ids=new_ids,
                  job=_jobs.get(cid) or automap.status.get(cid), kinds=sorted({l.kind for l in all_locs if l.kind}),
                  map_points=[loc_json(l) for l in locs if l.lat is not None], pending_geo=pending_geo,
                  google=bool(config.GOOGLE_MAPS_API_KEY), states=STATES, majors=geo.MAJOR_CITIES)


@router.post("/companies/{cid}/edit")
async def edit_company(cid: int, request: Request, user: User = Depends(current_user), db: Session = Depends(get_db)):
    c = _get(db, cid)
    f = await read_form(request)
    for attr in ("name", "kind", "industry", "ticker", "listed", "website", "hq_address", "email", "notes"):
        val = f.str(attr)
        if attr == "name" and not val:
            continue
        setattr(c, attr, val)
    c.phone = normalize_phone(f.str("phone"))
    audit(db, user, "update", "company", c.id, c.name)
    db.commit()
    flash(request, "Company updated.")
    return redirect(f"/companies/{cid}")


@router.post("/companies/{cid}/delete")
def delete_company(cid: int, request: Request, user: User = Depends(admin_user), db: Session = Depends(get_db)):
    c = _get(db, cid)
    audit(db, user, "delete", "company", c.id, f"{c.name} with {len(c.locations)} locations")
    db.delete(c)
    db.commit()
    flash(request, "Company and its locations deleted.")
    return redirect("/companies")


# ---------------------------------------------------------------- store search (background)

def _run_search(cid, cities, deep, keyword, kind):
    _jobs[cid] = {"running": True, "message": "Searching..."}
    try:
        res = geo.find_stores(cid, cities=cities, deep=deep, keyword=keyword, kind=kind)
        if res.get("error"):
            _jobs[cid] = {"running": False, "error": True, "message": f"{res['provider']}: {res['error']}"}
        else:
            _jobs[cid] = {"running": False, "message": (
                f"{res['provider']}: found {res['found']} matching places, added {res['added']} new, "
                f"{res['skipped']} were already listed.")}
    except Exception as e:  # never leave the job spinning
        _jobs[cid] = {"running": False, "error": True, "message": str(e)}


def _start_search(cid, cities, deep, keyword, kind):
    if _jobs.get(cid, {}).get("running"):
        return False
    _jobs[cid] = {"running": True, "message": "Starting..."}
    threading.Thread(target=_run_search, args=(cid, cities, deep, keyword, kind), daemon=True).start()
    return True


@router.post("/companies/{cid}/find-stores")
async def find_stores(cid: int, request: Request, user: User = Depends(current_user), db: Session = Depends(get_db)):
    _get(db, cid)
    f = await read_form(request)
    cities = [c.strip() for c in (f.str("cities") or "").replace("\n", ",").split(",") if c.strip()]
    started = _start_search(cid, cities or None, f.bool("deep"), f.str("keyword") or "store", f.str("kind") or "Store")
    flash(request, "Store search started - results appear below in a minute." if started
          else "A search is already running for this company.", "ok" if started else "warn")
    return redirect(f"/companies/{cid}")


def save_brand_stores(db, company: Company, stores: list[dict], source: str, default_kind: str = "Store") -> tuple[int, int]:
    """Add stores read from the brand's own site; skip ones already listed (same address or phone)."""
    from ..utils import norm_key, phone_key
    have_addr = {norm_key(l.address)[:50] for l in company.locations if l.address}
    # one dealer's number often covers several showrooms, so a phone only matches within the same pincode
    have_phone = {(phone_key(l.phone), l.pincode) for l in company.locations if l.phone and phone_key(l.phone)}
    brand_key = norm_key(company.name)[:6]
    added = skipped = 0
    for s in stores:
        if norm_key(s["address"])[:50] in have_addr or (
                s["phone"] and (phone_key(s["phone"]), s.get("pincode")) in have_phone):
            skipped += 1
            continue
        cat = (s.get("category") or "").strip()
        own = not cat or brand_key in norm_key(cat) or "brand" in cat.lower() or "exclusive" in cat.lower()
        company.locations.append(Location(
            name=s["name"][:250], kind=default_kind if own else "Retailer", address=s["address"], city=s["city"],
            state=s["state"], pincode=s["pincode"], phone=s["phone"], lat=s.get("lat"), lng=s.get("lng"),
            geocode_status="source" if s.get("lat") else None, source=source,
            notes=f"Listed as: {cat}" if cat else None))
        have_addr.add(norm_key(s["address"])[:50])
        added += 1
    company.last_store_search_at = now()
    company.last_store_search_note = f"{source}: {len(stores)} found, {added} new, {skipped} already listed"
    return added, skipped


@router.post("/companies/{cid}/brand-stores")
async def brand_stores(cid: int, request: Request, user: User = Depends(current_user), db: Session = Depends(get_db)):
    """Read the company's own store-locator page (link, or the page saved from the browser)."""
    from ..store_pages import PageBlocked, extract_stores, read_store_site
    c = _get(db, cid)
    f = await read_form(request)
    files = f.files("page")
    url = f.str("url")
    try:
        if files:
            html = (await files[0].read()).decode("utf-8", errors="replace")
            source = f"Brand site (saved page {files[0].filename})"
            stores = extract_stores(html, c.name)
        elif url:
            source = "Brand site " + re.sub(r"^https?://(www\.)?", "", url).split("/")[0]
            stores = read_store_site(url, c.name)  # also follows paged listings and store-locator feeds
            if stores:
                c.store_url = url  # re-read every 15 days for openings and closures
        else:
            flash(request, "Paste the store-locator link or upload the saved page.", "error")
            return redirect(f"/companies/{cid}")
    except PageBlocked as e:
        flash(request, f"{e} Open the page in your browser, press Ctrl+S to save it, then upload that file here.", "warn")
        return redirect(f"/companies/{cid}")
    except Exception as e:
        flash(request, f"Couldn't read that page: {e}", "error")
        return redirect(f"/companies/{cid}")
    if not stores:
        flash(request, "No store addresses found on that page. Some sites load stores only after you pick a city. "
                       "Pick 'All' or each city in the browser, save the page, and upload it.", "warn")
        return redirect(f"/companies/{cid}")
    added, skipped = save_brand_stores(db, c, stores, source)
    audit(db, user, "import", "company", c.id, f"{added} stores from brand page")
    db.commit()
    geo.wake_geocoder()
    flash(request, f"Read {len(stores)} stores from the page: {added} added, {skipped} already listed.")
    return redirect(f"/companies/{cid}")


@router.post("/companies/{cid}/automap")
def automap_now(cid: int, request: Request, user: User = Depends(current_user), db: Session = Depends(get_db)):
    c = _get(db, cid)
    automap.enqueue(c.id)
    flash(request, f"Mapping {c.name} automatically: website store pages, then maps. This page refreshes when done.")
    return redirect(f"/companies/{cid}")


@router.post("/companies/{cid}/competitors")
async def set_competitors(cid: int, request: Request, user: User = Depends(current_user), db: Session = Depends(get_db)):
    c = _get(db, cid)
    f = await read_form(request)
    names = [n.strip() for n in re.split(r"[,\n]", f.str("competitors") or "") if n.strip()]
    c.competitors = ", ".join(dict.fromkeys(names)) or None
    ids = automap.add_competitors(db, c, names)
    audit(db, user, "update", "company", c.id, f"{c.name}: competitors {c.competitors}")
    db.commit()
    for i in ids:
        automap.enqueue(i)
    flash(request, f"Competitors saved. Mapping {len(ids)} of them automatically in the background."
          if ids else "Competitors saved.")
    return redirect(f"/companies/{cid}")


@router.get("/companies/{cid}/job")
def job_status(cid: int, user: User = Depends(current_user)):
    return JSONResponse(_jobs.get(cid) or automap.status.get(cid) or {"running": False})


@router.post("/companies/{cid}/geocode")
def regeocode(cid: int, request: Request, user: User = Depends(current_user), db: Session = Depends(get_db)):
    db.execute(update(Location).where(Location.company_id == cid, Location.lat.is_(None))
               .values(geocode_status=None))
    db.commit()
    geo.start_background_geocoder()
    geo.wake_geocoder()
    flash(request, "Locating addresses on the map in the background (about 1 address per second).")
    return redirect(f"/companies/{cid}")


# ---------------------------------------------------------------- locations

def _apply_loc(l: Location, f):
    l.name = f.str("name") or l.name
    l.kind = f.str("kind") or l.kind or "Store"
    new_addr = f.str("address")
    if new_addr != l.address:
        l.lat = l.lng = None
        l.geocode_status = None
    l.address = new_addr
    l.area = f.str("area")
    l.city = f.str("city")
    l.state = f.str("state")
    l.pincode = f.str("pincode") or extract_pincode(l.address)
    l.phone = normalize_phone(f.str("phone"))
    l.email = f.str("email")
    l.website = f.str("website")
    l.notes = f.str("notes")
    lat, lng = f.str("lat"), f.str("lng")
    if lat and lng:
        try:
            l.lat, l.lng, l.geocode_status = float(lat), float(lng), "manual"
        except ValueError:
            pass
    geo.fill_location_fields(l)


@router.post("/companies/{cid}/locations/new")
async def add_location(cid: int, request: Request, user: User = Depends(current_user), db: Session = Depends(get_db)):
    c = _get(db, cid)
    f = await read_form(request)
    if not (f.str("name") or f.str("address")):
        flash(request, "Give at least a name or an address.", "error")
        return redirect(f"/companies/{cid}")
    l = Location(company=c, name=f.str("name") or f.str("address").split(",")[0], source="Manual")
    _apply_loc(l, f)
    db.add(l)
    db.commit()
    geo.wake_geocoder()
    flash(request, f"Added {l.name}.")
    return redirect(f"/companies/{cid}")


@router.post("/locations/{lid}/edit")
async def edit_location(lid: int, request: Request, user: User = Depends(current_user), db: Session = Depends(get_db)):
    l = db.get(Location, lid)
    if not l:
        raise HTTPException(404)
    f = await read_form(request)
    _apply_loc(l, f)
    l.in_sample = f.bool("in_sample")
    l.contacted = f.bool("contacted")
    l.visited = f.bool("visited")
    db.commit()
    geo.wake_geocoder()
    flash(request, "Location saved.")
    return back(request, f"/companies/{l.company_id}")


@router.post("/locations/{lid}/delete")
def delete_location(lid: int, request: Request, user: User = Depends(current_user), db: Session = Depends(get_db)):
    l = db.get(Location, lid)
    if l:
        cid = l.company_id
        audit(db, user, "delete", "location", l.id, l.name)
        db.delete(l)
        db.commit()
        flash(request, "Location removed.")
        return redirect(f"/companies/{cid}")
    return redirect("/companies")


@router.post("/locations/{lid}/toggle")
async def toggle_location(lid: int, request: Request, user: User = Depends(current_user), db: Session = Depends(get_db)):
    l = db.get(Location, lid)
    if not l:
        raise HTTPException(404)
    f = await read_form(request)
    field = f.str("field")
    if field not in ("in_sample", "contacted", "visited"):
        raise HTTPException(400)
    setattr(l, field, not getattr(l, field))
    db.commit()
    return JSONResponse({"ok": True, "value": getattr(l, field)})


@router.post("/companies/{cid}/sample")
async def build_sample(cid: int, request: Request, user: User = Depends(current_user), db: Session = Depends(get_db)):
    """Pick a sample: N locations spread across states (proportional, at least one per state)."""
    c = _get(db, cid)
    f = await read_form(request)
    action = f.str("action")
    if action == "clear":
        for l in c.locations:
            l.in_sample = False
        db.commit()
        flash(request, "Sample cleared.")
        return redirect(f"/companies/{cid}")
    n = f.int("size") or 0
    pool = [l for l in c.locations if l.business_status != "CLOSED_PERMANENTLY" and l.closed_at is None]
    if f.str("state"):
        pool = [l for l in pool if l.state == f.str("state")]
    if n <= 0 or not pool:
        flash(request, "Enter a sample size and make sure there are locations to pick from.", "error")
        return redirect(f"/companies/{cid}")
    n = min(n, len(pool))
    groups = defaultdict(list)
    for l in pool:
        groups[l.state or "-"].append(l)
    alloc = {s: max(1, round(n * len(v) / len(pool))) for s, v in groups.items()}
    while sum(alloc.values()) > n:  # trim the largest allocations
        s = max(alloc, key=lambda k: alloc[k])
        alloc[s] -= 1
    rng = random.Random()
    for l in c.locations:
        l.in_sample = False
    chosen = 0
    for s, items in groups.items():
        for l in rng.sample(items, min(alloc.get(s, 0), len(items))):
            l.in_sample = True
            chosen += 1
    audit(db, user, "update", "company", c.id, f"picked sample of {chosen}")
    db.commit()
    flash(request, f"Picked {chosen} locations across {len([a for a in alloc.values() if a])} states.")
    return redirect(f"/companies/{cid}", sample="1")


@router.get("/companies/{cid}/export.xlsx")
def export_locations(cid: int, request: Request, user: User = Depends(current_user), db: Session = Depends(get_db)):
    c = _get(db, cid)
    locs = db.scalars(_loc_query(cid, request.query_params)).all()
    rows = [[l.name, l.kind, l.address, l.area, l.city, l.state, l.pincode, l.phone, l.email, l.website,
             l.rating, l.reviews_count, "Yes" if l.in_sample else "", "Yes" if l.contacted else "",
             "Yes" if l.visited else "", l.lat, l.lng,
             f"https://www.google.com/maps/search/?api=1&query={l.lat},{l.lng}" if l.lat else None, l.notes,
             l.source] for l in locs]
    return xlsx_response(f"{c.name} locations {stamp()}.xlsx", [
        "Name", "Type", "Address", "Area", "City", "State", "Pincode", "Phone", "Email", "Website", "Rating",
        "Reviews", "In sample", "Contacted", "Visited", "Lat", "Lng", "Google Maps link", "Notes", "Source"],
        rows, "Locations")


@router.post("/companies/{cid}/import")
async def import_locations(cid: int, request: Request, user: User = Depends(current_user), db: Session = Depends(get_db)):
    c = _get(db, cid)
    f = await read_form(request)
    files = f.files("file")
    if not files:
        flash(request, "Choose an Excel file first.", "error")
        return redirect(f"/companies/{cid}")
    try:
        path = await save_upload_temp(files[0])
        try:
            stats = import_locations_file(db, c, path, default_kind=f.str("kind") or "Store")
        finally:
            os.unlink(path)
        audit(db, user, "import", "company", c.id, summarize(stats))
        db.commit()
        geo.wake_geocoder()
        flash(request, f"Imported: {summarize(stats)}.")
    except Exception as e:
        db.rollback()
        flash(request, f"Import failed: {e}", "error")
    return redirect(f"/companies/{cid}")


@router.get("/locations/template.xlsx")
def loc_template(user: User = Depends(current_user)):
    return xlsx_response("Locations import template.xlsx", [
        "Name", "Type", "Address", "Area", "City", "State", "Pincode", "Phone", "Email", "Website", "Notes"], [[
        "Acme - Phoenix Palladium", "Store", "Shop G-12, Phoenix Palladium, Lower Parel, Mumbai 400013",
        "Lower Parel", "Mumbai", "Maharashtra", "400013", "9876543210", "", "", ""]], "Locations")


# ---------------------------------------------------------------- all-company map

@router.get("/map")
def map_page(request: Request, user: User = Depends(current_user)):
    return redirect("/companies", view="map", company=request.query_params.get("company"))


@router.get("/map/data")
def map_data(request: Request, user: User = Depends(current_user), db: Session = Depends(get_db)):
    p = request.query_params
    q = select(Location).options(selectinload(Location.company)).where(Location.lat.is_not(None),
                                                                        Location.closed_at.is_(None))
    ids = [int(x) for x in p.getlist("company") if x.isdigit()]
    if p.get("group", "").isdigit():
        g = db.get(CompanyGroup, int(p["group"]))
        ids += [c.id for c in g.companies] if g else []
    if ids:
        q = q.where(Location.company_id.in_(ids))
    if p.get("state"):
        q = q.where(Location.state == p["state"])
    if p.get("city"):
        q = q.where(Location.city.ilike(f"%{p['city']}%"))
    if p.get("sample") == "1":
        q = q.where(Location.in_sample.is_(True))
    locs = db.scalars(q.limit(10000)).all()
    return JSONResponse([loc_json(l, with_company=True) for l in locs])


@router.get("/geocode-status")
def geocode_status(user: User = Depends(current_user)):
    return JSONResponse(geo.geo_progress)
