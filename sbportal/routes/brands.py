"""Brand tracker pages: Amazon sales (uploaded), Google Trends, Google reviews and store counts vs peers."""
from collections import defaultdict

from fastapi import APIRouter, Depends, HTTPException, Request
from sqlalchemy import delete, func, select
from sqlalchemy.orm import Session, selectinload

from .. import brands
from ..auth import admin_user, audit, current_user
from ..db import get_db
from ..models import Company, Location, ReviewSnapshot, SalesRow, SalesUpload, TrendPoint, User
from ..web import flash, read_form, redirect, render

router = APIRouter(prefix="/brands")


def _summaries(db, companies: list[Company]) -> list[dict]:
    """The numbers on each company's card: latest Amazon month, search momentum, reviews, stores.
    One query per kind of number for all companies together (not per company: the database is across the network)."""
    ids = [c.id for c in companies]
    sales: dict = defaultdict(dict)  # company -> month -> (units, revenue)
    for cid, month, units, revenue in db.execute(
            select(SalesRow.company_id, SalesRow.month, func.sum(SalesRow.units), func.sum(SalesRow.revenue))
            .where(SalesRow.company_id.in_(ids)).group_by(SalesRow.company_id, SalesRow.month)):
        sales[cid][month] = (units, revenue)
    trends: dict = defaultdict(list)
    for cid, term, week, value in db.execute(
            select(TrendPoint.company_id, TrendPoint.term, TrendPoint.week, TrendPoint.value)
            .where(TrendPoint.company_id.in_(ids)).order_by(TrendPoint.week)):
        trends[cid].append((term, week, value))
    snaps: dict = defaultdict(list)  # newest first
    for s in db.scalars(select(ReviewSnapshot).where(ReviewSnapshot.company_id.in_(ids))
                        .order_by(ReviewSnapshot.month.desc())):
        snaps[s.company_id].append(s)
    stores = dict(db.execute(select(Location.company_id, func.count()).where(
        Location.company_id.in_(ids), Location.closed_at.is_(None)).group_by(Location.company_id)).all())

    out = []
    for c in companies:
        card = {"company": c, "stores": stores.get(c.id, 0)}
        if sales[c.id]:
            last_month = max(sales[c.id])
            cur = sales[c.id][last_month]
            old = sales[c.id].get(brands.prev_month(last_month), (None, None))
            card["amazon"] = {"month": last_month, "units": cur[0], "revenue": cur[1],
                              "mom": ((cur[1] or cur[0] or 0) - (old[1] or old[0] or 0)) / (old[1] or old[0]) * 100
                              if (old[1] or old[0]) else None}
        ts = brands.monthly_trend(trends[c.id])
        if ts["series"]:
            mine = ts["series"][0]["values"]
            card["trend"] = {"term": ts["series"][0]["name"], "momentum": brands.momentum(mine),
                             "spark": [v for v in mine[-24:]]}
        s = snaps[c.id]
        if s:
            card["reviews"] = {"total": s[0].reviews, "rating": s[0].rating,
                               "added": s[0].reviews - s[1].reviews if len(s) > 1 else None}
        out.append(card)
    return out


@router.get("")
def brands_page(request: Request, user: User = Depends(current_user), db: Session = Depends(get_db)):
    cards = _summaries(db, brands.tracked(db))
    cards.sort(key=lambda s: (not s.get("amazon"), not s.get("trend"), s["company"].name.lower()))
    uploads = db.scalars(select(SalesUpload).options(selectinload(SalesUpload.uploaded_by))
                         .order_by(SalesUpload.id.desc()).limit(15)).all()
    companies = db.scalars(select(Company).where(Company.kind == "Company").order_by(Company.name)).all()
    from ..config import GOOGLE_MAPS_API_KEY
    return render(request, "brands/list.html", cards=cards, uploads=uploads, companies=companies,
                  progress=brands.progress, google=bool(GOOGLE_MAPS_API_KEY))


@router.post("/upload")
async def upload(request: Request, user: User = Depends(current_user), db: Session = Depends(get_db)):
    f = await read_form(request)
    files = f.files("file")
    if not files:
        flash(request, "Choose the sales file first (.xlsx or .csv).", "error")
        return redirect("/brands")
    total = 0
    for fl in files:
        try:
            res = brands.import_sales(db, fl.filename, await fl.read(), f.str("platform") or "Amazon",
                                      f.int("company_id"), f.str("metric") or "units", user.id)
        except Exception as e:
            db.rollback()
            flash(request, f"Couldn't read {fl.filename}: {e}", "error")
            continue
        if not res["rows"]:
            flash(request, f"{fl.filename}: no sales rows found. It needs a product (or brand / ASIN) column and either "
                           f"a month column with units or sales, or one column per month.", "error")
            continue
        total += res["rows"]
        msg = f"{fl.filename}: {res['note']}."
        if res["unassigned"]:
            msg += (f" {res['unassigned']} rows aren't linked to a company yet: pick the company on the upload form, "
                    f"or add a Company column.")
        flash(request, msg, "warn" if res["unassigned"] else "ok")
    audit(db, user, "import", "sales", None, f"{total} sales rows")
    db.commit()
    return redirect("/brands")


@router.post("/uploads/{uid}/delete")
def delete_upload(uid: int, request: Request, user: User = Depends(admin_user), db: Session = Depends(get_db)):
    up = db.get(SalesUpload, uid)
    if up:
        n = db.execute(delete(SalesRow).where(SalesRow.upload_id == uid)).rowcount
        audit(db, user, "delete", "sales", uid, f"{up.filename}: {n} rows")
        db.delete(up)
        db.commit()
        flash(request, f"Removed {up.filename} ({n} rows).")
    return redirect("/brands")


@router.post("/trends-refresh")
def trends_refresh(request: Request, user: User = Depends(current_user), db: Session = Depends(get_db)):
    if brands.progress["running"]:
        flash(request, "Already reading Google Trends.", "warn")
    else:
        ids = brands.trends_due(db) or [c.id for c in brands.tracked(db)]
        brands.start_trends(ids)
        flash(request, f"Reading Google Trends for {len(ids)} companies, about 10 seconds each. Refresh to see them.")
    return redirect("/brands")


def _get(db, cid) -> Company:
    c = db.get(Company, cid)
    if not c:
        raise HTTPException(404)
    return c


@router.get("/{cid}")
def brand_page(cid: int, request: Request, user: User = Depends(current_user), db: Session = Depends(get_db)):
    c = _get(db, cid)
    metric = "revenue" if request.query_params.get("metric") == "revenue" else "units"
    peers = brands.peers_of(db, c)
    ids = [c.id] + [p.id for p in peers]
    charts = {
        "amazon": brands.sales_series(db, ids, metric, "company"),
        "amazon_brands": brands.sales_series(db, [c.id], metric, "brand"),
        "trends": brands.trend_series(db, c.id),
        "reviews": brands.review_series(db, ids),
        "stores": brands.store_series(db, ids),
    }
    from ..config import GOOGLE_MAPS_API_KEY
    return render(request, "brands/view.html", c=c, peers=peers, charts=charts, metric=metric,
                  table=brands.sales_table(db, c.id, metric), terms=brands.default_terms(db, c),
                  summary=_summaries(db, [c])[0], progress=brands.progress, google=bool(GOOGLE_MAPS_API_KEY),
                  entity_order=[c.name] + [p.name for p in peers])


@router.post("/{cid}/settings")
async def brand_settings(cid: int, request: Request, user: User = Depends(current_user), db: Session = Depends(get_db)):
    c = _get(db, cid)
    f = await read_form(request)
    terms = [t.strip() for t in (f.str("trend_terms") or "").replace("\n", ",").split(",") if t.strip()][:5]
    c.trend_terms = ", ".join(terms) or None
    if "brands" in f.data:
        c.news_keywords = ", ".join(dict.fromkeys(
            t.strip() for t in (f.str("brands") or "").replace("\n", ",").split(",") if t.strip())) or None
    audit(db, user, "update", "company", c.id, f"{c.name}: trend terms {c.trend_terms or 'default'}")
    db.commit()
    if not brands.progress["running"]:
        brands.start_trends([c.id])
        flash(request, "Saved. Reading Google Trends for these searches now (about 10 seconds).")
    else:
        flash(request, "Saved. Google Trends is busy; these searches are read on the next run.")
    return redirect(f"/brands/{cid}")
