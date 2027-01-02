"""Removes downloaded clips and photos, and voice files, that no render used for a long time. All of them
can be had again: the next render downloads the clip and makes the voice. Never touched: finished videos,
pictures an AI service was paid for (hf, hfvid), and everything of the kids' app."""
import logging
import os
import re
import time
from pathlib import Path

from api import models
from api.config import settings

_log = logging.getLogger(__name__)

_DOWNLOADED = re.compile(r"(pexels|wiki)_(.+)\.(mp4|jpg|jpeg|png|webp|gif|tiff?|svg)", re.IGNORECASE)
_VOICE = re.compile(r"[0-9a-f]{20}\.((mp3|wav|words\.json)(\.tmp)?|[0-9a-f]{8}\.tmp\.wav)")
# The tmp alternation is there because a SIGKILL mid-write leaves one behind, and anything
# this pattern does not match is never reclaimed by any sweep. Safe to age out: the removal
# only touches files untouched for KEEP_UNUSED_FILES_DAYS (90), never a write in progress.
_SOURCES = {"pexels": "pexels", "wiki": "wikipedia"}


def mark_used(path: Path) -> None:
    """The time of a file's last change is the time of its last use here."""
    try:
        os.utime(path)
    except OSError:
        pass


def _old_files(folder: Path, name: re.Pattern, before: float):
    for path in folder.iterdir() if folder.is_dir() else ():
        match = name.fullmatch(path.name)
        try:
            if match and not path.is_symlink() and path.is_file() and path.stat().st_mtime < before:
                yield path, match
        except OSError:
            continue


def _only_here(db) -> set[str]:
    """Clips that a person kept and that can't be downloaded again: stored without their link."""
    return {
        str(clip.get("id"))
        for (guide,) in db.query(models.Cut.guide).filter(models.Cut.guide.isnot(None))
        for beat in (guide or {}).get("beats") or []
        for clip in (beat.get("clips") or {}).get("use") or []
        if not clip.get("link")
    }


def remove_unused(db) -> tuple[int, int]:
    """(files removed, their bytes). Runs on the rendering queue, so never beside a render. Lessons are made on
    another queue and share the voice files."""
    if settings.keep_unused_files_days <= 0:
        return 0, 0
    before = time.time() - settings.keep_unused_files_days * 24 * 60 * 60
    root = Path(settings.asset_store_dir)
    files = size = 0
    doomed = [(path, None) for path, _ in _old_files(root / "tts", _VOICE, before)]
    for folder in ("footage", "wiki"):
        doomed += _old_files(root / folder, _DOWNLOADED, before)
    only_here = _only_here(db)
    db.commit()
    for path, match in doomed:
        if match and match[1].lower() == "pexels" and match[2] in only_here:
            continue
        try:
            found = path.stat()
            if found.st_mtime >= before:
                continue            # a lesson, which is made on another queue, took this voice file just now
            if match:
                # First the row, so that a render never counts on a file that is gone.
                for asset in db.query(models.Asset).filter_by(source=_SOURCES[match[1].lower()], source_ref=match[2]):
                    if asset.local_path and Path(asset.local_path).name == path.name:
                        asset.local_path = None
                db.commit()
            path.unlink()
        except OSError:
            _log.warning("could not remove the unused file %s", path, exc_info=True)
            continue
        files, size = files + 1, size + found.st_size
    if files:
        _log.info("removed %d unused clips, photos and voice files (%d MB)", files, size // 1_000_000)
    return files, size
