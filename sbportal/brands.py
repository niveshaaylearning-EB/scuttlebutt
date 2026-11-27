"""Brand tracker: one page per company with Amazon sales (uploaded), Google search interest (Google Trends),
Google reviews across its stores, and its store count - each next to its peers, month on month.
"""
import calendar
import csv
import io
import json
import logging
import re
import threading
import time
from collections import defaultdict
from datetime import date, datetime, timedelta

import httpx
from sqlalchemy import delete, func, or_, select
from sqlalchemy.orm import selectinload

from . import config
from .db import session_scope
from .models import (Company, CompanyGroup, Location, Project, ReviewSnapshot, SalesRow, SalesUpload, TrendPoint,
                     now)
from .utils import norm_key

log = logging.getLogger("sbportal.brands")
progress = {"running": False, "current": None, "last": None, "error": None}
_lock = threading.Lock()


# ---------------------------------------------------------------- who we track

def tracked(db) -> list[Company]:
    """Open ideas + recurring list + every grouped company + anything with sales data."""
    from .automap import is_company_name
    ids = set(db.scalars(select(Project.company_id).where(
        Project.section == "ideas", Project.company_id.is_not(None),
        or_((Project.start_date.is_not(None)) & (Project.end_date.is_(None)),
            (Project.recurring_since.is_not(None)) & (Project.recurring_until.is_(None))))))
    for g in db.scalars(select(CompanyGroup).options(selectinload(CompanyGroup.companies))):
        ids |= {c.id for c in g.companies}
    ids |= set(db.scalars(select(SalesRow.company_id).where(SalesRow.company_id.is_not(None)).distinct()))
    rows = db.scalars(select(Company).where(Company.id.in_(ids)).order_by(Company.name)).all()
    return [c for c in rows if is_company_name(c.name)]


def _split(s: str | None) -> list[str]:
    return [x.strip() for x in re.split(r"[,\n]", s or "") if x.strip()]


def peers_of(db, c: Company) -> list[Company]:
    """Its competitors (from the company page), else the other companies in its groups."""
    out = []
    for n in _split(c.competitors):
        p = db.scalar(select(Company).where(func.lower(Company.name) == n.lower()))
        if p and p.id != c.id and p not in out:
            out.append(p)
    if not out:
        for g in db.scalars(select(CompanyGroup).where(CompanyGroup.companies.any(Company.id == c.id))):
            out += [x for x in g.companies if x.id != c.id and x not in out]
    return out


COMPANY_WORDS = re.compile(r"(?i)\s+(energy|auto|automotive|motors?|technologies|tech|foods?|industries|enterprises|"
                           r"international|group|retail|lifestyle|ventures|brands?|labs?|india|ltd|limited|pvt|"
                           r"private|corporation|corp|co)\.?$")


def search_name(name: str) -> str:
    """What people type into Google: 'Ather Energy' -> 'Ather', 'Bgauss Auto' -> 'Bgauss', 'Ola Electric' stays."""
    s = re.sub(r"\s*\(.*?\)", "", name).strip()
    for _ in range(3):
        shorter = COMPANY_WORDS.sub("", s).strip()
        if not shorter or shorter == s:
            break
        s = shorter
    return s


def default_terms(db, c: Company) -> list[str]:
    if _split(c.trend_terms):
        return _split(c.trend_terms)[:5]
    terms = [search_name(c.name)] + [search_name(p.name) for p in peers_of(db, c)]
    terms += [search_name(n) for n in _split(c.competitors)]
    return list(dict.fromkeys(t for t in terms if t))[:5]  # Google Trends compares at most five


# ---------------------------------------------------------------- Google Trends

def fetch_trends(company_id: int) -> str:
    """Five years of weekly search interest in India for the company and its peers, on one shared 0-100 scale."""
    with session_scope() as db:
        c = db.get(Company, company_id)
        terms = default_terms(db, c)
    if not terms:
        return "no search terms"
    with httpx.Client(headers={"User-Agent": config.BROWSER_UA, "Accept-Language": "en-IN,en"}, timeout=40,
                      follow_redirects=True) as h:
        h.get("https://trends.google.com/trends/?geo=IN")
        req = {"comparisonItem": [{"keyword": t, "geo": "IN", "time": "today 5-y"} for t in terms],
               "category": 0, "property": ""}
        r = h.get("https://trends.google.com/trends/api/explore",
                  params={"hl": "en-IN", "tz": "-330", "req": json.dumps(req)})
        if r.status_code == 429:
            raise RuntimeError("Google Trends asked us to slow down; will retry later")
        r.raise_for_status()
        widgets = json.loads(r.text[r.text.find("{"):])["widgets"]
        w = next(x for x in widgets if x["id"] == "TIMESERIES")
        time.sleep(2)
        r2 = h.get("https://trends.google.com/trends/api/widgetdata/multiline",
                   params={"hl": "en-IN", "tz": "-330", "req": json.dumps(w["request"]), "token": w["token"]})
        r2.raise_for_status()
        points = json.loads(r2.text[r2.text.find("{"):])["default"]["timelineData"]
    with session_scope() as db:
        db.execute(delete(TrendPoint).where(TrendPoint.company_id == company_id))  # values are relative: replace
        for p in points:
            week = datetime.fromtimestamp(int(p["time"])).date()
            for term, v, has in zip(terms, p["value"], p.get("hasData", [True] * len(terms))):
                if has:
                    db.add(TrendPoint(company_id=company_id, term=term, week=week, value=int(v)))
    return f"{len(points)} weeks for {', '.join(terms)}"


def trends_due(db) -> list[int]:
    last = dict(db.execute(select(TrendPoint.company_id, func.max(TrendPoint.fetched_at)).group_by(TrendPoint.company_id)).all())
    cutoff = now() - timedelta(days=28)
    return [c.id for c in tracked(db) if last.get(c.id) is None or last[c.id] < cutoff]


# ---------------------------------------------------------------- Google reviews

def snapshot_reviews(db) -> int:
    """This month's totals per tracked company from its stores' Google ratings (refreshed with each store
    refresh when a Google Maps key is set). One row per company per month, overwritten until the month ends."""
    month = date.today().replace(day=1)
    n = 0
    for c in tracked(db):
        rows = db.execute(select(Location.rating, Location.reviews_count).where(
            Location.company_id == c.id, Location.closed_at.is_(None), Location.reviews_count.is_not(None))).all()
        if not rows:
            continue
        total = sum(r[1] or 0 for r in rows)
        rating = (sum((r[0] or 0) * (r[1] or 0) for r in rows) / total) if total else None
        snap = db.scalar(select(ReviewSnapshot).where(ReviewSnapshot.company_id == c.id, ReviewSnapshot.month == month))
        if snap is None:
            snap = ReviewSnapshot(company_id=c.id, month=month)
            db.add(snap)
        snap.stores, snap.reviews, snap.rating, snap.taken_at = len(rows), total, rating, now()
        n += 1
    return n


# ---------------------------------------------------------------- Amazon sales upload

HEADERS = {
    "month": r"^(month|date|period|mon|month ?year|year ?month|reporting month)$",
    "brand": r"^(brand|brand name|brands)$",
    "product": r"^(product|product name|title|item|item name|sku name|name|description|product title|listing)$",
    "asin": r"^(asin|sku|product id|item id|parent asin|child asin)$",
    "company": r"^(company|parent company|manufacturer|listed company|group)$",
    "category": r"^(category|sub ?category|segment)$",
    "units": r"^(units?|units sold|qty|quantity|volume|sales units|unit sales|est\.? ?units|estimated units|orders)$",
    "revenue": r"^(revenue|sales|sales value|gmv|value|amount|sales amount|est\.? ?revenue|estimated revenue|"
               r"revenue \(?(inr|rs|₹)\)?|sales \(?(inr|rs|₹)\)?)$",
    "price": r"^(price|asp|avg\.? price|average price|mrp|selling price)$",
    "rating": r"^(rating|stars|avg\.? rating|average rating)$",
    "reviews": r"^(reviews|review count|ratings|ratings count|no\.? of ratings|number of reviews)$",
    "rank": r"^(bsr|rank|best ?seller rank|sales rank)$",
}
MONTHS = {m.lower(): i for i, m in enumerate(calendar.month_abbr) if m}


def as_month(v) -> date | None:
    """2026-04-01 / 'Apr-26' / 'April 2026' / '04/2026' / '2026-04' -> date(2026, 4, 1)."""
    if isinstance(v, datetime):
        return v.date().replace(day=1)
    if isinstance(v, date):
        return v.replace(day=1)
    s = str(v or "").strip().lower().replace("'", " ")
    m = re.fullmatch(r"([a-z]{3})[a-z]*[\s\-/.,]*(\d{2}|\d{4})", s)
    if m and m.group(1) in MONTHS:
        y = int(m.group(2))
        return date(y + 2000 if y < 100 else y, MONTHS[m.group(1)], 1)
    m = re.fullmatch(r"(\d{4})[\-/.](\d{1,2})(?:[\-/.]\d{1,2})?", s)
    if m and 1 <= int(m.group(2)) <= 12:
        return date(int(m.group(1)), int(m.group(2)), 1)
    m = re.fullmatch(r"(?:\d{1,2}[\-/.])?(\d{1,2})[\-/.](\d{4})", s)
    if m and 1 <= int(m.group(1)) <= 12:
        return date(int(m.group(2)), int(m.group(1)), 1)
    return None


def as_number(v) -> float | None:
    if v is None or v == "":
        return None
    if isinstance(v, (int, float)):
        return float(v)
    s = str(v).strip().lower().replace(",", "").replace("₹", "").replace("rs.", "").replace("rs", "").strip()
    mult = 1.0
    if re.search(r"\b(cr|crore|crores)\b", s):
        mult, s = 1e7, re.sub(r"\b(cr|crore|crores)\b", "", s)
    elif re.search(r"\b(l|lakh|lakhs|lac|lacs)\b", s):
        mult, s = 1e5, re.sub(r"\b(l|lakh|lakhs|lac|lacs)\b", "", s)
    elif s.endswith("k"):
        mult, s = 1e3, s[:-1]
    try:
        return float(s.strip()) * mult
    except ValueError:
        return None


def read_table(filename: str, data: bytes) -> list[list]:
    if filename.lower().endswith((".xlsx", ".xlsm")):
        import openpyxl
        wb = openpyxl.load_workbook(io.BytesIO(data), data_only=True, read_only=True)
        rows = []
        for ws in wb.worksheets:  # every sheet; header detection runs per block
            sheet = [list(r) for r in ws.iter_rows(values_only=True)]
            if rows and sheet:
                rows.append([])
            rows += sheet
        return rows
    text = data.decode("utf-8-sig", errors="replace")
    return [r for r in csv.reader(io.StringIO(text))]


def _header_map(row: list) -> tuple[dict, dict]:
    cols, month_cols = {}, {}
    for i, v in enumerate(row):
        h = re.sub(r"\s+", " ", str(v or "")).strip().lower()
        if not h:
            continue
        mo = as_month(v) if not re.fullmatch(HEADERS["month"], h) else None
        if mo:
            month_cols[i] = mo
            continue
        for field, rx in HEADERS.items():
            if field not in cols and re.fullmatch(rx, h):
                cols[field] = i
                break
    return cols, month_cols


def parse_sales(rows: list[list], wide_metric: str = "units") -> tuple[list[dict], str]:
    """Rows of {month, brand, product, asin, company, units, revenue, ...}. Works for a long table (one row per
    product per month) or a wide one (products down, months across)."""
    out, layout = [], "unknown"
    i = 0
    while i < len(rows):
        cols, month_cols = _header_map(rows[i]) if rows[i] else ({}, {})
        long_ok = "month" in cols and ("product" in cols or "brand" in cols or "asin" in cols) and \
            any(k in cols for k in ("units", "revenue", "rank", "reviews"))
        wide_ok = len(month_cols) >= 2 and ("product" in cols or "brand" in cols or "asin" in cols)
        if not (long_ok or wide_ok):
            i += 1
            continue
        layout = "long" if long_ok else "wide"
        j = i + 1
        while j < len(rows) and any(c not in (None, "") for c in rows[j]):
            r = rows[j]
            get = lambda f: r[cols[f]] if f in cols and cols[f] < len(r) else None
            base = {"brand": get("brand"), "product": get("product") or get("brand") or get("asin"),
                    "asin": get("asin"), "company": get("company"), "category": get("category")}
            if not base["product"]:
                j += 1
                continue
            if long_ok:
                mo = as_month(get("month"))
                if mo:
                    out.append({**base, "month": mo, "units": as_number(get("units")),
                                "revenue": as_number(get("revenue")), "price": as_number(get("price")),
                                "rating": as_number(get("rating")), "reviews": as_number(get("reviews")),
                                "rank": as_number(get("rank"))})
            else:
                for ci, mo in month_cols.items():
                    v = as_number(r[ci]) if ci < len(r) else None
                    if v is not None:
                        out.append({**base, "month": mo, wide_metric: v})
            j += 1
        i = j
    return out, layout


def _company_for(db, name: str | None, brand: str | None, default_id: int | None) -> int | None:
    for n in (name, brand):
        if not n:
            continue
        c = db.scalar(select(Company).where(func.lower(Company.name) == str(n).strip().lower()))
        if c:
            return c.id
    if brand:
        b = str(brand).strip().lower()
        for c in db.scalars(select(Company).where(Company.news_keywords.is_not(None))):
            if b in [x.lower() for x in _split(c.news_keywords)]:
                return c.id
        c = db.scalar(select(Company).where(func.lower(Company.name).like(f"{b}%")))
        if c:
            return c.id
    return default_id


def import_sales(db, filename: str, data: bytes, platform: str, default_company_id: int | None,
                 wide_metric: str, user_id: int | None) -> dict:
    parsed, layout = parse_sales(read_table(filename, data), wide_metric)
    if not parsed:
        return {"rows": 0, "layout": layout}
    up = SalesUpload(filename=filename[:300], platform=platform, uploaded_by_id=user_id)
    db.add(up)
    db.flush()
    added = replaced = unassigned = 0
    months, companies = set(), set()
    for p in parsed:
        product = str(p["product"]).strip()[:400]
        brand = str(p["brand"]).strip()[:150] if p.get("brand") else None
        asin = str(p["asin"]).strip()[:20] if p.get("asin") else None
        key = (asin or norm_key(f"{brand or ''} {product}"))[:200]
        cid = _company_for(db, p.get("company"), brand, default_company_id)
        row = db.scalar(select(SalesRow).where(SalesRow.platform == platform, SalesRow.product_key == key,
                                               SalesRow.month == p["month"]))
        if row is None:
            row = SalesRow(platform=platform, product_key=key, month=p["month"], product=product)
            db.add(row)
            added += 1
        else:
            replaced += 1
        row.product, row.brand, row.asin, row.company_id, row.upload_id = product, brand, asin, cid, up.id
        row.category = str(p["category"])[:150] if p.get("category") else row.category
        for f in ("units", "revenue", "price", "rating"):
            if p.get(f) is not None:
                setattr(row, f, p[f])
        for f in ("reviews", "rank"):
            if p.get(f) is not None:
                setattr(row, f, int(p[f]))
        months.add(p["month"])
        unassigned += cid is None
        if cid:
            companies.add(cid)
            c = db.get(Company, cid)
            if brand and brand.lower() not in [x.lower() for x in _split(c.news_keywords)] and \
                    norm_key(brand) != norm_key(c.name):
                c.news_keywords = ", ".join(_split(c.news_keywords) + [brand])  # its brands go on the news watch too
    up.rows = added + replaced
    up.note = (f"{layout} layout, {len(months)} months ({min(months):%b %Y} to {max(months):%b %Y}), "
               f"{added} new and {replaced} updated rows")
    return {"rows": up.rows, "added": added, "replaced": replaced, "layout": layout, "months": len(months),
            "companies": len(companies), "note": up.note, "unassigned": unassigned}


# ---------------------------------------------------------------- series for the charts

def prev_month(d: date) -> date:
    return date(d.year - (d.month == 1), (d.month - 2) % 12 + 1, 1)


def month_range(first: date, last: date) -> list[date]:
    out, d = [], first.replace(day=1)
    while d <= last:
        out.append(d)
        d = date(d.year + (d.month == 12), d.month % 12 + 1, 1)
    return out


def sales_series(db, company_ids: list[int], metric: str = "units", by: str = "company") -> dict:
    """{labels: [...months], series: [{name, values}]} for units or revenue, per company or per brand."""
    col = SalesRow.revenue if metric == "revenue" else SalesRow.units
    key = {"company": SalesRow.company_id, "brand": SalesRow.brand, "product": SalesRow.product}[by]
    rows = db.execute(select(key, SalesRow.month, func.sum(col)).where(SalesRow.company_id.in_(company_ids))
                      .group_by(key, SalesRow.month)).all()
    if not rows:
        return {"labels": [], "series": []}
    months = month_range(min(r[1] for r in rows), max(r[1] for r in rows))
    data: dict = defaultdict(dict)
    for k, m, v in rows:
        data[k][m] = v
    names = {c.id: c.name for c in db.scalars(select(Company).where(Company.id.in_(company_ids)))}
    order = sorted(data, key=lambda k: (k != company_ids[0], -sum(v or 0 for v in data[k].values()))) if by == "company" \
        else sorted(data, key=lambda k: -sum(v or 0 for v in data[k].values()))
    series = [{"name": names.get(k, k) if by == "company" else (k or "Unbranded"),
               "values": [data[k].get(m) for m in months]} for k in order]
    if len(series) > 6:  # never invent a 7th colour: fold the tail into "Other"
        other = [sum(s["values"][i] or 0 for s in series[5:]) for i in range(len(months))]
        series = series[:5] + [{"name": "Other", "values": other}]
    return {"labels": [m.strftime("%b %y") for m in months], "series": series}


def sales_table(db, company_id: int, metric: str = "units") -> dict:
    """Products down, last 12 months across, with month-on-month change on the latest month."""
    col = SalesRow.revenue if metric == "revenue" else SalesRow.units
    rows = db.execute(select(SalesRow.product, SalesRow.brand, SalesRow.month, col).where(
        SalesRow.company_id == company_id)).all()
    if not rows:
        return {"months": [], "rows": []}
    months = month_range(min(r[2] for r in rows), max(r[2] for r in rows))[-12:]
    prod: dict = defaultdict(dict)
    brand = {}
    for p, b, m, v in rows:
        prod[p][m] = v
        brand[p] = b
    out = []
    for p, vals in prod.items():
        last, prev = vals.get(months[-1]), vals.get(months[-2]) if len(months) > 1 else None
        mom = ((last - prev) / prev * 100) if last is not None and prev else None
        out.append({"product": p, "brand": brand[p], "values": [vals.get(m) for m in months], "mom": mom,
                    "last": last or 0})
    out.sort(key=lambda r: -r["last"])
    return {"months": [m.strftime("%b %y") for m in months], "rows": out}


def trend_series(db, company_id: int) -> dict:
    """Monthly average search interest per term (weekly data averaged into months)."""
    rows = db.execute(select(TrendPoint.term, TrendPoint.week, TrendPoint.value).where(
        TrendPoint.company_id == company_id).order_by(TrendPoint.week)).all()
    if not rows:
        return {"labels": [], "series": [], "fetched": None}
    fetched = db.scalar(select(func.max(TrendPoint.fetched_at)).where(TrendPoint.company_id == company_id))
    return {**monthly_trend(rows), "fetched": fetched}


def monthly_trend(rows) -> dict:
    """(term, week, value) rows ordered by week -> monthly averages per term."""
    if not rows:
        return {"labels": [], "series": []}
    acc: dict = defaultdict(lambda: defaultdict(list))
    terms = []
    for t, w, v in rows:
        acc[t][w.replace(day=1)].append(v)
        if t not in terms:
            terms.append(t)
    months = month_range(min(r[1] for r in rows), max(r[1] for r in rows))
    return {"labels": [m.strftime("%b %y") for m in months],
            "series": [{"name": t, "values": [round(sum(acc[t][m]) / len(acc[t][m]), 1) if acc[t][m] else None
                                               for m in months]} for t in terms]}


def momentum(values: list) -> float | None:
    """Last 3 months vs the 3 before, in %."""
    v = [x for x in values if x is not None]
    if len(v) < 6 or not sum(v[-6:-3]):
        return None
    return (sum(v[-3:]) - sum(v[-6:-3])) / sum(v[-6:-3]) * 100


def review_series(db, company_ids: list[int]) -> dict:
    rows = db.execute(select(ReviewSnapshot.company_id, ReviewSnapshot.month, ReviewSnapshot.reviews,
                             ReviewSnapshot.rating, ReviewSnapshot.stores)
                      .where(ReviewSnapshot.company_id.in_(company_ids))).all()
    if not rows:
        return {"labels": [], "series": [], "latest": {}}
    months = month_range(min(r[1] for r in rows), max(r[1] for r in rows))
    names = {c.id: c.name for c in db.scalars(select(Company).where(Company.id.in_(company_ids)))}
    by: dict = defaultdict(dict)
    latest = {}
    for cid, m, n, rating, stores in rows:
        by[cid][m] = n
        if cid not in latest or m > latest[cid]["month"]:
            latest[cid] = {"month": m, "reviews": n, "rating": rating, "stores": stores}
    order = [i for i in company_ids if i in by]
    return {"labels": [m.strftime("%b %y") for m in months], "latest": latest,
            "series": [{"name": names[i], "values": [by[i].get(m) for m in months]} for i in order]}


def store_series(db, company_ids: list[int], months_back: int = 12) -> dict:
    """Open stores at each month end, from when each store was first seen and (if so) closed."""
    today = date.today()
    y, m = today.year, today.month - (months_back - 1)
    while m <= 0:
        m, y = m + 12, y - 1
    months = month_range(date(y, m, 1), today.replace(day=1))
    names = {c.id: c.name for c in db.scalars(select(Company).where(Company.id.in_(company_ids)))}
    rows = db.execute(select(Location.company_id, func.coalesce(Location.first_seen_at, Location.created_at),
                             Location.closed_at).where(Location.company_id.in_(company_ids))).all()
    series = []
    for cid in company_ids:
        locs = [(s, e) for c, s, e in rows if c == cid]
        if not locs:
            continue
        vals = []
        for m in months:
            end = datetime(m.year, m.month, calendar.monthrange(m.year, m.month)[1], 23, 59)
            vals.append(sum(1 for s, e in locs if s and s <= end and (e is None or e > end)) or None)
        series.append({"name": names[cid], "values": vals})
    # start where tracking starts: months where no company has a count yet add nothing
    first = next((i for i in range(len(months)) if any(s["values"][i] for s in series)), len(months) - 1)
    for s in series:
        s["values"] = s["values"][first:]
    return {"labels": [m.strftime("%b %y") for m in months[first:]], "series": series}


# ---------------------------------------------------------------- background

def run_monthly():
    if not _lock.acquire(blocking=False):
        return
    progress["running"] = True
    try:
        with session_scope() as db:
            snapshot_reviews(db)
            due = trends_due(db)
        for cid in due:
            progress["current"] = cid
            try:
                fetch_trends(cid)
                progress["error"] = None
            except Exception as e:
                progress["error"] = str(e)[:200]
                log.info("trends for %s: %s", cid, e)
                if "slow down" in str(e):
                    break
            time.sleep(12)  # Google Trends is strict about pace
    finally:
        progress.update(running=False, current=None, last=now())
        _lock.release()


def _loop():
    time.sleep(600)
    while True:
        try:
            run_monthly()
        except Exception:
            log.exception("brand tracker loop")
        time.sleep(12 * 3600)


def start_background():
    threading.Thread(target=_loop, name="brands-loop", daemon=True).start()


def start_trends(ids: list[int]):
    def go():
        if not _lock.acquire(blocking=False):
            return
        progress["running"] = True
        try:
            for cid in ids:
                progress["current"] = cid
                try:
                    fetch_trends(cid)
                    progress["error"] = None
                except Exception as e:
                    progress["error"] = str(e)[:200]
                time.sleep(8)
        finally:
            progress.update(running=False, current=None, last=now())
            _lock.release()
    threading.Thread(target=go, name="trends", daemon=True).start()
