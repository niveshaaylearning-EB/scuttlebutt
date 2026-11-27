import hashlib
import hmac
import secrets
import time

from fastapi import Depends, Request
from sqlalchemy.orm import Session

from .db import get_db
from .models import AuditLog, User

_ITER = 240_000


def hash_password(password: str) -> str:
    salt = secrets.token_hex(16)
    dk = hashlib.pbkdf2_hmac("sha256", password.encode(), bytes.fromhex(salt), _ITER)
    return f"pbkdf2${_ITER}${salt}${dk.hex()}"


def verify_password(password: str, stored: str | None) -> bool:
    if not stored:
        return False
    try:
        _, iters, salt, digest = stored.split("$")
        dk = hashlib.pbkdf2_hmac("sha256", password.encode(), bytes.fromhex(salt), int(iters))
        return hmac.compare_digest(dk.hex(), digest)
    except (ValueError, TypeError):
        return False


class LoginRequired(Exception):
    pass


class PasswordChangeRequired(Exception):
    pass


class AdminRequired(Exception):
    pass


def login_mode() -> str:
    """'otp' (the default: email or WhatsApp number, then a one-time code; otp.py), 'microsoft' (SB_LOGIN=microsoft
    with the Azure app set up) or 'none' (locked: nothing to send codes with; tools/login_link.py still lets an
    admin at the computer in)."""
    from . import config, otp, outlook
    if config.LOGIN_MODE == "microsoft":
        return "microsoft" if outlook.enabled() else "none"
    return "otp" if otp.available() else "none"


def _session_ok(request: Request, user: User | None) -> bool:
    """A code sign-in (or a terminal link, which works whatever the mode) lasts LOGIN_DAYS; anything else (an old
    "Who are you?" tap) doesn't count."""
    from . import config
    if not user or not user.can_login:
        return False
    via, mode = request.session.get("via"), login_mode()
    if via in ("otp", "link"):
        return time.time() - (request.session.get("at") or 0) < config.LOGIN_DAYS * 86400 \
            and (via == "link" or mode == "otp")
    return mode == "microsoft" and via == "microsoft"


def current_user(request: Request, db: Session = Depends(get_db)) -> User:
    uid = request.session.get("uid")
    user = db.get(User, uid) if uid else None
    if not _session_ok(request, user):
        request.session.pop("uid", None)
        raise LoginRequired()
    request.state.user = user
    return user


def admin_user(user: User = Depends(current_user)) -> User:
    if not user.is_admin:
        raise AdminRequired()
    return user


def audit(db: Session, user: User | None, action: str, entity: str, entity_id: int | None, summary: str = ""):
    db.add(AuditLog(user_id=user.id if user else None, action=action, entity=entity,
                    entity_id=entity_id, summary=(summary or "")[:500]))
