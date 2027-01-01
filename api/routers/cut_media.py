"""Raw file-byte streaming for a Cut's rendered artifacts (video / subtitles / thumbnail).

Split out of api/routers/cuts.py — closes candidate 2 of the improve-codebase-architecture
review. cuts.py owns Cut lifecycle orchestration (render/approve/publish/update, plus the
variant-choosers, which all share the _cut_card() template-rendering helper); this module
owns the genuinely different "serve a file safely from a sandboxed directory" concern — a
GET returning raw bytes via FileResponse, no template, no DB write. See
docs/specs/2026-09-cut-media-router-split-module-design.md.
"""
from pathlib import Path

from fastapi import APIRouter, Depends, HTTPException
from fastapi.responses import FileResponse, Response
from sqlalchemy.orm import Session

from api import models
from api.config import settings
from api.db import get_db
from engine.render.srt import srt_to_vtt

router = APIRouter()


def _resolve_within_video_store(path_str: str) -> Path:
    """Resolve path_str and confirm it falls under VIDEO_STORE_DIR, raising 403 otherwise.
    The one implementation of the path-traversal guard shared by every file-streaming
    endpoint below — previously copy-pasted three times (see CAR candidate 1, the
    improve-codebase-architecture review)."""
    return _resolve_within(settings.video_store_dir, path_str)


def _resolve_within(store_dir: str, path_str: str) -> Path:
    resolved = Path(path_str).resolve()
    if not resolved.is_relative_to(Path(store_dir).resolve()):
        raise HTTPException(status_code=403, detail="Forbidden")
    return resolved


@router.get("/cuts/{cut_id}/video")
def stream_video(cut_id: int, db: Session = Depends(get_db)):
    cut = db.get(models.Cut, cut_id)
    if not cut or not cut.video_path:
        raise HTTPException(status_code=404, detail="Video not found")
    resolved = _resolve_within_video_store(cut.video_path)
    return FileResponse(
        resolved,
        media_type="video/mp4",
        filename=f"reel_{cut.reel_id}_{cut.platform.value}.mp4",
    )


@router.get("/cuts/{cut_id}/subtitles")
def stream_subtitles(cut_id: int, db: Session = Depends(get_db)):
    cut = db.get(models.Cut, cut_id)
    if not cut or not cut.subtitle_path:
        raise HTTPException(status_code=404, detail="Subtitles not found")
    resolved = _resolve_within_video_store(cut.subtitle_path)
    return FileResponse(
        resolved,
        media_type="application/x-subrip",
        filename=f"reel_{cut.reel_id}_{cut.platform.value}.srt",
    )


@router.get("/cuts/{cut_id}/captions.vtt")
def stream_captions_vtt(cut_id: int, db: Session = Depends(get_db)):
    """The same captions as `/subtitles`, as WebVTT, for the `<track>` on the review page.

    A `<track>` renders WebVTT and nothing else: handed the `.srt` the render actually writes, a
    browser shows no captions and says nothing about why. The `.srt` stays the download — it is what
    an editor and both publish targets want — and this is the one consumer that has to convert.
    """
    cut = db.get(models.Cut, cut_id)
    if not cut or not cut.subtitle_path:
        raise HTTPException(status_code=404, detail="Subtitles not found")
    resolved = _resolve_within_video_store(cut.subtitle_path)
    return Response(
        # errors="replace": a stray byte in a .srt must not 500 the review page. Same posture as
        # srt_to_vtt itself — captions that are wrong beat no captions.
        srt_to_vtt(resolved.read_text(encoding="utf-8", errors="replace")),
        media_type="text/vtt; charset=utf-8",
    )


@router.get("/cuts/{cut_id}/thumbnail/{index}")
def stream_thumbnail(cut_id: int, index: int, db: Session = Depends(get_db)):
    cut = db.get(models.Cut, cut_id)
    if not cut or not cut.thumbnail_candidates or not (0 <= index < len(cut.thumbnail_candidates)):
        raise HTTPException(status_code=404, detail="Thumbnail not found")
    resolved = _resolve_within_video_store(cut.thumbnail_candidates[index])
    return FileResponse(resolved, media_type="image/jpeg")


@router.get("/cuts/{cut_id}/clips/{asset_id}")
def stream_clip(cut_id: int, asset_id: int, db: Session = Depends(get_db)):
    """A clip or photo that this cut uses, for the list of clips on its card."""
    asset = (
        db.query(models.Asset)
        .join(models.CutAsset, models.CutAsset.asset_id == models.Asset.id)
        .filter(models.CutAsset.cut_id == cut_id, models.Asset.id == asset_id)
        .first()
    )
    if not asset or not asset.local_path:
        raise HTTPException(status_code=404, detail="Clip not found")
    resolved = _resolve_within(settings.asset_store_dir, asset.local_path)
    if not resolved.is_file():
        raise HTTPException(status_code=404, detail="Clip not found")
    return FileResponse(resolved)
