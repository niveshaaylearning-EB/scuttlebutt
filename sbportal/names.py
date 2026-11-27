"""Correct company names when ideas are added.

* Listed companies take their official name from Screener (e.g. "acme" -> "Acme Industries Ltd"), with the
  NSE symbol / BSE code from the Screener link.
* Anything else is treated as private and gets its spelling corrected from search suggestions
  ("ultraviolete" -> "Ultraviolette", "Fresh Bazar" -> "Fresh Bazaar").
"""
import difflib
import logging
import re
import time

import httpx

from . import config
from .utils import norm_key

log = logging.getLogger("sbportal.names")
SUFFIX = re.compile(r"(?i)\b(ltd|limited|pvt|private|inc|corp|corporation|co|company|the)\b\.?")


def _plain(s: str) -> str:
    """'Café' -> 'cafe' (accents off, lower case)."""
    import unicodedata
    return unicodedata.normalize("NFKD", s or "").encode("ascii", "ignore").decode().lower()


def _core(name: str) -> str:
    return norm_key(SUFFIX.sub(" ", _plain(name)))


def _client() -> httpx.Client:
    return httpx.Client(headers={"User-Agent": config.BROWSER_UA, "Accept-Language": "en-IN,en"}, timeout=15,
                        follow_redirects=True)


def screener_search(c: httpx.Client, q: str) -> list[dict]:
    """Screener's own company search (what its search box shows)."""
    try:
        r = c.get("https://www.screener.in/api/company/search/", params={"q": q, "v": "3", "fts": "1"})
        rows = r.json() if r.status_code == 200 else []
    except Exception:
        return []
    return [x for x in rows if isinstance(x, dict) and x.get("url", "").startswith("/company/")]


def suggestions(c: httpx.Client, q: str) -> list[str]:
    """Search-box suggestions (spelling-corrected): 'ultraviolete' -> 'ultraviolette', 'ultraviolette f77', …"""
    try:
        r = c.get("https://duckduckgo.com/ac/", params={"q": q, "kl": "in-en"})
        return [x.get("phrase", "") for x in r.json() if isinstance(x, dict)]
    except Exception:
        return []


def _matches(typed: str, official: str) -> bool:
    """'acme food' ~ 'Acme Foods Ltd', 'akme' ~ 'Acme Industries Ltd', not 'Bolt' ~ 'Bolton'."""
    t, o = _core(typed), _core(official)
    if not t or not o:
        return False
    if o.startswith(t) and len(t) >= 4:
        return True
    tw = [w for w in re.findall(r"[a-z0-9]+", SUFFIX.sub(" ", typed.lower())) if w]
    ow = [w for w in re.findall(r"[a-z0-9]+", SUFFIX.sub(" ", official.lower())) if w]

    def close(a, b):  # a typo, not a different word: same start, same length give or take one, nearly the same
        return (a[:2] == b[:2] and abs(len(a) - len(b)) <= 1  # letters ("ampere" isn't "kamper", "freshcut" isn't
                and difflib.SequenceMatcher(None, a, b).ratio() >= 0.85)  # "fresh")
    if tw and len(ow) >= len(tw) and all(close(a, b) for a, b in zip(tw, ow)):
        return True
    return t[:3] == o[:3] and difflib.SequenceMatcher(None, t, o[:len(t) + 2]).ratio() >= 0.88


def _nice(s: str, typed: str) -> str:
    """Title Case for all-lowercase words ('blue river' -> 'Blue River'); a word typed with its own capitals
    keeps them when the spelling didn't change ('DailyObjects')."""
    typed_words = {w.lower(): w for w in typed.split()}
    out = []
    for w in s.split():
        mine = typed_words.get(w.lower())
        if mine and mine != mine.lower():
            out.append(mine)
        else:
            out.append(w[:1].upper() + w[1:] if w == w.lower() else w)
    return " ".join(out)


def _ticker(url: str) -> str | None:
    m = re.match(r"/company/([^/]+)/", url or "")
    return m.group(1) if m else None


review = {"running": False, "done": 0, "total": 0, "rows": [], "at": None}  # name check of existing ideas


def run_review():
    """Check every idea's name in the background; the page lists the suggested corrections to accept or skip."""
    import threading
    from sqlalchemy import select

    from .db import session_scope
    from .models import Project

    def go():
        with session_scope() as db:
            ideas = [(p.id, p.title) for p in db.scalars(select(Project).where(Project.section == "ideas")
                                                         .order_by(Project.title))]
        review.update(running=True, done=0, total=len(ideas), rows=[])
        try:
            with _client() as c:
                for pid, title in ideas:
                    try:
                        r = resolve(title, c)
                        if r["changed"]:
                            review["rows"].append({"pid": pid, "old": title, **r})
                    except Exception:
                        log.exception("name check failed for %s", title)
                    review["done"] += 1
                    time.sleep(0.5)
        finally:
            from datetime import datetime
            review.update(running=False, at=datetime.now())
    if not review["running"]:
        threading.Thread(target=go, name="name-check", daemon=True).start()


def resolve(name: str, c: httpx.Client | None = None) -> dict:
    """{'name', 'listed', 'ticker', 'screener_url', 'changed', 'how'} for what someone typed."""
    from .automap import is_company_name
    typed = re.sub(r"\s+", " ", name or "").strip()
    out = {"name": typed, "listed": None, "ticker": None, "screener_url": None, "changed": False, "how": "as typed"}
    if not typed or not is_company_name(typed):
        return out  # themes like "Ather/Ola/Simple" stay as written
    own = c is None
    c = c or _client()
    try:
        def listed(q):
            for row in screener_search(c, q)[:3]:
                if _matches(q, row["name"]) or _matches(typed, row["name"]):
                    return row
            return None

        hit = listed(typed)
        corrected = typed
        if not hit:
            words = len(typed.split())
            sugg = suggestions(c, typed)[:6]
            typed_words = [w for w in re.findall(r"[a-z0-9]+", _plain(typed))]
            # the name as typed is itself a known search ("acme equipment …"): it's spelt right, keep it
            if not any(re.findall(r"[a-z0-9]+", _plain(s))[:len(typed_words)] == typed_words for s in sugg):
                for s in sugg:
                    first = " ".join(s.split()[:words])
                    if difflib.SequenceMatcher(None, _core(typed), _core(first)).ratio() >= 0.8:
                        corrected = first
                        break
            if norm_key(corrected) != norm_key(typed):
                time.sleep(0.3)
                hit = listed(corrected)
        if not hit and len(_core(typed)) >= 5:  # typo in a listed name: "goldium" -> search "goldi"
            time.sleep(0.3)
            for row in screener_search(c, typed.split()[0][:5])[:8]:
                if _matches(typed, row["name"]):
                    hit = row
                    break
        if hit:
            out.update(name=hit["name"], listed=True, ticker=_ticker(hit["url"]),
                       screener_url="https://www.screener.in" + hit["url"], how="Screener")
        elif norm_key(_plain(corrected)) == norm_key(_plain(typed)):
            # same letters (only accents, case or a hyphen differ): keep what was typed, just capitalise lowercase
            out.update(name=_nice(typed, typed) if typed == typed.lower() else typed, listed=False, how="as typed")
        else:
            out.update(name=_nice(corrected, typed), listed=False, how="spelling")
        out["changed"] = out["name"] != typed
        return out
    finally:
        if own:
            c.close()
