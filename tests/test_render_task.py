"""Tests for the render_cut task's failure handling and success-path cleanup."""
import hashlib
import json
from pathlib import Path
from unittest.mock import MagicMock, patch

import pytest

from api import models

_FAKE_SRT_PATH = Path("/tmp/fake_captions.srt")

_GUIDE = {
    "platform": "youtube_shorts",
    "target_length_s": 30.0,
    "caption": "Argentina's one weak spot could decide the tournament.",
    "hashtags": ["football"] * 10,
    "beats": [
        {"index": 0, "type": "hook", "duration_s": 3.0,
         "visual_direction": "Argentina squad walking out",
         "on_screen_text": ["One weak spot"], "vo_script": "One position could cost them everything."},
        {"index": 1, "type": "body", "duration_s": 10.0,
         "visual_direction": "Cristian Romero aggressive tackle",
         "on_screen_text": ["Romero presses"], "vo_script": "Romero's press lets them defend higher."},
        {"index": 2, "type": "cta", "duration_s": 5.0,
         "visual_direction": "Argentina squad celebrating",
         "on_screen_text": ["Your call"], "vo_script": "So what do you think? Drop it below."},
    ],
}

_GUIDE_WITH_MUSIC_CUE = {
    **_GUIDE,
    "beats": [
        {**_GUIDE["beats"][0], "music_cue": "tense minimal"},
        _GUIDE["beats"][1],
        _GUIDE["beats"][2],
    ],
}


def _job(job_id=1, cut_id=5, reel_id=10):
    job = MagicMock()
    job.id = job_id
    job.cut_id = cut_id
    job.reel_id = reel_id
    job.status = models.JobStatus.pending
    job.attempts = 0
    job.progress = 0
    job.error = "stale error from a previous attempt"
    return job


def _cut():
    cut = MagicMock()
    cut.id = 5
    cut.reel_id = 10
    cut.guide = _GUIDE
    cut.platform_post_id = None   # not posted (a bare MagicMock attribute would be truthy)
    cut.platform.value = "youtube_shorts"
    cut.status.value = "rendering"
    return cut


def _reel():
    reel = MagicMock()
    reel.id = 10
    reel.voiceover_mode = "silent"
    return reel


def test_missing_cut_fails_job_with_actionable_message():
    """A deleted cut must not crash on cut.reel_id."""
    from worker.tasks.render import render_cut

    job = _job(cut_id=77)
    db = MagicMock()
    db.get.side_effect = lambda model, _id: job if model is models.Job else None

    with patch("worker.tasks.common.SessionLocal", return_value=db):
        with pytest.raises(ValueError, match="Cut 77 no longer exists"):
            render_cut(1)

    assert job.status == models.JobStatus.failed
    assert "Cut 77 no longer exists" in job.error


def test_an_already_posted_cut_cannot_be_re_rendered():
    """Re-rendering would change the video while the cut still points at the old live post."""
    from worker.tasks.render import render_cut

    job = _job()
    cut = _cut()
    cut.platform_post_id = "yt-live"
    db = MagicMock()
    db.get.side_effect = lambda model, _id: job if model is models.Job else (
        cut if model is models.Cut else _reel()
    )

    with (
        patch("worker.tasks.common.SessionLocal", return_value=db),
        patch("worker.tasks.render.composite_cut") as mock_composite,
    ):
        with pytest.raises(ValueError, match="already posted"):
            render_cut(1)

    mock_composite.assert_not_called()
    assert job.status == models.JobStatus.failed


def test_a_render_that_a_publish_overtook_is_discarded():
    """Retry render and Retry publish were both started from a failed cut; the publish posted first.
    Recording this render would let a later finalize mark new content as the posted video."""
    from worker.tasks.render import render_cut

    job = _job()
    cut = _cut()
    reel = _reel()
    db = MagicMock()
    db.get.side_effect = lambda model, _id: job if model is models.Job else (
        cut if model is models.Cut else reel
    )
    db.refresh.side_effect = lambda obj: setattr(obj, "platform_post_id", "yt-posted-meanwhile") if obj is cut else None

    with (
        patch("worker.tasks.common.SessionLocal", return_value=db),
        patch("worker.tasks.render.get_asset_sourcer"),
        patch("worker.tasks.render.get_wiki_sourcer"),
        patch("worker.tasks.render.get_hf_sourcer"),
        patch("worker.tasks.render.get_hf_video_sourcer"),
        patch("worker.tasks.render.get_tts_provider"),
        patch("worker.tasks.render.resolve_or_reuse", return_value=[(MagicMock(), None)]),
        patch("worker.tasks.render.record_stage"),
        patch("worker.tasks.render.composite_cut", return_value=(18.0, ["thumb.jpg"], _FAKE_SRT_PATH)),
    ):
        with pytest.raises(ValueError, match="posted while it rendered"):
            render_cut(1)

    assert job.status == models.JobStatus.failed
    assert not isinstance(cut.video_path, str), "the discarded render must not be recorded on the cut"


def test_successful_render_clears_stale_error():
    """A retried-then-successful render must not leave an error in the UI."""
    from worker.tasks.render import render_cut

    job = _job()
    cut = _cut()
    reel = _reel()
    db = MagicMock()
    db.get.side_effect = lambda model, _id: job if model is models.Job else (
        cut if model is models.Cut else reel
    )

    with (
        patch("worker.tasks.common.SessionLocal", return_value=db),
        patch("worker.tasks.render.get_asset_sourcer"),
        patch("worker.tasks.render.get_wiki_sourcer"),
        patch("worker.tasks.render.get_hf_sourcer"),
        patch("worker.tasks.render.get_hf_video_sourcer"),
        patch("worker.tasks.render.get_tts_provider"),
        patch("worker.tasks.render.resolve_or_reuse", return_value=[(MagicMock(), None)]),
        patch("worker.tasks.render.record_stage"),
        patch("worker.tasks.render.composite_cut", return_value=(18.0, ["thumb.jpg"], _FAKE_SRT_PATH)),
    ):
        render_cut(1)

    assert job.status == models.JobStatus.done
    assert job.error is None


def test_subtitle_path_is_populated_on_a_successful_render():
    """cut.subtitle_path is set from composite_cut()'s third return value, same
    wholesale-replace-on-re-render policy as thumbnail_candidates/video_path/
    black_frame_beat_indices."""
    from worker.tasks.render import render_cut

    job = _job()
    cut = _cut()
    reel = _reel()
    db = MagicMock()
    db.get.side_effect = lambda model, _id: job if model is models.Job else (
        cut if model is models.Cut else reel
    )

    with (
        patch("worker.tasks.common.SessionLocal", return_value=db),
        patch("worker.tasks.render.get_asset_sourcer"),
        patch("worker.tasks.render.get_wiki_sourcer"),
        patch("worker.tasks.render.get_hf_sourcer"),
        patch("worker.tasks.render.get_hf_video_sourcer"),
        patch("worker.tasks.render.get_tts_provider"),
        patch("worker.tasks.render.resolve_or_reuse", return_value=[(MagicMock(), None)]),
        patch("worker.tasks.render.record_stage"),
        patch("worker.tasks.render.composite_cut", return_value=(18.0, ["thumb.jpg"], _FAKE_SRT_PATH)),
    ):
        render_cut(1)

    assert cut.subtitle_path == str(_FAKE_SRT_PATH)


def test_subtitle_path_is_reset_to_none_on_a_render_with_no_cues():
    """A re-render that produces zero SRT cues (e.g. silent voiceover_mode — nothing
    to caption anywhere in the fallback chain) must reset a stale subtitle_path from
    a previous render to None, not leave it pointing at now-orphaned content."""
    from worker.tasks.render import render_cut

    job = _job()
    cut = _cut()
    cut.subtitle_path = "/video_store/10/youtube_shorts.srt"  # stale, from a prior render
    reel = _reel()
    db = MagicMock()
    db.get.side_effect = lambda model, _id: job if model is models.Job else (
        cut if model is models.Cut else reel
    )

    with (
        patch("worker.tasks.common.SessionLocal", return_value=db),
        patch("worker.tasks.render.get_asset_sourcer"),
        patch("worker.tasks.render.get_wiki_sourcer"),
        patch("worker.tasks.render.get_hf_sourcer"),
        patch("worker.tasks.render.get_hf_video_sourcer"),
        patch("worker.tasks.render.get_tts_provider"),
        patch("worker.tasks.render.resolve_or_reuse", return_value=[(MagicMock(), None)]),
        patch("worker.tasks.render.record_stage"),
        patch("worker.tasks.render.composite_cut", return_value=(18.0, ["thumb.jpg"], None)),
    ):
        render_cut(1)

    assert cut.subtitle_path is None


def test_rendered_pins_fingerprint_is_computed_and_assigned_on_success():
    """Call-and-assign wiring only — this file is 100%-MagicMock-based (resolve_or_reuse
    itself is patched in every test here, no real CutAsset row ever exists), so the honest
    claim this test can make is that compute_pins_fingerprint_for_render is called with the
    render's cut.id and its return value lands on cut.rendered_pins_fingerprint. The
    stronger claim — that the fingerprint actually reflects real pins a real render bound —
    is proven by the real-DB end-to-end test in tests/test_publish_gate.py, not here.

    render_cut (through render_output.record()) must call compute_pins_fingerprint_for_render(),
    NOT the raw compute_pins_fingerprint() — the _for_render wrapper is what guarantees a
    successful all-black-frame render still writes a real, comparable value instead of None
    (see that function's docstring in engine/render/render_output.py)."""
    from worker.tasks.render import render_cut

    job = _job()
    cut = _cut()
    reel = _reel()
    db = MagicMock()
    db.get.side_effect = lambda model, _id: job if model is models.Job else (
        cut if model is models.Cut else reel
    )

    with (
        patch("worker.tasks.common.SessionLocal", return_value=db),
        patch("worker.tasks.render.get_asset_sourcer"),
        patch("worker.tasks.render.get_wiki_sourcer"),
        patch("worker.tasks.render.get_hf_sourcer"),
        patch("worker.tasks.render.get_hf_video_sourcer"),
        patch("worker.tasks.render.get_tts_provider"),
        patch("worker.tasks.render.resolve_or_reuse", return_value=[(MagicMock(), None)]),
        patch("worker.tasks.render.record_stage"),
        patch("worker.tasks.render.composite_cut", return_value=(18.0, ["thumb.jpg"], _FAKE_SRT_PATH)),
        patch("engine.render.render_output.compute_pins_fingerprint_for_render", return_value="deadbeef" * 8) as mock_fp,
    ):
        render_cut(1)

    mock_fp.assert_called_once_with(db, cut.id)
    assert cut.rendered_pins_fingerprint == "deadbeef" * 8


def test_rendered_guide_fingerprint_is_computed_and_assigned_on_success():
    """Same call-and-assign wiring test as the pins-fingerprint one above, for the
    sibling guide-content fingerprint (docs/specs/2026-09-stale-video-on-failed-rerender-
    system-design.md). compute_guide_fingerprint() is called with the render's cut.guide
    (the real _GUIDE dict, not a mock) and its return value lands on
    cut.rendered_guide_fingerprint."""
    from worker.tasks.render import render_cut

    job = _job()
    cut = _cut()
    reel = _reel()
    db = MagicMock()
    db.get.side_effect = lambda model, _id: job if model is models.Job else (
        cut if model is models.Cut else reel
    )

    with (
        patch("worker.tasks.common.SessionLocal", return_value=db),
        patch("worker.tasks.render.get_asset_sourcer"),
        patch("worker.tasks.render.get_wiki_sourcer"),
        patch("worker.tasks.render.get_hf_sourcer"),
        patch("worker.tasks.render.get_hf_video_sourcer"),
        patch("worker.tasks.render.get_tts_provider"),
        patch("worker.tasks.render.resolve_or_reuse", return_value=[(MagicMock(), None)]),
        patch("worker.tasks.render.record_stage"),
        patch("worker.tasks.render.composite_cut", return_value=(18.0, ["thumb.jpg"], _FAKE_SRT_PATH)),
        patch("engine.render.render_output.compute_guide_fingerprint", return_value="feedface" * 8) as mock_fp,
    ):
        render_cut(1)

    mock_fp.assert_called_once_with(cut.guide)
    assert cut.rendered_guide_fingerprint == "feedface" * 8


def test_rendered_guide_fingerprint_is_not_touched_when_the_render_fails(monkeypatch):
    """Caught in review as an untested regression risk: the fingerprint write must stay
    at the END of render_cut, AFTER composite_cut() succeeds -- the same point
    rendered_pins_fingerprint is already written. If it were ever moved earlier (e.g. to
    the top of the function, snapshotting the CURRENT guide before the render actually
    runs), a render that then failed would leave cut.rendered_guide_fingerprint pointing
    at a guide whose video was never actually produced -- silently defeating the whole
    staleness gate for a cut whose render simply crashed, not the "guide edited, re-render
    failed" case this feature exists to catch. Forces composite_cut() to raise and
    confirms the fingerprint (pinned to a sentinel before the call) is untouched."""
    from worker.tasks.render import render_cut

    job = _job()
    cut = _cut()
    cut.rendered_guide_fingerprint = "pre-existing-sentinel-untouched-by-a-failed-render"
    reel = _reel()
    db = MagicMock()
    db.get.side_effect = lambda model, _id: job if model is models.Job else (
        cut if model is models.Cut else reel
    )

    with (
        patch("worker.tasks.common.SessionLocal", return_value=db),
        patch("worker.tasks.render.get_asset_sourcer"),
        patch("worker.tasks.render.get_wiki_sourcer"),
        patch("worker.tasks.render.get_hf_sourcer"),
        patch("worker.tasks.render.get_hf_video_sourcer"),
        patch("worker.tasks.render.get_tts_provider"),
        patch("worker.tasks.render.resolve_or_reuse", return_value=[(MagicMock(), None)]),
        patch("worker.tasks.render.record_stage"),
        patch("worker.tasks.render.composite_cut", side_effect=RuntimeError("ffmpeg crashed")),
    ):
        with pytest.raises(RuntimeError, match="ffmpeg crashed"):
            render_cut(1)

    assert job.status == models.JobStatus.failed
    assert cut.rendered_guide_fingerprint == "pre-existing-sentinel-untouched-by-a-failed-render"


def test_matching_music_cue_is_passed_to_composite_cut():
    """The hook beat's music_cue should resolve to a track and reach composite_cut."""
    from worker.tasks.render import render_cut

    job = _job()
    cut = _cut()
    cut.guide = _GUIDE_WITH_MUSIC_CUE
    reel = _reel()
    db = MagicMock()
    db.get.side_effect = lambda model, _id: job if model is models.Job else (
        cut if model is models.Cut else reel
    )

    fake_track = MagicMock(name="fake_music_path")
    fake_sourcer = MagicMock()
    fake_sourcer.find.return_value = fake_track

    with (
        patch("worker.tasks.common.SessionLocal", return_value=db),
        patch("worker.tasks.render.get_asset_sourcer"),
        patch("worker.tasks.render.get_wiki_sourcer"),
        patch("worker.tasks.render.get_hf_sourcer"),
        patch("worker.tasks.render.get_hf_video_sourcer"),
        patch("worker.tasks.render.get_tts_provider"),
        patch("worker.tasks.render.get_music_sourcer", return_value=fake_sourcer),
        patch("worker.tasks.render.resolve_or_reuse", return_value=[(MagicMock(), None)]),
        patch("worker.tasks.render.record_stage"),
        patch("worker.tasks.render.composite_cut", return_value=(18.0, ["thumb.jpg"], _FAKE_SRT_PATH)) as mock_composite,
    ):
        render_cut(1)

    fake_sourcer.find.assert_called_once_with("tense minimal")
    assert mock_composite.call_args.kwargs["music_path"] is fake_track


def test_reel_tts_voice_is_passed_to_get_tts_provider():
    from worker.tasks.render import render_cut

    job = _job()
    cut = _cut()
    reel = _reel()
    reel.tts_voice = "en-US-JennyNeural"
    db = MagicMock()
    db.get.side_effect = lambda model, _id: job if model is models.Job else (
        cut if model is models.Cut else reel
    )

    with (
        patch("worker.tasks.common.SessionLocal", return_value=db),
        patch("worker.tasks.render.get_asset_sourcer"),
        patch("worker.tasks.render.get_wiki_sourcer"),
        patch("worker.tasks.render.get_hf_sourcer"),
        patch("worker.tasks.render.get_hf_video_sourcer"),
        patch("worker.tasks.render.get_tts_provider") as mock_get_tts,
        patch("worker.tasks.render.resolve_or_reuse", return_value=[(MagicMock(), None)]),
        patch("worker.tasks.render.record_stage"),
        patch("worker.tasks.render.composite_cut", return_value=(18.0, ["thumb.jpg"], _FAKE_SRT_PATH)),
    ):
        render_cut(1)

    assert mock_get_tts.call_args.kwargs["voice"] == "en-US-JennyNeural"


def test_reel_text_color_is_passed_to_composite_cut():
    from worker.tasks.render import render_cut

    job = _job()
    cut = _cut()
    reel = _reel()
    reel.text_color = "yellow"
    db = MagicMock()
    db.get.side_effect = lambda model, _id: job if model is models.Job else (
        cut if model is models.Cut else reel
    )

    with (
        patch("worker.tasks.common.SessionLocal", return_value=db),
        patch("worker.tasks.render.get_asset_sourcer"),
        patch("worker.tasks.render.get_wiki_sourcer"),
        patch("worker.tasks.render.get_hf_sourcer"),
        patch("worker.tasks.render.get_hf_video_sourcer"),
        patch("worker.tasks.render.get_tts_provider"),
        patch("worker.tasks.render.resolve_or_reuse", return_value=[(MagicMock(), None)]),
        patch("worker.tasks.render.record_stage"),
        patch("worker.tasks.render.composite_cut", return_value=(18.0, ["thumb.jpg"], _FAKE_SRT_PATH)) as mock_composite,
    ):
        render_cut(1)

    assert mock_composite.call_args.kwargs["text_color"] == "yellow"


def test_reel_without_text_color_uses_the_default():
    from worker.tasks.render import DEFAULT_TEXT_COLOR, render_cut

    job = _job()
    cut = _cut()
    reel = _reel()
    reel.text_color = None
    db = MagicMock()
    db.get.side_effect = lambda model, _id: job if model is models.Job else (
        cut if model is models.Cut else reel
    )

    with (
        patch("worker.tasks.common.SessionLocal", return_value=db),
        patch("worker.tasks.render.get_asset_sourcer"),
        patch("worker.tasks.render.get_wiki_sourcer"),
        patch("worker.tasks.render.get_hf_sourcer"),
        patch("worker.tasks.render.get_hf_video_sourcer"),
        patch("worker.tasks.render.get_tts_provider"),
        patch("worker.tasks.render.resolve_or_reuse", return_value=[(MagicMock(), None)]),
        patch("worker.tasks.render.record_stage"),
        patch("worker.tasks.render.composite_cut", return_value=(18.0, ["thumb.jpg"], _FAKE_SRT_PATH)) as mock_composite,
    ):
        render_cut(1)

    assert mock_composite.call_args.kwargs["text_color"] == DEFAULT_TEXT_COLOR


def test_black_frame_beats_are_flagged_on_the_cut():
    """resolve_beat_assets()'s sentinel for 'nothing found anywhere in the fallback
    chain' is [(None, None)] — a beat whose paths are all None got no real footage and
    rendered as a black frame for its full duration. Beat 1 (of 0/1/2) is the one
    flagged here; 0 and 2 resolve normally."""
    from worker.tasks.render import render_cut

    job = _job()
    cut = _cut()
    reel = _reel()
    db = MagicMock()
    db.get.side_effect = lambda model, _id: job if model is models.Job else (
        cut if model is models.Cut else reel
    )

    def fake_resolve(db, cut, beat_index, **kwargs):
        if beat_index == 1:
            return [(None, None)]
        return [(MagicMock(), MagicMock())]

    with (
        patch("worker.tasks.common.SessionLocal", return_value=db),
        patch("worker.tasks.render.get_asset_sourcer"),
        patch("worker.tasks.render.get_wiki_sourcer"),
        patch("worker.tasks.render.get_hf_sourcer"),
        patch("worker.tasks.render.get_hf_video_sourcer"),
        patch("worker.tasks.render.get_tts_provider"),
        patch("worker.tasks.render.resolve_or_reuse", side_effect=fake_resolve),
        patch("worker.tasks.render.record_stage"),
        patch("worker.tasks.render.composite_cut", return_value=(18.0, ["thumb.jpg"], _FAKE_SRT_PATH)),
    ):
        render_cut(1)

    assert cut.black_frame_beat_indices == [1]


def test_no_black_frame_flag_when_every_beat_has_real_media():
    from worker.tasks.render import render_cut

    job = _job()
    cut = _cut()
    reel = _reel()
    db = MagicMock()
    db.get.side_effect = lambda model, _id: job if model is models.Job else (
        cut if model is models.Cut else reel
    )

    with (
        patch("worker.tasks.common.SessionLocal", return_value=db),
        patch("worker.tasks.render.get_asset_sourcer"),
        patch("worker.tasks.render.get_wiki_sourcer"),
        patch("worker.tasks.render.get_hf_sourcer"),
        patch("worker.tasks.render.get_hf_video_sourcer"),
        patch("worker.tasks.render.get_tts_provider"),
        patch("worker.tasks.render.resolve_or_reuse", return_value=[(MagicMock(), MagicMock())]),
        patch("worker.tasks.render.record_stage"),
        patch("worker.tasks.render.composite_cut", return_value=(18.0, ["thumb.jpg"], _FAKE_SRT_PATH)),
    ):
        render_cut(1)

    assert cut.black_frame_beat_indices is None


def test_no_music_cue_passes_none_without_querying_sourcer():
    from worker.tasks.render import render_cut

    job = _job()
    cut = _cut()  # _GUIDE — no beat has music_cue
    reel = _reel()
    db = MagicMock()
    db.get.side_effect = lambda model, _id: job if model is models.Job else (
        cut if model is models.Cut else reel
    )

    fake_sourcer = MagicMock()

    with (
        patch("worker.tasks.common.SessionLocal", return_value=db),
        patch("worker.tasks.render.get_asset_sourcer"),
        patch("worker.tasks.render.get_wiki_sourcer"),
        patch("worker.tasks.render.get_hf_sourcer"),
        patch("worker.tasks.render.get_hf_video_sourcer"),
        patch("worker.tasks.render.get_tts_provider"),
        patch("worker.tasks.render.get_music_sourcer", return_value=fake_sourcer),
        patch("worker.tasks.render.resolve_or_reuse", return_value=[(MagicMock(), None)]),
        patch("worker.tasks.render.record_stage"),
        patch("worker.tasks.render.composite_cut", return_value=(18.0, ["thumb.jpg"], _FAKE_SRT_PATH)) as mock_composite,
    ):
        render_cut(1)

    fake_sourcer.find.assert_not_called()
    assert mock_composite.call_args.kwargs["music_path"] is None


def test_the_beat_loop_runs_inside_the_render_asset_budget():
    """Per-search budgets add up across beats; render_cut bounds the whole asset-sourcing loop."""
    from engine.render import safe_fetch
    from worker.tasks.render import render_cut

    job, cut, reel = _job(), _cut(), _reel()
    db = MagicMock()
    db.get.side_effect = lambda model, _id: job if model is models.Job else (
        cut if model is models.Cut else reel
    )
    seen = []

    def resolve(*a, **kw):
        seen.append(safe_fetch._asset_deadline_at.get())
        return [(MagicMock(), None)]

    with (
        patch("worker.tasks.common.SessionLocal", return_value=db),
        patch("worker.tasks.render.get_asset_sourcer"),
        patch("worker.tasks.render.get_wiki_sourcer"),
        patch("worker.tasks.render.get_hf_sourcer"),
        patch("worker.tasks.render.get_hf_video_sourcer"),
        patch("worker.tasks.render.get_tts_provider"),
        patch("worker.tasks.render.resolve_or_reuse", side_effect=resolve),
        patch("worker.tasks.render.record_stage"),
        patch("worker.tasks.render.composite_cut", return_value=(18.0, ["thumb.jpg"], _FAKE_SRT_PATH)),
        patch.object(safe_fetch, "_monotonic", return_value=1000.0),
    ):
        render_cut(1)

    assert seen == [1000.0 + safe_fetch.RENDER_ASSET_BUDGET_S] * 3          # one deadline, every beat
    assert safe_fetch._asset_deadline_at.get() is None                      # and gone after the loop


def test_the_budget_is_released_when_a_beat_fails():
    from engine.render import safe_fetch
    from worker.tasks.render import render_cut

    job, cut, reel = _job(), _cut(), _reel()
    db = MagicMock()
    db.get.side_effect = lambda model, _id: job if model is models.Job else (
        cut if model is models.Cut else reel
    )
    with (
        patch("worker.tasks.common.SessionLocal", return_value=db),
        patch("worker.tasks.render.get_asset_sourcer"),
        patch("worker.tasks.render.get_wiki_sourcer"),
        patch("worker.tasks.render.get_hf_sourcer"),
        patch("worker.tasks.render.get_hf_video_sourcer"),
        patch("worker.tasks.render.get_tts_provider"),
        patch("worker.tasks.render.resolve_or_reuse", side_effect=RuntimeError("boom")),
        patch("worker.tasks.render.record_stage"),
    ):
        with pytest.raises(RuntimeError):
            render_cut(1)
    assert safe_fetch._asset_deadline_at.get() is None


def test_only_asset_time_counts_against_the_render_budget_not_tts():
    """TTS can be slow (60 s timeout + retry per beat); it must not starve later beats of footage."""
    from engine.render import safe_fetch
    from worker.tasks.render import render_cut

    job, cut, reel = _job(), _cut(), _reel()
    reel.voiceover_mode = "voiceover"
    db = MagicMock()
    db.get.side_effect = lambda model, _id: job if model is models.Job else (
        cut if model is models.Cut else reel
    )
    t = [1000.0]
    seen = []

    def resolve(*a, **kw):
        seen.append(safe_fetch._asset_deadline_at.get())
        t[0] += 100.0                                    # 100 s of asset work per beat
        return [(MagicMock(), None)]

    tts = MagicMock()
    tts.synthesize.side_effect = lambda *a, **kw: t.__setitem__(0, t[0] + 500.0)  # 500 s of TTS per beat

    with (
        patch("worker.tasks.common.SessionLocal", return_value=db),
        patch("worker.tasks.render.get_asset_sourcer"),
        patch("worker.tasks.render.get_wiki_sourcer"),
        patch("worker.tasks.render.get_hf_sourcer"),
        patch("worker.tasks.render.get_hf_video_sourcer"),
        patch("worker.tasks.render.get_tts_provider", return_value=tts),
        patch("worker.tasks.render.resolve_or_reuse", side_effect=resolve),
        patch("worker.tasks.render.record_stage"),
        patch("worker.tasks.render.composite_cut", return_value=(18.0, ["thumb.jpg"], _FAKE_SRT_PATH)),
        patch.object(safe_fetch, "_monotonic", lambda: t[0]),
    ):
        render_cut(1)

    B = safe_fetch.RENDER_ASSET_BUDGET_S
    # beat k starts at 1000 + 600*k; its deadline is that + (B - 100*k) -- the earlier beats' TTS is not charged
    assert seen == [1000.0 + B, 1600.0 + (B - 100.0), 2200.0 + (B - 200.0)]


@pytest.mark.parametrize("mode, silent_beat, voices", [
    ("voiceover", None, ["A+20%", "B+20%", "C+20%"]),
    ("voiceover", 1, ["A+20%", None, "C+20%"]),
    ("music_only", None, [None, None, None]),
])
def test_the_whole_reel_is_spoken_at_one_speed(tmp_path, mode, silent_beat, voices):
    from engine.render.tts import EdgeTTSProvider
    from worker.tasks.render import render_cut

    job, cut, reel = _job(), _cut(), _reel()
    reel.voiceover_mode = mode
    beats = [{**b, "vo_script": "ABC"[i] if i != silent_beat else " "} for i, b in enumerate(cut.guide["beats"])]
    cut.guide = {**cut.guide, "beats": beats}
    db = MagicMock()
    db.get.side_effect = lambda model, _id: job if model is models.Job else (cut if model is models.Cut else reel)
    tts = EdgeTTSProvider(tmp_path)
    seen = []

    def fit(texts, paths, planned):
        seen.append((texts, [p.name for p in paths], planned))
        return [tmp_path / f"{text}+20%" for text in texts]

    with (
        patch("worker.tasks.common.SessionLocal", return_value=db),
        patch("worker.tasks.render.get_asset_sourcer"),
        patch("worker.tasks.render.get_wiki_sourcer"),
        patch("worker.tasks.render.get_hf_sourcer"),
        patch("worker.tasks.render.get_hf_video_sourcer"),
        patch("worker.tasks.render.get_tts_provider", return_value=tts),
        patch.object(tts, "synthesize", side_effect=lambda text: tmp_path / text),
        patch.object(tts, "fit_to_length", side_effect=fit),
        patch("worker.tasks.render.resolve_or_reuse", return_value=[(MagicMock(), None)]),
        patch("worker.tasks.render.record_stage"),
        patch("worker.tasks.render.composite_cut", return_value=(18.0, ["thumb.jpg"], _FAKE_SRT_PATH)) as composite,
    ):
        render_cut(1)

    assert [p and p.name for p in composite.call_args.kwargs["beat_vo_paths"]] == voices
    spoken = [b for b, voice in zip(beats, voices) if voice]
    texts = [b["vo_script"] for b in spoken]
    assert seen == ([(texts, texts, [b["duration_s"] for b in spoken])] if spoken else [])


def test_the_clips_of_a_render_count_as_used(tmp_path):
    from worker.tasks.render import render_cut

    job, cut, reel = _job(), _cut(), _reel()
    db = MagicMock()
    db.get.side_effect = lambda model, _id: job if model is models.Job else (cut if model is models.Cut else reel)
    with (
        patch("worker.tasks.common.SessionLocal", return_value=db),
        patch("worker.tasks.render.get_asset_sourcer"),
        patch("worker.tasks.render.get_wiki_sourcer"),
        patch("worker.tasks.render.get_hf_sourcer"),
        patch("worker.tasks.render.get_hf_video_sourcer"),
        patch("worker.tasks.render.get_tts_provider"),
        patch("worker.tasks.render.resolve_or_reuse", return_value=[(MagicMock(), tmp_path / "clip"), (None, None)]),
        patch("worker.tasks.render.record_stage"),
        patch("worker.tasks.render.composite_cut", return_value=(18.0, ["thumb.jpg"], _FAKE_SRT_PATH)),
        patch("worker.tasks.render.stored_files.mark_used") as used,
    ):
        render_cut(1)
    assert {c.args[0] for c in used.call_args_list} == {tmp_path / "clip"}


def test_a_voice_without_a_speed_setting_is_used_as_it_is(tmp_path):
    from engine.render.tts import SilentProvider
    from worker.tasks.render import render_cut

    job, cut, reel = _job(), _cut(), _reel()
    reel.voiceover_mode = "voiceover"
    db = MagicMock()
    db.get.side_effect = lambda model, _id: job if model is models.Job else (cut if model is models.Cut else reel)
    with (
        patch("worker.tasks.common.SessionLocal", return_value=db),
        patch("worker.tasks.render.get_asset_sourcer"),
        patch("worker.tasks.render.get_wiki_sourcer"),
        patch("worker.tasks.render.get_hf_sourcer"),
        patch("worker.tasks.render.get_hf_video_sourcer"),
        patch("worker.tasks.render.get_tts_provider", return_value=SilentProvider(tmp_path)),
        patch.object(SilentProvider, "synthesize", return_value=tmp_path / "silence"),
        patch("worker.tasks.render.resolve_or_reuse", return_value=[(MagicMock(), None)]),
        patch("worker.tasks.render.record_stage"),
        patch("worker.tasks.render.composite_cut", return_value=(18.0, ["thumb.jpg"], _FAKE_SRT_PATH)) as composite,
    ):
        render_cut(1)
    assert set(composite.call_args.kwargs["beat_vo_paths"]) == {tmp_path / "silence"}


def test_render_cut_records_every_render_artifact_column():
    """Pins what render_cut writes onto the Cut for one successful render, so the writer can
    be moved without losing a column. The test_*_is_*/test_subtitle_* tests above each pin
    one or two of these columns; nothing else asserted video_path, thumbnail_path,
    thumbnail_candidates or duration_s. Two DISTINCT candidates (so a wrong index or a
    reversed list differs), a non-integral duration that is not the guide's beat sum of
    18.0 (so sum/int/round mutants differ), a non-empty black-frame list and a subtitle."""
    from worker.tasks.render import render_cut

    job = _job()
    cut = _cut()
    reel = _reel()
    db = MagicMock()
    db.get.side_effect = lambda model, _id: job if model is models.Job else (
        cut if model is models.Cut else reel
    )

    cand0 = Path("/frames/10/candidate_a.jpg")
    cand1 = Path("/frames/10/candidate_b.jpg")
    cand2 = Path("/frames/10/candidate_c.jpg")
    cand3 = Path("/frames/10/candidate_d.jpg")
    srt = Path("/frames/10/captions_x.srt")

    def fake_resolve(db, cut, beat_index, **kwargs):
        if beat_index in (0, 2):
            return [(None, None)]
        return [(MagicMock(), MagicMock())]

    with (
        patch("worker.tasks.common.SessionLocal", return_value=db),
        patch("worker.tasks.render.get_asset_sourcer"),
        patch("worker.tasks.render.get_wiki_sourcer"),
        patch("worker.tasks.render.get_hf_sourcer"),
        patch("worker.tasks.render.get_hf_video_sourcer"),
        patch("worker.tasks.render.get_tts_provider"),
        patch("worker.tasks.render.resolve_or_reuse", side_effect=fake_resolve),
        patch("worker.tasks.render.record_stage"),
        patch("worker.tasks.render.composite_cut", return_value=(17.25, [cand0, cand1, cand2, cand3], srt)) as mock_composite,
    ):
        render_cut(1)

    out_path = mock_composite.call_args.kwargs["output_path"]
    thumb_base = mock_composite.call_args.kwargs["thumbnail_path"]
    assert out_path != thumb_base, "the two paths composite_cut was handed must be distinguishable"
    assert str(thumb_base) not in (str(cand0), str(cand1), str(cand2), str(cand3)), "candidates must not coincide with the base path"

    assert cut.video_path == str(out_path)
    assert cut.duration_s == 17.25
    assert cut.thumbnail_path == str(cand0)
    assert cut.thumbnail_candidates == [str(cand0), str(cand1), str(cand2), str(cand3)]
    assert cut.black_frame_beat_indices == [0, 2]
    assert cut.subtitle_path == str(srt)
    # The fingerprint functions run for real here (db is a MagicMock, so the pins read sees no
    # rows); their exact values are pinned by the patch-based tests above and the gate tests.
    assert isinstance(cut.rendered_pins_fingerprint, str) and cut.rendered_pins_fingerprint
    assert cut.rendered_guide_fingerprint == hashlib.sha256(
        json.dumps(_GUIDE, sort_keys=True).encode()
    ).hexdigest()[:64]


def test_each_beat_is_asked_for_enough_clips_for_its_length():
    from worker.tasks.render import render_cut

    job, cut, reel = _job(), _cut(), _reel()
    guide = cut.guide
    cut.guide = {**guide, "beats": [{**b, "duration_s": s} for b, s in zip(guide["beats"], (3.0, 9.0, 30.0))]}
    db = MagicMock()
    db.get.side_effect = lambda model, _id: job if model is models.Job else (cut if model is models.Cut else reel)
    with (
        patch("worker.tasks.common.SessionLocal", return_value=db),
        patch("worker.tasks.render.get_asset_sourcer"),
        patch("worker.tasks.render.get_wiki_sourcer"),
        patch("worker.tasks.render.get_hf_sourcer"),
        patch("worker.tasks.render.get_hf_video_sourcer"),
        patch("worker.tasks.render.get_tts_provider"),
        patch("worker.tasks.render.resolve_or_reuse", return_value=[(MagicMock(), None)]) as resolve,
        patch("worker.tasks.render.record_stage"),
        patch("worker.tasks.render.composite_cut", return_value=(42.0, ["thumb.jpg"], _FAKE_SRT_PATH)),
    ):
        render_cut(1)
    assert [(c.kwargs["shots"], c.kwargs["min_duration_s"]) for c in resolve.call_args_list] == [
        (1, 3.0), (3, 4.0), (6, 4.0)]


def test_every_beat_gets_its_first_clip_before_any_beat_gets_more():
    from engine.render import safe_fetch
    from worker.tasks.render import render_cut

    job, cut, reel = _job(), _cut(), _reel()
    guide = cut.guide
    cut.guide = {**guide, "beats": [{**b, "duration_s": s} for b, s in zip(guide["beats"], (9.0, 30.0, 3.0))]}
    db = MagicMock()
    db.get.side_effect = lambda model, _id: job if model is models.Job else (cut if model is models.Cut else reel)
    asked, now = [], [0.0]

    def resolve(db, cut, beat_index, first_only, **kwargs):
        asked.append((beat_index, first_only, safe_fetch._asset_deadline_at.get() - now[0]))
        now[0] += 100.0
        if beat_index == 1:
            return [(None, None)]                       # nothing found: not looked up (and paid for) again
        return [(MagicMock(), Path(f"{beat_index}-{n}.mp4")) for n in range(1 if first_only else 3)]

    with (
        patch("worker.tasks.common.SessionLocal", return_value=db),
        patch("worker.tasks.render.get_asset_sourcer"),
        patch("worker.tasks.render.get_wiki_sourcer"),
        patch("worker.tasks.render.get_hf_sourcer"),
        patch("worker.tasks.render.get_hf_video_sourcer"),
        patch("worker.tasks.render.get_tts_provider"),
        patch("worker.tasks.render.resolve_or_reuse", side_effect=resolve),
        patch("worker.tasks.render.record_stage"),
        patch("worker.tasks.render.composite_cut", return_value=(42.0, ["thumb.jpg"], _FAKE_SRT_PATH)) as composite,
        patch.object(safe_fetch, "_monotonic", lambda: now[0]),
        patch("worker.tasks.render.heartbeat") as beat,
    ):
        render_cut(1)
    progress = [c.args[2] for c in beat.call_args_list]
    assert progress == [26, 43, 60, 63, 70]
    assert asked == [(0, True, 1200.0), (1, True, 1100.0), (2, True, 1000.0), (0, False, 900.0)]
    assert composite.call_args.kwargs["beat_video_paths"] == [
        [Path("0-0.mp4"), Path("0-1.mp4"), Path("0-2.mp4")], [None], [Path("2-0.mp4")]]
    assert cut.black_frame_beat_indices == [1]


def test_the_clips_a_person_chose_reach_the_right_beat_in_both_passes():
    from engine.render import asset_sourcer
    from worker.tasks.render import render_cut

    job, cut, reel = _job(), _cut(), _reel()
    beats = [{**b, "duration_s": 9.0} for b in cut.guide["beats"]]
    clip = {"id": "77", "duration": 20.0, "link": "https://videos.pexels.com/x.mp4"}
    beats[1]["clips"] = {"for": asset_sourcer._fp(beats[1]["visual_direction"]), "use": [clip], "no": ["5"]}
    cut.guide = {**cut.guide, "beats": beats}
    db = MagicMock()
    db.get.side_effect = lambda model, _id: job if model is models.Job else (cut if model is models.Cut else reel)
    with (
        patch("worker.tasks.common.SessionLocal", return_value=db),
        patch("worker.tasks.render.get_asset_sourcer"),
        patch("worker.tasks.render.get_wiki_sourcer"),
        patch("worker.tasks.render.get_hf_sourcer"),
        patch("worker.tasks.render.get_hf_video_sourcer"),
        patch("worker.tasks.render.get_tts_provider"),
        patch("worker.tasks.render.resolve_or_reuse", return_value=[(MagicMock(), Path("a.mp4"))]) as resolve,
        patch("worker.tasks.render.record_stage"),
        patch("worker.tasks.render.composite_cut", return_value=(42.0, ["thumb.jpg"], _FAKE_SRT_PATH)),
    ):
        render_cut(1)
    got = [(c.kwargs["beat_index"], c.kwargs["chosen"], c.kwargs["avoid"]) for c in resolve.call_args_list]
    index = beats[1]["index"]
    expected = [(b["index"], [clip] if b["index"] == index else [], {"5"} if b["index"] == index else {"77"})
                for b in beats]
    assert got == expected * 2
