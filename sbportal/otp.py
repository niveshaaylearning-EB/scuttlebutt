"""Sign-in with one-time codes, access requests and verified contact details.

* Sign in: type your email or WhatsApp number. If you're on the user list, one 6-digit code goes to BOTH the email
  and the WhatsApp number saved on your profile (email through Zoho, WhatsApp through DoubleTick), and that browser
  stays signed in for 30 days (SB_LOGIN_DAYS). Your details are kept on your profile: nothing to re-enter each time.
* Not on the list: request access with your name, email and WhatsApp number. Each is proved with its own code; once
  both are, the request goes to the admins (email, NiaTech on WhatsApp, Admin > Sign-ins) and you can sign in as
  soon as one of them approves it. Admins can also add people directly.
* Changing your WhatsApp number (or email) on your profile needs a code sent to the new one.
* A code lasts 10 minutes and dies after 5 wrong tries; at most 5 codes an hour per email / number, 20 per internet
  connection and OTP_DAILY_MAX a day in all (codes cost money and could be abused). Only a hash of each code is
  kept. Sign-ins, refusals and requests go in the activity log.
"""
import hashlib
import hmac
import logging
import re
import secrets
from datetime import timedelta

import httpx
from sqlalchemy import func, or_, select

from . import config, mail
from .models import AccessRequest, LoginCode, User, now

log = logging.getLogger("sbportal.otp")

CODE_MINUTES, MAX_TRIES = 10, 5
PER_ADDRESS_HOUR, PER_IP_HOUR, RESEND_SECONDS = 5, 20, 30
OTP_DAILY_MAX = int(__import__("os").environ.get("SB_OTP_DAILY_MAX", "300"))


class Refusal(Exception):
    """Said to the person on the page."""


class Unknown(Refusal):
    """Not on the user list: offer to request access."""


# ---------------------------------------------------------------- addresses

def normalise(raw: str | None) -> tuple[str, str] | None:
    """('email', 'name@niveshaay.com') or ('whatsapp', '919876543210'); None if it's neither."""
    raw = (raw or "").strip().lower()
    if "@" in raw:
        return ("email", raw) if re.fullmatch(r"[^@\s]+@[^@\s]+\.[a-z]{2,}", raw) else None
    digits = re.sub(r"\D", "", raw)
    if len(digits) == 11 and digits.startswith("0"):
        digits = digits[1:]
    if len(digits) == 10:
        digits = "91" + digits  # an Indian mobile without the country code
    return ("whatsapp", digits) if 11 <= len(digits) <= 15 else None


def masked(channel: str, address: str) -> str:
    """'ro•••@niveshaay.com' / 'WhatsApp ending 3128'."""
    if channel == "email":
        name, _, domain = address.partition("@")
        return f"{name[:2]}•••@{domain}"
    return f"WhatsApp ending {address[-4:]}" if channel == "whatsapp" else address


def find_user(db, channel: str, address: str) -> User | None:
    if channel == "email":
        return db.scalar(select(User).where(func.lower(User.email) == address))
    if channel == "whatsapp":
        return db.scalar(select(User).where(User.whatsapp == address))
    return db.scalar(select(User).where(User.username == address))


# ---------------------------------------------------------------- sending

def whatsapp_ready() -> bool:
    from . import whatsapp
    return bool(config.DOUBLETICK_API_KEY) or whatsapp.configured()


def available() -> bool:
    """Codes can go somewhere: WhatsApp (DoubleTick, or NiaTech's gateway) or email."""
    return whatsapp_ready() or mail.enabled()


def _doubletick(number: str, code: str):
    msg = {"to": f"+{number}", "content": {"templateName": config.DOUBLETICK_TEMPLATE,
                                           "language": config.DOUBLETICK_LANGUAGE,
                                           "templateData": {"body": {"placeholders": [code]}}}}
    if config.DOUBLETICK_FROM:
        msg["from"] = f"+{config.DOUBLETICK_FROM}"
    r = httpx.post(config.DOUBLETICK_URL, json={"messages": [msg]}, timeout=30,
                   headers={"Authorization": config.DOUBLETICK_API_KEY, "accept": "application/json",
                            "content-type": "application/json"})
    if r.status_code >= 300:
        raise RuntimeError(f"DoubleTick {r.status_code}: {r.text[:300]}")
    data = r.json() if r.content else {}
    bad = [m for m in (data.get("messages") or []) if str(m.get("status", "")).upper() in ("FAILED", "ERROR", "REJECTED")]
    if bad:
        raise RuntimeError(f"DoubleTick: {str(bad[0])[:300]}")


def _niatech(number: str, code: str):
    """Fallback when DoubleTick isn't set (e.g. a laptop copy): NiaTech's own WhatsApp gateway."""
    from . import notify
    with notify._client() as c:
        r = c.post(f"/message/sendText/{config.EVOLUTION_INSTANCE}", json={
            "number": f"{number}@s.whatsapp.net",
            "text": f"*{code}* is your Scuttlebutt Portal code. It works for {CODE_MINUTES} minutes.\n"
                    "Didn't ask for it? Ignore this message: nobody gets in without the code."})
        if r.status_code >= 400:
            raise RuntimeError(f"WhatsApp {r.status_code}: {r.text[:200]}")


def _deliver(channel: str, to: str, code: str):
    if channel == "email":
        mail.send(to, f"{code} is your Scuttlebutt Portal code",
                  f"Your code for the Scuttlebutt Portal is {code}. It works for {CODE_MINUTES} minutes.\n\n"
                  "Didn't ask for it? Ignore this email: nobody gets in without the code.")
    elif config.DOUBLETICK_API_KEY:
        _doubletick(to, code)
    else:
        _niatech(to, code)


def can_send(channel: str) -> bool:
    return mail.enabled() if channel == "email" else whatsapp_ready()


# ---------------------------------------------------------------- codes

def _hash(cid: int, code: str) -> str:
    return hmac.new(config.SECRET_KEY.encode(), f"{cid}:{code}".encode(), hashlib.sha256).hexdigest()


def _check_limits(db, addresses: list[str], ip: str | None):
    hour_ago = now() - timedelta(hours=1)
    for a in addresses:
        recent = db.scalars(select(LoginCode).where(LoginCode.address == a, LoginCode.created_at >= hour_ago)
                            .order_by(LoginCode.id.desc())).all()
        if recent and (now() - recent[0].created_at).total_seconds() < RESEND_SECONDS:
            raise Refusal("A code was just sent. Give it half a minute before asking for another.")
        if len(recent) >= PER_ADDRESS_HOUR:
            raise Refusal("Too many codes asked for this one. Try again in an hour.")
    if ip and db.scalar(select(func.count()).select_from(LoginCode).where(
            LoginCode.ip == ip, LoginCode.created_at >= hour_ago)) >= PER_IP_HOUR:
        raise Refusal("Too many attempts from this connection. Try again in an hour.")
    if db.scalar(select(func.count()).select_from(LoginCode).where(
            LoginCode.created_at >= now() - timedelta(days=1))) >= OTP_DAILY_MAX:
        log.warning("daily ceiling of %s codes reached", OTP_DAILY_MAX)
        raise Refusal("The portal has sent too many codes today. Try again tomorrow, or ask Rohit.")


def _new_code(db, purpose: str, address: str, ref: int | None, ip: str | None) -> tuple[LoginCode, str]:
    code = f"{secrets.randbelow(10 ** 6):06d}"
    row = LoginCode(channel=purpose.rsplit("_", 1)[-1], purpose=purpose, address=address, ref=ref, code_hash="", ip=ip)
    db.add(row)
    db.flush()
    row.code_hash = _hash(row.id, code)
    return row, code


def _check(db, cid: int | None, code: str | None, purpose: str) -> LoginCode:
    """The code typed matches. Raises Refusal (the caller commits either way, so wrong tries count)."""
    row = db.get(LoginCode, cid) if cid else None
    if not row or row.purpose != purpose or row.used_at or row.tries >= MAX_TRIES \
            or now() - row.created_at > timedelta(minutes=CODE_MINUTES):
        raise Refusal("That code has expired. Ask for a new one.")
    row.tries += 1
    if not hmac.compare_digest(_hash(row.id, re.sub(r"\D", "", code or "")), row.code_hash):
        left = MAX_TRIES - row.tries
        raise Refusal(f"That code isn't right. {left} {'try' if left == 1 else 'tries'} left." if left
                      else "Wrong code too many times. Ask for a new one.")
    row.used_at = now()
    return row


# ---------------------------------------------------------------- sign in

def start_login(db, raw: str, ip: str | None) -> dict:
    """One code to every contact saved on the person's profile. Returns {'id', 'shown', 'note'}; raises Unknown for
    someone not on the list, Refusal otherwise. The caller commits."""
    norm = normalise(raw)
    if not norm:
        raise Refusal("Type your email or your WhatsApp number (with country code, or a 10-digit Indian mobile).")
    user = find_user(db, *norm)
    if user is None:
        raise Unknown("We don't have that email or number yet. Ask for access below; Rohit approves new people.")
    if not user.can_login:
        raise Refusal("Access for this one was removed. Ask Rohit if you need it back.")
    return _code_to_user(db, user, "login", ip)


def _code_to_user(db, user: User, purpose: str, ip: str | None) -> dict:
    """One code to every contact saved on the user's profile (sign-in, or opening the owner's private files)."""
    targets = [(ch, addr) for ch, addr in (("email", user.email), ("whatsapp", user.whatsapp))
               if addr and can_send(ch)]
    if not targets:
        raise Refusal("There's nowhere to send your code yet. Ask Rohit to check your email and number in Admin.")
    _check_limits(db, [f"user:{user.id}"], ip)
    row, code = _new_code(db, purpose, f"user:{user.id}", user.id, ip)
    sent, failed = [], []
    for ch, addr in targets:
        try:
            _deliver(ch, addr, code)
            sent.append(masked(ch, addr))
        except Exception as e:
            log.warning("sign-in code to %s not sent: %s", masked(ch, addr), e)
            failed.append("email" if ch == "email" else "WhatsApp")
    if not sent:
        row.used_at = now()  # dead
        raise Refusal("The code couldn't be sent just now. Try again in a minute.")
    row.sent_to = " and ".join(sent)
    note = f"Your {' and '.join(failed)} couldn't be reached just now." if failed else ""
    return {"id": row.id, "shown": row.sent_to, "note": note}


def verify_login(db, cid: int | None, code: str | None) -> User:
    row = _check(db, cid, code, "login")
    user = db.get(User, row.ref)
    if not user or not user.can_login:
        raise Refusal("Access for this one was removed. Ask Rohit if you need it back.")
    return user


def start_vault(db, user: User, ip: str | None) -> dict:
    """A fresh code before the owner's private files open (being signed in isn't enough)."""
    return _code_to_user(db, user, "vault", ip)


def verify_vault(db, user: User, cid: int | None, code: str | None):
    row = _check(db, cid, code, "vault")
    if row.ref != user.id:
        raise Refusal("That code has expired. Ask for a new one.")


# ---------------------------------------------------------------- asking for access

def start_request(db, name: str, email_raw: str, phone_raw: str, note: str | None, ip: str | None) -> AccessRequest:
    """A new person: their email and WhatsApp number each get a code. The caller commits."""
    name = re.sub(r"\s+", " ", (name or "")).strip()[:100]
    email, phone = normalise(email_raw), normalise(phone_raw)
    if not name:
        raise Refusal("Your name, so Rohit knows who's asking.")
    if not email or email[0] != "email":
        raise Refusal("That email doesn't look right.")
    if not phone or phone[0] != "whatsapp":
        raise Refusal("That WhatsApp number doesn't look right: include the country code, or use a 10-digit Indian mobile.")
    email, phone = email[1], phone[1]
    for ch, addr in (("email", email), ("whatsapp", phone)):
        u = find_user(db, ch, addr)
        if u is not None:
            raise Refusal("You already have access: sign in with that email or number." if u.can_login
                          else "Access for this one was removed. Ask Rohit if you need it back.")
    same = or_(func.lower(AccessRequest.email) == email, AccessRequest.phone == phone)
    if db.scalar(select(AccessRequest.id).where(same, AccessRequest.status == "pending")):
        raise Refusal("A request with this email or number is already with Rohit. You'll hear once he decides.")
    if db.scalar(select(AccessRequest.id).where(same, AccessRequest.status == "denied",
                                                AccessRequest.decided_at >= now() - timedelta(days=30))):
        raise Refusal("Rohit didn't approve this email or number recently. Ask him directly if you need access.")
    if not (can_send("email") and can_send("whatsapp")):
        raise Refusal("Access requests aren't open yet: the portal can't send codes by both email and WhatsApp.")
    _check_limits(db, [email, phone], ip)
    req = AccessRequest(name=name, email=email, phone=phone, note=(note or "").strip()[:300] or None,
                        status="verifying")
    db.add(req)
    db.flush()
    send_request_codes(db, req, ip, checked=True)
    return req


def send_request_codes(db, req: AccessRequest, ip: str | None, checked: bool = False) -> list[str]:
    """(Re)send the codes still needed for a request: one to the email, one to WhatsApp."""
    todo = [(ch, addr) for ch, addr, done in (("email", req.email, req.email_verified_at),
                                              ("whatsapp", req.phone, req.phone_verified_at)) if not done]
    if not checked:
        _check_limits(db, [a for _, a in todo], ip)
    shown = []
    for ch, addr in todo:
        row, code = _new_code(db, f"verify_{ch}", addr, req.id, ip)
        try:
            _deliver(ch, addr, code)
        except Exception as e:
            log.warning("verification code to %s not sent: %s", masked(ch, addr), e)
            row.used_at = now()
            raise Refusal(f"The code to your {'email' if ch == 'email' else 'WhatsApp'} couldn't be sent. "
                          "Check it and try again.") from e
        row.sent_to = masked(ch, addr)
        shown.append(row.sent_to)
    return shown


def verify_request(db, req: AccessRequest, email_code: str | None, phone_code: str | None) -> bool:
    """Check whichever codes were typed. True once both the email and the number are proved (the request then goes
    to the admins: status pending). Raises Refusal on a wrong or expired code."""
    for ch, typed, field in (("email", email_code, "email_verified_at"), ("whatsapp", phone_code, "phone_verified_at")):
        if getattr(req, field) or not (typed or "").strip():
            continue
        latest = db.scalars(select(LoginCode).where(LoginCode.purpose == f"verify_{ch}", LoginCode.ref == req.id)
                            .order_by(LoginCode.id.desc())).first()
        try:
            _check(db, latest.id if latest else None, typed, f"verify_{ch}")
        except Refusal as e:
            raise Refusal(f"{'Email' if ch == 'email' else 'WhatsApp'} code: {e}") from e
        setattr(req, field, now())
    if req.email_verified_at and req.phone_verified_at and req.status == "verifying":
        req.status = "pending"
        return True
    return False


# ---------------------------------------------------------------- changing your own number / email

def start_change(db, user: User, channel: str, raw: str, ip: str | None) -> dict:
    norm = normalise(raw)
    if not norm or norm[0] != channel:
        raise Refusal("That email doesn't look right." if channel == "email" else
                      "That WhatsApp number doesn't look right: include the country code, or use a 10-digit Indian mobile.")
    addr = norm[1]
    if addr == (user.email if channel == "email" else user.whatsapp):
        raise Refusal("That's already the one on your profile.")
    other = find_user(db, channel, addr)
    if other is not None and other.id != user.id:
        raise Refusal("Someone else on the portal already uses that. Ask Rohit if it's yours.")
    if not can_send(channel):
        raise Refusal("The portal can't send codes there yet.")
    _check_limits(db, [addr], ip)
    row, code = _new_code(db, f"change_{channel}", addr, user.id, ip)
    try:
        _deliver(channel, addr, code)
    except Exception as e:
        log.warning("change code to %s not sent: %s", masked(channel, addr), e)
        row.used_at = now()
        raise Refusal("The code couldn't be sent there. Check it and try again.") from e
    row.sent_to = masked(channel, addr)
    return {"id": row.id, "shown": row.sent_to}


def verify_change(db, user: User, cid: int | None, code: str | None) -> tuple[str, str]:
    row = db.get(LoginCode, cid) if cid else None
    purpose = row.purpose if row and row.purpose in ("change_email", "change_whatsapp") else "change_whatsapp"
    row = _check(db, cid, code, purpose)
    if row.ref != user.id:
        raise Refusal("That code has expired. Ask for a new one.")
    channel = purpose.removeprefix("change_")
    other = find_user(db, channel, row.address)
    if other is not None and other.id != user.id:
        raise Refusal("Someone else on the portal already uses that. Ask Rohit if it's yours.")
    if channel == "email":
        user.email = row.address
    else:
        user.whatsapp = row.address
    return channel, row.address


# ---------------------------------------------------------------- accounts

def _unique_username(db, base: str) -> str:
    base = re.sub(r"[^a-z0-9]", "", base.lower())[:40] or "user"
    name, n = base, 1
    while db.scalar(select(User.id).where(func.lower(User.username) == name)):
        n += 1
        name = f"{base}{n}"
    return name


def display_name(db, words: list[str]) -> str:
    """First name only (the portal's way), with the surname's initial if someone already has that first name."""
    words = [w.capitalize() for w in words if w]
    first = words[0] if words else "Guest"
    taken = db.scalar(select(User.id).where(func.lower(User.full_name) == first.lower()))
    return f"{first} {words[1][0]}." if taken and len(words) > 1 else first


def new_account(db, *, email: str | None = None, phone: str | None = None, name: str | None = None,
                team: bool = False, admin: bool = False) -> User:
    """A new user (an admin adding someone, an approved request, the first admin from .env)."""
    words = re.split(r"[\s._\-]+", (name or (email or "").split("@")[0]).strip())
    u = User(username=_unique_username(db, (email or "").split("@")[0] or "".join(words) or phone or "user"),
             full_name=display_name(db, words), email=email or None, whatsapp=phone or None, is_admin=admin,
             can_login=True, team=team, must_change_password=False)
    db.add(u)
    db.flush()
    return u


def link_code(db, username: str) -> str:
    """tools/login_link.py: a one-time sign-in link for someone at the computer running the portal (if codes can't
    be sent). Returns the link's path."""
    token = secrets.token_urlsafe(24)
    row = LoginCode(channel="link", purpose="link", address=username, sent_to="terminal", code_hash="")
    db.add(row)
    db.flush()
    row.code_hash = _hash(row.id, token)
    return f"/login/link/{row.id}/{token}"


def verify_link(db, cid: int, token: str) -> LoginCode:
    row = db.get(LoginCode, cid)
    if not row or row.purpose != "link" or row.used_at or now() - row.created_at > timedelta(minutes=CODE_MINUTES) \
            or not hmac.compare_digest(_hash(row.id, token), row.code_hash):
        raise Refusal("That sign-in link has expired or was used already.")
    row.used_at = now()
    return row
