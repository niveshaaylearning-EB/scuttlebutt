"""NiaTech's thinking, on the AI brain (llm.py). The plain rules (tasks_parse) stay as the fallback: with the brain
off, over its budget or unsure, messages are read exactly as before.

* understand(): what a message to NiaTech is - a task for someone, the sender's own reminder or to-do list, something
  finished, what a trip cost, or a question - with every date and time worked out (a fast model; an unsure answer
  is asked again one level up);
* answer(): replies to a question from the portal's own data through read-only tools (companies we track with
  prices, results, filings and news; ideas; follow-ups; trips and spend for admins; contacts; events). How hard the
  question is picks the level: a lookup goes to a fast model, an analysis to a balanced one, "think it through" to
  a deep one;
* log_trip(): a trip reported on WhatsApp ("back from Surat, Acme, flight 6.5k hotel 3200 cabs 800") saved like
  the Trips & spend form;
* do_portal(): the admin's "add Brightline to the portal and allot it to me and Hardik" / "Northwind to be done by
  Diya instead of Hardik" done in the ideas tracker, the same way its own form does it;
* review_news(): new headlines checked for being about the company, from a buy-side view, with one line on why each
  matters (the morning digest uses it).
"""
import json
import logging
import re
from dataclasses import dataclass, field
from datetime import date, datetime, time, timedelta

from sqlalchemy import func, or_, select
from sqlalchemy.orm import selectinload

from . import llm
from .models import (ON_TEAM, Company, Contact, Event, Expense, Filing, NewsItem, PriceAlert, Project, QuarterResult, Task,
                     Trip, TripIdea, User, company_research, now)
from .tasks_parse import NOT_TASK, ParsedTask
from .utils import norm_key

log = logging.getLogger("sbportal.agent")


@dataclass
class Plan:
    intent: str  # task | done | trip | question | other
    tasks: list[ParsedTask] = field(default_factory=list)
    done_words: str = ""
    trip: dict = field(default_factory=dict)
    question_level: str = "lookup"
    portal: list[dict] = field(default_factory=list)  # changes to the portal itself (admin): add / assign ideas


def _team(db) -> list[User]:
    return db.scalars(select(User).where(ON_TEAM).order_by(User.full_name)).all()


def _first(u: User) -> str:
    return u.full_name.split()[0]


def _open_ideas(db) -> list[Project]:
    return db.scalars(select(Project).where(Project.section == "ideas", or_(
        Project.start_date.is_not(None) & Project.end_date.is_(None),
        Project.recurring_since.is_not(None) & Project.recurring_until.is_(None))).order_by(Project.title)).all()


def worth_reading(text: str, sender: User, in_group: bool, addressed: bool) -> bool:
    """Which messages go to the brain at all: everything sent to NiaTech directly or addressed to it, the admin's
    group messages (they may assign work), and others' group messages that look like a reminder or a trip."""
    if not text or NOT_TASK.match(text) or len(text.split()) < 2:
        return False
    if not in_group or addressed or sender.is_admin:
        return True
    return bool(re.search(r"(?i)\bremind|\bto-?do\b|\bto do\b|\btrip\b|\bspent\b|\bexpenses?\b|\bhotel\b|\bflight\b|"
                          r"₹|\brs\.?\s*\d", text))


# ---------------------------------------------------------------- understanding a message

_NULL_STR = {"type": ["string", "null"]}
UNDERSTAND = {
    "type": "object", "additionalProperties": False,
    "required": ["intent", "sure", "tasks", "portal", "done_words", "trip", "question_level"],
    "properties": {
        "intent": {"type": "string", "enum": ["task", "portal", "done", "trip", "question", "other"]},
        "portal": {"type": "array", "items": {
            "type": "object", "additionalProperties": False, "required": ["action", "idea", "add", "remove", "recurring"],
            "properties": {"action": {"type": "string", "enum": ["add_idea", "assign"]}, "idea": {"type": "string"},
                           "add": {"type": "array", "items": {"type": "string"}},
                           "remove": {"type": "array", "items": {"type": "string"}},
                           "recurring": {"type": "boolean"}}}},
        "sure": {"type": "boolean"},
        "tasks": {"type": "array", "items": {
            "type": "object", "additionalProperties": False,
            "required": ["for", "title", "due", "remind_times", "remind_from", "repeat_daily", "private"],
            "properties": {"for": {"type": "array", "items": {"type": "string"}}, "title": {"type": "string"},
                           "due": _NULL_STR, "remind_times": {"type": "array", "items": {"type": "string"}},
                           "remind_from": _NULL_STR, "repeat_daily": {"type": "boolean"},
                           "private": {"type": "boolean"}}}},
        "done_words": {"type": "string"},
        "trip": {"type": "object", "additionalProperties": False,
                 "required": ["city", "start", "end", "ideas", "people", "travel", "stay", "food", "local", "other"],
                 "properties": {"city": {"type": "string"}, "start": _NULL_STR, "end": _NULL_STR,
                                "ideas": {"type": "array", "items": {"type": "string"}},
                                "people": {"type": "array", "items": {"type": "string"}},
                                "travel": {"type": "number"}, "stay": {"type": "number"}, "food": {"type": "number"},
                                "local": {"type": "number"}, "other": {"type": "number"}}},
        "question_level": {"type": "string", "enum": ["lookup", "analysis", "deep"]},
    },
}
TRIP_HEADS = {"travel": "Travel", "stay": "Stay", "food": "Food", "local": "Local travel", "other": "Other"}


def _understand_prompt(db, sender: User, in_group: bool, office_end: time) -> str:
    team = _team(db)
    ideas = ", ".join(p.title for p in _open_ideas(db)) or "none listed"
    n = now()
    return f"""You read WhatsApp messages sent to NiaTech, the assistant of a small equity-research team at Niveshaay \
(an Indian investment advisor). The team does scuttlebutt: field research on companies (dealers, stores, experts).

Now: {n:%A %d %B %Y, %H:%M} (India time). Office hours end at {office_end:%H:%M}.
Team (first names): {", ".join(_first(u) for u in team)}. This message is from {_first(sender)} \
({"admin: may give work to anyone" if sender.is_admin else "may only set reminders for themselves"}), \
{"written in the team group" if in_group else "sent to NiaTech directly"}.
Ideas the team is working on now: {ideas}.

intent:
- "task": someone is asked to do something - a teammate, or the sender themselves ("remind me to...", \
"my todo is A, B, C"). One entry in tasks per separate job; a to-do list gives one entry per item.
- "portal": the sender asks for a change in the portal (the dashboard) itself - see portal below. A to-do list \
that also has such lines stays "task", with those lines in portal instead of tasks.
- "done": the sender says they finished something. done_words = 1-3 words naming it (e.g. "acme deck").
- "trip": the sender reports what a field trip cost. Fill trip.
- "question": the sender asks NiaTech something (companies, share prices, results, news, vehicle registrations / \
Vahan, the team's ideas, follow-ups, trips and spend, contacts, events) or asks it to look up, summarise or analyse \
something.
- "other": anything else - people talking to each other, updates, information, thanks.

Each task:
- for: first names of who must do it ("me" = the sender). Someone named only as a receiver ("send it to Mohit") \
isn't a doer. The sender is never in a teammate's entry.
- title: a short note in the sender's own words and voice ("me" = the sender, never their name), the way they'd \
write it on a to-do list, keeping company names. A scheduled call or meeting reads as the event ("Zenith Motors \
call"); a job as the job ("Make the Orion deck", "Discuss Bluefin with me and the PE team", "Make the Acme \
deck and pitch it to me"). No "please", no greeting, no name of the person it's for, no time or deadline (shown \
separately), no reminder instructions.
- A task given to a teammate is one entry, for the teammate only: no copy for the sender.
- Only in the sender's own to-do list ("my todo is ..."): every item is the sender's own (for = ["me"]), and an \
item that also needs a teammate gives two entries: one for "me" in the sender's words ("Zenith Motors call, Hardik \
joins"; "Discuss Bluefin with Hardik and the PE team") and one for the teammate ("Zenith Motors call"; \
"Discuss Bluefin with me and the PE team").
- A request to change the portal itself is never a task: it goes in portal.
- due: "YYYY-MM-DD HH:MM", or null with no deadline. A day without a time = office end that day. morning 11:00, \
noon 12:00, afternoon 15:00, evening / EOD / before leaving / tonight = office end; asap / now = one hour from now. \
A weekday = the next one after today. A time already gone today = tomorrow.
- remind_times: times of day ("HH:MM") to remind at, if asked; else []. "11 and 4" = 11:00 and 16:00 (a bare \
1-7 is pm); "twice a day" = 11:00, 16:00; "every 2 hours from 11 till 8pm" = 11:00, 13:00, 15:00, 17:00, 19:00.
- remind_from: first day of those reminders ("YYYY-MM-DD"), else null.
- repeat_daily: true for every day / daily / till I say it's done.
- private: true when it's the sender's own reminder or to-do.

portal (the portal = the dashboard; NiaTech makes these changes itself):
- "add_idea": "add Brightline to the portal / to ideas / to the dashboard and allot it to me and Hardik" -> idea = \
the company as written ("Brightline"), add = who to put on it (["me", "Hardik"], [] if nobody), recurring = true \
only if it's to go on the recurring list.
- "assign": change who works on an idea already there: "Northwind to be done by Diya instead of Hardik" -> \
idea "Northwind", add ["Diya"], remove ["Hardik"]; "put Mohit on Acme too" -> add ["Mohit"].
- Only the admin may change the portal: from anyone else such a request is their own to-do instead.

trip: city; start / end ("YYYY-MM-DD", null = today); ideas = names from the ideas list the trip was for, written \
as in the list; people = first names of everyone who went, the sender included unless they say they didn't go \
("with Mohit" = the sender and Mohit); rupees per heading (8k = 8000, \
1.2L = 120000): travel = flights / trains / buses to and from the city, stay = hotel, food, local = cabs / autos / \
metro in the city, other = anything else; 0 when not given.

question_level (questions; else "lookup"): "lookup" = a fact or a list; "analysis" = compare, explain a trend, sum \
up several things; "deep" = asks to think it through, judge, or build a view or plan.

sure = false when you can't tell what's meant. Fields that don't apply: [], "", null or 0."""


def _when(s: str | None, fmt: str):
    try:
        return datetime.strptime((s or "").strip(), fmt) if s else None
    except ValueError:
        return None


def _clock(s: str) -> time | None:
    m = re.fullmatch(r"\s*(\d{1,2}):(\d{2})\s*", s or "")
    return time(int(m.group(1)), int(m.group(2))) if m and int(m.group(1)) < 24 and int(m.group(2)) < 60 else None


def _who(names: list[str], team: list[User], sender: User) -> list[int] | None:
    """First names (or "me") -> user ids; None when one isn't on the team."""
    by_first = {_first(u).lower(): u.id for u in team}
    ids = []
    for n in names:
        k = (n or "").strip().lstrip("@").lower()
        k = k.split()[0] if k else k
        uid = sender.id if k in ("me", "myself", "i", _first(sender).lower()) else by_first.get(k)
        if uid is None:
            return None
        if uid not in ids:
            ids.append(uid)
    return ids


def _check(team: list[User], sender: User):
    def ok(d: dict) -> bool:
        if not d.get("sure"):
            return False
        if d.get("intent") == "task":
            if not d.get("tasks"):
                return False
            for t in d["tasks"]:
                if not (t.get("title") or "").strip() or not _who(t.get("for") or [], team, sender):
                    return False
                if t.get("due") and not _when(t["due"], "%Y-%m-%d %H:%M"):
                    return False
                if any(_clock(x) is None for x in t.get("remind_times") or []):
                    return False
        if d.get("intent") == "trip":
            tr = d.get("trip") or {}
            if not sum(max(0.0, float(tr.get(k) or 0)) for k in TRIP_HEADS):
                return False
        if d.get("intent") == "portal" and not d.get("portal"):
            return False
        for a in d.get("portal") or []:
            if not (a.get("idea") or "").strip() or _who((a.get("add") or []) + (a.get("remove") or []), team,
                                                          sender) is None:
                return False
        return True
    return ok


def _to_task(t: dict, team: list[User], sender: User) -> ParsedTask:
    """One task from the brain's reading, with the same defaults the plain rules use."""
    n = now()
    ids = _who(t["for"], team, sender)
    if len(ids) > 1 and sender.id in ids:  # the sender wrote the note: tag only the teammates in it
        ids = [i for i in ids if i != sender.id]
    due = _when(t.get("due"), "%Y-%m-%d %H:%M")
    if due and due <= n:  # "before leaving" written after office hours: give it an hour
        due = (n + timedelta(hours=1)).replace(second=0, microsecond=0)
    times = sorted({c for c in (_clock(x) for x in t.get("remind_times") or []) if c})
    start = _when(t.get("remind_from"), "%Y-%m-%d")
    start = start.date() if start else None
    if times and start is None:
        start = n.date() if any(datetime.combine(n.date(), x) > n for x in times) else n.date() + timedelta(days=1)
    repeat = bool(t.get("repeat_daily")) and bool(times)
    if times:  # repeating = no single deadline; one-off times = due when asked, else at the last reminder
        due = None if repeat else (due or datetime.combine(start, times[-1]))
    title = re.sub(r"\s+", " ", t["title"]).strip(" .")
    return ParsedTask(assignee_ids=ids, title=(title[:1].upper() + title[1:])[:500], due_at=due,
                      remind_times=times, remind_from=start if times else None, repeat_daily=repeat,
                      private=ids == [sender.id])  # anything for the sender alone is their own to-do


def understand(db, text: str, sender: User, in_group: bool, office_end: time) -> Plan | None:
    """The brain's reading of a message, or None (brain off / over budget / unsure even one level up)."""
    team = _team(db)
    r = llm.chat("wa_understand", [{"role": "system", "content": _understand_prompt(db, sender, in_group, office_end)},
                                   {"role": "user", "content": text[:4000]}],
                 schema=UNDERSTAND, check=_check(team, sender))
    if r is None:
        return None
    d = r.data
    plan = Plan(intent=d["intent"], done_words=(d.get("done_words") or "").strip(), trip=d.get("trip") or {},
                question_level=d.get("question_level") or "lookup",
                portal=d.get("portal") or [] if sender.is_admin else [])
    if plan.intent in ("task", "portal"):
        plan.tasks = [_to_task(t, team, sender) for t in d.get("tasks") or []]
    if d.get("portal") and not sender.is_admin:  # only the admin changes the portal: for others it's a to-do
        plan.intent = "task"
        plan.tasks += [ParsedTask(assignee_ids=[sender.id], due_at=None, private=True,
                                  title=f"Add {a['idea']} to ideas" if a.get("action") == "add_idea"
                                  else f"Change who works on {a['idea']}") for a in d["portal"]]
    return plan


# ---------------------------------------------------------------- changing the portal (admin)

def do_portal(db, actions: list[dict], sender: User) -> list[str]:
    """Add ideas and change who works on them, as the ideas tracker does (same group notes, same store mapping).
    Commits. Returns a line per change for the confirmation to the sender."""
    from . import notify
    from .routes.tracker import after_create, create_ideas, set_idea_analysts
    team = _team(db)
    lines = []
    for a in actions:
        name = re.sub(r"\s+", " ", a.get("idea") or "").strip(" .")
        add = [u for u in team if u.id in (_who(a.get("add") or [], team, sender) or [])]
        drop = set(_who(a.get("remove") or [], team, sender) or [])
        if a.get("action") == "add_idea":
            kind = "recurring" if a.get("recurring") else "new"
            r = create_ideas(db, [name], add, sender, kind)
            db.commit()
            after_create(r, kind, sender)
            if r["rows"]:
                p = r["rows"][0]
                who = ", ".join(_first(u) for u in add) or "nobody yet"
                lines.append(f"Added *{p.title}* to {'the recurring list' if kind == 'recurring' else 'ideas'} "
                             f"({who})" + (f" · name corrected: {r['renamed'][0]}" if r["renamed"] else ""))
                continue
            # already an open idea: just put the people on it
            a = {"action": "assign", "idea": name, "add": a.get("add") or [], "remove": a.get("remove") or []}
            if not add and not drop:
                lines.append(f"*{name}* is already on the ideas list")
                continue
        ideas = db.scalars(select(Project).options(selectinload(Project.analysts))
                           .where(Project.section == "ideas")).all()
        live = [p for p in ideas if (p.start_date and not p.end_date) or p.is_recurring]
        p = _idea_by_name(live, name) or _idea_by_name(ideas, name)
        if p is None:
            lines.append(f"Couldn't find an idea called *{name}*: nothing changed")
            continue
        was_on = list(p.analysts)
        before = [_first(u) for u in was_on]
        now_on = [u for u in p.analysts if u.id not in drop] + [u for u in add if u not in p.analysts]
        if {u.id for u in now_on} == {u.id for u in p.analysts}:
            lines.append(f"*{p.title}*: already {', '.join(before) or 'nobody'}")
            continue
        set_idea_analysts(db, p, now_on, sender)
        db.commit()
        notify.assignment(p, sender, was_on)  # the usual "Hardik added" note in the group
        lines.append(f"*{p.title}*: now {', '.join(_first(u) for u in now_on) or 'nobody'}"
                     + (f" (was {', '.join(before)})" if before else ""))
    return lines


# ---------------------------------------------------------------- trips from WhatsApp

def _idea_by_name(ideas: list[Project], name: str) -> Project | None:
    k = norm_key(name)
    if not k:
        return None
    exact = [p for p in ideas if norm_key(p.title) == k]
    if exact:
        return exact[0]
    near = [p for p in ideas if len(k) >= 4 and (k in norm_key(p.title) or norm_key(p.title) in k)]
    return near[0] if len(near) == 1 else None


def log_trip(db, trip: dict, sender: User, msg_id: str | None) -> Trip:
    """Save a trip read from a message, as the Trips & spend form would (ideas split equally)."""
    if msg_id:
        old = db.scalar(select(Trip).where(Trip.source_msg_id == msg_id))
        if old:
            return old
    team = _team(db)
    start = _when(trip.get("start"), "%Y-%m-%d")
    end = _when(trip.get("end"), "%Y-%m-%d")
    t = Trip(city=(trip.get("city") or "").strip().title()[:150] or None, created_by_id=sender.id,
             start_date=start.date() if start else date.today(), source_msg_id=msg_id)
    t.end_date = end.date() if end and end.date() >= t.start_date else t.start_date
    people = _who(trip.get("people") or [], team, sender) or []
    t.people = [u for u in team if u.id in (people or [sender.id])] or [sender]
    ideas = _open_ideas(db)
    for name in trip.get("ideas") or []:
        p = _idea_by_name(ideas, name)
        if p and p.id not in {ti.project_id for ti in t.ideas}:
            t.ideas.append(TripIdea(project_id=p.id, weight=1))
    for key, head in TRIP_HEADS.items():
        try:
            v = float(trip.get(key) or 0)
        except (TypeError, ValueError):
            v = 0
        if v > 0:
            t.expenses.append(Expense(category=head, amount=round(v, 2), spent_on=t.start_date, created_by_id=sender.id))
    db.add(t)
    db.flush()
    from .auth import audit
    audit(db, sender, "create", "trip", t.id, f"from WhatsApp: {t.city or 'trip'} {t.start_date}: ₹{t.total:,.0f}")
    return t


def trip_text(db, t: Trip) -> str:
    heads = {}
    for e in t.expenses:
        heads[e.category] = heads.get(e.category, 0) + e.amount
    names = [db.get(Project, ti.project_id).title for ti in t.ideas]
    split = (f" · split across {', '.join(names)}" if len(names) > 1 else f" · for {names[0]}" if names
             else "\n_I couldn't tell which idea it was for: tick it on the portal (Trips & spend)._")
    when = t.start_date.strftime("%d %b") + (f" – {t.end_date:%d %b}" if t.end_date and t.end_date != t.start_date else "")
    parts = ", ".join(f"{k} ₹{v:,.0f}" for k, v in heads.items())
    return f"🧳 Trip logged: *{t.city or 'trip'}*, {when} · ₹{t.total:,.0f} ({parts}){split}"


# ---------------------------------------------------------------- answering questions: tools

def _r(v, n=1):
    return round(v, n) if isinstance(v, (int, float)) and v is not None else v


def _company(db, name: str) -> tuple[Company | None, list[Project]]:
    """A tracked company by name, listed name, NSE / BSE code, or the idea it was tracked as."""
    from .markets import tracked_query
    k = norm_key(name)
    if len(k) < 2:
        return None, []
    rows = db.scalars(tracked_query()).all()
    keys = lambda c: [norm_key(x) for x in (c.name, c.listed_name, c.ticker) if x]  # noqa: E731
    hit = next((c for c in rows if k in keys(c)), None)
    if hit is None:
        p = db.scalars(select(Project).where(func.lower(Project.title) == name.strip().lower(),
                                             Project.company_id.is_not(None))).first()
        hit = p.company if p else None
    if hit is None and len(k) >= 4:
        near = [c for c in rows if any(k in x or (len(x) >= 4 and x in k) for x in keys(c))]
        hit = near[0] if len(near) == 1 else None
    if hit is None:
        return None, db.scalars(select(Project).where(Project.title.ilike(f"%{name.strip()}%"))
                                .options(selectinload(Project.analysts)).limit(5)).all()
    return hit, []


def _work(p: Project) -> dict:
    state = ("recurring" if p.is_recurring else "open idea" if p.start_date and not p.end_date
             else "closed idea" if p.end_date else "research library" if p.section == "library" else "idea")
    return {"title": p.title, "state": state, "stage": p.status if p.section == "ideas" else None,
            "quarter": p.quarter, "analysts": [_first(a) for a in p.analysts],
            "owner": _first(p.owner) if p.owner else None, "opened": p.start_date, "closed": p.end_date,
            "about": p.about, "conclusion": (p.conclusion or "")[:400] or None}


def t_company(db, asker: User, name: str) -> dict:
    from . import markets
    c, loose = _company(db, name)
    if c is None:
        if loose:
            return {"note": "no tracked company by that name; ideas / notes with that name:",
                    "work": [_work(p) for p in loose]}
        return {"error": f"'{name}' isn't among the companies we track"}
    out = {"name": c.name, "listed_name": c.listed_name, "listed": c.is_listed,
           "code": f"{c.exchange or 'NSE'}: {c.ticker}" if c.is_listed else None, "sector": c.industry,
           "portal_page": f"/coverage/{c.id}"}
    ids = select(company_research.c.project_id).where(company_research.c.company_id == c.id)
    work = db.scalars(select(Project).options(selectinload(Project.analysts), selectinload(Project.owner))
                      .where(or_(Project.company_id == c.id, Project.id.in_(ids)))).all()
    out["our_work"] = [_work(p) for p in work]
    if c.is_listed:
        s = markets.stats(markets.bars_for(db, c.id, days=400))
        if s:
            out["share_price"] = {"as_of": s["day"], "close_rs": _r(s["close"], 2),
                                  "change_pct": {k: _r(s[k]) for k in ("d1", "w1", "m1", "m3", "m6", "y1")},
                                  "high_52w": _r(s["high52"], 2), "low_52w": _r(s["low52"], 2),
                                  "volume_vs_20d_avg": _r(s["vol_x"], 2),
                                  "usual_daily_move_pct": _r(s["sigma"], 2)}
        qs = markets.with_yoy(db.scalars(select(QuarterResult).where(QuarterResult.company_id == c.id)).all())[:8]
        out["quarters_rs_crore"] = [{"quarter": q["label"], "sales": _r(q["r"].sales), "op_profit": _r(q["r"].op_profit),
                                     "opm_pct": _r(q["r"].opm), "net_profit": _r(q["r"].net_profit),
                                     "eps": _r(q["r"].eps, 2), "sales_yoy_pct": _r(q["sales_yoy"]),
                                     "profit_yoy_pct": _r(q["profit_yoy"]), "basis": q["r"].basis} for q in qs]
        filings = db.scalars(select(Filing).where(Filing.company_id == c.id)
                             .order_by(Filing.day.desc().nulls_last()).limit(10)).all()
        out["filings"] = [{"day": f.day, "kind": f.kind, "title": f.title, "summary": (f.summary or "")[:300] or None,
                           "has_transcript": bool(f.url and f.kind == "concall")} for f in filings]
        out["next_results"] = markets.next_results(filings)
        out["price_alerts"] = [{"day": a.day, "text": a.text} for a in db.scalars(
            select(PriceAlert).where(PriceAlert.company_id == c.id).order_by(PriceAlert.day.desc()).limit(5))]
    out["news"] = _news_rows(db, c.id, 45, 8)
    return out


def _news_rows(db, cid: int | None, days: int, limit: int) -> list[dict]:
    from .news import label
    q = select(NewsItem).options(selectinload(NewsItem.company)).where(
        func.coalesce(NewsItem.published_at, NewsItem.created_at) >= now() - timedelta(days=days),
        or_(NewsItem.ai_keep.is_(None), NewsItem.ai_keep.is_(True)))
    if cid:
        q = q.where(NewsItem.company_id == cid)
    rows = db.scalars(q.order_by(func.coalesce(NewsItem.published_at, NewsItem.created_at).desc()).limit(limit)).all()
    return [{"day": (n.published_at or n.created_at).date(), "company": n.company.name if n.company else n.subject,
             "about": n.kind if n.kind != "company" else None, "headline": n.title, "source": n.source,
             "label": label(n.tags), "why_it_matters": n.ai_note} for n in rows]


def t_news(db, asker: User, company: str = "", days: int = 7) -> dict:
    cid = None
    if company:
        c, _ = _company(db, company)
        if c is None:
            return {"error": f"'{company}' isn't among the companies we track"}
        cid = c.id
    return {"news": _news_rows(db, cid, max(1, min(90, int(days or 7))), 25)}


def t_movers(db, asker: User, period: str = "day", direction: str = "up", limit: int = 8) -> dict:
    from . import markets
    key = {"day": "d1", "week": "w1", "month": "m1", "3 months": "m3", "6 months": "m6", "year": "y1"}.get(period, "d1")
    data, _ = markets.all_stats(db)
    names = {c.id: c.name for c in db.scalars(markets.tracked_query())}
    rows = [(cid, s) for cid, s in data.items() if s and s.get(key) is not None and cid in names]
    rows.sort(key=lambda x: x[1][key], reverse=direction != "down")
    return {"period": period, "movers": [{"company": names[cid], "change_pct": _r(s[key]), "close_rs": _r(s["close"], 2),
                                          "as_of": s["day"], "volume_vs_20d_avg": _r(s["vol_x"], 2)}
                                         for cid, s in rows[:max(1, min(20, int(limit or 8)))]]}


def t_alerts(db, asker: User, days: int = 3) -> dict:
    rows = db.scalars(select(PriceAlert).options(selectinload(PriceAlert.company)).where(
        PriceAlert.day >= date.today() - timedelta(days=max(1, min(30, int(days or 3)))))
                      .order_by(PriceAlert.day.desc()).limit(40)).all()
    return {"alerts": [{"day": a.day, "company": a.company.name, "kind": a.kind, "text": a.text} for a in rows]}


def t_ideas(db, asker: User, which: str = "open", person: str = "") -> dict:
    q = select(Project).options(selectinload(Project.analysts), selectinload(Project.owner)).where(
        Project.section == "ideas")
    if which == "open":
        q = q.where(Project.start_date.is_not(None), Project.end_date.is_(None))
    elif which == "recurring":
        q = q.where(Project.recurring_since.is_not(None), Project.recurring_until.is_(None))
    elif which == "closed":
        q = q.where(Project.end_date.is_not(None))
    rows = db.scalars(q.order_by(Project.start_date.desc().nulls_last())).all()
    if person:
        k = person.strip().lower()
        rows = [p for p in rows if any(_first(a).lower() == k for a in p.analysts)
                or (p.owner and _first(p.owner).lower() == k)]
    out = []
    for p in rows[:60]:
        w = _work(p)
        lu = p.last_update
        w["last_update"] = {"on": lu["at"].date(), "by": lu["who"], "what": lu["what"][:160]} if lu else None
        out.append(w)
    return {"which": which, "count": len(rows), "ideas": out}


def t_follow_ups(db, asker: User, person: str = "") -> dict:
    q = select(Task).options(selectinload(Task.assignee)).where(Task.status == "Open")
    rows = db.scalars(q.order_by(Task.due_at.is_(None), Task.due_at)).all()
    # someone's own to-dos are theirs alone
    rows = [t for t in rows if t.assignee_id == asker.id or not (t.private or t.assigned_by_id == t.assignee_id)]
    if person:
        k = "me" if person.strip().lower() in ("me", "my", "mine", _first(asker).lower()) else person.strip().lower()
        rows = [t for t in rows if (t.assignee_id == asker.id if k == "me"
                                    else t.assignee and _first(t.assignee).lower() == k)]
    return {"open_follow_ups": [{"for": _first(t.assignee) if t.assignee else None, "task": t.title,
                                 "due": t.due_at, "overdue": t.is_overdue, "reminders": t.schedule_text or None}
                                for t in rows[:40]]}


def t_spend(db, asker: User, period: str = "this year", idea: str = "") -> dict:
    if not asker.is_admin:
        return {"error": "spend figures are for admins only"}
    from .routes.spend import _trips, amounts, allocate, period_bounds, period_options
    opts = dict(zip(["this year", "this quarter", "last quarter", "last year", "all time"],
                    [k for k, _ in period_options()]))
    start, end, label = period_bounds(opts.get(period, opts["this year"]))
    trips = _trips(db, start, end)
    if idea:
        k = norm_key(idea)
        trips = [t for t in trips if any(ti.project and k in norm_key(ti.project.title) for ti in t.ideas)]
    by_idea: dict = {}
    for e, p, amt in allocate([e for t in trips for e in t.expenses]):
        name = p.title if p else "not tied to an idea"
        by_idea[name] = by_idea.get(name, 0) + amt
    cats: dict = {}
    for t in trips:
        for c, v in amounts(t).items():
            cats[c] = cats.get(c, 0) + v
    return {"period": label, "total_rs": round(sum(t.total for t in trips)), "trips": len(trips),
            "by_idea_rs": {k: round(v) for k, v in sorted(by_idea.items(), key=lambda kv: -kv[1])},
            "by_heading_rs": {k: round(v) for k, v in cats.items()},
            "recent_trips": [{"day": t.start_date, "city": t.city, "people": [_first(u) for u in t.people],
                              "total_rs": round(t.total), "ideas": [ti.project.title for ti in t.ideas if ti.project]}
                             for t in trips[:10]]}


def t_contacts(db, asker: User, query: str) -> dict:
    s = f"%{(query or '').strip()}%"
    if len(s) < 4:
        return {"error": "say a name, company, city or sector"}
    linked = select(Contact.id).join(Contact.projects).where(Project.title.ilike(s))
    rows = db.scalars(select(Contact).options(selectinload(Contact.meetings)).where(or_(
        Contact.name.ilike(s), Contact.organisation.ilike(s), Contact.sector.ilike(s), Contact.city.ilike(s),
        Contact.contact_type.ilike(s), Contact.id.in_(linked))).order_by(Contact.name).limit(12)).all()
    out = []
    for c in rows:
        m = c.last_meeting
        out.append({"name": c.name, "organisation": c.organisation, "role": c.designation, "type": c.contact_type,
                    "city": c.city, "phone": c.phone,
                    "last_met": {"on": m.meeting_date, "by": _first(m.met_by) if m.met_by else None,
                                 "notes": (m.notes or "")[:200] or None} if m else None})
    return {"contacts": out}


def t_events(db, asker: User, days_ahead: int = 60, team_only: bool = False) -> dict:
    today = date.today()
    q = select(Event).options(selectinload(Event.attendees)).where(
        Event.start_date >= today, Event.start_date <= today + timedelta(days=max(1, min(365, int(days_ahead or 60)))),
        Event.status.notin_(("Not relevant", "Auto-hidden")))
    if team_only:
        q = q.where(Event.status.in_(("Shortlisted", "Attending")))
    rows = db.scalars(q.order_by(Event.start_date).limit(25)).all()
    return {"events": [{"name": e.name, "from": e.start_date, "to": e.end_date, "city": e.city, "status": e.status,
                        "going": [_first(u) for u in e.attendees],
                        "sectors": (e.sectors or "").replace("~", "").strip("|").replace("|", ", ") or None}
                       for e in rows]}


def t_vahan(db, asker: User, name: str = "", segment: str = "all", ev_only: bool = False,
            period: str = "week") -> dict:
    from . import vahan
    seg = segment if segment in vahan.SEGMENTS else "all"
    ev = bool(ev_only) and seg in vahan.EV_SEGMENTS
    period = period if period in vahan.PERIODS else "week"
    v = vahan.view(db, seg, ev, period)
    if v is None:
        return {"error": "Vahan registrations haven't been read yet"}
    not_yet = v.get("empty")
    if not_yet:  # days and weeks start with the morning readings: months meanwhile
        period, v = "month", vahan.view(db, seg, ev, "month")
        if v.get("empty"):
            return {"error": v["empty"]}
    c1, c2 = v["cmp"]
    head = {"segment": vahan.SEGMENTS[seg][0] + (" (EV only)" if ev else ""), "period": v["label"],
            "read_at": v["read_at"], "note": "registrations at RTOs, close to retail sales; a day = 6 am to 6 am, "
            "a week = Monday to Sunday", **({"days_and_weeks": not_yet} if not_yet else {})}

    def keep(s):
        out = {"registrations": s["n"], c1: _r(s["c1"]), c2: _r(s["c2"]), "share_pct": _r(s.get("share"))}
        for k, label in (("ev_share", "ev_share_pct"), ("type", "kind"), ("type_share", "share_of_its_kind_pct"),
                         ("all_share", "share_of_all_scooters_or_motorcycles_pct")):
            if s.get(k) is not None:
                out[label] = _r(s[k]) if isinstance(s[k], float) else s[k]
        return out
    if not name:
        return {**head, "total": keep(v["total"]), "ev_share_pct": _r(v["ev_share"]),
                "ev_share_of_all_pct": _r(v["of_all"]),
                "electric_scooters_vs_motorcycles": {k: keep(t) for k, t in (v["types"] or {}).items()} or None,
                "top_makers": [{"maker": m["name"], **keep(m)} for m in v["makers"][:15]]}
    makers = set(vahan.find_makers(db, name))
    rows = [m for m in v["makers"] if m["maker"] in makers]
    if not rows:
        return {**head, "error": f"no maker like '{name}' in this segment"}
    return {**head, "makers": [{"maker": m["name"], "rank": m["rank"], **keep(m),
                                "trend": [round(x) for x in m["spark"]]} for m in rows[:6]]}


def _fn(name, about, props, required=()):
    return {"type": "function", "function": {"name": name, "description": about, "parameters": {
        "type": "object", "properties": props, "required": list(required)}}}


TOOLS = [
    _fn("company", "Everything the portal has on one company we track: our work on it (ideas, notes, analysts), "
                   "share price and moves, quarterly results with YoY growth, earnings calls and filings, recent "
                   "news, price alerts.", {"name": {"type": "string", "description": "company or idea name, or NSE code"}},
        ["name"]),
    _fn("news", "Recent headlines, on one company or all companies we track.",
        {"company": {"type": "string", "description": "blank = all companies"}, "days": {"type": "integer"}}),
    _fn("movers", "Biggest share-price moves among the listed companies we track.",
        {"period": {"type": "string", "enum": ["day", "week", "month", "3 months", "6 months", "year"]},
         "direction": {"type": "string", "enum": ["up", "down"]}, "limit": {"type": "integer"}}),
    _fn("alerts", "Price alerts of the last few days (big moves, unusual moves, heavy volume, 52-week highs / lows, "
                  "new results).", {"days": {"type": "integer"}}),
    _fn("ideas", "The ideas tracker: open new ideas, the recurring list, or closed ones, with stage, analysts and "
                 "the last update.", {"which": {"type": "string", "enum": ["open", "recurring", "closed", "all"]},
                                      "person": {"type": "string", "description": "first name, to filter"}}),
    _fn("follow_ups", "Open follow-up tasks, for everyone or one person.",
        {"person": {"type": "string", "description": "first name, or 'me'; blank = everyone"}}),
    _fn("spend", "Field-trip spend: total, per idea, per heading, recent trips (admins only).",
        {"period": {"type": "string", "enum": ["this year", "this quarter", "last quarter", "last year", "all time"]},
         "idea": {"type": "string"}}),
    _fn("contacts", "Contact cards matching a name, company, city, sector or idea, with the last meeting.",
        {"query": {"type": "string"}}, ["query"]),
    _fn("vehicle_registrations", "Vahan vehicle registrations, all India, read at 6 am daily (close to retail "
                                 "sales): the latest day, week (Mon-Sun) or full month, against the one before and a "
                                 "week / 4 weeks / a year before; a segment's total and top makers, or one maker's "
                                 "figures and trend. EV two-wheelers come split into scooters and motorcycles.",
        {"name": {"type": "string", "description": "maker or company, e.g. Ather, Hero, Escorts; blank = segment"},
         "segment": {"type": "string", "enum": ["all", "2w", "3w", "pv", "cv", "tractor"]},
         "ev_only": {"type": "boolean"},
         "period": {"type": "string", "enum": ["day", "week", "month"]}}),
    _fn("events", "Upcoming expos and events in India, with who's going.",
        {"days_ahead": {"type": "integer"}, "team_only": {"type": "boolean",
                                                          "description": "only shortlisted / attending"}}),
]
RUN = {"company": t_company, "news": t_news, "movers": t_movers, "alerts": t_alerts, "ideas": t_ideas,
       "follow_ups": t_follow_ups, "spend": t_spend, "contacts": t_contacts, "events": t_events,
       "vehicle_registrations": t_vahan}
LEVEL_OF = {"lookup": "fast", "analysis": "balanced", "deep": "deep"}


def run_tool(db, asker: User, name: str, raw_args: str) -> str:
    try:
        args = json.loads(raw_args or "{}")
        fn = RUN.get(name)
        out = fn(db, asker, **{k: v for k, v in args.items() if v not in (None, "")}) if fn else {
            "error": f"no tool {name}"}
    except Exception as e:
        log.exception("tool %s failed", name)
        out = {"error": f"{type(e).__name__}: {e}"[:200]}
    return json.dumps(out, default=str, ensure_ascii=False)[:15000]


def _answer_prompt(asker: User) -> str:
    return f"""You are NiaTech, the WhatsApp assistant of Niveshaay's scuttlebutt team: field research on Indian \
companies for an investment advisor. Team: Rohit (admin), Diya, Mohit, Hardik; use first names only.
Now: {now():%A %d %B %Y, %H:%M} (India time). {_first(asker)} is asking{" (admin)" if asker.is_admin else ""}.

Answer from the portal's data through the tools; never make up a number, date or name. If the portal doesn't have \
it, say so in a line. When you analyse, keep what the data shows apart from your reading of it.
Never discuss anyone's pay or payouts.
Write for WhatsApp: short lines, *bold* for company names and headers, • for bullets, no tables, no # headings, no \
links. Up to about 12 lines unless the question needs more. Money in ₹ with Indian grouping (₹1,24,500); company \
figures in ₹ crore; dates like 18 Nov."""


def answer(db, question: str, asker: User, level: str = "lookup") -> str | None:
    """A reply to a question, or None when the brain is off / over budget / failing."""
    lv = LEVEL_OF.get(level, "balanced")
    msgs = [{"role": "system", "content": _answer_prompt(asker)}, {"role": "user", "content": question[:4000]}]
    for _ in range(6):
        r = llm.chat("answer", msgs, tools=TOOLS, level=lv)
        if r is None:
            return None
        lv = r.level  # the rest of the conversation stays on the level that answered
        if not r.tool_calls:
            return r.text.strip() or None
        msgs.append(r.message)
        for tc in r.tool_calls:
            f = tc.get("function") or {}
            msgs.append({"role": "tool", "tool_call_id": tc.get("id"),
                         "content": run_tool(db, asker, f.get("name") or "", f.get("arguments") or "{}")})
    r = llm.chat("answer", msgs, tools=TOOLS, level=lv, tool_choice="none", escalate=False)
    return (r.text.strip() or None) if r else None


# ---------------------------------------------------------------- news

REVIEW = {
    "type": "object", "additionalProperties": False, "required": ["items"],
    "properties": {"items": {"type": "array", "items": {
        "type": "object", "additionalProperties": False, "required": ["id", "keep", "why"],
        "properties": {"id": {"type": "integer"}, "keep": {"type": "boolean"}, "why": {"type": "string"}}}}},
}
REVIEW_PROMPT = """You screen news headlines for buy-side equity analysts in India who track the companies below.
For each headline decide keep: true only if it is really about the named company / its brand / its peer (for a \
"sector" item: a government or regulator move in India affecting that sector) AND an investor would want to know it: \
results, orders, capacity, launches, stores, management, funding, deals, pricing, policy, legal or other risks, \
demand signals. keep: false for a different company or meaning with the same name, share-price chatter, "stocks to \
watch" lists, price targets, technical analysis, sponsored or promotional pieces, listicles.
why: for kept items, at most 14 words on what it means for the company (no repeating the headline); else ""."""


def review_news(limit: int = 200) -> int:
    """Check new headlines not yet looked at (last 3 days), 40 to a call. Returns how many were checked."""
    from .db import session_scope
    done = 0
    with session_scope() as db:
        if not llm.enabled(db):
            return 0
        rows = db.scalars(select(NewsItem).options(selectinload(NewsItem.company)).where(
            NewsItem.ai_keep.is_(None), NewsItem.created_at >= now() - timedelta(days=3))
                          .order_by(NewsItem.id).limit(limit)).all()
        projects = {p.company_id: p for p in db.scalars(select(Project).where(Project.section == "ideas",
                                                                              Project.company_id.is_not(None)))}
        for i in range(0, len(rows), 40):
            batch = rows[i:i + 40]
            lines = []
            for n in batch:
                c = n.company
                p = projects.get(c.id) if c else None
                what = "; ".join(x for x in ((c.industry if c else None), (p.about if p else None)) if x)
                lines.append(f"id {n.id} | company: {c.name if c else n.subject}{f' ({what})' if what else ''} | "
                             f"{n.kind}{': ' + n.subject if n.kind in ('brand', 'peer', 'sector') else ''} | "
                             f"{n.title} | {n.source or ''}")
            r = llm.chat("news_review", [{"role": "system", "content": REVIEW_PROMPT},
                                         {"role": "user", "content": "\n".join(lines)}], schema=REVIEW,
                         check=lambda d: isinstance(d.get("items"), list) and len(d["items"]) > 0)
            if r is None:
                break
            verdict = {int(x["id"]): x for x in r.data["items"] if isinstance(x.get("id"), int)}
            for n in batch:
                v = verdict.get(n.id)
                if v is None:
                    continue
                n.ai_keep = bool(v.get("keep"))
                n.ai_note = (v.get("why") or "").strip()[:300] or None if n.ai_keep else None
                done += 1
            db.commit()
    return done


def welcome_text() -> str:
    return ("🧠 I can now understand messages in plain words and answer questions from the portal. Try:\n"
            "• _Diya, call the Acme dealer in Surat tomorrow afternoon_ (a task)\n"
            "• _my todo: Orion deck, expo list, call Hardik_ (your own to-dos)\n"
            "• _back from Surat for Acme: flight 6.5k, hotel 3200, cabs 800_ (logs the trip)\n"
            "• _add Brightline to the portal and allot it to me and Hardik_ (Rohit: I add it to the dashboard)\n"
            "• _@NiaTech how did Acme's last quarter look?_ or _who's going to expos this month?_\n"
            "In the group, tag me or reply to one of my messages for anything you want me to do; other messages are "
            "just the team talking. Direct messages to me always work.")
