"""Import the PE team's WhatsApp event feed (chat export: .zip, .txt or .md).

Each message looks like:
    🆕 NEW EVENT | 🔄 UPDATED EVENT
    <Event name>
    📅 dates   🏙️ City, Country   📍 venue   🏷️ Type · Sector
    <description>   💡 why it matters   🔗 link   📝 registration link
"""
import io
import logging
import re
import zipfile
from datetime import date
from pathlib import Path

from sqlalchemy import select

from . import config
from .events_fetch import event_key, exclude_keywords, match_exclusion
from .models import AuditLog, Event
from .utils import canonical_state, parse_date_range, state_from_city

log = logging.getLogger("sbportal.pe_events")

MSG_SPLIT = re.compile(r"^(?:\[\d{1,2}:\d{2}\]\s+\*\*.+?:\*\*\s*|\[\d{1,2}/\d{1,2}/\d{2,4},\s[^\]]+\]\s+[^:\n]+:\s*)", re.M)
EMOJI = {"📅": "dates", "🏙": "city", "📍": "venue", "🏷": "tags", "💡": "insight", "🔗": "url", "📝": "register"}


def _type_of(t: str) -> str:
    t = t.lower()
    if re.search(r"broker", t):
        return "Broker conference"
    if re.search(r"conference|summit|forum|congress|conclave|symposium|meet", t):
        return "Conference / Summit"
    if re.search(r"expo|fair|exhibition|show", t):
        return "Expo / Trade fair"
    return "Other"


def parse_chat(text: str) -> list[dict]:
    events = []
    for msg in MSG_SPLIT.split(text):
        # WhatsApp bold markers (*Name*) arrive raw from the live API
        lines = [l.replace("*", "").rstrip() for l in msg.strip().splitlines()]
        if not lines or "EVENT" not in lines[0].upper():
            continue
        kind = "updated" if "UPDATED" in lines[0].upper() else "new"
        body = [l for l in lines[1:]]
        name = next((l.strip() for l in body if l.strip()), None)
        if not name:
            continue
        ev = {"name": name, "kind": kind, "description": []}
        after_name = False
        for l in body:
            s = l.strip()
            if not s or s.startswith(("##", "---")):  # date headings / separators of the .md export
                continue
            if not after_name:
                after_name = s == name
                continue
            key = next((v for k, v in EMOJI.items() if s.startswith(k)), None)
            if key:
                val = re.sub(r"^\S+\s*", "", s).strip()
                if val and val.lower() not in ("empty string", "n/a", "na", "-"):
                    ev[key] = val
            elif "insight" not in ev:
                ev["description"].append(s)
        events.append(ev)
    return events


FOREIGN_CITIES = {  # a location line naming one of these, with no country after it, is not in India
    "singapore", "dubai", "abu dhabi", "sharjah", "doha", "riyadh", "jeddah", "muscat", "bahrain", "kuwait",
    "london", "paris", "frankfurt", "berlin", "munich", "milan", "amsterdam", "barcelona", "madrid", "istanbul",
    "hong kong", "shanghai", "beijing", "shenzhen", "guangzhou", "tokyo", "seoul", "bangkok", "kuala lumpur",
    "jakarta", "ho chi minh city", "hanoi", "manila", "colombo", "kathmandu", "dhaka", "new york", "las vegas",
    "chicago", "san francisco", "toronto", "sydney", "melbourne"}


def _fields(ev: dict) -> dict:
    city = country = None
    if ev.get("city"):
        parts = [p.strip() for p in ev["city"].split(",")]
        country = parts[-1] if len(parts) > 1 else "India"
        if parts[0].lower() in FOREIGN_CITIES:  # "Singapore" with no country after it
            country = parts[0]
        city = parts[0] if parts[0].lower() not in ("unknown", country.lower()) else None
        if city and re.match(r"(?i)india\b|unknown|tbc|tba|online|virtual", city):
            city = None
    start, end = parse_date_range(ev.get("dates"))
    ttype, _, sector = (ev.get("tags") or "").partition("·")
    desc = " ".join(ev.get("description") or [])
    if ev.get("insight"):
        desc = (desc + "\n\nWhy it matters: " + ev["insight"]).strip()
    return {
        "name": ev["name"][:300], "start_date": start, "end_date": end or start, "date_text": ev.get("dates"),
        "city": city, "country": country, "state": canonical_state(city) or state_from_city(city) if country == "India" else None,
        "venue": ev.get("venue"), "industry": sector.strip() or None, "event_type": _type_of(ttype or ev["name"]),
        "url": ev.get("url"), "register_url": ev.get("register"), "description": desc or None,
    }


def _edited_by_person(db, e: Event) -> bool:
    """True if someone on the team saved this event's edit form; their edits always win over the feed."""
    return db.scalar(select(AuditLog.id).where(AuditLog.entity == "event", AuditLog.entity_id == e.id,
                                               AuditLog.action == "update", AuditLog.summary == e.name).limit(1)) is not None


# Words that say nothing about which event it is; left out when comparing two names
GENERIC = set("""india indian international national global world asia south north east west northern southern
eastern western region regional expo expos exhibition exhibitions summit conference conferences congress forum
fair trade show shows event events edition the of and on for in at with x co located colocated annual meet
conclave convention week new delhi mumbai""".split())
CITY_ALIASES = {"bangalore": "bengaluru", "gurgaon": "gurugram", "bombay": "mumbai", "madras": "chennai",
                "calcutta": "kolkata", "new delhi": "delhi", "greater noida": "noida", "navi mumbai": "mumbai"}


def _tokens(name: str) -> set[str]:
    words = re.findall(r"[a-z0-9]+", name.lower())
    return {w for w in words if w not in GENERIC and not re.fullmatch(r"(19|20)\d\d|\d+(st|nd|rd|th)?", w)}


def _city(c: str | None) -> str:
    c = (c or "").strip().lower()
    return CITY_ALIASES.get(c, c)


def _same_event(db, f: dict) -> Event | None:
    """Same start date, same city, and the distinctive words of one name are mostly in the other."""
    if not f["start_date"]:
        return None

    def variants(name):  # full name, and the name without its (bracketed) long form / tagline
        short = re.split(r"\s+[|—–]\s+", re.sub(r"\(.*?\)", " ", name))[0]
        return [t for t in (_tokens(name), _tokens(short)) if t]

    mine = variants(f["name"])
    if not mine:
        return None
    for e in db.scalars(select(Event).where(Event.start_date == f["start_date"])):
        if f["city"] and e.city and _city(f["city"]) != _city(e.city):
            continue
        for a in mine:
            for b in variants(e.name):
                if len(a & b) / min(len(a), len(b)) >= 0.6:
                    return e
    return None


def import_chat_text(db, text: str, source: str = "PE team WhatsApp") -> dict:
    return import_parsed(db, parse_chat(text), source)


def import_parsed(db, parsed: list[dict], source: str = "PE team WhatsApp") -> dict:
    stats = {"new": 0, "updated": 0, "hidden": 0, "outside India": 0, "past": 0}
    kws = exclude_keywords(db)
    today = date.today()
    for ev in parsed:
        f = _fields(ev)
        if (f["country"] or "India") != "India":  # the team only tracks events in India
            stats["outside India"] += 1
            continue
        key = event_key(f["name"], f["start_date"])
        existing = db.scalar(select(Event).where(Event.source_key == key))
        if existing is None:
            existing = db.scalar(select(Event).where(Event.name == f["name"]))
        exact = existing is not None
        if existing is None:
            existing = _same_event(db, f)  # same expo posted under another name: enrich, never rename
        if existing is None and (f["end_date"] or f["start_date"] or today) < today:
            stats["past"] += 1  # already over; not worth adding
            continue
        if existing:
            overwrite = exact and ev["kind"] == "updated" and not _edited_by_person(db, existing)
            for k, v in f.items():
                if v and (overwrite or not getattr(existing, k)):
                    setattr(existing, k, v)
            stats["updated"] += 1
            continue
        hit = match_exclusion(f["name"], kws)
        db.add(Event(**f, source=source, source_key=key, status="Auto-hidden" if hit else "To review",
                     hidden_reason=f"keyword: {hit}" if hit else None))
        db.flush()
        stats["hidden" if hit else "new"] += 1
    return stats


def read_export(data: bytes, filename: str) -> str:
    """Accept the WhatsApp .zip export or the .txt/.md inside it."""
    if filename.lower().endswith(".zip"):
        with zipfile.ZipFile(io.BytesIO(data)) as z:
            names = [n for n in z.namelist() if n.lower().endswith((".txt", ".md"))]
            names.sort(key=lambda n: (not n.lower().endswith(".md"), n))  # .md is cleaner when present
            if not names:
                raise ValueError("No chat .txt/.md file inside the zip.")
            return z.read(names[0]).decode("utf-8", errors="replace")
    return data.decode("utf-8", errors="replace")


def import_pe_zip_if_present(db) -> str:
    path = Path(config.BASE_DIR) / "PE.zip"
    if not path.exists():
        return "No PE.zip found"
    stats = import_chat_text(db, read_export(path.read_bytes(), path.name))
    return f"PE WhatsApp events: {stats['new']} new, {stats['updated']} updated, {stats['hidden']} auto-hidden"
