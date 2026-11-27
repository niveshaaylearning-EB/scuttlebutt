"""Read a brand's own store-locator page (live URL or a saved .html file) and pull out its stores.

Works on most sites without brand-specific code: it walks every JSON blob embedded in the page looking
for objects that carry an address with an Indian pincode, and falls back to visible text blocks.
"""
import html as htmllib
import json
import re

import httpx
from bs4 import BeautifulSoup

from . import config
from .utils import city_from_address, extract_pincode, guess_state, normalize_phone

PIN = re.compile(r"(?<!\d)[1-8]\d{2}\s?\d{3}(?!\d)")
PHONE = re.compile(r"(?:\+?91[\s-]?)?(?:0\d{2,4}[\s-]?\d{6,8}|[6-9]\d{4}[\s-]?\d{5})")
NAME_KEYS = ("name", "storename", "store_name", "title", "outletname", "label", "displayname", "heading")
ADDR_KEYS = ("address", "fulladdress", "full_address", "storeaddress", "address1", "addressline", "formattedaddress", "location")
LAT_KEYS = ("lat", "latitude")
LNG_KEYS = ("lng", "lon", "long", "longitude")
# footer / contact blocks that look like an address but aren't a store
NOT_A_STORE = re.compile(r"(?i)^\s*(get in touch|contact( us)?|customer (care|support|service)|write to us|call us|"
                         r"reach us|registered office|corporate office|follow us|toll[- ]free)\b")


class PageBlocked(Exception):
    pass


def fetch_page(url: str) -> str:
    r = httpx.get(url, headers={"User-Agent": config.BROWSER_UA, "Accept-Language": "en-IN,en"},
                  timeout=40, follow_redirects=True)
    if r.status_code in (403, 429) or len(r.text) < 500:
        raise PageBlocked(f"{url} refused automated access (HTTP {r.status_code}).")
    return r.text


def _text(v) -> str | None:
    """Values can be plain strings or {'text': ...} style objects."""
    if isinstance(v, str):
        return v.strip() or None
    if isinstance(v, dict):
        for k in ("text", "value", "label", "name", "title"):
            if isinstance(v.get(k), str):
                return v[k].strip() or None
        for k in ("title", "label", "name"):  # e.g. {"title": {"text": "DailyObjects Store"}}
            if isinstance(v.get(k), dict):
                return _text(v[k])
    if isinstance(v, list):
        parts = [_text(x) for x in v]
        parts = [p for p in parts if p]
        return ", ".join(parts) or None
    return None


def _norm(k: str) -> str:
    return re.sub(r"[^a-z0-9_]", "", k.lower())


def _address_from(d: dict) -> str | None:
    for k, v in d.items():
        if _norm(k) in ADDR_KEYS:
            if isinstance(v, dict) and not _text(v):  # schema.org PostalAddress style
                parts = [v.get(x) for x in ("streetAddress", "addressLocality", "addressRegion", "postalCode")]
                t = ", ".join(str(p) for p in parts if p)
            else:
                t = _text(v)
            if t and PIN.search(t):
                return t
    # address split across fields
    pieces = [str(d.get(k)) for k in ("address1", "address2", "line1", "line2", "street", "area", "city", "state",
                                       "pincode", "pin", "zip", "postalcode", "postal_code") if d.get(k)]
    joined = ", ".join(pieces)
    return joined if PIN.search(joined) else None


def _find_number(d: dict, keys) -> float | None:
    for k, v in d.items():
        if _norm(k) in keys:
            try:
                f = float(v)
                if f != 0:
                    return f
            except (TypeError, ValueError):
                pass
    return None


def _stores_from_json(obj, out: list):
    stack = [obj]
    while stack:
        x = stack.pop()
        if isinstance(x, list):
            stack.extend(x)
        elif isinstance(x, dict):
            addr = _address_from(x)
            if addr:
                name = None
                for k, v in x.items():
                    if _norm(k) in NAME_KEYS and _text(v):
                        name = _text(v)
                        break
                blob = json.dumps(x, ensure_ascii=False)
                phone_m = PHONE.search(re.sub(r"\d{9,}(?=\D*\.(?:jpg|png|webp))", "", blob.replace(addr, "")))
                category = next((_text(v) for k, v in x.items()
                                 if _norm(k) in ("category", "type", "storetype", "store_type", "channel")), None)
                out.append({"name": name, "address": addr, "phone": phone_m.group(0) if phone_m else None,
                            "lat": _find_number(x, LAT_KEYS), "lng": _find_number(x, LNG_KEYS),
                            "category": category})
                continue  # don't descend into a store object
            stack.extend(x.values())


def _json_blobs(html: str):
    soup = BeautifulSoup(html, "html.parser")
    for s in soup.find_all("script"):
        txt = (s.string or s.get_text() or "").strip()
        if not txt:
            continue
        candidates = [txt]
        # JS assignments like window.__STATE__ = {...};
        candidates += re.findall(r"=\s*(\{.*\}|\[.*\])\s*;?\s*$", txt, flags=re.S)
        for c in candidates:
            try:
                yield json.loads(c)
                break
            except ValueError:
                continue
        # Angular / Next "escaped" JSON inside strings
        if "&q;" in txt:
            try:
                yield json.loads(txt.replace("&q;", '"').replace("&a;", "&").replace("&s;", "'").replace("&l;", "<").replace("&g;", ">"))
            except ValueError:
                pass


TEL = re.compile(r"^tel:", re.I)
HEADINGS = ["h1", "h2", "h3", "h4", "h5", "h6"]


def _stores_from_text(html: str, out: list):
    """Visible-text fallback: each pincode -> the smallest page block holding a heading or a phone link."""
    soup = BeautifulSoup(html, "html.parser")
    for s in soup(["script", "style", "noscript", "svg"]):
        s.decompose()
    for s in soup.select('[style*="display:none"], [style*="display: none"]'):
        s.decompose()
    seen = set()
    for el in soup.find_all(string=PIN):
        if el.parent is None or el.parent.name in ("title", "option"):
            continue
        block = el.parent
        for _ in range(7):
            if block.find(HEADINGS) or block.find("a", href=TEL) or block.parent is None:
                break
            block = block.parent
        text = block.get_text(" | ", strip=True)
        if len(text) > 900 or id(block) in seen:
            continue
        seen.add(id(block))
        parts = [p.strip(" ,") for p in text.split("|") if p.strip(" ,")]
        head = block.find(HEADINGS)
        name = head.get_text(" ", strip=True) if head else None
        addr_el = block.find("address") or block.find(class_=re.compile("addr", re.I))
        if addr_el is not None and PIN.search(addr_el.get_text(" ", strip=True)):
            addr = ", ".join(p.strip(" ,") for p in addr_el.get_text("|", strip=True).split("|") if p.strip(" ,"))
        else:
            addr_idx = next((i for i, p in enumerate(parts) if PIN.search(p)), None)
            if addr_idx is None:
                continue
            start = 1 if (name and parts and parts[0] == name) or (not name and addr_idx > 0) else 0
            if not name and addr_idx > 0:
                name = parts[0]
            addr = ", ".join(parts[start:addr_idx + 1])
        tel = block.find("a", href=TEL)
        phone = re.sub(r"^tel:", "", tel["href"], flags=re.I).strip() if tel else None
        if not phone:
            ph = PHONE.search(text.replace(addr, ""))
            phone = ph.group(0) if ph else None
        out.append({"name": name, "address": re.sub(r",\s*,", ",", addr), "phone": phone, "lat": None, "lng": None,
                    "category": None})


# points across India for locator feeds that only return the nearest few dozen stores per request
SWEEP = [(28.61, 77.21), (19.08, 72.88), (12.97, 77.59), (13.08, 80.27), (22.57, 88.36), (17.39, 78.49),
         (23.02, 72.57), (18.52, 73.86), (26.91, 75.79), (26.85, 80.95), (22.72, 75.86), (21.15, 79.09),
         (30.73, 76.78), (11.02, 76.96), (9.93, 76.27), (25.59, 85.14), (20.30, 85.82), (26.14, 91.74),
         (23.26, 77.41), (21.25, 81.63), (17.69, 83.22), (15.30, 74.12), (31.63, 74.87), (32.73, 74.86),
         (27.18, 78.01), (25.32, 82.97), (16.51, 80.65), (12.30, 76.64), (24.58, 73.71), (29.95, 78.16),
         (22.31, 73.18), (21.17, 72.83), (15.85, 74.50), (10.79, 78.70), (8.52, 76.94)]


def _wpsl_stores(url: str) -> list[dict]:
    """Sites on the 'WP Store Locator' plugin load stores from WordPress's own JSON endpoint (what the page itself
    calls). It returns only the nearest few dozen per request, so ask from points across India and merge."""
    import time
    from urllib.parse import urlparse
    u = urlparse(url)
    rows_by_id: dict = {}

    def ask(lat, lng, radius):
        r = httpx.get(f"{u.scheme}://{u.netloc}/wp-admin/admin-ajax.php",
                      params={"action": "store_search", "lat": str(lat), "lng": str(lng), "max_results": "500",
                              "search_radius": str(radius)},
                      headers={"User-Agent": config.BROWSER_UA, "Accept": "application/json", "Referer": url},
                      timeout=40, follow_redirects=True)
        try:
            data = r.json() if r.status_code == 200 else []
        except ValueError:
            data = []
        for s in data if isinstance(data, list) else []:
            rows_by_id.setdefault(s.get("id") or (s.get("store"), s.get("address")), s)
        return len(data) if isinstance(data, list) else 0

    first = ask(22.5, 79, 3000)
    if first >= 20:  # capped: sweep the country
        for lat, lng in SWEEP:
            time.sleep(0.4)
            ask(lat, lng, 500)
    out = []
    for s in rows_by_id.values():
        parts = [s.get("address"), s.get("address2"), s.get("city"), s.get("state"), s.get("zip")]
        addr = ", ".join(htmllib.unescape(str(p)).strip() for p in parts if p and str(p).strip())
        if not addr:
            continue
        try:
            lat, lng = float(s.get("lat")), float(s.get("lng"))
        except (TypeError, ValueError):
            lat = lng = None
        out.append({"name": htmllib.unescape(s.get("store") or "").strip() or None, "address": addr,
                    "phone": s.get("phone") or None, "lat": lat, "lng": lng, "category": s.get("cat") or None})
    return out


def _page_urls(url: str, html: str, cap: int) -> list[str]:
    """Listing split over pages (?page=2 … ?page=128): the addresses of the other pages."""
    from urllib.parse import parse_qs, urlencode, urljoin, urlparse, urlunparse
    base = urlparse(url)
    top = 1
    for href in re.findall(r'href="([^"]*[?&]page=\d+[^"]*)"', html):
        full = urlparse(urljoin(url, htmllib.unescape(href)))
        if full.netloc == base.netloc and full.path.rstrip("/") == base.path.rstrip("/"):
            try:
                top = max(top, int(parse_qs(full.query)["page"][0]))
            except (KeyError, ValueError):
                pass
    q = parse_qs(base.query)
    pages = []
    for n in range(2, min(top, cap) + 1):
        q["page"] = [str(n)]
        pages.append(urlunparse(base._replace(query=urlencode(q, doseq=True))))
    return pages


def _dms(v) -> float | None:
    """32°40'34.36"N -> 32.676; plain numbers pass through."""
    if v in (None, ""):
        return None
    try:
        return float(v)
    except (TypeError, ValueError):
        pass
    m = re.match(r"\s*(\d+)°\s*(\d+)'\s*([\d.]+)\"?\s*([NSEW])", str(v))
    if not m:
        return None
    x = int(m.group(1)) + int(m.group(2)) / 60 + float(m.group(3)) / 3600
    return -x if m.group(4) in "SW" else x


def _ultraviolette(url: str) -> list[dict]:
    """Ultraviolette's /location page shows a dozen Space Stations; its test-ride page loads the full dealer list
    (every country) from the brand's own public endpoint. Keep India's operational ones."""
    r = httpx.post("https://0daefn5hgj.execute-api.ap-south-1.amazonaws.com/prod/getdealerlocations", json={},
                   headers={"User-Agent": config.BROWSER_UA, "Origin": "https://www.ultraviolette.com",
                            "Referer": "https://www.ultraviolette.com/testride"}, timeout=40)
    r.raise_for_status()
    data = r.json()
    rows = data if isinstance(data, list) else next((v for v in data.values() if isinstance(v, list)), [])
    out = []
    for d in rows:
        if (d.get("country") or "").strip().lower() != "india" or d.get("operational") is False:
            continue
        loc = d.get("location") or {}
        kind = (d.get("dealer_type") or "Space Station").title().replace("Uv ", "")
        out.append({"name": f"Ultraviolette {kind} - {(d.get('name') or d.get('city') or '').title()}",
                    "address": ", ".join(p for p in (d.get("address"), d.get("city"), d.get("state")) if p),
                    "phone": d.get("contact"), "lat": _dms(loc.get("latitude")), "lng": _dms(loc.get("longitude")),
                    "category": None})
    return _finish(out, "Ultraviolette")


# brands whose full list sits behind their own public endpoint instead of the locator page
BRAND_FEEDS = {"ultraviolette.com": _ultraviolette}


def read_store_site(url: str, brand: str, max_pages: int = 200) -> list[dict]:
    """Every store a brand's locator lists: the page itself, the WP Store Locator feed if the site uses it, and the
    other pages of a paged listing. Raises PageBlocked if the site refuses."""
    import time
    from urllib.parse import urlparse
    host = urlparse(url).netloc.lower().removeprefix("www.")
    if host in BRAND_FEEDS:
        stores = BRAND_FEEDS[host](url)
        if stores:
            return stores
    html = fetch_page(url)
    found: list[dict] = []
    if "wp-store-locator" in html or "wpsl" in html:
        found = _wpsl_stores(url)
    if not found:
        found = extract_stores(html, brand)
        for p in _page_urls(url, html, max_pages):
            time.sleep(0.7)  # gentle on the brand's site
            try:
                found += extract_stores(fetch_page(p), brand)
            except Exception:
                continue
    else:
        found = _finish(found, brand)
    out, seen = [], set()
    for s in found:
        key = re.sub(r"[^a-z0-9]", "", (s.get("address") or "").lower())[:60]
        if key and key not in seen:
            seen.add(key)
            out.append(s)
    return out


def extract_stores(html: str, brand: str) -> list[dict]:
    found: list[dict] = []
    for blob in _json_blobs(html):
        _stores_from_json(blob, found)
    if len(found) < 3:
        _stores_from_text(html, found)
    return _finish(found, brand)


def _finish(found: list[dict], brand: str) -> list[dict]:
    """Raw {name, address, phone, lat, lng, category} -> de-duplicated stores with pincode, city and state."""
    out, seen = [], set()
    for f in found:
        if f.get("name") and NOT_A_STORE.search(f["name"]):
            continue
        addr = re.sub(r"\s+", " ", htmllib.unescape(f["address"])).strip(" ,|")
        key = re.sub(r"[^a-z0-9]", "", addr.lower())[:60]
        if key in seen:
            continue
        seen.add(key)
        name = htmllib.unescape(f["name"]).strip() if f.get("name") else None
        if not name or PIN.search(name) or len(name) > 120:
            name = f"{brand} - {addr.split(',')[0][:60]}"
        pin = extract_pincode(addr)
        city = city_from_address(addr)
        out.append({"name": name, "address": addr, "phone": normalize_phone(f.get("phone")), "pincode": pin,
                    "city": city, "state": guess_state(addr, city), "lat": f.get("lat"), "lng": f.get("lng"),
                    "category": f.get("category")})
    # many stores sharing one generic name ("Acme Watch Boutiques") -> add the area to tell them apart
    counts: dict[str, int] = {}
    for s in out:
        counts[s["name"]] = counts.get(s["name"], 0) + 1
    for s in out:
        if counts[s["name"]] > 2:
            first = s["address"].split(",")[0].strip()
            where = next((p.strip() for p in s["address"].split(",")[1:3]
                          if p.strip() and not re.search(r"\d", p)), first)
            s["name"] = f"{s['name']} - {where[:50]}{', ' + s['city'] if s['city'] and s['city'] not in where else ''}"
    return out
