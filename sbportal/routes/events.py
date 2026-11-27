import calendar
import os
import re
from collections import Counter
from datetime import date, timedelta

from fastapi import APIRouter, Depends, HTTPException, Request
from fastapi.responses import JSONResponse, Response
from sqlalchemy import func, or_, select
from sqlalchemy.orm import Session, selectinload

from .. import config, events_enrich, outlook
from ..auth import audit, current_user
from ..db import get_db
from ..events_fetch import (
    event_key, exclude_keywords, fetch_progress, get_setting, guess_event_type, set_setting, start_fetch_thread,
)
from ..exports import d, save_upload_temp, stamp, xlsx_response
from ..importers import import_events_file, summarize
from ..models import ON_TEAM, Event, EventSource, User
from ..sectors import LABELS, pack
from ..utils import fmt_range, is_listing_url, state_from_city
from ..web import back, flash, page_args, read_form, redirect, render, templates

router = APIRouter(prefix="/events")


def _sector_filter(request: Request) -> list[str]:
    return [s for s in (request.query_params.get("sector") or "").split(",") if s in LABELS]


def _filtered(request: Request, user: User, by_sector: bool = True):
    p = request.query_params
    q = select(Event).options(selectinload(Event.attendees))
    show = p.get("show", "upcoming")
    today = date.today()
    if show == "upcoming":
        q = q.where(or_(Event.end_date >= today, Event.start_date >= today, Event.start_date.is_(None)))
    elif show == "past":
        q = q.where(func.coalesce(Event.end_date, Event.start_date) < today)
    status = p.get("status")
    if status:
        q = q.where(Event.status == status)
    elif show != "hidden":
        q = q.where(Event.status.not_in(("Not relevant", "Auto-hidden")))
    if show == "hidden":
        q = q.where(Event.status.in_(("Not relevant", "Auto-hidden")))
    if p.get("q"):
        like = f"%{p['q'].strip()}%"
        q = q.where(or_(Event.name.ilike(like), Event.industry.ilike(like), Event.venue.ilike(like),
                        Event.organiser.ilike(like), Event.sectors.ilike(like)))
    if by_sector and _sector_filter(request):
        q = q.where(or_(*[Event.sectors.like(f"%|{s}|%") for s in _sector_filter(request)]))
    region = p.get("region", "india")
    if region == "india":
        q = q.where(or_(Event.country.is_(None), Event.country == "India"))
    elif region == "intl":
        q = q.where(Event.country.is_not(None), Event.country != "India")
    if p.get("city"):
        q = q.where(Event.city == p["city"])
    if p.get("type"):
        q = q.where(Event.event_type == p["type"])
    if p.get("mine") == "1":
        q = q.where(Event.attendees.any(User.id == user.id))
    if p.get("month"):
        try:
            y, m = map(int, p["month"].split("-"))
            start = date(y, m, 1)
            end = date(y, m, calendar.monthrange(y, m)[1])
            q = q.where(Event.start_date <= end, func.coalesce(Event.end_date, Event.start_date) >= start)
        except ValueError:
            pass
    return q


@router.get("")
def list_events(request: Request, user: User = Depends(current_user), db: Session = Depends(get_db)):
    p = request.query_params
    view = p.get("view", "list")
    everything = db.scalars(_filtered(request, user, by_sector=False)
                            .order_by(Event.start_date.is_(None), Event.start_date, Event.name)).all()
    sector_counts = Counter(s for e in everything for s in e.sector_list)
    picked = _sector_filter(request)
    rows = [e for e in everything if not picked or set(picked) & set(e.sector_list)]
    groups: dict[str, list] = {}
    for e in rows:
        key = e.start_date.strftime("%B %Y") if e.start_date else "Date to be confirmed"
        groups.setdefault(key, []).append(e)
    cities = [c for c in db.scalars(select(Event.city).distinct().order_by(Event.city)) if c]
    counts = dict(db.execute(select(Event.status, func.count()).where(
        or_(Event.start_date >= date.today(), Event.end_date >= date.today())).group_by(Event.status)).all())
    cal = None
    if view == "calendar":
        cal = _calendar(db, p.get("month"), user, request)
    team = db.scalars(select(User).where(ON_TEAM).order_by(User.full_name)).all()
    last = max(filter(None, [get_setting(db, "events_last_fetch"), get_setting(db, "whatsapp_last_sync")]), default=None)
    return render(request, "events/list.html", groups=groups, rows=rows, view=view, cities=cities, counts=counts,
                  cal=cal, team=team, last_update=last, fetching=fetch_progress["running"],
                  outlook_on=outlook.connected(user), sector_counts=sector_counts, picked=picked,
                  sector_labels=[s for s in LABELS if sector_counts.get(s) or s in picked],
                  enriching=events_enrich.progress)


def sector_args(request: Request, label: str) -> str:
    """Query string with `label` toggled in the comma-separated sector filter."""
    picked = _sector_filter(request)
    picked = [s for s in picked if s != label] if label in picked else picked + [label]
    return page_args(request, sector=",".join(picked) or None)


templates.env.globals["sector_args"] = sector_args


def _calendar(db, month: str | None, user, request):
    today = date.today()
    try:
        y, m = map(int, (month or "").split("-"))
    except ValueError:
        y, m = today.year, today.month
    first = date(y, m, 1)
    last = date(y, m, calendar.monthrange(y, m)[1])
    events = db.scalars(select(Event).options(selectinload(Event.attendees)).where(
        Event.status.not_in(("Not relevant", "Auto-hidden")), Event.start_date <= last,
        func.coalesce(Event.end_date, Event.start_date) >= first).order_by(Event.start_date)).all()
    weeks = []
    for week in calendar.Calendar(firstweekday=0).monthdatescalendar(y, m):
        weeks.append([(day, [e for e in events if e.start_date <= day <= (e.end_date or e.start_date)])
                      for day in week])
    prev_m = (first - timedelta(days=1)).strftime("%Y-%m")
    next_m = (last + timedelta(days=1)).strftime("%Y-%m")
    return {"weeks": weeks, "title": first.strftime("%B %Y"), "prev": prev_m, "next": next_m, "month": m}


def _apply(e: Event, f):
    e.name = f.str("name") or e.name
    e.industry = f.str("industry")
    e.event_type = f.str("event_type") or guess_event_type(e.name)
    e.start_date = f.date("start_date")
    e.end_date = f.date("end_date") or e.start_date
    e.venue = f.str("venue")
    e.city = f.str("city")
    e.state = f.str("state") or state_from_city(e.city)
    url = f.str("url")
    if url and is_listing_url(url):
        e.source_url, url = url, None
    e.url = url
    if "sectors_form" in f.data:  # someone picked the sectors: stored without the "~" guess marker
        e.sectors = pack(f.list("sectors")) or "|"
    e.exhibitor_url = f.str("exhibitor_url")
    e.organiser = f.str("organiser")
    e.badge_number = f.str("badge_number")
    e.notes = f.str("notes")
    if f.str("status"):
        e.status = f.str("status")


@router.post("/new")
async def create_event(request: Request, user: User = Depends(current_user), db: Session = Depends(get_db)):
    f = await read_form(request)
    if not f.str("name"):
        flash(request, "Event name is required.", "error")
        return redirect("/events")
    e = Event(name=f.str("name"), source=f"Added by {user.full_name}", status="To review")
    _apply(e, f)
    if e.status not in ("To review", "Shortlisted"):
        e.status = "To review"
    if e.status == "Shortlisted":
        e.shortlisted_by_id = user.id
    e.source_key = event_key(e.name, e.start_date)
    db.add(e)
    db.flush()
    audit(db, user, "create", "event", e.id, e.name)
    db.commit()
    flash(request, "Event added.")
    return redirect(f"/events/{e.id}")


@router.get("/sources")
def sources(request: Request, user: User = Depends(current_user), db: Session = Depends(get_db)):
    from .. import whatsapp
    rows = db.scalars(select(EventSource).order_by(EventSource.name)).all()
    wa = {"configured": whatsapp.configured(), "group": config.WHATSAPP_EVENTS_GROUP,
          "every": config.WHATSAPP_SYNC_MINUTES, "running": whatsapp.progress["running"],
          "last": get_setting(db, "whatsapp_last_sync"), "summary": get_setting(db, "whatsapp_last_summary")}
    if wa["configured"]:
        wa.update(whatsapp.connection())
    return render(request, "events/sources.html", sources=rows, keywords="\n".join(exclude_keywords(db)),
                  fetching=fetch_progress["running"], wa=wa)


@router.post("/sources")
async def add_source(request: Request, user: User = Depends(current_user), db: Session = Depends(get_db)):
    f = await read_form(request)
    url = f.str("url")
    if not url or not url.startswith("http"):
        flash(request, "Enter a full web address starting with http.", "error")
        return redirect("/events/sources")
    db.add(EventSource(name=f.str("name") or url, url=url, parser=f.str("parser") or "jsonld", enabled=True))
    db.commit()
    flash(request, "Source added. Use 'Test' to check it finds events.")
    return redirect("/events/sources")


@router.post("/sources/{sid}/toggle")
def toggle_source(sid: int, request: Request, user: User = Depends(current_user), db: Session = Depends(get_db)):
    s = db.get(EventSource, sid)
    if s:
        s.enabled = not s.enabled
        db.commit()
    return redirect("/events/sources")


@router.post("/sources/{sid}/delete")
def delete_source(sid: int, request: Request, user: User = Depends(current_user), db: Session = Depends(get_db)):
    s = db.get(EventSource, sid)
    if s:
        db.delete(s)
        db.commit()
        flash(request, "Source removed.")
    return redirect("/events/sources")


@router.post("/sources/{sid}/test")
def test_source(sid: int, request: Request, user: User = Depends(current_user), db: Session = Depends(get_db)):
    start_fetch_thread([sid])
    flash(request, "Fetching from this source now. Refresh in a few seconds to see its status.")
    return redirect("/events/sources")


@router.post("/keywords")
async def save_keywords(request: Request, user: User = Depends(current_user), db: Session = Depends(get_db)):
    f = await read_form(request)
    words = [w.strip().lower() for w in (f.str("keywords") or "").splitlines() if w.strip()]
    set_setting(db, "event_exclude_keywords", "\n".join(sorted(set(words))))
    if f.bool("reapply"):
        _reapply(db, words)
    db.commit()
    flash(request, "Exclusion keywords saved.")
    return redirect("/events/sources")


def _reapply(db, words):
    from ..events_fetch import match_exclusion
    for e in db.scalars(select(Event).where(Event.status.in_(("To review", "Auto-hidden")))):
        hit = match_exclusion(e.name, words)
        if hit and e.status == "To review":
            e.status, e.hidden_reason = "Auto-hidden", f"keyword: {hit}"
        elif not hit and e.status == "Auto-hidden":
            e.status, e.hidden_reason = "To review", None


@router.post("/fetch")
def fetch_now(request: Request, user: User = Depends(current_user)):
    from .. import whatsapp
    if fetch_progress["running"]:
        flash(request, "An update is already running.", "warn")
    else:
        start_fetch_thread()
        if whatsapp.configured() and not whatsapp.progress["running"]:
            whatsapp.start_sync_thread()
        flash(request, "Updating the events list. This takes about a minute - new events appear under To review.")
    return redirect("/events", status="To review")


@router.get("/fetch-status")
def fetch_status(user: User = Depends(current_user)):
    return JSONResponse({"running": fetch_progress["running"], "summary": fetch_progress["last_summary"]})


@router.get("/export.xlsx")
def export(request: Request, user: User = Depends(current_user), db: Session = Depends(get_db)):
    rows = db.scalars(_filtered(request, user).order_by(Event.start_date)).all()
    out = [[e.name, ", ".join(e.sector_list), e.industry, e.event_type, fmt_range(e.start_date, e.end_date),
            d(e.start_date), d(e.end_date), e.venue, e.city, e.state, e.status,
            ", ".join(a.full_name for a in e.attendees), e.url or e.source_url, e.exhibitor_url, e.organiser,
            e.notes] for e in rows]
    return xlsx_response(f"SB events {stamp()}.xlsx", [
        "Event", "Sectors", "Industry", "Type", "Dates", "Start", "End", "Venue", "City", "State", "Status",
        "Team going", "Website", "Exhibitor list", "Organiser", "Notes"], out, "Events")


@router.post("/import")
async def import_xlsx(request: Request, user: User = Depends(current_user), db: Session = Depends(get_db)):
    f = await read_form(request)
    files = f.files("file")
    if not files:
        flash(request, "Choose an Excel file first.", "error")
        return redirect("/events")
    try:
        path = await save_upload_temp(files[0])
        try:
            stats = import_events_file(db, path, default_status=f.str("status") if f.str("status") in ("To review", "Shortlisted") else "To review",
                                       source=f"Excel upload by {user.full_name}")
        finally:
            os.unlink(path)
        audit(db, user, "import", "event", None, summarize(stats))
        db.commit()
        flash(request, f"Imported: {summarize(stats)} (skipped = already in the list).")
    except Exception as e:
        db.rollback()
        flash(request, f"Import failed: {e}", "error")
    return redirect("/events")


@router.post("/import-whatsapp")
async def import_whatsapp(request: Request, user: User = Depends(current_user), db: Session = Depends(get_db)):
    """PE team's WhatsApp event feed: upload the chat export (.zip, or the .txt inside it)."""
    from ..pe_events import import_chat_text, read_export
    f = await read_form(request)
    files = f.files("file")
    if not files:
        flash(request, "Choose the WhatsApp export file first.", "error")
        return redirect("/events")
    try:
        text = read_export(await files[0].read(), files[0].filename)
        stats = import_chat_text(db, text)
        audit(db, user, "import", "event", None, f"WhatsApp: {stats}")
        db.commit()
        flash(request, f"WhatsApp feed read: {stats['new']} new events, {stats['updated']} updated, "
                       f"{stats['hidden']} hidden by your keyword filter, {stats['outside India']} outside India skipped.")
    except Exception as e:
        db.rollback()
        flash(request, f"Couldn't read that export: {e}", "error")
    return redirect("/events", status="To review")


@router.post("/whatsapp-sync")
async def whatsapp_sync(request: Request, user: User = Depends(current_user)):
    from .. import whatsapp
    if not whatsapp.configured():
        flash(request, "WhatsApp isn't set up. Add the EVOLUTION_* lines to .env and restart.", "error")
    elif whatsapp.progress["running"]:
        flash(request, "A WhatsApp sync is already running.", "warn")
    else:
        f = await read_form(request)
        whatsapp.start_sync_thread(full=f.bool("full"))
        flash(request, "Reading the PE WhatsApp group now. Refresh in a few seconds to see new events.")
    return redirect("/events", status="To review")


@router.post("/outlook-import")
def outlook_import(request: Request, user: User = Depends(current_user), db: Session = Depends(get_db)):
    try:
        items = outlook.pull_events(user)
    except Exception as e:
        flash(request, str(e), "error")
        return redirect("/events")
    added = 0
    for it in items:
        key = f"outlook:{it['outlook_id'][:250]}"
        if db.scalar(select(Event.id).where(Event.source_key == key)):
            continue
        e = Event(name=it["name"][:300], start_date=it["start"], end_date=it["end"], venue=it["venue"],
                  organiser=it["organiser"], url=it["url"], notes=it["notes"] or None, status="Attending",
                  source=f"Outlook ({user.full_name})", source_key=key, event_type=guess_event_type(it["name"]))
        e.attendees.append(user)
        db.add(e)
        added += 1
    db.commit()
    flash(request, f"Checked your Outlook calendar: {added} new expo / conference / meeting entries added.")
    return redirect("/events", mine="1")


def _get(db, eid) -> Event:
    e = db.get(Event, eid)
    if not e:
        raise HTTPException(404, "Event not found")
    return e


@router.get("/{eid}")
def view_event(eid: int, request: Request, user: User = Depends(current_user), db: Session = Depends(get_db)):
    e = _get(db, eid)
    team = db.scalars(select(User).where(ON_TEAM).order_by(User.full_name)).all()
    from ..models import Meeting
    met = db.scalars(select(Meeting).options(selectinload(Meeting.contact)).where(Meeting.event_id == eid)).all()
    similar = []
    words = [w for w in re.findall(r"[A-Za-z]{4,}", e.name) if w.lower() not in ("expo", "india", "summit", "exhibition", "conference", "2025", "2026")]
    if words:
        similar = db.scalars(select(Event).where(Event.id != eid, Event.name.ilike(f"%{words[0]}%"))
                             .order_by(Event.start_date.desc()).limit(6)).all()
    return render(request, "events/view.html", e=e, team=team, met=met, similar=similar,
                  outlook_on=outlook.connected(user), outlook_enabled=outlook.enabled(), sector_labels=LABELS)


@router.post("/{eid}/edit")
async def edit_event(eid: int, request: Request, user: User = Depends(current_user), db: Session = Depends(get_db)):
    e = _get(db, eid)
    f = await read_form(request)
    old_status = e.status
    _apply(e, f)
    if not user.is_admin and e.status in ("Attending", "Attended") and old_status != e.status:
        e.status = old_status  # only an admin selects events for the team
    if e.status == "Shortlisted" and old_status != "Shortlisted":
        e.shortlisted_by_id = user.id
    if user.is_admin and "team_form" in f.data:
        ids = set(f.ints("attendee_ids"))
        e.attendees = db.scalars(select(User).where(User.id.in_(ids))).all() if ids else []
    audit(db, user, "update", "event", e.id, e.name)
    db.commit()
    flash(request, "Event saved.")
    return redirect(f"/events/{eid}")


@router.post("/{eid}/status")
async def set_status(eid: int, request: Request, user: User = Depends(current_user), db: Session = Depends(get_db)):
    e = _get(db, eid)
    f = await read_form(request)
    st = f.str("status")
    if st not in config.EVENT_STATUSES:
        raise HTTPException(400)
    # Workflow: the team shortlists; Rohit (admin) selects which shortlisted events the team attends.
    if st in ("Attending", "Attended") and not user.is_admin:
        flash(request, "Only an admin selects which events the team attends. Shortlist it instead.", "error")
        return back(request, "/events")
    if st == "Shortlisted":
        e.shortlisted_by_id = user.id
        msg = f"Shortlisted {e.name}."
    elif st == "To review":
        e.shortlisted_by_id = None
        msg = f"Removed {e.name} from the shortlist."
    elif st == "Attending":
        msg = f"Selected {e.name} for the team. Now pick who's going."
    else:
        msg = f"Marked {st.lower()}."
    e.status = st
    audit(db, user, "update", "event", e.id, f"{e.name}: {st}")
    db.commit()
    if request.headers.get("x-requested-with") == "fetch":
        # the list page swaps just this row's buttons, so the page doesn't jump back to the top
        db.refresh(e)
        html = templates.env.get_template("events/_actions.html").render(e=e, user=user)
        return JSONResponse({"ok": True, "message": msg, "html": html})
    if st == "Attending":
        flash(request, msg)
        return redirect(f"/events/{eid}#team")
    flash(request, msg)
    return back(request, "/events")


@router.post("/{eid}/attend")
def toggle_attend(eid: int, request: Request, user: User = Depends(current_user), db: Session = Depends(get_db)):
    e = _get(db, eid)
    if not user.is_admin:
        flash(request, "Only an admin decides who goes to an event.", "error")
        return back(request, f"/events/{eid}")
    if user in e.attendees:
        e.attendees.remove(user)
        flash(request, "Removed you from this event.")
    else:
        e.attendees.append(user)
        if e.status in ("To review", "Shortlisted"):
            e.status = "Attending"
        flash(request, "You're marked as going.")
    db.commit()
    return back(request, f"/events/{eid}")


@router.post("/{eid}/outlook")
def push_outlook(eid: int, request: Request, user: User = Depends(current_user), db: Session = Depends(get_db)):
    e = _get(db, eid)
    try:
        msg = outlook.push_event(user, e)
        db.commit()
        flash(request, f"Event {msg}.")
    except Exception as ex:
        flash(request, str(ex), "error")
    return redirect(f"/events/{eid}")


@router.get("/{eid}/ics")
def ics(eid: int, user: User = Depends(current_user), db: Session = Depends(get_db)):
    e = _get(db, eid)
    safe = re.sub(r"[^\w\- ]", "", e.name)[:60] or "event"
    return Response(outlook.ics_for(e), media_type="text/calendar",
                    headers={"Content-Disposition": f'attachment; filename="{safe}.ics"'})


@router.post("/{eid}/delete")
def delete_event(eid: int, request: Request, user: User = Depends(current_user), db: Session = Depends(get_db)):
    e = _get(db, eid)
    audit(db, user, "delete", "event", e.id, e.name)
    db.delete(e)
    db.commit()
    flash(request, "Event deleted.")
    return redirect("/events")
