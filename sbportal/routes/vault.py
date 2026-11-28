"""The owner's private files (vault.py): only the owner sees the page, and only after a fresh code."""
import io
import time
import zipfile
from urllib.parse import quote

from fastapi import APIRouter, Depends, HTTPException, Request
from fastapi.responses import Response
from sqlalchemy import select
from sqlalchemy.orm import Session

from .. import otp, vault
from ..auth import audit, current_user
from ..db import get_db
from ..models import User, VaultFile
from ..web import flash, read_form, redirect, render

router = APIRouter(prefix="/vault")


def owner(user: User = Depends(current_user)) -> User:
    if not vault.is_owner(user):
        raise HTTPException(404)  # to anyone else the page doesn't exist
    return user


def _need_open(request: Request):
    if not vault.is_open(request.session):
        raise HTTPException(403, "Open your private files with a code first")


@router.get("")
def vault_page(request: Request, user: User = Depends(owner), db: Session = Depends(get_db)):
    s = request.session
    is_open = vault.is_open(s)
    files = db.scalars(select(VaultFile).order_by(VaultFile.name)).all() if is_open else []
    return render(request, "vault.html", is_open=is_open, files=files, enabled=vault.enabled(),
                  shown=s.get("vault_shown") if s.get("vault_code") else None,
                  minutes_left=max(0, int((s.get("vault_until", 0) - time.time()) // 60)))


@router.post("/code")
def vault_code(request: Request, user: User = Depends(owner), db: Session = Depends(get_db)):
    try:
        sent = otp.start_vault(db, user, request.client.host if request.client else None)
    except otp.Refusal as e:
        db.rollback()
        flash(request, str(e), "error")
        return redirect("/vault")
    db.commit()
    request.session.update(vault_code=sent["id"], vault_shown=sent["shown"])
    return redirect("/vault")


@router.post("/open")
async def vault_open(request: Request, user: User = Depends(owner), db: Session = Depends(get_db)):
    f = await read_form(request)
    try:
        otp.verify_vault(db, user, request.session.get("vault_code"), f.str("code"))
    except otp.Refusal as e:
        db.commit()  # the wrong try counts
        flash(request, str(e), "error")
        return redirect("/vault")
    audit(db, user, "vault", "vault", None, "private files opened")
    db.commit()
    request.session.pop("vault_code", None)
    request.session["vault_until"] = int(time.time()) + vault.OPEN_SECONDS
    return redirect("/vault")


@router.post("/close")
def vault_close(request: Request, user: User = Depends(owner)):
    request.session.pop("vault_until", None)
    return redirect("/vault")


def _download(name: str, data: bytes) -> Response:
    return Response(data, media_type="application/octet-stream",
                    headers={"Content-Disposition": f"attachment; filename*=UTF-8''{quote(name.split('/')[-1])}",
                             "Cache-Control": "no-store"})


@router.get("/all.zip")
def vault_zip(request: Request, user: User = Depends(owner), db: Session = Depends(get_db)):
    _need_open(request)
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w", zipfile.ZIP_DEFLATED) as z:
        for row in db.scalars(select(VaultFile).order_by(VaultFile.name)):
            z.writestr(row.name, vault.read(row))
    audit(db, user, "vault", "vault", None, "all private files downloaded (zip)")
    db.commit()
    return _download("private-files.zip", buf.getvalue())


@router.get("/{fid}")
def vault_file(fid: int, request: Request, user: User = Depends(owner), db: Session = Depends(get_db)):
    _need_open(request)
    row = db.get(VaultFile, fid)
    if row is None:
        raise HTTPException(404)
    audit(db, user, "vault", "vault", row.id, f"downloaded {row.name}")
    db.commit()
    return _download(row.name, vault.read(row))


@router.post("/upload")
async def vault_upload(request: Request, user: User = Depends(owner), db: Session = Depends(get_db)):
    _need_open(request)
    if not vault.enabled():
        flash(request, "Set SB_VAULT_KEY in the environment first.", "error")
        return redirect("/vault")
    f = await read_form(request)
    saved = []
    for up in f.files("files"):
        row, changed = vault.put(db, up.filename, await up.read(), f.str("note"))
        saved.append(f"{row.name}{'' if changed else ' (unchanged)'}")
    if saved:
        audit(db, user, "vault", "vault", None, f"uploaded {', '.join(saved)[:400]}")
        db.commit()
        flash(request, f"Saved: {', '.join(saved)}.")
    return redirect("/vault")


@router.post("/{fid}/delete")
def vault_delete(fid: int, request: Request, user: User = Depends(owner), db: Session = Depends(get_db)):
    _need_open(request)
    row = db.get(VaultFile, fid)
    if row is not None:
        audit(db, user, "vault", "vault", None, f"deleted {row.name}")
        db.delete(row)
        db.commit()
        flash(request, f"Deleted {row.name}.")
    return redirect("/vault")
