"""Parent screens for learning: content packages, children and their paired devices.

Thin HTTP glue over engine/learning/packages.py and children.py. Nothing here serves a child: the child app is a
separate process (docs/specs/2026-12-learning-p0-build-spec.md, section 2).
"""
import base64
from datetime import date

from fastapi import APIRouter, Depends, File, Form, HTTPException, Request, UploadFile
from fastapi.responses import HTMLResponse, RedirectResponse, Response
from fastapi.templating import Jinja2Templates
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from api.db import get_db
from api.models import LearningChild, LearningPackage
from engine.learning import children, clock, packages

router = APIRouter(prefix="/learning")
templates = Jinja2Templates(directory="ui/templates")
templates.env.filters["short_code"] = packages.short_code

_LIST = "/api/learning/packages"


def _list_page(request: Request, db: Session, *, message: str = "", error: str = "", status_code: int = 200):
    rows = db.query(LearningPackage).order_by(
        LearningPackage.skill, LearningPackage.type.desc(), LearningPackage.family, LearningPackage.created_at).all()
    return templates.TemplateResponse(request, "learning_packages.html", {
        "packages": [(p, packages.approvals(db, p.code)) for p in rows],
        "message": message, "error": error, "today": clock.today().isoformat(),
    }, status_code=status_code)


def _package_page(request: Request, db: Session, code: str, *, error: str = "", status_code: int = 200):
    return templates.TemplateResponse(request, "learning_package.html", {
        "package": _get(db, code), "approvals": packages.approvals(db, code),
        "reasons": packages.REVOKE_REASONS, "error": error,
        "has_audio": _every_part_has_audio(_get(db, code).content),
    }, status_code=status_code)


def _get(db: Session, code: str) -> LearningPackage:
    try:
        return packages.get_package(db, code)
    except LookupError:
        raise HTTPException(status_code=404, detail="Package not found")


def _every_part_has_audio(content: dict) -> bool:
    parts = content["scenes"] if content["type"] == "LESSON" else [content]
    return all(any(m["kind"] == "audio" for m in part["media"]) for part in parts)


def _change(request: Request, db: Session, code: str, action):
    _get(db, code)
    try:
        action()
    except (packages.PackageError, IntegrityError) as e:
        db.rollback()
        message = str(e) if isinstance(e, packages.PackageError) else "this changed in another tab: check and retry"
        return _package_page(request, db, code, error=message, status_code=409)
    return RedirectResponse(f"{_LIST}/{code}", status_code=303)


@router.get("/packages", response_class=HTMLResponse)
def list_packages(request: Request, db: Session = Depends(get_db)):
    return _list_page(request, db)


@router.post("/packages", response_class=HTMLResponse)
def import_packages(request: Request, bundle: UploadFile = File(...), db: Session = Depends(get_db)):
    try:
        added, present = packages.import_bundle(db, bundle.file.read(packages.MAX_BUNDLE_BYTES + 1))
    except (packages.PackageError, IntegrityError) as e:
        db.rollback()
        message = str(e) if isinstance(e, packages.PackageError) else "another import ran at the same time: retry"
        return _list_page(request, db, error=f"Nothing was imported. {message}", status_code=422)
    return _list_page(request, db, message=f"Imported {added}. Already present: {present}.")


@router.get("/packages/{code}", response_class=HTMLResponse)
def preview_package(code: str, request: Request, db: Session = Depends(get_db)):
    """Opening this page is the preview APP-3 asks for, so it is recorded."""
    _get(db, code)
    packages.record_preview(db, code)
    return _package_page(request, db, code)


@router.post("/packages/{code}/approvals", response_class=HTMLResponse)
def approve_as_parent(code: str, request: Request, name: str = Form(""), db: Session = Depends(get_db)):
    return _change(request, db, code, lambda: packages.approve_as_parent(db, code, name=name))


@router.post("/packages/{code}/release", response_class=HTMLResponse)
def release_package(code: str, request: Request, db: Session = Depends(get_db)):
    return _change(request, db, code, lambda: packages.release(db, code))


@router.post("/packages/{code}/revoke", response_class=HTMLResponse)
def revoke_package(code: str, request: Request, reason: str = Form(""), db: Session = Depends(get_db)):
    return _change(request, db, code, lambda: packages.revoke(db, code, reason=reason))


@router.post("/educator-approvals", response_class=HTMLResponse)
def record_educator_approval(
    request: Request, codes: list[str] = Form(default=[]), name: str = Form(""), qualification: str = Form(""),
    approved_on: str = Form(""), reply: str = Form(""), db: Session = Depends(get_db),
):
    try:
        try:
            on = date.fromisoformat(approved_on)
        except ValueError:
            raise packages.PackageError("enter the date of the reply")
        packages.approve_as_educator(db, codes, name=name, qualification=qualification, approved_on=on, reply=reply)
    except (packages.PackageError, LookupError, IntegrityError) as e:
        db.rollback()
        message = str(e) if not isinstance(e, IntegrityError) else "this changed in another tab: check and retry"
        return _list_page(request, db, error=f"Nothing was recorded. {message}", status_code=409)
    return _list_page(request, db, message=f"Recorded the teacher's approval of {len(set(codes))}.")


@router.post("/review-packs")
def export_review_pack(request: Request, codes: list[str] = Form(default=[]), db: Session = Depends(get_db)):
    """One self-contained page for the teacher. Print it to PDF to send it by phone."""
    if not codes:
        return _list_page(request, db, error="Select at least one package.", status_code=422)
    chosen = [_get(db, code) for code in dict.fromkeys(codes)]

    def data_uri(sha256: str) -> str:
        data = packages.read_media(sha256)
        return f"data:{packages.media_type(data)};base64,{base64.b64encode(data).decode()}"

    try:
        page = templates.get_template("learning_review_pack.html").render(
            packages=chosen, pack_code=packages.pack_code([p.code for p in chosen]),
            data_uri=data_uri, today=clock.today().isoformat())
    except packages.PackageError as e:
        return _list_page(request, db, error=str(e), status_code=409)
    return Response(page, media_type="text/html", headers={
        "Content-Disposition": f'attachment; filename="review-pack-{clock.today().isoformat()}.html"'})


@router.get("/media/{sha256}")
def preview_media(sha256: str):
    try:
        data = packages.read_media(sha256)
    except packages.PackageError:
        raise HTTPException(status_code=404, detail="Media not found")
    return Response(data, media_type=packages.media_type(data), headers={
        "X-Content-Type-Options": "nosniff", "Content-Security-Policy": "default-src 'none'; style-src 'unsafe-inline'; sandbox"})


# --- children and devices ----------------------------------------------------------------

def _children_page(request: Request, db: Session, *, error: str = "", code_for: int | None = None, code: str = "",
                   status_code: int = 200):
    rows = db.query(LearningChild).order_by(LearningChild.id).all()
    return templates.TemplateResponse(request, "learning_children.html", {
        "children": [(c, children.devices(db, c.id)) for c in rows],
        "error": error, "code_for": code_for, "code": code,
    }, status_code=status_code, headers={"Cache-Control": "no-store"})  # the page can hold a pairing code


def _change_children(request: Request, db: Session, action):
    try:
        action()
    except LookupError:
        raise HTTPException(status_code=404, detail="Not found")
    except (children.ChildError, IntegrityError) as e:
        db.rollback()
        message = str(e) if isinstance(e, children.ChildError) else "This changed in another tab: check and retry."
        return _children_page(request, db, error=message, status_code=409)
    return RedirectResponse("/api/learning/children", status_code=303)


@router.get("/children", response_class=HTMLResponse)
def list_children(request: Request, db: Session = Depends(get_db)):
    return _children_page(request, db)


@router.post("/children", response_class=HTMLResponse)
def add_child(request: Request, alias: str = Form(""), confirmed: bool = Form(False), db: Session = Depends(get_db)):
    return _change_children(request, db, lambda: children.add_child(db, alias, confirmed_age_band=confirmed))


@router.post("/children/{child_id}/status", response_class=HTMLResponse)
def set_child_status(child_id: int, request: Request, status: str = Form(""), db: Session = Depends(get_db)):
    return _change_children(request, db, lambda: children.set_status(db, child_id, status))


@router.post("/children/{child_id}/pairing-code", response_class=HTMLResponse)
def create_pairing_code(child_id: int, request: Request, db: Session = Depends(get_db)):
    """The code is on this response only: it is stored as a hash."""
    codes = []
    refused = _change_children(request, db, lambda: codes.append(children.create_pairing_code(db, child_id)))
    return _children_page(request, db, code_for=child_id, code=codes[0]) if codes else refused


@router.post("/devices/{device_id}/revoke", response_class=HTMLResponse)
def revoke_device(device_id: int, request: Request, db: Session = Depends(get_db)):
    return _change_children(request, db, lambda: children.revoke_device(db, device_id))
