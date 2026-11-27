"""Follow-ups (tasks from WhatsApp or added here) and the news page."""
from datetime import datetime, timedelta

from fastapi import APIRouter, Depends, HTTPException, Request
from sqlalchemy import and_, func, or_, select
from sqlalchemy.orm import Session, selectinload

from .. import news, notify, wa_updates
from ..auth import audit, current_user
from ..db import get_db
from ..models import ON_TEAM, Company, NewsItem, Project, Task, User, now
from ..web import flash, read_form, redirect, render

router = APIRouter()


def _team(db):
    return db.scalars(select(User).where(ON_TEAM).order_by(User.full_name)).all()


def _group_key(t: Task) -> str:
    """The same task given to several people ("Diya and Hardik prepare…") shares a key. A to-do list sent in one
    message has one item per task, so the title is part of the key."""
    return f"{t.source_msg_id or f'{t.assigned_by_id}|{t.created_at:%Y%m%d%H%M}'}|{t.title}"


def mine_and_team(db, user: User, status_open: bool = True) -> tuple[list[Task], list[dict]]:
    """Mine = tasks for me alone (only I see them). Team = everything shared with someone else, and others' tasks,
    one row per task with everyone on it. Someone else's own to-dos never show."""
    q = select(Task).options(selectinload(Task.assignee), selectinload(Task.assigned_by), selectinload(Task.project))
    q = q.where(Task.status == "Open") if status_open else q
    rows = db.scalars(q.order_by(Task.due_at.is_(None), Task.due_at, Task.id)).all()
    groups: dict[str, list[Task]] = {}
    for t in rows:
        groups.setdefault(_group_key(t), []).append(t)
    mine, team = [], []
    for ts in groups.values():
        solo = len(ts) == 1
        if solo and ts[0].assignee_id == user.id:
            mine.append(ts[0])
        elif solo and ts[0].assignee_id == ts[0].assigned_by_id:
            continue  # someone's task for themselves: theirs alone
        elif not any(t.private for t in ts):
            team.append({"task": ts[0], "tasks": ts, "people": [t.assignee for t in ts if t.assignee],
                         "with_me": any(t.assignee_id == user.id for t in ts)})
    team.sort(key=lambda g: (not g["with_me"], g["task"].due_at is None, g["task"].due_at or now(), g["task"].id))
    return mine, team


def _due(f, key="due"):
    v = f.str(key)
    if not v:
        return None
    try:
        return datetime.fromisoformat(v)
    except ValueError:
        return None


def panel_ctx(db, user: User) -> dict:
    """Everything the dashboard's To-do / Team follow-ups / Done tabs need."""
    mine, shared = mine_and_team(db, user)
    done = db.scalars(select(Task).options(selectinload(Task.assignee), selectinload(Task.done_by)).where(
        Task.status != "Open",
        or_(Task.assignee_id == user.id, and_(or_(Task.private.is_(None), Task.private.is_(False)),
                                              or_(Task.assigned_by_id.is_(None), Task.assigned_by_id != Task.assignee_id))))
        .order_by(Task.done_at.desc().nulls_last(), Task.id.desc()).limit(40)).all()
    ideas = db.scalars(select(Project).where(Project.section == "ideas", or_(
        (Project.start_date.is_not(None)) & (Project.end_date.is_(None)),
        (Project.recurring_since.is_not(None)) & (Project.recurring_until.is_(None)))).order_by(Project.title)).all()
    return {"my_tasks": mine, "team_tasks": shared, "done_tasks": done, "task_team": _team(db), "task_ideas": ideas,
            "wa_on": notify.enabled()}


@router.get("/tasks")
def tasks_page(user: User = Depends(current_user)):
    return redirect("/#todo")  # follow-ups live on the dashboard


def _back(request: Request) -> str:
    ref = request.headers.get("referer") or "/"
    return ref if "#" in ref else ref + "#todo"


@router.post("/tasks/new")
async def add_task(request: Request, user: User = Depends(current_user), db: Session = Depends(get_db)):
    f = await read_form(request)
    ids = f.ints("assignee_ids") or [user.id]
    if not f.str("title"):
        flash(request, "Write what needs doing.", "error")
        return redirect(_back(request))
    own = ids == [user.id]  # just me = my to-do, kept private; anyone else = a team follow-up posted in the group
    tasks = []
    for uid in ids:
        t = Task(title=f.str("title")[:500], assignee_id=uid, assigned_by_id=user.id, due_at=_due(f),
                 project_id=f.int("project_id"), source="Portal", private=own)
        db.add(t)
        db.flush()
        tasks.append(t)
    if not own:
        wa_updates.announce_tasks(db, tasks, user)
    audit(db, user, "create", "task", tasks[0].id, f.str("title")[:200])
    db.commit()
    flash(request, "Added to your to-do list." if own else
          "Follow-up added" + (" and posted in the WhatsApp group." if notify.enabled() else "."))
    return redirect(_back(request))


def _get(db, tid) -> Task:
    t = db.get(Task, tid)
    if not t:
        raise HTTPException(404)
    return t


@router.post("/tasks/{tid}/done")
async def task_done(tid: int, request: Request, user: User = Depends(current_user), db: Session = Depends(get_db)):
    t = _get(db, tid)
    f = await read_form(request)
    if f.bool("group"):  # a shared task: close it for everyone on it
        key = _group_key(t)
        for other in db.scalars(select(Task).where(Task.status == "Open", Task.id != t.id)):
            if _group_key(other) == key:
                other.status, other.done_at, other.done_by_id = "Done", now(), user.id
    if t.status == "Open":
        t.status, t.done_at, t.done_by_id = "Done", now(), user.id
        if not t.private:  # own to-dos are ticked off quietly
            notify.queue(f"task:{t.id}:done", f"✅ {t.assignee.full_name if t.assignee else user.full_name} finished: "
                         f"{notify.clean(t.title)}", "task", task_id=t.id, db=db)
        audit(db, user, "update", "task", t.id, f"done: {t.title[:150]}")
    db.commit()
    return redirect(_back(request))


@router.post("/tasks/{tid}/reopen")
def task_reopen(tid: int, request: Request, user: User = Depends(current_user), db: Session = Depends(get_db)):
    t = _get(db, tid)
    t.status, t.done_at, t.done_by_id, t.reminded_at = "Open", None, None, None
    audit(db, user, "update", "task", t.id, f"reopened: {t.title[:150]}")
    db.commit()
    return redirect(_back(request))


@router.post("/tasks/{tid}/edit")
async def task_edit(tid: int, request: Request, user: User = Depends(current_user), db: Session = Depends(get_db)):
    t = _get(db, tid)
    f = await read_form(request)
    t.title = f.str("title") or t.title
    t.assignee_id = f.int("assignee_id") or t.assignee_id
    t.project_id = f.int("project_id")
    due = _due(f)
    if due != t.due_at:
        t.due_at, t.reminded_at = due, None  # new deadline, new reminder
    if "remind_times" in f.data:
        import re as _re
        slots = []
        for h, m, ap in _re.findall(r"(\d{1,2})(?::(\d{2}))?\s*(am|pm)?", (f.str("remind_times") or "").lower()):
            h, m = int(h), int(m or 0)
            h = h + 12 if (ap == "pm" and h < 12) or (not ap and 1 <= h <= 7) else (0 if ap == "am" and h == 12 else h)
            if h < 24 and m < 60:
                slots.append(f"{h:02d}:{m:02d}")
        t.remind_times = ",".join(sorted(set(slots))) or None
        t.repeat_daily = f.bool("repeat_daily") and bool(slots)
        t.remind_from = t.remind_from or now().date()
        if t.remind_times:
            t.reminded_at = t.reminded_at or now()
    audit(db, user, "update", "task", t.id, t.title[:200])
    db.commit()
    flash(request, "Saved.")
    return redirect(_back(request))


@router.post("/tasks/{tid}/delete")
def task_delete(tid: int, request: Request, user: User = Depends(current_user), db: Session = Depends(get_db)):
    t = _get(db, tid)
    if not (user.is_admin or t.assigned_by_id == user.id):
        flash(request, "Only Rohit or whoever set it can delete a follow-up. Mark it done instead.", "error")
        return redirect(_back(request))
    audit(db, user, "delete", "task", t.id, t.title[:200])
    db.delete(t)
    db.commit()
    return redirect(_back(request))


# ---------------------------------------------------------------- news

@router.get("/news")
def news_page(request: Request, user: User = Depends(current_user), db: Session = Depends(get_db)):
    """By company (default): each company's headlines together, the ones we're working on first. Latest: one feed
    by day."""
    p = request.query_params
    days = int(p.get("days") or 30) if (p.get("days") or "30").isdigit() else 30
    watch = news.watchlist(db)
    info = {w["company_id"]: w for w in watch if w["company_id"]}
    show = p.get("show") or "all"
    q = select(NewsItem).options(selectinload(NewsItem.company)).where(
        func.coalesce(NewsItem.published_at, NewsItem.created_at) >= now() - timedelta(days=days),
        or_(NewsItem.ai_keep.is_(None), NewsItem.ai_keep.is_(True)))  # off-topic by the AI brain's read: hidden
    if p.get("company", "").isdigit():
        q = q.where(NewsItem.company_id == int(p["company"]))
    if p.get("kind"):
        q = q.where(NewsItem.kind == p["kind"])
    rows = db.scalars(q.order_by(NewsItem.published_at.desc().nulls_last(), NewsItem.score.desc()).limit(1500)).all()
    if p.get("label"):
        rows = [n for n in rows if news.label(n.tags) == p["label"]]
    if show in ("active", "past"):
        rows = [n for n in rows if n.company_id in info and info[n.company_id]["active"] == (show == "active")]
    view = p.get("view") or "company"
    groups: dict = {}
    if view == "latest":
        for n in rows[:400]:
            groups.setdefault((n.published_at or n.created_at).date(), []).append(n)
    else:
        for n in rows:
            groups.setdefault(n.company_id, []).append(n)
        order = lambda cid: (cid is None, not info.get(cid, {}).get("active"),  # noqa: E731
                             -max((x.published_at or x.created_at).timestamp() for x in groups[cid]))
        groups = {cid: groups[cid] for cid in sorted(groups, key=order)}
    return render(request, "news.html", groups=groups, view=view, info=info, show=show, progress=news.progress,
                  n=len(rows), days=days, labels=[name for _, name in news.LABELS],
                  companies=sorted((w for w in watch if w["company_id"]), key=lambda w: w["name"].lower()))


@router.get("/news/watch")
def news_watch_page(request: Request, user: User = Depends(current_user), db: Session = Depends(get_db)):
    """How each company is searched: its names, brands and peers."""
    watch = news.watchlist(db)
    ids = [w["company_id"] for w in watch if w["company_id"]]
    companies = {c.id: c for c in db.scalars(select(Company).where(Company.id.in_(ids)))}
    watch.sort(key=lambda w: (not w["active"], w["name"].lower()))
    return render(request, "news_watch.html", watch=watch, companies=companies)


@router.post("/news/fetch")
def news_fetch(request: Request, user: User = Depends(current_user)):
    if news.progress["running"]:
        flash(request, "Already checking the news.", "warn")
    else:
        news.start_fetch(days=7)
        flash(request, "Checking the news for every company we track (about ten minutes). Refresh to see it.")
    return redirect("/news")


@router.post("/news/watch/{cid}")
async def news_watch(cid: int, request: Request, user: User = Depends(current_user), db: Session = Depends(get_db)):
    c = db.get(Company, cid)
    if not c:
        raise HTTPException(404)
    f = await read_form(request)
    c.news_keywords = ", ".join(dict.fromkeys(x.strip() for x in (f.str("brands") or "").replace("\n", ",").split(",")
                                              if x.strip())) or None
    if "search_as" in f.data:
        c.news_names = (f.str("search_as") or "").strip() or None
    audit(db, user, "update", "company", c.id,
          f"{c.name}: news as {c.news_names or '-'}; brands to watch {c.news_keywords or '-'}")
    db.commit()
    flash(request, f"Saved what to watch for {c.name}.")
    ref = request.headers.get("referer") or ""
    return redirect(f"/coverage/{cid}#news" if "/coverage/" in ref else f"/news/watch#c{cid}")
