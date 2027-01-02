from pathlib import Path

from api import models
from api.config import settings
from api.state import CUT_TRANSITIONS, transition
from engine.generation.guide_schema import PlatformGuide
from engine.observability import record_stage
from engine.render import clip_choice, render_output, safe_fetch
from engine.render import shots as beat_shots
from engine.render import stored_files
from engine.render.asset_sourcer import get_asset_sourcer, get_hf_sourcer, get_hf_video_sourcer, get_music_sourcer, get_wiki_sourcer, resolve_or_reuse
from engine.render.compositor import DEFAULT_TEXT_COLOR, composite_cut, require_letters
from engine.render.tts import EdgeTTSProvider, SilentProvider, audio_duration, get_tts_provider
from worker.celery_app import celery_app
from worker.tasks.common import heartbeat, job_task, time_limits


def _load_cut_and_reel(db, job):
    cut = db.get(models.Cut, job.cut_id)
    if cut is None:
        raise ValueError(f"Cut {job.cut_id} no longer exists")
    reel = db.get(models.Reel, cut.reel_id)
    if reel is None:
        raise ValueError(f"Reel {cut.reel_id} no longer exists")
    if cut.platform_post_id:
        # A re-render would change the video while the cut still points at the old live post;
        # publishing would then "finalize" against that stale post without uploading the new video.
        raise ValueError(f"Cut {cut.id} is already posted ({cut.platform_post_id}) — it cannot be re-rendered")
    return cut, reel


_MAX_RUNTIME_S = 60 * 60


@celery_app.task(bind=True, max_retries=2, **time_limits(_MAX_RUNTIME_S))
@job_task("render", prepare=_load_cut_and_reel, max_runtime_s=_MAX_RUNTIME_S)
def render_cut(self, db, job, ctx):
    cut, reel = ctx
    guide = PlatformGuide(**cut.guide)
    beats = guide.beats
    n = len(beats)

    asset_store = Path(settings.asset_store_dir)
    video_store = Path(settings.video_store_dir)

    sourcer = get_asset_sourcer(asset_store)
    wiki = get_wiki_sourcer(asset_store)
    hf_video = get_hf_video_sourcer(asset_store)
    hf = get_hf_sourcer(asset_store)
    said = " ".join(b.vo_script for b in beats) if reel.voiceover_mode == "voiceover" else ""
    require_letters(" ".join([said, *(line for b in beats for line in b.on_screen_text)]))
    tts = get_tts_provider(asset_store / "tts", voice=reel.tts_voice, text=said)

    beat_video_paths: list[list[Path | None]] = []
    beat_vo_paths: list[Path | None] = []
    # Beats where every source in the Wikipedia -> Pexels -> HF Video -> HF Image chain
    # (resolve_beat_assets()) came up empty — the compositor renders these as a black
    # frame for their full duration, but the job still reports `done`. Recorded on the
    # Cut so this is operator-visible without digging through Asset.source per beat —
    # see docs/roadmap.md's Phase 7 asset_sourcer visibility item.
    black_frame_beats: list[int] = []

    # Per-search budgets in asset_sourcer add up across beats; this bounds their sum. Only the time spent
    # resolving assets counts (TTS, which can be slow, must not starve later beats of footage), so each
    # beat gets what is left of the total after the earlier beats' asset time.
    asset_time_s = 0.0

    choices = clip_choice.for_render(cut.guide)

    def find_assets(i, first_only):
        nonlocal asset_time_s
        beat = beats[i]
        chosen, avoid = choices[i]
        shots = beat_shots.clips_wanted(beat.duration_s)
        started = safe_fetch.now()
        with safe_fetch.asset_budget(safe_fetch.RENDER_ASSET_BUDGET_S - asset_time_s):
            pairs = resolve_or_reuse(
                db,
                cut=cut,
                beat_index=beat.index,
                visual_direction=beat.visual_direction,
                min_duration_s=beat_shots.clip_length_needed(beat.duration_s),
                sourcer=sourcer,
                wiki=wiki,
                hf_video=hf_video,
                hf=hf,
                shots=shots,
                first_only=first_only,
                chosen=chosen,
                avoid=avoid,
            )
        asset_time_s += safe_fetch.now() - started
        for _, path in pairs:
            if path is not None:
                stored_files.mark_used(path)
        return pairs

    for i, beat in enumerate(beats):
        # resolve_or_reuse: reuses pinned assets when visual_direction hasn't
        # changed; re-resolves (and re-pins) only when the direction changed.
        # A longer beat gets several clips, and each only has to be as long as one shot.
        # One clip here; the others follow below, once every beat has something to show.
        pairs = find_assets(i, first_only=True)
        paths = [p for _, p in pairs]
        beat_video_paths.append(paths)
        if not any(p is not None for p in paths):
            black_frame_beats.append(beat.index)

        spoken = reel.voiceover_mode == "voiceover" and beat.vo_script.strip()
        beat_vo_paths.append(tts.synthesize(beat.vo_script) if spoken else None)

        heartbeat(db, job, 10 + int(50 * (i + 1) / n))

    spoken = [i for i, path in enumerate(beat_vo_paths) if path is not None]
    if spoken and isinstance(tts, EdgeTTSProvider):       # the only voice whose speed can be set
        fitted = tts.fit_to_length([beats[i].vo_script for i in spoken], [beat_vo_paths[i] for i in spoken],
                                   [beats[i].duration_s for i in spoken])
        for i, path in zip(spoken, fitted, strict=True):
            beat_vo_paths[i] = path

    for i, beat in enumerate(beats):
        # A beat that found nothing is not looked up again: that would pay for generated assets twice.
        if beat_shots.clips_wanted(beat.duration_s) > 1 and any(p is not None for p in beat_video_paths[i]):
            beat_video_paths[i] = [p for _, p in find_assets(i, first_only=False)]
            heartbeat(db, job, 60 + int(10 * (i + 1) / n))

    heartbeat(db, job, 70)

    # Override duration_s with actual TTS audio length so beat clips match speech.
    # SilentProvider returns the same 1 s placeholder for every beat, so measuring
    # it would collapse the whole reel to ~1 s per beat — keep the planned durations.
    has_speech = not isinstance(tts, SilentProvider)
    beat_dicts = []
    for beat, vo_path in zip(beats, beat_vo_paths):
        d = beat.model_dump()
        if has_speech and vo_path and vo_path.exists():
            actual = audio_duration(vo_path)
            if actual is not None:
                d["duration_s"] = round(actual + 0.1, 2)
        beat_dicts.append(d)

    # A scene that is gone (a shorter script was copied over this one) is not in this video: its picture must
    # not stop it from being posted.
    db.query(models.CutAsset).filter(
        models.CutAsset.cut_id == cut.id,
        models.CutAsset.beat_index.not_in([beat.index for beat in beats]),
    ).delete(synchronize_session=False)

    # Update CutAsset timecodes with TTS-accurate start/end values
    beat_start = 0.0
    for bd in beat_dicts:
        duration = float(bd["duration_s"])
        db.query(models.CutAsset).filter(
            models.CutAsset.cut_id == cut.id,
            models.CutAsset.beat_index == bd["index"],
        ).update({"start_s": beat_start, "end_s": beat_start + duration})
        beat_start += duration
    db.commit()

    out_path = video_store / str(reel.id) / f"{cut.platform.value}.mp4"
    thumb_path = video_store / str(reel.id) / f"{cut.platform.value}_thumb.jpg"

    # One music track for the whole cut, matched against whichever beat's
    # music_cue is set first (typically the hook) — track-switching mid-cut
    # would be jarring for a <90s video. None if no local library track matches.
    music_cue = next((bd.get("music_cue") for bd in beat_dicts if bd.get("music_cue")), None)
    music_path = get_music_sourcer().find(music_cue) if music_cue else None

    with record_stage(db, reel.id, "composite", cut_id=cut.id) as ev:
        duration, thumbnail_candidates, subtitle_path = composite_cut(
            beats=beat_dicts,
            beat_video_paths=beat_video_paths,
            beat_vo_paths=beat_vo_paths,
            output_path=out_path,
            thumbnail_path=thumb_path,
            music_path=music_path,
            text_color=reel.text_color or DEFAULT_TEXT_COLOR,
        )
        ev.detail["duration_s"] = duration
        ev.detail["music_cue"] = music_cue
        ev.detail["music_track"] = music_path.name if music_path else None

    # A publish may have posted this cut while we rendered (both were started from a failed cut).
    # Re-read it: recording this render would make a later "finalize" mark new content as posted.
    db.refresh(cut)
    if cut.platform_post_id:
        raise ValueError(f"Cut {cut.id} was posted while it rendered ({cut.platform_post_id}) — discarding this render")

    # thumbnail_candidates[0] is always the pre-existing single-frame choice; record() stores it
    # as thumbnail_path, so a re-render resets any operator pick from the previous render.
    # record() must run here, after composite_cut() and after the refresh above: every beat's
    # resolve_or_reuse() commit has landed, and the fingerprints it takes describe THIS render.
    output = render_output.RenderOutput(
        video_path=out_path,
        thumbnail_candidates=thumbnail_candidates,
        duration_s=duration,
        black_frame_beat_indices=black_frame_beats,
        subtitle_path=subtitle_path,
    )
    render_output.record(db, cut, output)
    transition(cut, "in_review", CUT_TRANSITIONS)
