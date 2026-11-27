import logging
import re
import time

from fastapi import APIRouter, Depends, Request
from sqlalchemy import func, select
from sqlalchemy.orm import Session

from .. import config, otp, outlook
from ..auth import audit, current_user, login_mode
from ..db import get_db
from ..models import AccessRequest, User, now
from ..web import flash, read_form, redirect, render

router = APIRouter()
log = logging.getLogger("sbportal.login")
GUID = re.compile(r"^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$", re.I)


def _safe_next(nxt: str | None) -> str:
    nxt = nxt or "/"
    return nxt if nxt.startswith("/") and not nxt.startswith("//") else "/"


def _ip(request: Request) -> str | None:
    return request.client.host if request.client else None


# ---------------------------------------------------------------- sign in with a code

@router.get("/login")
def login_page(request: Request, next: str = "/", restart: int = 0):
    """Email or WhatsApp number, then the code sent to both of the person's saved contacts."""
    s = request.session
    if restart:
        for k in ("login_code", "login_shown", "login_note"):
            s.pop(k, None)
    if next and next != "/":
        s["login_next"] = _safe_next(next)
    step = "code" if s.get("login_code") else "start"
    return render(request, "login.html", mode=login_mode(), user=None, step=step, shown=s.get("login_shown"),
                  note=s.get("login_note"), who=s.get("login_who") or request.cookies.get("sb_who", ""),
                  unknown=s.pop("login_unknown", None))


def _sign_in(request: Request, db: Session, user: User, via: str, how: str):
    nxt = _safe_next(request.session.get("login_next"))
    who = request.session.get("login_who")
    request.session.clear()
    request.session.update(uid=user.id, via=via, at=int(time.time()))
    user.last_login_at = now()
    audit(db, user, "login", "user", user.id, f"{how} from {_ip(request) or '?'}")
    db.commit()
    r = redirect(nxt)
    if who:  # the sign-in box is filled in next time
        r.set_cookie("sb_who", who[:200], max_age=365 * 86400, httponly=True, samesite="lax", secure=config.HTTPS)
    return r


@router.post("/login/code")
async def login_code(request: Request, db: Session = Depends(get_db)):
    f = await read_form(request)
    s = request.session
    if login_mode() != "otp":
        return redirect("/login")
    raw = f.str("who") or s.get("login_who") or ""
    s["login_who"] = raw[:200]
    try:
        sent = otp.start_login(db, raw, _ip(request))
    except otp.Refusal as e:
        db.rollback()
        norm = otp.normalise(raw)
        audit(db, None, "login refused", "user", None,
              f"{otp.masked(*norm) if norm else (raw[:40] or '?')}: {e} ({_ip(request) or '?'})")
        db.commit()
        if f.str("who"):  # a new email / number typed: back to the first step, not an older code
            for k in ("login_code", "login_shown", "login_note"):
                s.pop(k, None)
        if isinstance(e, otp.Unknown):
            s["login_unknown"] = raw[:200]
        flash(request, str(e), "warn" if isinstance(e, otp.Unknown) else "error")
        return redirect("/login")
    db.commit()
    s.update(login_code=sent["id"], login_shown=sent["shown"], login_note=sent["note"])
    return redirect("/login")


@router.post("/login/verify")
async def login_verify(request: Request, db: Session = Depends(get_db)):
    f = await read_form(request)
    s = request.session
    if login_mode() != "otp":
        return redirect("/login")
    try:
        user = otp.verify_login(db, s.get("login_code"), f.str("code"))
    except otp.Refusal as e:
        db.commit()  # the wrong try counts
        flash(request, str(e), "error")
        return redirect("/login")
    return _sign_in(request, db, user, "otp", f"code to {s.get('login_shown') or '?'}")


@router.get("/login/link/{cid}/{token}")
def login_link(cid: int, token: str, request: Request, db: Session = Depends(get_db)):
    """A one-time link from tools/login_link.py (run on the computer with the portal)."""
    try:
        row = otp.verify_link(db, cid, token)
    except otp.Refusal as e:
        flash(request, str(e), "error")
        return redirect("/login")
    user = otp.find_user(db, "link", row.address)
    if not user or not user.can_login:
        db.commit()
        flash(request, "That account can't sign in.", "error")
        return redirect("/login")
    return _sign_in(request, db, user, "link", "one-time link from the portal's computer")


# ---------------------------------------------------------------- asking for access

def _request(request: Request, db: Session) -> AccessRequest | None:
    rid = request.session.get("access_req")
    return db.get(AccessRequest, rid) if rid else None


@router.get("/request-access")
def request_page(request: Request, who: str = "", restart: int = 0, db: Session = Depends(get_db)):
    """Name, email, WhatsApp number; then a code to each; then the request goes to the admins."""
    if restart:
        request.session.pop("access_req", None)
    req = _request(request, db)
    step = "start" if req is None else "verify" if req.status == "verifying" else "sent"
    norm = otp.normalise(who)
    return render(request, "request_access.html", user=None, mode=login_mode(), step=step, req=req,
                  email=norm[1] if norm and norm[0] == "email" else "",
                  phone=norm[1] if norm and norm[0] == "whatsapp" else "")


def _tell_admins(db: Session, req: AccessRequest):
    """A request with both contacts proved: to every admin's email and their chat with NiaTech."""
    from .. import mail, notify
    from ..wa_updates import dm
    text = (f"🔐 Access request: {req.name}\nEmail: {req.email} (verified)\nWhatsApp: +{req.phone} (verified)"
            + (f"\nSays: {req.note}" if req.note else "") + f"\nApprove or turn down: {config.BASE_URL}/admin#signins")
    for a in db.scalars(select(User).where(User.is_admin.is_(True), User.can_login.is_(True))):
        if a.email and mail.enabled():
            try:
                mail.send(a.email, f"Scuttlebutt Portal: {req.name} asks for access", text)
            except Exception as e:
                log.warning("access request email to %s not sent: %s", a.full_name, e)
        if a.whatsapp:
            notify.queue(f"access:{req.id}:{a.id}", text.replace("🔐 Access request:", "🔐 *Access request:*"),
                         "access", to_jid=dm(a), db=db)


@router.post("/request-access")
async def request_start(request: Request, db: Session = Depends(get_db)):
    f = await read_form(request)
    try:
        req = otp.start_request(db, f.str("name"), f.str("email"), f.str("whatsapp"), f.str("note"), _ip(request))
    except otp.Refusal as e:
        db.rollback()
        flash(request, str(e), "error")
        return redirect("/request-access", who=f.str("email") or f.str("whatsapp"))
    audit(db, None, "access request", "user", None,
          f"{req.name}: codes sent to {otp.masked('email', req.email)} and {otp.masked('whatsapp', req.phone)} "
          f"({_ip(request) or '?'})")
    db.commit()
    request.session["access_req"] = req.id
    return redirect("/request-access")


@router.post("/request-access/verify")
async def request_verify(request: Request, db: Session = Depends(get_db)):
    f = await read_form(request)
    req = _request(request, db)
    if req is None or req.status != "verifying":
        return redirect("/request-access")
    try:
        done = otp.verify_request(db, req, f.str("email_code"), f.str("whatsapp_code"))
    except otp.Refusal as e:
        db.commit()  # wrong tries count; a code proved before the mistake stays proved
        flash(request, str(e), "error")
        return redirect("/request-access")
    if done:
        audit(db, None, "access request", "user", None, f"{req.name} (+{req.phone}, {req.email}): both verified, "
                                                         "sent to the admins")
        _tell_admins(db, req)
    elif req.email_verified_at or req.phone_verified_at:
        flash(request, f"{'Email' if req.email_verified_at else 'WhatsApp'} verified. Now the other code.")
    db.commit()
    return redirect("/request-access")


@router.post("/request-access/resend")
def request_resend(request: Request, db: Session = Depends(get_db)):
    req = _request(request, db)
    if req is None or req.status != "verifying":
        return redirect("/request-access")
    try:
        shown = otp.send_request_codes(db, req, _ip(request))
        flash(request, f"New code{'s' if len(shown) > 1 else ''} sent to {' and '.join(shown)}.")
    except otp.Refusal as e:
        db.rollback()
        flash(request, str(e), "error")
    db.commit()
    return redirect("/request-access")


# ---------------------------------------------------------------- Microsoft sign-in (SB_LOGIN=microsoft)

@router.get("/login/microsoft")
def login_microsoft(request: Request, next: str = "/"):
    if login_mode() != "microsoft":
        return redirect("/login")
    flow = outlook.start_flow()
    request.session.clear()
    request.session.update(ms_login_flow=flow, login_next=_safe_next(next))
    return redirect(flow["auth_uri"])


def _finish_microsoft_login(request: Request, db: Session, flow: dict):
    nxt = request.session.pop("login_next", "/")
    try:
        claims, cache = outlook.finish_login(flow, dict(request.query_params))
    except Exception as e:  # cancelled, expired, state mismatch, consent missing
        log.warning("Microsoft sign-in failed: %s", e)
        flash(request, f"Microsoft sign-in didn't complete: {str(e)[:200]}", "error")
        return redirect("/login", next=nxt)
    email = (claims.get("preferred_username") or claims.get("email") or claims.get("upn") or "").strip().lower()
    domain_ok = email.rsplit("@", 1)[-1] in config.ALLOWED_EMAIL_DOMAINS
    tenant_ok = not GUID.match(config.MS_TENANT_ID) or claims.get("tid") == config.MS_TENANT_ID
    user = db.scalar(select(User).where(func.lower(User.email) == email)) if email and domain_ok and tenant_ok else None
    if not user or not user.can_login:
        audit(db, None, "login refused", "user", user.id if user else None, f"Microsoft account {email or '?'}")
        db.commit()
        flash(request, f"{email or 'That account'} isn't on the user list. Ask an admin to add your work email.",
              "error")
        return redirect("/login")
    request.session.clear()
    request.session.update(uid=user.id, via="microsoft")
    user.ms_token_cache = cache  # the same sign-in connects Outlook and OneDrive
    user.ms_account = email
    user.last_login_at = now()
    audit(db, user, "login", "user", user.id, f"Microsoft {email}")
    db.commit()
    return redirect(nxt)


@router.get("/logout")
def logout(request: Request):
    request.session.clear()
    return redirect("/login")


# ---------------------------------------------------------------- your profile

@router.get("/account")
def account(request: Request, user: User = Depends(current_user)):
    from .. import cloud
    s = request.session
    return render(request, "account.html", outlook_enabled=outlook.enabled(), outlook_connected=outlook.connected(user),
                  google_enabled=cloud.google_enabled(), change=s.get("chg_shown") and {
                      "shown": s.get("chg_shown"), "channel": s.get("chg_channel")},
                  can_email=otp.can_send("email"), can_whatsapp=otp.can_send("whatsapp"))


@router.post("/account/profile")
async def update_profile(request: Request, user: User = Depends(current_user), db: Session = Depends(get_db)):
    """Your name. Your email and WhatsApp number are how you sign in: they change only with a code (below)."""
    f = await read_form(request)
    user.full_name = (f.str("full_name") or user.full_name)[:100]
    db.commit()
    flash(request, "Profile saved.")
    return redirect("/account")


@router.post("/account/contact")
async def change_contact(request: Request, user: User = Depends(current_user), db: Session = Depends(get_db)):
    """A new WhatsApp number (or email): a code goes to it, and it's saved once the code is typed."""
    f = await read_form(request)
    channel = "email" if f.str("channel") == "email" else "whatsapp"
    try:
        sent = otp.start_change(db, user, channel, f.str("value") or "", _ip(request))
    except otp.Refusal as e:
        db.rollback()
        flash(request, str(e), "error")
        return redirect("/account#contact")
    db.commit()
    request.session.update(chg_code=sent["id"], chg_shown=sent["shown"], chg_channel=channel)
    return redirect("/account#contact")


@router.post("/account/contact/verify")
async def change_contact_verify(request: Request, user: User = Depends(current_user), db: Session = Depends(get_db)):
    f = await read_form(request)
    s = request.session
    if f.str("action") == "cancel":
        for k in ("chg_code", "chg_shown", "chg_channel"):
            s.pop(k, None)
        return redirect("/account#contact")
    try:
        channel, value = otp.verify_change(db, user, s.get("chg_code"), f.str("code"))
    except otp.Refusal as e:
        db.commit()
        flash(request, str(e), "error")
        return redirect("/account#contact")
    audit(db, user, "update", "user", user.id, f"{'email' if channel == 'email' else 'WhatsApp number'} changed to "
                                               f"{otp.masked(channel, value)} (verified with a code)")
    db.commit()
    for k in ("chg_code", "chg_shown", "chg_channel"):
        s.pop(k, None)
    flash(request, f"Your {'email' if channel == 'email' else 'WhatsApp number'} is updated. Sign-in codes go there now.")
    return redirect("/account#contact")


# ---------------------------------------------------------------- Outlook connection

@router.get("/outlook/connect")
def outlook_connect(request: Request, user: User = Depends(current_user)):
    if not outlook.enabled():
        flash(request, "Outlook isn't configured yet - add the Azure app details to .env (see README).", "warn")
        return redirect("/account")
    flow = outlook.start_flow()
    request.session["ms_flow"] = flow
    return redirect(flow["auth_uri"])


@router.get("/outlook/callback")
def outlook_callback(request: Request, db: Session = Depends(get_db)):
    """One redirect URL for both Microsoft sign-in and 'Connect Microsoft 365' from the Settings page."""
    login_flow = request.session.pop("ms_login_flow", None)
    if login_flow:
        return _finish_microsoft_login(request, db, login_flow)
    user = current_user(request, db)
    flow = request.session.pop("ms_flow", None)
    if not flow:
        flash(request, "Outlook sign-in expired, please try again.", "error")
        return redirect("/account")
    try:
        err = outlook.finish_flow(user, flow, dict(request.query_params))
    except Exception as e:  # msal raises ValueError on state mismatch
        err = str(e)
    if err:
        flash(request, f"Outlook connection failed: {err}", "error")
    else:
        db.commit()
        flash(request, f"Outlook connected ({user.ms_account}).")
    return redirect("/account")


@router.post("/outlook/disconnect")
def outlook_disconnect(request: Request, user: User = Depends(current_user), db: Session = Depends(get_db)):
    user.ms_token_cache = None
    user.ms_account = None
    db.commit()
    flash(request, "Outlook disconnected.")
    return redirect("/account")
