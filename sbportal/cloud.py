"""Google Drive + Microsoft 365 (OneDrive / SharePoint) documents, linked instead of uploaded.

* Each person connects their own accounts (Account page). Nothing is copied: the portal stores links.
* An idea can point at a cloud folder; every file in it (two levels deep) is listed on the idea, re-checked daily.
* "Find files" searches both drives for the company name and lets you pick what to attach.
"""
import base64
import json
import logging
import re
import secrets
import threading
import time
from datetime import datetime, timedelta
from urllib.parse import parse_qs, urlencode, urlparse

import httpx
from sqlalchemy import select

from . import config, outlook
from .db import session_scope
from .models import Document, Project, ProjectNote, User, now

log = logging.getLogger("sbportal.cloud")

GRAPH = "https://graph.microsoft.com/v1.0"
G_AUTH = "https://accounts.google.com/o/oauth2/v2/auth"
G_TOKEN = "https://oauth2.googleapis.com/token"
G_FILES = "https://www.googleapis.com/drive/v3/files"
G_SCOPES = "openid email https://www.googleapis.com/auth/drive.readonly"
G_FOLDER = "application/vnd.google-apps.folder"


class CloudError(Exception):
    pass


# ------------------------------------------------------------------ Google sign-in

def google_enabled() -> bool:
    return bool(config.GOOGLE_CLIENT_ID and config.GOOGLE_CLIENT_SECRET)


def google_auth_url() -> tuple[str, str]:
    state = secrets.token_urlsafe(24)
    q = {"client_id": config.GOOGLE_CLIENT_ID, "redirect_uri": config.GOOGLE_REDIRECT_URI, "response_type": "code",
         "scope": G_SCOPES, "access_type": "offline", "prompt": "consent", "include_granted_scopes": "true",
         "state": state}
    return f"{G_AUTH}?{urlencode(q)}", state


def google_finish(user: User, code: str) -> None:
    r = httpx.post(G_TOKEN, data={"code": code, "client_id": config.GOOGLE_CLIENT_ID,
                                  "client_secret": config.GOOGLE_CLIENT_SECRET,
                                  "redirect_uri": config.GOOGLE_REDIRECT_URI, "grant_type": "authorization_code"},
                   timeout=30)
    if r.status_code != 200:
        raise CloudError(f"Google sign-in failed: {r.text[:200]}")
    tok = r.json()
    tok["expires_at"] = time.time() + int(tok.get("expires_in", 3600)) - 60
    info = httpx.get("https://openidconnect.googleapis.com/v1/userinfo",
                     headers={"Authorization": f"Bearer {tok['access_token']}"}, timeout=20)
    user.google_account = info.json().get("email") if info.status_code == 200 else None
    user.google_token_json = json.dumps(tok)


def _google_token(user: User) -> str | None:
    if not google_enabled() or not user.google_token_json:
        return None
    tok = json.loads(user.google_token_json)
    if tok.get("expires_at", 0) > time.time():
        return tok["access_token"]
    if not tok.get("refresh_token"):
        return None
    r = httpx.post(G_TOKEN, data={"client_id": config.GOOGLE_CLIENT_ID, "client_secret": config.GOOGLE_CLIENT_SECRET,
                                  "refresh_token": tok["refresh_token"], "grant_type": "refresh_token"}, timeout=30)
    if r.status_code != 200:
        log.warning("google refresh failed for %s: %s", user.username, r.text[:200])
        return None
    new = r.json()
    tok.update(access_token=new["access_token"], expires_at=time.time() + int(new.get("expires_in", 3600)) - 60)
    user.google_token_json = json.dumps(tok)
    return tok["access_token"]


def google_connected(user: User) -> bool:
    return bool(google_enabled() and user.google_token_json)


def microsoft_connected(user: User) -> bool:
    return outlook.connected(user)


# ------------------------------------------------------------------ file records

def _g_file(f: dict) -> dict:
    return {"id": f"gdrive:{f['id']}", "name": f.get("name"), "url": f.get("webViewLink"), "kind": "gdrive",
            "modified": (f.get("modifiedTime") or "")[:19], "folder": f.get("mimeType") == G_FOLDER}


def _m_file(f: dict) -> dict:
    drive = ((f.get("parentReference") or {}).get("driveId") or "")
    return {"id": f"onedrive:{drive}:{f.get('id')}", "name": f.get("name"), "url": f.get("webUrl"), "kind": "onedrive",
            "modified": (f.get("lastModifiedDateTime") or "")[:19], "folder": "folder" in f}


# ------------------------------------------------------------------ search

def _g_get(token, params):
    r = httpx.get(G_FILES, params=params, headers={"Authorization": f"Bearer {token}"}, timeout=30)
    if r.status_code != 200:
        raise CloudError(f"Google Drive error {r.status_code}: {r.text[:200]}")
    return r.json()


def search(user: User, text: str, limit: int = 25) -> list[dict]:
    """Search the person's Google Drive and Microsoft 365 for a company name (file names and contents)."""
    results, errors = [], []
    text = text.strip()
    if not text:
        return []
    gtok = _google_token(user)
    if gtok:
        safe = text.replace("\\", "\\\\").replace("'", "\\'")
        try:
            data = _g_get(gtok, {
                "q": f"(name contains '{safe}' or fullText contains '{safe}') and trashed = false",
                "fields": "files(id,name,webViewLink,mimeType,modifiedTime)", "pageSize": limit,
                "corpora": "allDrives", "includeItemsFromAllDrives": "true", "supportsAllDrives": "true",
                "orderBy": "modifiedTime desc"})
            results += [_g_file(f) for f in data.get("files", [])]
        except CloudError as e:
            errors.append(str(e))
    mtok = outlook._token(user) if outlook.enabled() else None
    if mtok:
        body = {"requests": [{"entityTypes": ["driveItem"], "query": {"queryString": text}, "from": 0, "size": limit}]}
        r = httpx.post(f"{GRAPH}/search/query", json=body, headers={"Authorization": f"Bearer {mtok}"}, timeout=30)
        if r.status_code == 200:
            for cont in (r.json().get("value") or [{}])[0].get("hitsContainers", []):
                for hit in cont.get("hits", []):
                    results.append(_m_file(hit.get("resource", {})))
        else:
            errors.append(f"Microsoft 365 error {r.status_code}: {r.text[:200]}")
    if not gtok and not mtok:
        raise CloudError("Connect Google Drive or Microsoft 365 first (Account page).")
    if errors and not results:
        raise CloudError("; ".join(errors))
    return [r for r in results if not r["folder"]]


# ------------------------------------------------------------------ folder listing

def folder_kind(url: str) -> str | None:
    host = urlparse(url).netloc.lower()
    if "drive.google.com" in host or "docs.google.com" in host:
        return "gdrive"
    if any(h in host for h in ("sharepoint.com", "1drv.ms", "onedrive.live.com", "onedrive.com")):
        return "onedrive"
    return None


def _google_folder_id(url: str) -> str | None:
    m = re.search(r"/folders/([\w-]+)", url)
    if m:
        return m.group(1)
    return (parse_qs(urlparse(url).query).get("id") or [None])[0]


def list_folder(user: User, url: str, depth: int = 2) -> list[dict]:
    kind = folder_kind(url)
    if kind == "gdrive":
        token = _google_token(user)
        if not token:
            raise CloudError("This is a Google Drive folder: connect Google Drive first (Account page).")
        fid = _google_folder_id(url)
        if not fid:
            raise CloudError("Couldn't read the folder id from that Google Drive link.")
        out, queue = [], [(fid, 0)]
        while queue:
            folder, level = queue.pop()
            token_page = None
            while True:
                params = {"q": f"'{folder}' in parents and trashed = false", "pageSize": 200,
                          "fields": "nextPageToken, files(id,name,webViewLink,mimeType,modifiedTime)",
                          "includeItemsFromAllDrives": "true", "supportsAllDrives": "true"}
                if token_page:
                    params["pageToken"] = token_page
                data = _g_get(token, params)
                for f in data.get("files", []):
                    rec = _g_file(f)
                    if rec["folder"]:
                        if level + 1 < depth:
                            queue.append((f["id"], level + 1))
                    else:
                        out.append(rec)
                token_page = data.get("nextPageToken")
                if not token_page:
                    break
        return out
    if kind == "onedrive":
        token = outlook._token(user) if outlook.enabled() else None
        if not token:
            raise CloudError("This is a OneDrive / SharePoint folder: connect Microsoft 365 first (Account page).")
        share = "u!" + base64.urlsafe_b64encode(url.strip().encode()).decode().rstrip("=")
        headers = {"Authorization": f"Bearer {token}"}
        r = httpx.get(f"{GRAPH}/shares/{share}/driveItem", headers=headers, timeout=30)
        if r.status_code != 200:
            raise CloudError(f"Microsoft 365 couldn't open that folder ({r.status_code}): {r.text[:160]}")
        root = r.json()
        drive = root["parentReference"]["driveId"]
        out, queue = [], [(root["id"], 0)]
        while queue:
            item, level = queue.pop()
            nxt = f"{GRAPH}/drives/{drive}/items/{item}/children?$top=200"
            while nxt:
                r = httpx.get(nxt, headers=headers, timeout=30)
                if r.status_code != 200:
                    raise CloudError(f"Microsoft 365 error {r.status_code}: {r.text[:160]}")
                data = r.json()
                for f in data.get("value", []):
                    f.setdefault("parentReference", {})["driveId"] = drive
                    rec = _m_file(f)
                    if rec["folder"]:
                        if level + 1 < depth:
                            queue.append((f["id"], level + 1))
                    else:
                        out.append(rec)
                nxt = data.get("@odata.nextLink")
        return out
    raise CloudError("Paste a Google Drive, OneDrive or SharePoint folder link.")


# ------------------------------------------------------------------ attach to an idea

def attach(db, project: Project, files: list[dict], user: User | None, category: str) -> int:
    have = {d.external_id for d in project.documents if d.external_id} | {d.url for d in project.documents if d.url}
    added = 0
    for f in files:
        if not f.get("url") or f["id"] in have or f["url"] in have:
            continue
        modified = None
        try:
            modified = datetime.fromisoformat(f["modified"]) if f.get("modified") else None
        except ValueError:
            pass
        project.documents.append(Document(
            title=(f.get("name") or "file")[:300], url=f["url"], external_id=f["id"], source_kind=f["kind"],
            modified_at=modified, category=category, uploaded_by_id=user.id if user else None))
        have.add(f["id"])
        added += 1
    return added


def _connected_user_for(db, project: Project) -> User | None:
    """Use an analyst on the idea who has the right account connected, else anyone on the team who does."""
    kind = folder_kind(project.cloud_folder_url or "")
    ok = (lambda u: google_connected(u)) if kind == "gdrive" else (lambda u: microsoft_connected(u))
    for u in list(project.analysts) + ([project.owner] if project.owner else []):
        if u and ok(u):
            return u
    for u in db.scalars(select(User).where(User.can_login.is_(True))):
        if ok(u):
            return u
    return None


def sync_project(db, project: Project, user: User | None = None) -> str:
    if not project.cloud_folder_url:
        return "No folder linked."
    user = user if user and (google_connected(user) or microsoft_connected(user)) else _connected_user_for(db, project)
    if user is None:
        raise CloudError("Nobody on the team has connected the account this folder lives in.")
    files = list_folder(user, project.cloud_folder_url)
    added = attach(db, project, files, user, "Cloud folder")
    project.cloud_synced_at = now()
    project.cloud_sync_note = f"{len(files)} files in folder, {added} new"
    if added:
        project.notes.append(ProjectNote(author_id=None, body=f"{added} new file(s) found in the linked folder."))
    return project.cloud_sync_note


def sync_all() -> str:
    done, errors = 0, 0
    with session_scope() as db:
        ids = list(db.scalars(select(Project.id).where(Project.cloud_folder_url.is_not(None))))
    for pid in ids:
        try:
            with session_scope() as db:
                sync_project(db, db.get(Project, pid))
                done += 1
        except Exception as e:  # one bad folder shouldn't stop the rest
            errors += 1
            with session_scope() as db:
                p = db.get(Project, pid)
                p.cloud_sync_note = f"Sync failed: {str(e)[:250]}"
                p.cloud_synced_at = now()
    return f"{done} folders synced, {errors} failed"


def _daily_loop():
    time.sleep(60)
    while True:
        try:
            if google_enabled() or outlook.enabled():
                log.info("cloud sync: %s", sync_all())
        except Exception:
            log.exception("cloud sync failed")
        time.sleep(6 * 3600)  # every 6 hours


def start_background_sync():
    threading.Thread(target=_daily_loop, name="cloud-sync", daemon=True).start()
