"""Read a follow-up out of a WhatsApp message.

    "Diya make a deck for Acme and pitch it to me by tomorrow evening"
        -> for Diya, "Make a deck for Acme and pitch it to me by tomorrow evening", due tomorrow at office close

Plain rules: a teammate's name (or an @mention) plus either a deadline or an action word makes a task. The AI
brain (agent.understand) reads messages first; these rules take over when it's off, over its budget or unsure.
NiaTech replies with what it understood, so a misread is easy to spot and fix in the portal.
"""
import re
from dataclasses import dataclass, field
from datetime import date, datetime, time, timedelta

WEEKDAYS = {"monday": 0, "mon": 0, "tuesday": 1, "tue": 1, "tues": 1, "wednesday": 2, "wed": 2, "thursday": 3,
            "thu": 3, "thur": 3, "thurs": 3, "friday": 4, "fri": 4, "saturday": 5, "sat": 5, "sunday": 6, "sun": 6}
MONTHS = {m: i + 1 for i, m in enumerate(["jan", "feb", "mar", "apr", "may", "jun", "jul", "aug", "sep", "oct", "nov", "dec"])}
_MON = r"(jan|feb|mar|apr|may|jun|jul|aug|sep|sept|oct|nov|dec)[a-z]*\.?"

ACTION = re.compile(
    r"\b(make|prepare|prep|send|share|call|pitch|check|update|complete|finish|do|write|create|schedule|follow ?up|"
    r"visit|meet|arrange|review|find|get|submit|research|build|set ?up|book|plan|connect|talk|speak|collect|compile|"
    r"draft|mail|email|ping|ask|confirm|reach out|look into|map|list|track|analy[sz]e|read|summari[sz]e|present|"
    r"fix|add|upload|download|coordinate|organi[sz]e|attend|register|contact|remind|close|start|work on|dig|"
    r"put together|figure out|go through|note|deck|report|model)\b", re.I)
NOT_TASK = re.compile(r"^\s*(ok(ay)?|thanks?|thank you|thx|noted|sure|great|good|nice|done|cool|haha|lol|yes|no|"
                      r"hi|hello|hey|good morning|gm)\b[\s!.,]*$", re.I)
DONE = re.compile(r"^\s*(?:#?(\d+)\s*)?(done|completed?|finished|closed?|ho ?gaya|sent|submitted|shared)\b"
                  r"(?:\s*#?(\d+))?", re.I)
CANCEL = re.compile(r"^\s*(cancel|drop|remove)\s*(?:task)?\s*#?(\d+)", re.I)


@dataclass
class ParsedTask:
    assignee_ids: list[int]
    title: str
    due_at: datetime | None
    due_phrase: str | None = None
    notes: list[str] = field(default_factory=list)
    remind_times: list[time] = field(default_factory=list)  # "remind me at 11 and 4pm"
    remind_from: date | None = None
    repeat_daily: bool = False  # "every day / twice a day / till I say it's done"
    private: bool = False  # the sender's own reminder: goes to them, not the group


# "remind me twice a day, tomorrow 11 and 4pm till I say it's done"
_REPEAT = re.compile(r"\b(twice|thrice|\d\s*times)\s+(a|per|every)\s+day\b|\bevery\s*day\b|\beveryday\b|\bdaily\b|"
                     r"\bevery\s+(morning|evening|afternoon)\b|\b(till|until)\b[^.]*\b(done|finish\w*|complete\w*)\b",
                     re.I)
_FREQ_DEFAULTS = {"twice": [time(11, 0), time(16, 0)], "thrice": [time(10, 30), time(13, 30), time(16, 30)],
                  "morning": [time(10, 0)], "afternoon": [time(14, 30)], "evening": [time(17, 30)]}


def _clock(h: int, mi: int, ampm: str | None) -> time | None:
    if ampm == "pm" and h < 12:
        h += 12
    elif ampm == "am" and h == 12:
        h = 0
    elif not ampm:
        h = h + 12 if 1 <= h <= 7 else h  # "11 and 4": 11 am, 4 pm
    return time(h, mi) if h < 24 and mi < 60 else None


def _every_hours(clause: str) -> list[time] | None:
    """'every 2 hours starting from 11am till 8pm' -> 11, 13, 15, 17, 19 (default window 10 am to 6 pm)."""
    m = re.search(r"\bevery\s*(\d{1,2})\s*(hours?|hrs?|h)\b", clause)
    if not m:
        return None
    step = max(1, min(6, int(m.group(1))))
    a = re.search(r"\b(?:from|starting(?:\s+from)?|start(?:ing)?\s+at)\s+(\d{1,2})(?:[:.](\d{2}))?\s*(am|pm)?", clause)
    b = re.search(r"\b(?:till|until|upto|up to|to)\s+(\d{1,2})(?:[:.](\d{2}))?\s*(am|pm)\b", clause)
    start = _clock(int(a.group(1)), int(a.group(2) or 0), a.group(3)) if a else time(10, 0)
    end = _clock(int(b.group(1)), int(b.group(2) or 0), b.group(3)) if b else time(18, 0)
    out, h = [], start.hour * 60 + start.minute
    while h < end.hour * 60 + end.minute and h < 24 * 60:
        out.append(time(h // 60, h % 60))
        h += step * 60
    return out or [start]


def parse_schedule(text: str, now: datetime) -> tuple[list[time], date, bool] | None:
    """Reminder times asked for in the message: (times, first day, repeat daily until done), or None."""
    low = " " + text.lower().replace("’", "'") + " "
    m = re.search(r"\bremind\w*\b|\b(twice|thrice|\d\s*times)\s+(a|per|every)\s+day\b|\bevery\s*day\b|\bdaily\b|"
                  r"\bevery\s*\d{1,2}\s*(hours?|hrs?|h)\b", low)
    if not m:
        return None
    clause = low[m.start():]
    repeat = bool(_REPEAT.search(clause))
    hourly = _every_hours(clause)
    if hourly:
        today = now.date()
        on_day = re.search(r"\b(tomorrow|tmrw?|tmr|today)\b", low)
        start = today + timedelta(days=1) if on_day and on_day.group(1) != "today" else today
        if not on_day and all(datetime.combine(today, t) <= now for t in hourly):
            start = today + timedelta(days=1)
        # every few hours on a named day ("tomorrow, till 8pm") is for that day; otherwise daily until done
        return hourly, start, repeat and not on_day
    times: list[time] = []
    # "11 and 4pm", "11am, 2pm and 5pm", "at 10:30", "11and 4pm" (a missing space is fine)
    for tm in re.finditer(r"(?<![\d.])(\d{1,2})(?:[:.](\d{2}))?\s*(am|pm)?(?=\s*(and|&|,|am|pm|\s|$|o'?clock|\.|till|until))",
                          clause):
        before = clause[max(0, tm.start() - 12):tm.start()]
        after = clause[tm.end():tm.end() + 12]
        if re.search(r"(times|every|in)\s*$", before) or re.match(r"\s*(times|days?|hours?|mins?|minutes?|x\b)", after):
            continue  # "2 times a day", "every 2 hours", "in 3 days"
        t = _clock(int(tm.group(1)), int(tm.group(2) or 0), tm.group(3))
        if t and t not in times:
            times.append(t)
    if not times:
        f = re.search(r"\b(twice|thrice|morning|afternoon|evening)\b", clause)
        if f:
            times = list(_FREQ_DEFAULTS[f.group(1)])
        elif repeat:
            times = [time(11, 0)]
        else:
            return None
    times.sort()
    today = now.date()
    if re.search(r"\bday after (tomorrow|tmrw?)\b", low):
        start = today + timedelta(days=2)
    elif re.search(r"\b(tomorrow|tmrw?|tmr|kal)\b", low):
        start = today + timedelta(days=1)
    else:
        start = today if any(datetime.combine(today, t) > now for t in times) else today + timedelta(days=1)
    return times, start, repeat


def _next_weekday(d: date, wd: int, strictly_after: bool = True) -> date:
    days = (wd - d.weekday()) % 7
    if days == 0 and strictly_after:
        days = 7
    return d + timedelta(days=days)


def parse_due(text: str, now: datetime, office_end: time) -> tuple[datetime | None, str | None]:
    """Deadline in the message, or (None, None). A date without a time means office close that day."""
    t = " " + text.lower().replace("’", "'") + " "
    today = now.date()
    day: date | None = None
    at: time | None = None
    phrases: list[str] = []
    spans: list[tuple[int, int]] = []

    def found(m):
        phrases.append(m.group(0).strip())
        spans.append(m.span())

    # ---- relative hours / minutes: "in 2 hours"
    m = re.search(r"\bin (\d{1,2}) ?(hours?|hrs?|h)\b", t)
    if m:
        found(m)
        due = now + timedelta(hours=int(m.group(1)))
        return due.replace(second=0, microsecond=0), " ".join(phrases)
    m = re.search(r"\bin (\d{1,3}) ?(minutes?|mins?)\b", t)
    if m:
        found(m)
        due = now + timedelta(minutes=int(m.group(1)))
        return due.replace(second=0, microsecond=0), " ".join(phrases)

    # ---- the day
    if (m := re.search(r"\bday after (tomorrow|tmrw?|tmr)\b|\bparso\b", t)):
        day = today + timedelta(days=2); found(m)
    elif (m := re.search(r"\b(tomorrow|tmrw?|tmr|tomorow|tommorow|kal)\b", t)):
        day = today + timedelta(days=1); found(m)
    elif (m := re.search(r"\b(today|tonight|eod|end of (the )?day|aaj|asap|right away|immediately|right now|abhi|"
                         r"before (leaving|you leave|she leaves|he leaves|going home|you go|she goes|he goes|"
                         r"logging off|wrapping up))\b|(?<!for )\bnow\b", t)):
        day = today; found(m)
    elif (m := re.search(r"\bin (\d{1,2}) ?days?\b", t)):
        day = today + timedelta(days=int(m.group(1))); found(m)
    elif (m := re.search(r"\b(this week|end of (the )?week|eow|weekend)\b", t)):
        day = _next_weekday(today, 4, strictly_after=False); found(m)
        if day < today:
            day = today
    elif (m := re.search(r"\bnext week\b", t)):
        day = _next_weekday(today, 0); found(m)
    elif (m := re.search(r"\bnext (monday|tuesday|wednesday|thursday|friday|saturday|sunday|mon|tue|wed|thu|fri|sat|sun)\b", t)):
        base = _next_weekday(today, WEEKDAYS[m.group(1)])
        day = base if (base - today).days > 2 else base + timedelta(days=7); found(m)
    elif (m := re.search(r"\b(?:by|on|before|till|until|this|coming)?\s*(monday|tuesday|wednesday|thursday|friday|saturday|sunday|"
                         r"tues|thurs|thur)\b", t)):
        day = _next_weekday(today, WEEKDAYS[m.group(1)]); found(m)
    elif (m := re.search(rf"\b(\d{{1,2}})(st|nd|rd|th)?\s*(of\s+)?{_MON}(?:\s*(\d{{4}}))?", t)):
        mon = MONTHS[m.group(4)[:3]]
        year = int(m.group(5)) if m.group(5) else today.year
        try:
            day = date(year, mon, int(m.group(1)))
            if not m.group(5) and day < today:
                day = date(year + 1, mon, int(m.group(1)))
            found(m)
        except ValueError:
            day = None
    elif (m := re.search(rf"\b{_MON}\s*(\d{{1,2}})(st|nd|rd|th)?\b", t)):
        mon = MONTHS[m.group(1)[:3]]
        try:
            day = date(today.year, mon, int(m.group(2)))
            if day < today:
                day = date(today.year + 1, mon, int(m.group(2)))
            found(m)
        except ValueError:
            day = None
    elif (m := re.search(r"\b(\d{1,2})[/.\-](\d{1,2})(?:[/.\-](\d{2,4}))?\b", t)):
        d_, mo = int(m.group(1)), int(m.group(2))
        y = int(m.group(3)) if m.group(3) else today.year
        y = y + 2000 if y < 100 else y
        try:
            day = date(y, mo, d_)
            if not m.group(3) and day < today:
                day = date(y + 1, mo, d_)
            found(m)
        except ValueError:
            day = None
    elif (m := re.search(r"\b(?:by|on|before|till|until)\s+(the\s+)?(\d{1,2})(st|nd|rd|th)\b", t)):
        n = int(m.group(2))
        try:
            day = date(today.year, today.month, n)
            if day < today:
                nm = date(today.year + (today.month == 12), today.month % 12 + 1, 1)
                day = date(nm.year, nm.month, n)
            found(m)
        except ValueError:
            day = None

    # ---- the time (the date's own text is blanked first, so "20.11" isn't also read as 8:11 pm)
    for a, b in spans:
        t = t[:a] + " " * (b - a) + t[b:]
    m = (re.search(r"\b(\d{1,2}):(\d{2})\s*(am|pm)?\b", t)
         or re.search(r"\b(?:by|at|before|till|until|around)\s+(\d{1,2})\.(\d{2})\s*(am|pm)?\b", t)
         or re.search(r"\b(\d{1,2})\.(\d{2})\s*(am|pm)\b", t))  # "2.50 cr" is money, "by 5.30" is a time
    if m:
        h, mi = int(m.group(1)), int(m.group(2))
        if m.group(3) == "pm" and h < 12:
            h += 12
        elif m.group(3) == "am" and h == 12:
            h = 0
        elif not m.group(3) and 1 <= h <= 7:
            h += 12  # "by 5:30" in office talk means the evening
        if h < 24 and mi < 60:
            at = time(h, mi); found(m)
    elif (m := re.search(r"\b(\d{1,2})\s*(am|pm)\b", t)):
        h = int(m.group(1)) % 12 + (12 if m.group(2) == "pm" else 0)
        at = time(h, 0); found(m)
    elif (m := re.search(r"\b(?:by|at|before|till|until)\s+(\d{1,2})\b(?!\s*(st|nd|rd|th|[/.\-]|%|days?|hours?|"
                         r"mins?|lakhs?|crores?|cr|k|companies|stores|people|units))", t)):
        h = int(m.group(1))
        if 1 <= h <= 12:
            at = time(h + 12 if h <= 7 else h, 0); found(m)
    if at is None:
        if (m := re.search(r"\bmorning\b", t)):
            at = time(11, 0); found(m)
        elif (m := re.search(r"\b(noon|midday)\b", t)):
            at = time(12, 0); found(m)
        elif (m := re.search(r"\blunch\b", t)):
            at = time(13, 30); found(m)
        elif (m := re.search(r"\bafternoon\b", t)):
            at = time(15, 0); found(m)
        elif (m := re.search(r"\b(evening|eod|end of (the )?day|close of (the )?day|cob|tonight|night|"
                             r"before (leaving|you leave|she leaves|he leaves|going home|logging off|wrapping up))\b", t)):
            at = office_end; found(m)
        elif re.search(r"\b(asap|right away|immediately|right now|abhi)\b|(?<!for )\bnow\b", t):
            at = (now + timedelta(hours=1)).time().replace(second=0, microsecond=0)

    if day is None and at is None:
        return None, None
    if day is None:
        day = today if datetime.combine(today, at) > now else today + timedelta(days=1)
    if at is None:
        at = office_end
    due = datetime.combine(day, at)
    if due <= now:  # "before leaving" written after office hours: give it an hour
        due = (now + timedelta(hours=1)).replace(second=0, microsecond=0)
    return due, " ".join(dict.fromkeys(phrases)) or None


def clean_title(text: str, names: list[str], sender: str | None = None, assignee_is_sender: bool = False) -> str:
    """Turn the message into the instruction itself, as the reminder to the person should read:
        "Hello, can you ask diya to discuss acme now before leaving" -> "Discuss acme now before leaving"
        "Diya make a deck and pitch it to me by tomorrow"              -> "Make a deck and pitch it to Rohit by tomorrow"
    """
    s = re.sub(r"@\d{6,}", " ", text).strip()

    def bracket(m):  # "(for this I need a reminder every 2 hours … till 8pm, to make questions for the call)"
        inner = m.group(1)
        if not re.search(r"(?i)remind|every\s*\d|till|until", inner):
            return m.group(0)
        tail = re.split(r"(?i)\d{1,2}(?:[:.]\d{2})?\s*(?:am|pm)\b|\bdone\b", inner)[-1]
        tail = re.sub(r"(?i)^[\s,.:-]*(meet|me|and|then|so)?\s*(to\s+)?", "", tail).strip(" ,.")
        return f" - {tail}" if len(tail.split()) >= 3 else ""
    s = re.sub(r"\(([^)]*)\)?", bracket, s).strip()
    alt = "|".join(re.escape(n) for n in sorted(names, key=len, reverse=True)) or "(?!x)x"
    who = rf"(?:(?:{alt})\s*(?:,|&|and|/|\+)?\s*)+"
    clock = r"\d{1,2}(?:[:.]\d{2})?\s*(?:am|pm)?"
    # 1. peel the front, in any order: "Hello, | can you | ask Diya to | ...", "Reminder for me to", "remind me tomorrow
    #    at 11 to", "add to my todo list:"
    lead = [
        r"(hey|hi|hello|dear|good (morning|afternoon|evening))\b(\s+nia\s*tech|\s+nia|\s+bot)?[\s,!.:-]*",
        r"(a\s+)?(reminder|remind me|note|todo|to-do|to do)\b\s*(for me|to me|for myself)?\s*[:\-,]?\s*",
        r"(please\s+)?(add|put|save)\s+(this\s+|it\s+)?(to|in|on|into)\s+(my\s+)?(todo|to-?do|to do|task)s?(\s+list)?"
        r"\s*[:\-,]?\s*",
        r"for\s+(me|myself)\s+",
        r"(please|pls|plz|kindly)\s+",
        r"(can|could|would|will)\s+(you|u)\s+(please\s+|pls\s+)?",
        rf"(ask|tell|remind|inform|ping|message|get|have|let)\s+{who}(to\s+|that\s+)?",
        r"(make sure|ensure)\s+(that\s+)?" + rf"(?:{who})?",
        rf"{who}[:,\-–]?\s*",
        r"(every\s+)?(twice|thrice|\d\s*times)\s+(a|per|every)\s+day\s*,?\s*",
        r"(every\s*day|daily|every\s+(morning|evening|afternoon)|every\s*\d{1,2}\s*(hours?|hrs?|h))\s*,?\s*",
        r"(day after tomorrow|tomorrow|tmrw|today|tonight)\s*,?\s*",
        rf"(at|by|around)\s+{clock}(\s*(and|&|,)\s*{clock})*\s*,?\s*",
        r"(she|he|they)\s+(needs?|has|have|should|must)\s+to\s+",
        r"(needs?|has|have|should|must)\s+to\s+",
        r"to\s+(?=[a-z])",
    ]
    for _ in range(6):
        before = s
        for rx in lead:
            s = re.sub(rf"^\s*{rx}", "", s, flags=re.I)
        if s == before:
            break
    # 2. instructions to NiaTech at the end aren't part of the task: "…, add to my todo list and remind me twice a day,
    #    tomorrow 11 and 4pm till the time I say it's done"
    for rx in (r"[,;.]?\s*(and\s+)?(please\s+)?(add|put|save)\s+(this\s+|it\s+)?(to|in|on|into)\s+(my|the|his|her|their)?"
               r"\s*(todo|to-?do|to do|task)s?(\s+list)?\b.*$",
               r"[,;.]?\s*(and\s+)?(please\s+)?remind\s+(me|him|her|them|us|[a-z]+)\b(?=.{0,40}\b(every|twice|thrice|"
               r"daily|tomorrow|today|till|until|at|morning|evening|\d))(?!\s+(about|of|that)\b).*$",
               r"[,;.]?\s*(and\s+)?(every\s+)?(twice|thrice|\d\s*times)\s+(a|per|every)\s+day\b.*$",
               r"[,;.]?\s*(till|until)\s+(the\s+time\s+)?(i|we|you|she|he|they)\s+(says?|tells?|confirms?|repl(y|ies))\b.*$"):
        m = re.search(rx, s, flags=re.I)
        if m and m.start() > 3:  # never cut the whole message
            s = s[:m.start()]
    s = re.sub(r"[\s,]*(please|pls|plz|thanks|thank you|thx)[\s.!]*$", "", s, flags=re.I)
    # "make sure Diya shares the deck" -> "share the deck" (the note is addressed to her)
    first = re.match(r"([A-Za-z]+)(.*)", s, re.S)
    if first and first.group(1).lower().endswith("s") and not ACTION.fullmatch(first.group(1)):
        w = first.group(1)
        for base in (w[:-2], w[:-1]) if w.lower().endswith("es") else (w[:-1],):
            if base and ACTION.fullmatch(base):
                s = base + first.group(2)
                break
    if sender and not assignee_is_sender:
        s = re.sub(r"\bme\b", sender, s, flags=re.I)
        s = re.sub(r"\bmy\b", f"{sender}'s", s, flags=re.I)
    s = re.sub(r"\s+", " ", s).strip(" ,.-–:?!")
    return s[:1].upper() + s[1:] if s else text.strip()


def parse_task(text: str, team: dict[str, int], sender_id: int | None, mentioned_ids: list[int],
               now: datetime, office_end: time, sender_name: str | None = None,
               force_private: bool = False) -> ParsedTask | None:
    """team: lower-case first name -> user id. Returns None when the message isn't a task.
    force_private: one item of the sender's own to-do list (may be a single word, e.g. 'Ultraviolette')."""
    if force_private and sender_id and text.strip():
        sched = parse_schedule(text, now)
        due, phrase = parse_due(text, now, office_end)
        p = ParsedTask(assignee_ids=[sender_id], title=clean_title(text, list(team), sender_name, True)[:500],
                       due_at=due, due_phrase=phrase, private=True)
        if sched:
            p.remind_times, p.remind_from, p.repeat_daily = sched
            p.due_at = None if p.repeat_daily else (due or datetime.combine(sched[1], sched[0][-1]))
        return p
    if not text or len(text.split()) < 3 or NOT_TASK.match(text) or DONE.match(text):
        return None
    low = text.lower()
    ids = list(dict.fromkeys(mentioned_ids))
    names_in = []
    for name, uid in team.items():
        if re.search(rf"(?<![a-z]){re.escape(name)}(?![a-z])", low):
            names_in.append(name)
            if uid not in ids:
                ids.append(uid)
    others = [i for i in ids if i != sender_id]
    self_reminder = (re.match(r"^\s*(remind me|reminder (for|to) me|note (to|for) (self|me)|me:|for me to)\b", low)
                     or (not others and re.search(r"\b(remind me|my (todo|to-?do|to do)( list)?|reminder for me)\b", low))
                     or (not others and re.match(r"^\s*(a\s+)?(reminder|todo|to-?do|note)\b", low)))
    if self_reminder and sender_id:
        ids = [sender_id]
    if not ids:
        return None
    # someone named only as the object ("send it to Mohit") isn't the doer if another name leads the message
    lead = re.match(r"^\s*(?:(hey|hi|hello|dear)\s+)?@?(\w+)", low)
    if lead and lead.group(2) in team and len(ids) > 1:
        tail_only = [team[n] for n in names_in if n != lead.group(2) and
                     re.search(rf"\b(to|with|from|for)\s+{re.escape(n)}\b", low)]
        ids = [i for i in ids if i not in tail_only] or ids
    sched = parse_schedule(text, now)
    due, phrase = parse_due(text, now, office_end)
    if sched:
        times, start, repeat = sched
        # repeating = no single deadline; one-off times = due when the message says, else at the last reminder
        due = None if repeat else (due or datetime.combine(start, times[-1]))
    if due is None and not sched and not ACTION.search(text):
        return None
    body = re.sub(r"^\s*(remind me( to\b)?|reminder:?|note to self:?|me:)\s*", "", text, flags=re.I)
    title = clean_title(body, list(team), sender_name, assignee_is_sender=ids == [sender_id])
    p = ParsedTask(assignee_ids=ids, title=title[:500], due_at=due, due_phrase=phrase,
                   private=bool(self_reminder) and ids == [sender_id])
    if sched:
        p.remind_times, p.remind_from, p.repeat_daily = sched
    return p


TODO_LIST = re.compile(r"^\s*(?:currently|currenlty|today|now)?\s*(?:my|mine)?\s*(?:to-?dos?|to do|todo list|"
                       r"to-?do list|tasks?(?: list)?|list)\s*(?:for (?:today|tomorrow|the day))?\s*(?:is|are|:|-|=)\s*",
                       re.I)


def split_todo_list(text: str) -> list[str] | None:
    """'My todo is A, B, call X at 8pm for EV, Tata EV guy (remind me every 2h), C' -> one item per comma.
    Commas inside brackets don't split, and 'for EV, Tata EV guy' stays one item (a piece that only names
    who/what the previous one is for)."""
    m = TODO_LIST.match(text or "")
    if not m:
        return None
    body = text[m.end():]
    parts, depth, cur = [], 0, ""
    for ch in body:
        depth += ch == "("
        depth -= ch == ")" and depth > 0
        if ch in ",;\n" and depth == 0:
            parts.append(cur)
            cur = ""
        else:
            cur += ch
    parts.append(cur)
    items: list[str] = []
    for p in (x.strip(" .") for x in parts):
        if not p:
            continue
        starts_with_verb = bool(ACTION.match(p)) or bool(re.match(r"(?i)(a |an |the )?(call|meeting|meet)\b", p))
        if items and not starts_with_verb and re.search(r"\b(for|with|of|and|from|to)\s+\S+$", items[-1]):
            items[-1] = f"{items[-1]}, {p}"
        elif re.match(r"(?i)^and\s+", p) and items:
            items.append(re.sub(r"(?i)^and\s+", "", p))
        else:
            items.append(p)
    return items if len(items) >= 2 else None


def parse_done(text: str) -> tuple[bool, int | None]:
    """'done', 'done #12', '#12 done', 'completed 12' -> (True, 12 or None)."""
    m = DONE.match(text or "")
    if not m:
        return False, None
    n = m.group(1) or m.group(3)
    rest = (text or "")[m.end():].strip()
    if len(rest.split()) > 6:  # "Sent the file to Mohit, he will check and revert by Friday" isn't a done-reply
        return False, None
    return True, int(n) if n else None


def parse_cancel(text: str) -> int | None:
    m = CANCEL.match(text or "")
    return int(m.group(2)) if m else None
