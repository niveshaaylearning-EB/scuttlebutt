import json
import mimetypes
import re
from datetime import date
from urllib.parse import quote

from fastapi import APIRouter, Depends, HTTPException, Request
from fastapi.responses import FileResponse, JSONResponse, Response
from sqlalchemy import and_, func, or_, select
from sqlalchemy.orm import Session, selectinload

from .. import config, doc_copies, notify
from ..auth import admin_user, audit, current_user
from ..db import get_db
from ..exports import d, stamp, xlsx_response
from ..models import ON_TEAM, SYSTEM_NOTE_PREFIXES, Company, Contact, Document, DocumentFile, Project, ProjectNote, User, now
from ..web import back, flash, read_form, redirect, render

router = APIRouter(prefix="/projects")
docs_router = APIRouter(prefix="/documents")

DOC_CATEGORIES = ["Questionnaire", "Field notes", "Data / Excel", "Draft note", "Final report", "Presentation",
                  "Recording", "Photo", "Other"]


def _next(f, fallback: str) -> str:
    """Return to the page the form came from (e.g. the quarterly tracker) when it says so."""
    nxt = f.str("next")
    return nxt if nxt and nxt.startswith("/") and not nxt.startswith("//") else fallback


def _team(db):
    return db.scalars(select(User).where(ON_TEAM).order_by(User.full_name)).all()


def _all_analysts(db):
    """Today's team and past analysts (not people outside the team who only sign in)."""
    return db.scalars(select(User).where(User.team.is_(True)).order_by(User.can_login.desc(), User.full_name)).all()


def _filtered(request: Request, user: User):
    p = request.query_params
    q = select(Project).options(selectinload(Project.analysts), selectinload(Project.company),
                                selectinload(Project.documents))
    if p.get("q"):
        like = f"%{p['q'].strip()}%"
        q = q.where(or_(Project.title.ilike(like), Project.industry.ilike(like), Project.objective.ilike(like),
                        Project.conclusion.ilike(like), Project.legacy_assigned.ilike(like)))
    if p.get("status"):
        q = q.where(Project.status == p["status"])
    if p.get("type"):
        q = q.where(Project.research_type == p["type"])
    if p.get("origin"):
        q = q.where(Project.idea_origin == p["origin"])
    if p.get("analyst"):
        q = q.where(Project.analysts.any(User.id == int(p["analyst"])))
    if p.get("mine") == "1":
        q = q.where(Project.analysts.any(User.id == user.id))
    if p.get("year"):
        y = int(p["year"])
        q = q.where(func.coalesce(Project.start_date, Project.created_at) >= date(y, 1, 1),
                    func.coalesce(Project.start_date, Project.created_at) < date(y + 1, 1, 1))
    return q


LIBRARY = or_(Project.section == "library", Project.section.is_(None))
CLOSED_IDEA = and_(Project.section == "ideas", Project.end_date.is_not(None))  # closed ideas join the library by themselves


def _when(p: Project):
    return p.end_date or p.start_date or p.created_at.date()


def summary_of(p: Project) -> str:
    """One or two lines for the card: conclusion, else what they do, else the latest real comment."""
    if p.conclusion:
        return p.conclusion
    real = [n for n in p.notes if n.author_id and not n.body.startswith(SYSTEM_NOTE_PREFIXES)]
    if real:
        return real[0].body
    return p.about or p.objective or ""


@router.get("")
def list_projects(request: Request, user: User = Depends(current_user), db: Session = Depends(get_db)):
    """Research library: closed ideas plus older notes, reports and data work (live ideas are in the tracker)."""
    params = request.query_params
    kind = params.get("kind", "all")
    where = {"ideas": CLOSED_IDEA, "older": LIBRARY}.get(kind, or_(LIBRARY, CLOSED_IDEA))
    q = _filtered(request, user).options(selectinload(Project.notes)).where(where)
    if params.get("sector"):
        q = q.where(Project.industry == params["sector"])
    rows = sorted(db.scalars(q).all(), key=lambda p: (_when(p), p.id), reverse=True)
    everything = db.scalars(select(Project).options(selectinload(Project.documents))
                            .where(or_(LIBRARY, CLOSED_IDEA))).all()
    years = sorted({_when(p).year for p in everything}, reverse=True)
    sectors = sorted({p.industry for p in everything if p.industry})
    stats = {"all": len(everything), "ideas": sum(1 for p in everything if p.section == "ideas"),
             "older": sum(1 for p in everything if p.section != "ideas"),
             "files": sum(len(p.documents) for p in everything), "sectors": len(sectors)}
    groups: dict[int, list] = {}
    for p in rows:
        groups.setdefault(_when(p).year, []).append(p)
    palette = {s: i % 8 for i, s in enumerate(sectors)}
    return render(request, "projects/list.html", rows=rows, groups=groups, team=_all_analysts(db), years=years,
                  sectors=sectors, stats=stats, kind=kind, palette=palette, summary_of=summary_of, when=_when)


def _form_ctx(db):
    return dict(team=_team(db), all_analysts=_all_analysts(db),
                companies=db.scalars(select(Company).order_by(Company.name)).all())


@router.get("/new")
def new_project(request: Request, user: User = Depends(current_user), db: Session = Depends(get_db)):
    return render(request, "projects/form.html", p=None, **_form_ctx(db))


def _apply(p: Project, f, db):
    p.title = f.str("title") or p.title
    p.company_id = f.int("company_id")
    p.industry = f.str("industry")
    p.about = f.str("about")
    p.approach = ", ".join(f.list("approach")) or None
    p.status = f.str("status") or p.status or "Concluded"
    p.priority = f.str("priority")
    p.start_date = f.date("start_date")
    p.target_date = f.date("target_date")
    p.end_date = f.date("end_date")
    if p.status in ("Concluded", "Closed") and not p.end_date and p.start_date:
        p.end_date = date.today()
    if p.section == "ideas":
        p.recurring_since = f.date("recurring_since")
        p.owner_id = f.int("owner_id")
        p.frequency = f.str("frequency") or p.frequency
    p.sample_size = f.int("sample_size")
    p.budget = f.str("budget")
    p.objective = f.str("objective")
    p.key_questions = f.str("key_questions")
    p.conclusion = f.str("conclusion")
    ids = set(f.ints("analyst_ids"))
    p.analysts = db.scalars(select(User).where(User.id.in_(ids))).all() if ids else []


@router.post("/new")
async def create_project(request: Request, user: User = Depends(current_user), db: Session = Depends(get_db)):
    f = await read_form(request)
    if not f.str("title"):
        flash(request, "Give the project a title.", "error")
        return back(request)
    p = Project(title=f.str("title"), created_by_id=user.id, source="Portal", section="library")
    _apply(p, f, db)
    if not p.analysts:
        p.analysts = [user]
    db.add(p)
    db.flush()
    audit(db, user, "create", "project", p.id, p.title)
    db.commit()
    flash(request, "Added to the research library.")
    return redirect(f"/projects/{p.id}")


@router.get("/export.xlsx")
def export(request: Request, user: User = Depends(current_user), db: Session = Depends(get_db)):
    rows = db.scalars(_filtered(request, user).options(selectinload(Project.notes))
                      .where(or_(LIBRARY, CLOSED_IDEA)).order_by(Project.end_date.desc().nulls_last())).all()
    out = [["Closed idea" if p.section == "ideas" else "Older work", p.title, p.industry,
            ", ".join(a.full_name for a in p.analysts) or p.legacy_assigned, d(p.start_date), d(p.end_date),
            len(p.documents), summary_of(p)] for p in rows]
    return xlsx_response(f"SB research library {stamp()}.xlsx", [
        "Kind", "Title", "Sector", "Analysts", "Started", "Closed", "Documents", "Summary"], out, "Library")


def _get(db, pid) -> Project:
    p = db.get(Project, pid)
    if not p:
        raise HTTPException(404, "Project not found")
    return p


@router.get("/{pid}")
def view_project(pid: int, request: Request, user: User = Depends(current_user), db: Session = Depends(get_db)):
    p = _get(db, pid)
    related = []
    if p.company_id:
        related = db.scalars(select(Project).where(Project.company_id == p.company_id, Project.id != p.id)
                             .order_by(Project.start_date.desc().nulls_last())).all()
    else:
        related = db.scalars(select(Project).where(func.lower(Project.title) == p.title.lower(), Project.id != p.id)).all()
    all_contacts = db.scalars(select(Contact).order_by(Contact.name)).all()
    from .. import cloud
    cloud_ready = cloud.google_connected(user) or cloud.microsoft_connected(user)
    return render(request, "projects/view.html", p=p, related=related, doc_categories=DOC_CATEGORIES,
                  all_contacts=all_contacts, cloud_ready=cloud_ready, **_form_ctx(db))


@router.get("/{pid}/edit")
def edit_project(pid: int, request: Request, user: User = Depends(current_user), db: Session = Depends(get_db)):
    return render(request, "projects/form.html", p=_get(db, pid), **_form_ctx(db))


@router.post("/{pid}/edit")
async def update_project(pid: int, request: Request, user: User = Depends(current_user), db: Session = Depends(get_db)):
    p = _get(db, pid)
    f = await read_form(request)
    old_status, before = p.status, list(p.analysts)
    _apply(p, f, db)
    if old_status != p.status:
        p.notes.append(ProjectNote(author_id=user.id, body=f"Status changed: {old_status} -> {p.status}"))
    audit(db, user, "update", "project", p.id, p.title)
    db.commit()
    if p.section == "ideas":  # the same group notes as the tracker
        if {a.id for a in before} != {a.id for a in p.analysts}:
            notify.assignment(p, user, before)
        if (old_status == "Closed") != (p.status == "Closed"):
            notify.idea_closed(p, user, old_status == "Closed")
    flash(request, "Project saved.")
    return redirect(f"/projects/{pid}")


@router.post("/{pid}/status")
async def set_status(pid: int, request: Request, user: User = Depends(current_user), db: Session = Depends(get_db)):
    p = _get(db, pid)
    f = await read_form(request)
    new = f.str("status")
    if new not in config.PROJECT_STATUSES:
        raise HTTPException(400)
    if new != p.status:
        p.notes.append(ProjectNote(author_id=user.id, body=f"Status changed: {p.status} -> {new}"))
        p.status = new
        if new == "Concluded" and not p.end_date:
            p.end_date = date.today()
        if new in ("Planned", "In Field") and not p.start_date:
            p.start_date = date.today()
        audit(db, user, "update", "project", p.id, f"status -> {new}")
        db.commit()
    if request.headers.get("x-requested-with") == "fetch":
        return JSONResponse({"ok": True})
    return back(request, f"/projects/{pid}")


@router.post("/{pid}/notes")
async def add_note(pid: int, request: Request, user: User = Depends(current_user), db: Session = Depends(get_db)):
    p = _get(db, pid)
    f = await read_form(request)
    body = f.str("body")
    if body:
        p.notes.append(ProjectNote(author_id=user.id, body=body))
        p.updated_at = now()
        db.commit()
        flash(request, "Note added.")
    return redirect(_next(f, f"/projects/{pid}#notes"))


@router.post("/{pid}/notes/{nid}/delete")
def delete_note(pid: int, nid: int, request: Request, user: User = Depends(current_user), db: Session = Depends(get_db)):
    n = db.get(ProjectNote, nid)
    if n and n.project_id == pid and (user.is_admin or n.author_id == user.id):
        db.delete(n)
        db.commit()
        flash(request, "Note deleted.")
    else:
        flash(request, "You can only delete your own notes.", "error")
    return redirect(f"/projects/{pid}#notes")


@router.post("/{pid}/checklist")
async def save_checklist(pid: int, request: Request, user: User = Depends(current_user), db: Session = Depends(get_db)):
    p = _get(db, pid)
    f = await read_form(request)
    ticked = set(f.list("item"))
    p.checklist_json = json.dumps({item: (item in ticked) for group in config.CHECKLIST.values() for item in group})
    db.commit()
    flash(request, "Checklist saved.")
    return redirect(f"/projects/{pid}#checklist")


@router.post("/{pid}/contacts")
async def set_contacts(pid: int, request: Request, user: User = Depends(current_user), db: Session = Depends(get_db)):
    p = _get(db, pid)
    f = await read_form(request)
    ids = set(f.ints("contact_ids"))
    p.contacts = db.scalars(select(Contact).where(Contact.id.in_(ids))).all() if ids else []
    db.commit()
    flash(request, "Linked contacts updated.")
    return redirect(f"/projects/{pid}#contacts")


@router.post("/{pid}/next-round")
def next_round(pid: int, request: Request, user: User = Depends(current_user), db: Session = Depends(get_db)):
    """Start a new round of a recurring idea: copies the setup, links back to the previous round."""
    old = _get(db, pid)
    m = re.search(r"\(Phase-?(\d+)\)|\bRound (\d+)\b", old.title, re.I)
    n = int(m.group(1) or m.group(2)) + 1 if m else 2
    base = re.sub(r"\s*\(Phase-?\d+\)|\s*Round \d+", "", old.title, flags=re.I).strip()
    p = Project(
        title=f"{base} (Phase-{n})", company_id=old.company_id, industry=old.industry,
        research_type=old.research_type, approach=old.approach, idea_origin="Recurring", status="Planned",
        start_date=date.today(), sample_size=old.sample_size, objective=old.objective,
        key_questions=old.key_questions, created_by_id=user.id, source=f"Next round of #{old.id}",
    )
    p.analysts = list(old.analysts) or [user]
    p.contacts = list(old.contacts)
    p.notes.append(ProjectNote(author_id=user.id, body=f"Started as the next round of \"{old.title}\" (#{old.id})."))
    db.add(p)
    db.flush()
    audit(db, user, "create", "project", p.id, f"next round of #{old.id}")
    db.commit()
    flash(request, "New round created with the same setup. Update the dates and questions.")
    return redirect(f"/projects/{p.id}/edit")


@router.post("/{pid}/delete")
def delete_project(pid: int, request: Request, user: User = Depends(admin_user), db: Session = Depends(get_db)):
    p = _get(db, pid)
    for doc in p.documents:
        if doc.stored_name:
            path = config.UPLOAD_DIR / doc.stored_name
            if path.exists():
                path.unlink()
    audit(db, user, "delete", "project", p.id, p.title)
    db.delete(p)
    db.commit()
    flash(request, "Project deleted.")
    return redirect("/projects")


# ---------------------------------------------------------------- documents

def _safe_name(name: str) -> str:
    name = re.sub(r"[^\w\-. ()]", "_", name).strip() or "file"
    return name[-150:]


@router.post("/{pid}/documents")
async def upload_documents(pid: int, request: Request, user: User = Depends(current_user), db: Session = Depends(get_db)):
    p = _get(db, pid)
    f = await read_form(request)
    files = f.files("files")
    category = f.str("category")
    added = 0
    limit = config.MAX_UPLOAD_MB * 1024 * 1024
    for up in files:  # the file goes into the database, not onto this computer's disk
        buf, size = [], 0
        while chunk := await up.read(1024 * 1024):
            size += len(chunk)
            if size > limit:
                break
            buf.append(chunk)
        if size > limit:
            flash(request, f"{up.filename} is larger than {config.MAX_UPLOAD_MB} MB and was skipped.", "error")
            continue
        doc = Document(title=f.str("title") if len(files) == 1 and f.str("title") else up.filename,
                       category=category, filename=up.filename, uploaded_by_id=user.id)
        p.documents.append(doc)
        db.flush()
        doc_copies.store(db, doc, b"".join(buf), up.filename,
                         up.content_type or mimetypes.guess_type(up.filename)[0])
        added += 1
    link = f.str("url")
    new_link = None
    if link:
        new_link = Document(title=f.str("link_title") or link, url=link, category=category, uploaded_by_id=user.id)
        p.documents.append(new_link)
        added += 1
    if added:
        audit(db, user, "upload", "project", p.id, f"{added} document(s)")
        db.commit()
        if new_link:
            doc_copies.start([new_link.id])  # save a copy of the linked file in the background
        flash(request, f"Added {added} document(s)." + (" A copy of the linked file is being saved." if new_link else ""))
    elif not files:
        flash(request, "Choose a file or paste a link.", "error")
    return redirect(_next(f, f"/projects/{pid}#documents"))


@docs_router.get("/{did}/download")
def download(did: int, user: User = Depends(current_user), db: Session = Depends(get_db)):
    doc = db.get(Document, did)
    if not doc:
        raise HTTPException(404)
    inline = (doc.content_type or "").startswith(("application/pdf", "image/"))
    data = db.scalar(select(DocumentFile.data).where(DocumentFile.document_id == did))
    if data is not None:
        name = doc.filename or _safe_name(doc.title)
        ascii_name = name.encode("ascii", "replace").decode().replace("?", "_").replace('"', "")
        return Response(bytes(data), media_type=doc.content_type or "application/octet-stream", headers={
            "Content-Disposition": f"{'inline' if inline else 'attachment'}; filename=\"{ascii_name}\"; "
                                   f"filename*=UTF-8''{quote(name)}"})
    if not doc.stored_name:  # older uploads that are still only on disk
        raise HTTPException(404)
    path = (config.UPLOAD_DIR / doc.stored_name).resolve()
    if config.UPLOAD_DIR.resolve() not in path.parents or not path.exists():
        raise HTTPException(404, "File missing on disk")
    return FileResponse(path, filename=doc.filename or path.name, media_type=doc.content_type,
                        content_disposition_type="inline" if inline else "attachment")


@docs_router.post("/{did}/refresh")
async def refresh_copy(did: int, request: Request, user: User = Depends(current_user), db: Session = Depends(get_db)):
    """Fetch the linked file again now (e.g. after it was shared as 'anyone with the link')."""
    f = await read_form(request)
    doc = db.get(Document, did)
    if not doc or not doc.url:
        raise HTTPException(404)
    res = doc_copies.save_copy(did)
    ok = res in ("changed", "same as before")
    flash(request, f"{doc.title}: " + ("saved." if ok else res), "ok" if ok else "warn")
    return redirect(_next(f, f"/projects/{doc.project_id}#documents"))


@docs_router.post("/{did}/delete")
async def delete_document(did: int, request: Request, user: User = Depends(current_user), db: Session = Depends(get_db)):
    f = await read_form(request)
    doc = db.get(Document, did)
    if not doc:
        raise HTTPException(404)
    pid = doc.project_id
    if not (user.is_admin or doc.uploaded_by_id in (None, user.id)):
        flash(request, "Only the uploader or an admin can delete this document.", "error")
        return redirect(f"/projects/{pid}#documents")
    if doc.stored_name:
        (config.UPLOAD_DIR / doc.stored_name).unlink(missing_ok=True)
    audit(db, user, "delete", "document", pid, doc.title)
    db.delete(doc)
    db.commit()
    flash(request, "Document removed.")
    return redirect(_next(f, f"/projects/{pid}#documents"))
