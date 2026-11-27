"""Vehicle registrations (Vahan): industry volumes by day, week and month, by segment and by maker, all fuels or
EV only."""
import re

from fastapi import APIRouter, Depends, HTTPException, Request
from sqlalchemy.orm import Session

from .. import vahan
from ..auth import audit, current_user
from ..db import get_db
from ..models import Company, User
from ..web import flash, read_form, redirect, render
from .coverage import spark_path

router = APIRouter(prefix="/vahan")
TOP = 20  # makers shown by default (EV: plus the key players outside them)


@router.get("")
def vahan_page(request: Request, user: User = Depends(current_user), db: Session = Depends(get_db)):
    p = request.query_params
    seg = p.get("seg") if p.get("seg") in vahan.SEGMENTS else "all"
    ev = p.get("fuel") == "ev" and seg in vahan.EV_SEGMENTS
    period = p.get("p") if p.get("p") in vahan.PERIODS else None
    v = None
    if vahan.read_at(db):  # before that, the first read is still going: half the tables aren't in yet
        period = period or vahan.default_period(db)
        v = vahan.view(db, seg, ev, period)
    period = period or "week"
    q = (p.get("q") or "").strip().lower()
    sections = []
    if v and not v.get("empty"):
        # EV two-wheelers: scooters and motorcycles apart, each with its own shares
        kinds = [("Electric scooters", "scooter"), ("Electric motorcycles", "motorcycle")] if v["types"] else [(None, None)]
        for title, kind in kinds:
            rows = [m for m in v["makers"] if kind is None or m["type"] == kind]
            if q:
                rows = [m for m in rows if q in m["name"].lower() or q in m["maker"].lower()]
            top, extra = rows, []
            if not (q or p.get("all")):
                rows = [m for m in rows if m["n"] or m.get("key")]
                top, extra = rows[:TOP], [m for m in rows[TOP:] if m.get("key")]
            sections.append({"title": title, "kind": kind, "rows": top, "extra": extra, "n": len(rows),
                             "sum": v["types"][kind] if kind else None})
    sparks = {m["maker"]: spark_path(m["spark"]) for s in sections for m in s["rows"] + s["extra"]}
    if v and not v.get("empty"):
        sparks["*"] = spark_path(v["total"]["spark"])
        for k, t in (v["types"] or {}).items():
            sparks[k] = spark_path(t["spark"])
    return render(request, "vahan.html", v=v, seg=seg, ev=ev, period=period, sections=sections, sparks=sparks,
                  segments=vahan.SEGMENTS, ev_segments=vahan.EV_SEGMENTS, periods=vahan.PERIODS,
                  status=vahan.status, scooter_pct=round(vahan.SCOOTER_SHARE * 100))


@router.post("/refresh")
def vahan_refresh(request: Request, user: User = Depends(current_user)):
    if vahan.status["running"]:
        flash(request, "Vahan is being read already.", "warn")
    else:
        vahan.run_now()
        flash(request, "Reading this year's registrations from Vahan (about 2 minutes).")
    return redirect("/vahan")


@router.post("/company/{cid}")
async def vahan_company(cid: int, request: Request, user: User = Depends(current_user), db: Session = Depends(get_db)):
    """Which Vahan makers are this company (one per line). Cleared = none (not filled in again automatically)."""
    c = db.get(Company, cid)
    if not c:
        raise HTTPException(404)
    f = await read_form(request)
    names = [re.sub(r"\s+", " ", x).strip().upper()[:200] for x in (f.str("makers") or "").splitlines() if x.strip()]
    c.vahan_makers = "\n".join(dict.fromkeys(names))
    audit(db, user, "update", "company", c.id, f"{c.name}: Vahan makers " + (", ".join(names) or "none"))
    db.commit()
    flash(request, "Vahan makers saved." if names else "No Vahan makers for this company now.")
    return redirect(f"/coverage/{cid}#vahan")
