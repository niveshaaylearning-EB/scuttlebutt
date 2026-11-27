import re
from datetime import date, datetime

# ---------------------------------------------------------------- text helpers

def clean(v) -> str | None:
    """Excel cell -> trimmed string or None."""
    if v is None:
        return None
    if isinstance(v, float) and v.is_integer():
        v = int(v)
    s = str(v).replace(" ", " ").replace("�", "-").strip()
    s = re.sub(r"[ \t]+", " ", s)
    if s.lower() in ("", "n.a.", "n.a", "na", "-", "none", "nan", "nil"):
        return None
    return s


def norm_key(s: str | None) -> str:
    return re.sub(r"[^a-z0-9]", "", (s or "").lower())


def normalize_phone(v) -> str | None:
    """Turn 9876543210.0 / '91-9876543210' / 'Phone : 022 - 1234 5678' into readable text."""
    if v is None:
        return None
    if isinstance(v, float) and v.is_integer():
        v = int(v)
    s = clean(v)
    if not s:
        return None
    s = re.sub(r"(?i)^(phone|mobile|mob|tel|ph)\s*[:.\-]?\s*", "", s)
    s = s.replace("\n", ", ").replace(" | ", ", ").replace("|", ", ")
    return s.strip(" ,") or None


def phone_key(v) -> str | None:
    """Last 10 digits of the first number - used for duplicate detection."""
    s = normalize_phone(v)
    if not s:
        return None
    first = re.split(r"[,/;]", s)[0]
    digits = re.sub(r"\D", "", first)
    if len(digits) < 8:
        return None
    return digits[-10:]


EMAIL_RE = re.compile(r"[\w.+\-]+@[\w\-]+\.[\w.\-]+")


def extract_email(s: str | None) -> str | None:
    if not s:
        return None
    m = EMAIL_RE.search(s)
    return m.group(0) if m else None


def looks_like_url(s: str | None) -> bool:
    return bool(s) and bool(re.match(r"(?i)^(https?://|www\.)|^[\w\-]+\.(com|in|org|net|co\.in|io)(/|$)", s.strip()))


# Event listing / ticketing / social sites: a link there is "where we found it", not the event's own website
LISTING_HOSTS = re.compile(
    r"(^|\.)(allevents\.in|tradeindia\.com|10times\.com|eventbrite\.\w+|expomap\.ru|tradefairdates\.com|eventseye\.com|"
    r"showsbee\.com|globaltradefairs\.com|biztradeshows\.com|exhibitionsindia\.\w+|exhibition\.org\.in|onexhib\.com|"
    r"theexpoco\.com|exiwik\.com|internationalconference\.info|conferencealerts\.\w+|townscript\.com|insider\.in|"
    r"district\.in|bookmyshow\.com|meraevents\.com|konfhub\.com|indiamart\.com|justdial\.com|facebook\.com|"
    r"linkedin\.com|instagram\.com|twitter\.com|x\.com|youtube\.com|wikipedia\.org|google\.\w+|bing\.com|"
    r"tradeshowz\.com|eventsfy\.\w+|fairsandexpos\.\w+|indianholiday\.com|expotobi\.com|ntradeshows\.com|"
    r"eventbrite\.co\.in|lu\.ma|commudle\.com|unstop\.com)$", re.I)


def is_listing_url(url: str | None) -> bool:
    """True for a listing-site page. TradeIndia's per-fair microsites (tradeshows.tradeindia.com/<fair>/) count as
    the fair's own site: that's the website the organiser registered there."""
    if not url:
        return False
    host = re.sub(r"^https?://", "", url.strip(), flags=re.I).split("/")[0].split(":")[0].lower()
    if host == "tradeshows.tradeindia.com":
        return False
    return bool(LISTING_HOSTS.search(host))


def split_names(s: str | None) -> list[str]:
    if not s:
        return []
    parts = re.split(r"\s*(?:&|,|/|\band\b|\+)\s*", s, flags=re.I)
    return [p.strip() for p in parts if p and p.strip()]


# ---------------------------------------------------------------- dates

def to_date(v) -> date | None:
    if v is None or v == "":
        return None
    if isinstance(v, datetime):
        return v.date()
    if isinstance(v, date):
        return v
    s = str(v).strip()
    for fmt in ("%Y-%m-%d", "%d/%m/%Y", "%d-%m-%Y", "%d.%m.%Y", "%d %b %Y", "%d %B %Y", "%b %d, %Y", "%B %d, %Y"):
        try:
            d = datetime.strptime(s, fmt).date()
            if 2000 <= d.year <= 2100:
                return d
        except ValueError:
            continue
    return None


MONTHS = {
    "jan": 1, "january": 1, "feb": 2, "february": 2, "mar": 3, "march": 3, "apr": 4, "april": 4,
    "may": 5, "jun": 6, "june": 6, "jul": 7, "july": 7, "aug": 8, "august": 8, "sep": 9, "sept": 9,
    "september": 9, "oct": 10, "october": 10, "nov": 11, "november": 11, "dec": 12, "december": 12,
}


def parse_date_range(text, default_year: int | None = None) -> tuple[date | None, date | None]:
    """Parse free-text ranges such as 'Oct 29 - Nov 1, 2026', '5 - 7 june 2024 @ 9:30 am',
    '25-26-27 June 2024', '7th - 9th June 2024', 'Nov 14, 2026', '2nd September'."""
    if text is None:
        return None, None
    if isinstance(text, (datetime, date)):
        d = to_date(text)
        return d, d
    s = str(text).lower()
    s = s.split("@")[0]
    s = re.sub(r"\d{1,2}[:.]\d{2}\s*(am|pm)?|\b\d{1,2}\s*(am|pm)\b", " ", s)
    years = [int(y) for y in re.findall(r"\b(20\d{2})\b", s)]
    s = re.sub(r"\b20\d{2}\b", " ", s)
    tokens = re.findall(r"[a-z]+|\d+", s)
    items = []  # ('d', n) or ('m', n)
    for t in tokens:
        if t.isdigit():
            n = int(t)
            if 1 <= n <= 31:
                items.append(("d", n))
        elif t in MONTHS:
            items.append(("m", MONTHS[t]))
    if not any(k == "m" for k, _ in items):
        return None, None
    pairs = []  # (day, month)
    first_kind = next((k for k, _ in items), None)
    if first_kind == "m":  # month-first: "Oct 29 - Nov 1"
        cur_m = None
        for k, n in items:
            if k == "m":
                cur_m = n
            elif cur_m:
                pairs.append((n, cur_m))
    else:  # day-first: "5 - 7 june", "28th Feb"
        pending = []
        for k, n in items:
            if k == "d":
                pending.append(n)
            else:
                for d in pending:
                    pairs.append((d, n))
                pending = []
        if pending and pairs:
            pairs.extend((d, pairs[-1][1]) for d in pending)
    if not pairs:
        return None, None
    end_year = years[-1] if years else (default_year or date.today().year)
    start_year = years[0] if len(years) > 1 else end_year
    (d1, m1), (d2, m2) = pairs[0], pairs[-1]
    if len(years) <= 1 and m1 > m2:
        start_year = end_year - 1
    try:
        start = date(start_year, m1, d1)
        end = date(end_year, m2, d2)
    except ValueError:
        return None, None
    if end < start:
        end = start
    return start, end


def fy_quarter(d: date | None = None) -> str:
    """Indian financial-year quarter label: Oct 2026 -> 'Q3FY27' (FY runs April-March)."""
    d = d or date.today()
    fy = d.year + 1 if d.month >= 4 else d.year
    q = (d.month - 4) % 12 // 3 + 1
    return f"Q{q}FY{fy % 100:02d}"


def quarter_key(q: str) -> tuple[int, int]:
    m = re.match(r"Q([1-4])FY(\d{2})", q or "")
    return (int(m.group(2)), int(m.group(1))) if m else (0, 0)


def next_quarter(q: str) -> str:
    fy, n = quarter_key(q)
    return f"Q1FY{fy + 1:02d}" if n == 4 else f"Q{n + 1}FY{fy:02d}"


def fmt_range(a: date | None, b: date | None) -> str:
    if not a:
        return ""
    if not b or a == b:
        return a.strftime("%d %b %Y")
    if a.year == b.year and a.month == b.month:
        return f"{a.day}-{b.day} {a.strftime('%b %Y')}"
    if a.year == b.year:
        return f"{a.strftime('%d %b')} - {b.strftime('%d %b %Y')}"
    return f"{a.strftime('%d %b %Y')} - {b.strftime('%d %b %Y')}"


# ---------------------------------------------------------------- Indian states

STATES = [
    "Andaman and Nicobar Islands", "Andhra Pradesh", "Arunachal Pradesh", "Assam", "Bihar", "Chandigarh",
    "Chhattisgarh", "Dadra and Nagar Haveli and Daman and Diu", "Delhi", "Goa", "Gujarat", "Haryana",
    "Himachal Pradesh", "Jammu and Kashmir", "Jharkhand", "Karnataka", "Kerala", "Ladakh", "Lakshadweep",
    "Madhya Pradesh", "Maharashtra", "Manipur", "Meghalaya", "Mizoram", "Nagaland", "Odisha", "Puducherry",
    "Punjab", "Rajasthan", "Sikkim", "Tamil Nadu", "Telangana", "Tripura", "Uttar Pradesh", "Uttarakhand",
    "West Bengal",
]

_STATE_ALIASES = {
    "new delhi": "Delhi", "nct of delhi": "Delhi", "orissa": "Odisha", "pondicherry": "Puducherry",
    "uttaranchal": "Uttarakhand", "chattisgarh": "Chhattisgarh", "chhottisgarh": "Chhattisgarh",
    "gujrat": "Gujarat", "maharastra": "Maharashtra", "tamilnadu": "Tamil Nadu", "j&k": "Jammu and Kashmir",
    "up": "Uttar Pradesh", "mp": "Madhya Pradesh", "wb": "West Bengal", "ap": "Andhra Pradesh",
    "dl": "Delhi", "mh": "Maharashtra", "ka": "Karnataka", "tn": "Tamil Nadu", "ts": "Telangana",
    "tg": "Telangana", "gj": "Gujarat", "rj": "Rajasthan", "hr": "Haryana", "pb": "Punjab", "kl": "Kerala",
}


def canonical_state(s: str | None) -> str | None:
    if not s:
        return None
    k = s.strip().lower().rstrip(".")
    if k in _STATE_ALIASES:
        return _STATE_ALIASES[k]
    for st in STATES:
        if st.lower() == k:
            return st
    return None


# First 3 digits overrides, then first 2 digits
_PIN3 = {
    "160": "Chandigarh", "403": "Goa", "605": "Puducherry", "737": "Sikkim", "744": "Andaman and Nicobar Islands",
    "682": "Kerala", "194": "Ladakh", "396": "Gujarat",
    "790": "Arunachal Pradesh", "791": "Arunachal Pradesh", "792": "Arunachal Pradesh",
    "793": "Meghalaya", "794": "Meghalaya", "795": "Manipur", "796": "Mizoram",
    "797": "Nagaland", "798": "Nagaland", "799": "Tripura",
    "244": "Uttarakhand", "246": "Uttarakhand", "247": "Uttarakhand", "248": "Uttarakhand",
    "249": "Uttarakhand", "262": "Uttarakhand", "263": "Uttarakhand",
    "500": "Telangana", "501": "Telangana", "502": "Telangana", "503": "Telangana", "504": "Telangana",
    "505": "Telangana", "506": "Telangana", "507": "Telangana", "508": "Telangana", "509": "Telangana",
    "490": "Chhattisgarh", "491": "Chhattisgarh", "492": "Chhattisgarh", "493": "Chhattisgarh",
    "494": "Chhattisgarh", "495": "Chhattisgarh", "496": "Chhattisgarh", "497": "Chhattisgarh",
}
for _p in range(814, 836):
    _PIN3[str(_p)] = "Jharkhand"

_PIN2 = {
    "11": "Delhi", "12": "Haryana", "13": "Haryana", "14": "Punjab", "15": "Punjab", "16": "Punjab",
    "17": "Himachal Pradesh", "18": "Jammu and Kashmir", "19": "Jammu and Kashmir",
    "20": "Uttar Pradesh", "21": "Uttar Pradesh", "22": "Uttar Pradesh", "23": "Uttar Pradesh",
    "24": "Uttar Pradesh", "25": "Uttar Pradesh", "26": "Uttar Pradesh", "27": "Uttar Pradesh",
    "28": "Uttar Pradesh", "30": "Rajasthan", "31": "Rajasthan", "32": "Rajasthan", "33": "Rajasthan",
    "34": "Rajasthan", "36": "Gujarat", "37": "Gujarat", "38": "Gujarat", "39": "Gujarat",
    "40": "Maharashtra", "41": "Maharashtra", "42": "Maharashtra", "43": "Maharashtra", "44": "Maharashtra",
    "45": "Madhya Pradesh", "46": "Madhya Pradesh", "47": "Madhya Pradesh", "48": "Madhya Pradesh",
    "49": "Chhattisgarh", "50": "Telangana", "51": "Andhra Pradesh", "52": "Andhra Pradesh",
    "53": "Andhra Pradesh", "56": "Karnataka", "57": "Karnataka", "58": "Karnataka", "59": "Karnataka",
    "60": "Tamil Nadu", "61": "Tamil Nadu", "62": "Tamil Nadu", "63": "Tamil Nadu", "64": "Tamil Nadu",
    "67": "Kerala", "68": "Kerala", "69": "Kerala", "70": "West Bengal", "71": "West Bengal",
    "72": "West Bengal", "73": "West Bengal", "74": "West Bengal", "75": "Odisha", "76": "Odisha",
    "77": "Odisha", "78": "Assam", "80": "Bihar", "81": "Bihar", "82": "Bihar", "83": "Jharkhand",
    "84": "Bihar", "85": "Bihar",
}

PIN_RE = re.compile(r"(?<!\d)([1-8]\d{2})\s?(\d{3})(?!\d)")


def extract_pincode(s: str | None) -> str | None:
    if not s:
        return None
    found = PIN_RE.findall(s)
    return (found[-1][0] + found[-1][1]) if found else None


def state_from_pincode(pin: str | None) -> str | None:
    if not pin or len(pin) != 6:
        return None
    return _PIN3.get(pin[:3]) or _PIN2.get(pin[:2])


CITY_STATE = {
    "delhi": "Delhi", "new delhi": "Delhi", "dwarka": "Delhi", "noida": "Uttar Pradesh",
    "greater noida": "Uttar Pradesh", "ghaziabad": "Uttar Pradesh", "gurugram": "Haryana", "gurgaon": "Haryana",
    "faridabad": "Haryana", "sonipat": "Haryana", "panipat": "Haryana", "mumbai": "Maharashtra",
    "navi mumbai": "Maharashtra", "thane": "Maharashtra", "pune": "Maharashtra", "nagpur": "Maharashtra",
    "nashik": "Maharashtra", "aurangabad": "Maharashtra", "kolhapur": "Maharashtra", "vasai": "Maharashtra",
    "bengaluru": "Karnataka", "bangalore": "Karnataka", "mysuru": "Karnataka", "mysore": "Karnataka",
    "mangaluru": "Karnataka", "mangalore": "Karnataka", "hubli": "Karnataka", "chennai": "Tamil Nadu",
    "coimbatore": "Tamil Nadu", "madurai": "Tamil Nadu", "tiruppur": "Tamil Nadu", "trichy": "Tamil Nadu",
    "hyderabad": "Telangana", "hydrebad": "Telangana", "secunderabad": "Telangana",
    "visakhapatnam": "Andhra Pradesh", "vijayawada": "Andhra Pradesh", "tirupati": "Andhra Pradesh",
    "ahmedabad": "Gujarat", "ahemdabad": "Gujarat", "ahmadabad": "Gujarat", "gandhinagar": "Gujarat",
    "gandinagar": "Gujarat", "surat": "Gujarat", "vadodara": "Gujarat", "baroda": "Gujarat", "rajkot": "Gujarat",
    "vapi": "Gujarat", "morbi": "Gujarat", "kolkata": "West Bengal", "howrah": "West Bengal",
    "siliguri": "West Bengal", "jaipur": "Rajasthan", "jodhpur": "Rajasthan", "udaipur": "Rajasthan",
    "kota": "Rajasthan", "lucknow": "Uttar Pradesh", "kanpur": "Uttar Pradesh", "agra": "Uttar Pradesh",
    "varanasi": "Uttar Pradesh", "meerut": "Uttar Pradesh", "prayagraj": "Uttar Pradesh",
    "chandigarh": "Chandigarh", "mohali": "Punjab", "ludhiana": "Punjab", "amritsar": "Punjab",
    "jalandhar": "Punjab", "indore": "Madhya Pradesh", "bhopal": "Madhya Pradesh", "gwalior": "Madhya Pradesh",
    "jabalpur": "Madhya Pradesh", "raipur": "Chhattisgarh", "bhubaneswar": "Odisha", "cuttack": "Odisha",
    "patna": "Bihar", "ranchi": "Jharkhand", "jamshedpur": "Jharkhand", "guwahati": "Assam",
    "kochi": "Kerala", "cochin": "Kerala", "thiruvananthapuram": "Kerala", "trivandrum": "Kerala",
    "kozhikode": "Kerala", "goa": "Goa", "panaji": "Goa", "dehradun": "Uttarakhand", "haridwar": "Uttarakhand",
    "shimla": "Himachal Pradesh", "jammu": "Jammu and Kashmir", "srinagar": "Jammu and Kashmir",
}


def state_from_city(city: str | None) -> str | None:
    if not city:
        return None
    k = city.strip().lower()
    return CITY_STATE.get(k) or canonical_state(city)


def guess_state(address: str | None = None, city: str | None = None) -> str | None:
    st = state_from_pincode(extract_pincode(address))
    if st:
        return st
    st = state_from_city(city)
    if st:
        return st
    if address:
        low = address.lower()
        for name in sorted(STATES, key=len, reverse=True):
            if name.lower() in low:
                return name
        for c, st in CITY_STATE.items():
            if re.search(rf"\b{re.escape(c)}\b", low):
                return st
    return None


def guess_city(address: str | None) -> str | None:
    if not address:
        return None
    low = address.lower()
    best = None
    for c in CITY_STATE:
        m = re.search(rf"\b{re.escape(c)}\b", low)
        if m and (best is None or m.start() > best[1]):
            best = (c, m.start())
    return best[0].title() if best else None


def city_from_address(address: str | None) -> str | None:
    """Known city if we can spot one, else the address part just before the state / pincode."""
    known = guess_city(address)
    if known or not address:
        return known
    segs = [s.strip() for s in re.split(r"[,\n|]", address) if s.strip()]
    cleaned = []
    for s in segs:
        s2 = PIN_RE.sub("", s).strip(" -")
        if not s2 or s2.lower() == "india" or canonical_state(s2):
            continue
        st = next((x for x in STATES if s2.lower().endswith(x.lower())), None)
        if st:
            s2 = s2[: -len(st)].strip(" -")
            # "West Tripura", "South Goa" -> a district of the state, not a city
            if not s2 or s2.lower() in ("west", "east", "north", "south", "central", "new"):
                continue
        cleaned.append(s2)
    if not cleaned:
        return None
    cand = re.sub(r"(?i)^(district|dist\.?)\s*[:\-]?\s*", "", cleaned[-1]).strip()
    return cand.title() if cand and len(cand) <= 30 and not re.search(r"\d", cand) else None


MAJOR_CITIES = [
    "Delhi", "Mumbai", "Bengaluru", "Hyderabad", "Chennai", "Kolkata", "Pune", "Ahmedabad", "Gurugram",
    "Noida", "Jaipur", "Lucknow", "Chandigarh", "Surat", "Kochi", "Indore", "Nagpur", "Bhopal",
    "Coimbatore", "Vadodara", "Ludhiana", "Kanpur", "Patna", "Bhubaneswar", "Visakhapatnam", "Guwahati",
    "Dehradun", "Raipur", "Ranchi", "Thiruvananthapuram", "Mysuru", "Nashik", "Rajkot", "Madurai",
    "Varanasi", "Agra", "Amritsar", "Jodhpur", "Udaipur", "Mangaluru", "Goa", "Vijayawada",
]
