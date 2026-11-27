import os
from datetime import date, timedelta

from fastapi import APIRouter, Depends, HTTPException, Request
from fastapi.responses import JSONResponse
from sqlalchemy import func, or_, select
from sqlalchemy.orm import Session, selectinload

from .. import config
from ..auth import audit, current_user
from ..db import get_db
from ..exports import d, save_upload_temp, stamp, xlsx_response
from ..importers import import_contacts_file, summarize
from ..models import ON_TEAM, Company, Contact, Event, Meeting, Project, User, now
from ..utils import normalize_phone, phone_key, state_from_city
from ..web import back, flash, read_form, redirect, render

router = APIRouter(prefix="/contacts")
PAGE = 60


def _team(db):
    return db.scalars(select(User).where(ON_TEAM).order_by(User.full_name)).all()


def _filtered(db, request: Request):
    p = request.query_params
    q = select(Contact)
    if p.get("q"):
        like = f"%{p['q'].strip()}%"
        q = q.where(or_(Contact.name.ilike(like), Contact.organisation.ilike(like), Contact.phone.ilike(like),
                        Contact.email.ilike(like), Contact.designation.ilike(like), Contact.tags.ilike(like),
                        Contact.background.ilike(like)))
    if p.get("type"):
        q = q.where(Contact.contact_type == p["type"])
    if p.get("sector"):
        q = q.where(Contact.sector == p["sector"])
    if p.get("city"):
        q = q.where(Contact.city == p["city"])
    if p.get("met_by"):
        q = q.where(Contact.meetings.any(Meeting.met_by_id == int(p["met_by"])))
    if p.get("followup") == "due":
        q = q.where(Contact.meetings.any(
            (Meeting.follow_up_done.is_(False)) & (Meeting.follow_up_date <= date.today() + timedelta(days=7))))
    return q


@router.get("")
def list_contacts(request: Request, page: int = 1, user: User = Depends(current_user), db: Session = Depends(get_db)):
    base = _filtered(db, request)
    total = db.scalar(select(func.count()).select_from(base.subquery()))
    sort = request.query_params.get("sort", "recent")
    order = {"name": Contact.name, "recent": Contact.updated_at.desc(), "org": Contact.organisation}.get(sort, Contact.updated_at.desc())
    rows = db.scalars(base.options(selectinload(Contact.meetings).selectinload(Meeting.met_by))
                      .order_by(order).offset((page - 1) * PAGE).limit(PAGE)).all()
    sectors = [s for s in db.scalars(select(Contact.sector).distinct().order_by(Contact.sector)) if s]
    cities = [s for s in db.scalars(select(Contact.city).distinct().order_by(Contact.city)) if s]
    return render(request, "contacts/list.html", rows=rows, total=total, page=page, pages=(total + PAGE - 1) // PAGE,
                  sectors=sectors, cities=cities, team=_team(db), view=request.query_params.get("view", "cards"))


def _form_ctx(db):
    return dict(
        team=_team(db),
        companies=db.scalars(select(Company).order_by(Company.name)).all(),
        projects=db.scalars(select(Project).where(Project.status != "Concluded").order_by(Project.title)).all(),
        events=db.scalars(select(Event).where(Event.status.in_(("Attending", "Attended", "Shortlisted")))
                          .order_by(Event.start_date.desc()).limit(80)).all(),
    )


@router.get("/new")
def new_contact(request: Request, user: User = Depends(current_user), db: Session = Depends(get_db)):
    return render(request, "contacts/form.html", c=None, **_form_ctx(db))


def _apply(c: Contact, f):
    c.name = f.str("name") or c.name
    c.phone = normalize_phone(f.str("phone"))
    c.phone_key = phone_key(c.phone)
    c.alt_phone = normalize_phone(f.str("alt_phone"))
    c.email = f.str("email")
    c.designation = f.str("designation")
    c.organisation = f.str("organisation")
    c.contact_type = f.str("contact_type")
    c.sector = f.str("sector")
    c.address = f.str("address")
    c.city = f.str("city")
    c.state = f.str("state") or state_from_city(c.city)
    c.linkedin = f.str("linkedin")
    c.tags = f.str("tags")
    c.background = f.str("background")
    c.company_id = f.int("company_id")


def _meeting_from_form(f, user) -> Meeting | None:
    notes = f.str("m_notes")
    if not notes:
        return None
    return Meeting(
        meeting_date=f.date("m_date") or date.today(), met_by_id=f.int("m_met_by") or user.id,
        mode=f.str("m_mode"), place=f.str("m_place"), notes=notes, follow_up_date=f.date("m_follow_up"),
        project_id=f.int("m_project_id"), event_id=f.int("m_event_id"), created_by_id=user.id,
    )


@router.post("/new")
async def create_contact(request: Request, user: User = Depends(current_user), db: Session = Depends(get_db)):
    f = await read_form(request)
    if not f.str("name"):
        flash(request, "Name is required.", "error")
        return back(request)
    c = Contact(name=f.str("name"), created_by_id=user.id, source="Portal")
    _apply(c, f)
    m = _meeting_from_form(f, user)
    if m:
        c.meetings.append(m)
        if m.project_id:
            p = db.get(Project, m.project_id)
            if p:
                c.projects.append(p)
    db.add(c)
    db.flush()
    audit(db, user, "create", "contact", c.id, c.name)
    db.commit()
    flash(request, f"Saved {c.name}.")
    return redirect(f"/contacts/{c.id}")


@router.get("/check-phone")
def check_phone(phone: str = "", exclude: int = 0, user: User = Depends(current_user), db: Session = Depends(get_db)):
    pk = phone_key(phone)
    if not pk:
        return JSONResponse({"match": None})
    c = db.scalar(select(Contact).where(Contact.phone_key == pk, Contact.id != exclude))
    if not c:
        return JSONResponse({"match": None})
    return JSONResponse({"match": {"id": c.id, "name": c.name, "organisation": c.organisation}})


@router.get("/export.xlsx")
def export(request: Request, user: User = Depends(current_user), db: Session = Depends(get_db)):
    rows = db.scalars(_filtered(db, request).options(selectinload(Contact.meetings).selectinload(Meeting.met_by))
                      .order_by(Contact.name)).all()
    out = []
    for c in rows:
        last = c.last_meeting
        fu = c.open_follow_up
        out.append([c.name, c.designation, c.organisation, c.contact_type, c.sector, c.phone, c.alt_phone, c.email,
                    c.address, c.city, c.state, c.tags, len(c.meetings), d(last.meeting_date) if last else None,
                    last.met_by.full_name if last and last.met_by else None, last.notes if last else None,
                    d(fu.follow_up_date) if fu else None])
    audit(db, user, "export", "contact", None, f"{len(out)} contacts")
    db.commit()
    return xlsx_response(f"SB contacts {stamp()}.xlsx", [
        "Name", "Designation", "Organisation", "Type", "Sector", "Phone", "Alt phone", "Email", "Address", "City",
        "State", "Tags", "Meetings", "Last met", "Last met by", "Last notes", "Next follow-up"], out, "Contacts")


@router.get("/template.xlsx")
def template(user: User = Depends(current_user)):
    return xlsx_response("Contacts import template.xlsx", [
        "Name", "Phone", "Email", "Organisation", "Designation", "Type", "Sector", "Address", "City", "State",
        "Comment", "Date", "Met by", "Place"], [[
        "Ramesh Kumar", "9876543210", "ramesh@example.com", "ABC Distributors", "Owner", "Distributor",
        "Luggage", "Shop 4, MG Road", "Pune", "Maharashtra", "Says premium luggage demand up 20% YoY",
        "2026-10-20", "Mohit", "Store visit"]], "Contacts")


@router.post("/import")
async def import_xlsx(request: Request, user: User = Depends(current_user), db: Session = Depends(get_db)):
    f = await read_form(request)
    files = f.files("file")
    if not files:
        flash(request, "Choose an Excel file first.", "error")
        return redirect("/contacts")
    try:
        path = await save_upload_temp(files[0])
        try:
            stats = import_contacts_file(db, path, user)
        finally:
            os.unlink(path)
        audit(db, user, "import", "contact", None, summarize(stats))
        db.commit()
        flash(request, f"Import done: {summarize(stats)} (existing = same phone number already in the portal).")
    except Exception as e:
        db.rollback()
        flash(request, f"Import failed: {e}", "error")
    return redirect("/contacts")


def _get(db, cid) -> Contact:
    c = db.get(Contact, cid)
    if not c:
        raise HTTPException(404, "Contact not found")
    return c


@router.get("/{cid}")
def view_contact(cid: int, request: Request, user: User = Depends(current_user), db: Session = Depends(get_db)):
    c = _get(db, cid)
    dupes = []
    if c.phone_key:
        dupes = db.scalars(select(Contact).where(Contact.phone_key == c.phone_key, Contact.id != c.id)).all()
    return render(request, "contacts/view.html", c=c, dupes=dupes, **_form_ctx(db))


@router.get("/{cid}/edit")
def edit_contact(cid: int, request: Request, user: User = Depends(current_user), db: Session = Depends(get_db)):
    return render(request, "contacts/form.html", c=_get(db, cid), **_form_ctx(db))


@router.post("/{cid}/edit")
async def update_contact(cid: int, request: Request, user: User = Depends(current_user), db: Session = Depends(get_db)):
    c = _get(db, cid)
    f = await read_form(request)
    _apply(c, f)
    audit(db, user, "update", "contact", c.id, c.name)
    db.commit()
    flash(request, "Contact updated.")
    return redirect(f"/contacts/{c.id}")


@router.post("/{cid}/delete")
def delete_contact(cid: int, request: Request, user: User = Depends(current_user), db: Session = Depends(get_db)):
    c = _get(db, cid)
    if not (user.is_admin or c.created_by_id == user.id):
        flash(request, "Only the person who added this contact or an admin can delete it.", "error")
        return redirect(f"/contacts/{cid}")
    audit(db, user, "delete", "contact", c.id, c.name)
    db.delete(c)
    db.commit()
    flash(request, "Contact deleted.")
    return redirect("/contacts")


@router.post("/{cid}/merge")
async def merge_contact(cid: int, request: Request, user: User = Depends(current_user), db: Session = Depends(get_db)):
    """Merge another contact (duplicate) into this one: meetings and project links move over."""
    keep = _get(db, cid)
    f = await read_form(request)
    other = _get(db, f.int("other_id"))
    for m in list(other.meetings):
        m.contact = keep
    for p in list(other.projects):
        if p not in keep.projects:
            keep.projects.append(p)
    for attr in ("email", "designation", "organisation", "contact_type", "sector", "address", "city", "state",
                 "linkedin", "background", "company_id", "alt_phone"):
        if not getattr(keep, attr) and getattr(other, attr):
            setattr(keep, attr, getattr(other, attr))
    audit(db, user, "merge", "contact", keep.id, f"merged #{other.id} {other.name} into {keep.name}")
    db.flush()
    db.delete(other)
    db.commit()
    flash(request, f"Merged {other.name} into {keep.name}.")
    return redirect(f"/contacts/{keep.id}")


@router.post("/{cid}/meetings")
async def add_meeting(cid: int, request: Request, user: User = Depends(current_user), db: Session = Depends(get_db)):
    c = _get(db, cid)
    f = await read_form(request)
    m = _meeting_from_form(f, user)
    if not m:
        flash(request, "Write what was discussed before saving the meeting.", "error")
        return redirect(f"/contacts/{cid}")
    # adding a new meeting closes the previous open follow-up
    if f.bool("close_previous"):
        for old in c.meetings:
            if old.follow_up_date and not old.follow_up_done:
                old.follow_up_done = True
    c.meetings.append(m)
    if m.project_id:
        p = db.get(Project, m.project_id)
        if p and p not in c.projects:
            c.projects.append(p)
    c.updated_at = now()
    audit(db, user, "create", "meeting", c.id, f"meeting with {c.name}")
    db.commit()
    flash(request, "Meeting added to the log.")
    return redirect(f"/contacts/{cid}")


@router.post("/{cid}/projects")
async def set_projects(cid: int, request: Request, user: User = Depends(current_user), db: Session = Depends(get_db)):
    c = _get(db, cid)
    f = await read_form(request)
    ids = set(f.ints("project_ids"))
    c.projects = db.scalars(select(Project).where(Project.id.in_(ids))).all() if ids else []
    db.commit()
    flash(request, "Project links updated.")
    return redirect(f"/contacts/{cid}")


meetings_router = APIRouter(prefix="/meetings")


@meetings_router.post("/{mid}/done")
def follow_up_done(mid: int, request: Request, user: User = Depends(current_user), db: Session = Depends(get_db)):
    m = db.get(Meeting, mid)
    if m:
        m.follow_up_done = not m.follow_up_done
        db.commit()
    return back(request)


@meetings_router.post("/{mid}/edit")
async def edit_meeting(mid: int, request: Request, user: User = Depends(current_user), db: Session = Depends(get_db)):
    m = db.get(Meeting, mid)
    if not m:
        raise HTTPException(404)
    f = await read_form(request)
    m.meeting_date = f.date("m_date")
    m.met_by_id = f.int("m_met_by")
    m.mode = f.str("m_mode")
    m.place = f.str("m_place")
    m.notes = f.str("m_notes") or m.notes
    m.follow_up_date = f.date("m_follow_up")
    m.project_id = f.int("m_project_id")
    audit(db, user, "update", "meeting", m.contact_id, f"edited meeting #{m.id}")
    db.commit()
    flash(request, "Meeting updated.")
    return redirect(f"/contacts/{m.contact_id}")


@meetings_router.post("/{mid}/delete")
def delete_meeting(mid: int, request: Request, user: User = Depends(current_user), db: Session = Depends(get_db)):
    m = db.get(Meeting, mid)
    if m:
        if not (user.is_admin or m.created_by_id in (None, user.id) or m.met_by_id == user.id):
            flash(request, "You can only delete meetings you logged.", "error")
            return redirect(f"/contacts/{m.contact_id}")
        cid = m.contact_id
        audit(db, user, "delete", "meeting", cid, f"deleted meeting #{m.id}")
        db.delete(m)
        db.commit()
        flash(request, "Meeting removed.")
        return redirect(f"/contacts/{cid}")
    return redirect("/contacts")
