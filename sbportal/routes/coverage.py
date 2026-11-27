"""Companies we track: every company we've worked on (ideas, research library, the SB sheet) or chose to watch,
with its share price, results, earnings calls, filings and news on one page."""
from datetime import date, timedelta

from fastapi import APIRouter, Depends, HTTPException, Request
from sqlalchemy import delete, func, or_, select
from sqlalchemy.orm import Session, selectinload

from .. import markets, names as names_lookup, news
from ..auth import audit, current_user
from ..db import get_db
from ..models import (Company, Contact, Filing, NewsItem, PriceAlert, PriceBar, Project, QuarterResult, User,
                      company_research, now)
from ..web import flash, read_form, redirect, render

router = APIRouter()


def research(db, ids: list[int]) -> dict[int, list[Project]]:
    """Ideas and research notes per company: its own and the ones linked to it, latest first."""
    out: dict[int, dict[int, Project]] = {}
    own = db.execute(select(Project.company_id, Project).where(Project.company_id.in_(ids))).all()
    linked = db.execute(select(company_research.c.company_id, Project)
                        .join(Project, Project.id == company_research.c.project_id)
                        .where(company_research.c.company_id.in_(ids))).all()
    for cid, p in list(own) + list(linked):
        out.setdefault(cid, {})[p.id] = p
    when = lambda p: p.end_date or p.last_round_on or p.start_date or p.recurring_since or p.created_at.date()  # noqa: E731
    return {cid: sorted(ps.values(), key=when, reverse=True) for cid, ps in out.items()}


def work_state(ps: list[Project]) -> tuple[str, str]:
    """What we're doing on it: (label, pill colour)."""
    if any(p.section == "ideas" and p.is_recurring for p in ps):
        return "Recurring", "teal"
    if any(p.section == "ideas" and p.start_date and not p.end_date for p in ps):
        return "Open idea", "green"
    return ("Worked on", "grey") if ps else ("Watching", "blue")


def spark_path(closes: list[float], w: int = 96, h: int = 26) -> str:
    """SVG polyline points for a tiny price line."""
    if len(closes) < 2:
        return ""
    lo, hi = min(closes), max(closes)
    span = (hi - lo) or 1
    step = w / (len(closes) - 1)
    return " ".join(f"{i * step:.1f},{h - 2 - (v - lo) / span * (h - 4):.1f}" for i, v in enumerate(closes))


@router.get("/coverage")
def coverage_list(request: Request, user: User = Depends(current_user), db: Session = Depends(get_db)):
    p = request.query_params
    companies = db.scalars(markets.tracked_query().order_by(Company.name)).all()
    ids = [c.id for c in companies]
    res = research(db, ids)
    st, spark = markets.all_stats(db)
    since = date.today() - timedelta(days=760)
    quarters: dict[int, list] = {}
    for r in db.scalars(select(QuarterResult).where(QuarterResult.period >= since)):
        quarters.setdefault(r.company_id, []).append(r)
    calls: dict[int, Filing] = {}
    for f in db.scalars(select(Filing).where(Filing.kind == "concall").order_by(Filing.day)):
        calls[f.company_id] = f  # the latest wins
    recent_ann: dict[int, list] = {}
    for f in db.scalars(select(Filing).where(Filing.kind == "announcement",
                                             Filing.day >= date.today() - timedelta(days=45))):
        recent_ann.setdefault(f.company_id, []).append(f)
    month_ago = now() - timedelta(days=30)
    news_n = dict(db.execute(select(NewsItem.company_id, func.count()).where(
        NewsItem.kind.in_(("company", "brand")), func.coalesce(NewsItem.published_at, NewsItem.created_at) >= month_ago)
        .group_by(NewsItem.company_id)).all())
    fin_news: dict[int, NewsItem] = {}  # private companies: the latest story on their reported numbers
    for n in db.scalars(select(NewsItem).where(NewsItem.tags.like("%results%"), NewsItem.kind == "company")
                        .order_by(func.coalesce(NewsItem.published_at, NewsItem.created_at))):
        fin_news[n.company_id] = n
    alerts = db.scalars(select(PriceAlert).options(selectinload(PriceAlert.company))
                        .where(PriceAlert.day >= date.today() - timedelta(days=3))
                        .order_by(PriceAlert.day.desc(), PriceAlert.id.desc())).all()
    alert_ids = {a.company_id for a in alerts}

    rows = []
    for c in companies:
        ps = res.get(c.id, [])
        state, colour = work_state(ps)
        s = st.get(c.id)
        q = markets.with_yoy(quarters.get(c.id, []))
        closes = spark.get(c.id, [])
        rows.append({"c": c, "state": state, "colour": colour, "research": ps, "s": s, "q": q[0] if q else None,
                     "call": calls.get(c.id), "next": markets.next_results(recent_ann.get(c.id, [])),
                     "news": news_n.get(c.id, 0), "fin": fin_news.get(c.id) if not c.is_listed else None,
                     "spark": spark_path(closes), "spark_up": len(closes) > 1 and closes[-1] >= closes[0],
                     "alert": c.id in alert_ids, "sector": c.industry or next((x.industry for x in ps if x.industry), None)})
    # the price table is for listed companies; private ones have their own list (news and reported numbers)
    listed = [r for r in rows if r["c"].is_listed]
    private = [r for r in rows if not r["c"].is_listed]
    counts = {"all": len(listed), "active": sum(r["state"] in ("Recurring", "Open idea") for r in listed),
              "past": sum(r["state"] == "Worked on" for r in listed), "alerts": len(alert_ids), "private": len(private)}
    show = p.get("show") or "all"
    rows = private if show == "private" else listed
    keep = {"active": lambda r: r["state"] in ("Recurring", "Open idea"), "past": lambda r: r["state"] == "Worked on",
            "alerts": lambda r: r["alert"]}.get(show)
    if keep:
        rows = [r for r in rows if keep(r)]
    if p.get("q"):
        needle = p["q"].strip().lower()
        rows = [r for r in rows if needle in f"{r['c'].name} {r['c'].listed_name or ''} {r['c'].ticker or ''} "
                                             f"{r['sector'] or ''}".lower()]
    if p.get("sector"):
        rows = [r for r in rows if (r["sector"] or "") == p["sector"]]
    sort = p.get("sort") or "work"
    if sort in ("d1", "w1", "m1", "y1"):
        rows.sort(key=lambda r: (r["s"] is None or r["s"].get(sort) is None, -((r["s"] or {}).get(sort) or 0)))
    elif sort == "news":
        rows.sort(key=lambda r: -r["news"])
    elif sort == "name":
        rows.sort(key=lambda r: r["c"].name.lower())
    else:  # what we're on now first, then by name
        order = {"Recurring": 0, "Open idea": 0, "Watching": 1, "Worked on": 2}
        rows.sort(key=lambda r: (order[r["state"]], r["c"].name.lower()))
    sectors = sorted({r["sector"] for r in rows if r["sector"]} | ({p["sector"]} if p.get("sector") else set()))
    return render(request, "coverage/list.html", rows=rows, counts=counts, show=show, alerts=alerts, sectors=sectors,
                  status=markets.status, sort=sort)


def _get(db, cid) -> Company:
    c = db.get(Company, cid)
    if not c:
        raise HTTPException(404, "Company not found")
    return c


@router.get("/coverage/{cid}")
def coverage_view(cid: int, request: Request, user: User = Depends(current_user), db: Session = Depends(get_db)):
    c = _get(db, cid)
    bars = markets.bars_for(db, cid)
    s = markets.stats(bars[-400:]) if bars else None
    chart = [{"t": b.day.isoformat(), "o": b.open, "h": b.high, "l": b.low, "c": round(b.close, 2), "v": b.volume}
             for b in bars]
    alerts = db.scalars(select(PriceAlert).where(PriceAlert.company_id == cid,
                                                 PriceAlert.day >= date.today() - timedelta(days=365))
                        .order_by(PriceAlert.day.desc(), PriceAlert.id.desc())).all()
    results = markets.with_yoy(db.scalars(select(QuarterResult).where(QuarterResult.company_id == cid)).all())[:12]
    filings = db.scalars(select(Filing).where(Filing.company_id == cid)
                         .order_by(Filing.day.desc().nulls_last(), Filing.id.desc())).all()
    calls = [f for f in filings if f.kind == "concall"]
    anns = [f for f in filings if f.kind == "announcement"][:40]
    items = db.scalars(select(NewsItem).where(NewsItem.company_id == cid, NewsItem.kind.in_(("company", "brand")),
                                              or_(NewsItem.ai_keep.is_(None), NewsItem.ai_keep.is_(True)))
                       .order_by(func.coalesce(NewsItem.published_at, NewsItem.created_at).desc()).limit(60)).all()
    fin = [n for n in items if "results" in (n.tags or "")]
    ps = research(db, [cid]).get(cid, [])
    state, colour = work_state(ps)
    contacts = db.scalars(select(Contact).where(Contact.company_id == cid).order_by(Contact.name).limit(30)).all()
    w = next((x for x in news.watchlist(db) if x["company_id"] == cid), None)
    in_idea = any(p.section == "ideas" for p in ps if p.company_id == cid)
    from .. import vahan
    vs = vahan.company_series(db, vahan.makers_of(c))  # vehicle registrations, for auto companies
    suggest = vahan.suggest_makers(db, c) if c.vahan_makers is None else []
    return render(request, "coverage/view.html", c=c, s=s, chart=chart, alerts=alerts, results=results, calls=calls,
                  anns=anns, items=items, fin=fin, research=ps, state=state, colour=colour, contacts=contacts, w=w,
                  next_results=markets.next_results(anns), in_idea=in_idea, status=markets.status,
                  vs=vs, vahan_suggest=suggest,
                  marks=[{"t": a.day.isoformat(), "kind": a.kind, "text": a.text, "up": (a.value or 0) >= 0}
                         for a in alerts if a.kind in ("move", "unusual", "results", "volume")])


@router.post("/coverage/add")
async def coverage_add(request: Request, user: User = Depends(current_user), db: Session = Depends(get_db)):
    """Track a company: an existing record by its name, else a new one (listed ones take Screener's name)."""
    f = await read_form(request)
    typed = (f.str("name") or "").strip()
    if not typed:
        flash(request, "Type the company's name.", "error")
        return redirect("/coverage")
    c = db.scalar(select(Company).where(func.lower(Company.name) == typed.lower(), Company.kind == "Company"))
    info = names_lookup.resolve(typed)
    if c is None and info["name"] != typed:
        c = db.scalar(select(Company).where(func.lower(Company.name) == info["name"].lower(), Company.kind == "Company"))
    if c is None:
        c = Company(name=info["name"], kind="Company", source="Companies we track", created_by_id=user.id)
        db.add(c)
    c.tracked = True
    if info["listed"]:
        c.listed = c.listed or "Listed"
        c.ticker = c.ticker or info["ticker"]
        c.exchange = c.exchange or ("BSE" if (info["ticker"] or "").isdigit() else "NSE")
        c.listed_name = c.listed_name or info["name"]
        c.screener_url = c.screener_url or info["screener_url"]
    elif info["listed"] is False:
        c.listed = c.listed or "Private"
    c.industry = c.industry or f.str("sector")
    db.flush()
    audit(db, user, "update", "company", c.id, f"tracking {c.name}")
    db.commit()
    if c.is_listed:
        markets.run_now([c.id])
    flash(request, f"Tracking {c.name}" + (f" ({c.ticker}): reading its prices, results and filings now."
                                            if c.is_listed else " (private): news from tomorrow's check."))
    return redirect(f"/coverage/{c.id}")


@router.post("/coverage/{cid}/untrack")
def coverage_untrack(cid: int, request: Request, user: User = Depends(current_user), db: Session = Depends(get_db)):
    c = _get(db, cid)
    c.tracked = False
    audit(db, user, "update", "company", c.id, f"stopped tracking {c.name}")
    db.commit()
    flash(request, f"{c.name} is off the list. Its ideas and notes stay as they are.")
    return redirect("/coverage")


@router.post("/coverage/{cid}/listing")
async def coverage_listing(cid: int, request: Request, user: User = Depends(current_user),
                           db: Session = Depends(get_db)):
    """Correct how a company is listed (private / NSE symbol / BSE code / Screener page)."""
    c = _get(db, cid)
    f = await read_form(request)
    listed = f.str("listed") == "Listed"
    c.listed = "Listed" if listed else "Private"
    if listed:
        ticker = (f.str("ticker") or "").upper().strip() or None
        url = f.str("screener_url")
        if ticker != c.ticker or (url or None) != c.screener_url:
            c.screener_id, c.market_checked_at = None, None  # read again from the new page
            db.execute(delete(PriceBar).where(PriceBar.company_id == c.id))
        c.ticker = ticker
        c.exchange = "BSE" if (ticker or "").isdigit() else "NSE"
        c.listed_name = f.str("listed_name") or c.listed_name
        c.screener_url = url or (f"https://www.screener.in/company/{ticker}/" if ticker else None)
    audit(db, user, "update", "company", c.id, f"{c.name}: listing {c.listed} {c.ticker or ''}")
    db.commit()
    if c.is_listed:
        markets.run_now([c.id])
    flash(request, "Listing saved." + (" Reading prices and results again." if c.is_listed else ""))
    return redirect(f"/coverage/{cid}")


@router.post("/coverage/refresh")
def coverage_refresh(request: Request, user: User = Depends(current_user)):
    if markets.status["running"]:
        flash(request, "Already reading prices and results.", "warn")
    else:
        markets.run_now()
        flash(request, "Reading results, filings and prices for every listed company (a few minutes).")
    return redirect("/coverage")


@router.post("/coverage/{cid}/refresh")
def coverage_refresh_one(cid: int, request: Request, user: User = Depends(current_user)):
    markets.run_now([cid])
    flash(request, "Reading its prices, results and filings now. Refresh in a minute.")
    return redirect(f"/coverage/{cid}")
