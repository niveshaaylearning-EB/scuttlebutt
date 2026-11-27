"""Excel importers: the team's existing workbooks + generic uploads from the portal."""
import json
import logging
import re
from collections import defaultdict
from datetime import date

import openpyxl
from sqlalchemy import func, select

from .models import Company, Contact, Event, Location, Meeting, Project, User
from .utils import (
    canonical_state, clean, extract_email, extract_pincode, guess_city, guess_state, looks_like_url,
    norm_key, normalize_phone, parse_date_range, phone_key, split_names, state_from_city, to_date,
)

log = logging.getLogger("sbportal.import")


# ------------------------------------------------------------------ shared helpers

def _rows(ws):
    for r in ws.iter_rows(values_only=True):
        yield list(r)


def _cell(row, i):
    return row[i] if i is not None and i < len(row) else None


def get_company(db, name: str, kind: str = "Company", industry: str | None = None, source: str | None = None,
                cache: dict | None = None, create: bool = True) -> Company | None:
    key = norm_key(re.sub(r"(?i)\b(ltd|limited|pvt|private)\b\.?", "", name))
    if cache is not None and key in cache:
        return cache[key]
    comp = None
    for c in db.scalars(select(Company).where(func.lower(Company.name).like(f"{name[:4].lower()}%"))):
        if norm_key(re.sub(r"(?i)\b(ltd|limited|pvt|private)\b\.?", "", c.name)) == key:
            comp = c
            break
    if comp is None and not create:
        return None
    if comp is None:
        comp = Company(name=name.strip(), kind=kind, industry=industry, source=source)
        db.add(comp)
        db.flush()
    elif industry and not comp.industry:
        comp.industry = industry
    if cache is not None:
        cache[key] = comp
    return comp


_user_cache: dict = {}


def get_user_by_name(db, name: str | None) -> User | None:
    """Match an analyst name from the sheets to a user; unknown names become history-only users."""
    if not name:
        return None
    n = name.strip()
    if not n or n.lower() in ("team", "all", "multiple"):
        return None
    k = n.lower()
    aliases = {"naksh": "nakshatra"}
    k = aliases.get(k, k)
    for u in db.scalars(select(User)):
        if u.username.lower() == k or u.full_name.lower() == k or u.full_name.lower().split()[0] == k:
            return u
    uname = re.sub(r"[^a-z0-9]", "", k)[:40] or "user"
    u = User(username=uname, full_name=n.title() if n.islower() else n, can_login=False,
             must_change_password=False)
    db.add(u)
    db.flush()
    return u


def _detect_header(rows: list[list], synonyms: dict[str, list[str]], scan: int = 6) -> tuple[int, dict]:
    """Find the header row and map field -> column index using synonym lists."""
    best = (-1, {})
    for ri, row in enumerate(rows[:scan]):
        labels = [norm_key(str(v)) if v is not None else "" for v in row]
        mapping = {}
        for field, syns in synonyms.items():
            keys = [norm_key(s) for s in syns]
            for ci, lab in enumerate(labels):
                if lab and lab in keys and ci not in mapping.values():
                    mapping[field] = ci
                    break
            if field not in mapping:
                for ci, lab in enumerate(labels):
                    if lab and any(k and lab.startswith(k) for k in keys) and ci not in mapping.values():
                        mapping[field] = ci
                        break
        if len(mapping) > len(best[1]):
            best = (ri, mapping)
    return best


# ------------------------------------------------------------------ Live Docs workbook -> projects

STATUS_MAP = {
    "wip": "In Field", "inprogress": "In Field", "ongoing": "In Field", "completed": "Concluded",
    "complete": "Concluded", "done": "Concluded", "pending": "Planned", "onhold": "On Hold", "hold": "On Hold",
    "dropped": "On Hold", "notstarted": "Planned",
}


def _research_type(company: str, link: str, note: str | None) -> str:
    t = f"{company} {link} {note or ''}".lower()
    if "scuttle" in t or "dealer" in t or "retail" in t:
        return "Scuttlebutt"
    if "1 page" in t or "1-page" in t or "one page" in t:
        return "1-Page Report"
    if re.search(r"conference|expo|summit|event|renewx", t):
        return "Event / Expo"
    if re.search(r"\bagm\b|plant visit", t):
        return "Plant Visit / AGM"
    if re.search(r"industry|sector|draft", t):
        return "Industry Study"
    if re.search(r"data|tracking|volume|price trend|sheet", t):
        return "Data / Tracking"
    return "Company Study"


def import_live_docs(db, path: str) -> dict:
    wb = openpyxl.load_workbook(path, data_only=True)
    stats = {"projects": 0, "links": 0, "ideas": 0}
    ws = wb["Mastersheet"]
    groups: dict = {}
    order = []
    for row in ws.iter_rows(min_row=2):
        vals = [c.value for c in row]
        company = clean(_cell(vals, 0))
        if not company:
            continue
        link_cell = row[2] if len(row) > 2 else None
        link_text = clean(link_cell.value) if link_cell is not None else None
        link_url = link_cell.hyperlink.target if (link_cell is not None and link_cell.hyperlink) else None
        if not link_url and looks_like_url(link_text):
            link_url = link_text
        start = to_date(_cell(vals, 3))
        assigned = clean(_cell(vals, 5))
        key = (norm_key(company), norm_key(assigned), start)
        if key not in groups:
            groups[key] = {"company": company, "industry": clean(_cell(vals, 1)), "start": start,
                           "progress": clean(_cell(vals, 4)), "assigned": assigned,
                           "end": to_date(_cell(vals, 6)), "notes": [], "links": []}
            order.append(key)
        g = groups[key]
        n = clean(_cell(vals, 7))
        if n and n not in g["notes"]:
            g["notes"].append(n)
        if link_text or link_url:
            g["links"].append((link_text or link_url, link_url))
        if not g["end"]:
            g["end"] = to_date(_cell(vals, 6))
    seen_company = defaultdict(int)
    already = {(norm_key(t), s) for t, s in db.execute(select(Project.title, Project.start_date))}
    for key in sorted(order, key=lambda k: groups[k]["start"] or date(1900, 1, 1)):
        g = groups[key]
        if (norm_key(g["company"]), g["start"]) in already:
            continue
        industry = g["industry"] if g["industry"] and g["industry"].lower() not in ("multiple",) else None
        status = STATUS_MAP.get(norm_key(g["progress"]), "Planned" if not g["progress"] else "In Field")
        if g["end"] and status == "In Field":
            status = "Concluded"
        seen_company[norm_key(g["company"])] += 1
        first_link = (g["links"][0][0] if g["links"] else "")
        p = Project(
            title=g["company"], industry=industry, research_type=_research_type(g["company"], first_link, " ".join(g["notes"])),
            idea_origin="Recurring" if seen_company[norm_key(g["company"])] > 1 else "New",
            status=status, start_date=g["start"], end_date=g["end"] if status == "Concluded" else None,
            objective="\n".join(g["notes"]) or None, legacy_assigned=g["assigned"], source="Live Docs: Mastersheet",
        )
        # The Mastersheet "Company" column often holds document titles, so only link to companies that exist
        p.company = get_company(db, re.sub(r"\s*\(.*?\)\s*", " ", g["company"]).strip(), create=False)
        for name in split_names(g["assigned"]):
            u = get_user_by_name(db, name)
            if u and u not in p.analysts:
                p.analysts.append(u)
        from .models import Document
        for text, url in g["links"]:
            p.documents.append(Document(title=text[:300], url=url, category="Legacy link"))
            stats["links"] += 1
        db.add(p)
        stats["projects"] += 1

    # Ideas pipeline -> Idea-stage projects
    if "Ideas Pipeline" in wb.sheetnames:
        section = None
        for vals in _rows(wb["Ideas Pipeline"]):
            a, b = clean(_cell(vals, 0)), clean(_cell(vals, 1))
            if not a:
                continue
            if b and b.lower().startswith("research stage"):
                section = a
                continue
            m = re.match(r"^(.*?)\s*\(([^)]*)\)\s*$", a)
            title, origin_note = (m.group(1), m.group(2)) if m else (a, None)
            title = title.strip(" ⁠⁠")
            if (norm_key(title), None) in already:
                continue
            is_theme = bool(section and "theme" in section.lower())
            p = Project(
                title=title, status="Idea", research_type="Theme" if is_theme else "Company Study",
                idea_origin="New", source="Live Docs: Ideas Pipeline",
                objective="\n".join(x for x in (
                    f"Pipeline section: {section}" if section else None,
                    f"Stage: {b}" if b else None,
                    f"Idea source: {origin_note}" if origin_note else None) if x) or None,
            )
            if not is_theme and section:
                comp = get_company(db, title, create=False)  # link only; never create name-only companies
                if comp is not None:
                    if "listed" in section.lower():
                        comp.listed = "Listed"
                    elif "private" in section.lower():
                        comp.listed = "Private"
                    p.company = comp
            db.add(p)
            stats["ideas"] += 1
    return stats


# ------------------------------------------------------------------ Comprehensive workbook

# sheet -> (column map, group kind, default location kind, industry label, fixed group name, ffill city)
LOCATION_SHEETS = {
    "Comprehensive SB Data": (dict(group=0, name=1, address=2, area=3, city=4, phone=5, links=[6, 7, 8, 9]),
                              "Company", "Contact point", None, None, True),
    "mokabara Database": (dict(group=0, name=1, address=2, area=3, city=4, phone=5, links=[6, 7, 8]),
                          "Company", "Store", "Luggage", None, False),
    "Khush ": (dict(group=0, name=1, address=2, area=3, city=4, phone=5, links=[6, 8, 9], email=7),
               "Industry group", "Contact point", None, None, True),
    "Disha": (dict(group=0, name=1, address=2, area=3, city=4, phone=5, email=6, links=[7, 8]),
              "Industry group", "Retailer", None, None, True),
    "Diya": (dict(group=1, name=None, address=2, area=3, city=4, phone=5, email=6, links=[7, 8]),
             "Company", "Dealer", None, None, False),
    "Crane Retailers - India": (dict(name=0, address=1, area=2, city=3, phone=4, links=[5, 6, 7], flag=8),
                                "Industry group", "Retailer", "Cranes", "Crane Industry", False),
    "Power Sec. Office-India": (dict(group=0, state=1, name=2, address=3, phone=4, area=5, city=6, links=[9],
                                     days=7, hours=8), "Industry group", "Office", "Power", None, False),
    "Pending": (dict(group=0, name=1, address=2, phone=3, area=4, city=5),
                "Industry group", "Contact point", None, None, False),
    "Paper": (dict(group=0, name=1, address=2, area=3, city=4, phone=5, emailnote=6, links=[7]),
              "Industry group", "Distributor", "Paper", None, True),
    "Real Estate": (dict(group=0, name=1, address=2, area=3, city=4, phone=5, email=6),
                    "Company", "Site", "Real Estate", None, True),
    "Water - Links": (dict(name=6, address=7, city=8, phone=9, email=10, links=[11]),
                      "Industry group", "Contact point", "Water", "Water Industry", False),
}

_HEADER_WORDS = {"name", "companyname", "contactpoint", "company", "distributorsaddress", "address", "pending",
                 "industry", "sector", "links"}


def _import_location_sheet(db, ws, spec, stats, company_cache):
    cmap, group_kind, loc_kind, industry, fixed_group, ffill_city = spec
    group = fixed_group
    city = None
    state = None
    existing = stats.setdefault("_existing", {
        (cid, norm_key(n)[:40], norm_key(a)[:30]): True
        for cid, n, a in db.execute(select(Location.company_id, Location.name, Location.address))
    })
    for vals in _rows(ws):
        g = clean(_cell(vals, cmap.get("group"))) if "group" in cmap else None
        name = clean(_cell(vals, cmap["name"])) if cmap.get("name") is not None else None
        address = clean(_cell(vals, cmap.get("address")))
        if norm_key(name) in _HEADER_WORDS or norm_key(g) in _HEADER_WORDS and norm_key(address) in _HEADER_WORDS:
            continue
        if g and not re.fullmatch(r"[\d.]+", g):
            if g != group:
                city = None
                state = None
            group = g.strip()
        if "state" in cmap and clean(_cell(vals, cmap["state"])):
            state = canonical_state(clean(_cell(vals, cmap["state"]))) or clean(_cell(vals, cmap["state"]))
        if not group or not (name or address):
            continue
        if name is None and address:  # "Diya" layout: dealer name is the first part of the address
            name = address.split(",")[0].split(" - ")[0][:120]
        c = clean(_cell(vals, cmap.get("city")))
        if c:
            city = c.strip()
        elif not ffill_city:
            city = None
        phone = normalize_phone(_cell(vals, cmap.get("phone")))
        if not phone and not address:
            continue  # no number and no location -> skip
        email = clean(_cell(vals, cmap.get("email")))
        email = extract_email(email) if email else None
        website, notes = None, []
        for li in cmap.get("links", []):
            v = clean(_cell(vals, li))
            if not v:
                continue
            if extract_email(v) and not email:
                email = extract_email(v)
            elif looks_like_url(v) and not website:
                website = v
            else:
                notes.append(v)
        en = clean(_cell(vals, cmap.get("emailnote")))
        if en:
            if extract_email(en):
                email = email or extract_email(en)
            else:
                notes.append(f"Call status: {en}")
        if "days" in cmap:
            d, h = clean(_cell(vals, cmap["days"])), clean(_cell(vals, cmap["hours"]))
            if d or h:
                notes.append(f"Working: {d or ''} {h or ''}".strip())
        flag = clean(_cell(vals, cmap.get("flag")))
        comp = get_company(db, group, kind=group_kind, industry=industry, source="Comprehensive Scuttlebutt Sheet",
                           cache=company_cache)
        dkey = (comp.id, norm_key(name)[:40], norm_key(address)[:30])
        if dkey in existing:
            stats["duplicates"] += 1
            continue
        city_final = city or guess_city(address)
        loc = Location(
            company=comp, name=name[:250], kind=loc_kind, address=address,
            area=clean(_cell(vals, cmap.get("area"))), city=city_final,
            state=state or guess_state(address, city_final), pincode=extract_pincode(address),
            phone=phone, email=email, website=website, notes="\n".join(notes) or None,
            contacted=(flag == "1"), source=f"Excel: {ws.title.strip()}",
        )
        db.add(loc)
        existing[dkey] = True
        stats["locations"] += 1


def import_comprehensive(db, path: str) -> dict:
    wb = openpyxl.load_workbook(path, data_only=True)
    stats = {"companies_hq": 0, "locations": 0, "duplicates": 0, "contacts": 0, "meetings": 0, "events": 0}
    cache: dict = {}

    # HQ list
    if "Co. and their H.Q. List" in wb.sheetnames:
        for vals in list(_rows(wb["Co. and their H.Q. List"]))[1:]:
            name = clean(_cell(vals, 0))
            if not name:
                continue
            if not (clean(_cell(vals, 1)) or clean(_cell(vals, 2)) or clean(_cell(vals, 3))):
                continue  # name only: no address, number or email -> nothing useful to show
            comp = get_company(db, name, source="Comprehensive Scuttlebutt Sheet: HQ list", cache=cache)
            comp.hq_address = comp.hq_address or clean(_cell(vals, 1))
            comp.phone = comp.phone or normalize_phone(_cell(vals, 2))
            comp.email = comp.email or extract_email(clean(_cell(vals, 3)))
            q = clean(_cell(vals, 4))
            link = clean(_cell(vals, 5))
            if link and not comp.website:
                comp.website = link
            if q:
                comp.notes = ((comp.notes or "") + f"\nQuestionnaire: {q}").strip()
            stats["companies_hq"] += 1

    for sheet, spec in LOCATION_SHEETS.items():
        if sheet in wb.sheetnames:
            _import_location_sheet(db, wb[sheet], spec, stats, cache)
            db.flush()

    if "Cards" in wb.sheetnames:
        _import_cards(db, wb["Cards"], stats)
    if "Sheet53" in wb.sheetnames:
        for vals in _rows(wb["Sheet53"]):
            org, who = clean(_cell(vals, 0)), clean(_cell(vals, 1))
            if not who:
                continue
            name, _, desig = who.partition(" - ")
            c = _add_contact(db, name=name, phone=_cell(vals, 3), email=clean(_cell(vals, 5)), organisation=org,
                             designation=clean(_cell(vals, 4)) or (desig or None), sector=clean(_cell(vals, 2)),
                             contact_type="Company Representative", source="Excel: Sheet53")
            if c:
                stats["contacts"] += 1
    if "Events & Expo" in wb.sheetnames:
        stats["events"] += _import_old_events(db, wb["Events & Expo"])
    stats.pop("_existing", None)
    return stats


def _add_contact(db, name, phone=None, **fields) -> Contact | None:
    name = clean(name)
    if not name:
        return None
    if not (normalize_phone(phone) or fields.get("email") or fields.get("address")):
        return None  # no way to reach them (often just a company name) -> skip
    pk = phone_key(phone)
    if pk:
        existing = db.scalar(select(Contact).where(Contact.phone_key == pk))
    else:  # no phone: treat same name + organisation as the same person
        existing = db.scalar(select(Contact).where(
            func.lower(Contact.name) == name.lower(),
            func.lower(func.coalesce(Contact.organisation, "")) == (fields.get("organisation") or "").lower()))
    if existing:
        for k, v in fields.items():
            if v and not getattr(existing, k, None):
                setattr(existing, k, v)
        return None
    c = Contact(name=name[:200], phone=normalize_phone(phone), phone_key=pk,
                **{k: v for k, v in fields.items() if v is not None})
    db.add(c)
    db.flush()
    return c


def _import_cards(db, ws, stats):
    rows = list(_rows(ws))
    year = None
    for r in rows[:2]:
        v = _cell(r, 0)
        if isinstance(v, (int, float)) and 2000 < v < 2100:
            year = int(v)
    where = sector = None
    for vals in rows:
        if norm_key(str(_cell(vals, 2) or "")) == "coname":
            continue
        w, s = clean(_cell(vals, 0)), clean(_cell(vals, 1))
        if w and not re.fullmatch(r"[\d.]+", w):
            where = w
        if s:
            sector = s
        org, poc = clean(_cell(vals, 2)), clean(_cell(vals, 3))
        if not (org or poc):
            continue
        phones_raw = normalize_phone(_cell(vals, 5)) or ""
        people = [p.strip() for p in (poc or "").split("|") if p.strip()] or [f"{org} (contact)"]
        phones = [p.strip() for p in phones_raw.split(",") if p.strip()]
        if len(phones) != len(people):
            phones = [phones_raw] + [None] * (len(people) - 1)
        email = extract_email(clean(_cell(vals, 7)))
        cat, comment = clean(_cell(vals, 4)), clean(_cell(vals, 6))
        for person, ph in zip(people, phones):
            c = _add_contact(db, name=person, phone=ph, email=email, organisation=org, sector=sector,
                             contact_type="Company Representative",
                             background=f"Products / category: {cat}" if cat else None,
                             city=guess_city(where) if where else None, source="Excel: Cards")
            if c is None:
                continue
            stats["contacts"] += 1
            note = comment or "Met - no comment recorded."
            mode = "Expo / Event" if where and re.search(r"(?i)expo|event|exhibition|fair", where) else "In person"
            c.meetings.append(Meeting(
                meeting_date=None, mode=mode, place=where,
                notes=f"{note}\n(Imported from Cards sheet{f', {year}' if year else ''} - exact date not recorded)",
            ))
            stats["meetings"] += 1


def _import_old_events(db, ws) -> int:
    rows = list(_rows(ws))
    hi, cmap = _detect_header(rows, {
        "status": ["status"], "name": ["event / expo name", "event name"], "city": ["city"], "dates": ["dates"],
        "venue": ["address"], "url": ["links"], "type": ["event type"], "badge": ["badge number"],
        "organiser": ["organiser name"], "contact": ["contact name"],
    })
    n = 0
    last_year = 2024
    for vals in rows[hi + 1:]:
        name = clean(_cell(vals, cmap.get("name")))
        if not name:
            continue
        dtext = clean(_cell(vals, cmap.get("dates")))
        start, end = parse_date_range(dtext, default_year=last_year)
        if start:
            last_year = start.year
        city_raw = clean(_cell(vals, cmap.get("city")))
        st = canonical_state(city_raw)
        venue = clean(_cell(vals, cmap.get("venue")))
        city = None if st else city_raw
        if st and venue:
            city = guess_city(venue)
        status_raw = (clean(_cell(vals, cmap.get("status"))) or "").lower()
        status = "Attended" if status_raw.startswith("complet") else (
            "Not relevant" if "cancel" in status_raw else "To review")
        from .events_fetch import event_key, guess_event_type
        key = event_key(name, start)
        if db.scalar(select(Event.id).where(Event.source_key == key)):
            continue
        notes = []
        if clean(_cell(vals, cmap.get("contact"))):
            notes.append(f"Contact: {clean(_cell(vals, cmap.get('contact')))}")
        db.add(Event(
            name=name[:300], start_date=start, end_date=end, date_text=dtext, venue=venue, city=city,
            state=st or state_from_city(city), url=clean(_cell(vals, cmap.get("url"))),
            organiser=clean(_cell(vals, cmap.get("organiser"))), badge_number=clean(_cell(vals, cmap.get("badge"))),
            event_type=guess_event_type(name), status=status, source="Excel: Events & Expo",
            source_key=key, notes="\n".join(notes) or None,
        ))
        db.flush()
        n += 1
    return n


# ------------------------------------------------------------------ generic uploads

EVENT_SYNONYMS = {
    "name": ["event name", "event / expo name", "event", "expo name", "name", "title"],
    "industry": ["industry", "sector", "category"],
    "dates": ["dates", "date"],
    "start": ["start date", "from"],
    "end": ["end date", "to"],
    "venue": ["address / venue", "venue", "address", "location"],
    "city": ["city"],
    "url": ["link (exhibitor list)", "link", "links", "url", "website"],
    "exhibitor": ["exhibitor list", "exhibitors"],
    "organiser": ["organiser", "organizer", "organiser name"],
    "type": ["event type", "type"],
    "notes": ["notes", "comment", "comments"],
}


def import_events_file(db, path: str, default_status: str = "To review", source: str | None = None) -> dict:
    wb = openpyxl.load_workbook(path, data_only=True)
    from .events_fetch import event_key, guess_event_type
    stats = {"events": 0, "skipped": 0}
    for ws in wb.worksheets:
        rows = list(_rows(ws))
        hi, cmap = _detect_header(rows, EVENT_SYNONYMS)
        if "name" not in cmap:
            continue
        for vals in rows[hi + 1:]:
            name = clean(_cell(vals, cmap.get("name")))
            if not name:
                continue
            start = to_date(_cell(vals, cmap.get("start")))
            end = to_date(_cell(vals, cmap.get("end")))
            dtext = clean(_cell(vals, cmap.get("dates")))
            if not start and dtext:
                start, end = parse_date_range(dtext)
            key = event_key(name, start)
            if db.scalar(select(Event.id).where(Event.source_key == key)):
                stats["skipped"] += 1
                continue
            city = clean(_cell(vals, cmap.get("city")))
            etype = clean(_cell(vals, cmap.get("type")))
            db.add(Event(
                name=name[:300], industry=clean(_cell(vals, cmap.get("industry"))), start_date=start,
                end_date=end or start, date_text=dtext, venue=clean(_cell(vals, cmap.get("venue"))), city=city,
                state=state_from_city(city), url=clean(_cell(vals, cmap.get("url"))),
                exhibitor_url=clean(_cell(vals, cmap.get("exhibitor"))),
                organiser=clean(_cell(vals, cmap.get("organiser"))), notes=clean(_cell(vals, cmap.get("notes"))),
                event_type=etype if etype else guess_event_type(name), status=default_status,
                source=source or f"Excel: {ws.title}", source_key=key,
            ))
            db.flush()
            stats["events"] += 1
    return stats


LOCATION_SYNONYMS = {
    "name": ["name", "store name", "store", "outlet", "dealer", "distributor", "company name", "shop name", "title"],
    "kind": ["type", "kind", "category"],
    "address": ["address", "distributors address", "full address", "store address"],
    "area": ["area", "locality"],
    "city": ["city", "town"],
    "state": ["state"],
    "pincode": ["pincode", "pin code", "pin", "postal code", "zip"],
    "phone": ["phone", "phone no", "number", "mobile", "contact", "contact no", "phone number"],
    "email": ["email", "emails", "e-mail", "mail"],
    "website": ["website", "link", "link (1)", "url"],
    "notes": ["notes", "comment", "comments", "remarks"],
}


def import_locations_file(db, company: Company, path: str, default_kind: str = "Store") -> dict:
    wb = openpyxl.load_workbook(path, data_only=True)
    stats = {"locations": 0, "duplicates": 0}
    have = {(norm_key(l.name)[:40], norm_key(l.address)[:30]) for l in company.locations}
    for ws in wb.worksheets:
        rows = list(_rows(ws))
        hi, cmap = _detect_header(rows, LOCATION_SYNONYMS)
        if "name" not in cmap and "address" not in cmap:
            continue
        city = None
        for vals in rows[hi + 1:]:
            name = clean(_cell(vals, cmap.get("name")))
            address = clean(_cell(vals, cmap.get("address")))
            if not (name or address):
                continue
            if not address and not normalize_phone(_cell(vals, cmap.get("phone"))):
                stats.setdefault("skipped (no number or address)", 0)
                stats["skipped (no number or address)"] += 1
                continue
            name = name or address.split(",")[0][:120]
            key = (norm_key(name)[:40], norm_key(address)[:30])
            if key in have:
                stats["duplicates"] += 1
                continue
            have.add(key)
            city = clean(_cell(vals, cmap.get("city"))) or guess_city(address)
            pin = clean(_cell(vals, cmap.get("pincode"))) or extract_pincode(address)
            st = canonical_state(clean(_cell(vals, cmap.get("state")))) or clean(_cell(vals, cmap.get("state")))
            company.locations.append(Location(
                name=name[:250], kind=clean(_cell(vals, cmap.get("kind"))) or default_kind, address=address,
                area=clean(_cell(vals, cmap.get("area"))), city=city, state=st or guess_state(address, city),
                pincode=str(pin)[:10] if pin else None, phone=normalize_phone(_cell(vals, cmap.get("phone"))),
                email=extract_email(clean(_cell(vals, cmap.get("email")))),
                website=clean(_cell(vals, cmap.get("website"))), notes=clean(_cell(vals, cmap.get("notes"))),
                source=f"Excel upload: {ws.title}",
            ))
            stats["locations"] += 1
    return stats


CONTACT_SYNONYMS = {
    "name": ["name", "poc", "contact name", "person", "contact person", "full name"],
    "phone": ["phone", "number", "mobile", "phone no", "contact number", "mobile number"],
    "email": ["email", "e-mail", "mail"],
    "organisation": ["organisation", "organization", "company", "co name", "company name", "firm"],
    "designation": ["designation", "occupation", "role", "title", "position"],
    "contact_type": ["type", "contact type", "category"],
    "sector": ["sector", "industry"],
    "address": ["address"],
    "city": ["city"],
    "state": ["state"],
    "notes": ["comment", "comments", "notes", "remarks"],
    "date": ["date", "meeting date", "met on"],
    "met_by": ["met by", "analyst", "owner"],
    "place": ["place", "where", "event", "location"],
}


def import_contacts_file(db, path: str, user: User | None) -> dict:
    wb = openpyxl.load_workbook(path, data_only=True)
    stats = {"contacts": 0, "meetings": 0, "existing": 0}
    for ws in wb.worksheets:
        rows = list(_rows(ws))
        hi, cmap = _detect_header(rows, CONTACT_SYNONYMS)
        if "name" not in cmap:
            continue
        for vals in rows[hi + 1:]:
            name = clean(_cell(vals, cmap.get("name")))
            if not name:
                continue
            phone = _cell(vals, cmap.get("phone"))
            city = clean(_cell(vals, cmap.get("city")))
            c = _add_contact(
                db, name=name, phone=phone, email=extract_email(clean(_cell(vals, cmap.get("email")))),
                organisation=clean(_cell(vals, cmap.get("organisation"))),
                designation=clean(_cell(vals, cmap.get("designation"))),
                contact_type=clean(_cell(vals, cmap.get("contact_type"))),
                sector=clean(_cell(vals, cmap.get("sector"))), address=clean(_cell(vals, cmap.get("address"))),
                city=city, state=canonical_state(clean(_cell(vals, cmap.get("state")))) or state_from_city(city),
                source=f"Excel upload: {ws.title}", created_by_id=user.id if user else None,
            )
            if c is None:
                stats["existing"] += 1
                pk = phone_key(phone)
                c = db.scalar(select(Contact).where(Contact.phone_key == pk)) if pk else None
            else:
                stats["contacts"] += 1
            notes = clean(_cell(vals, cmap.get("notes")))
            if c is not None and notes:
                met_by = get_user_by_name(db, clean(_cell(vals, cmap.get("met_by"))))
                c.meetings.append(Meeting(
                    meeting_date=to_date(_cell(vals, cmap.get("date"))), notes=notes,
                    place=clean(_cell(vals, cmap.get("place"))), met_by_id=met_by.id if met_by else None,
                    created_by_id=user.id if user else None,
                ))
                stats["meetings"] += 1
    return stats


def summarize(stats: dict) -> str:
    return ", ".join(f"{v} {k.replace('_', ' ')}" for k, v in stats.items())
