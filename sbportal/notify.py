"""Messages from NiaTech to the "Scuttlebutt Updates" WhatsApp group (and replies to the person who wrote in).

Everything goes through the wa_outbox table: each message has a `ref`, so a reminder or digest is sent once even if
the portal restarts, and quick repeated changes (ticking analysts one by one) are merged into one message.
"""
import logging
import re
from datetime import datetime, timedelta

import httpx
from sqlalchemy import select

from . import config
from .db import session_scope
from .events_fetch import get_setting, set_setting
from .models import Project, User, WaMessage, now

log = logging.getLogger("sbportal.notify")


def enabled() -> bool:
    from . import whatsapp
    return whatsapp.configured() and config.WHATSAPP_UPDATES and bool(config.WHATSAPP_UPDATES_GROUP)


def paused(db) -> bool:
    return get_setting(db, "wa_updates_paused") == "1"


def _client() -> httpx.Client:
    return httpx.Client(base_url=config.EVOLUTION_API_URL, headers={"apikey": config.EVOLUTION_API_KEY}, timeout=60)


def group_jid(c: httpx.Client | None = None) -> str:
    """The updates group's id, looked up by name once and remembered."""
    target = config.WHATSAPP_UPDATES_GROUP
    if target.endswith("@g.us"):
        return target
    with session_scope() as db:
        cached = get_setting(db, "wa_updates_group_jid")
        if cached and get_setting(db, "wa_updates_group_name") == target:
            return cached
    own = c is None
    c = c or _client()
    try:
        r = c.get(f"/group/fetchAllGroups/{config.EVOLUTION_INSTANCE}", params={"getParticipants": "false"})
        r.raise_for_status()
        hits = [g for g in r.json() if (g.get("subject") or "").strip().lower() == target.lower()]
    finally:
        if own:
            c.close()
    if len(hits) != 1:
        raise RuntimeError(f"NiaTech is in {len(hits)} groups called '{target}' (needs exactly one).")
    with session_scope() as db:
        set_setting(db, "wa_updates_group_jid", hits[0]["id"])
        set_setting(db, "wa_updates_group_name", target)
    return hits[0]["id"]


def tag(u: User | None) -> str:
    """'@919876543210' (WhatsApp shows it as @Name) when we have their number, else their bold first name."""
    if u is None:
        return "someone"
    return f"@{u.whatsapp}" if u.whatsapp else f"*{u.full_name}*"


def queue(ref: str, text: str, kind: str, mentions: list[User | None] = (), to_jid: str | None = None,
          delay_seconds: int = 0, quoted_id: str | None = None, task_id: int | None = None, merge: bool = False,
          db=None):
    """Add a message to the outbox. A ref that was already sent is skipped; with merge=True a still-pending
    message with the same ref is replaced (its timer restarts)."""
    if not enabled():
        return

    def _do(db):
        if paused(db):
            return
        existing = db.scalars(select(WaMessage).where(WaMessage.ref == ref).order_by(WaMessage.id.desc())).first()
        nums = ",".join(u.whatsapp for u in mentions if u is not None and u.whatsapp) or None
        when = now() + timedelta(seconds=delay_seconds)
        if existing and existing.status == "pending" and merge:
            existing.text, existing.mentions, existing.send_after = text, nums, when
            return
        if existing and not merge:
            return  # already queued or sent once
        db.add(WaMessage(ref=ref, kind=kind, to_jid=to_jid, text=text, mentions=nums, quoted_id=quoted_id,
                         send_after=when, task_id=task_id))

    if db is not None:
        _do(db)
    else:
        with session_scope() as s:
            _do(s)


def _send(c: httpx.Client, m: WaMessage, group: str) -> str | None:
    body = {"number": m.to_jid or group, "text": m.text}
    if m.mentions:
        body["mentioned"] = m.mentions.split(",")
    if m.quoted_id:
        body["quoted"] = {"key": {"id": m.quoted_id}, "message": {"conversation": ""}}
    r = c.post(f"/message/sendText/{config.EVOLUTION_INSTANCE}", json=body)
    if r.status_code >= 400:
        raise RuntimeError(f"{r.status_code}: {r.text[:200]}")
    data = r.json() if r.content else {}
    return ((data.get("key") or {}).get("id")) if isinstance(data, dict) else None


def flush(limit: int = 20) -> int:
    """Send what's due. Returns how many went out."""
    if not enabled():
        return 0
    with session_scope() as db:
        if paused(db):
            return 0
        due = db.scalars(select(WaMessage).where(WaMessage.status == "pending", WaMessage.send_after <= now())
                         .order_by(WaMessage.send_after, WaMessage.id).limit(limit)).all()
        for m in due:
            db.expunge(m)
    if not due:
        return 0
    sent = 0
    with _client() as c:
        group = group_jid(c)
        for m in due:
            try:
                wa_id = _send(c, m, group)
                status, err = "sent", None
                sent += 1
            except Exception as e:
                wa_id, err = None, str(e)[:300]
                status = "failed" if m.tries >= 2 else "pending"
                log.warning("WhatsApp send failed (%s): %s", m.ref, err)
            with session_scope() as db:
                row = db.get(WaMessage, m.id)
                row.status, row.error, row.wa_id = status, err, wa_id
                row.tries = (row.tries or 0) + 1
                if status == "sent":
                    row.sent_at = now()
                elif status == "pending":
                    row.send_after = now() + timedelta(minutes=2 * row.tries)
    return sent


# ---------------------------------------------------------------- team updates

# Idea notes say the idea and who it's allotted to, not who made the change (Rohit, 28 Nov 2026). The person
# making the change isn't tagged (their name is written plainly).

def _and(parts) -> str:
    """'A', 'A and B', 'A, B and C'."""
    parts = list(parts)
    return ", ".join(parts[:-1]) + " and " + parts[-1] if len(parts) > 1 else (parts[0] if parts else "")


def _names(users) -> str:
    return _and(u.full_name for u in users) or "no one yet"


def _who(u: User, by: User | None) -> str:
    return u.full_name if by is not None and u.id == by.id else tag(u)


def new_idea(p: Project, by: User):
    sector = f"\n{clean(p.industry)}" if p.industry else ""
    who = f"\n👤 Allotted to {_and(_who(a, by) for a in p.analysts)}" if p.analysts else "\n👤 Not allotted yet"
    queue(f"idea:new:{p.id}:{(p.start_date or now()).isoformat()[:10]}",
          f"💡 *New idea: {clean(p.title)}*{sector}{who}", "idea",
          mentions=[a for a in p.analysts if a.id != by.id])


def new_recurring(p: Project, by: User):
    every = (p.frequency or "quarter").lower().replace("quarterly", "quarter").replace("half-yearly", "half-year")
    owner = f"\n👤 Owner: {_who(p.owner, by)}" if p.owner else ""
    queue(f"idea:recurring:{p.id}:{(p.recurring_since or now()).isoformat()[:10]}",
          f"↻ *{clean(p.title)}* is now tracked every {every}{owner}", "idea",
          mentions=[p.owner] if p.owner and p.owner.id != by.id else [])


def _net_change(db, ref: str, key: str, before: str, after: str) -> tuple[str, WaMessage | None] | None:
    """For a note that waits a little before going out (ticking names one by one, a stage picked by mistake):
    the state the group last heard, or None when the change has cancelled itself out (the waiting note is dropped)."""
    pending = db.scalars(select(WaMessage).where(WaMessage.ref == ref, WaMessage.status == "pending")).first()
    if pending is None:
        set_setting(db, key, before)  # what the group knows now
    heard = get_setting(db, key) if pending else before
    if heard == after:
        if pending:
            pending.status = "skipped"
        return None
    return heard, pending


def assignment(p: Project, by: User, before: list[User]):
    """Analysts added to or taken off an idea (Rohit, 27 Nov 2026: say who was added / removed). Waits 90 s, so
    ticking three names sends one note; ticking a name and unticking it sends nothing. The sender isn't tagged."""
    if not enabled():
        return
    ref = f"assign:{p.id}"
    ids = lambda users: ",".join(str(u.id) for u in sorted(users, key=lambda u: u.id))  # noqa: E731
    with session_scope() as db:
        change = _net_change(db, ref, f"wa_assign_heard:{p.id}", ids(before), ids(p.analysts))
        if change is None:
            return
        heard = {int(x) for x in change[0].split(",") if x}
        added = [a for a in p.analysts if a.id not in heard]
        removed = db.scalars(select(User).where(User.id.in_(heard - {a.id for a in p.analysts}))
                             .order_by(User.full_name)).all()
        off = f"{_and(_who(u, by) for u in removed)} taken off"
        lines = [f"👤 *{clean(p.title)}* allotted to {_and(_who(u, by) for u in added)}" if added
                 else f"👤 *{clean(p.title)}*: {off}"]
        if added and removed:
            lines.append(off)
        if {a.id for a in p.analysts} != {a.id for a in added}:  # the whole team, unless it's just the new names
            lines.append(f"Team now: {_names(p.analysts)}" if p.analysts else "No one on it now")
        text = "\n".join(lines)
        queue(ref, text, "assignment", mentions=[u for u in added + list(removed) if u.id != by.id],
              delay_seconds=90, merge=True, db=db)


def idea_closed(p: Project, by: User, was_closed: bool):
    """An idea closed, or opened again (Rohit, 27 Nov 2026). Waits a minute: a stage picked by mistake and put back
    straight away sends nothing."""
    if not enabled() or p.section != "ideas":
        return
    closed = p.status == "Closed"
    with session_scope() as db:
        if _net_change(db, f"idea:closed:{p.id}", f"wa_closed_heard:{p.id}", str(was_closed), str(closed)) is None:
            return
        if closed:
            span = ("" if not (p.start_date and p.end_date) else f"{p.end_date:%d %b}" if p.start_date == p.end_date
                    else f"{p.start_date:%d %b} – {p.end_date:%d %b}")
            team = f"{_names(p.analysts)} worked on it" if p.analysts else ""
            text = f"🏁 *{clean(p.title)}* closed" + \
                   (f"\n{' · '.join(x for x in (span, team) if x)}" if span or team else "")
        else:
            text = f"↩ *{clean(p.title)}* reopened · now at {p.status}"
        queue(f"idea:closed:{p.id}", text, "idea", delay_seconds=60, merge=True, db=db)


def owner_change(p: Project, by: User):
    if not p.owner:
        return
    queue(f"owner:{p.id}:{datetime.now():%Y%m%d}", f"👤 *{clean(p.title)}* (recurring) is now with {_who(p.owner, by)}",
          "assignment", mentions=[p.owner] if p.owner.id != by.id else [], delay_seconds=60, merge=True)


def fmt_due(d: datetime | None) -> str:
    if not d:
        return "no deadline"
    today = now().date()
    day = ("today" if d.date() == today else "tomorrow" if d.date() == today + timedelta(days=1)
           else d.strftime("%a %d %b"))
    return f"{day}, {d.strftime('%I:%M %p').lstrip('0').lower()}"


def clean(text: str) -> str:
    """WhatsApp formatting characters in a person's text shouldn't break ours."""
    return re.sub(r"[*_~`]", "", text or "").strip()
