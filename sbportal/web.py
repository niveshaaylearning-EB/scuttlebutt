"""Shared helpers for routes: templates, flash messages, form parsing."""
import json
from datetime import date, datetime
from urllib.parse import urlencode

from fastapi import Request
from fastapi.responses import RedirectResponse
from fastapi.templating import Jinja2Templates
from markupsafe import Markup, escape

from . import config
from .config import PKG_DIR
from .utils import fmt_range, to_date

templates = Jinja2Templates(directory=str(PKG_DIR / "templates"))


def _fdate(d, fmt="%d %b %Y"):
    if not d:
        return ""
    if isinstance(d, str):
        return d
    return d.strftime(fmt)


def _relday(d):
    if not d:
        return ""
    if isinstance(d, datetime):
        d = d.date()
    delta = (d - date.today()).days
    if delta == 0:
        return "today"
    if delta == 1:
        return "tomorrow"
    if delta == -1:
        return "yesterday"
    if delta > 0:
        return f"in {delta} days"
    return f"{-delta} days ago"


def _nl2br(s):
    if not s:
        return ""
    return Markup("<br>".join(escape(s).split("\n")))


def _linkify(s):
    if not s:
        return ""
    s = str(s)
    if s.startswith(("http://", "https://")):
        return Markup(f'<a href="{escape(s)}" target="_blank" rel="noopener">{escape(_short_url(s))}</a>')
    if s.startswith("www."):
        return Markup(f'<a href="https://{escape(s)}" target="_blank" rel="noopener">{escape(s)}</a>')
    return s


def _short_url(u):
    u = (u or "").replace("https://", "").replace("http://", "").replace("www.", "")
    return u if len(u) <= 45 else u[:42] + "..."


def _domain(u):
    """'https://www.acmee.in/visitors' -> 'acmee.in'"""
    return (u or "").split("://")[-1].split("/")[0].removeprefix("www.")


def _sbfmt(v, unit=None):
    """Numbers as the brand tracker shows them: ₹2.40 cr / ₹3.5 L / 12,450 (Indian grouping)."""
    if v is None:
        return "–"
    if unit == "inr":
        if abs(v) >= 1e7:
            return f"₹{v / 1e7:.2f} cr"
        if abs(v) >= 1e5:
            return f"₹{v / 1e5:.1f} L"
        return f"₹{v:,.0f}"
    if abs(v) < 1000:
        return f"{v:g}" if v != int(v) else str(int(v))
    if v < 0:
        return "-" + _sbfmt(-v)
    s = f"{int(round(v))}"
    head, tail = s[:-3], s[-3:]
    head = ",".join([head[max(0, i - 2):i] for i in range(len(head), 0, -2)][::-1]) if head else ""
    return f"{head},{tail}" if head else tail


def _rupees(v):
    """12345.5 -> '₹12,346'; 1234567 -> '₹12,34,567' (whole rupees, Indian grouping)."""
    if v is None:
        return "–"
    s = _sbfmt(round(v)) if abs(v) >= 1000 else str(int(round(v)))
    return ("-₹" + s.lstrip("-")) if v < 0 else "₹" + s


def _filesize(n):
    if not n:
        return ""
    for unit in ("B", "KB", "MB", "GB"):
        if n < 1024:
            return f"{n:.0f} {unit}" if unit == "B" else f"{n:.1f} {unit}"
        n /= 1024
    return f"{n:.1f} TB"


def _tel(phone):
    if not phone:
        return ""
    first = phone.split(",")[0]
    digits = "".join(ch for ch in first if ch.isdigit() or ch == "+")
    return digits


def _status_class(s):
    return {
        "Idea": "grey", "Planned": "blue", "In Field": "amber", "Analysis": "purple", "Concluded": "green",
        "On Hold": "red", "To review": "blue", "Shortlisted": "amber", "Attending": "green",
        "Attended": "grey", "Not relevant": "red", "Auto-hidden": "red",
    }.get(s, "grey")


templates.env.filters.update(
    fdate=_fdate, relday=_relday, nl2br=_nl2br, linkify=_linkify, short_url=_short_url, domain=_domain,
    filesize=_filesize, tel=_tel, status_class=_status_class, daterange=lambda e: fmt_range(e.start_date, e.end_date),
    rupees=_rupees, count=_sbfmt,  # 12,34,567 (Indian grouping)
)
templates.env.globals.update(cfg=config, today=date.today, now=datetime.now, json=json, SBfmt=_sbfmt)


def _news_label(tags):
    from .news import label
    return label(tags)


templates.env.globals["news_label"] = _news_label


def _login_mode():
    from .auth import login_mode
    return login_mode()


templates.env.globals["login_mode"] = _login_mode


def _is_owner(user):
    from .vault import is_owner
    return is_owner(user)


templates.env.globals["is_owner"] = _is_owner
templates.env.tests["startswith"] = lambda s, prefix: str(s or "").startswith(prefix)


def flash(request: Request, message: str, kind: str = "ok"):
    msgs = request.session.get("_flash", [])
    msgs.append([kind, message])
    request.session["_flash"] = msgs


def render(request: Request, name: str, **ctx):
    ctx.setdefault("user", getattr(request.state, "user", None))
    ctx["flashes"] = request.session.pop("_flash", [])
    ctx["request"] = request
    ctx["path"] = request.url.path
    return templates.TemplateResponse(request, name, ctx)


def redirect(url: str, **params) -> RedirectResponse:
    if params:
        clean = {k: v for k, v in params.items() if v not in (None, "")}
        if clean:
            url = f"{url}{'&' if '?' in url else '?'}{urlencode(clean)}"
    return RedirectResponse(url, status_code=303)


def back(request: Request, fallback: str = "/") -> RedirectResponse:
    ref = request.headers.get("referer") or fallback
    return RedirectResponse(ref, status_code=303)


class Form:
    """Small wrapper around starlette FormData with typed getters."""

    def __init__(self, data):
        self.data = data

    def str(self, key, default=None):
        v = self.data.get(key)
        if v is None or isinstance(v, (bytes,)) or hasattr(v, "filename"):
            return default
        v = str(v).strip()
        return v if v else default

    def int(self, key, default=None):
        v = self.str(key)
        try:
            return int(v) if v is not None else default
        except ValueError:
            return default

    def date(self, key):
        return to_date(self.str(key))

    def bool(self, key):
        return self.str(key) in ("1", "on", "true", "yes")

    def list(self, key):
        return [str(v).strip() for v in self.data.getlist(key) if str(v).strip()]

    def ints(self, key):
        out = []
        for v in self.data.getlist(key):
            try:
                out.append(int(v))
            except (TypeError, ValueError):
                pass
        return out

    def files(self, key):
        return [f for f in self.data.getlist(key) if hasattr(f, "filename") and f.filename]


async def read_form(request: Request) -> Form:
    return Form(await request.form(max_part_size=config.MAX_UPLOAD_MB * 1024 * 1024))


def page_args(request: Request, **override) -> str:
    """Rebuild the current query string with overrides (for pagination/filter links)."""
    q = dict(request.query_params)
    q.update({k: v for k, v in override.items()})
    q = {k: v for k, v in q.items() if v not in (None, "")}
    return "?" + urlencode(q) if q else ""


templates.env.globals["page_args"] = page_args
