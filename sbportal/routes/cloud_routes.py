from fastapi import APIRouter, Depends, HTTPException, Request
from fastapi.responses import JSONResponse
from sqlalchemy.orm import Session

from .. import cloud
from ..auth import audit, current_user
from ..db import get_db
from ..models import Project, User
from ..web import flash, read_form, redirect

router = APIRouter()


# ---------------------------------------------------------------- Google account

@router.get("/google/connect")
def google_connect(request: Request, user: User = Depends(current_user)):
    if not cloud.google_enabled():
        flash(request, "Google Drive isn't set up yet. An admin needs to add the Google client ID and secret "
                       "to .env (see README).", "warn")
        return redirect("/account")
    url, state = cloud.google_auth_url()
    request.session["g_state"] = state
    return redirect(url)


@router.get("/google/callback")
def google_callback(request: Request, code: str = "", state: str = "", error: str = "",
                    user: User = Depends(current_user), db: Session = Depends(get_db)):
    if error or not code or state != request.session.pop("g_state", None):
        flash(request, f"Google connection cancelled or expired{': ' + error if error else ''}.", "error")
        return redirect("/account")
    try:
        cloud.google_finish(user, code)
        db.commit()
        flash(request, f"Google Drive connected ({user.google_account}).")
    except cloud.CloudError as e:
        flash(request, str(e), "error")
    return redirect("/account")


@router.post("/google/disconnect")
def google_disconnect(request: Request, user: User = Depends(current_user), db: Session = Depends(get_db)):
    user.google_token_json = None
    user.google_account = None
    db.commit()
    flash(request, "Google Drive disconnected.")
    return redirect("/account")


# ---------------------------------------------------------------- idea <-> cloud documents

def _get(db, pid) -> Project:
    p = db.get(Project, pid)
    if not p:
        raise HTTPException(404)
    return p


@router.post("/ideas/{pid}/cloud-folder")
async def set_folder(pid: int, request: Request, user: User = Depends(current_user), db: Session = Depends(get_db)):
    p = _get(db, pid)
    f = await read_form(request)
    url = f.str("folder_url")
    if url and not cloud.folder_kind(url):
        flash(request, "That doesn't look like a Google Drive, OneDrive or SharePoint folder link.", "error")
        return redirect(f"/projects/{pid}#cloud")
    p.cloud_folder_url = url
    if not url:
        p.cloud_sync_note = None
        db.commit()
        flash(request, "Folder unlinked. Files already listed stay on the idea.")
        return redirect(f"/projects/{pid}#cloud")
    try:
        note = cloud.sync_project(db, p, user)
        audit(db, user, "update", "project", p.id, f"{p.title}: linked cloud folder")
        db.commit()
        flash(request, f"Folder linked: {note}. It's re-checked automatically every 6 hours.")
    except cloud.CloudError as e:
        db.commit()  # keep the link; a teammate with access can sync it later
        flash(request, f"Folder saved but couldn't be read yet: {e}", "warn")
    return redirect(f"/projects/{pid}#cloud")


@router.post("/ideas/{pid}/cloud-sync")
def sync_now(pid: int, request: Request, user: User = Depends(current_user), db: Session = Depends(get_db)):
    p = _get(db, pid)
    try:
        note = cloud.sync_project(db, p, user)
        db.commit()
        flash(request, f"Synced: {note}.")
    except cloud.CloudError as e:
        flash(request, str(e), "error")
    return redirect(f"/projects/{pid}#cloud")


@router.get("/ideas/{pid}/cloud-search")
def search(pid: int, q: str = "", user: User = Depends(current_user), db: Session = Depends(get_db)):
    p = _get(db, pid)
    try:
        results = cloud.search(user, q or p.title)
        db.commit()  # token refresh
    except cloud.CloudError as e:
        return JSONResponse({"error": str(e)}, status_code=400)
    have = {d.external_id for d in p.documents if d.external_id}
    for r in results:
        r["attached"] = r["id"] in have
    return JSONResponse({"results": results})


@router.post("/ideas/{pid}/cloud-attach")
async def attach(pid: int, request: Request, user: User = Depends(current_user), db: Session = Depends(get_db)):
    p = _get(db, pid)
    body = await request.json()
    files = [f for f in body.get("files", []) if isinstance(f, dict) and f.get("url") and f.get("id")]
    added = cloud.attach(db, p, files, user, "Linked from search")
    audit(db, user, "update", "project", p.id, f"{p.title}: linked {added} cloud file(s)")
    db.commit()
    return JSONResponse({"ok": True, "added": added})
