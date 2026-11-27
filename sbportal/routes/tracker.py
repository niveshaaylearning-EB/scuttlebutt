"""Ideas tracker: one database of ideas.

* New ideas open (start_date) and close (end_date) whenever; view them by quarter or month.
* A new idea we act on is "moved to recurring": it then sits on the recurring list (recurring_since),
  owned by one analyst, revisited every quarter / half-year / as needed.
"""
import calendar
import io
import re
from collections import Counter
from datetime import date

import openpyxl
from fastapi import APIRouter, Depends, HTTPException, Request
from fastapi.responses import JSONResponse, StreamingResponse
from openpyxl.styles import Font, PatternFill
from sqlalchemy import func, or_, select
from sqlalchemy.orm import Session, selectinload

from .. import automap, config, notify
from .. import names as names_lookup
from ..auth import audit, current_user
from ..db import get_db
from ..importers import get_company
from ..models import ON_TEAM, Company, Project, ProjectNote, User, project_analysts
from ..utils import fy_quarter, quarter_key
from ..web import flash, read_form, redirect, render

router = APIRouter()

STAGES = config.IDEA_STAGES


# ---------------------------------------------------------------- periods

def quarter_bounds(q: str) -> tuple[date, date]:
    fy, n = quarter_key(q)
    year = 2000 + fy - 1  # FY27 starts April 2026
    m = 4 + (n - 1) * 3
    if m > 12:
        m, year = m - 12, year + 1
    end_m = m + 2
    return date(year, m, 1), date(year, end_m, calendar.monthrange(year, end_m)[1])


def period_bounds(period: str) -> tuple[date | None, date | None, str]:
    if period.startswith("q:"):
        s, e = quarter_bounds(period[2:])
        return s, e, period[2:]
    if period.startswith("m:"):
        y, m = map(int, period[2:].split("-"))
        s = date(y, m, 1)
        return s, date(y, m, calendar.monthrange(y, m)[1]), s.strftime("%B %Y")
    return None, None, "All time"


def period_options(db) -> dict:
    first = db.scalar(select(Project.start_date).where(Project.section == "ideas", Project.start_date.is_not(None))
                      .order_by(Project.start_date)) or date.today()
    quarters, months = [], []
    d = date(first.year, first.month, 1)
    today = date.today()
    while d <= today:
        q = fy_quarter(d)
        if q not in quarters:
            quarters.append(q)
        months.append(d.strftime("%Y-%m"))
        d = date(d.year + (d.month == 12), d.month % 12 + 1, 1)
    return {"quarters": sorted(quarters, key=quarter_key, reverse=True), "months": list(reversed(months))}


# ---------------------------------------------------------------- page

def _team(db):
    return db.scalars(select(User).where(ON_TEAM).order_by(User.full_name)).all()


def _base():
    return (select(Project).where(Project.section == "ideas")
            .options(selectinload(Project.analysts), selectinload(Project.documents), selectinload(Project.owner),
                     selectinload(Project.notes).selectinload(ProjectNote.author), selectinload(Project.idea_by),
                     selectinload(Project.company)))


def _apply_common_filters(stmt, p):
    if p.get("q"):
        like = f"%{p['q'].strip()}%"
        stmt = stmt.where(or_(Project.title.ilike(like), Project.industry.ilike(like), Project.about.ilike(like)))
    if p.get("sector"):
        stmt = stmt.where(Project.industry == p["sector"])
    if p.get("idea_by"):
        stmt = stmt.where(Project.idea_by_id == int(p["idea_by"]))
    return stmt


def new_ideas(db, p, period):
    s, e, _ = period_bounds(period)
    stmt = _apply_common_filters(_base().where(Project.start_date.is_not(None)), p)
    if s:
        stmt = stmt.where(Project.start_date <= e, or_(Project.end_date.is_(None), Project.end_date >= s))
    rows = db.scalars(stmt).all()
    stage_counts = Counter(r.status for r in rows)
    if p.get("analyst"):
        uid = int(p["analyst"])
        rows = [r for r in rows if any(a.id == uid for a in r.analysts)]
    if p.get("stage"):
        rows = [r for r in rows if r.status == p["stage"]]
    rows.sort(key=lambda r: (r.status == "Closed", STAGES.index(r.status) if r.status in STAGES else 0,
                             r.start_date or date.min, r.title.lower()))
    return rows, stage_counts


def recurring_ideas(db, p, period):
    s, e, _ = period_bounds(period)
    stmt = _apply_common_filters(_base().where(Project.recurring_since.is_not(None)), p)
    if s:
        stmt = stmt.where(Project.recurring_since <= e,
                          or_(Project.recurring_until.is_(None), Project.recurring_until >= s))
    else:
        stmt = stmt.where(Project.recurring_until.is_(None))
    rows = db.scalars(stmt).all()
    if p.get("analyst"):
        rows = [r for r in rows if r.owner_id == int(p["analyst"])]
    rows.sort(key=lambda r: r.title.lower())
    return rows, {}


@router.get("/tracker")
def tracker(request: Request, user: User = Depends(current_user), db: Session = Depends(get_db)):
    p = request.query_params
    tab = p.get("tab", "new")
    default_period = f"q:{fy_quarter()}" if tab == "new" else "now"
    period = p.get("period") or default_period
    team = _team(db)
    new_rows, stage_counts = new_ideas(db, p, period if tab == "new" else f"q:{fy_quarter()}")
    rec_rows, state_counts = recurring_ideas(db, p, period if tab == "recurring" else "now")
    # people cards: open new ideas assigned + recurring owned (as on today); two grouped queries for everyone
    n_new = dict(db.execute(select(project_analysts.c.user_id, func.count()).join(
        Project, Project.id == project_analysts.c.project_id).where(
        Project.section == "ideas", Project.end_date.is_(None), Project.start_date.is_not(None))
        .group_by(project_analysts.c.user_id)).all())
    n_rec = dict(db.execute(select(Project.owner_id, func.count()).where(
        Project.section == "ideas", Project.recurring_since.is_not(None), Project.recurring_until.is_(None))
        .group_by(Project.owner_id)).all())
    people = [{"user": u, "new": n_new.get(u.id, 0), "rec": n_rec.get(u.id, 0)} for u in team]
    sectors = sorted({s for s in db.scalars(select(Project.industry).where(Project.section == "ideas")) if s})
    return render(request, "tracker.html", tab=tab, period=period, period_label=period_bounds(period)[2]
                  if period != "now" else "As on today", periods=period_options(db), team=team,
                  rows=new_rows if tab == "new" else rec_rows, stage_counts=stage_counts, state_counts=state_counts,
                  n_new=len(new_rows), n_rec=len(rec_rows), people=people, sectors=sectors,
                  current_q=fy_quarter(), stages=STAGES)


# ---------------------------------------------------------------- create

@router.post("/ideas/add")
async def add_ideas(request: Request, user: User = Depends(current_user), db: Session = Depends(get_db)):
    f = await read_form(request)
    names = [n.strip() for n in re.split(r"[,\n]", f.str("names") or "") if n.strip()]
    kind = f.str("kind") or "new"
    if not names:
        flash(request, "Type at least one company name.", "error")
        return redirect("/tracker", tab=kind)
    analysts = db.scalars(select(User).where(User.id.in_(f.ints("analyst_ids")))).all()
    r = create_ideas(db, names, analysts, user, kind, sector=f.str("sector"), opened=f.date("opened"),
                     since=f.date("since"), frequency=f.str("frequency"), owner_id=f.int("owner_id"))
    db.commit()
    after_create(r, kind, user)
    added, to_map, skipped, renamed = len(r["rows"]), r["to_map"], r["skipped"], r["renamed"]
    msg = f"Added {added} {'recurring' if kind == 'recurring' else 'new'} idea{'s' if added != 1 else ''}."
    if to_map:
        msg += f" Mapping their stores and dealers in the background ({len(to_map)} compan{'y' if len(to_map) == 1 else 'ies'})."
    if skipped:
        msg += f" Already on the list: {', '.join(skipped)}."
    if renamed:
        msg += f" Names corrected: {'; '.join(renamed)}."
    flash(request, msg)
    return redirect("/tracker", tab=kind)


def create_ideas(db, names: list[str], analysts: list[User], user: User, kind: str = "new", sector: str | None = None,
                 opened: date | None = None, since: date | None = None, frequency: str | None = None,
                 owner_id: int | None = None) -> dict:
    """Add new (or recurring) ideas, as the tracker's form does; also used by NiaTech ("add Brightline to the portal
    and allot it to me and Hardik"). The caller commits, then calls after_create(). Returns the rows added, the
    companies to map, names already on the list and names corrected."""
    skipped, to_map, new_rows, renamed = [], [], [], []
    for typed in names:
        # listed companies take Screener's name; private ones get their spelling checked
        info = names_lookup.resolve(typed)
        name = info["name"]
        if info["changed"]:
            renamed.append(f"{typed} → {name}" + (" (listed)" if info["listed"] else ""))
        existing = db.scalar(select(Project).where(Project.section == "ideas", or_(Project.title.ilike(name),
                                                                                   Project.title.ilike(typed))))
        if kind == "recurring":
            p = existing or Project(title=name, section="ideas", status="Closed", created_by_id=user.id,
                                    source="Ideas tracker")
            if p.is_recurring:
                skipped.append(name)
                continue
            p.recurring_since, p.recurring_until = since or date.today(), None
            p.frequency = frequency or "Quarterly"
            p.owner_id = owner_id or (analysts[0].id if analysts else None)
        else:
            if existing and existing.start_date and not existing.end_date:
                skipped.append(name)
                continue
            p = existing or Project(title=name, section="ideas", created_by_id=user.id, source="Ideas tracker")
            p.start_date, p.end_date = opened or date.today(), None
            p.status = "Desk research" if analysts else "Not assigned"
            for a in analysts:
                if a not in p.analysts:
                    p.analysts.append(a)
        p.industry = sector or p.industry
        if p.company is None:
            p.company = get_company(db, name, create=False) or get_company(db, typed, create=False)
        db.add(p)
        db.flush()
        comp = automap.ensure_company_for_idea(db, p)  # creates the Sampling company if needed
        if p.company is not None and info["listed"] is not None:  # only fills blanks
            p.company.listed = p.company.listed or ("Listed" if info["listed"] else "Private")
            p.company.ticker = p.company.ticker or info["ticker"]
            p.company.screener_url = p.company.screener_url or info["screener_url"]  # prices, results, filings
            if info["listed"]:
                p.company.listed_name = p.company.listed_name or info["name"]
        if comp is not None:
            to_map.append(comp.id)
        new_rows.append(p)
    audit(db, user, "create", "project", None, f"{len(new_rows)} {kind} idea(s): {', '.join(names)[:200]}")
    return {"rows": new_rows, "to_map": to_map, "skipped": skipped, "renamed": renamed}


def after_create(r: dict, kind: str, user: User):
    """Once the new ideas are committed: post them to the Scuttlebutt Updates WhatsApp group, and map their
    stores / dealers / distributors in the background."""
    for p in r["rows"]:
        if kind == "recurring":
            notify.new_recurring(p, user)
        else:
            notify.new_idea(p, user)
    for cid in r["to_map"]:
        automap.enqueue(cid)


# ---------------------------------------------------------------- name check (Screener / spelling)

@router.get("/ideas/names")
def names_page(request: Request, user: User = Depends(current_user), db: Session = Depends(get_db)):
    return render(request, "names.html", review=names_lookup.review)


@router.get("/ideas/names/status")
def names_status(user: User = Depends(current_user)):
    return JSONResponse({"running": names_lookup.review["running"]})


@router.post("/ideas/names/check")
def names_check(request: Request, user: User = Depends(current_user)):
    names_lookup.run_review()
    return redirect("/ideas/names")


@router.post("/ideas/names/apply")
async def names_apply(request: Request, user: User = Depends(current_user), db: Session = Depends(get_db)):
    """Rename the ticked ideas (and their Sampling company when it carried the same name)."""
    f = await read_form(request)
    picked = set(f.ints("pid"))
    done = []
    for row in names_lookup.review["rows"]:
        if row["pid"] not in picked:
            continue
        p = db.get(Project, row["pid"])
        if p is None or p.title != row["old"]:
            continue  # changed since the check: leave it
        p.title = row["name"]
        if p.company is not None:
            if p.company.name.strip().lower() == row["old"].strip().lower():
                p.company.name = row["name"]
            if row["listed"] is not None:
                p.company.listed = p.company.listed or ("Listed" if row["listed"] else "Private")
                p.company.ticker = p.company.ticker or row["ticker"]
                p.company.screener_url = p.company.screener_url or row["screener_url"]
        audit(db, user, "update", "project", p.id, f"name: {row['old']} -> {row['name']}")
        done.append(row["pid"])
    db.commit()
    names_lookup.review["rows"] = [r for r in names_lookup.review["rows"] if r["pid"] not in done]
    flash(request, f"Renamed {len(done)} idea{'s' if len(done) != 1 else ''}.")
    return redirect("/ideas/names")


# ---------------------------------------------------------------- inline updates (JSON)

def _get(db, pid) -> Project:
    p = db.get(Project, pid)
    if not p:
        raise HTTPException(404)
    return p


def _wants_json(request):
    return request.headers.get("x-requested-with") == "fetch"


@router.post("/ideas/{pid}/stage")
async def set_stage(pid: int, request: Request, user: User = Depends(current_user), db: Session = Depends(get_db)):
    p = _get(db, pid)
    f = await read_form(request)
    stage = f.str("stage")
    if stage not in STAGES:
        raise HTTPException(400)
    if stage != p.status:
        was_closed = p.status == "Closed"
        p.notes.append(ProjectNote(author_id=user.id, body=f"Stage changed: {p.status} -> {stage}"))
        p.status = stage
        if stage == "Closed":
            p.end_date = p.end_date or date.today()
        elif p.end_date:
            p.end_date = None  # reopened
        audit(db, user, "update", "project", p.id, f"{p.title}: stage -> {stage}")
        db.commit()
        if was_closed != (stage == "Closed"):
            notify.idea_closed(p, user, was_closed)  # "🏁 … closed" in the group, a minute later
    return JSONResponse({"ok": True, "index": STAGES.index(stage), "closed_on": p.end_date.strftime("%d %b %y")
                         if p.end_date else ""})


@router.post("/ideas/{pid}/analysts")
async def set_analysts(pid: int, request: Request, user: User = Depends(current_user), db: Session = Depends(get_db)):
    p = _get(db, pid)
    f = await read_form(request)
    before = list(p.analysts)
    stage_changed = set_idea_analysts(db, p, db.scalars(select(User).where(User.id.in_(f.ints("analyst_ids")))).all(),
                                      user)
    db.commit()
    notify.assignment(p, user, before)  # "Hardik added" in the group ~90 s after the last tick
    return JSONResponse({"ok": True, "names": [a.full_name for a in p.analysts],
                         "stage": p.status if stage_changed else None,
                         "index": STAGES.index(p.status) if p.status in STAGES else 0})


def set_idea_analysts(db, p: Project, analysts: list[User], user: User) -> bool:
    """Who works on an idea (the caller commits, then notify.assignment with the list before). An open idea moves from Not assigned to
    Desk research when someone is put on it, and back when no one is. Returns whether the stage changed."""
    p.analysts = list(analysts)
    stage_changed = False
    if p.analysts and p.status == "Not assigned":
        p.status, stage_changed = "Desk research", True
    elif not p.analysts and p.status == "Desk research" and p.start_date and not p.end_date:
        p.status, stage_changed = "Not assigned", True
    audit(db, user, "update", "project", p.id, f"{p.title}: analysts " + (", ".join(a.full_name for a in p.analysts) or "none"))
    return stage_changed


EDITABLE = {"industry": str, "about": str, "owner_id": int, "frequency": str,
            "start_date": date, "end_date": date, "recurring_since": date}


@router.post("/ideas/{pid}/set")
async def set_field(pid: int, request: Request, user: User = Depends(current_user), db: Session = Depends(get_db)):
    p = _get(db, pid)
    f = await read_form(request)
    old_owner = p.owner_id
    for key, typ in EDITABLE.items():
        if key in f.data:
            val = f.int(key) if typ is int else f.date(key) if typ is date else f.str(key)
            if key == "frequency" and val not in config.RECURRING_FREQUENCIES:
                continue
            setattr(p, key, val)
    db.commit()
    if p.owner_id and p.owner_id != old_owner:
        db.refresh(p)
        notify.owner_change(p, user)
    return JSONResponse({"ok": True})


@router.post("/ideas/{pid}/to-recurring")
def to_recurring(pid: int, request: Request, user: User = Depends(current_user), db: Session = Depends(get_db)):
    """A new idea we act on moves to the recurring list (the new idea itself is closed)."""
    p = _get(db, pid)
    today = date.today()
    p.recurring_since, p.recurring_until = today, None
    p.frequency = p.frequency or "Quarterly"
    p.owner_id = p.owner_id or (p.analysts[0].id if p.analysts else user.id)
    p.round_working = False
    if p.start_date and not p.end_date:
        p.status, p.end_date = "Closed", today
    p.notes.append(ProjectNote(author_id=user.id, body="Moved to the recurring tracking list."))
    audit(db, user, "update", "project", p.id, f"{p.title} moved to recurring")
    db.commit()
    db.refresh(p)
    notify.new_recurring(p, user)
    flash(request, f"{p.title} is now on the recurring list (owner: {p.owner.full_name if p.owner else '-'}).")
    return redirect("/tracker", tab="recurring")


@router.post("/ideas/{pid}/stop-recurring")
def stop_recurring(pid: int, request: Request, user: User = Depends(current_user), db: Session = Depends(get_db)):
    p = _get(db, pid)
    p.recurring_until = date.today()
    p.round_working = False
    p.notes.append(ProjectNote(author_id=user.id, body="Stopped tracking as recurring."))
    audit(db, user, "update", "project", p.id, f"{p.title} removed from recurring")
    db.commit()
    flash(request, f"Stopped tracking {p.title}. It still shows when you look at past quarters.")
    return redirect("/tracker", tab="recurring")


@router.post("/ideas/{pid}/round")
async def round_action(pid: int, request: Request, user: User = Depends(current_user), db: Session = Depends(get_db)):
    p = _get(db, pid)
    f = await read_form(request)
    action = f.str("action")
    if action == "start":
        p.round_working = True
        p.notes.append(ProjectNote(author_id=user.id, body="Started this cycle's round."))
    elif action == "done":
        p.round_working = False
        p.last_round_on = date.today()
        p.notes.append(ProjectNote(author_id=user.id, body="Round completed."))
    elif action == "undo":
        p.last_round_on = None
        p.round_working = True
    db.commit()
    if _wants_json(request):
        return JSONResponse({"ok": True, "state": p.round_state})
    return redirect("/tracker", tab="recurring")


@router.post("/ideas/{pid}/delete")
def delete_idea(pid: int, request: Request, user: User = Depends(current_user), db: Session = Depends(get_db)):
    p = _get(db, pid)
    if p.documents and not user.is_admin:
        flash(request, "This idea has files. Ask an admin to delete it, or just close it.", "error")
        return redirect("/tracker")
    audit(db, user, "delete", "project", p.id, p.title)
    db.delete(p)
    db.commit()
    flash(request, f"Deleted {p.title}.")
    return redirect("/tracker")


@router.get("/ideas/{pid}/stores")
def idea_stores(pid: int, request: Request, user: User = Depends(current_user), db: Session = Depends(get_db)):
    """Open (or create) the company in Sampling for this idea."""
    p = _get(db, pid)
    if p.company is None:
        comp = get_company(db, p.title, create=False)
        if comp is None:
            comp = Company(name=p.title, kind="Company", industry=p.industry, created_by_id=user.id,
                           source="Ideas tracker")
            db.add(comp)
        p.company = comp
        db.commit()
    if not p.company.locations and not p.company.last_store_search_at:
        automap.enqueue(p.company_id)  # first visit: map it automatically
    return redirect(f"/companies/{p.company_id}")


# ---------------------------------------------------------------- export for the co-founder review

@router.get("/ideas/export.xlsx")
def export(request: Request, user: User = Depends(current_user), db: Session = Depends(get_db)):
    p = request.query_params
    period = p.get("period") or f"q:{fy_quarter()}"
    if period == "now":
        period = f"q:{fy_quarter()}"
    s, e, label = period_bounds(period)
    new_rows, stage_counts = new_ideas(db, {}, period)
    rec_rows, _ = recurring_ideas(db, {}, period)

    def latest(r):
        n = next((n for n in r.notes if not n.body.startswith(("Stage changed", "Status changed"))), None)
        return f"{n.body} ({n.author.full_name if n.author else ''}, {n.created_at:%d %b})" if n else ""

    wb = openpyxl.Workbook()
    head_fill = PatternFill("solid", fgColor="1F3A5F")

    def sheet(ws, headers, rows):
        ws.append(headers)
        for c in ws[1]:
            c.font, c.fill = Font(bold=True, color="FFFFFF"), head_fill
        for r in rows:
            ws.append(r)
        for i, h in enumerate(headers, 1):
            ws.column_dimensions[openpyxl.utils.get_column_letter(i)].width = max(12, min(48, len(h) + 18))
        ws.freeze_panes = "A2"

    ws = wb.active
    ws.title = "Summary"
    ws.append([f"Ideas tracker - {label}"])
    ws["A1"].font = Font(bold=True, size=14)
    ws.append([])
    ws.append(["New ideas in period", len(new_rows)])
    for st in STAGES:
        ws.append([f"  {st}", stage_counts.get(st, 0)])
    ws.append(["Moved to recurring in period", sum(1 for r in rec_rows if s and r.recurring_since and s <= r.recurring_since <= e)])
    ws.append(["Recurring ideas tracked", len(rec_rows)])
    ws.append([])
    ws.append(["Analyst", "New ideas worked on", "Closed in period", "Recurring owned"])
    for u in _team(db):
        ws.append([u.full_name, sum(1 for r in new_rows if u in r.analysts),
                   sum(1 for r in new_rows if u in r.analysts and r.end_date and (not s or s <= r.end_date <= e)),
                   sum(1 for r in rec_rows if r.owner_id == u.id)])
    ws.column_dimensions["A"].width = 34
    sheet(wb.create_sheet("New ideas"), [
        "Company", "Sector", "About", "Stage", "Analysts", "Opened", "Closed", "Files", "Latest comment"],
        [[r.title, r.industry, r.about, r.status, ", ".join(a.full_name for a in r.analysts),
          r.start_date, r.end_date, len(r.documents), latest(r)]
         for r in new_rows])
    sheet(wb.create_sheet("Recurring"), [
        "Company", "Sector", "Owner", "Frequency", "Last SB update", "Updated by", "Tracking since", "Files",
        "Latest comment"],
        [[r.title, r.industry, r.owner.full_name if r.owner else "", r.frequency, r.last_update["at"] if r.last_update else None,
          r.last_update["who"] if r.last_update else "",
          r.recurring_since, len(r.documents), latest(r)] for r in rec_rows])
    buf = io.BytesIO()
    wb.save(buf)
    buf.seek(0)
    return StreamingResponse(buf, media_type="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
                             headers={"Content-Disposition": f'attachment; filename="Ideas {label}.xlsx"'})
