"""Which clips a scene gets, seen and changed by a person before the render.

The choice is kept in the guide, in the scene itself: {"for": picture text stamp, "use": [clips], "no": [ids], "all": the search had no more}.
So a changed clip counts as an edit like any other (the old video cannot be published as if it were
the new one), and copying the script to another version copies the clips too. Another picture text makes the
choice void. engine/render/asset_sourcer.py::resolve_or_reuse() puts the chosen clips first.
"""
from pathlib import Path

from api import models
from api.config import settings
from engine.names import person_names
from engine.render import asset_sourcer, render_output, shots

EDITABLE = ("draft", "in_review", "failed")


class ChoiceError(ValueError):
    """Something to tell the person; the message is shown as it is."""


def _text(beat: dict) -> str:
    return beat.get("visual_direction") or ""


def _stored(beat: dict) -> "dict | None":
    clips = beat.get("clips")
    if not isinstance(clips, dict) or clips.get("for") != asset_sourcer._fp(_text(beat)):
        return None
    return clips


def _ids(clips: list[dict]) -> list[str]:
    return [clip["id"] for clip in clips]


def for_render(guide: dict) -> "list[tuple[list[dict], set[str]]]":
    """For each scene: the clips chosen for it, and the ids that must not be added to them."""
    stored = [_stored(beat) or {"use": [], "no": []} for beat in guide.get("beats", [])]
    return [
        (mine["use"], set(mine["no"]) | {
            i for other in stored if other is not mine for i in _ids(other["use"])} - set(_ids(mine["use"])))
        for mine in stored
    ]


def _pins(db, cut) -> "dict[int, list[models.Asset]]":
    """The assets each scene has from a render, by scene number; only those that fit its present text."""
    texts = {beat.get("index"): _text(beat) for beat in cut.guide["beats"]}
    rows = (
        db.query(models.CutAsset, models.Asset)
        .join(models.Asset, models.CutAsset.asset_id == models.Asset.id)
        .filter(models.CutAsset.cut_id == cut.id)
        .order_by(models.CutAsset.beat_index, models.CutAsset.order_in_beat)
        .all()
    )
    found: dict[int, list[models.Asset]] = {}
    for pin, asset in rows:
        if pin.beat_index in texts and asset_sourcer.pin_is_current(pin.resolved_from, texts[pin.beat_index]):
            found.setdefault(pin.beat_index, []).append(asset)
    return found


def _wanted(beat: dict) -> int:
    return shots.clips_wanted(float(beat["duration_s"]))


def _of_asset(asset: models.Asset) -> dict:
    return {"id": asset.source_ref if asset.source == "pexels" else "", "asset_id": asset.id if asset.local_path else None,
            "photo": asset.type == "photo", "blocked": not asset.safe_to_publish}


def scenes(db, cut) -> list[dict]:
    """What the page shows for each scene."""
    pins = _pins(db, cut)
    result = []
    for position, beat in enumerate(cut.guide["beats"]):
        assets = pins.get(beat.get("index"), [])
        stored = _stored(beat)
        scene = {"position": position, "text": _text(beat), "clips": [], "state": "waiting", "people": [],
                 "new": False, "short": False}
        if stored and stored["use"]:
            on_disk = {asset.source_ref: asset.id for asset in assets if asset.source == "pexels" and asset.local_path}
            use = stored["use"][:_wanted(beat)]
            scene["clips"] = [{**clip, "asset_id": on_disk.get(clip["id"]), "photo": False} for clip in use]
            scene["state"] = "clips"
            # the render adds clips of its own when the scene needs more than were chosen
            known = {*_ids(stored["use"]), *stored["no"]}
            added = [asset for asset in assets if asset.source == "pexels" and asset.local_path and asset.source_ref not in known]
            scene["clips"] += [_of_asset(asset) for asset in added][:_wanted(beat) - len(use)]
            scene["short"] = len(scene["clips"]) < _wanted(beat) and not stored.get("all")
            scene["new"] = bool(cut.video_path) and [a.source_ref for a in assets][:len(use)] != _ids(use)
        elif assets:
            scene["clips"] = [_of_asset(asset) for asset in assets]
            scene["short"] = len(assets) < _wanted(beat) and all(asset.source == "pexels" for asset in assets)
            scene["state"] = "clips"
        elif stored is not None:
            scene["state"] = "nothing"
        elif not scene["text"].strip():
            scene["state"] = "no_text"
        elif people := person_names(scene["text"]):
            scene["state"], scene["people"] = "people", people
        result.append(scene)
    return result


def video_is_current(cut) -> bool:
    """Also True for a video from before the stamp existed: nothing is known against it (as when publishing)."""
    return bool(cut.video_path) and cut.rendered_guide_fingerprint in (
        None, render_output.compute_guide_fingerprint(cut.guide))


def _save(cut, position: int, use: list[dict], no: list[str], complete: bool) -> None:
    beats = list(cut.guide["beats"])
    beat = beats[position]
    beats[position] = {**beat, "clips": {"for": asset_sourcer._fp(_text(beat)), "use": use, "no": no, "all": complete}}
    cut.guide = {**cut.guide, "beats": beats}        # a new dict: a change inside the old one is not stored


def _first_free(hits, count, *shut_out) -> list[dict]:
    closed = set().union(*shut_out)
    return [hit for hit in hits if hit["id"] not in closed][:count]


def _elsewhere(db, cut, position: int) -> set[str]:
    """Ids of the clips that the other scenes show or will show."""
    return {clip["id"] for scene in scenes(db, cut) if scene["position"] != position for clip in scene["clips"]}


def _locked(db, cut_id: int, position: int, text: str):
    """The cut, locked and read again after the search, or ChoiceError if it has changed meanwhile."""
    # populate_existing: on PostgreSQL this waits for the lock, and what was loaded before is old by then
    cut = db.get(models.Cut, cut_id, with_for_update=True, populate_existing=True)
    beats = cut.guide.get("beats", []) if cut and cut.guide else []
    if (cut is None or cut.status.value not in EDITABLE or cut.platform_post_id
            or position >= len(beats) or _text(beats[position]) != text):
        raise ChoiceError("This version has just been changed. Reload the page.")
    return cut


def _search(db, beat: dict) -> list[dict]:
    text, length = _text(beat), shots.clip_length_needed(float(beat["duration_s"]))
    db.commit()             # nothing stays open across the search
    sourcer = asset_sourcer.get_asset_sourcer(Path(settings.asset_store_dir))
    if not sourcer.api_key:
        raise ChoiceError("Clips come from Pexels. Set PEXELS_API_KEY in .env and restart.")
    hits = sourcer.choices(text, length)
    if hits is None:
        raise ChoiceError("Pexels did not answer. Wait a minute and try again.")
    return hits


def _kept(shown: list[dict], stored: dict, hits: list[dict], replaced: str = "") -> list[dict]:
    """The clips shown, as they are stored. One that only the last render knew has its file here: no link.
    Without that file (stored_files.py) it can't be had again, so it is left out, and another one comes."""
    known = {clip["id"]: clip for clip in [*hits, *stored["use"]]}
    return [known.get(clip["id"]) or {"id": clip["id"], "duration": 0.0, "link": "", "preview": "", "image": ""}
            for clip in shown if clip["id"] and (clip["id"] in known or clip["asset_id"] or clip["id"] == replaced)]


def find_next(db, cut) -> bool:
    """Look up clips for the first scene that has none yet, or fewer than it needs since it was made longer.
    False when there is no such scene.

    A cut whose video is up to date is left alone: looking at it must not make it count as edited.
    """
    if video_is_current(cut):
        return False
    scene = next((s for s in scenes(db, cut) if s["state"] == "waiting" or s["short"]), None)
    if scene is None:
        return False
    position = scene["position"]
    hits = _search(db, cut.guide["beats"][position])
    cut = _locked(db, cut.id, position, scene["text"])
    beat, now = cut.guide["beats"][position], scenes(db, cut)[position]
    # else another tab was first, or a render has just finished
    if (now["state"] == "waiting" or now["short"]) and not video_is_current(cut):
        stored = _stored(beat) or {"use": [], "no": []}
        use = _kept(now["clips"], stored, hits)
        new = _first_free(hits, _wanted(beat) - len(use), _ids(use), stored["no"], _elsewhere(db, cut, position))
        _save(cut, position, use + new or hits[:1], stored["no"], len(use + new) < _wanted(beat))
    db.commit()
    return True


def start_over(db, cut, position: int) -> None:
    """Footage from the top of the list: instead of a photo, or after all clips were turned down."""
    beat = cut.guide["beats"][position]
    text = _text(beat)
    if not text.strip():
        raise ChoiceError("Write a visual direction for this scene first, and save it.")
    hits = _search(db, beat)
    cut = _locked(db, cut.id, position, text)
    wanted = _wanted(cut.guide["beats"][position])
    use = _first_free(hits, wanted, _elsewhere(db, cut, position)) or hits[:1]
    if use:
        _save(cut, position, use, [], len(use) < wanted)
        cut.approved_at = None                  # as with every other edit
    db.commit()
    if not use:
        raise ChoiceError("Pexels has no clip for this text. Change the visual direction and save it.")


def another(db, cut, position: int, clip_id: str) -> bool:
    """Put the next clip of the search in the place of `clip_id`. False when there is none left."""
    text = _text(cut.guide["beats"][position])
    hits = _search(db, cut.guide["beats"][position])
    cut = _locked(db, cut.id, position, text)
    beat = cut.guide["beats"][position]
    shown = scenes(db, cut)[position]["clips"]
    if clip_id not in [clip["id"] for clip in shown]:
        raise ChoiceError("This scene has other clips now. Press See the clips again.")
    stored = _stored(beat) or {"use": [], "no": []}
    no = [*stored["no"], clip_id]
    new = _first_free(hits, 1, no, _ids(shown), _elsewhere(db, cut, position))
    if not new:
        db.commit()
        return False
    use = [new[0] if clip["id"] == clip_id else clip for clip in _kept(shown, stored, hits, replaced=clip_id)]
    _save(cut, position, use, no, stored.get("all", False))
    cut.approved_at = None
    db.commit()
    return True
