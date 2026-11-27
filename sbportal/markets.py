"""Listed companies we track: daily share prices, price alerts, quarterly results, earnings calls and filings.

Prices: NSE stocks from Yahoo Finance's chart feed (open / high / low / close / volume, five years back); a company
only listed on BSE from Screener's price chart (close and volume). During market hours the day's price is read
every 30 minutes, so a big move is flagged the same day; after the close every stock is read once more. Requests
are paced and capped per site (polite.py): never NSE / BSE themselves, whose blocks are permanent.

Results, earnings calls and filings: the company's Screener page, every evening (results usually come out after
the market closes): quarterly results, earnings-call transcripts / presentations / recordings (on BSE) and recent
exchange announcements with their one-line summary.

Alerts (thresholds on Admin > Price alerts): a day's move of 7% or more; a day at least 2.5x the stock's usual daily
move (its last 60 days) and at least 3%; 12% or more in a week; volume 3x its 20-day average (and worth Rs 10 lakh+);
a new 52-week high or low; a new quarter's results. They show on the dashboard and the company's page, and go to
the team's WhatsApp group (Rohit, 17 Nov 2026).
"""
import logging
import re
import threading
import time
from datetime import date, datetime, timedelta, timezone
from datetime import time as dtime
from statistics import mean, pstdev

import httpx
from bs4 import BeautifulSoup
from sqlalchemy import delete, insert, or_, select
from sqlalchemy.orm import selectinload

from . import config, polite
from .db import session_scope
from .events_fetch import get_setting, set_setting
from .models import Company, Filing, PriceAlert, PriceBar, Project, QuarterResult, User, now

log = logging.getLogger("sbportal.markets")
status = {"running": False, "prices_at": None, "filings_at": None, "note": ""}
_lock = threading.Lock()
_tried: dict[int, datetime] = {}  # company id -> last price read, so one with no prices isn't retried every minute

ALERT_DEFAULTS = {"day_pct": "7", "sigma": "2.5", "week_pct": "12", "volume_x": "3", "min_value_lakh": "10",
                  "to": "group"}  # to: group (the team's WhatsApp group) | me (admins' own chats) | off
MARKET_OPEN, MARKET_CLOSE = dtime(9, 15), dtime(15, 35)


def alert_setting(db, key: str) -> str:
    return get_setting(db, f"alert_{key}") or ALERT_DEFAULTS[key]


def _client() -> httpx.Client:
    return httpx.Client(headers={"User-Agent": config.BROWSER_UA, "Accept-Language": "en-IN,en"}, timeout=25,
                        follow_redirects=True)


def tracked_query():
    """'Companies we track': marked as tracked, or the company of any idea in the tracker."""
    idea_co = select(Project.company_id).where(Project.section == "ideas", Project.company_id.is_not(None))
    return select(Company).where(Company.kind == "Company", or_(Company.tracked.is_(True), Company.id.in_(idea_co)))


def yahoo_symbol(c: Company) -> str | None:
    """'PARAGMILK.NS' for an NSE listing; None when only BSE lists it (prices then come from Screener)."""
    if not c.is_listed or (c.exchange == "BSE") or c.ticker.isdigit():
        return None
    return f"{c.ticker}.NS"


# ---------------------------------------------------------------- prices

def _yahoo(cl: httpx.Client, symbol: str, rng: str) -> list[dict]:
    r = cl.get(f"https://query1.finance.yahoo.com/v8/finance/chart/{symbol}", params={"range": rng, "interval": "1d"})
    if r.status_code == 404:
        return []
    r.raise_for_status()
    res = ((r.json().get("chart") or {}).get("result") or [None])[0]
    if not res or not res.get("timestamp"):
        return []
    q = ((res.get("indicators") or {}).get("quote") or [{}])[0]
    offset = (res.get("meta") or {}).get("gmtoffset", 19800)
    bars = {}
    for i, ts in enumerate(res["timestamp"]):
        val = lambda k: (q.get(k) or [None] * (i + 1))[i]  # noqa: E731
        if val("close") is None:
            continue
        day = datetime.fromtimestamp(ts + offset, tz=timezone.utc).date()
        bars[day] = {"day": day, "open": val("open"), "high": val("high"), "low": val("low"), "close": val("close"),
                     "volume": val("volume")}  # a repeated day (today's live bar) keeps the latest
    return [bars[d] for d in sorted(bars)]


def _screener_chart(cl: httpx.Client, sid: int, days: int) -> list[dict]:
    r = cl.get(f"https://www.screener.in/api/company/{sid}/chart/", params={"q": "Price-Volume", "days": str(days)})
    r.raise_for_status()
    sets = {d.get("metric"): d.get("values") or [] for d in r.json().get("datasets", [])}
    vols = {v[0]: v[1] for v in sets.get("Volume", []) if len(v) > 1}
    out = []
    for d, p in sets.get("Price", []):
        try:
            out.append({"day": date.fromisoformat(d), "close": float(p),
                        "volume": float(vols[d]) if vols.get(d) not in (None, "") else None})
        except (TypeError, ValueError):
            continue
    return out


def _store_bars(db, cid: int, bars: list[dict]) -> int:
    """Replace the company's bars from the first day read onwards (one delete, inserts in blocks of 500)."""
    if not bars:
        return 0
    db.execute(delete(PriceBar).where(PriceBar.company_id == cid, PriceBar.day >= bars[0]["day"]))
    rows = [{"company_id": cid, "day": b["day"], "open": b.get("open"), "high": b.get("high"), "low": b.get("low"),
             "close": b["close"], "volume": b.get("volume")} for b in bars]
    for i in range(0, len(rows), 500):
        db.execute(insert(PriceBar).values(rows[i:i + 500]))
    return len(rows)


def read_prices(cl: httpx.Client, c: Company, full: bool) -> list[dict]:
    """Five years on the first read, the last month after that. NSE first; BSE (Screener) if NSE has nothing.
    A stock that moved to NSE lately (short NSE history) gets its earlier BSE closes in front. Yahoo failing is
    left for the next round, not passed on to Screener (that would double the requests to Screener)."""
    sym = yahoo_symbol(c)
    bars = []
    if sym:
        try:
            bars = _yahoo(cl, sym, "5y" if full else "1mo")
        except polite.Refused:
            raise
        except Exception as e:
            log.info("Yahoo prices failed for %s: %s", sym, e)
            return []
        if bars and not (full and c.screener_id and bars[0]["day"] > date.today() - timedelta(days=4 * 365)):
            return bars
    if not c.screener_id:
        return bars
    try:
        older = _screener_chart(cl, c.screener_id, 1825 if full else 40)
    except polite.Refused:
        raise
    except Exception as e:
        log.info("Screener prices failed for %s: %s", c.name, e)
        return bars
    if not bars:
        return older
    return [b for b in older if b["day"] < bars[0]["day"]] + bars


def bars_for(db, cid: int, days: int | None = None) -> list[PriceBar]:
    q = select(PriceBar).where(PriceBar.company_id == cid)
    if days:
        q = q.where(PriceBar.day >= date.today() - timedelta(days=days))
    return db.scalars(q.order_by(PriceBar.day)).all()


def stats(bars) -> dict | None:
    """Last price and how it moved: day, week, month, 3 and 6 months, year; the 52-week range; volume against its
    20-day average; the stock's usual daily move (standard deviation of its last 60 daily changes)."""
    if not bars:
        return None
    last = bars[-1]

    def back(days):  # close on the last trading day at least `days` days before the latest
        target = last.day - timedelta(days=days)
        for b in reversed(bars):
            if b.day <= target:
                return b.close
        return None

    def pct(old):
        return (last.close / old - 1) * 100 if old else None

    prev = bars[-2].close if len(bars) > 1 else None
    year = [b for b in bars if b.day > last.day - timedelta(days=365)]
    before = year[:-1]
    rets = [(bars[i].close / bars[i - 1].close - 1) * 100 for i in range(max(1, len(bars) - 61), len(bars) - 1)
            if bars[i - 1].close]
    vols = [b.volume for b in bars[-21:-1] if b.volume]
    avg_vol = mean(vols) if len(vols) >= 10 else None
    s = {"day": last.day, "close": last.close, "d1": pct(prev), "w1": pct(back(7)), "m1": pct(back(30)),
         "m3": pct(back(91)), "m6": pct(back(182)), "y1": pct(back(365)),
         "high52": max((b.high or b.close) for b in year), "low52": min((b.low or b.close) for b in year),
         "prior_high": max(((b.high or b.close) for b in before), default=None),
         "prior_low": min(((b.low or b.close) for b in before), default=None),
         "volume": last.volume, "avg_vol": avg_vol,
         "vol_x": last.volume / avg_vol if last.volume and avg_vol else None,
         "sigma": pstdev(rets) if len(rets) >= 20 else None, "history": len(bars)}
    s["z"] = abs(s["d1"]) / s["sigma"] if s["d1"] is not None and s["sigma"] else None
    return s


_stats_cache: dict = {"at": None, "data": {}, "spark": {}}


def all_stats(db) -> tuple[dict[int, dict], dict[int, list[float]]]:
    """Price stats and the last three months of closes for every company with prices, kept for five minutes (or
    until the next price read) so the company list stays quick."""
    at = _stats_cache["at"]
    if at and datetime.now() - at < timedelta(minutes=5) and (status["prices_at"] is None or status["prices_at"] < at):
        return _stats_cache["data"], _stats_cache["spark"]
    rows = db.execute(select(PriceBar.company_id, PriceBar.day, PriceBar.high, PriceBar.low, PriceBar.close,
                             PriceBar.volume).where(PriceBar.day >= date.today() - timedelta(days=400))
                      .order_by(PriceBar.company_id, PriceBar.day)).all()
    by: dict[int, list] = {}
    for r in rows:
        by.setdefault(r.company_id, []).append(r)
    data = {cid: stats(bs) for cid, bs in by.items()}
    spark = {cid: [b.close for b in bs if b.day >= date.today() - timedelta(days=92)] for cid, bs in by.items()}
    _stats_cache.update(at=datetime.now(), data=data, spark=spark)
    return data, spark


def _alert_kinds(db, s: dict) -> list[tuple[str, str, float]]:
    """(kind, text, value) for the latest day, by the thresholds on Admin."""
    day_pct, k = float(alert_setting(db, "day_pct")), float(alert_setting(db, "sigma"))
    week_pct, vol_x = float(alert_setting(db, "week_pct")), float(alert_setting(db, "volume_x"))
    min_value = float(alert_setting(db, "min_value_lakh")) * 1e5
    out = []
    word = lambda v: "up" if v > 0 else "down"  # noqa: E731
    d1 = s["d1"]
    if d1 is not None and abs(d1) >= day_pct:
        usual = f" (usually ±{s['sigma']:.1f}% a day)" if s["sigma"] else ""
        out.append(("move", f"{word(d1)} {abs(d1):.1f}% today{usual}", d1))
    elif d1 is not None and s["z"] and abs(d1) >= 3 and s["z"] >= k:
        out.append(("unusual", f"{word(d1)} {abs(d1):.1f}% today, {s['z']:.1f}x its usual daily move "
                               f"(±{s['sigma']:.1f}%)", d1))
    if s["w1"] is not None and abs(s["w1"]) >= week_pct:
        out.append(("week", f"{word(s['w1'])} {abs(s['w1']):.0f}% in a week", s["w1"]))
    if s["vol_x"] and s["vol_x"] >= vol_x and (s["volume"] or 0) * s["close"] >= min_value:
        out.append(("volume", f"volume {s['vol_x']:.1f}x its 20-day average", s["vol_x"]))
    if s["history"] >= 200 and s["prior_high"] and s["close"] > s["prior_high"]:
        out.append(("high52", f"new 52-week high at ₹{s['close']:,.2f}", s["close"]))
    if s["history"] >= 200 and s["prior_low"] and s["close"] < s["prior_low"]:
        out.append(("low52", f"new 52-week low at ₹{s['close']:,.2f}", s["close"]))
    return out


# a streak shouldn't repeat itself: a week's move or a new high is flagged again only after a few quiet days
_QUIET_DAYS = {"week": 5, "high52": 10, "low52": 10}


def check_alerts(db, c: Company, bars) -> list[PriceAlert]:
    s = stats(bars)
    if not s or s["day"] < date.today() - timedelta(days=4):
        return []
    new = []
    for kind, text, value in _alert_kinds(db, s):
        since = s["day"] - timedelta(days=_QUIET_DAYS.get(kind, 0))
        if db.scalar(select(PriceAlert.id).where(PriceAlert.company_id == c.id, PriceAlert.kind == kind,
                                                 PriceAlert.day >= since)):
            continue
        a = PriceAlert(company_id=c.id, day=s["day"], kind=kind, text=text, value=value)
        db.add(a)
        new.append(a)
    return new


def refresh_prices(company_ids: list[int] | None = None) -> dict:
    """Read prices for the listed companies we track (a full five years for any that have none yet)."""
    with session_scope() as db:
        q = tracked_query().where(Company.listed == "Listed", Company.ticker.is_not(None))
        if company_ids:
            q = q.where(Company.id.in_(company_ids))
        cos = db.scalars(q).all()
        have = set(db.scalars(select(PriceBar.company_id).distinct()))
        for c in cos:
            db.expunge(c)
    read = alerts = 0
    with _client() as cl:
        for c in cos:
            _tried[c.id] = datetime.now()
            try:
                bars = read_prices(cl, c, full=c.id not in have)
            except polite.Refused as e:  # the site is paused or at its ceiling: the rest wait for the next round
                log.info("prices stopped: %s", e)
                break
            except Exception as e:
                log.info("prices failed for %s: %s", c.name, e)
                continue
            if not bars:
                continue
            with session_scope() as db:
                _store_bars(db, c.id, bars)
                db.flush()
                if c.id in have:  # the first read only lays down history: nothing to alert about yet
                    alerts += len(check_alerts(db, c, bars_for(db, c.id, days=400)))
            read += 1
    if alerts:
        send_alerts()
    status["prices_at"] = datetime.now()
    return {"companies": len(cos), "read": read, "alerts": alerts}


def send_alerts():
    """Unsent alerts to WhatsApp, one message: to the admins' own chats (default) or the team group."""
    from . import notify
    from .wa_updates import dm
    with session_scope() as db:
        to = alert_setting(db, "to")
        pending = db.scalars(select(PriceAlert).options(selectinload(PriceAlert.company))
                             .where(PriceAlert.sent_at.is_(None), PriceAlert.day >= date.today() - timedelta(days=1))
                             .order_by(PriceAlert.company_id, PriceAlert.id)).all()
        if not pending:
            return
        for a in pending:
            a.sent_at = now()
        if to == "off" or not notify.enabled():
            return
        lines = ["📈 *Price alerts*"]
        by_co: dict[int, list[PriceAlert]] = {}
        for a in pending:
            by_co.setdefault(a.company_id, []).append(a)
        for items in by_co.values():
            c = items[0].company
            tick = f" ({c.ticker})" if c.ticker else ""
            lines.append(f"• *{notify.clean(c.name)}*{tick}: " + "; ".join(a.text for a in items))
        text = "\n".join(lines)
        ref = f"prices:{datetime.now():%Y%m%d%H%M}"
        if to == "group":
            notify.queue(ref, text, "prices", db=db)
        else:
            for u in db.scalars(select(User).where(User.is_admin.is_(True), User.can_login.is_(True))):
                if u.whatsapp:
                    notify.queue(f"{ref}:{u.id}", text, "prices", to_jid=dm(u), db=db)


# ---------------------------------------------------------------- results, concalls, filings (Screener page)

def _num(s: str) -> float | None:
    s = (s or "").replace(",", "").replace("%", "").strip()
    try:
        return float(s)
    except ValueError:
        return None


def _month(s: str) -> date | None:
    try:
        return datetime.strptime(s.strip(), "%b %Y").date()
    except ValueError:
        return None


def parse_screener(html: str) -> dict:
    """Company id, NSE symbol / BSE code, quarterly results, earnings calls and recent announcements."""
    soup = BeautifulSoup(html, "html.parser")
    out = {"id": None, "nse": None, "bse": None, "quarters": [], "concalls": [], "announcements": []}
    m = re.search(r'data-company-id="(\d+)"', html)
    out["id"] = int(m.group(1)) if m else None
    m = re.search(r"nseindia\.com/get-quotes/equity\?symbol=([A-Za-z0-9&\-]+)", html)
    out["nse"] = m.group(1).replace("&amp;", "&") if m else None
    m = re.search(r"bseindia\.com/stock-share-price/[^/]+/[^/]+/(\d{6})/", html)
    out["bse"] = m.group(1) if m else None

    q = soup.find(id="quarters")
    if q and q.find("table"):
        heads = [th.get("data-date-key") for th in q.select("table thead th")][1:]
        rows = {}
        for tr in q.select("table tbody tr"):
            tds = tr.find_all("td")
            if not tds:
                continue
            label = tds[0].get_text(" ", strip=True).rstrip("+").strip().lower()
            if label == "raw pdf":
                rows[label] = [(td.find("a") or {}).get("href") if td.find("a") else None for td in tds[1:]]
            else:
                rows[label] = [_num(td.get_text(strip=True)) for td in tds[1:]]
        sales = rows.get("sales") or rows.get("revenue") or []
        op = rows.get("operating profit") or rows.get("financing profit") or []
        opm = rows.get("opm") or rows.get("opm %") or rows.get("financing margin %") or []
        for i, key in enumerate(heads):
            if not key:
                continue
            get = lambda r: r[i] if i < len(r) else None  # noqa: E731
            pdf = get(rows.get("raw pdf") or [])
            out["quarters"].append({"period": date.fromisoformat(key), "sales": get(sales), "op_profit": get(op),
                                    "opm": get(opm), "net_profit": get(rows.get("net profit") or []),
                                    "eps": get(rows.get("eps in rs") or []),
                                    "pdf_url": ("https://www.screener.in" + pdf) if pdf and pdf.startswith("/") else pdf})

    h3 = next((h for h in soup.find_all("h3") if h.get_text(strip=True) == "Concalls"), None)
    box = h3.find_parent("div").find_parent("div") if h3 else None
    for li in (box.select("ul.list-links li") if box else []):
        when = li.find("div")
        month = _month(when.get_text(strip=True)) if when else None
        links = {}
        for a in li.find_all("a"):
            t = a.get_text(strip=True).lower()
            links["url" if t.startswith("transcript") else "ppt_url" if t == "ppt" else "rec_url" if t == "rec"
                  else "notes"] = a.get("href")
        if month and (links.get("url") or links.get("ppt_url") or links.get("rec_url")):
            out["concalls"].append({"day": month, "title": f"Earnings call, {month:%b %Y}", **links})

    ann = soup.find(id="company-announcements-tab")
    for li in (ann.select("ul.list-links li") if ann else []):
        a = li.find("a")
        if not a:
            continue
        sub = a.find("div")
        t = li.find("time")
        summary = sub.get_text(" ", strip=True) if sub else ""
        if sub:
            sub.extract()
        try:
            day = datetime.fromisoformat(t["datetime"]).date() if t and t.get("datetime") else None
        except ValueError:
            day = None
        summary = re.sub(r"^\d{1,2} \w{3}(?: \d{4})? - ", "", summary)
        out["announcements"].append({"day": day, "title": a.get_text(" ", strip=True)[:400],
                                     "summary": summary or None, "url": a.get("href")})
    return out


def _filing_key(kind: str, f: dict) -> str:
    if kind == "concall":
        return f"concall:{f['day']:%Y-%m}"
    m = re.search(r"Pname=([\w\-]+)", f.get("url") or "")
    return f"ann:{m.group(1) if m else (f.get('url') or f['title'])[-150:]}"


def save_screener(db, c: Company, data: dict) -> dict:
    """Fill the listing blanks, replace the results read, add filings not seen before. A quarter newer than any
    already saved (and not the first read) becomes a 'results' alert."""
    c.screener_id = c.screener_id or data["id"]
    if not c.exchange:
        c.exchange = "NSE" if data["nse"] else ("BSE" if data["bse"] else None)
    if c.exchange == "NSE" and data["nse"] and (not c.ticker or c.ticker.isdigit()):
        c.ticker = data["nse"]
    c.listed = c.listed or "Listed"
    old_latest = db.scalar(select(QuarterResult.period).where(QuarterResult.company_id == c.id)
                           .order_by(QuarterResult.period.desc()).limit(1))
    quarters = [q for q in data["quarters"] if q["sales"] is not None or q["net_profit"] is not None]
    if quarters:
        db.execute(delete(QuarterResult).where(QuarterResult.company_id == c.id,
                                               QuarterResult.period.in_([q["period"] for q in quarters])))
        basis = "consolidated" if "/consolidated/" in (c.screener_url or "") else "standalone"
        for q in quarters:
            db.add(QuarterResult(company_id=c.id, basis=basis, **q))
        db.flush()
    added = 0
    have = {f.key: f for f in db.scalars(select(Filing).where(Filing.company_id == c.id))}  # one query, not one each
    for kind, items in (("concall", data["concalls"]), ("announcement", data["announcements"])):
        for f in items:
            key = _filing_key(kind, f)
            row = have.get(key)
            fields = {k: f.get(k) for k in ("day", "title", "summary", "url", "ppt_url", "rec_url") if k in f}
            if row:
                for k, v in fields.items():
                    if v:
                        setattr(row, k, v)  # a transcript added later to a call already listed
            else:
                have[key] = Filing(company_id=c.id, kind=kind, key=key, **fields)
                db.add(have[key])
                added += 1
    newest = max((q["period"] for q in quarters), default=None)
    if old_latest and newest and newest > old_latest:
        q = next(x for x in quarters if x["period"] == newest)
        db.add(PriceAlert(company_id=c.id, day=date.today(), kind="results", text=results_line(db, c.id, q),
                          value=None))
    c.market_checked_at = now()
    c.market_note = f"{len(quarters)} quarters, {len(data['concalls'])} calls, {added} new filings"
    return {"quarters": len(quarters), "filings": added}


def fy_label(period: date) -> str:
    """Quarter ending Sep 2026 -> 'Q2 FY27' (Indian financial year, April to March)."""
    q = {6: 1, 9: 2, 12: 3, 3: 4}.get(period.month)
    fy = (period.year + 1 if period.month >= 4 else period.year) % 100
    return f"Q{q} FY{fy:02d}" if q else period.strftime("%b %Y")


def with_yoy(results) -> list[dict]:
    """Quarters newest first, each with sales and profit growth against the same quarter a year before."""
    by = {(r.period.year, r.period.month): r for r in results}
    out = []
    for r in sorted(results, key=lambda r: r.period, reverse=True):
        ly = by.get((r.period.year - 1, r.period.month))
        growth = lambda a, b: (a / b - 1) * 100 if a is not None and b and b > 0 else None  # noqa: E731
        out.append({"r": r, "label": fy_label(r.period),
                    "sales_yoy": growth(r.sales, ly.sales if ly else None),
                    "profit_yoy": growth(r.net_profit, ly.net_profit if ly else None)})
    return out


def results_line(db, cid: int, q: dict) -> str:
    """'Sep 2026 results: sales ₹1,241 cr (+23% YoY), net profit ₹42 cr (+50%)'."""
    ly = db.scalar(select(QuarterResult).where(QuarterResult.company_id == cid,
                                               QuarterResult.period == date(q["period"].year - 1, q["period"].month,
                                                                             q["period"].day)))
    parts = []
    for label, key in (("sales", "sales"), ("net profit", "net_profit")):
        v = q.get(key)
        if v is None:
            continue
        txt = f"{label} ₹{v:,.0f} cr"
        prev = getattr(ly, key) if ly else None
        if prev and prev > 0:
            txt += f" ({(v / prev - 1) * 100:+.0f}% YoY)"
        parts.append(txt)
    return f"{fy_label(q['period'])} results: " + ", ".join(parts)


def screener_url(c: Company, cl: httpx.Client) -> str | None:
    """The company's Screener page: saved, else found by its listed name (only an exact name match counts)."""
    if c.screener_url:
        return c.screener_url
    if not c.is_listed:
        return None
    from .names import _matches, screener_search
    for row in screener_search(cl, c.listed_name or c.name)[:3]:
        if _matches(c.listed_name or c.name, row["name"]):
            c.listed_name = c.listed_name or row["name"]
            return "https://www.screener.in" + row["url"]
    return None


def refresh_filings(company_ids: list[int] | None = None, skip_hours: int = 0) -> dict:
    """Read the Screener page of every listed company we track (results, calls, filings); skip_hours leaves out
    the ones read that recently (the evening run after a first full read)."""
    with session_scope() as db:
        q = tracked_query().where(Company.listed == "Listed")
        if company_ids:
            q = q.where(Company.id.in_(company_ids))
        recent = now() - timedelta(hours=skip_hours)
        ids = [c.id for c in db.scalars(q) if not (skip_hours and c.market_checked_at and c.market_checked_at > recent)]
    done = 0
    with _client() as cl:
        for cid in ids:
            try:
                with session_scope() as db:
                    c = db.get(Company, cid)
                    url = screener_url(c, cl)
                    if not url:
                        c.market_checked_at = now()
                        c.market_note = "No Screener page found: set its NSE symbol / BSE code"
                        continue
                    c.screener_url = url
                    r = cl.get(url)
                    if r.status_code == 404 and "/consolidated/" in url:
                        r = cl.get(url.replace("consolidated/", ""))
                    r.raise_for_status()
                    save_screener(db, c, parse_screener(r.text))
                done += 1
            except polite.Refused as e:  # Screener paused or at its ceiling: the rest wait for the next run
                log.info("Screener reads stopped: %s", e)
                break
            except Exception as e:
                log.info("Screener read failed for company %s: %s", cid, e)
                with session_scope() as db:  # tried today; the evening run tries again
                    c = db.get(Company, cid)
                    c.market_checked_at, c.market_note = now(), f"Couldn't read Screener: {str(e)[:200]}"
    status["filings_at"] = datetime.now()
    send_alerts()
    return {"companies": len(ids), "read": done}


def next_results(filings) -> date | None:
    """Board-meeting date for results, from a recent 'Board Meeting Intimation' filing ('...on November 12, 2026')."""
    for f in filings:
        text = f"{f.title} {f.summary or ''}"
        if f.kind != "announcement" or "board meeting" not in text.lower() or "result" not in text.lower():
            continue
        for m in re.finditer(r"(\d{1,2})(?:st|nd|rd|th)?\s+([A-Z][a-z]+),?\s+(\d{4})|([A-Z][a-z]+)\s+(\d{1,2}),?\s+(\d{4})",
                             text):
            d, mon, y = (m.group(1), m.group(2), m.group(3)) if m.group(1) else (m.group(5), m.group(4), m.group(6))
            for fmt in ("%d %B %Y", "%d %b %Y"):
                try:
                    when = datetime.strptime(f"{d} {mon} {y}", fmt).date()
                except ValueError:
                    continue
                if when >= date.today():
                    return when
    return None


# ---------------------------------------------------------------- schedule

def tick():
    """Once a minute: prices every 30 minutes in market hours and once after the close; results and filings each
    evening; a first full read for anything never read."""
    n = datetime.now()
    today = n.date().isoformat()
    workday = n.weekday() < 5
    with session_scope() as db:
        listed = db.scalars(tracked_query().where(Company.listed == "Listed", Company.ticker.is_not(None))).all()
        priced = set(db.scalars(select(PriceBar.company_id).distinct()))
        never_priced = [c.id for c in listed if c.id not in priced
                        and (c.id not in _tried or n - _tried[c.id] > timedelta(hours=6))]
        never_read = [c.id for c in listed if c.market_checked_at is None]
        eod_done = get_setting(db, "prices_eod_day") == today
        filings_done = get_setting(db, "filings_day") == today
    if never_read:
        refresh_filings(never_read)  # also fills the Screener id that BSE-only prices need
    if never_priced:
        refresh_prices(never_priced)
    last = status["prices_at"]
    if workday and MARKET_OPEN <= n.time() <= MARKET_CLOSE and (last is None or n - last >= timedelta(minutes=30)):
        refresh_prices()
    if workday and n.time() >= dtime(16, 0) and not eod_done:
        refresh_prices()
        with session_scope() as db:
            set_setting(db, "prices_eod_day", today)
    if n.time() >= dtime(19, 0) and not filings_done:
        refresh_filings(skip_hours=3)
        with session_scope() as db:
            set_setting(db, "filings_day", today)


def _loop():
    time.sleep(90)  # let startup jobs finish first
    while True:
        if _lock.acquire(blocking=False):
            status["running"] = True
            try:
                tick()
                status["note"] = ""
            except Exception as e:
                status["note"] = str(e)[:300]
                log.exception("market data loop")
            finally:
                status["running"] = False
                _lock.release()
        time.sleep(60)


def start_background():
    threading.Thread(target=_loop, name="markets", daemon=True).start()


def run_now(company_ids: list[int] | None = None):
    """'Refresh now' button: filings, then prices, in the background (skipped if a read is already running)."""
    def go():
        if not _lock.acquire(blocking=False):
            return
        status["running"] = True
        try:
            refresh_filings(company_ids)
            refresh_prices(company_ids)
        except Exception:
            log.exception("market refresh")
        finally:
            status["running"] = False
            _lock.release()
    threading.Thread(target=go, name="markets-now", daemon=True).start()
