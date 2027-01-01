"""The clips of a cut on its card: see them before the render, and change one (engine/render/clip_choice.py)."""
import time

from fastapi import APIRouter, Depends, Form, HTTPException, Request
from fastapi.responses import HTMLResponse
from sqlalchemy.orm import Session

from api import models
from api.db import get_db
from api.templating import templates
from engine.render import clip_choice

router = APIRouter()

_LOOK_FOR_S = 4.0       # a reel has up to 16 scenes, one search each: the page asks again for the rest


def _editable_cut(db: Session, cut_id: int, position: int = 0) -> models.Cut:
    cut = db.get(models.Cut, cut_id)
    if not cut or not cut.guide or not 0 <= position < len(cut.guide.get("beats", [])):
        raise HTTPException(status_code=404, detail="Scene not found")
    if cut.status.value not in clip_choice.EDITABLE or cut.platform_post_id:
        raise HTTPException(status_code=409, detail="The clips of this version cannot be changed now")
    return cut


@router.post("/cuts/{cut_id}/clips", response_class=HTMLResponse)
def show_clips(cut_id: int, request: Request, db: Session = Depends(get_db)):
    cut = _editable_cut(db, cut_id)
    problem, more = None, True
    until = time.monotonic() + _LOOK_FOR_S
    try:
        while more and time.monotonic() < until:
            more = clip_choice.find_next(db, cut)
    except clip_choice.ChoiceError as exc:
        db.rollback()
        problem, more = str(exc), False
    cut = _editable_cut(db, cut_id)
    return templates.TemplateResponse(request, "fragments/clips.html", {
        "cut": cut, "scenes": clip_choice.scenes(db, cut), "more": more, "problem": problem,
        "old_video": bool(cut.video_path) and not clip_choice.video_is_current(cut)})


@router.post("/cuts/{cut_id}/scenes/{position}/clips", response_class=HTMLResponse)
def change_clip(cut_id: int, position: int, request: Request, clip: str = Form(""),
                db: Session = Depends(get_db)):
    """Another clip in the place of `clip`; without `clip`, footage from the top of the list."""
    cut = _editable_cut(db, cut_id, position)
    none_left = False
    try:
        if clip:
            none_left = not clip_choice.another(db, cut, position, clip)
        else:
            clip_choice.start_over(db, cut, position)
    except clip_choice.ChoiceError as exc:
        db.rollback()
        raise HTTPException(status_code=409, detail=str(exc)) from exc
    cut = _editable_cut(db, cut_id, position)
    return templates.TemplateResponse(request, "fragments/clip_scene.html", {
        "cut": cut, "scene": clip_choice.scenes(db, cut)[position], "none_left": none_left, "changed": not none_left})
