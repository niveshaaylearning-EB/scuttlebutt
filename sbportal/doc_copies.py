"""Copies of linked documents kept in the database, so the library opens from the portal itself.

* Google Docs / Sheets / Slides are saved as Word / Excel / PowerPoint; Drive, OneDrive and SharePoint files as they are.
* Links shared as "anyone with the link" download directly. A copy is re-fetched every day (files of 10 MB+ weekly),
  so edits made in the original show up here too (modified_at = when the content last changed).
* Private links can't be fetched without someone's sign-in: they keep their link plus a note saying why. With
  POWER_AUTOMATE_URL set, OneDrive / SharePoint files go through that flow (it runs under its owner's login).
"""
import base64
import hashlib
import io
import logging
import mimetypes
import re
import threading
import time
import zipfile
from datetime import timedelta
from email.message import Message
from urllib.parse import parse_qsl, unquote, urlencode, urlparse, urlunparse

import httpx
from sqlalchemy import and_, or_, select, update

from . import config, polite
from .db import session_scope
from .models import Document, DocumentFile, now

log = logging.getLogger("sbportal.docs")
progress = {"running": False, "last": None, "saved": 0, "failed": 0}
_lock = threading.Lock()

MAX_BYTES = 80 * 1024 * 1024
REFRESH = timedelta(hours=20)
REFRESH_BIG = timedelta(days=7)
OFFICE = {"document": ("docx", "application/vnd.openxmlformats-officedocument.wordprocessingml.document"),
          "spreadsheets": ("xlsx", "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet"),
          "presentation": ("pptx", "application/vnd.openxmlformats-officedocument.presentationml.presentation")}
OFFICE_NAME = re.compile(r"\.(docx?|xlsx?|xlsb|xlsm|pptx?|pdf|csv)\s*$", re.I)
SIGN_IN_PAGES = ("accounts.google.", "login.microsoftonline.", "login.live.")


class NoCopy(Exception):
    """The link can't be saved; the message (shown on the document) says why."""


def _filename(r: httpx.Response) -> str | None:
    cd = r.headers.get("content-disposition")
    if not cd:
        return None
    m = Message()
    m["content-disposition"] = cd
    return m.get_filename()  # understands filename*=UTF-8''... too


def _download(c: httpx.Client, url: str) -> tuple[bytes, str | None, str | None] | int:
    """The file, or the HTTP status when what came back isn't a file (a sign-in page counts as 401)."""
    with c.stream("GET", url) as r:
        if any(h in str(r.url) for h in SIGN_IN_PAGES):
            return 401
        ctype = r.headers.get("content-type", "").split(";")[0].strip().lower()
        if r.status_code != 200 or ctype == "text/html":
            return r.status_code if r.status_code != 200 else 401
        buf, size = [], 0
        for chunk in r.iter_bytes():
            size += len(chunk)
            if size > MAX_BYTES:
                raise NoCopy(f"Larger than {MAX_BYTES // 1024 // 1024} MB, kept as a link")
            buf.append(chunk)
        data = b"".join(buf)
        if data[:200].lstrip().lower().startswith((b"<!doctype html", b"<html")):
            return 401
        last = unquote(urlparse(str(r.url)).path.rsplit("/", 1)[-1])  # OneDrive names the file in its address
        return data, _filename(r) or (last if re.search(r"\.\w{2,5}$", last) else None), ctype or None


def _with_download(url: str) -> str:
    p = urlparse(url)
    q = [(k, v) for k, v in parse_qsl(p.query) if k != "download"] + [("download", "1")]
    return urlunparse(p._replace(query=urlencode(q)))


def _power_automate(c: httpx.Client, link: str, resolved: str) -> tuple[bytes, str | None, str | None] | None:
    if not config.POWER_AUTOMATE_URL:
        return None
    share_id = "u!" + base64.urlsafe_b64encode(resolved.encode()).decode().rstrip("=")
    p = urlparse(resolved)
    r = c.post(config.POWER_AUTOMATE_URL, json={"url": link, "resolved": resolved, "share_id": share_id,
                                                "site": f"{p.scheme}://{p.netloc}"}, timeout=120)
    if r.status_code != 200 or not r.content:
        log.info("power automate gave %s for %s", r.status_code, link)
        return None
    ctype = r.headers.get("content-type", "").split(";")[0].strip().lower()
    if ctype == "application/json":  # {"$content-type", "$content"} or {"name", "contentType", "content"}
        j = r.json()
        b64 = j.get("$content") or j.get("content")
        if not b64:
            return None
        return base64.b64decode(b64), j.get("name"), j.get("$content-type") or j.get("contentType")
    return r.content, _filename(r), ctype or None


def fetch(url: str, title: str = "") -> tuple[bytes, str | None, str | None]:
    """Download what the link points at. Raises NoCopy with a reason a person can act on."""
    host = urlparse(url).netloc.lower()
    with httpx.Client(headers={"User-Agent": config.BROWSER_UA}, timeout=60, follow_redirects=True) as c:
        if "docs.google.com" in host or "drive.google.com" in host:
            if "/folders/" in url:
                raise NoCopy("It's a Google Drive folder: link the files inside it instead")
            m = re.search(r"/(document|spreadsheets|presentation)/d/([\w-]+)", url)
            fid = m.group(2) if m else (re.search(r"/file/d/([\w-]+)", url) or re.search(r"[?&]id=([\w-]+)", url) or [None, None])[1]
            if not fid:
                raise NoCopy("Couldn't read the file id from this Google link")
            raw = f"https://drive.usercontent.google.com/download?id={fid}&export=download&confirm=t"
            tries = [raw]
            if m:  # a Google Doc/Sheet/Slides; Word/Excel files opened in Google Docs download as they are
                export = f"https://docs.google.com/{m.group(1)}/d/{fid}/export?format={OFFICE[m.group(1)][0]}"
                tries = [raw, export] if "rtpof=true" in url or OFFICE_NAME.search(title or "") else [export, raw]
            statuses = []
            for u in tries:
                got = _download(c, u)
                if not isinstance(got, int):
                    data, name, ctype = got
                    if m and u.startswith("https://docs.google.com") and not name:
                        name = f"{title or 'document'}.{OFFICE[m.group(1)][0]}"
                    return data, name, ctype
                statuses.append(got)
            if 401 in statuses or 403 in statuses:
                raise NoCopy("Private on Google Drive: share it as \"Anyone with the link\" (viewer), or upload the file")
            raise NoCopy("Google says this file is gone or not shared any more")

        if "1drv.ms" in host or "sharepoint.com" in host or "onedrive" in host:
            # the share link itself asked for the file; else each address it redirects through (the last one is
            # often the Word / Excel viewer page, which never gives the file)
            got, resolved = _download(c, _with_download(url)), url
            if isinstance(got, int):
                first = c.get(url)
                resolved = str(first.url)
                for hop in [str(h.url) for h in first.history[1:]] + [resolved]:
                    if any(h in hop for h in SIGN_IN_PAGES):
                        break
                    got = _download(c, _with_download(hop))
                    if not isinstance(got, int):
                        break
            if not isinstance(got, int):
                return got
            pa = _power_automate(c, url, resolved)
            if pa:
                return pa
            if got == 404:
                raise NoCopy("OneDrive says this file is gone or not shared any more")
            raise NoCopy("Private on OneDrive / SharePoint: needs a Microsoft sign-in (Power Automate flow), "
                         "or share it as \"Anyone with the link\"")
    raise NoCopy("Only Google Drive, OneDrive and SharePoint links can be saved; this one stays a link")


def _texts(xml: bytes) -> bytes:
    return b"".join(re.findall(rb"<t[^>]*>([^<]*)</t>", xml))


def fingerprint(data: bytes) -> str:
    """What the file says, ignoring what changes on every Google export (zip times, random ids, the order of a
    spreadsheet's string table), so "last changed" means the content changed."""
    try:
        z = zipfile.ZipFile(io.BytesIO(data)) if data[:2] == b"PK" else None
    except zipfile.BadZipFile:
        z = None
    if z is None:
        return hashlib.sha1(data).hexdigest()
    names, h = z.namelist(), hashlib.sha1()
    sheets = sorted((n for n in names if re.fullmatch(r"xl/worksheets/sheet\d+\.xml", n)),
                    key=lambda n: int(re.search(r"\d+", n).group()))
    if sheets:  # Excel: every cell's own text / number / formula, in place
        strings = [_texts(si) for si in re.findall(rb"<si>(.*?)</si>", z.read("xl/sharedStrings.xml"), re.S)] \
            if "xl/sharedStrings.xml" in names else []
        for n in sheets:
            h.update(n.encode())
            for ref, attrs, body in re.findall(rb'<c r="([A-Z]+\d+)"([^>]*?)(?:/>|>(.*?)</c>)', z.read(n), re.S):
                v = re.search(rb"<v>([^<]*)</v>", body)
                val = v.group(1) if v else _texts(body)
                if v and b't="s"' in attrs and val.isdigit() and int(val) < len(strings):
                    val = strings[int(val)]
                f = re.search(rb"<f[^>]*>([^<]*)</f>", body)
                h.update(ref + b"=" + val + (b"|" + f.group(1) if f else b"") + b"\n")
        return h.hexdigest()
    for n in sorted(names):  # Word / PowerPoint: the text in order, pictures by content
        raw = z.read(n)
        h.update(n.encode())
        h.update(b"\0".join(re.findall(rb">([^<]+)<", raw)) if n.endswith((".xml", ".rels")) else hashlib.sha1(raw).digest())
    return h.hexdigest()


def store(db, doc: Document, data: bytes, filename: str | None, ctype: str | None) -> bool:
    """Save the bytes for a document. True when the content is new or changed."""
    sha = fingerprint(data)
    old = db.scalar(select(DocumentFile.sha1).where(DocumentFile.document_id == doc.id))
    if old is None:
        db.add(DocumentFile(document_id=doc.id, data=data, sha1=sha))
    elif old != sha:
        db.execute(update(DocumentFile).where(DocumentFile.document_id == doc.id)
                   .values(data=data, sha1=sha, saved_at=now()))
    changed = old != sha
    doc.copy_at = doc.copy_tried_at = now()
    doc.copy_note = None
    doc.size = len(data)
    if filename:
        doc.filename = filename[:300]
    doc.content_type = (ctype if ctype and ctype != "application/octet-stream" else None) \
        or mimetypes.guess_type(doc.filename or "")[0] or ctype
    if changed:
        doc.modified_at = now()
    return changed


def save_copy(doc_id: int) -> str:
    """Fetch one document's link into the database. Returns what happened."""
    with session_scope() as db:
        doc = db.get(Document, doc_id)
        if not doc or not doc.url:
            return "no link"
        url, title = doc.url, doc.title
    try:
        data, name, ctype = fetch(url, title)
        note = None
    except NoCopy as e:
        data, note = None, str(e)
    except httpx.HTTPError as e:
        data, note = None, f"Couldn't reach it ({type(e).__name__}); will try again tomorrow"
    except polite.Refused as e:
        data, note = None, f"Not fetched: {e}; will try again tomorrow"
    with session_scope() as db:
        doc = db.get(Document, doc_id)
        if doc is None:
            return "deleted meanwhile"
        if data is None:
            doc.copy_tried_at = now()
            doc.copy_note = note[:300]
            return "not saved: " + note
        return "changed" if store(db, doc, data, name, ctype) else "same as before"


def due_ids(db) -> list[int]:
    """Never tried, small files not checked for a day, big files (10 MB+) not checked for a week."""
    big = 10 * 1024 * 1024
    return list(db.scalars(select(Document.id).where(
        Document.url.is_not(None), Document.url != "",
        or_(Document.copy_tried_at.is_(None),
            and_(or_(Document.size.is_(None), Document.size < big), Document.copy_tried_at < now() - REFRESH),
            Document.copy_tried_at < now() - REFRESH_BIG)).order_by(Document.id)))


def run() -> dict:
    if not _lock.acquire(blocking=False):
        return {"error": "already running"}
    progress.update(running=True, saved=0, failed=0)
    try:
        with session_scope() as db:
            ids = due_ids(db)
        for did in ids:
            try:
                res = save_copy(did)
            except Exception:
                log.exception("saving document %s failed", did)
                res = "not saved"
            progress["failed" if res.startswith("not saved") else "saved"] += 1
            time.sleep(0.5)
        progress["last"] = now()
        return {"checked": len(ids), "saved": progress["saved"], "failed": progress["failed"]}
    finally:
        progress["running"] = False
        _lock.release()


def start(doc_ids: list[int] | None = None):
    """Save these documents now (e.g. a link just added), or everything due."""
    target = (lambda: [save_copy(i) for i in doc_ids]) if doc_ids else run
    threading.Thread(target=target, name="doc-copies", daemon=True).start()


def _loop():
    time.sleep(90)
    while True:
        try:
            res = run()
            if res.get("checked"):
                log.info("document copies: %s", res)
        except Exception:
            log.exception("document copies failed")
        time.sleep(3 * 3600)


def start_background():
    threading.Thread(target=_loop, name="doc-copies-loop", daemon=True).start()
