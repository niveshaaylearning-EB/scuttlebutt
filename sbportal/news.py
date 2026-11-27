"""News on the companies we track: the company itself, its brands, its peers, and government moves in its sector.

Every company we track is searched: the ones we're working on (open ideas, the recurring list) each morning before
the WhatsApp digest, the ones we worked on before once a day early in the morning. Private companies also get a
monthly search for their reported financials (revenue / profit stories from their filings).

Source: Bing News search feeds, India edition (free, no key); every link goes straight to the publisher's own
article, never through Google. Each headline is scored: launches, results, deals, orders,
capacity, management changes, policy and price moves count; share-price chatter and reviews count against.
Only headlines that name the company (or brand / peer) are kept, and sites that only re-word exchange filings are
left out (the filings themselves are on each listed company's page). The AI brain (agent.review_news) then reads
each new headline: one that isn't really about the company, or that only an investor wouldn't care about, is hidden,
and the rest get a line on why they matter. The best ones go into a morning digest.

A company is searched under the names in its "search the news as" list. A name that is an everyday word carries
the words it must appear with, in brackets: "Galaxy (footwear, shoes, heels)" is the women's footwear brand, not a
playhouse, so a story only counts when its headline or summary also says footwear, shoes or heels. With no list, a
listed company is searched by its listed name next to market words (shares, results, order...).
"""
import logging
import re
import threading
import time
import unicodedata
import xml.etree.ElementTree as ET
from datetime import datetime, timedelta
from email.utils import parsedate_to_datetime
from urllib.parse import parse_qs, urlparse

import httpx
from sqlalchemy import or_, select
from sqlalchemy.orm import selectinload

from . import config
from .db import session_scope
from .models import Company, NewsItem, Project, now
from .utils import norm_key

log = logging.getLogger("sbportal.news")
progress = {"running": False, "last": None, "found": 0}
_lock = threading.Lock()

TAGS = [
    ("launch", r"\blaunch\w*|unveil\w*|introduc\w*|rolls? out|debut\w*|new (product|variant|model|range|flavou?r|sku)"),
    ("results", r"\bq[1-4]\b|quarter\w*|\bresults?\b|\bprofit\w*|\brevenue\w*|earnings|ebitda|margins?|net loss|\bpat\b|"
                r"\bfy ?\d{2}\b"),
    ("deal", r"acqui\w*|merger|\bstake\b|buyout|\bjv\b|joint venture|partner\w*|tie-?up|collaborat\w*|\binvests?\b"),
    ("funding", r"\braises?\b|funding|\bipo\b|\bqip\b|\bdrhp\b|pre-ipo|series [a-f]\b|valuation|fund ?rais\w*"),
    ("orders", r"\border(s)?\b|\bcontract\w*|\bbags\b|\bwins?\b|\bsecures?\b"),
    ("capacity", r"capacity|\bplant\b|factory|facility|expan\w*|capex|new unit|greenfield|brownfield"),
    ("management", r"\bceo\b|\bmd\b|\bcfo\b|\bcoo\b|chairman|appoint\w*|resign\w*|steps? down|elevat\w*|joins as|"
                   r"\bfounder\b|board"),
    ("policy", r"government|\bgovt\b|ministry|policy|\bgst\b|\bduty\b|\bduties\b|\bpli\b|regulat\w*|\bban(s|ned)?\b|"
               r"subsid\w*|tariff|\bsebi\b|\brbi\b|\bfssai\b|\bbis\b|norms|notification|cabinet|budget|"
               r"import|export|anti-dumping|safeguard|incentive|scheme"),
    ("prices", r"price hike|hikes? (its )?prices?|raises? prices?|price cut|cuts? prices?|prices? (rise|rose|up|increase)"),
    ("stores", r"\bstores?\b|outlets?|showrooms?|experience cent(re|er)|dealerships?|retail (expansion|footprint)"),
    ("risk", r"\bprobe\b|\braid\w*|penalt\w*|\bfined?\b|court|lawsuit|\bnclt\b|insolvency|default\w*|downgrad\w*|"
             r"recall\w*|\bfire\b|shut ?down|strike"),
    ("commentary", r"\bexpects?\b|guidance|outlook|\btargets?\b|plans? to|\baims?\b|interview|concall|"
                   r"analyst meet|investor meet|says\b|\bmgmt\b|management commentary"),
]
_TAGS = [(t, re.compile(rx, re.I)) for t, rx in TAGS]
NOISE = re.compile(
    r"share price|shares? (rise|rises|fall|falls|jump|jumps|surge|surges|gain|gains|drop|drops|slip|slips|decline|"
    r"declines|tank|tanks|rally|rallies|climb|climbs|trade|trading|in focus|hit|hits)|stocks? (to (buy|watch)|rise|fall|"
    r"jumps?|in focus)|target price|buy or sell|top (gainers|losers)|\bsensex\b|\bnifty\b|technical|rated (hold|buy|"
    r"sell|strong)|is rated|multibagger|marketsmojo|\breview\b|first ride|test ride|\bvs\.?\b|price and (differences|"
    r"features)|photos|gallery|\bspecs\b|horoscope|quiz|how to|explained|52-week|mutual fund", re.I)
POLICY = dict(_TAGS)["policy"]
# Korean / Chinese / Japanese / Cyrillic / Arabic / Thai headlines are foreign namesakes ("Nova AI" for Nova);
# Hindi, Gujarati, Punjabi... headlines are regional-language copies of English stories already kept
FOREIGN_SCRIPT = re.compile(r"[Ѐ-ӿ؀-ۿऀ-෿฀-๿぀-ヿ㐀-鿿가-힯]")

STRIP = re.compile(r"(?i)\b(ltd|limited|pvt|private|india|industries|the|inc|corp|corporation|co)\b\.?")

# Only Indian news: an Indian publisher, or a headline that is about India. Without this, one-word names pull in
# foreign stories ("Galaxy" -> phones and astronomy, "Uber" -> US crime news).
INDIAN_PUBLISHERS = (
    "indiatimes", "livemint", "business-standard", "moneycontrol", "financialexpress", "thehindu", "hindustantimes",
    "ndtv", "news18", "indianexpress", "autocarindia", "autocarpro", "zeebiz", "zeenews", "cnbctv18", "businesstoday",
    "outlookbusiness", "outlookindia", "inc42", "entrackr", "yourstory", "vccircle", "equitybulls", "scanx",
    "freepressjournal", "deccanherald", "deccanchronicle", "tribuneindia", "firstpost", "theprint", "thequint",
    "bqprime", "rediff", "telegraphindia", "newindianexpress", "dnaindia", "indiatoday", "abplive", "republicworld",
    "wionews", "medianama", "exchange4media", "afaqs", "businessworld", "fortuneindia", "forbesindia", "rushlane",
    "carandbike", "bikewale", "carwale", "overdrive", "autox", "evreporter", "mercomindia", "saurenergy", "pharmabiz",
    "expresspharma", "fibre2fashion", "apparelresources", "indiaretailing", "fnbnews", "livehindustan", "lokmat",
    "bhaskar", "jagran", "amarujala", "sakshi", "mathrubhumi", "manoramaonline", "thestatesman", "siasat",
    "indiablooms", "devdiscourse", "ptinews", "ians", "uniindia", "thenewsminute", "theweek", "storyboard18",
    "passionateinmarketing", "etvbharat", "kalingatv", "odishatv", "gadgets360", "91mobiles", "smartprix",
    "equitypandit", "tradebrains", "investing.com/news/stock-market-news", "marketscreener", "whalesbook",
    "team-bhp", "investywise", "whispersinthecorridors", "newsbytes", "etnow", "timesnow", "upstox", "drivespark",
    "zigwheels", "goodreturns", "equitymaster", "hdfcsky", "aabkaritimes", "thebikejunction", "economictimes",
    "timesofindia",
)
# sites that only re-word exchange filings and price ticks: informal, and the filing itself is on the company's page
LOW_QUALITY = ("whalesbook", "scanx", "investywise", "marketscreener", "equitypandit")
INDIA_WORDS = re.compile(r"(?i)\b(india|indian|indias|bharat|delhi|mumbai|bengaluru|bangalore|chennai|hyderabad|pune|"
                         r"kolkata|ahmedabad|gujarat|maharashtra|karnataka|tamil nadu|kerala|rajasthan|punjab|noida|"
                         r"gurugram|gurgaon|sebi|rbi|nse|bse|sensex|nifty|crore|lakh|rs\.?|₹)\b|₹")


def is_indian(url: str, title: str, source: str = "") -> bool:
    host = urlparse(url).netloc.lower()
    src = re.sub(r"[^a-z0-9]", "", (source or "").lower())
    return (host.endswith(".in") or "/en-in/" in url or "india" in host or "bharat" in host
            or any(p in host or p in url for p in INDIAN_PUBLISHERS)
            or any(p.replace("-", "") in src for p in INDIAN_PUBLISHERS if "." not in p) or bool(INDIA_WORDS.search(title)))


def plain(text: str) -> str:
    """' Café Aroma's ' -> ' cafe aroma s ': no accents, lower case, single spaces, padded for whole-word tests."""
    text = unicodedata.normalize("NFKD", text or "").encode("ascii", "ignore").decode().lower()
    return " " + " ".join(re.findall(r"[a-z0-9]+", text)) + " "


def mentions(text: str, phrase: str) -> bool:
    """Whole words: 'Star' is in "Star's new heels" and "stars", not in "starling". `text` is plain()."""
    p = plain(phrase).strip()
    return bool(p) and (f" {p} " in text or f" {p}s " in text)


def key_phrase(name: str) -> str:
    """'Acme India Ltd' -> 'acme': a company name without Ltd / India / Industries."""
    return plain(STRIP.sub(" ", name.lower())).strip() or plain(name).strip() or norm_key(name)


def parse_terms(text: str | None) -> list[tuple[str, list[str]]]:
    """'Galaxy (footwear, shoes), galaxy.xyz' -> [('Galaxy', ['footwear', 'shoes']), ('galaxy.xyz', [])]."""
    out, cur, depth = [], "", 0
    for ch in (text or "") + ",":
        if ch == "(":
            depth += 1
        elif ch == ")":
            depth = max(0, depth - 1)
        if ch in ",\n" and depth == 0:
            name, _, words = cur.partition("(")
            if name.strip():
                out.append((name.strip(), [w.strip() for w in re.split(r"[,/;]", words.replace(")", "")) if w.strip()]))
            cur = ""
        else:
            cur += ch
    return out


_NOT_CONTEXT = {"with", "from", "that", "this", "their", "into", "maker", "makers", "brand", "brands", "company",
                "india", "indian", "likely", "based", "products", "range", "consumer", "filed", "papers", "listed"}
# a listed company's story says one of these somewhere ("Captain bags Rs 500 crore order"); a cricket captain doesn't
LISTED_WORDS = ["ltd", "limited", "shares", "share", "stock", "nse", "bse", "q1", "q2", "q3", "q4", "results", "profit",
                "revenue", "ebitda", "order", "orders", "crore", "ipo", "dividend", "acquisition", "acquires", "stake",
                "plant", "capacity", "ceo", "board"]


def default_terms(name: str, sector: str | None, about: str | None,
                  listed_name: str | None = None) -> list[tuple[str, list[str]]]:
    """No "search the news as" list. A listed company: its listed name, next to market words or what it does.
    Otherwise a name of two words or more is searched as it is; a one-word name could be an everyday word
    ("Harmony"), so it only counts next to what the company does (from its sector and one-liner), and isn't
    searched at all while nothing is known about the company."""
    what = [w for w in plain(f"{sector or ''} {about or ''}").split()
            if len(w) >= 4 and not w.isdigit() and w not in _NOT_CONTEXT]
    if listed_name:
        phrase = key_phrase(listed_name)
        return [(phrase, list(dict.fromkeys(LISTED_WORDS + [w for w in what if w not in phrase.split()])))]
    if not (sector or about):
        return []
    name = key_phrase(name)
    if len(name.split()) > 1:
        return [(name, [])]
    words = [w for w in what if w != name]
    return [(name, list(dict.fromkeys(words)))] if words else []


def sector_label(sector: str) -> str:
    """'Consumer: footwear, D2C' -> 'footwear'."""
    return re.sub(r"(?i)^consumer:\s*", "", sector.split(",")[0]).strip()


def _one(word: str) -> str:
    """'batteries' -> 'battery', 'metals' -> 'metal' (sector names are plural, headlines often aren't)."""
    return word[:-3] + "y" if word.endswith("ies") else word.removesuffix("s")


def score(title: str, kind: str) -> tuple[int, list[str]]:
    tags = [t for t, rx in _TAGS if rx.search(title)]
    s = 2 * len(tags) + (3 if kind in ("company", "brand") else 0)
    if NOISE.search(title):
        s -= 5
    if kind == "sector" and "policy" not in tags:
        s -= 10  # sector news only counts when the government / a regulator is involved
    return s, tags


def is_active(p: Project) -> bool:
    """An open new idea, or on the recurring list."""
    return bool((p.start_date and not p.end_date) or (p.recurring_since and not p.recurring_until))


def watchlist(db, scope: str = "all") -> list[dict]:
    """Every company we track with its brands, peers and sector. 'active' = an open idea or on the recurring list;
    scope 'active' or 'past' keeps one side."""
    from .automap import is_company_name
    from .markets import tracked_query
    ideas = db.scalars(select(Project).options(selectinload(Project.company)).where(Project.section == "ideas")).all()
    best: dict[int, Project] = {}  # company -> its idea, an active one first
    loose = []  # open / recurring ideas without a company record ("Ather/Ola/Simple" is skipped as a theme)
    for p in ideas:
        if p.company_id:
            if p.company_id not in best or (is_active(p) and not is_active(best[p.company_id])):
                best[p.company_id] = p
        elif is_active(p) and is_company_name(p.title):
            loose.append(p)
    split = lambda s: [x.strip() for x in re.split(r"[,\n]", s or "") if x.strip()]  # noqa: E731
    out, seen = [], set()

    def add(name, c, p):
        if not is_company_name(name) or norm_key(name) in seen:
            return
        seen.add(norm_key(name))
        sector = (p.industry if p else None) or (c.industry if c else None)
        about = p.about if p else None
        search_as = c.news_names if c else None
        listed = bool(c and c.is_listed)
        out.append({"company_id": c.id if c else None, "name": name, "sector": sector, "about": about,
                    "active": bool(p and is_active(p)), "listed": listed, "ticker": c.ticker if listed else None,
                    "search_as": search_as or "",
                    "terms": parse_terms(search_as) if search_as else default_terms(
                        name, sector, about, (c.listed_name or c.name) if listed else None),
                    "brands": [b for b, _ in parse_terms(c.news_keywords if c else "")],
                    "brand_terms": parse_terms(c.news_keywords if c else ""), "peers": split(c.competitors if c else "")})

    for c in db.scalars(tracked_query().order_by(Company.name)):
        add(c.name, c, best.get(c.id))
    for p in loose:
        add(p.title, None, p)
    if scope == "active":
        return [w for w in out if w["active"]]
    if scope == "past":
        return [w for w in out if not w["active"]]
    return out


def _publisher(host: str) -> str:
    """'www.business-standard.com' -> 'business-standard.com' (when the feed doesn't name the source)."""
    return host.lower().removeprefix("www.").removeprefix("m.")


def _feed(c: httpx.Client, query: str) -> list[dict]:
    r = c.get("https://www.bing.com/news/search", params={"q": query, "format": "rss", "mkt": "en-IN",
                                                          "setlang": "en-IN", "qft": 'sortbydate="1"'})
    r.raise_for_status()
    out = []
    for it in ET.fromstring(r.content).findall("./channel/item"):
        title = (it.findtext("title") or "").strip()
        link = it.findtext("link") or ""
        link = parse_qs(urlparse(link).query).get("url", [link])[0]  # bing.com/news/apiclick.aspx?...&url=<article>
        if not link.startswith("http"):
            continue
        src = next((el.text.strip() for el in it if el.tag.endswith("}Source") and el.text), "") \
            or _publisher(urlparse(link).netloc)
        try:
            pub = parsedate_to_datetime(it.findtext("pubDate")).astimezone().replace(tzinfo=None)
        except Exception:
            pub = None
        out.append({"title": title, "url": link, "source": src, "published": pub,
                    "summary": (it.findtext("description") or "").strip()})
    return out


def _query(name: str, words: list[str]) -> str:
    """Bing reads extra words loosely, so the name goes with its first context word ('"galaxy" footwear') and the
    check after the search does the real filtering."""
    return f'"{plain(name).strip()}"' + (f" {words[0]}" if words else "")


def fits(item: dict, name: str, words: list[str]) -> bool:
    """The headline carries the name exactly as written ("Acme Ltd" is not just "Acme") and says more than the name
    (a bare "Acme Limited | Moneycontrol" is a quote page), and an everyday-word name also has one of its words
    in the headline or summary."""
    title = plain(item["title"])
    return mentions(title, name) and len(title.split()) > len(plain(name).split()) + 1 and (
        not words or any(mentions(plain(f"{item['title']} {item.get('summary', '')}"), w) for w in words))


def low_quality(url: str, source: str = "") -> bool:
    where = f"{urlparse(url or '').netloc} {source or ''}".lower().replace(" ", "")
    return any(s in where for s in LOW_QUALITY)


def fetch(days: int = 1, scope: str = "all", results_only: bool = False) -> dict:
    """Search the watched names (scope: all / active / past); store new, relevant headlines. Returns counts.
    results_only: private companies' reported financials, any time in the last 18 months (monthly search)."""
    if not _lock.acquire(blocking=False):
        return {"error": "already running"}
    progress["running"] = True
    added = 0
    try:
        with session_scope() as db:
            wl = watchlist(db, scope)
        # (watch entry, kind, subject stored, the (name, context words) a headline may fit, query). A company's
        # headline fits any of its names: a "Parag Milk Foods" story found by the Avvatar search still counts.
        searches = []
        if results_only:
            for w in wl:
                if not w["listed"] and w["terms"]:
                    name, _ = w["terms"][0]
                    searches.append((w, "company", w["name"], w["terms"], f'"{plain(name).strip()}" revenue'))
        else:
            for w in wl:
                searches += [(w, "company", w["name"], w["terms"], _query(n, ws)) for n, ws in w["terms"]]
                searches += [(w, "brand", b, [(b, ws)], _query(b, ws)) for b, ws in w["brand_terms"]]
                searches += [(w, "peer", p, [(key_phrase(p), [])], _query(key_phrase(p), [])) for p in w["peers"][:6]]
            sectors = {}
            for w in wl:
                if w["active"] and w["sector"] and sector_label(w["sector"]):  # policy news: companies we're on now
                    sectors.setdefault(sector_label(w["sector"]), w)
            for sec, w in sectors.items():
                searches.append((None, "sector", sec, [], f"{sec} India (government OR policy OR ministry OR GST OR "
                                                          f"duty OR PLI OR regulation OR subsidy OR ban)"))
        cutoff = now() - timedelta(days=550 if results_only else days + 1)
        with httpx.Client(headers={"User-Agent": config.BROWSER_UA}, timeout=25, follow_redirects=True) as c:
            for w, kind, subject, terms, q in searches:
                try:
                    items = _feed(c, q)
                except Exception as e:
                    log.info("news search failed for %s: %s", subject, e)
                    continue
                with session_scope() as db:
                    for it in items[:25]:
                        if it["published"] and it["published"] < cutoff:
                            continue
                        if FOREIGN_SCRIPT.search(f"{it['title']} {it['source']}") or \
                                not is_indian(it["url"], it["title"], it["source"]) or low_quality(it["url"], it["source"]):
                            continue
                        if kind != "sector" and not any(fits(it, name, words) for name, words in terms):
                            continue
                        if results_only and "results" not in score(it["title"], kind)[1]:
                            continue
                        t = plain(it["title"])
                        if kind == "sector" and not any(mentions(t, wd) or mentions(t, _one(wd))
                                                        for wd in plain(subject).split() if len(wd) >= 4):
                            continue
                        s, tags = score(it["title"], kind)
                        if s < (3 if kind in ("company", "brand") else 4):
                            continue
                        key = norm_key(it["title"])[:200]
                        old = db.scalar(select(NewsItem).where(NewsItem.title_key == key))
                        if old:
                            if "news.google." in (old.url or "") or not old.url:  # saved before: give it the real link
                                old.url = it["url"][:1000]
                            continue
                        db.add(NewsItem(company_id=w["company_id"] if w else None, subject=subject[:200], kind=kind,
                                        title=it["title"][:500], title_key=key, url=it["url"][:1000],
                                        source=(it["source"] or None) and it["source"][:150],
                                        published_at=it["published"], score=s, tags=",".join(tags) or None))
                        db.flush()
                        added += 1
                time.sleep(1.2)
        if added:  # the AI brain reads the new ones: really about the company? why does it matter?
            try:
                from .agent import review_news
                review_news()
            except Exception:
                log.exception("news review")
        progress.update(last=datetime.now(), found=added)
        return {"searches": len(searches), "added": added}
    finally:
        progress["running"] = False
        _lock.release()


def drop_unrelated(db) -> int:
    """Remove saved headlines that the company's names and words don't fit (saved under looser rules), and foreign
    ones. Companies no longer watched are left alone. The summary isn't kept, so here a story on an Indian
    publisher's site stands in for the context words."""
    wl = {w["company_id"]: w for w in watchlist(db) if w["company_id"]}
    gone = 0
    for n in db.scalars(select(NewsItem).where(NewsItem.kind != "sector")).all():
        if low_quality(n.url, n.source):
            db.delete(n)
            gone += 1
            continue
        w = wl.get(n.company_id)
        if w is None:
            continue
        terms = {"company": w["terms"], "brand": w["brand_terms"],
                 "peer": [(key_phrase(p), []) for p in w["peers"]]}.get(n.kind, [])
        on_indian_site = is_indian(n.url or "", "", n.source or "")
        ok = is_indian(n.url or "", n.title, n.source or "") and any(
            fits({"title": n.title}, name, [] if on_indian_site else ws) for name, ws in terms)
        if not ok:
            db.delete(n)
            gone += 1
    return gone


def digest_text(db, limit: int = 12, past_limit: int = 4) -> tuple[str | None, list[int]]:
    """Morning message: the best unsent headlines, grouped by company; companies we're working on come first, and
    ones we worked on before take at most a few places. A headline the AI brain found off-topic is left out, and
    its line on why a story matters goes under it. (None, []) when there's nothing worth sending."""
    since = now() - timedelta(days=2)
    active = {w["company_id"] for w in watchlist(db, "active")}
    items = db.scalars(select(NewsItem).options(selectinload(NewsItem.company)).where(
        NewsItem.sent_at.is_(None), NewsItem.created_at >= since,
        or_(NewsItem.ai_keep.is_(None), NewsItem.ai_keep.is_(True))).order_by(NewsItem.score.desc())).all()
    items.sort(key=lambda n: (n.company_id is not None and n.company_id not in active, -n.score))
    picked, per_subject, past = [], {}, 0
    for n in items:
        is_past = n.company_id is not None and n.company_id not in active
        if per_subject.get(n.subject, 0) >= 2 or (is_past and past >= past_limit):
            continue
        per_subject[n.subject] = per_subject.get(n.subject, 0) + 1
        past += is_past
        picked.append(n)
        if len(picked) >= limit:
            break
    if not picked:
        return None, []
    groups: dict[str, list] = {}
    for n in picked:
        head = n.company.name if n.company else f"{n.subject} (sector)"
        groups.setdefault(head, []).append(n)
    lines = [f"📰 *SB news, {now():%a %d %b}*"]
    label = {"brand": "brand", "peer": "peer", "sector": "policy"}
    for head, ns in groups.items():
        lines.append(f"\n*{head}*")
        for n in ns:
            extra = f" _({label[n.kind]}: {n.subject})_" if n.kind in ("brand", "peer") else ""
            lines.append(f"• {n.title}{' - ' + n.source if n.source else ''}{extra}"
                         + (f"\n  _{n.ai_note.replace('_', ' ')}_" if n.ai_note else "") + (f"\n  {n.url}" if n.url else ""))
    return "\n".join(lines), [n.id for n in picked]


def start_fetch(days: int = 1, scope: str = "all"):
    threading.Thread(target=fetch, args=(days, scope), name="news-fetch", daemon=True).start()


# what a headline is about, in words; the first that applies is shown
LABELS = [("results", "Results"), ("funding", "Funding"), ("deal", "Deal"), ("orders", "Order"), ("launch", "Launch"),
          ("capacity", "Expansion"), ("stores", "Stores"), ("management", "Management"), ("risk", "Risk"),
          ("policy", "Policy"), ("prices", "Pricing"), ("commentary", "Outlook")]


def label(tags: str | None) -> str | None:
    have = set((tags or "").split(","))
    return next((name for tag, name in LABELS if tag in have), None)


def _daily_loop():
    """Companies we worked on before: one search a day from 6 am (the ones we're on now are searched before the
    morning digest). Private companies' reported financials: once a month."""
    from .events_fetch import get_setting, set_setting
    time.sleep(240)
    while True:
        try:
            today, month = now().date().isoformat(), now().strftime("%Y-%m")
            with session_scope() as db:
                past_due = now().hour >= 6 and get_setting(db, "news_past_day") != today
                results_due = get_setting(db, "news_results_month") != month
            if past_due:
                r = fetch(days=2, scope="past")
                if "error" not in r:
                    with session_scope() as db:
                        set_setting(db, "news_past_day", today)
            if results_due:
                r = fetch(scope="all", results_only=True)
                if "error" not in r:
                    with session_scope() as db:
                        set_setting(db, "news_results_month", month)
        except Exception:
            log.exception("daily news loop")
        time.sleep(600)


def start_background():
    threading.Thread(target=_daily_loop, name="news-daily", daemon=True).start()
