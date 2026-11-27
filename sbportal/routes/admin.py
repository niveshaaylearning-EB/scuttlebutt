import io
import logging
import re
import tempfile
import zipfile
from datetime import datetime
from pathlib import Path

from fastapi import APIRouter, Depends, Request
from fastapi.responses import FileResponse
from sqlalchemy import func, select
from sqlalchemy.orm import Session, selectinload

from .. import config, geo, outlook
from ..auth import admin_user, audit, current_user
from ..db import get_db
from ..events_fetch import get_setting
from ..models import AccessRequest, AuditLog, Company, Contact, Event, Location, Meeting, Project, User, now
from ..seed import WORKBOOKS, import_workbooks
from ..web import flash, read_form, redirect, render

router = APIRouter(prefix="/admin")
log = logging.getLogger("sbportal.admin")


@router.get("")
def admin_home(request: Request, user: User = Depends(admin_user), db: Session = Depends(get_db)):
    users = db.scalars(select(User).order_by(User.can_login.desc(), User.full_name)).all()
    logs = db.scalars(select(AuditLog).options(selectinload(AuditLog.user)).order_by(AuditLog.at.desc()).limit(200)).all()
    counts = {M.__name__: db.scalar(select(func.count()).select_from(M))
              for M in (Contact, Meeting, Company, Location, Project, Event)}
    imports = {fn: get_setting(db, f"imported_{k}") for k, fn in WORKBOOKS.items()}
    from .. import notify, wa_updates
    from ..models import WaMessage
    upd = {k: wa_updates.setting(db, k) for k in config.UPDATES_DEFAULTS}
    outbox = db.scalars(select(WaMessage).where(WaMessage.status != "skipped").order_by(WaMessage.id.desc()).limit(15)).all()
    from .. import doc_copies
    from ..models import Document
    docs = {"saved": db.scalar(select(func.count()).where(Document.copy_at.is_not(None))),
            "size": db.scalar(select(func.sum(Document.size)).where(Document.copy_at.is_not(None))) or 0,
            "missing": db.scalars(select(Document).options(selectinload(Document.project)).where(
                Document.url.is_not(None), Document.url != "", Document.copy_at.is_(None),
                Document.copy_tried_at.is_not(None)).order_by(Document.copy_note, Document.title)).all(),
            "progress": doc_copies.progress, "power_automate": bool(config.POWER_AUTOMATE_URL)}
    from .. import mail, markets, otp, polite
    alerts = {k: markets.alert_setting(db, k) for k in markets.ALERT_DEFAULTS}
    signins = {"pending": db.scalars(select(AccessRequest).where(AccessRequest.status == "pending")
                                     .order_by(AccessRequest.id)).all(),
               "recent": db.scalars(select(AuditLog).options(selectinload(AuditLog.user)).where(
                   AuditLog.action.in_(SIGNIN_ACTIONS)).order_by(AuditLog.at.desc()).limit(60)).all(),
               "mail": mail.how(), "whatsapp": otp.whatsapp_ready()}
    return render(request, "admin.html", users=users, logs=logs, counts=counts, imports=imports, docs=docs,
                  data_dir=str(config.DATA_DIR), db_url=config.DATABASE_URL.split("@")[-1],
                  geo_progress=geo.geo_progress, google=bool(config.GOOGLE_MAPS_API_KEY),
                  outlook_enabled=outlook.enabled(), wa_on=notify.enabled(), wa_paused=notify.paused(db), upd=upd,
                  wa_status=wa_updates.status, outbox=outbox, wa_group=config.WHATSAPP_UPDATES_GROUP,
                  alerts=alerts, markets=markets.status, ai=_ai_info(db), signins=signins, sites=polite.report())


SIGNIN_ACTIONS = ("login", "login refused", "access request", "access approved", "access denied")


@router.post("/access/{rid}")
async def decide_access(rid: int, request: Request, user: User = Depends(admin_user), db: Session = Depends(get_db)):
    """Approve or turn down an access request (email and WhatsApp number both proved). Approved = an account outside
    the team with that email and number; they're told by email (and by NiaTech on WhatsApp, where it's set up)."""
    from .. import mail, notify, otp
    req = db.get(AccessRequest, rid)
    f = await read_form(request)
    if not req or req.status != "pending":
        flash(request, "That request was already decided.", "warn")
        return redirect("/admin#signins")
    if f.str("action") == "approve":
        u = otp.find_user(db, "email", req.email) or otp.find_user(db, "whatsapp", req.phone)
        if u is None:
            u = otp.new_account(db, email=req.email, phone=req.phone, name=req.name)
        u.email, u.whatsapp, u.can_login = u.email or req.email, u.whatsapp or req.phone, True
        req.status, req.user_id = "approved", u.id
        audit(db, user, "access approved", "user", u.id, f"{u.full_name} ({req.email}, +{req.phone})")
        text = (f"Hello {u.full_name.split()[0]},\n\nYou can use the Scuttlebutt Portal now: {config.BASE_URL}\n"
                "Sign in with this email or your WhatsApp number; a one-time code goes to both.")
        told = []
        if mail.enabled():
            try:
                mail.send(req.email, "You can use the Scuttlebutt Portal now", text)
                told.append("by email")
            except Exception as e:
                log.warning("approval email to %s not sent: %s", req.email, e)
        if notify.enabled():
            notify.queue(f"access:{req.id}:approved", "✅ " + text.replace("\n\n", "\n"), "access",
                         to_jid=f"{req.phone}@s.whatsapp.net", db=db)
            told.append("on WhatsApp")
        flash(request, f"{u.full_name} can sign in now (outside the team)."
                       + (f" Told {' and '.join(told)}." if told else " Let them know: no email could be sent."))
    else:
        req.status = "denied"
        audit(db, user, "access denied", "user", None, f"{req.name} ({req.email}, +{req.phone})")
        flash(request, f"Turned down {req.name}'s request.")
    req.decided_at, req.decided_by_id = now(), user.id
    db.commit()
    return redirect("/admin#signins")


@router.post("/sites/resume")
async def resume_site(request: Request, user: User = Depends(admin_user), db: Session = Depends(get_db)):
    """Lift a pause on an outside website by hand (it pauses itself after a 'slow down' answer)."""
    from .. import polite
    f = await read_form(request)
    if f.str("site"):
        polite.resume(f.str("site"))
        audit(db, user, "update", "settings", None, f"outside site {f.str('site')} resumed by hand")
        db.commit()
        flash(request, f"{f.str('site')} can be read again.")
    return redirect("/admin#sites")


def _ai_info(db) -> dict:
    """Admin > AI brain: on/off, the month's spend against the budget, which model each job goes to now."""
    from .. import llm
    from ..models import LlmCall
    month = now().replace(day=1, hour=0, minute=0, second=0)
    by_model = db.execute(select(LlmCall.model, LlmCall.level, func.count(), func.sum(LlmCall.cost))
                          .where(LlmCall.at >= month).group_by(LlmCall.model, LlmCall.level)
                          .order_by(func.sum(LlmCall.cost).desc())).all()
    return {"key": bool(config.OPENROUTER_API_KEY), "env_on": config.AI_ENABLED, "on": llm.enabled(db),
            "spent": llm.month_spend(db), "budget": llm.budget(db), "plan": llm.plan(db) if config.OPENROUTER_API_KEY else [],
            "by_model": by_model, "levels": llm.LEVELS, "defaults": llm.MODELS,
            "own": {lv: get_setting(db, f"llm_model_{lv}") or "" for lv in llm.LEVELS},
            "calls": db.scalars(select(LlmCall).order_by(LlmCall.id.desc()).limit(20)).all(),
            "credit": llm.key_info(), "status": llm.status, "catalog_at": llm._catalog["at"]}


@router.post("/ai")
async def ai_settings(request: Request, user: User = Depends(admin_user), db: Session = Depends(get_db)):
    """The AI brain: on/off, monthly budget (dollars), a model to put first at each level."""
    from .. import agent, llm, notify
    from ..events_fetch import set_setting
    f = await read_form(request)
    action = f.str("action")
    if action == "toggle":
        set_setting(db, "llm_off", "0" if get_setting(db, "llm_off") == "1" else "1")
        msg = "AI brain " + ("switched off: NiaTech uses its plain rules." if get_setting(db, "llm_off") == "1"
                             else "switched on.")
    elif action == "announce":
        notify.queue("ai:welcome:v1", agent.welcome_text(), "welcome", db=db)
        msg = "NiaTech will tell the group what it can do now (once)."
    else:
        try:
            set_setting(db, "llm_budget_usd", f"{max(1.0, min(500.0, float(f.str('budget') or ''))):g}")
        except ValueError:
            pass
        for lv in llm.LEVELS:
            v = (f.str(f"model_{lv}") or "").strip()
            set_setting(db, f"llm_model_{lv}", v if re.fullmatch(r"[\w.\-]+/[\w.:\-]+", v) else "")
        llm.catalog(db, refresh=True)
        msg = "AI brain settings saved."
    audit(db, user, "update", "settings", None, f"AI brain: {action or 'settings'}")
    db.commit()
    flash(request, msg)
    return redirect("/admin#ai")


def _contact(db, raw: str | None, channel: str, not_id: int | None = None) -> tuple[str | None, str | None]:
    """(value, error): an email / WhatsApp number typed in Admin, tidied and checked nobody else has it."""
    from .. import otp
    if not (raw or "").strip():
        return None, None
    norm = otp.normalise(raw)
    if not norm or norm[0] != channel:
        return None, ("That email doesn't look right." if channel == "email" else
                      "Enter the WhatsApp number with country code, or a 10-digit Indian mobile.")
    other = otp.find_user(db, channel, norm[1])
    if other is not None and other.id != not_id:
        return None, f"{norm[1]} is already set for {other.full_name}."
    return norm[1], None


@router.post("/users")
async def add_user(request: Request, user: User = Depends(admin_user), db: Session = Depends(get_db)):
    """Add someone directly: they can sign in at once with a code to that email / WhatsApp number."""
    from .. import otp
    f = await read_form(request)
    email, err1 = _contact(db, f.str("email"), "email")
    phone, err2 = _contact(db, f.str("whatsapp"), "whatsapp")
    if not f.str("full_name") or err1 or err2 or not (email or phone):
        flash(request, err1 or err2 or "A name, and an email or WhatsApp number to send their codes to.", "error")
        return redirect("/admin")
    u = otp.new_account(db, email=email, phone=phone, name=f.str("full_name"), team=f.bool("team"),
                        admin=f.bool("is_admin"))
    audit(db, user, "create", "user", u.id, f"{u.full_name} added by an admin")
    db.commit()
    flash(request, f"Added {u.full_name}. They can sign in now with a code to "
                   f"{' and '.join(x for x in (email, '+' + phone if phone else None) if x)}.")
    return redirect("/admin")


@router.post("/users/{uid}")
async def update_user(uid: int, request: Request, user: User = Depends(admin_user), db: Session = Depends(get_db)):
    u = db.get(User, uid)
    f = await read_form(request)
    action = f.str("action")
    if not u:
        return redirect("/admin")
    if action in ("email", "whatsapp"):
        value, err = _contact(db, f.str(action), action, not_id=u.id)
        if err:
            flash(request, err, "error")
            return redirect("/admin")
        setattr(u, action, value)
        flash(request, f"{u.full_name}'s {'email' if action == 'email' else 'WhatsApp number'} saved.")
    elif action == "toggle_admin" and u.id != user.id:
        u.is_admin = not u.is_admin
    elif action == "toggle_login" and u.id != user.id:
        u.can_login = not u.can_login
    elif action == "toggle_team" and u.id != user.id:
        u.team = not u.team
        flash(request, f"{u.full_name} is {'now on the team: in analyst lists and tagged in the group' if u.team else 'off the team: can still sign in, but not in analyst lists'}.")
    audit(db, user, "update", "user", u.id, f"{action} {u.username}")
    db.commit()
    return redirect("/admin")


@router.post("/updates")
async def updates_settings(request: Request, user: User = Depends(admin_user), db: Session = Depends(get_db)):
    """Times and on/off for the Scuttlebutt Updates WhatsApp group."""
    from ..events_fetch import set_setting
    f = await read_form(request)
    if f.str("action") == "pause":
        set_setting(db, "wa_updates_paused", "0" if get_setting(db, "wa_updates_paused") == "1" else "1")
    else:
        for key in ("office_end", "followups_at", "news_at"):
            v = f.str(key)
            if v and re.fullmatch(r"\d{1,2}:\d{2}", v):
                set_setting(db, f"upd_{key}", v)
        if f.int("remind_before_min") is not None:
            set_setting(db, "upd_remind_before_min", str(max(10, min(240, f.int("remind_before_min")))))
        for key in ("workdays", "news_days"):
            days = [d for d in ("Mon", "Tue", "Wed", "Thu", "Fri", "Sat", "Sun") if d in f.list(key)]
            if days:
                set_setting(db, f"upd_{key}", ",".join(days))
    audit(db, user, "update", "settings", None, "WhatsApp updates")
    db.commit()
    flash(request, "WhatsApp updates saved.")
    return redirect("/admin#updates")


@router.post("/alerts")
async def alert_settings(request: Request, user: User = Depends(admin_user), db: Session = Depends(get_db)):
    """Price-alert thresholds and where alerts go."""
    from .. import markets
    from ..events_fetch import set_setting
    f = await read_form(request)
    limits = {"day_pct": (1, 50), "sigma": (1, 10), "week_pct": (2, 80), "volume_x": (1.5, 50), "min_value_lakh": (0, 10000)}
    for key, (lo, hi) in limits.items():
        try:
            v = float(f.str(key) or "")
        except ValueError:
            continue
        set_setting(db, f"alert_{key}", f"{max(lo, min(hi, v)):g}")
    if f.str("to") in ("me", "group", "off"):
        set_setting(db, "alert_to", f.str("to"))
    audit(db, user, "update", "settings", None, "price alerts: " + ", ".join(
        f"{k} {markets.alert_setting(db, k)}" for k in markets.ALERT_DEFAULTS))
    db.commit()
    flash(request, "Price alerts saved.")
    return redirect("/admin#alerts")


@router.post("/reimport")
def reimport(request: Request, user: User = Depends(admin_user)):
    msgs = import_workbooks(force=True)
    geo.wake_geocoder()
    flash(request, " | ".join(msgs) if msgs else "No workbooks found in the project folder.",
          "warn" if msgs else "error")
    return redirect("/admin")


@router.post("/geocode")
def geocode_all(request: Request, user: User = Depends(admin_user), db: Session = Depends(get_db)):
    from sqlalchemy import update
    db.execute(update(Location).where(Location.lat.is_(None), Location.geocode_status == "failed")
               .values(geocode_status=None))
    db.commit()
    geo.start_background_geocoder()
    geo.wake_geocoder()
    flash(request, "Retrying addresses that couldn't be placed on the map.")
    return redirect("/admin")


@router.get("/backup")
def backup(request: Request, user: User = Depends(admin_user), db: Session = Depends(get_db)):
    """Zip of a consistent database snapshot (documents included) + any older uploads still on disk."""
    from ..backup import snapshot
    tmpdir = Path(tempfile.mkdtemp())
    snap = tmpdir / "sbportal.db"
    snapshot(snap)
    zpath = tmpdir / f"sbportal-backup-{datetime.now():%Y%m%d-%H%M}.zip"
    with zipfile.ZipFile(zpath, "w", zipfile.ZIP_DEFLATED) as z:
        z.write(snap, "sbportal.db")
        for p in config.UPLOAD_DIR.rglob("*"):
            if p.is_file():
                z.write(p, f"uploads/{p.relative_to(config.UPLOAD_DIR).as_posix()}")
    audit(db, user, "export", "backup", None, zpath.name)
    db.commit()
    return FileResponse(zpath, filename=zpath.name, media_type="application/zip")
