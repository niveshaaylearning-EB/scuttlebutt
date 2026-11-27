"""Vehicle registrations from Vahan (the Ministry of Road Transport's public dashboard, vahan.parivahan.gov.in):
every maker's registrations, all India, by day, week and month, for the whole market and by segment, all fuels and EV.

Vahan has no API, so the portal fills in the dashboard's own form - rows = Maker, columns = Month Wise, a calendar
year, and the side-panel filters for a segment - and downloads the table's own Excel export (all ~2,000 makers in
one go). Eleven tables a year: all vehicles, two-wheelers, three-wheelers, passenger vehicles, commercial vehicles
and tractors (all fuels), and the first five again for EVs only.

Vahan only gives month totals per maker. So the portal reads it every morning at 6 and keeps the reading (this month
so far and last month, maker by maker: vahan_days); one morning's reading minus the one before is what was registered
on the day in between, and Monday's minus the Monday before is the week. The year before is re-read once a month, as
late registrations still trickle in; the first run reads the last three calendar years (months only: days and weeks
start with the first readings).

Vahan counts registrations at the RTO (close to retail sales), not factory dispatches; all 36 states and UTs report
to it now.
"""
import io
import logging
import re
import threading
import time
import warnings
from datetime import date, datetime, timedelta

import httpx
import openpyxl
from bs4 import BeautifulSoup
from sqlalchemy import delete, func, insert, select

from . import config
from .db import session_scope
from .events_fetch import get_setting, set_setting
from .models import Company, VahanDay, VahanMonth

log = logging.getLogger("sbportal.vahan")
HOST = "https://vahan.parivahan.gov.in"
PAGE = HOST + "/vahan4dashboard/vahan/view/reportview.xhtml"
MONTHS = ["JAN", "FEB", "MAR", "APR", "MAY", "JUN", "JUL", "AUG", "SEP", "OCT", "NOV", "DEC"]

# segment: (label, side-panel filters). Passenger and commercial vehicles go by vehicle class, as Vahan files farm
# tractors under "light motor vehicle" and commercial tractors and trailers under the goods-vehicle categories.
SEGMENTS = {
    "all": ("All vehicles", {}),
    "2w": ("Two-wheelers", {"VhCatg": ["2WIC", "2WN", "2WT"]}),
    "3w": ("Three-wheelers", {"VhCatg": ["3WIC", "3WN", "3WT"]}),
    "pv": ("Passenger vehicles", {"VhClass": ["7", "71", "56", "70"]}),  # motor car, motor cab, luxury cab, maxi cab
    # goods carrier, articulated vehicle, dumper; bus, school bus, institution bus, omni bus (and private use)
    "cv": ("Commercial vehicles", {"VhClass": ["59", "84", "87", "73", "74", "75", "86", "23"]}),
    "tractor": ("Tractors", {"VhClass": ["13", "63"]}),  # agricultural tractor, tractor (commercial)
}
EV_FUELS = ["4", "23"]  # ELECTRIC(BOV), PURE EV
EV_SEGMENTS = ["all", "2w", "3w", "pv", "cv"]
DEFS = "2026-11-20"  # bumped when a segment's filters change: those tables are read again from the start
REDEFINED = ["cv"]  # ...these ones
READ_HOUR = 6
DAY_MIN = 5  # a maker is kept in the morning reading from this many registrations this month or last (totals always)

status = {"running": False, "at": None, "note": "", "done": 0, "total": 0}
_lock = threading.Lock()
_cache: dict = {}


def tables() -> list[tuple[str, bool]]:
    return [(s, False) for s in SEGMENTS] + [(s, True) for s in EV_SEGMENTS]


# ---------------------------------------------------------------- reading the dashboard

def _client() -> httpx.Client:
    return httpx.Client(headers={"User-Agent": config.BROWSER_UA, "Accept-Language": "en-IN,en"}, timeout=120,
                        follow_redirects=True)


def _req(c: httpx.Client, method: str, url: str, data=None, headers=None) -> httpx.Response:
    """The site drops connections now and then: a few tries with a pause."""
    if isinstance(data, list):  # repeated fields (ticked boxes) as lists
        body: dict = {}
        for k, v in data:
            body.setdefault(k, []).append(v)
        data = {k: v[0] if len(v) == 1 else v for k, v in body.items()}
    for i in range(5):
        try:
            r = c.request(method, url, data=data, headers=headers)
            r.raise_for_status()
            return r
        except httpx.HTTPError:
            if i == 4:
                raise
            time.sleep(4 + 4 * i)


def _form(c: httpx.Client) -> dict:
    """A fresh page: the form's address, its view state, and the generated ids of the controls used."""
    soup = BeautifulSoup(_req(c, "GET", PAGE).text, "html.parser")
    f = soup.find("form", id="masterLayout_formlogin")
    sel = {s.get("name"): [o.get("value") for o in s.find_all("option")] for s in f.find_all("select")}
    main = next(b for b in f.find_all("button") if "VhCatg" in (b.get("onclick") or ""))
    return {"action": HOST + f["action"], "vs": soup.find("input", {"name": "javax.faces.ViewState"})["value"],
            "units": next(n for n, v in sel.items() if {"A", "L", "C"} <= set(v)),
            "state": next(n for n, v in sel.items() if "-1" in v and "GJ" in v),
            "main": main["id"], "render": re.search(r'u:"([^"]+)"', main["onclick"]).group(1),
            "side": f.select_one("#filterLayout button")["id"]}


def _view_state(r: httpx.Response, old: str) -> str:
    m = re.search(r'ViewState:0"><!\[CDATA\[([^\]]+)\]\]>', r.text)
    return m.group(1) if m else old


def query(c: httpx.Client, year: int, filters: dict) -> dict[str, dict[int, int]]:
    """{maker: {month number: registrations}} for a calendar year, all India, with the side-panel filters."""
    s = _form(c)
    form = [("masterLayout_formlogin", "masterLayout_formlogin"), (s["units"], "A"), (s["state"], "-1"),
            ("selectedRto_input", "-1"), ("yaxisVar_input", "Maker"), ("xaxisVar_input", "Month Wise"),
            ("selectedYearType_input", "C"), ("selectedYear_input", str(year))]
    ajax = {"Faces-Request": "partial/ajax", "X-Requested-With": "XMLHttpRequest", "Referer": PAGE}
    r = _req(c, "POST", s["action"], headers=ajax, data=form + [
        ("javax.faces.ViewState", s["vs"]), ("javax.faces.partial.ajax", "true"), ("javax.faces.source", s["main"]),
        ("javax.faces.partial.execute", "@all"), ("javax.faces.partial.render", s["render"]), (s["main"], s["main"])])
    vs = _view_state(r, s["vs"])
    ticks = [(k, v) for k, vals in filters.items() for v in vals]
    if ticks:
        r = _req(c, "POST", s["action"], headers=ajax, data=form + ticks + [
            ("javax.faces.ViewState", vs), ("javax.faces.partial.ajax", "true"), ("javax.faces.source", s["side"]),
            ("javax.faces.partial.execute", "@all"), ("javax.faces.partial.render", "combTablePnl"),
            (s["side"], s["side"])])
        vs = _view_state(r, vs)
    r = _req(c, "POST", s["action"], headers={"Referer": PAGE},
             data=form + ticks + [("groupingTable:xls", "groupingTable:xls"), ("javax.faces.ViewState", vs)])
    if not r.content.startswith(b"PK"):
        raise RuntimeError("Vahan didn't send the Excel table")
    return parse_export(r.content, year)


def parse_export(content: bytes, year: int) -> dict[str, dict[int, int]]:
    with warnings.catch_warnings():
        warnings.simplefilter("ignore")  # "Workbook contains no default style"
        ws = openpyxl.load_workbook(io.BytesIO(content), read_only=True).active
        rows = list(ws.iter_rows(values_only=True))
    if f"({year})" not in str(rows[0][0] if rows and rows[0] else ""):
        raise RuntimeError(f"Vahan sent a table for another year: {rows[0][0] if rows else '?'}")
    head = next((r for r in rows if r and "JAN" in [str(x or "").strip() for x in r]), None)
    if head is None:
        raise RuntimeError("no month columns in Vahan's table")
    cols = {i: MONTHS.index(str(x).strip()) + 1 for i, x in enumerate(head) if str(x or "").strip() in MONTHS}
    out: dict[str, dict[int, int]] = {}
    for r in rows:
        if not r or not str(r[0] or "").strip().isdigit() or not r[1]:
            continue
        maker = re.sub(r"\s+", " ", str(r[1])).strip()[:200]
        vals = {}
        for i, m in cols.items():
            try:
                n = int(str(r[i] or "0").replace(",", ""))
            except ValueError:
                continue
            if n:
                vals[m] = n
        if vals:
            row = out.setdefault(maker, {})
            for m, n in vals.items():  # the same maker twice (spacing): add up
                row[m] = row.get(m, 0) + n
    return out


# ---------------------------------------------------------------- saving

def _insert(db, model, rows: list[dict]):
    for i in range(0, len(rows), 500):  # one statement per 500 rows (each round trip to the server is ~70 ms)
        db.execute(insert(model).values(rows[i:i + 500]))


def save_year(db, year: int, seg: str, ev: bool, data: dict[str, dict[int, int]]):
    db.execute(delete(VahanMonth).where(VahanMonth.segment == seg, VahanMonth.ev.is_(ev),
                                        VahanMonth.month >= date(year, 1, 1), VahanMonth.month <= date(year, 12, 1)))
    _insert(db, VahanMonth, [{"month": date(year, m, 1), "segment": seg, "ev": ev, "maker": mk, "count": n}
                             for mk, months in data.items() for m, n in months.items()])


def save_day(db, day: date, seg: str, ev: bool, data: dict[str, dict[int, int]]) -> bool:
    """The day's reading: this month so far and last month, maker by maker. The first reading of the day stays (a
    later one would move where the day ends)."""
    if db.scalar(select(VahanDay.mtd).where(VahanDay.day == day, VahanDay.segment == seg, VahanDay.ev.is_(ev),
                                            VahanDay.maker == "*")) is not None:
        return False
    m = day.month
    cur = {mk: x.get(m, 0) for mk, x in data.items()}
    if m == 1:  # last month is the year before's December (read just before, when the month turned)
        last = dict(db.execute(select(VahanMonth.maker, VahanMonth.count).where(
            VahanMonth.segment == seg, VahanMonth.ev.is_(ev), VahanMonth.month == date(day.year - 1, 12, 1))).all())
    else:
        last = {mk: x.get(m - 1, 0) for mk, x in data.items()}
    rows = [{"day": day, "segment": seg, "ev": ev, "maker": "*", "mtd": sum(cur.values()), "prev": sum(last.values()),
             "at": datetime.now().replace(microsecond=0)}]
    rows += [{"day": day, "segment": seg, "ev": ev, "maker": mk, "mtd": cur.get(mk, 0), "prev": last.get(mk, 0),
              "at": None} for mk in set(cur) | set(last) if max(cur.get(mk, 0), last.get(mk, 0)) >= DAY_MIN]
    _insert(db, VahanDay, rows)
    return True


def refresh(years: list[int], only: list[str] | None = None) -> dict:
    """Read the given calendar years (all eleven tables each, or only these segments'). The current year also
    leaves the day's reading. Returns counts."""
    if not _lock.acquire(blocking=False):
        return {"error": "already running"}
    todo = [(s, ev) for s, ev in tables() if not only or s in only]
    status.update(running=True, done=0, total=len(years) * len(todo), note="")
    today, fails = date.today(), []
    try:
        with _client() as c:
            for y in years:
                for seg, ev in todo:
                    filters = dict(SEGMENTS[seg][1])
                    if ev:
                        filters["fuel"] = EV_FUELS
                    try:
                        data = query(c, y, filters)
                    except Exception as e:
                        log.warning("Vahan %s %s%s: %s", y, seg, " EV" if ev else "", e)
                        fails.append(f"{y} {SEGMENTS[seg][0]}{' EV' if ev else ''}")
                        continue
                    finally:
                        status["done"] += 1
                    with session_scope() as db:
                        save_year(db, y, seg, ev, data)
                        if y == today.year:
                            save_day(db, today, seg, ev, data)
                    time.sleep(2)
        status.update(at=datetime.now(), note=("Not read: " + ", ".join(fails)) if fails else "")
        _cache.clear()
        if not fails:
            with session_scope() as db:
                set_setting(db, "vahan_read_at", datetime.now().isoformat(timespec="minutes"))
                match_companies(db)
        return {"tables": status["total"] - len(fails), "failed": fails}
    finally:
        status["running"] = False
        _lock.release()


def tick():
    """Every few minutes: the first full read (three years) when there's nothing yet; a segment whose filters
    changed, read again from the start; then the current year each morning from 6, and the year before once a
    month."""
    now = datetime.now()
    with session_scope() as db:
        have = db.scalar(select(func.count()).select_from(VahanMonth)) or 0
        day_done = get_setting(db, "vahan_day") == now.date().isoformat()
        prev_done = get_setting(db, "vahan_prev_month") == now.strftime("%Y-%m")
        defs_done = get_setting(db, "vahan_defs") == DEFS
    only = None
    if not have:
        years = [now.year - 2, now.year - 1, now.year]
    elif not defs_done:
        years, only = [now.year - 2, now.year - 1, now.year], REDEFINED
        with session_scope() as db:  # readings under the old filters don't subtract from the new ones
            db.execute(delete(VahanDay).where(VahanDay.segment.in_(REDEFINED)))
    elif not day_done and now.hour >= READ_HOUR:
        years = ([now.year - 1] if not prev_done else []) + [now.year]
    else:
        return
    r = refresh(years, only)
    if "error" not in r and not r["failed"]:
        with session_scope() as db:
            set_setting(db, "vahan_defs", DEFS)
            if not only:
                set_setting(db, "vahan_day", now.date().isoformat())
                set_setting(db, "vahan_prev_month", now.strftime("%Y-%m"))


def _loop():
    time.sleep(150)
    while True:
        try:
            tick()
        except Exception:
            log.exception("vahan")
        time.sleep(600)


def start_background():
    threading.Thread(target=_loop, name="vahan", daemon=True).start()


def run_now():
    threading.Thread(target=lambda: refresh([date.today().year]), name="vahan-now", daemon=True).start()


# ---------------------------------------------------------------- companies we track <-> Vahan makers

_GENERIC = {"ltd", "limited", "pvt", "private", "india", "industries", "the", "co", "company", "corporation", "and"}


def _words(name: str) -> list[str]:
    return [w for w in re.findall(r"[a-z0-9]+", (name or "").lower()) if w not in _GENERIC]


def _active_makers(db) -> list[str]:
    """Makers with 100+ registrations in the last year (kept until the next read)."""
    at = get_setting(db, "vahan_read_at")
    if _cache.get("makers_at") != at or "makers" not in _cache:
        since = date.today().replace(day=1) - timedelta(days=365)
        _cache["makers"] = [mk for mk, in db.execute(select(VahanMonth.maker).where(
            VahanMonth.segment == "all", VahanMonth.ev.is_(False), VahanMonth.month >= since)
            .group_by(VahanMonth.maker).having(func.sum(VahanMonth.count) >= 100))]
        _cache["makers_at"] = at
    return _cache["makers"]


AUTO = re.compile(r"(?i)auto|vehicle|\bev\b|mobility|two.?wheel|three.?wheel|tractor|motor|construction equip|"
                  r"farm equip|crane|rickshaw|scooter|bike|truck|\bbus")


def suggest_makers(db, c: Company) -> list[str]:
    """Vahan makers whose name starts like the company's (or its listed name): its first two words, or, for a
    company in the vehicle business, one distinctive word of five letters or more ("Ultraviolette"; "Supreme" the
    plastics maker is left alone)."""
    out = []
    in_autos = bool(AUTO.search(f"{c.industry or ''} {c.name} {c.listed_name or ''}"))
    for name in {c.name, c.listed_name or ""}:
        w = _words(name)
        key = " ".join(w[:2]) if len(w) >= 2 else (w[0] if w and len(w[0]) >= 5 and in_autos else None)
        if not key:
            continue
        for mk in _active_makers(db):
            if " ".join(_words(mk)).startswith(key) and mk not in out:
                out.append(mk)
    return sorted(out)


def find_makers(db, text: str) -> list[str]:
    """Makers for what someone typed: a company we track (its Vahan makers), else makers with those words."""
    from .markets import tracked_query
    k = " ".join(_words(text))
    if not k:
        return []
    for c in db.scalars(tracked_query().where(Company.vahan_makers.is_not(None), Company.vahan_makers != "")):
        if k in (" ".join(_words(c.name)), " ".join(_words(c.listed_name or ""))):
            return makers_of(c)
    return [mk for mk in _active_makers(db) if f" {k} " in f" {' '.join(_words(mk))} "
            or f" {k} " in f" {' '.join(_words(pretty(mk)))} "][:8]


def match_companies(db) -> int:
    """Fill in the Vahan makers of tracked companies that have none set yet (only blanks; editable on the company's
    page). Returns how many were filled."""
    from .markets import tracked_query
    n = 0
    for c in db.scalars(tracked_query().where(Company.vahan_makers.is_(None))):
        found = suggest_makers(db, c)
        if found:
            c.vahan_makers = "\n".join(found)
            n += 1
    return n


def makers_of(c: Company) -> list[str]:
    return [m.strip() for m in (c.vahan_makers or "").split("\n") if m.strip()]


# ---------------------------------------------------------------- names, kinds of electric two-wheeler

NAMES = {  # Vahan's legal names -> what people call them (the rest: see pretty())
    "HERO MOTOCORP LTD": "Hero MotoCorp", "HONDA MOTORCYCLE AND SCOOTER INDIA (P) LTD": "Honda Motorcycle & Scooter",
    "TVS MOTOR COMPANY LTD": "TVS Motor", "BAJAJ AUTO LTD": "Bajaj Auto",
    "ROYAL-ENFIELD (UNIT OF EICHER LTD)": "Royal Enfield", "SUZUKI MOTORCYCLE INDIA PVT LTD": "Suzuki Motorcycle",
    "INDIA YAMAHA MOTOR PVT LTD": "Yamaha", "INDIA KAWASAKI MOTORS PVT LTD": "Kawasaki",
    "ATHER ENERGY LTD": "Ather Energy", "OLA ELECTRIC TECHNOLOGIES PVT LTD": "Ola Electric",
    "GREAVES ELECTRIC MOBILITY LTD": "Greaves Electric (Ampere)", "RIVER MOBILITY PVT LTD": "River",
    "CLASSIC LEGENDS PVT LTD": "Classic Legends (Jawa, Yezdi, BSA)", "BGAUSS AUTO PRIVATE LIMITED": "BGauss",
    "PIAGGIO VEHICLES PVT LTD": "Piaggio", "SIMPLEENERGY PVT LTD": "Simple Energy", "BOUNCE ELECTRIC 1 PVT LTD": "Bounce",
    "OBEN ELECTRIC VEHICLES PVT LTD": "Oben Electric", "REVOLT INTELLICORP PVT LTD": "Revolt",
    "KINETIC WATTS AND VOLTS LTD": "Kinetic Watts & Volts", "KINETIC GREEN ENERGY & POWER SOLUTIONS LTD": "Kinetic Green",
    "ULTRAVIOLETTE AUTOMOTIVE PVT LTD": "Ultraviolette", "KLB KOMAKI PVT LTD": "Komaki", "PUR ENERGY PVT LTD": "Pure EV",
    "MATTER MOTOR WORKS PVT LTD": "Matter", "IVOOMI INNOVATION PVT LTD": "iVoomi", "RAPTEE ENERGY PVT LTD": "Raptee",
    "HERO ELECTRIC VEHICLES PVT. LTD": "Hero Electric", "WARDWIZARD INNOVATIONS & MOBILITY LIMITED": "Joy e-bike (Wardwizard)",
    "OPG MOBILITY AND POWER PVT LTD": "OPG Mobility", "E-SPRINTO GREEN ENERGY PVT LTD": "E-Sprinto",
    "LECTRIX E VEHICLES PVT LTD": "Lectrix", "QUANTUM ENERGY LTD.": "Quantum Energy", "AMPERE VEHICLES PRIVATE LIMITED": "Ampere",
    "MARUTI SUZUKI INDIA LTD": "Maruti Suzuki", "HYUNDAI MOTOR INDIA LTD": "Hyundai",
    "MAHINDRA & MAHINDRA LIMITED": "Mahindra & Mahindra", "TATA MOTORS PASSENGER VEHICLES LTD": "Tata Motors PV",
    "TATA PASSENGER ELECTRIC MOBILITY LTD": "Tata Passenger Electric", "TATA MOTORS LTD": "Tata Motors",
    "KIA INDIA PRIVATE LIMITED": "Kia", "TOYOTA KIRLOSKAR MOTOR PVT LTD": "Toyota Kirloskar",
    "SKODA AUTO VOLKSWAGEN INDIA PVT LTD": "Skoda Auto Volkswagen", "MAHINDRA ELECTRIC AUTOMOBILE LTD": "Mahindra Electric",
    "JSW MG MOTOR INDIA PVT LTD": "JSW MG Motor", "HONDA CARS INDIA LTD": "Honda Cars", "RENAULT INDIA PVT LTD": "Renault",
    "NISSAN MOTOR INDIA PVT LTD": "Nissan", "VINFAST AUTO INDIA PVT LTD": "VinFast",
    "MERCEDES-BENZ INDIA PVT LTD": "Mercedes-Benz India", "MERCEDES -BENZ AG": "Mercedes-Benz AG",
    "STELLANTIS AUTOMOBILES INDIA PVT LTD": "Stellantis", "STELLANTIS INDIA PVT LTD": "Stellantis India",
    "BYD INDIA PRIVATE LIMITED": "BYD", "JAGUAR LAND ROVER INDIA LIMITED": "Jaguar Land Rover",
    "TESLA INDIA MOTORS AND ENERGY PVT LTD": "Tesla", "BMW INDIA PVT LTD": "BMW", "VOLVO AUTO INDIA PVT LTD": "Volvo Cars",
    "MAHINDRA LAST MILE MOBILITY LTD": "Mahindra Last Mile Mobility", "YC ELECTRIC VEHICLE": "YC Electric",
    "J. S. AUTO (P) LTD": "J.S. Auto", "MINI METRO EV L.L.P": "Mini Metro EV", "TI CLEAN MOBILITY PVT LTD": "TI Clean Mobility (Montra)",
    "ASHOK LEYLAND LTD": "Ashok Leyland", "VE COMMERCIAL VEHICLES LTD": "VE Commercial Vehicles (Eicher)",
    "VE COMMERCIAL VEHICLES LTD (VOLVO BUSES DIVISION)": "VE Commercial Vehicles (Volvo buses)",
    "DAIMLER INDIA COMMERCIAL VEHICLES PVT. LTD": "Daimler India (BharatBenz)",
    "MAHINDRA & MAHINDRA LIMITED (TRACTOR)": "Mahindra (tractors)",
    "MAHINDRA & MAHINDRA LIMITED (SWARAJ DIVISION)": "Swaraj (Mahindra)",
    "INTERNATIONAL TRACTORS LIMITED": "International Tractors (Sonalika)",
    "SONALIKA INTERNATIONAL TRACTORS LIMITED": "Sonalika International Tractors",
    "ESCORTS KUBOTA LIMITED (AGRI MACHINERY GROUP)": "Escorts Kubota (agri)",
    "JOHN DEERE INDIA PVT LTD(TRACTOR DEVISION)": "John Deere (tractors)",
    "JOHN DEERE INDIA PVT LTD(CROP SOLUTION DIV)": "John Deere (crop solutions)", "TAFE LIMITED": "TAFE",
    "SWITCH MOBILITY AUTOMOTIVE LTD": "Switch Mobility", "OLECTRA GREENTECH LTD": "Olectra Greentech",
    "PMI ELECTRO MOBILITY SOLUTIONS PRIVATE LIMITED": "PMI Electro Mobility", "SML MAHINDRA LTD": "SML Mahindra",
    "V.S.T. TILLERS TRACTORS LIMITED": "VST Tillers Tractors", "VST ZETOR PVT LTD": "VST Zetor",
    "ACTION CONSTRUCTION EQUIPMENT LTD.": "Action Construction Equipment",
    "SAME DEUTZ - FAHR INDIA (P) LTD.": "Same Deutz-Fahr", "KUBOTA AGRICULTURAL MACHINERY INDIA PVT.LTD.": "Kubota",
    "CNH INDUSTRIAL (INDIA) PVT LTD": "CNH Industrial (New Holland)", "JCB INDIA LIMITED": "JCB",
    "IPL TECH ELECTRIC PVT LTD": "IPL Tech Electric", "D K DIESELS PVT LTD": "DK Diesels",
}
EV_2W_NAMES = {"HERO MOTOCORP LTD": "Hero MotoCorp (Vida)", "BAJAJ AUTO LTD": "Bajaj Auto (Chetak)",
               "TVS MOTOR COMPANY LTD": "TVS Motor (iQube)"}
_LEGAL = {"PVT", "PRIVATE", "LTD", "LIMITED", "LLP", "CO", "INC", "P", "OPC", "PVTLTD"}
_ACRONYMS = {"EV", "EVS", "AG", "HV", "UV", "IPL", "ITL", "ACE", "SML", "TAFE", "CNH", "VST", "VE", "EKA", "PMI", "JCB",
             "BMW", "CNG", "LPG", "USA", "UK", "UAE", "II", "III", "OPG", "MG", "KTM", "BSA"}
_SMALL = {"OF": "of", "THE": "the", "FOR": "for", "AND": "&", "IN": "in"}


def _word(w: str, first: bool) -> str:
    if "-" in w.strip("-"):
        return "-".join(_word(p, first and i == 0) for i, p in enumerate(w.split("-")))
    core = re.sub(r"[^A-Z0-9]", "", w.upper())
    if not core:
        return w
    if core in _SMALL and not first:
        return w.upper().replace(core, _SMALL[core])
    if core in _ACRONYMS or len(core) == 1 or re.search(r"\d", core) or not re.search(r"[AEIOU]", core):
        return w.upper()
    i = next(k for k, ch in enumerate(w) if ch.isalpha())  # "(HONGKONG)" -> "(Hongkong)"
    return w[:i] + w[i].upper() + w[i + 1:].lower()


def pretty(maker: str, ev_2w: bool = False) -> str:
    """A Vahan maker as people say it: "TVS MOTOR COMPANY LTD" -> "TVS Motor"; otherwise in normal case, without
    "Pvt Ltd" and a trailing "India"."""
    if ev_2w and maker in EV_2W_NAMES:
        return EV_2W_NAMES[maker]
    if maker in NAMES:
        return NAMES[maker]
    words = maker.split()
    while len(words) > 1 and re.sub(r"[^A-Z]", "", words[-1].upper()) in _LEGAL | {"INDIA"}:
        words.pop()
    return " ".join(_word(w, i == 0) for i, w in enumerate(words)) or maker


# Electric two-wheeler makers that sell motorcycles. Vahan files scooters and motorcycles alike as "M-Cycle/Scooter",
# so the split goes by maker: these count as motorcycles, the rest (nearly all scooters) as scooters. Ola's Roadster
# motorcycles count with its scooters, Pure EV's scooters with its motorcycles.
E_MOTORCYCLES = ("REVOLT", "OBEN", "MATTER", "ULTRAVIOLETTE", "PUR ENERGY", "KABIRA", "TORK", "RAPTEE", "ORXA",
                 "ROYAL-ENFIELD", "ROYAL ENFIELD", "ABZO", "GRAVTON")
SCOOTER_SHARE = 0.40  # scooters' share of all two-wheeler registrations (the team's working figure)
# The names people ask about first: shown in the EV tables even when they're outside the top 20.
KEY_EV = {
    "2w": ("OLA ELECTRIC", "ATHER", "TVS MOTOR", "BAJAJ AUTO", "HERO MOTOCORP", "GREAVES ELECTRIC", "RIVER MOBILITY",
           "BGAUSS", "SIMPLEENERGY", "SIMPLE ENERGY", "OBEN", "MATTER", "ULTRAVIOLETTE", "REVOLT", "IVOOMI",
           "HONDA MOTORCYCLE", "SUZUKI MOTORCYCLE", "INDIA YAMAHA", "KINETIC GREEN", "KINETIC WATTS", "PUR ENERGY",
           "LECTRIX", "QUANTUM ENERGY", "BOUNCE", "RAPTEE", "ROYAL-ENFIELD"),
    "pv": ("TATA PASSENGER ELECTRIC", "TATA MOTORS", "MAHINDRA ELECTRIC AUTOMOBILE", "MAHINDRA & MAHINDRA", "JSW MG",
           "VINFAST", "KIA", "MARUTI SUZUKI", "HYUNDAI", "BYD", "BMW", "TESLA", "MERCEDES", "TOYOTA"),
    "3w": ("MAHINDRA LAST MILE", "BAJAJ AUTO", "PIAGGIO", "TVS MOTOR", "YC ELECTRIC", "SAERA", "DILLI ELECTRIC",
           "KINETIC GREEN", "ATUL AUTO", "EULER", "OMEGA SEIKI", "ALTIGREEN", "TI CLEAN", "MINI METRO"),
    "cv": ("TATA MOTORS", "SWITCH MOBILITY", "PMI ELECTRO", "OLECTRA", "JBM AUTO", "EKA MOBILITY", "EULER",
           "MAHINDRA", "ASHOK LEYLAND", "VE COMMERCIAL", "IPL TECH", "TIVOLT"),
}
KEY_EV["all"] = KEY_EV["2w"] + KEY_EV["pv"]


def is_key(seg: str, maker: str) -> bool:
    return maker.upper().startswith(KEY_EV.get(seg, ()))


def is_motorcycle(maker: str) -> bool:
    return maker.upper().startswith(E_MOTORCYCLES)


# ---------------------------------------------------------------- reading it back

PERIODS = {"week": "Weekly", "day": "Daily", "month": "Monthly"}
SPARK = {"day": 14, "week": 12, "month": 12}  # periods in a maker's trend line
CHART = {"day": 60, "week": 26}


def read_at(db) -> datetime | None:
    v = get_setting(db, "vahan_read_at")
    return datetime.fromisoformat(v) if v else None


def _add_months(d: date, n: int) -> date:
    y, m = divmod(d.month - 1 + n, 12)
    return date(d.year + y, m + 1, 1)


def _pct(a, b):
    return (a / b - 1) * 100 if a is not None and b else None


def _readings(db, seg: str, ev: bool, at) -> list[dict]:
    """A table's morning readings, oldest first: {day, at, legacy, m: {maker: (this month, last month)}} with the
    segment total ('*') only, makers added by _fill. Kept until the next read."""
    key = ("readings", seg, ev, at)
    if key not in _cache:
        q = select(VahanDay.day, VahanDay.mtd, VahanDay.prev, VahanDay.at).where(
            VahanDay.segment == seg, VahanDay.ev.is_(ev), VahanDay.maker == "*").order_by(VahanDay.day)
        _cache[key] = [{"day": d, "at": t, "legacy": p is None, "m": {"*": (n, p or 0)}, "full": False}
                       for d, n, p, t in db.execute(q)]
    return _cache[key]


def _fill(db, seg: str, ev: bool, readings: list[dict]):
    """Add the makers to these readings."""
    todo = {r["day"]: r for r in readings if not r["full"]}
    if not todo:
        return
    for d, mk, n, p in db.execute(select(VahanDay.day, VahanDay.maker, VahanDay.mtd, VahanDay.prev).where(
            VahanDay.segment == seg, VahanDay.ev.is_(ev), VahanDay.day.in_(list(todo)), VahanDay.maker != "*")):
        todo[d]["m"][mk] = (n, p or 0)
    for r in todo.values():
        r["full"] = True


def _flow(a: dict, b: dict) -> dict[str, int]:
    """What was registered between two readings, maker by maker ('*' = everyone): this month's count grown, and
    across a month end, what the old month still gained before it closed. Makers missing from the later reading
    (under DAY_MIN) are left out; they're in the total."""
    cross = b["day"].month != a["day"].month  # never more than one month end apart (see _periods)
    out = {}
    for mk, (bm, bp) in b["m"].items():
        if mk != "*" and mk not in a["m"] and a["legacy"]:
            continue  # the first reading kept makers past 50 only: below that, not known
        am = a["m"].get(mk, (0, 0))[0]
        out[mk] = bp - am + bm if cross else bm - am
    return out


def _periods(readings: list[dict], kind: str) -> list[dict]:
    """Days: one reading to the next (6 am to 6 am: the day before the reading). Weeks: Monday's reading to the next
    Monday's (Monday to Sunday); a missing Monday reading falls back to Tuesday's or Wednesday's. Oldest first."""
    def ok(a, b):
        return a["day"] < b["day"] and _add_months(a["day"].replace(day=1), 1) >= b["day"].replace(day=1)
    if kind == "day":
        return [{"start": a["day"], "end": b["day"], "a": a, "b": b} for a, b in zip(readings, readings[1:]) if ok(a, b)]
    on = {r["day"]: r for r in readings}

    def near(d):
        return next((on[d + timedelta(days=k)] for k in range(3) if d + timedelta(days=k) in on), None)
    out, end = [], readings[-1]["day"] - timedelta(days=readings[-1]["day"].weekday())
    while end - timedelta(weeks=1) >= readings[0]["day"] - timedelta(days=2):
        start = end - timedelta(weeks=1)
        a, b = near(start), near(end)
        if a and b and ok(a, b):
            out.append({"start": start, "end": end, "a": a, "b": b})
        end = start
    return out[::-1]


def _label(p: dict, kind: str, short: bool = False) -> str:
    s, e = p["start"], p["end"] - timedelta(days=1)
    if kind == "day":
        if s == e:
            return f"{s.day} {s:%b}" if short else f"{s:%a} {s.day} {s:%b}"
        return f"{s.day}–{e.day} {e:%b}" if short and s.month == e.month else f"{s:%a} {s.day} – {e:%a} {e.day} {e:%b}"
    if short:
        return f"{s.day} {s:%b}"
    return f"{s.day}–{e.day} {e:%b}" if s.month == e.month else f"{s.day} {s:%b} – {e.day} {e:%b}"


def _note(p: dict, kind: str) -> str | None:
    """When a period isn't a clean 6 am to 6 am one: a reading taken late, or missing."""
    a, b = p["a"], p["b"]
    if kind == "week" and (a["day"] != p["start"] or b["day"] != p["end"]):
        return (f"A Monday reading is missing, so this week runs from {a['day']:%a %d %b} to {b['day']:%a %d %b} "
                f"({(b['day'] - a['day']).days} days).")
    late = [r for r in (a, b) if r["at"] and not 5 <= r["at"].hour < 9]
    if kind == "day" and late:
        return ("Read at " + " and ".join(f"{r['at']:%H:%M} on {r['at']:%d %b}" for r in (a, b) if r["at"]) +
                ", not 6 am, so this day runs from one reading to the next.")
    return None


def _not_yet(readings: list[dict], kind: str) -> str:
    if not readings:
        return "No morning readings yet: the first is at 6 am."
    first = readings[0]["day"]
    if kind == "day":
        return (f"Days start with the second morning reading: the first day shown will be "
                f"{readings[-1]['day']:%a %d %b}, after the next 6 am reading.")
    m = first + timedelta(days=(7 - first.weekday()) % 7)
    return (f"Weeks run Monday to Sunday and start once a full week of readings is in: the first is "
            f"{m.day}–{(m + timedelta(days=6)).day} {m + timedelta(days=6):%b}, shown after the 6 am reading on "
            f"Mon {m + timedelta(days=7):%d %b}. Until then see the days.")


def _avg(flows: list[dict]) -> dict:
    out: dict = {}
    for f in flows:
        for k, n in f.items():
            out[k] = out.get(k, 0) + n / len(flows)
    return out


def _build(seg: str, ev: bool, seq: list[dict], days: list[int], base1, base2, ev_cur, all_tot) -> dict:
    """The rows: each maker's figure for the latest period (seq[-1]), against base1 and base2, its share, and its
    trend over seq (per day when the periods are days). EV two-wheelers: scooter or motorcycle, and shares within
    each, of e-scooters / e-motorcycles and of all scooters / motorcycles (SCOOTER_SHARE of all two-wheelers)."""
    cur = seq[-1]
    tot = cur.get("*", 0)
    ev_2w = ev and seg == "2w"

    def spark(mk):
        return [f.get(mk, 0) / d for f, d in zip(seq, days)]

    def row(mk, n):
        return {"n": n, "c1": _pct(n, base1.get(mk)) if base1 else None,
                "c2": _pct(n, base2.get(mk)) if base2 else None, "spark": spark(mk)}
    total = row("*", tot)
    makers = []
    for mk in set().union(*seq) - {"*"}:
        n = cur.get(mk, 0)
        r = {"maker": mk, "name": pretty(mk, ev_2w), "share": n / tot * 100 if tot else None, **row(mk, n)}
        if ev:
            r["key"] = is_key(seg, mk)
        if ev_cur is not None:
            r["ev_share"] = ev_cur.get(mk, 0) / n * 100 if n > 0 else None
        if ev_2w:
            r["type"] = "motorcycle" if is_motorcycle(mk) else "scooter"
        makers.append(r)
    makers.sort(key=lambda r: (-r["n"], -sum(r["spark"]), r["name"]))
    for i, r in enumerate(makers):
        r["rank"] = i + 1
    out = {"total": total, "makers": makers,
           "ev_share": ev_cur.get("*", 0) / tot * 100 if ev_cur is not None and tot else None,
           "of_all": tot / all_tot * 100 if ev and all_tot else None, "types": None}
    if ev_2w:
        def split(f):  # the small makers left out of the readings sell scooters, nearly all
            moto = sum(n for mk, n in (f or {}).items() if mk != "*" and is_motorcycle(mk))
            return {"scooter": (f or {}).get("*", 0) - moto, "motorcycle": moto} if f else {}
        n_of, b1, b2 = split(cur), split(base1), split(base2)
        sparks = [split(f) for f in seq]
        market = {"scooter": SCOOTER_SHARE * all_tot if all_tot else None,
                  "motorcycle": (1 - SCOOTER_SHARE) * all_tot if all_tot else None}
        for r in makers:
            t, m = n_of[r["type"]], market[r["type"]]
            r["type_share"] = r["n"] / t * 100 if t else None
            r["all_share"] = r["n"] / m * 100 if m else None
        out["types"] = {k: {"n": n_of[k], "c1": _pct(n_of[k], b1.get(k)), "c2": _pct(n_of[k], b2.get(k)),
                            "share": n_of[k] / tot * 100 if tot else None, "type_share": 100.0 if n_of[k] else None,
                            "all_share": n_of[k] / market[k] * 100 if market[k] else None,
                            "spark": [s.get(k, 0) / d for s, d in zip(sparks, days)]} for k in n_of}
    return out


def _flow_view(db, seg: str, ev: bool, kind: str, at) -> dict:
    readings = _readings(db, seg, ev, at)
    periods = _periods(readings, kind) if len(readings) >= 2 else []
    if not periods:
        return {"empty": _not_yet(readings, kind)}
    shown = periods[-CHART[kind]:]
    per = (lambda p: (p["end"] - p["start"]).days) if kind == "day" else (lambda p: 1)
    unit = "day" if kind == "day" else "week"
    chart = {"labels": [_label(p, kind, short=True) for p in shown], "series": [
        {"name": f"Registrations per {unit}", "values": [round(_flow(p["a"], p["b"]).get("*", 0) / per(p))
                                                        for p in shown]}]}
    need = periods[-SPARK[kind]:]
    _fill(db, seg, ev, [r for p in need for r in (p["a"], p["b"])])
    flows = [_flow(p["a"], p["b"]) for p in need]
    last = need[-1]
    base1 = base2 = None
    if kind == "day":
        single = per(last) == 1
        before = need[-2] if len(need) > 1 else None
        if single and before and per(before) == 1 and before["end"] == last["start"]:
            base1 = flows[-2]
        wk = next((f for p, f in zip(need, flows) if per(p) == 1 and p["start"] == last["start"] - timedelta(days=7)),
                  None)
        base2 = wk if single else None
        cmp = [f"vs {before['start']:%a}" if base1 else "vs day before", f"vs last {last['start']:%a}"]
        cmp_long = [f"on {_label(before, kind)}" if base1 else "on the day before",
                    f"on last {last['start']:%A}"]
    else:
        if len(need) > 1 and need[-2]["end"] == last["start"]:
            base1 = flows[-2]
        prior = flows[-5:-1]
        base2 = _avg(prior) if len(prior) >= 2 else None
        cmp = ["WoW", f"vs {len(prior) if len(prior) >= 2 else 4}-wk avg"]
        cmp_long = ["on the week before", f"on the {len(prior) if len(prior) >= 2 else 4} weeks before (average)"]
    days_a, days_b = last["a"]["day"], last["b"]["day"]
    ev_cur = all_tot = None
    if not ev and seg in EV_SEGMENTS:
        rs = [r for r in _readings(db, seg, True, at) if r["day"] in (days_a, days_b)]
        if len(rs) == 2:
            _fill(db, seg, True, rs)
            ev_cur = _flow(rs[0], rs[1])
    if ev:
        rs = [r for r in _readings(db, seg, False, at) if r["day"] in (days_a, days_b)]
        all_tot = _flow(rs[0], rs[1]).get("*") if len(rs) == 2 else None
    out = _build(seg, ev, flows, [per(p) for p in need], base1, base2, ev_cur, all_tot)
    # the 7 days to the latest reading against the 7 before, for the daily tiles
    week = None
    if kind == "day":
        on = {r["day"]: r for r in readings}
        r0, r7, r14 = on.get(days_b), on.get(days_b - timedelta(days=7)), on.get(days_b - timedelta(days=14))
        if r0 and r7:
            n7 = _flow(r7, r0).get("*", 0)
            week = {"n": n7, "c": _pct(n7, _flow(r14, r7).get("*")) if r14 else None,
                    "label": f"{r7['day']:%d %b} – {days_b - timedelta(days=1):%d %b}"}
    out.update(label=_label(last, kind), cmp=cmp, cmp_long=cmp_long, chart=chart, chart_kind="bars", week=week,
               trend=f"Last {len(need)} {'days' if kind == 'day' else 'weeks'}",
               notes=[n for n in [_note(last, kind)] if n], single=per(last) == 1 if kind == "day" else True)
    return out


def _month_view(db, seg: str, ev: bool, cur: date) -> dict:
    """Full months only: the last one against the month before and a year before."""
    last = _add_months(cur, -1)
    first = _add_months(last, -12)

    def months(seg_, ev_, makers=True):
        by: dict[date, dict] = {}
        q = select(VahanMonth.maker, VahanMonth.month, VahanMonth.count).where(
            VahanMonth.segment == seg_, VahanMonth.ev.is_(ev_), VahanMonth.month >= first, VahanMonth.month <= last)
        for mk, m, n in db.execute(q):
            d = by.setdefault(m, {"*": 0})
            d["*"] += n
            if makers:
                d[mk] = n
        return by
    by = months(seg, ev)
    if last not in by:
        return {"empty": "No full month read yet."}
    seq = [by.get(_add_months(last, -i), {}) for i in range(11, -1, -1)]
    ev_cur = months(seg, True).get(last, {}) if not ev and seg in EV_SEGMENTS else None
    all_tot = months(seg, False, makers=False).get(last, {}).get("*") if ev else None
    out = _build(seg, ev, seq, [1] * 12, by.get(_add_months(last, -1)), by.get(first), ev_cur, all_tot)
    totals = dict(db.execute(select(VahanMonth.month, func.sum(VahanMonth.count)).where(
        VahanMonth.segment == seg, VahanMonth.ev.is_(ev), VahanMonth.month >= date(cur.year - 1, 1, 1))
        .group_by(VahanMonth.month)).all())
    years = [y for y in (cur.year - 1, cur.year) if any(date(y, i, 1) in totals and date(y, i, 1) < cur
                                                       for i in range(1, 13))]
    chart = {"labels": [m.title() for m in MONTHS], "series": [
        {"name": str(y), "values": [int(totals[date(y, i, 1)]) if date(y, i, 1) in totals and date(y, i, 1) < cur
                                    else None for i in range(1, 13)]} for y in years]}
    out.update(label=f"{last:%B %Y}", cmp=["MoM", "YoY"],
               cmp_long=[f"on {_add_months(last, -1):%B}", f"on {first:%B %Y}"], chart=chart, chart_kind="line",
               week=None, trend="Last 12 months", notes=[], single=True)
    return out


def view(db, seg: str = "all", ev: bool = False, period: str = "week") -> dict | None:
    """Everything the registrations page shows for a segment and period (day, week or month): the latest period's
    total and makers, the comparisons, the chart. None before anything is read. Kept until the next read."""
    at = read_at(db)
    if at is None and not db.scalar(select(func.count()).select_from(VahanMonth)):
        return None
    key = ("view", seg, ev, period, at)
    if key not in _cache:
        if period == "month":
            v = _month_view(db, seg, ev, (at or datetime.now()).date().replace(day=1))
        else:
            v = _flow_view(db, seg, ev, period, at)
        v.update(seg=seg, ev=ev, period=period, read_at=at)
        _cache[key] = v
    return _cache[key]


def default_period(db) -> str:
    """Weeks once a full week of readings is in, else days once there's one, else months."""
    for p in ("week", "day"):
        v = view(db, "all", False, p)
        if v and not v.get("empty"):
            return p
    return "month"


def company_series(db, makers: list[str], months: int = 25) -> dict | None:
    """A company's registrations (its Vahan makers added up): month by month, all vehicles and EV, by segment."""
    if not makers:
        return None
    cur = db.scalar(select(func.max(VahanMonth.month)).where(VahanMonth.segment == "all"))
    if cur is None:
        return None
    start = _add_months(cur, -months + 1)
    rows = db.execute(select(VahanMonth.segment, VahanMonth.ev, VahanMonth.month, func.sum(VahanMonth.count))
                      .where(VahanMonth.maker.in_(makers), VahanMonth.month >= start)
                      .group_by(VahanMonth.segment, VahanMonth.ev, VahanMonth.month)).all()
    if not rows:
        return None
    s: dict[tuple[str, bool], dict[date, int]] = {}
    for seg, ev, m, n in rows:
        s.setdefault((seg, ev), {})[m] = int(n)
    allv = s.get(("all", False), {})
    last = _add_months(cur, -1)
    ly = date(last.year - 1, last.month, 1)
    segs = []
    for k in SEGMENTS:
        if k == "all":
            continue
        v = s.get((k, False), {}).get(last, 0)
        if v:
            segs.append({"seg": k, "label": SEGMENTS[k][0], "last": v, "ev": s.get((k, True), {}).get(last, 0)})
    years = sorted({m.year for m in allv}, reverse=True)[:2]
    return {"cur": cur, "last": last, "mtd": allv.get(cur, 0), "last_n": allv.get(last, 0), "ly_n": allv.get(ly, 0),
            "yoy": _pct(allv.get(last, 0), allv.get(ly)), "mom": _pct(allv.get(last, 0), allv.get(_add_months(last, -1))),
            "ev_last": s.get(("all", True), {}).get(last, 0), "segments": segs,
            "chart": {"labels": [m.title() for m in MONTHS], "series": [
                {"name": str(y), "values": [allv.get(date(y, i, 1)) if date(y, i, 1) < cur else None
                                            for i in range(1, 13)]} for y in years]},
            "months": [(m, allv.get(m, 0), s.get(("all", True), {}).get(m, 0))
                       for m in sorted(allv, reverse=True)[:13]]}
