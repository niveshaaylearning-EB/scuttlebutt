from datetime import date, datetime, timedelta

from fastapi import APIRouter, Depends, Request
from sqlalchemy import func, or_, select
from sqlalchemy.orm import Session, selectinload

from .. import config
from ..auth import current_user
from ..db import get_db
from ..models import ON_TEAM, Company, Contact, Document, Event, Location, Meeting, Project, ProjectNote, User
from ..utils import fy_quarter
from ..web import render
from .tracker import quarter_bounds

router = APIRouter()


@router.get("/")
def dashboard(request: Request, user: User = Depends(current_user), db: Session = Depends(get_db)):
    """Summary only: what's open, what's due, who's on what. Details live in each section."""
    today = date.today()
    month_start = today.replace(day=1)
    q = fy_quarter()
    qs, qe = quarter_bounds(q)
    # notes + files are loaded up front for "last SB update": one query each instead of one per idea
    ideas = db.scalars(select(Project).where(Project.section == "ideas")
                       .options(selectinload(Project.analysts), selectinload(Project.owner),
                                selectinload(Project.notes).selectinload(ProjectNote.author),
                                selectinload(Project.documents).selectinload(Document.uploaded_by))).all()
    open_new = [p for p in ideas if p.start_date and not p.end_date]
    quarter_new = [p for p in ideas if p.start_date and p.start_date <= qe and (not p.end_date or p.end_date >= qs)]
    closed_q = [p for p in quarter_new if p.end_date]
    recurring = [p for p in ideas if p.is_recurring]
    rec_recent = sorted(recurring, key=lambda p: (p.last_update or {}).get("at") or datetime.min, reverse=True)
    stage_counts = {s: sum(1 for p in quarter_new if p.status == s) for s in config.IDEA_STAGES}

    count = lambda stmt: db.scalar(select(func.count()).select_from(stmt.subquery()))  # noqa: E731
    kpi = {
        "open_new": len(open_new), "quarter_new": len(quarter_new), "closed_q": len(closed_q),
        "recurring": len(recurring),
        "rec_updated_q": sum(1 for p in recurring if p.last_update and p.last_update["at"].date() >= qs),
        "meetings_month": count(select(Meeting.id).where(Meeting.meeting_date >= month_start)),
        "events_review": count(select(Event.id).where(Event.status == "To review", Event.start_date >= today)),
        "events_upcoming": count(select(Event.id).where(Event.status.in_(("Shortlisted", "Attending")),
                                                        Event.start_date >= today,
                                                        Event.start_date <= today + timedelta(days=30))),
    }
    mine_new = [p for p in open_new if user in p.analysts]
    mine_rec = [p for p in recurring if p.owner_id == user.id]

    follow_ups = db.scalars(
        select(Meeting).options(selectinload(Meeting.contact), selectinload(Meeting.met_by))
        .where(Meeting.follow_up_date.is_not(None), Meeting.follow_up_done.is_(False),
               Meeting.follow_up_date <= today + timedelta(days=7))
        .order_by(Meeting.follow_up_date).limit(20)).all()
    upcoming = db.scalars(
        select(Event).options(selectinload(Event.attendees))
        .where(Event.status.in_(("Shortlisted", "Attending")), Event.start_date >= today,
               Event.start_date <= today + timedelta(days=45))
        .order_by(Event.start_date).limit(10)).all()

    team = db.scalars(select(User).where(ON_TEAM).order_by(User.full_name)).all()
    met = dict(db.execute(select(Meeting.met_by_id, func.count()).where(Meeting.meeting_date >= month_start)
                          .group_by(Meeting.met_by_id)).all())
    workload = [{"user": u,
                 "open_new": sum(1 for p in open_new if u in p.analysts),
                 "closed_q": sum(1 for p in closed_q if u in p.analysts),
                 "recurring": sum(1 for p in recurring if p.owner_id == u.id),
                 "met": met.get(u.id, 0)}
                for u in team]
    unassigned = [p for p in open_new if not p.analysts]
    from ..models import PriceAlert
    market_alerts = db.scalars(select(PriceAlert).options(selectinload(PriceAlert.company))
                               .where(PriceAlert.day >= today - timedelta(days=3))
                               .order_by(PriceAlert.day.desc(), PriceAlert.id.desc()).limit(8)).all()
    # To-do = for me alone (only I see them); Team follow-ups = shared with someone else, and others' work
    from .followups import panel_ctx
    return render(request, "dashboard.html", kpi=kpi, q=q, stage_counts=stage_counts, mine_new=mine_new,
                  mine_rec=mine_rec, follow_ups=follow_ups, upcoming=upcoming, workload=workload,
                  unassigned=unassigned, rec_recent=rec_recent, market_alerts=market_alerts, **panel_ctx(db, user))


@router.get("/search")
def search(request: Request, q: str = "", user: User = Depends(current_user), db: Session = Depends(get_db)):
    q = q.strip()
    res = {"contacts": [], "companies": [], "projects": [], "events": [], "locations": []}
    if len(q) >= 2:
        like = f"%{q}%"
        res["contacts"] = db.scalars(select(Contact).where(or_(
            Contact.name.ilike(like), Contact.organisation.ilike(like), Contact.phone.ilike(like),
            Contact.email.ilike(like), Contact.city.ilike(like), Contact.sector.ilike(like))).limit(30)).all()
        res["companies"] = db.scalars(select(Company).where(or_(
            Company.name.ilike(like), Company.industry.ilike(like), Company.ticker.ilike(like))).limit(30)).all()
        res["projects"] = db.scalars(select(Project).where(or_(
            Project.title.ilike(like), Project.industry.ilike(like), Project.objective.ilike(like))).limit(30)).all()
        res["events"] = db.scalars(select(Event).where(or_(
            Event.name.ilike(like), Event.industry.ilike(like), Event.city.ilike(like))).limit(30)).all()
        res["locations"] = db.scalars(select(Location).options(selectinload(Location.company)).where(or_(
            Location.name.ilike(like), Location.address.ilike(like), Location.phone.ilike(like))).limit(30)).all()
    return render(request, "search.html", q=q, res=res)
