"""The "Scuttlebutt Updates" WhatsApp group, run by NiaTech.

Every minute:
* reads new messages in the group, and messages team members send NiaTech directly. In the group only a message
  that tags NiaTech's number or replies to one of its messages is for it; anything else is the team talking and is
  left alone (Rohit, 28 Nov 2026). Rohit (admin) tagging NiaTech with "Diya make a deck for Acme by tomorrow
  evening" makes a follow-up task, NiaTech confirms it in the group, and "done" in reply to it closes it. The AI brain (agent.py) reads each
  message first: it also logs trips sent in plain words and answers questions from the portal's data. With the
  brain off or unsure, the plain rules (tasks_parse) read it;
* sends task reminders before office hours end on the due day;
* on working days, posts the morning news digest and the day's follow-ups.
Only messages newer than when this was first switched on are read.
"""
import logging
import re
import threading
import time
from datetime import datetime, time as dtime, timedelta

from sqlalchemy import and_, func, or_, select
from sqlalchemy.orm import selectinload

from . import agent, config, notify
from .db import session_scope
from .events_fetch import get_setting, set_setting
from .models import ON_TEAM, Meeting, Project, Task, Trip, User, WaMessage, clock_list, now
from .tasks_parse import parse_cancel, parse_done, parse_task, split_todo_list

log = logging.getLogger("sbportal.wa_updates")
status = {"running": False, "last_loop": None, "last_error": None}
DAYS = ["Mon", "Tue", "Wed", "Thu", "Fri", "Sat", "Sun"]


# ---------------------------------------------------------------- settings

def setting(db, key: str) -> str:
    return get_setting(db, f"upd_{key}") or config.UPDATES_DEFAULTS[key]


def hhmm(s: str, default: str = "18:30") -> dtime:
    try:
        h, m = map(int, (s or default).split(":"))
        return dtime(h, m)
    except ValueError:
        h, m = map(int, default.split(":"))
        return dtime(h, m)


def is_workday(db, d, key: str = "workdays") -> bool:
    return DAYS[d.weekday()] in setting(db, key).split(",")


# ---------------------------------------------------------------- reading WhatsApp

def _text(rec: dict) -> str:
    m = rec.get("message") or {}
    return (m.get("conversation") or (m.get("extendedTextMessage") or {}).get("text")
            or (m.get("imageMessage") or {}).get("caption") or "").strip()


def _context(rec: dict) -> dict:
    m = rec.get("message") or {}
    return (m.get("extendedTextMessage") or {}).get("contextInfo") or rec.get("contextInfo") or {}


def _digits(jid: str | None) -> str:
    return re.sub(r"\D", "", (jid or "").split("@")[0].split(":")[0])


_lid_cache: dict = {"at": 0.0, "map": {}}
_own: dict = {"number": None}  # NiaTech's own WhatsApp number: a message tagging it is addressed to it


def _own_number(c) -> str | None:
    if _own["number"] is None:
        try:
            r = c.get("/instance/fetchInstances", params={"instanceName": config.EVOLUTION_INSTANCE})
            r.raise_for_status()
            rows = r.json() if isinstance(r.json(), list) else [r.json()]
            jid = next((x.get("ownerJid") or (x.get("instance") or {}).get("owner") for x in rows
                        if (x.get("name") or (x.get("instance") or {}).get("instanceName")) == config.EVOLUTION_INSTANCE),
                       None)
            _own["number"] = _digits(jid) or ""
        except Exception as e:
            log.info("NiaTech's own number not read: %s", e)
            _own["number"] = ""
    return _own["number"] or None


def _participants(c, group: str) -> dict[str, str]:
    """lid / phone jid -> phone number for everyone in the group (WhatsApp often sends only the 'lid' id)."""
    if time.time() - _lid_cache["at"] < 1800 and _lid_cache["map"]:
        return _lid_cache["map"]
    r = c.get(f"/group/fetchAllGroups/{config.EVOLUTION_INSTANCE}", params={"getParticipants": "true"})
    r.raise_for_status()
    out = {}
    for g in r.json():
        if g.get("id") != group:
            continue
        for p in g.get("participants") or []:
            phone = _digits(p.get("phoneNumber") or p.get("id"))
            out[p.get("id") or ""] = phone
            if p.get("phoneNumber"):
                out[p["phoneNumber"]] = phone
    _lid_cache.update(at=time.time(), map=out)
    return out


def _messages_since(c, jid: str, since: int) -> list[dict]:
    out, page = [], 1
    while page <= 5:
        r = c.post(f"/chat/findMessages/{config.EVOLUTION_INSTANCE}",
                   json={"where": {"key": {"remoteJid": jid}}, "page": page, "offset": 50})
        r.raise_for_status()
        block = r.json().get("messages") or {}
        recs = block.get("records") or []
        old = False
        for rec in recs:
            if int(rec.get("messageTimestamp") or 0) <= since:
                old = True
                break
            out.append(rec)
        if old or not recs or page >= int(block.get("pages") or 1):
            break
        page += 1
    return sorted(out, key=lambda r: int(r.get("messageTimestamp") or 0))


def read_inbox() -> int:
    """Handle new messages in the group and in direct chats with team members. Returns how many were handled."""
    handled = 0
    with notify._client() as c:
        group = notify.group_jid(c)
        lid_map = _participants(c, group)
        _own_number(c)
        with session_scope() as db:
            team = db.scalars(select(User).where(ON_TEAM)).all()
            phone_to_user = {u.whatsapp: u.id for u in team if u.whatsapp}
            dm_jids = []
            for u in team:
                if u.whatsapp:
                    dm_jids.append(f"{u.whatsapp}@s.whatsapp.net")
                    dm_jids += [j for j, ph in lid_map.items() if ph == u.whatsapp and j.endswith("@lid")]
        for jid in [group] + list(dict.fromkeys(dm_jids)):
            key = f"wa_in_ts:{jid}"
            with session_scope() as db:
                since = get_setting(db, key)
                if since is None:  # first time: start from now, never act on old history
                    set_setting(db, key, str(int(time.time())))
                    continue
            recs = _messages_since(c, jid, int(since))
            for rec in recs:
                k = rec.get("key") or {}
                ts = int(rec.get("messageTimestamp") or 0)
                if not k.get("fromMe"):
                    who = k.get("participantAlt") or k.get("participant") or k.get("remoteJidAlt") or k.get("remoteJid")
                    phone = lid_map.get(who) or _digits(who)
                    uid = phone_to_user.get(phone)
                    if uid:
                        try:
                            handle_message(rec, uid, in_group=(jid == group), lid_map=lid_map,
                                           phone_to_user=phone_to_user)
                            handled += 1
                        except Exception:
                            log.exception("couldn't handle WhatsApp message %s", k.get("id"))
                with session_scope() as db:
                    set_setting(db, key, str(ts))
    return handled


# ---------------------------------------------------------------- turning messages into tasks

def _tracked_project(db, text: str) -> Project | None:
    low = f" {text.lower()} "
    rows = db.scalars(select(Project).where(Project.section == "ideas")).all()
    best = None
    for p in rows:
        t = p.title.lower().strip()
        if len(t) >= 4 and re.search(rf"(?<![a-z0-9]){re.escape(t)}(?![a-z0-9])", low):
            if best is None or len(t) > len(best.title):
                best = p
    return best


def _done_hint(in_group: bool) -> str:
    """How to tick something off: in a group NiaTech only hears messages that tag it or reply to it."""
    return "reply to my message (or tag me) with *done*" if in_group else "reply *done*"


def _replies_to_me(ctx: dict, own: str | None, lid_map: dict) -> bool:
    """A reply to one of NiaTech's own messages (its author on the quoted message, or a message it sent)."""
    author = ctx.get("participant") or ""
    if own and author and (lid_map.get(author) or _digits(author)) == own:
        return True
    if ctx.get("stanzaId"):
        with session_scope() as db:
            return bool(db.scalar(select(WaMessage.id).where(WaMessage.wa_id == ctx["stanzaId"])))
    return False


def handle_message(rec: dict, sender_id: int, in_group: bool, lid_map: dict, phone_to_user: dict):
    text = _text(rec)
    if not text:
        return
    ctx = _context(rec)
    msg_id = (rec.get("key") or {}).get("id")
    # In a group, only a message that tags NiaTech's number or replies to one of its messages is for NiaTech; anything
    # else is the team talking (Rohit, 28 Nov 2026). Direct messages to NiaTech are always for it.
    own = _own["number"]
    tags_me = [j for j in ctx.get("mentionedJid") or [] if own and (lid_map.get(j) or _digits(j)) == own]
    if in_group and not tags_me and not _replies_to_me(ctx, own, lid_map):
        return
    for j in tags_me:  # "@9198… Diya make the deck" -> "Diya make the deck"
        text = re.sub(rf"@{_digits(j)}\b[\s,:]*", "", text).strip()
    if not text:
        return
    with session_scope() as db:
        if (db.scalar(select(Task.id).where(Task.source_msg_id == msg_id))
                or db.scalar(select(Trip.id).where(Trip.source_msg_id == msg_id))
                or db.scalar(select(WaMessage.id).where(WaMessage.ref.in_((f"ask:{msg_id}", f"portal:{msg_id}"))))):
            return  # already turned into a task / a trip / a change in the portal / answered
        sender = db.get(User, sender_id)
        reply_to = None if in_group else f"{sender.whatsapp}@s.whatsapp.net"

        # cancel (admin): "cancel #12", or a "cancel" reply to NiaTech's message about the task
        n = parse_cancel(text)
        quoted = None
        if ctx.get("stanzaId"):
            m = db.scalar(select(WaMessage).where(WaMessage.wa_id == ctx["stanzaId"], WaMessage.task_id.is_not(None)))
            quoted = db.get(Task, m.task_id) if m else None
        if sender.is_admin and (n or (quoted and re.match(r"^\s*(cancel|drop|remove)\b", text, re.I))):
            t = db.get(Task, n) if n else quoted
            if t and t.status == "Open":
                t.status, t.done_at, t.done_by_id = "Cancelled", now(), sender.id
                notify.queue(f"task:{t.id}:cancel", f"🗑 Cancelled by {sender.full_name}: {notify.clean(t.title)}",
                             "task", to_jid=where(t, db), db=db)
            return

        # done: a "done" reply to NiaTech's message, "done acme", "done #12", or just "done" with one open task
        done, n = parse_done(text)
        if done:
            mine = db.scalars(select(Task).where(Task.status == "Open", Task.assignee_id == sender.id)).all()
            t = db.get(Task, n) if n else quoted
            if t is None:
                t = pick_by_words(mine, text) or (mine[0] if len(mine) == 1 else None)
            if t is None and len(mine) > 1:
                notify.queue(f"task:ask:{msg_id}", f"{notify.tag(sender)}, which one is done? {_done_hint(in_group).capitalize()} "
                             f"and a word from it, e.g. *done {first_word(mine[0].title)}*.\n"
                             + "\n".join(f"• {notify.clean(x.title)[:90]}" for x in mine[:6]),
                             "task", mentions=[sender], to_jid=reply_to, db=db)
                return
            if t and t.status == "Open" and (sender.is_admin or t.assignee_id == sender.id):
                _finish(db, t, sender)
            return

        team = {u.full_name.split()[0].lower(): u.id for u in db.scalars(select(User).where(ON_TEAM))}
        office_end = hhmm(setting(db, "office_end"))
        mentioned = []
        for j in ctx.get("mentionedJid") or []:
            uid = phone_to_user.get(lid_map.get(j) or _digits(j))
            if uid and uid not in mentioned:
                mentioned.append(uid)
        addressed = True  # a direct message, or a group message tagging / replying to NiaTech (others stopped above)

        # the AI brain reads it first; with the brain off, over its budget or unsure, the plain rules below do
        if agent.worth_reading(text, sender, in_group, addressed):
            plan = agent.understand(db, text, sender, in_group, office_end)
            if plan is not None:
                _act(db, plan, text, sender, msg_id, in_group, reply_to, addressed)
                return

        # "My todo is A, B, C (remind me every 2 hours…)" -> one personal task per item, confirmed in their own chat
        items = split_todo_list(text)
        if items:
            _todo_list(db, [parse_task(it, team, sender.id, [], now(), office_end, sender_name=sender.full_name,
                                       force_private=True) for it in items], items, text, sender, msg_id, in_group,
                       reply_to)
            return

        parsed = parse_task(text, team, sender.id, mentioned, now(), office_end, sender_name=sender.full_name)
        if not parsed:
            return
        # Rohit (admin) assigns to anyone; others can only set reminders for themselves
        if not sender.is_admin and parsed.assignee_ids != [sender.id]:
            return
        _create(db, parsed, text, text, sender, msg_id, in_group, reply_to)


def _from(t: Task) -> str | None:
    """Who gave someone the task, when it wasn't themselves."""
    return t.assigned_by.full_name if t.assigned_by and t.assigned_by_id != t.assignee_id else None


def _finish(db, t: Task, sender: User):
    t.status, t.done_at, t.done_by_id = "Done", now(), sender.id
    who = t.assignee.full_name if t.assignee else sender.full_name
    by = _from(t)
    text = (f"✅ Done, ticked off: {notify.clean(t.title)}" if t.private
            else f"✅ {who} finished{f' ({by}’s note)' if by else ''}: {notify.clean(t.title)}")
    notify.queue(f"task:{t.id}:done", text, "task", to_jid=where(t, db), task_id=t.id, db=db)


def _todo_list(db, parsed: list, items: list[str], raw: str, sender: User, msg_id, in_group: bool, reply_to):
    """The sender's own to-do list: one personal task per item, confirmed in their own chat."""
    tasks = [_save(db, p, it, raw, sender, msg_id, in_group) for p, it in zip(parsed, items)]
    _confirm(db, tasks, [], reply_to or dm(sender))


def _confirm(db, mine: list[Task], sent: list[list[Task]], to_jid: str | None, changes: list[str] = (),
             ref: str | None = None):
    """One message to the sender for everything a message became: changes made in the portal, their own to-dos,
    and the notes posted to the group for teammates."""
    if not mine and not sent and not changes:
        return
    end = hhmm(setting(db, "office_end"))
    first = (mine or sent[0])[0] if mine or sent else None
    if changes and not mine and not sent:
        text = "🗂 *Done in the portal:*\n" + "\n".join(f"• {c}" for c in changes)
    elif len(mine) == 1 and not sent and not changes:
        when = _when_txt(first, end)
        text = f"⏰ Noted: {notify.clean(first.title)}{f' · {when}' if when else ''}. Reply *done* when it's finished."
    else:
        lines = []
        if changes:
            lines.append("🗂 *Done in the portal:*")
            lines += [f"• {c}" for c in changes]
            lines.append("")
        if mine:
            lines.append(f"✅ *Added to your to-do list* ({len(mine)}):")
            lines += [f"• {notify.clean(t.title)}" + (f" _({_when_txt(t, end)})_" if _when_txt(t, end) else "")
                      for t in mine]
        if sent:
            lines.append(("\n" if mine else "") + "📣 *Sent to the group:*")
            for ts in sent:
                names = ", ".join(db.get(User, t.assignee_id).full_name for t in ts)
                when = _when_txt(ts[0], end)
                lines.append(f"• {names}: {notify.clean(ts[0].title)}" + (f" _({when})_" if when else ""))
        if mine:
            lines.append(f"\nReply *done* and a word from the task (e.g. _done {first_word(mine[0].title)}_) to tick "
                         "one off.")
        text = "\n".join(lines)
    notify.queue(f"task:{first.id}:ack" if first else ref, text, "task-ack", to_jid=to_jid,
                 task_id=first.id if first else None, db=db)


def _create(db, parsed, match_text: str, raw: str, sender: User, msg_id, in_group: bool, reply_to) -> list[Task]:
    """One task per person it's for, announced (team work in the group, someone's own reminder in their chat)."""
    project = _tracked_project(db, match_text)
    title = parsed.title
    if project:  # "acme" -> "Acme", as the company is written in the tracker
        title = re.sub(rf"(?<![A-Za-z0-9]){re.escape(project.title)}(?![A-Za-z0-9])", project.title, title, flags=re.I)
    tasks = []
    for uid in parsed.assignee_ids:
        t = Task(title=title, assignee_id=uid, assigned_by_id=sender.id, due_at=parsed.due_at,
                 project_id=project.id if project else None, raw_text=raw[:4000], source_msg_id=msg_id,
                 source="WhatsApp group" if in_group else "WhatsApp message", private=parsed.private,
                 remind_times=",".join(x.strftime("%H:%M") for x in parsed.remind_times) or None,
                 remind_from=parsed.remind_from, repeat_daily=parsed.repeat_daily)
        if t.remind_times:
            t.reminded_at = now()  # the scheduled times replace the single "before the deadline" reminder
        db.add(t)
        db.flush()
        tasks.append(t)
    announce_tasks(db, tasks, sender, reply_to=reply_to)
    return tasks


def _act(db, plan, text: str, sender: User, msg_id, in_group: bool, reply_to, addressed: bool):
    """Do what the brain read the message as."""
    if plan.intent in ("task", "portal"):
        # "add Brightline to the portal and allot it to me and Hardik": done in the portal (admin only)
        changes = agent.do_portal(db, plan.portal, sender) if plan.portal and sender.is_admin else []
        # Rohit (admin) assigns to anyone; others can only set reminders for themselves
        tasks = [p for p in plan.tasks if sender.is_admin or p.assignee_ids == [sender.id]]
        # the sender's own items go on their list; a teammate's gets a note in the group (tagging only them);
        # then one confirmation to the sender for all of it (a lone group note in the group needs none)
        mine, sent = [], []
        for p in tasks:
            match = text if len(tasks) == 1 else p.title
            if p.private:
                mine.append(_save(db, p, match, text, sender, msg_id, in_group))
            else:
                sent.append(_create(db, p, match, text, sender, msg_id, in_group, None))
        if mine or changes or (sent and reply_to):
            _confirm(db, mine, sent, reply_to or dm(sender), changes, ref=f"portal:{msg_id}")
    elif plan.intent == "done":
        mine = db.scalars(select(Task).where(Task.status == "Open", Task.assignee_id == sender.id)).all()
        t = pick_by_words(mine, plan.done_words or text) or (mine[0] if len(mine) == 1 else None)
        if t:
            _finish(db, t, sender)
        elif len(mine) > 1:
            notify.queue(f"task:ask:{msg_id}", f"{notify.tag(sender)}, which one is done? {_done_hint(in_group).capitalize()} "
                         f"and a word from it, e.g. *done {first_word(mine[0].title)}*.\n"
                         + "\n".join(f"• {notify.clean(x.title)[:90]}" for x in mine[:6]),
                         "task", mentions=[sender], to_jid=reply_to, db=db)
    elif plan.intent == "trip":
        t = agent.log_trip(db, plan.trip, sender, msg_id)
        notify.queue(f"trip:{t.id}:ack", agent.trip_text(db, t) + "\n_Change it on the portal: Trips & spend._",
                     "trip", to_jid=reply_to or dm(sender), db=db)  # costs go to the sender's own chat
    elif plan.intent == "question" and addressed:
        reply = agent.answer(db, text, sender, plan.question_level)
        if reply is None:
            reply = "Sorry, I couldn't work that out just now. The portal has it under the company's page."
        notify.queue(f"ask:{msg_id}", reply, "answer", to_jid=reply_to, quoted_id=msg_id if in_group else None, db=db)


def first_word(title: str) -> str:
    """A word that picks the task out for 'done <word>': a name in it if there is one ('Take interview of Dhairya'
    -> 'dhairya'), else its first word that isn't a common verb."""
    common = ("make", "send", "share", "call", "check", "update", "prepare", "discuss", "finish", "complete", "with",
              "take", "work", "follow", "look", "speak", "move", "about", "more", "from", "into", "team")
    words = [w for w in re.findall(r"[A-Za-z]{3,}", title) if w.lower() not in common]
    names = [w for w in words[1:] if w[0].isupper()] if words else []
    pick = names or [w for w in words if len(w) >= 4]
    return pick[0].lower() if pick else "it"


def pick_by_words(tasks: list[Task], text: str) -> Task | None:
    """'done acme' -> the open task that mentions Acme (only if exactly one does)."""
    words = [w for w in re.findall(r"[a-z]{3,}", text.lower()) if w not in ("done", "completed", "finished", "the",
                                                                             "and", "for", "with", "sent", "shared")]
    if not words:
        return None
    hits = [t for t in tasks if any(w in t.title.lower() for w in words)]
    return hits[0] if len(hits) == 1 else None


def dm(u: User | None) -> str | None:
    """A person's direct chat with NiaTech."""
    return f"{u.whatsapp}@s.whatsapp.net" if u and u.whatsapp else None


def where(t: Task, db) -> str | None:
    """Personal reminders go to the person's own chat; team work goes to the group (None)."""
    return dm(db.get(User, t.assignee_id)) if t.private else None


def _day(d) -> str:
    today = now().date()
    return "today" if d == today else "tomorrow" if d == today + timedelta(days=1) else d.strftime("%a %d %b")


def due_short(d: datetime | None, office_end: dtime | None = None) -> str:
    """'tomorrow 4 pm', 'Fri 21 Nov 11 am'; a deadline at office close is just the day ('today')."""
    if not d:
        return ""
    if office_end and d.time() == office_end:
        return _day(d.date())
    return f"{_day(d.date())} {clock_list([d.time()])}"


def _when_txt(t: Task, office_end: dtime | None = None) -> str:
    """'tomorrow 4 pm' / 'reminders tomorrow at 11 am and 4 pm' / 'at 11 am every working day from today until
    done'; '' with no deadline."""
    if t.remind_times:
        ts = clock_list(t.times)
        day = _day(t.remind_from or now().date())
        if t.repeat_daily:
            return f"at {ts} every working day from {day} until done"
        return f"reminders {day} at {ts}" + (f", due {due_short(t.due_at, office_end)}"
                                            if t.due_at and t.due_at.time() not in t.times else "")
    return due_short(t.due_at, office_end)


def _save(db, p, item: str, raw: str, sender: User, msg_id: str | None, in_group: bool) -> Task:
    """One personal to-do from a list item."""
    t = Task(title=p.title, assignee_id=sender.id, assigned_by_id=sender.id, due_at=p.due_at, raw_text=raw[:4000],
             source_msg_id=msg_id, source="WhatsApp group" if in_group else "WhatsApp message", private=True,
             remind_times=",".join(x.strftime("%H:%M") for x in p.remind_times) or None, remind_from=p.remind_from,
             repeat_daily=p.repeat_daily)
    project = _tracked_project(db, item)
    if project:
        t.project_id = project.id
        t.title = re.sub(rf"(?<![A-Za-z0-9]){re.escape(project.title)}(?![A-Za-z0-9])", project.title, t.title, flags=re.I)
    if t.remind_times:
        t.reminded_at = now()
    db.add(t)
    db.flush()
    return t


def announce_tasks(db, tasks: list[Task], by: User, reply_to: str | None = None):
    """Team work: a note to the person in the group (plus a confirmation if it was sent to NiaTech directly).
    Someone's own reminder: only a confirmation in their own chat, nothing in the group."""
    if not tasks:
        return
    first = tasks[0]
    who = [db.get(User, t.assignee_id) for t in tasks]
    if first.private:
        _confirm(db, [first], [], reply_to or dm(by))
        return
    # 📝 Rohit → @Hardik: Zenith Motors call · tomorrow 4 pm   (a plain note in the sender's own words)
    when = _when_txt(first, hhmm(setting(db, "office_end")))
    tags = ", ".join(notify.tag(u) for u in who)
    head = f"📝 *{by.full_name} →* {tags}: {notify.clean(first.title)}" + (f" · {when}" if when else "")
    rem = remind_at(first, db)
    rem_txt = (f"reminder {clock_list([rem.time()])}{'' if rem.date() == first.due_at.date() else ' ' + rem.strftime('%a')} · "
               if not first.remind_times and first.due_at and rem and rem > now() else "")
    notify.queue(f"task:{first.id}:new", f"{head}\n_{rem_txt}reply *done* to this when finished_", "task", mentions=who,
                 task_id=first.id, db=db)
    if reply_to:
        _confirm(db, [], [tasks], reply_to)


def remind_at(t: Task, db) -> datetime | None:
    """Reminder time: `remind_before_min` before the deadline, and always before office hours end that day."""
    if not t.due_at:
        return None
    lead = timedelta(minutes=int(setting(db, "remind_before_min") or 60))
    end = datetime.combine(t.due_at.date(), hhmm(setting(db, "office_end")))
    return min(t.due_at, end) - lead


# ---------------------------------------------------------------- reminders and digests

def _remind_text(t: Task) -> str:
    """'⏰ Reminder: Make the Orion deck' (own) / '⏰ @Hardik, reminder from Rohit: Zenith Motors call · today 4 pm'"""
    due = f" · {due_short(t.due_at)}" if t.due_at else ""
    if t.private:
        return f"⏰ Reminder: {notify.clean(t.title)}{due}. Reply *done* when it's finished."
    by = _from(t)
    return (f"⏰ {notify.tag(t.assignee)}, reminder{f' from {by}' if by else ''}: {notify.clean(t.title)}{due}. "
            "Reply *done* to this when finished.")


def send_reminders():
    with session_scope() as db:
        # 1. one reminder before a deadline
        rows = db.scalars(select(Task).options(selectinload(Task.assignee), selectinload(Task.assigned_by)).where(
            Task.status == "Open", Task.due_at.is_not(None), Task.reminded_at.is_(None))).all()
        for t in rows:
            at = remind_at(t, db)
            if at is None or at > now():
                continue
            t.reminded_at = now()
            if t.created_at >= at - timedelta(minutes=15) or now() > t.due_at + timedelta(hours=1):
                continue  # just announced, or long past: the morning follow-ups list covers it
            notify.queue(f"task:{t.id}:remind", _remind_text(t), "reminder", mentions=[] if t.private else [t.assignee],
                         to_jid=where(t, db), task_id=t.id, db=db)
        # 2. asked-for times ("remind me at 11 and 4pm every day till I say done")
        today = now().date()
        for t in db.scalars(select(Task).options(selectinload(Task.assignee), selectinload(Task.assigned_by)).where(
                Task.status == "Open", Task.remind_times.is_not(None))):
            start = t.remind_from or t.created_at.date()
            if today < start or (not t.repeat_daily and today != start):
                continue
            if t.repeat_daily and today != start and not is_workday(db, today):
                continue
            for slot in t.times:
                at = datetime.combine(today, slot)
                if at <= now() <= at + timedelta(minutes=90) and at > t.created_at:
                    notify.queue(f"task:{t.id}:at:{today}:{slot:%H%M}", _remind_text(t), "reminder",
                                 mentions=[] if t.private else [t.assignee], to_jid=where(t, db), task_id=t.id, db=db)


def followups_text(db) -> tuple[str | None, list]:
    today = now().date()
    open_tasks = db.scalars(select(Task).options(selectinload(Task.assignee), selectinload(Task.assigned_by)).where(
        Task.status == "Open", or_(Task.private.is_(None), Task.private.is_(False)),  # own to-dos stay private
        or_(Task.assigned_by_id.is_(None), Task.assigned_by_id != Task.assignee_id))
        .order_by(Task.due_at.is_(None), Task.due_at)).all()
    todo = [t for t in open_tasks if t.due_at is None or t.due_at.date() <= today]
    meets = db.scalars(select(Meeting).options(selectinload(Meeting.contact), selectinload(Meeting.met_by)).where(
        Meeting.follow_up_date.is_not(None), Meeting.follow_up_date <= today,
        Meeting.follow_up_done.is_(False))).all()
    if not todo and not meets:
        return None, []
    lines = [f"🗓 *Follow-ups, {now():%a %d %b}*"]
    by_person: dict = {}
    for t in todo:
        by_person.setdefault(t.assignee_id, []).append(t)
    mentions = []
    for uid, ts in by_person.items():
        u = ts[0].assignee
        mentions.append(u)
        lines.append(f"\n{notify.tag(u)}")
        for t in ts[:8]:
            if t.due_at and t.due_at.date() < today:
                when = f"overdue since {t.due_at:%a %d %b}"
            elif t.due_at:
                when = f"due {t.due_at.strftime('%I:%M %p').lstrip('0').lower()}"
            elif t.remind_times:
                when = f"reminders {t.schedule_text}"
            else:
                when = "no deadline"
            by = _from(t)  # "me" in a note means whoever wrote it
            lines.append(f"• {notify.clean(t.title)[:120]} _({when}{f' · from {by}' if by else ''})_")
    if meets:
        lines.append("\n📇 *Contacts to get back to*")
        for m in meets[:10]:
            who = m.met_by.full_name if m.met_by else "Team"
            org = f", {m.contact.organisation}" if m.contact.organisation else ""
            late = "" if m.follow_up_date == today else f" (since {m.follow_up_date:%d %b})"
            lines.append(f"• {who}: {m.contact.name}{org}{late}")
    return "\n".join(lines), mentions


def daily_jobs():
    """Morning news (every day by default) and the day's follow-ups (working days), once a day; sent late the same
    day if the portal was off at the set time."""
    from . import news
    with session_scope() as db:
        today = now().date()
        end = hhmm(setting(db, "office_end"))
        t_news, t_follow = hhmm(setting(db, "news_at"), "08:00"), hhmm(setting(db, "followups_at"), "11:00")
        news_due = (is_workday(db, today, "news_days") and t_news <= now().time() < end and
                    not db.scalar(select(WaMessage.id).where(WaMessage.ref == f"news:{today}")))
        follow_due = (is_workday(db, today) and t_follow <= now().time() < end and
                      not db.scalar(select(WaMessage.id).where(WaMessage.ref == f"followups:{today}")))
        last_news = db.scalar(select(func.max(WaMessage.created_at)).where(WaMessage.kind == "news",
                                                                           WaMessage.status == "sent"))
    if news_due:
        gap = (now() - last_news).days if last_news else 1
        # companies we're on now (the ones we worked on before are searched earlier, by news._daily_loop);
        # a missed day is caught up, at most three days back
        news.fetch(days=max(1, min(3, gap)), scope="active")
        with session_scope() as db:
            text, ids = news.digest_text(db)
            if text:
                notify.queue(f"news:{today}", text, "news", db=db)
                from .models import NewsItem
                for n in db.scalars(select(NewsItem).where(NewsItem.id.in_(ids))):
                    n.sent_at = now()
            else:
                db.add(WaMessage(ref=f"news:{today}", kind="news", text="(nothing worth sending)", status="skipped"))
    if follow_due:
        with session_scope() as db:
            text, mentions = followups_text(db)
            if text:
                notify.queue(f"followups:{today}", text, "followups", mentions=mentions, db=db)
            else:
                db.add(WaMessage(ref=f"followups:{today}", kind="followups", text="(no follow-ups)", status="skipped"))


def welcome():
    notify.queue("welcome:v1",
                 "👋 Hi team, I'm connected to the Scuttlebutt portal. In this group you'll get:\n"
                 "• 📝 *Follow-ups*: Rohit tags me with a task here (or messages me directly), e.g. _@NiaTech Diya "
                 "make a deck for Acme and pitch it to me by tomorrow evening_. I post it as a note to that person and "
                 "remind before office hours end. Reply *done* to my note when finished. Messages that don't tag me "
                 "or reply to me are just the team talking.\n"
                 "• ⏰ Anyone can message me _remind me to call the Ather dealer at 4pm_ for their own reminder\n"
                 "• 💡 New ideas and who's assigned\n"
                 "• 📰 A morning digest of news on the companies we track, their peers and sector policy\n"
                 "• 🗓 The day's follow-ups each morning",
                 "welcome")


# ---------------------------------------------------------------- loop

def loop_once():
    status["running"] = True
    try:
        with session_scope() as db:
            if notify.paused(db):
                return
        read_inbox()
        send_reminders()
        daily_jobs()
        notify.flush()
        status["last_error"] = None
    except Exception as e:
        status["last_error"] = str(e)[:300]
        log.warning("WhatsApp updates loop: %s", e)
    finally:
        status["running"] = False
        status["last_loop"] = datetime.now()


def first_start():
    """The day this is switched on, skip that day's digests: the first news goes out the next morning."""
    with session_scope() as db:
        if get_setting(db, "wa_updates_started"):
            return
        set_setting(db, "wa_updates_started", datetime.now().isoformat(timespec="seconds"))
        for ref in (f"news:{now().date()}", f"followups:{now().date()}"):
            db.add(WaMessage(ref=ref, kind=ref.split(":")[0], text="(switched on today)", status="skipped"))
    welcome()


def _loop():
    time.sleep(20)
    first_start()
    while True:
        loop_once()
        time.sleep(60)


def start():
    if notify.enabled():
        threading.Thread(target=_loop, name="wa-updates", daemon=True).start()


def open_count(db, user_id: int | None = None, viewer: int | None = None) -> int:
    """Open follow-ups (for one person); someone's own to-dos count only when they're the one looking."""
    q = select(func.count()).select_from(Task).where(Task.status == "Open")
    if user_id:
        q = q.where(Task.assignee_id == user_id)
    if viewer is not None:
        q = q.where(or_(Task.assignee_id == viewer, and_(or_(Task.private.is_(None), Task.private.is_(False)),
                                                         or_(Task.assigned_by_id.is_(None),
                                                             Task.assigned_by_id != Task.assignee_id))))
    return db.scalar(q) or 0
