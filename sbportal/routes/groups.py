"""Peer groups of companies (e.g. EV two-wheelers) with store counts and openings / closures over time."""
import re
from datetime import timedelta

from fastapi import APIRouter, Depends, HTTPException, Request
from sqlalchemy import func, select
from sqlalchemy.orm import Session, selectinload

from .. import automap, store_watch
from ..auth import audit, current_user
from ..db import get_db
from ..models import Company, CompanyGroup, Location, StoreChange, User, now
from ..web import flash, read_form, redirect, render

router = APIRouter()


def _stats(db, ids: list[int]) -> dict[int, dict]:
    """Per company: open stores, states, openings / closures in the last 15, 30 and 90 days."""
    out = {i: {"open": 0, "closed": 0, "states": 0, "o15": 0, "o30": 0, "o90": 0, "c15": 0, "c30": 0, "c90": 0}
           for i in ids}
    if not ids:
        return out
    for cid, n, states in db.execute(select(Location.company_id, func.count(), func.count(func.distinct(Location.state)))
                                     .where(Location.company_id.in_(ids), Location.closed_at.is_(None))
                                     .group_by(Location.company_id)):
        out[cid].update(open=n, states=states)
    for cid, n in db.execute(select(Location.company_id, func.count()).where(
            Location.company_id.in_(ids), Location.closed_at.is_not(None)).group_by(Location.company_id)):
        out[cid]["closed"] = n
    t = now()
    for ch in db.scalars(select(StoreChange).where(StoreChange.company_id.in_(ids), StoreChange.at >= t - timedelta(days=90))):
        k = "o" if ch.kind in ("opened", "reopened") else "c"
        age = (t - ch.at).days
        for days in (15, 30, 90):
            if age <= days:
                out[ch.company_id][f"{k}{days}"] += 1
    return out


def _add_companies(db, g: CompanyGroup, text: str) -> tuple[list[str], list[int]]:
    """Add names to a group. Unknown names become companies and get mapped automatically."""
    added, to_map = [], []
    for name in [n.strip() for n in re.split(r"[,\n]", text or "") if n.strip()]:
        c = db.scalar(select(Company).where(func.lower(Company.name) == name.lower()))
        if c is None:
            c = Company(name=name, kind="Company", source=f"Group: {g.name}")
            db.add(c)
            db.flush()
            to_map.append(c.id)
        elif not c.locations and not c.last_store_search_at:
            to_map.append(c.id)
        if c not in g.companies:
            g.companies.append(c)
            added.append(c.name)
    return added, to_map


@router.get("/groups")
def groups_page(request: Request, user: User = Depends(current_user), db: Session = Depends(get_db)):
    groups = db.scalars(select(CompanyGroup).options(selectinload(CompanyGroup.companies))
                        .order_by(CompanyGroup.name)).all()
    ids = sorted({c.id for g in groups for c in g.companies})
    stats = _stats(db, ids)
    recent = store_watch.changes(db, ids, days=30, limit=40) if ids else []
    return render(request, "groups/list.html", groups=groups, stats=stats, recent=recent,
                  progress=store_watch.progress)


@router.post("/groups")
async def create_group(request: Request, user: User = Depends(current_user), db: Session = Depends(get_db)):
    f = await read_form(request)
    name = (f.str("name") or "").strip()
    if not name:
        flash(request, "Give the group a name.", "error")
        return redirect("/groups")
    if db.scalar(select(CompanyGroup).where(func.lower(CompanyGroup.name) == name.lower())):
        flash(request, f"There's already a group called {name}.", "error")
        return redirect("/groups")
    g = CompanyGroup(name=name)
    db.add(g)
    db.flush()
    added, to_map = _add_companies(db, g, f.str("companies"))
    audit(db, user, "create", "group", g.id, f"{name}: {', '.join(added)}"[:300])
    db.commit()
    for cid in to_map:
        automap.enqueue(cid)
    flash(request, f"Group {name} created with {len(added)} companies."
          + (f" Finding stores for {len(to_map)} new ones." if to_map else ""))
    return redirect(f"/groups/{g.id}")


def _get(db, gid) -> CompanyGroup:
    g = db.get(CompanyGroup, gid)
    if not g:
        raise HTTPException(404)
    return g


@router.get("/groups/{gid}")
def group_page(gid: int, request: Request, user: User = Depends(current_user), db: Session = Depends(get_db)):
    g = _get(db, gid)
    p = request.query_params
    ids = [c.id for c in g.companies]
    days = int(p.get("days") or 90)
    feed = store_watch.changes(db, ids, days=days, kind=p.get("kind") or None) if ids else []
    by_state: dict[str, dict[int, int]] = {}
    for cid, state, n in db.execute(select(Location.company_id, Location.state, func.count()).where(
            Location.company_id.in_(ids), Location.closed_at.is_(None)).group_by(Location.company_id, Location.state)):
        by_state.setdefault(state or "Unknown", {})[cid] = n
    states = sorted(by_state, key=lambda s: -sum(by_state[s].values()))
    return render(request, "groups/view.html", g=g, stats=_stats(db, ids), feed=feed, days=days,
                  by_state=by_state, states=states, progress=store_watch.progress,
                  refresh_days=store_watch.REFRESH_DAYS)


@router.post("/groups/{gid}/add")
async def group_add(gid: int, request: Request, user: User = Depends(current_user), db: Session = Depends(get_db)):
    g = _get(db, gid)
    f = await read_form(request)
    added, to_map = _add_companies(db, g, f.str("companies"))
    audit(db, user, "update", "group", g.id, f"{g.name}: added {', '.join(added)}"[:300])
    db.commit()
    for cid in to_map:
        automap.enqueue(cid)
    flash(request, f"Added {', '.join(added) or 'nothing new'}." + (f" Finding stores for {len(to_map)}." if to_map else ""))
    return redirect(f"/groups/{gid}")


@router.post("/groups/{gid}/remove/{cid}")
def group_remove(gid: int, cid: int, request: Request, user: User = Depends(current_user), db: Session = Depends(get_db)):
    g = _get(db, gid)
    g.companies = [c for c in g.companies if c.id != cid]
    audit(db, user, "update", "group", g.id, f"{g.name}: removed company {cid}")
    db.commit()
    return redirect(f"/groups/{gid}")


@router.post("/groups/{gid}/refresh")
def group_refresh(gid: int, request: Request, user: User = Depends(current_user), db: Session = Depends(get_db)):
    g = _get(db, gid)
    if store_watch.progress["running"]:
        flash(request, "A store refresh is already running.", "warn")
    else:
        store_watch.start([c.id for c in g.companies])
        flash(request, f"Re-reading the store pages of {len(g.companies)} companies. Big lists take a few minutes.")
    return redirect(f"/groups/{gid}")


@router.post("/groups/{gid}/rename")
async def group_rename(gid: int, request: Request, user: User = Depends(current_user), db: Session = Depends(get_db)):
    g = _get(db, gid)
    f = await read_form(request)
    if f.bool("delete"):
        audit(db, user, "delete", "group", g.id, g.name)
        db.delete(g)
        db.commit()
        flash(request, "Group deleted. Its companies and stores are untouched.")
        return redirect("/groups")
    g.name = f.str("name") or g.name
    db.commit()
    return redirect(f"/groups/{gid}")


@router.post("/companies/{cid}/store-url")
async def set_store_url(cid: int, request: Request, user: User = Depends(current_user), db: Session = Depends(get_db)):
    c = db.get(Company, cid)
    if not c:
        raise HTTPException(404)
    f = await read_form(request)
    url = f.str("store_url")
    if url and not url.startswith("http"):
        url = "https://" + url
    c.store_url = url
    audit(db, user, "update", "company", c.id, f"{c.name}: store page {url or '-'}")
    db.commit()
    if url and f.bool("refresh_now") and not store_watch.progress["running"]:
        store_watch.start([c.id])
        flash(request, f"Saved. Reading {c.name}'s store page now.")
    else:
        flash(request, "Store page saved.")
    nxt = f.str("next") or ""
    return redirect(nxt if nxt.startswith("/") and not nxt.startswith("//") else f"/companies/{cid}")
