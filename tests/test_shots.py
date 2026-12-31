"""Several short shots for one beat (engine/render/shots.py), and how the clips for them are found."""
import subprocess
from contextlib import ExitStack
from pathlib import Path
from unittest.mock import MagicMock, patch

import pytest
from PIL import Image

from api import models
from engine.render import asset_sourcer as AS
from engine.render import compositor, safe_fetch, shots
from engine.render.asset_sourcer import PexelsVideoSource, SourcedAsset, resolve_beat_assets, resolve_or_reuse
from tests.test_sourcer_download_guards import _Resp, _Stream
from tests.test_sourcer_selection import _video


# ── how many, and which part of which clip ───────────────────────────────────────────────────

@pytest.mark.parametrize("seconds,count", [
    (0.5, 1), (4.0, 1), (4.01, 2), (8.0, 2), (8.1, 3), (12.0, 3), (24.0, 6), (30.0, 8),
])
def test_a_shot_lasts_two_to_four_seconds(seconds, count):
    assert shots.shot_count(seconds) == count
    assert shots.clips_wanted(seconds) == min(count, 6)
    if seconds > 4:
        assert 2.0 <= seconds / count <= 4.0


def test_clips_take_turns_and_go_on_where_they_stopped():
    plan = shots.plan([20.0, 20.0], 15.0)
    assert [(s.clip, s.start_s, s.length_s, s.zoom) for s in plan] == [
        (0, 0.0, 3.75, 1.0), (1, 0.0, 3.75, 1.0), (0, 3.75, 3.75, 1.0), (1, 3.75, 3.75, 1.0)]


def test_a_single_clip_moves_closer_and_back():
    plan = shots.plan([60.0], 12.0)
    assert [(s.start_s, s.zoom) for s in plan] == [(0.0, 1.0), (4.0, 1.25), (8.0, 1.0)]


def test_a_clip_that_is_used_up_starts_again():
    assert [s.start_s for s in shots.plan([9.0], 16.0)] == [0.0, 4.0, 0.0, 4.0]
    assert [s.start_s for s in shots.plan([3.0], 8.0)] == [0.0, 0.0]          # shorter than one shot


# ── the file ─────────────────────────────────────────────────────────────────────────────────

def _clip(path: Path, color: str, seconds: float, size: str = "320x240") -> Path:
    subprocess.run(["ffmpeg", "-y", "-v", "error", "-f", "lavfi", "-i", f"color=c={color}:s={size}:r=25:d={seconds}",
                    "-pix_fmt", "yuv420p", str(path)], check=True)
    return path


def _color(path: Path, at: float, tmp: Path) -> str:
    frame = tmp / "frame.png"
    subprocess.run(["ffmpeg", "-y", "-v", "error", "-ss", str(at), "-i", str(path), "-frames:v", "1", str(frame)],
                   check=True)
    rgb = Image.open(frame).convert("RGB").getpixel((40, 40))
    return "red green blue".split()[rgb.index(max(rgb))]


def test_the_picture_changes_and_the_length_and_size_are_right(tmp_path):
    clips = [_clip(tmp_path / "a.mp4", "red", 6), _clip(tmp_path / "b.mp4", "blue", 6, "240x426")]
    out = tmp_path / "out.mp4"
    shots.build(clips, 10.0, out, width=270, height=480, fps=30)
    assert [_color(out, t, tmp_path) for t in (0.2, 3.1, 3.6, 6.4, 6.9, 9.8)] == [
        "red", "red", "blue", "blue", "red", "red"]
    assert 10.3 <= shots.video_length(out) <= 10.7                   # a little more than asked for
    probe = subprocess.run(["ffprobe", "-v", "error", "-show_entries", "stream=width,height,codec_type",
                            "-of", "csv=p=0", str(out)], capture_output=True, text=True, check=True)
    assert probe.stdout.split() == ["video,270,480"]                 # no sound


def test_a_clip_shorter_than_its_shot_fills_it(tmp_path):
    out = tmp_path / "out.mp4"
    shots.build([_clip(tmp_path / "a.mp4", "green", 1)], 7.0, out, width=270, height=480, fps=30)
    assert shots.video_length(out) >= 7.0


def test_a_broken_clip_is_left_out_and_only_broken_ones_are_an_error(tmp_path):
    broken = tmp_path / "broken.mp4"
    broken.write_bytes(b"\0\0\0\x18ftypmp42 nothing more")
    out = tmp_path / "out.mp4"
    shots.build([broken, _clip(tmp_path / "a.mp4", "blue", 5)], 8.0, out, width=270, height=480, fps=30)
    assert [_color(out, t, tmp_path) for t in (0.5, 7.5)] == ["blue", "blue"]
    with pytest.raises(ValueError, match="broken.mp4"):
        shots.build([broken], 8.0, out, width=270, height=480, fps=30)


# ── in the compositor ────────────────────────────────────────────────────────────────────────

@pytest.fixture
def small(monkeypatch):
    monkeypatch.setattr(compositor, "TARGET_W", 270)
    monkeypatch.setattr(compositor, "TARGET_H", 480)


def test_two_clips_take_turns_with_one_open_reader(tmp_path, small):
    clips = [_clip(tmp_path / "a.mp4", "red", 6), _clip(tmp_path / "b.mp4", "blue", 6), tmp_path / "gone.mp4"]
    real, opened = compositor.VideoFileClip, []

    def counted(*args, **kwargs):
        opened.append(Path(args[0]))
        return real(*args, **kwargs)

    with patch.object(compositor, "VideoFileClip", side_effect=counted), ExitStack() as stack:
        clip = compositor._build_beat_clip(clips, 8.0, stack)
        assert clip.duration == 8.0 and tuple(clip.size) == (270, 480)
        first, second = clip.get_frame(1.0), clip.get_frame(7.9)
        assert first[100, 60].argmax() == first[100, 200].argmax() == 0       # red on both sides: no collage
        assert second[100, 60].argmax() == 2
        assert len(opened) == 1 and opened[0].exists()
    assert not opened[0].parent.exists()                                      # the folder is gone


def test_two_photos_stay_side_by_side(small, tmp_path):
    for name in ("a.png", "b.png"):
        Image.new("RGB", (270, 480), "red").save(tmp_path / name)
    with patch.object(compositor, "_build_collage_clip") as collage, ExitStack() as stack:
        compositor._build_beat_clip([tmp_path / "a.png", tmp_path / "b.png"], 8.0, stack)
    collage.assert_called_once()


# ── finding the clips ────────────────────────────────────────────────────────────────────────

def _url(vid_id):
    return f"https://videos.pexels.com/video-files/{vid_id}.mp4"


def _hit(vid_id, duration=10):
    return _video(vid_id, [{"width": 1080, "height": 1920, "link": _url(vid_id)}], duration)


def _search(tmp_path, videos, count, used=(), failing=(), clock=None):
    """search_many() with the network replaced. (ids found, ids downloaded or tried)"""
    source = PexelsVideoSource(api_key="k", store_dir=tmp_path)
    reply = MagicMock(headers={}, content=b"{}")
    reply.json.return_value = {"videos": videos}
    stream = _Stream({_url(v["id"]): RuntimeError("down") if v["id"] in failing else _Resp() for v in videos})
    with (
        patch.object(safe_fetch, "api_get", return_value=reply) as api,
        patch.object(safe_fetch, "_http_stream", stream),
        patch.object(safe_fetch, "_monotonic", clock or (lambda: 0.0)),
    ):
        found = source.search_many("q", 4.0, count, set(used))
    assert api.call_count == 1                                       # one search, however many clips
    return [a.source_ref for a in found], [int(Path(u).stem) for u in stream.urls]


def test_one_search_gives_several_different_clips_in_order(tmp_path):
    videos = [_hit(1), _hit(2, duration=3), _hit(1), _hit(3), _hit(4), _hit(5)]
    assert _search(tmp_path, videos, 3) == (["1", "3", "4"], [1, 3, 4])      # 2 is too short, 5 not needed


def test_a_clip_that_cannot_be_downloaded_makes_room_for_the_next(tmp_path):
    assert _search(tmp_path, [_hit(1), _hit(2), _hit(3)], 2, failing={1}) == (["2", "3"], [1, 2, 3])


def test_clips_of_other_beats_are_used_only_when_there_is_nothing_else(tmp_path):
    assert _search(tmp_path, [_hit(1), _hit(2), _hit(3)], 3, used={"1"})[0] == ["2", "3"]
    assert _search(tmp_path, [_hit(1), _hit(2)], 3, used={"1", "2"})[0] == ["1"]
    assert _search(tmp_path, [], 3)[0] == []


def test_more_clips_cannot_use_up_the_time_of_later_beats(tmp_path):
    class Clock:                      # every download takes 50 s
        t = 0.0

        def __call__(self):
            return self.t
    clock = Clock()

    class Slow(_Resp):
        def raise_for_status(self):
            clock.t += 50.0

    source = PexelsVideoSource(api_key="k", store_dir=tmp_path)
    reply = MagicMock(headers={}, content=b"{}")
    reply.json.return_value = {"videos": [_hit(n) for n in range(1, 7)]}
    (tmp_path / "pexels_6.mp4").write_bytes(b"on disk already")
    stream = _Stream({_url(n): Slow() for n in range(1, 7)})
    with (
        patch.object(safe_fetch, "api_get", return_value=reply),
        patch.object(safe_fetch, "_http_stream", stream),
        patch.object(safe_fetch, "_monotonic", clock),
    ):
        found = source.search_many("q", 4.0, 6)
    # 1 ends at 50 s; the others have until 140 s: 2 fits, 3 is cut off, 4 and 5 are not begun, 6 costs nothing
    assert [a.source_ref for a in found] == ["1", "2", "6"]
    assert len(stream.urls) == 3


# ── the pins ─────────────────────────────────────────────────────────────────────────────────

class _Footage:
    """Finds the first `count` clips that are not used yet, `at_most` for each search."""
    def __init__(self):
        self.asked = []
        self.at_most, self.cut_short = 40, False

    def search_many(self, query, min_duration_s, count, used, *, extra=False):
        self.asked.append((query, min_duration_s, count, set(used)))
        self.extra = extra
        free = [str(n) for n in range(1, 40) if str(n) not in used][:min(count, self.at_most)]
        return [SourcedAsset(source="pexels", source_ref=r, local_path=Path(f"/x/{r}.mp4"), license_str="l",
                             duration_s=10.0, safe_to_publish=True) for r in free]


@pytest.fixture
def cut(db_session):
    reel = models.Reel(context="c", status=models.ReelStatus.draft)
    db_session.add(reel)
    db_session.flush()
    cut = models.Cut(reel_id=reel.id, platform="youtube_shorts", guide={}, status=models.CutStatus.draft)
    db_session.add(cut)
    db_session.commit()
    return cut


def _resolve(db, cut, beat, footage, count, text="a city"):
    return [a.source_ref for a, _ in resolve_or_reuse(db, cut, beat, text, 4.0, footage, shots=count)]


def test_every_shot_is_pinned_and_no_clip_is_in_two_beats(db_session, cut):
    footage = _Footage()
    assert _resolve(db_session, cut, 0, footage, 3) == ["1", "2", "3"]
    assert _resolve(db_session, cut, 1, footage, 1) == ["4"]               # also for a beat with one shot
    assert _resolve(db_session, cut, 0, footage, 3) == ["1", "2", "3"]     # pinned: not looked up again
    assert [asked[2:] for asked in footage.asked] == [(3, set()), (1, {"1", "2", "3"})]
    assert _resolve(db_session, cut, 0, footage, 2, text="a river") == ["1", "2"]    # its own old clips are free


def test_a_cut_from_before_gets_its_shots_on_the_next_render(db_session, cut):
    footage = _Footage()
    asset = models.Asset(type="footage", source="pexels", source_ref="77", local_path="/x/77.mp4", license="l",
                         safe_to_publish=True)
    db_session.add(asset)
    db_session.flush()
    db_session.add(models.CutAsset(cut_id=cut.id, asset_id=asset.id, beat_index=0, order_in_beat=0,
                                   resolved_from=AS._fp("a city")))
    db_session.commit()
    assert _resolve(db_session, cut, 0, footage, 1) == ["77"]              # a short beat keeps its clip
    assert _resolve(db_session, cut, 0, footage, 3) == ["77", "1", "2"]   # and a longer one keeps it and gets more
    assert _resolve(db_session, cut, 0, footage, 3) == ["77", "1", "2"]
    assert [asked[2:] for asked in footage.asked] == [(2, {"77"})]         # looked up once


def test_first_one_clip_for_every_beat_then_the_others(db_session, cut):
    footage = _Footage()

    def first(beat):
        return [a.source_ref for a, _ in resolve_or_reuse(
            db_session, cut, beat, "a city", 4.0, footage, shots=3, first_only=True)]

    assert [first(0), first(1)] == [["1"], ["2"]]
    assert first(0) == ["1"] and not footage.extra                         # not looked up again
    assert _resolve(db_session, cut, 0, footage, 3) == ["1", "3", "4"]
    assert _resolve(db_session, cut, 1, footage, 3) == ["2", "5", "6"] and footage.extra
    assert len(footage.asked) == 4
    assert first(0) == ["1", "3", "4"]                                     # the next render: all there
    rows = db_session.query(models.CutAsset).filter_by(beat_index=0).order_by(models.CutAsset.order_in_beat).all()
    assert [r.order_in_beat for r in rows] == [0, 1, 2] and len({r.resolved_from for r in rows}) == 1
    assert len(footage.asked) == 4


@pytest.mark.parametrize("in_two_steps", [False, True])
def test_a_beat_that_got_too_few_is_tried_again_only_if_something_went_wrong(db_session, cut, in_two_steps):
    footage = _Footage()
    if in_two_steps:
        resolve_or_reuse(db_session, cut, 0, "a city", 4.0, footage, shots=4, first_only=True)
    footage.at_most, footage.cut_short = 1, True
    before = _resolve(db_session, cut, 0, footage, 4)
    footage.at_most, footage.cut_short = 0, True                           # Pexels is down: what there is stays
    assert _resolve(db_session, cut, 0, footage, 4) == before
    footage.at_most, footage.cut_short = 1, False                          # there is only one more to be found
    after = _resolve(db_session, cut, 0, footage, 4)
    assert after == before + [str(len(before) + 1)]
    asked = len(footage.asked)
    assert _resolve(db_session, cut, 0, footage, 4) == after and len(footage.asked) == asked


@pytest.mark.parametrize("first_only", [True, False])
@pytest.mark.parametrize("shots_now", [1, 2, 4])
def test_another_length_never_costs_a_beat_its_clips(db_session, cut, shots_now, first_only):
    footage, paid = _Footage(), MagicMock()
    assert _resolve(db_session, cut, 0, footage, 3) == ["1", "2", "3"]
    footage.at_most, footage.cut_short = 0, True                           # Pexels is down
    pairs = resolve_or_reuse(db_session, cut, 0, "a city", 4.0, footage, hf_video=paid, hf=paid,
                             shots=shots_now, first_only=first_only)
    assert [a.source_ref for a, _ in pairs] == ["1", "2", "3"]
    assert _resolve(db_session, cut, 0, footage, None) == ["1", "2", "3"]  # a caller that does not say how many
    paid.generate.assert_not_called()
    footage.at_most, footage.cut_short = 40, False
    assert _resolve(db_session, cut, 0, footage, 4) == ["1", "2", "3", "4"]
    assert _resolve(db_session, cut, 0, footage, 2, text="a river") == ["1", "2"]     # another text does


def test_a_beat_with_enough_clips_is_not_looked_up(db_session, cut):
    footage = _Footage()
    footage.at_most, footage.cut_short = 3, True
    assert len(_resolve(db_session, cut, 0, footage, 5)) == 3              # two are missing ...
    assert len(_resolve(db_session, cut, 0, footage, 2)) == 3              # ... but the beat is shorter now
    assert len(footage.asked) == 1


def test_without_footage_the_chain_goes_on():
    nothing = MagicMock()
    nothing.search_many.return_value = []
    assert resolve_beat_assets(None, "a city", 4.0, nothing, shots=3) == [(None, None)]


def _two_colors(path: Path, seconds: float) -> Path:
    """Red for the first half, blue for the second."""
    subprocess.run(["ffmpeg", "-y", "-v", "error", "-f", "lavfi", "-i", f"color=c=red:s=320x240:r=25:d={seconds / 2}",
                    "-f", "lavfi", "-i", f"color=c=blue:s=320x240:r=25:d={seconds / 2}",
                    "-filter_complex", "[0][1]concat=n=2:v=1", "-pix_fmt", "yuv420p", str(path)], check=True)
    return path


def test_the_second_shot_of_a_clip_shows_its_later_part(tmp_path):
    out = tmp_path / "out.mp4"
    shots.build([_two_colors(tmp_path / "a.mp4", 8)], 8.0, out, width=270, height=480, fps=30)
    assert [_color(out, t, tmp_path) for t in (0.5, 3.5, 4.5, 7.5)] == ["red", "red", "blue", "blue"]


def test_a_short_clip_keeps_moving(tmp_path):
    out = tmp_path / "out.mp4"
    shots.build([_two_colors(tmp_path / "a.mp4", 2)], 4.0, out, width=270, height=480, fps=30)
    assert [_color(out, t, tmp_path) for t in (0.5, 1.5, 2.5, 3.5)] == ["red", "blue", "red", "blue"]


def test_other_cuts_do_not_count_and_no_transaction_is_open_while_searching(db_session, cut):
    db_session.expire_on_commit = False              # as in every worker task (job_task)
    other = models.Cut(reel_id=cut.reel_id, platform="tiktok", guide={}, status=models.CutStatus.draft)
    db_session.add(other)
    db_session.commit()
    footage = _Footage()
    _resolve(db_session, other, 0, footage, 2)
    real = footage.search_many

    def search_many(*args):
        assert not db_session.in_transaction()
        return real(*args)

    footage.search_many = search_many
    assert _resolve(db_session, cut, 1, footage, 2) == ["1", "2"]


def _source(tmp_path, videos, seconds=0.0, failing=()):
    """A real source over a fake network where a download takes `seconds`. (source, stream, patches)"""
    now = [0.0]

    class Slow(_Resp):
        def raise_for_status(self):
            now[0] += seconds

    reply = MagicMock(headers={}, content=b"{}")
    reply.json.return_value = {"videos": videos}
    stream = _Stream({_url(v["id"]): RuntimeError("down") if v["id"] in failing else Slow() for v in videos})
    network = ExitStack()
    api = network.enter_context(patch.object(safe_fetch, "api_get", return_value=reply))
    network.enter_context(patch.object(safe_fetch, "_http_stream", stream))
    network.enter_context(patch.object(safe_fetch, "_monotonic", lambda: now[0]))
    return PexelsVideoSource(api_key="k", store_dir=tmp_path), stream, api, network


def test_the_other_clips_have_little_time_from_the_start(tmp_path):
    source, stream, api, network = _source(tmp_path, [_hit(n) for n in range(1, 7)], seconds=50.0)
    with network:
        assert [a.source_ref for a in source.search_many("q", 4.0, 1)] == ["1"]
        found = source.search_many("q", 4.0, 5, {"1"}, extra=True)          # 90 s: one fits, one is cut off
        assert [a.source_ref for a in found] == ["2"] and source.cut_short
        assert len(stream.urls) == 3 and source.more_shots_left_s == 100.0
        assert api.call_count == 1                                         # Pexels is asked once for both


def test_a_search_says_whether_another_try_could_find_more(tmp_path):
    source, _, api, network = _source(tmp_path, [_hit(1), _hit(2), _hit(3)], failing={2})
    with network:
        assert len(source.search_many("q", 4.0, 2)) == 2 and not source.cut_short   # 3 took the place of 2
        assert len(source.search_many("q", 4.0, 3)) == 2 and source.cut_short       # one could not be downloaded
        assert source.search_many("q", 4.0, 3, {"1", "2", "3"}, extra=True) == [] and not source.cut_short
        source.more_shots_left_s = 0.0                                              # no time: 2 is not begun
        assert source.search_many("q", 4.0, 2, {"1"}, extra=True)[0].source_ref == "3" and source.cut_short
        source._replies["few"] = [_hit(1), _hit(3)]
        assert len(source.search_many("few", 4.0, 4)) == 2 and not source.cut_short # there are only two
        api.side_effect = RuntimeError("down")
        assert source.search_many("other", 4.0, 3) == [] and source.cut_short
        api.side_effect = None
        api.return_value.json.return_value = {"videos": None}
        assert source.search_many("other", 4.0, 3) == [] and source.cut_short
        asked = api.call_count
        assert source.search_many("other", 4.0, 3, extra=True) == [] and api.call_count == asked   # no time left
        source.api_key, source.cut_short = "", False
        assert source.search_many("q", 4.0, 3) == [] and source.cut_short


def test_a_slow_search_uses_up_the_time_for_extra_clips(tmp_path):
    now = [0.0]

    def hangs(*args, **kwargs):
        now[0] += 60.0
        raise RuntimeError("timeout")

    source = PexelsVideoSource(api_key="k", store_dir=tmp_path)
    with patch.object(safe_fetch, "_monotonic", lambda: now[0]), patch.object(safe_fetch, "api_get", side_effect=hangs):
        for beat in range(16):
            assert source.search_many(f"q{beat}", 4.0, 3, extra=True) == [] and source.cut_short
        assert now[0] == 240.0                                             # four times, not sixteen
        with safe_fetch.asset_budget(0.0):
            source.more_shots_left_s = 200.0
            source.search_many("late", 4.0, 3, extra=True)
        assert now[0] == 240.0
        source.more_shots_left_s = 0.0
        source.search_many("first", 4.0, 1)                                # the first clip is still looked for
        assert now[0] == 300.0
        source.more_shots_left_s = 200.0
        source.search_many("first", 4.0, 1)                                # and costs the others nothing
        assert source.more_shots_left_s == 200.0


# ── found by review ──────────────────────────────────────────────────────────────────────────

@pytest.mark.parametrize("seconds", [20.0, 60.0, 74.0])
def test_every_beat_gets_a_clip_on_a_slow_connection(tmp_path, seconds):
    now = [0.0]

    class Slow(_Resp):
        def raise_for_status(self):
            now[0] += seconds

    source = PexelsVideoSource(api_key="k", store_dir=tmp_path)
    spent, counts = 0.0, [0] * 16
    with patch.object(safe_fetch, "_monotonic", lambda: now[0]):
        for beat, extra in [(b, False) for b in range(16)] + [(b, True) for b in range(16)]:   # as render_cut does
            videos = [_hit(100 * (beat + 1) + n) for n in range(6)]
            reply = MagicMock(headers={}, content=b"{}")
            reply.json.return_value = {"videos": videos}
            began = now[0]
            with (
                patch.object(safe_fetch, "api_get", return_value=reply),
                patch.object(safe_fetch, "_http_stream", _Stream({_url(v["id"]): Slow() for v in videos})),
                safe_fetch.asset_budget(safe_fetch.RENDER_ASSET_BUDGET_S - spent),
            ):
                have = {str(100 * (beat + 1))} if extra else set()
                counts[beat] += len(source.search_many(f"q{beat}", 4.0, 5 if extra else 1, have, extra=extra))
            spent += now[0] - began
    assert min(counts) == 1 and (counts[0] > 1 or seconds == 74.0)


def test_extra_clips_keep_to_the_budget_of_the_render(tmp_path):
    now = [0.0]

    class Slow(_Resp):
        def raise_for_status(self):
            now[0] += 20.0

    source = PexelsVideoSource(api_key="k", store_dir=tmp_path)
    reply = MagicMock(headers={}, content=b"{}")
    reply.json.return_value = {"videos": [_hit(n) for n in range(1, 7)]}
    with (
        patch.object(safe_fetch, "_monotonic", lambda: now[0]),
        patch.object(safe_fetch, "api_get", return_value=reply),
        patch.object(safe_fetch, "_http_stream", _Stream({_url(n): Slow() for n in range(1, 7)})),
        safe_fetch.asset_budget(50.0),
    ):
        assert len(source.search_many("q", 4.0, 6)) == 2                    # at 20 s, 40 s; the third is cut off


_TV, _OLD, _FULL = ("bt709", "tv"), ("smpte170m", "tv"), ("bt709", "pc")


@pytest.mark.parametrize("first,second", [(_TV, _OLD), (_OLD, _TV), (_TV, _FULL), (_FULL, _TV)])
def test_colours_do_not_depend_on_the_clip_before(tmp_path, first, second):
    clips = []
    for i, (matrix, levels) in enumerate((first, second)):
        clips.append(tmp_path / f"{i}.mp4")
        subprocess.run(["ffmpeg", "-y", "-v", "error", "-f", "lavfi", "-i", "color=c=0x30a040:s=320x240:r=25:d=5",
                        "-vf", f"scale=out_color_matrix={matrix}:out_range={levels},format=yuv420p,"
                               f"setparams=colorspace={matrix}:range={levels}", "-colorspace", matrix,
                        "-color_range", levels, str(clips[-1])], check=True)
    out = tmp_path / "out.mp4"
    shots.build(clips, 8.0, out, width=270, height=480, fps=30)
    greens = []
    for at in (1, 7):
        _color(out, at, tmp_path)
        greens.append(Image.open(tmp_path / "frame.png").convert("RGB").getpixel((40, 40))[1])
    assert all(abs(green - 0xA0) <= 6 for green in greens), greens


def test_a_file_with_sound_only_is_left_out(tmp_path):
    sound = tmp_path / "sound.mp4"
    subprocess.run(["ffmpeg", "-y", "-v", "error", "-f", "lavfi", "-i", "sine=d=5", str(sound)], check=True)
    assert shots.video_length(sound) is None
    shots.build([sound, _clip(tmp_path / "a.mp4", "blue", 5)], 8.0, tmp_path / "out.mp4", width=270, height=480, fps=30)


def test_the_closer_view_is_really_closer(tmp_path):
    clip = tmp_path / "bar.mp4"                          # a blue bar in the middle, on red
    subprocess.run(["ffmpeg", "-y", "-v", "error", "-f", "lavfi", "-i", "color=c=red:s=270x480:r=25:d=9",
                    "-vf", "drawbox=x=85:y=0:w=100:h=480:c=blue:t=fill", "-pix_fmt", "yuv420p", str(clip)], check=True)
    out = tmp_path / "out.mp4"
    shots.build([clip], 8.0, out, width=270, height=480, fps=30)
    widths = []
    for at in (1, 6):
        _color(out, at, tmp_path)
        row = Image.open(tmp_path / "frame.png").convert("RGB").crop((0, 200, 270, 201))
        widths.append(sum(b > r for r, _, b in (row.getpixel((x, 0)) for x in range(270))))
    assert abs(widths[0] - 100) <= 4 and abs(widths[1] - 125) <= 4


def test_clips_that_are_all_gone_give_black_and_not_an_error(tmp_path, small):
    with ExitStack() as stack:
        clip = compositor._build_beat_clip([tmp_path / "x.mp4", tmp_path / "y.mp4", tmp_path / "z.mp4"], 6.0, stack)
        assert clip.duration == pytest.approx(6.0) and clip.get_frame(1.0).max() == 0


def test_the_time_limit_of_the_task_is_not_swallowed(tmp_path):
    from celery.exceptions import SoftTimeLimitExceeded
    with patch.object(shots.subprocess, "run", side_effect=SoftTimeLimitExceeded()):
        with pytest.raises(SoftTimeLimitExceeded):
            shots.video_length(tmp_path / "a.mp4")


@pytest.mark.parametrize("before", [1, 2])
def test_a_photo_stays_when_the_beat_gets_longer(db_session, cut, before):
    wiki = MagicMock()
    wiki.search.return_value = SourcedAsset(source="wikipedia", source_ref="9", local_path=Path("/x/9.jpg"),
                                            license_str="l", duration_s=0.0, safe_to_publish=True)
    text = "Ada Lovelace at a desk"
    resolve_or_reuse(db_session, cut, 0, text, 4.0, _Footage(), wiki, shots=before)
    wiki.search.return_value = None
    [(asset, _)] = resolve_or_reuse(db_session, cut, 0, text, 4.0, _Footage(), wiki, shots=3)
    assert asset.source == "wikipedia"


def test_only_pexels_clips_count_as_shown(db_session, cut):
    asset = models.Asset(type="footage", source="huggingface_video", source_ref="1", local_path="/x/1.mp4", license="l")
    db_session.add(asset)
    db_session.flush()
    db_session.add(models.CutAsset(cut_id=cut.id, asset_id=asset.id, beat_index=5, order_in_beat=0, resolved_from="x"))
    db_session.commit()
    assert _resolve(db_session, cut, 0, _Footage(), 2) == ["1", "2"]
