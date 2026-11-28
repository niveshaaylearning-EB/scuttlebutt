"""Private files only the owner can open (Rohit, 28 Nov 2026: "put everything on the server, only I can access"):
the keys file, the team's private data file, the old sheets and exports, Claude's notes on the project.

* Kept in the database, encrypted (Fernet: AES-128 + HMAC) with SB_VAULT_KEY, which lives only in the environment
  (.env / the server's settings): someone with access to the database alone can't read them.
* Only the owner sees the page: the admin named by SB_ADMIN_EMAIL / SB_ADMIN_WHATSAPP. To anyone else it doesn't exist.
* Opening it needs a fresh code to the owner's email and WhatsApp; it stays open for 15 minutes.
"""
import hashlib
import time

from cryptography.fernet import Fernet, InvalidToken
from sqlalchemy import select

from . import config
from .models import User, VaultFile, now

OPEN_SECONDS = 15 * 60


def enabled() -> bool:
    return bool(config.VAULT_KEY)


def _fernet() -> Fernet:
    return Fernet(config.VAULT_KEY.encode())


def is_owner(user: User | None) -> bool:
    if not user or not user.is_admin or not user.can_login:
        return False
    return bool((config.ADMIN_EMAIL and (user.email or "").lower() == config.ADMIN_EMAIL)
                or (config.ADMIN_WHATSAPP and user.whatsapp == config.ADMIN_WHATSAPP))


def is_open(session) -> bool:
    return time.time() < (session.get("vault_until") or 0)


def put(db, name: str, data: bytes, note: str | None = None) -> tuple[VaultFile, bool]:
    """Save (or replace) a file by name. Returns (row, changed)."""
    digest = hashlib.sha256(data).hexdigest()
    row = db.scalar(select(VaultFile).where(VaultFile.name == name))
    if row is not None and row.sha256 == digest:
        if note:
            row.note = note[:300]
        return row, False
    if row is None:
        row = VaultFile(name=name[:200])
        db.add(row)
    row.data, row.size, row.sha256, row.updated_at = _fernet().encrypt(data), len(data), digest, now()
    if note:
        row.note = note[:300]
    db.flush()
    return row, True


def read(row: VaultFile) -> bytes:
    try:
        return _fernet().decrypt(row.data)
    except InvalidToken as e:
        raise RuntimeError("This file was saved with a different SB_VAULT_KEY") from e
