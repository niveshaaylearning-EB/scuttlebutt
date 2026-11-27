"""Trips & spend: what field work costs, per idea.

One short form per trip: where, when, the ideas it covered, who went, and what it cost under five headings
(Travel, Stay, Food, Local travel, Other). The cost is split across the trip's ideas: equally, or by the shares
set on the trip (e.g. days spent: 2 for Acme, 1 for Brightline). Bills themselves live in the reimbursement portal.

Everyone logs their trips; the spend summaries (by idea, month, person, city) are for admins.
"""
from datetime import date

from fastapi import APIRouter, Depends, HTTPException, Request
from sqlalchemy import func, or_, select
from sqlalchemy.orm import Session, selectinload

from .. import config
from ..auth import audit, current_user
from ..db import get_db
from ..exports import stamp, xlsx_response
from ..models import ON_TEAM, Expense, Meeting, Project, Trip, TripIdea, User
from ..utils import fy_quarter, quarter_key
from ..web import flash, read_form, redirect, render
from .tracker import quarter_bounds

router = APIRouter(prefix="/spend")
CATS = config.EXPENSE_CATEGORIES


def period_bounds(period: str) -> tuple[date | None, date | None, str]:
    """'q:Q3FY27' / 'fy:27' / 'all'."""
    if period.startswith("q:"):
        s, e = quarter_bounds(period[2:])
        return s, e, period[2:]
    if period.startswith("fy:") and period[3:].isdigit():
        fy = 2000 + int(period[3:])
        return date(fy - 1, 4, 1), date(fy, 3, 31), f"FY{period[3:]}"
    return None, None, "All time"


def period_options() -> list[tuple[str, str]]:
    q = fy_quarter(date.today())
    fy, n = quarter_key(q)
    last_q = f"Q{n - 1}FY{fy:02d}" if n > 1 else f"Q4FY{fy - 1:02d}"
    return [(f"fy:{fy:02d}", f"This year (FY{fy:02d})"), (f"q:{q}", f"This quarter ({q})"),
            (f"q:{last_q}", f"Last quarter ({last_q})"), (f"fy:{fy - 1:02d}", f"Last year (FY{fy - 1:02d})"),
            ("all", "All time")]


def trip_day(t: Trip) -> date:
    return t.start_date or t.created_at.date()


def amounts(t: Trip) -> dict[str, float]:
    """{heading: rupees} for one trip."""
    out: dict[str, float] = {}
    for e in t.expenses:
        out[e.category] = out.get(e.category, 0) + (e.amount or 0)
    return out


def allocate(expenses) -> list[tuple[Expense, Project | None, float]]:
    """(cost line, idea, rupees): marked for an idea = all of it there; otherwise split by the trip's shares;
    a trip with no idea set = not tied to an idea (None)."""
    out = []
    for e in expenses:
        if e.project_id:
            out.append((e, e.project, e.amount or 0))
            continue
        ideas = [t for t in (e.trip.ideas if e.trip else []) if (t.weight or 0) > 0]
        total = sum(t.weight for t in ideas)
        if not ideas or total <= 0:
            out.append((e, None, e.amount or 0))
            continue
        for t in ideas:
            out.append((e, t.project, (e.amount or 0) * t.weight / total))
    return out


def _ideas(db) -> list[Project]:
    """Ideas a trip can be for: open new ideas and the recurring list (a closed one stays on trips already saved)."""
    return db.scalars(select(Project).where(Project.section == "ideas", or_(
        Project.start_date.is_not(None) & Project.end_date.is_(None),
        Project.recurring_since.is_not(None) & Project.recurring_until.is_(None))).order_by(Project.title)).all()


def _team(db):
    return db.scalars(select(User).where(ON_TEAM).order_by(User.full_name)).all()


def _trips(db, start: date | None, end: date | None) -> list[Trip]:
    rows = db.scalars(select(Trip).options(selectinload(Trip.people), selectinload(Trip.expenses),
                                           selectinload(Trip.ideas).selectinload(TripIdea.project))
                      .order_by(Trip.start_date.desc().nulls_last(), Trip.id.desc())).all()
    return [t for t in rows if (start is None or trip_day(t) >= start) and (end is None or trip_day(t) <= end)]


def summaries(db, trips: list[Trip], start, end) -> dict:
    expenses = [e for t in trips for e in t.expenses]
    by_idea: dict = {}
    for e, p, amt in allocate(expenses):
        row = by_idea.setdefault(p.id if p else None, {"project": p, "total": 0.0, "cats": {}, "trips": set()})
        row["total"] += amt
        row["cats"][e.category] = row["cats"].get(e.category, 0) + amt
        row["trips"].add(e.trip_id)
    q = select(Meeting.project_id, func.count()).where(Meeting.project_id.is_not(None))
    if start:
        q = q.where(Meeting.meeting_date >= start)
    if end:
        q = q.where(Meeting.meeting_date <= end)
    meetings = dict(db.execute(q.group_by(Meeting.project_id)).all())
    for key, row in by_idea.items():
        row["meetings"] = meetings.get(key, 0) if key else 0
    months: dict = {}
    people: dict = {}
    cities: dict = {}
    for t in trips:
        cost = t.total
        m = trip_day(t).replace(day=1)
        months.setdefault(m, {"total": 0.0, "cats": {}, "trips": 0})
        months[m]["total"] += cost
        months[m]["trips"] += 1
        for c, v in amounts(t).items():
            months[m]["cats"][c] = months[m]["cats"].get(c, 0) + v
        for u in t.people:  # a trip's cost shared equally by the people on it
            row = people.setdefault(u.full_name, {"total": 0.0, "trips": 0})
            row["total"] += cost / len(t.people)
            row["trips"] += 1
        city = t.city or "City not set"
        cities.setdefault(city, {"total": 0.0, "trips": 0})
        cities[city]["total"] += cost
        cities[city]["trips"] += 1
    cats = {c: sum(e.amount or 0 for e in expenses if e.category == c) for c in CATS}
    return {"ideas": sorted(by_idea.values(), key=lambda r: (r["project"] is None, -r["total"])),
            "months": dict(sorted(months.items(), reverse=True)),
            "people": dict(sorted(people.items(), key=lambda kv: -kv[1]["total"])),
            "cities": dict(sorted(cities.items(), key=lambda kv: -kv[1]["total"])),
            "cats": cats, "total": sum(e.amount or 0 for e in expenses)}


@router.get("")
def spend_page(request: Request, user: User = Depends(current_user), db: Session = Depends(get_db)):
    p = request.query_params
    options = period_options()
    period = p.get("period") or options[0][0]
    start, end, label = period_bounds(period)
    tab = p.get("tab") or "trips"
    if tab != "trips" and not user.is_admin:
        tab = "trips"
    trips = _trips(db, start, end)
    summary = summaries(db, trips, start, end) if user.is_admin else None
    return render(request, "spend/list.html", trips=trips, summary=summary, tab=tab, period=period,
                  period_label=label, options=options, ideas=_ideas(db), team=_team(db), cats=CATS,
                  amounts=amounts, today_iso=date.today().isoformat())


@router.get("/export.xlsx")
def spend_export(request: Request, user: User = Depends(current_user), db: Session = Depends(get_db)):
    if not user.is_admin:
        raise HTTPException(403)
    start, end, label = period_bounds(request.query_params.get("period") or "all")
    rows = []
    for t in _trips(db, start, end):
        a = amounts(t)
        shares = [(ti.project.title if ti.project else "?", ti.weight or 0) for ti in t.ideas]
        total_w = sum(w for _, w in shares) or 1
        rows.append([trip_day(t), t.city or "", ", ".join(u.full_name for u in t.people)]
                    + [round(a.get(c, 0)) for c in CATS] + [round(t.total),
                    ", ".join(f"{n} {t.total * w / total_w:,.0f}" for n, w in shares)])
    return xlsx_response(f"Trips {label} {stamp()}.xlsx", ["Date", "City", "Who went"] + [f"{c} (₹)" for c in CATS]
                         + ["Total (₹)", "Split across ideas (₹)"], rows, "Trips")


# ---------------------------------------------------------------- trips

def _trip(db, tid) -> Trip:
    t = db.get(Trip, tid)
    if not t:
        raise HTTPException(404, "Trip not found")
    return t


def _rupees(raw: str | None) -> float | None:
    try:
        v = float((raw or "").replace(",", "").replace("₹", "").strip())
        return v if v > 0 else None
    except ValueError:
        return None


def _apply(db, t: Trip, f, user: User):
    """Where, when, ideas (with their shares), who went, and the amount under each heading."""
    t.city = f.str("city")
    t.start_date = f.date("start_date") or t.start_date or date.today()
    t.end_date = f.date("end_date") or t.start_date
    people = db.scalars(select(User).where(User.id.in_(f.ints("people")))).all()
    t.people = people or t.people or [user]
    keep = set(f.ints("ideas"))
    for ti in list(t.ideas):
        if ti.project_id not in keep:
            t.ideas.remove(ti)
    have = {ti.project_id for ti in t.ideas}
    for pid in keep - have:
        t.ideas.append(TripIdea(project_id=pid, weight=1))
    for ti in t.ideas:
        raw = f.str(f"weight_{ti.project_id}")
        try:
            ti.weight = max(0.0, float(raw)) if raw is not None else (ti.weight or 1)
        except ValueError:
            pass
    old = {e.category: e for e in t.expenses}
    for c in CATS:
        v = _rupees(f.str(f"amt_{c}"))
        if v is None and c in old:
            t.expenses.remove(old[c])
        elif v is not None and c in old:
            old[c].amount, old[c].spent_on = v, t.start_date
        elif v is not None:
            t.expenses.append(Expense(category=c, amount=v, spent_on=t.start_date, created_by_id=user.id))


@router.post("/trips/new")
async def trip_new(request: Request, user: User = Depends(current_user), db: Session = Depends(get_db)):
    f = await read_form(request)
    if not f.ints("ideas"):
        flash(request, "Tick the idea(s) the trip was for.", "error")
        return redirect("/spend")
    if not any(_rupees(f.str(f"amt_{c}")) for c in CATS):
        flash(request, "Put in what it cost (any of travel, stay, food, local travel, other).", "error")
        return redirect("/spend")
    t = Trip(created_by_id=user.id)
    db.add(t)
    _apply(db, t, f, user)
    db.flush()
    audit(db, user, "create", "trip", t.id, f"{t.city or 'trip'} {t.start_date}: ₹{t.total:,.0f} for "
          + ", ".join(ti.project.title for ti in t.ideas if ti.project))
    db.commit()
    split = len(t.ideas)
    flash(request, f"Trip saved: ₹{t.total:,.0f}" + (f", split across {split} ideas." if split > 1 else "."))
    return redirect("/spend")


@router.get("/trips/{tid}")
def trip_view(tid: int, request: Request, user: User = Depends(current_user), db: Session = Depends(get_db)):
    t = _trip(db, tid)
    split: dict = {}
    for e, prj, amt in allocate(t.expenses):
        split[prj.id if prj else None] = split.get(prj.id if prj else None, 0) + amt
    ideas = _ideas(db)
    extra = [ti.project for ti in t.ideas if ti.project and ti.project not in ideas]
    return render(request, "spend/trip.html", t=t, split=split, total_w=sum(ti.weight or 0 for ti in t.ideas) or 1,
                  a=amounts(t), ideas=ideas + extra, team=_team(db), cats=CATS)


@router.post("/trips/{tid}/edit")
async def trip_edit(tid: int, request: Request, user: User = Depends(current_user), db: Session = Depends(get_db)):
    t = _trip(db, tid)
    f = await read_form(request)
    _apply(db, t, f, user)
    audit(db, user, "update", "trip", t.id, f"{t.city or 'trip'}: ₹{t.total:,.0f}; shares " + ", ".join(
        f"{ti.project.title if ti.project else ti.project_id} {ti.weight:g}" for ti in t.ideas))
    db.commit()
    flash(request, "Trip saved.")
    return redirect(f"/spend/trips/{tid}")


@router.post("/trips/{tid}/delete")
def trip_delete(tid: int, request: Request, user: User = Depends(current_user), db: Session = Depends(get_db)):
    t = _trip(db, tid)
    if not (user.is_admin or t.created_by_id == user.id):
        flash(request, "Only Rohit or whoever added the trip can delete it.", "error")
        return redirect(f"/spend/trips/{tid}")
    audit(db, user, "delete", "trip", t.id, f"{t.city or 'trip'} {t.start_date}: ₹{t.total:,.0f}")
    db.delete(t)
    db.commit()
    flash(request, "Trip deleted.")
    return redirect("/spend")
