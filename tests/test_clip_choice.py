"""Seeing and changing the clips of a scene before the render (engine/render/clip_choice.py)."""
import copy
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

import pytest

from api import models
from api.config import settings
from engine.render import asset_sourcer as AS
from engine.render import clip_choice, render_output
from engine.render.asset_sourcer import PexelsVideoSource, resolve_or_reuse
from tests.test_cuts_publish_router import _HX, client  # noqa: F401
from tests.test_sourcer_download_guards import _Resp, _Stream


def _hit(number, seconds=20):
    base = "https://videos.pexels.com/video-files"
    return {"id": number, "duration": seconds, "image": f"https://images.pexels.com/videos/{number}/a.jpg",
            "video_files": [{"link": f"{base}/{number}/big.mp4", "width": 1080, "height": 1920},
                            {"link": f"{base}/{number}/small.mp4", "width": 360, "height": 640}]}


class _Pexels:
    """What httpx.get answers: 15 clips for every text, numbered from the text's own start."""

    def __init__(self, starts):
        self.starts, self.asked, self.down, self.count = starts, [], False, 15

    def __call__(self, url, params=None, **kwargs):
        self.asked.append(params["query"])
        if self.down:
            raise ConnectionError("no answer")
        start = self.starts[params["query"]]
        videos = [_hit(start + i) for i in range(self.count)]

        class Reply:
            headers, content = {}, b""

            def raise_for_status(self):
                pass

            def json(self):
                return {"videos": videos}
        return Reply()


def _beat(index, text, seconds=3.0):
    return {"index": index, "type": "body", "vo_script": "words", "visual_direction": text,
            "on_screen_text": ["words"], "duration_s": seconds}


@pytest.fixture()
def pexels(monkeypatch, tmp_path):
    monkeypatch.setattr(settings, "pexels_api_key", "key")
    monkeypatch.setattr(settings, "asset_store_dir", str(tmp_path / "assets"))
    fake = _Pexels({"green leaves": 100, "a river": 200, "city lights": 300})
    with patch("httpx.get", fake):
        yield fake


def _cut(client, beats, status="draft", **values):  # noqa: F811
    db = client._session_factory()
    reel = models.Reel(context="x", status=models.ReelStatus.guide_ready)
    db.add(reel)
    db.flush()
    cut = models.Cut(reel_id=reel.id, platform=models.CutPlatform.youtube_shorts, status=models.CutStatus(status),
                     guide={"platform": "youtube_shorts", "target_length_s": 30, "beats": beats}, **values)
    db.add(cut)
    db.commit()
    return db, cut


def _pin(db, cut, beat_index, refs, text, source="pexels", kind="footage", folder=None):
    for order, ref in enumerate(refs):
        path = Path(folder or settings.asset_store_dir) / f"{ref}.mp4"
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(b"clip " + ref.encode())
        asset = models.Asset(type=kind, source=source, source_ref=ref, local_path=str(path), safe_to_publish=True)
        db.add(asset)
        db.flush()
        db.add(models.CutAsset(cut_id=cut.id, asset_id=asset.id, beat_index=beat_index, order_in_beat=order,
                               resolved_from=AS._fp(text)))
    db.commit()


def _used(db, cut, position):
    db.expire_all()
    return [c["id"] for c in cut.guide["beats"][position]["clips"]["use"]]


def _show(client, cut):  # noqa: F811
    return client.post(f"/api/cuts/{cut.id}/clips", headers=_HX)


def _change(client, cut, position, clip=""):  # noqa: F811
    return client.post(f"/api/cuts/{cut.id}/scenes/{position}/clips", data={"clip": clip}, headers=_HX)


# ── seeing them ──────────────────────────────────────────────────────────────────────────────

def test_the_card_offers_the_clips_only_while_it_can_be_edited(client):  # noqa: F811
    db, cut = _cut(client, [_beat(0, "green leaves")])
    assert f'hx-post="/api/cuts/{cut.id}/clips"' in client.get(f"/api/cuts/{cut.id}/card").text
    cut.status = models.CutStatus.approved
    db.commit()
    assert f'hx-post="/api/cuts/{cut.id}/clips"' not in client.get(f"/api/cuts/{cut.id}/card").text


def test_every_scene_gets_as_many_clips_as_the_render_shows(client, pexels):  # noqa: F811
    db, cut = _cut(client, [_beat(0, "green leaves"), _beat(1, "a river", 10.0)])
    page = _show(client, cut)
    assert page.status_code == 200
    assert _used(db, cut, 0) == ["100"]
    assert _used(db, cut, 1) == ["200", "201", "202"]
    assert "https://videos.pexels.com/video-files/201/small.mp4" in page.text
    assert "https://images.pexels.com/videos/201/a.jpg" in page.text
    assert "Looking for clips" not in page.text
    _show(client, cut)
    assert pexels.asked == ["green leaves", "a river"]              # kept, not looked up again


def test_two_scenes_do_not_show_the_same_clip(client, pexels):  # noqa: F811
    db, cut = _cut(client, [_beat(0, "green leaves"), _beat(1, "green leaves")])
    _show(client, cut)
    assert (_used(db, cut, 0), _used(db, cut, 1)) == (["100"], ["101"])


def test_the_page_asks_again_for_the_scenes_that_are_left(client, pexels, monkeypatch):  # noqa: F811
    db, cut = _cut(client, [_beat(0, "green leaves"), _beat(1, "a river")])
    times = iter([0.0, 0.0, 99.0])
    # only this router's clock: the test client's own loop reads the real one
    monkeypatch.setattr("api.routers.clips.time", SimpleNamespace(monotonic=lambda: next(times)))
    page = _show(client, cut)
    assert pexels.asked == ["green leaves"]
    assert 'hx-trigger="load"' in page.text


def test_no_answer_and_no_key_are_told_and_nothing_is_kept(client, pexels, monkeypatch):  # noqa: F811
    db, cut = _cut(client, [_beat(0, "green leaves")])
    pexels.down = True
    page = _show(client, cut)
    assert "Pexels did not answer" in page.text and 'hx-trigger="load"' not in page.text
    monkeypatch.setattr(settings, "pexels_api_key", "")
    assert "PEXELS_API_KEY" in _show(client, cut).text
    db.expire_all()
    assert "clips" not in cut.guide["beats"][0]


def test_a_search_that_finds_nothing_says_so(client, pexels):  # noqa: F811
    db, cut = _cut(client, [_beat(0, "green leaves"), _beat(1, "")])
    pexels.count = 0
    page = _show(client, cut)
    assert "No clip was found" in page.text and "no visual direction" in page.text
    assert pexels.asked == ["green leaves"]


def test_looking_at_a_finished_video_does_not_make_it_count_as_edited(client, pexels):  # noqa: F811
    beats = [_beat(0, "green leaves"), _beat(1, "a river")]
    db, cut = _cut(client, beats, "in_review", video_path="/v.mp4")
    cut.rendered_guide_fingerprint = render_output.compute_guide_fingerprint(cut.guide)
    db.commit()
    _pin(db, cut, 0, ["555"], "green leaves")
    before = copy.deepcopy(cut.guide)
    page = _show(client, cut).text
    db.expire_all()
    assert cut.guide == before and pexels.asked == []
    asset = db.query(models.Asset).one()
    assert f'src="/api/cuts/{cut.id}/clips/{asset.id}"' in page
    assert "Look for clips" in page                                 # scene 2 was black in the video


def test_a_named_person_keeps_the_photo_until_clips_are_asked_for(client, pexels):  # noqa: F811
    text = "Compound Interest explained"
    pexels.starts[text] = 400
    db, cut = _cut(client, [_beat(0, text)])
    page = _show(client, cut).text
    assert "looks for a photo of Compound Interest" in page and pexels.asked == []
    assert _change(client, cut, 0).status_code == 200
    assert _used(db, cut, 0) == ["400"]


# ── changing one ─────────────────────────────────────────────────────────────────────────────

def test_another_one_replaces_only_that_clip_and_never_comes_back(client, pexels):  # noqa: F811
    db, cut = _cut(client, [_beat(0, "a river", 10.0)])
    _show(client, cut)
    page = _change(client, cut, 0, "201")
    assert page.status_code == 200 and "/203/small.mp4" in page.text
    assert _used(db, cut, 0) == ["200", "203", "202"]
    _change(client, cut, 0, "203")
    assert _used(db, cut, 0) == ["200", "204", "202"]


def test_another_one_is_not_a_clip_of_another_scene(client, pexels):  # noqa: F811
    db, cut = _cut(client, [_beat(0, "green leaves"), _beat(1, "green leaves")])
    _show(client, cut)
    _change(client, cut, 0, "100")
    assert _used(db, cut, 0) == ["102"]


def test_when_all_are_turned_down_it_says_so_and_can_start_again(client, pexels):  # noqa: F811
    pexels.count = 2
    db, cut = _cut(client, [_beat(0, "a river")])
    _show(client, cut)
    _change(client, cut, 0, "200")
    page = _change(client, cut, 0, "201")
    assert "no more clips" in page.text and "Start again" in page.text
    assert _used(db, cut, 0) == ["201"]                             # the last one stays
    _change(client, cut, 0)
    assert _used(db, cut, 0) == ["200"]


def test_a_changed_clip_cancels_the_approval_and_makes_the_video_old(client, pexels):  # noqa: F811
    from datetime import datetime, timezone
    db, cut = _cut(client, [_beat(0, "a river", 10.0)], "failed", video_path="/v.mp4",
                   approved_at=datetime(2026, 1, 1, tzinfo=timezone.utc))
    _pin(db, cut, 0, ["200", "201", "202"], "a river")
    cut.rendered_guide_fingerprint = render_output.compute_guide_fingerprint(cut.guide)
    db.commit()
    page = _change(client, cut, 0, "201")
    db.expire_all()
    assert cut.approved_at is None
    assert not clip_choice.video_is_current(cut)
    assert _used(db, cut, 0) == ["200", "203", "202"]
    assert "Not in the video yet" in page.text
    with pytest.raises(ValueError):
        render_output.assert_guide_not_stale(db, cut)


def test_a_clip_of_the_render_that_the_search_does_not_know_any_more_is_kept(client, pexels):  # noqa: F811
    db, cut = _cut(client, [_beat(0, "a river", 8.0)], "in_review", video_path="/v.mp4")
    _pin(db, cut, 0, ["999", "200"], "a river")
    _change(client, cut, 0, "200")
    assert _used(db, cut, 0) == ["999", "201"]


def test_another_text_makes_the_choice_void_and_the_old_text_brings_it_back(client, pexels):  # noqa: F811
    db, cut = _cut(client, [_beat(0, "a river")])
    _show(client, cut)
    _change(client, cut, 0, "200")
    for text, state in (("city lights", []), ("a river", ["201"])):
        client.patch(f"/api/cuts/{cut.id}", data={"beat_0_visual_direction": text}, headers=_HX)
        db.expire_all()
        assert [c["id"] for c in clip_choice.for_render(cut.guide)[0][0]] == state


@pytest.mark.parametrize("status", ["rendering", "approved", "publishing", "published"])
def test_no_change_while_the_cut_cannot_be_edited(client, pexels, status):  # noqa: F811
    db, cut = _cut(client, [_beat(0, "a river")], status)
    assert _show(client, cut).status_code == 409
    assert _change(client, cut, 0).status_code == 409
    assert pexels.asked == []


def test_wrong_scenes_and_clips_are_refused(client, pexels):  # noqa: F811
    db, cut = _cut(client, [_beat(0, "a river")])
    _show(client, cut)
    assert _change(client, cut, 1).status_code == 404
    assert _change(client, cut, -1).status_code == 404
    assert _change(client, cut, 0, "204").status_code == 409        # not shown in this scene
    assert _used(db, cut, 0) == ["200"]


def test_a_render_that_starts_during_the_search_wins(client, pexels, monkeypatch):  # noqa: F811
    db, cut = _cut(client, [_beat(0, "a river")])
    real = PexelsVideoSource.choices

    def slow(self, *args):
        with client._session_factory() as other:
            other.get(models.Cut, cut.id).status = models.CutStatus.rendering
            other.commit()
        return real(self, *args)
    monkeypatch.setattr(PexelsVideoSource, "choices", slow)
    assert _change(client, cut, 0).status_code == 409
    db.expire_all()
    assert "clips" not in cut.guide["beats"][0]


# ── the search ───────────────────────────────────────────────────────────────────────────────

def test_odd_answers_are_left_out(pexels, tmp_path):
    good, short, far, twice = _hit(1), _hit(2, 2), _hit(3), _hit(1)
    for file in far["video_files"]:
        file["link"] = "https://example.com/x.mp4"
    good["image"] = "javascript:alert(1)"
    good["video_files"].append({"link": "https://example.com/tiny.mp4", "width": 1, "height": 1})
    source = PexelsVideoSource("key", tmp_path)
    with patch.object(source, "_ask", return_value=[good, None, short, far, twice, {"id": 5}]):
        found = source.choices("x", 4.0)
    assert [(c["id"], c["image"]) for c in found] == [("1", "")]
    assert found[0]["preview"].endswith("/1/small.mp4") and found[0]["link"].endswith("/1/big.mp4")


# ── the files ────────────────────────────────────────────────────────────────────────────────

def test_the_file_is_served_only_for_its_own_cut_and_only_from_the_store(client, pexels, tmp_path):  # noqa: F811
    db, cut = _cut(client, [_beat(0, "a river"), _beat(1, "green leaves")])
    _, other = _cut(client, [_beat(0, "a river")])
    _pin(db, cut, 0, ["200"], "a river")
    _pin(db, cut, 1, ["777"], "green leaves", folder=tmp_path / "outside")
    inside, outside = db.query(models.Asset).order_by(models.Asset.id).all()
    assert client.get(f"/api/cuts/{cut.id}/clips/{inside.id}").content == b"clip 200"
    assert client.get(f"/api/cuts/{other.id}/clips/{inside.id}", headers=_HX).status_code == 404
    assert client.get(f"/api/cuts/{cut.id}/clips/{outside.id}", headers=_HX).status_code == 403
    Path(inside.local_path).unlink()
    assert client.get(f"/api/cuts/{cut.id}/clips/{inside.id}", headers=_HX).status_code == 404


# ── the render ───────────────────────────────────────────────────────────────────────────────

class _Source(PexelsVideoSource):
    """Downloads nothing: a clip comes unless its id is in `broken`."""

    def __init__(self, folder, hits=(), broken=()):
        super().__init__("key", folder)
        self.hits, self.broken, self.fetched = hits, set(broken), []

    def _ask(self, query, timeout):
        return [_hit(n) for n in self.hits]

    def _fetch(self, hits, count, extra=False):
        found = []
        for vid, seconds, _ in hits:
            if len(found) == count:
                break
            self.fetched.append(vid)
            if vid in self.broken:
                self.cut_short = True
            elif len(found) < count:
                found.append(AS.SourcedAsset("pexels", vid, self.store_dir / vid, "pexels_free", seconds,
                                             safe_to_publish=True))
        return found


def _chosen(*ids):
    return [{"id": i, "duration": 20.0, "link": "https://videos.pexels.com/x.mp4"} for i in ids]


def _resolve(db, cut, source, chosen, shots=3, avoid=frozenset(), **kwargs):
    def go(first_only):
        return [a.source_ref for a, _ in resolve_or_reuse(
            db, cut, 0, "a river", 4.0, source, shots=shots, chosen=chosen, avoid=avoid, first_only=first_only,
            **kwargs) if a]
    go(True)
    return go(False)


def test_the_render_shows_the_chosen_clips_in_their_order(client, tmp_path):  # noqa: F811
    db, cut = _cut(client, [_beat(0, "a river", 10.0)])
    source = _Source(tmp_path)
    assert _resolve(db, cut, source, _chosen("7", "8", "9")) == ["7", "8", "9"]
    assert _resolve(db, cut, source, _chosen("7", "5", "9")) == ["7", "5", "9"]
    source.fetched.clear()
    assert _resolve(db, cut, source, _chosen("7", "5", "9")) == ["7", "5", "9"]
    assert source.fetched == []                                     # nothing to do the second time
    assert _resolve(db, cut, source, _chosen("6", "5", "9")) == ["6", "5", "9"]


def test_chosen_clips_come_before_a_photo(client, tmp_path):  # noqa: F811
    db, cut = _cut(client, [_beat(0, "a river", 10.0)])

    class Wiki:
        def search(self, name):
            raise AssertionError("not asked")
    with patch.object(AS, "person_names", return_value=["A River"]):
        assert _resolve(db, cut, _Source(tmp_path), _chosen("7"), shots=1, wiki=Wiki()) == ["7"]


def test_a_chosen_clip_that_does_not_come_is_filled_up_but_not_with_a_turned_down_one(client, tmp_path):  # noqa: F811
    db, cut = _cut(client, [_beat(0, "a river", 10.0)])
    source = _Source(tmp_path, hits=[1, 2, 3], broken=["8"])
    assert _resolve(db, cut, source, _chosen("7", "8", "9"), avoid={"1", "2"}) == ["7", "9", "3"]
    source.broken = set()                                           # the next render gets it
    assert _resolve(db, cut, source, _chosen("7", "8", "9"), avoid={"1", "2"}) == ["7", "8", "9"]


def test_if_no_chosen_clip_comes_the_scene_is_not_black(client, tmp_path):  # noqa: F811
    db, cut = _cut(client, [_beat(0, "a river")])
    source = _Source(tmp_path, hits=[1, 2], broken=["8"])
    assert _resolve(db, cut, source, _chosen("8"), shots=1, avoid={"1"}) == ["2"]


def test_what_each_scene_must_not_take():
    def beat(text, use, no):
        return {"visual_direction": text, "clips": {"for": AS._fp(text), "use": _chosen(*use), "no": no}}
    guide = {"beats": [beat("a", ["1"], ["5"]), beat("b", ["2", "1"], []), {"visual_direction": "c"},
                       {**beat("d", ["9"], ["8"]), "visual_direction": "changed"}]}
    got = [([c["id"] for c in chosen], avoid) for chosen, avoid in clip_choice.for_render(guide)]
    assert got == [(["1"], {"5", "2"}), (["2", "1"], set()), ([], {"1", "2"}), ([], {"1", "2"})]


def test_a_chosen_clip_is_downloaded_through_the_safe_path(tmp_path):
    stream = _Stream({"https://videos.pexels.com/7.mp4": _Resp()})
    clips = [{"id": "7", "duration": 20.0, "link": "https://videos.pexels.com/7.mp4"},
             {"id": "8", "duration": 20.0, "link": "https://example.com/8.mp4"},
             {"id": "9", "duration": 20.0, "link": ""}]
    (tmp_path / "pexels_9.mp4").write_bytes(b"here already")
    source = PexelsVideoSource("key", tmp_path)
    with patch("engine.render.safe_fetch._http_stream", stream):
        found = source.fetch_chosen(clips, 3)
    assert [a.source_ref for a in found] == ["7", "9"]
    assert source.cut_short is True


# ── found by the review ──────────────────────────────────────────────────────────────────────

def _ready(db, cut):
    cut.rendered_guide_fingerprint = render_output.compute_guide_fingerprint(cut.guide)
    db.commit()


def test_a_scene_made_longer_gets_more_clips_and_keeps_the_ones_it_has(client, pexels):  # noqa: F811
    db, cut = _cut(client, [_beat(0, "a river")])
    _show(client, cut)
    _change(client, cut, 0, "200")
    client.patch(f"/api/cuts/{cut.id}", data={"beat_0_duration_s": "12"}, headers=_HX)
    _show(client, cut)
    assert _used(db, cut, 0) == ["201", "202", "203"]               # and not 200, which was turned down


def test_a_rendered_scene_made_longer_gets_more_clips_too(client, pexels):  # noqa: F811
    db, cut = _cut(client, [_beat(0, "a river")], "in_review", video_path="/v.mp4")
    _pin(db, cut, 0, ["555"], "a river")
    _ready(db, cut)
    client.patch(f"/api/cuts/{cut.id}", data={"beat_0_duration_s": "8"}, headers=_HX)
    page = _show(client, cut).text
    assert _used(db, cut, 0) == ["555", "200"]
    assert "does not have your latest changes" in page


def test_a_scene_made_shorter_shows_only_what_the_render_uses(client, pexels):  # noqa: F811
    db, cut = _cut(client, [_beat(0, "a river", 12.0)])
    _show(client, cut)
    client.patch(f"/api/cuts/{cut.id}", data={"beat_0_duration_s": "4"}, headers=_HX)
    page = _show(client, cut).text
    assert "/200/small.mp4" in page and "/201/small.mp4" not in page


def test_when_there_are_too_few_clips_it_does_not_search_for_ever(client, pexels):  # noqa: F811
    pexels.count = 2
    db, cut = _cut(client, [_beat(0, "a river", 12.0)])
    assert "Looking for clips" not in _show(client, cut).text
    _show(client, cut)
    assert pexels.asked == ["a river"] and _used(db, cut, 0) == ["200", "201"]


def test_clips_the_render_added_are_shown_and_can_be_changed(client, pexels):  # noqa: F811
    pexels.count = 1
    db, cut = _cut(client, [_beat(0, "a river", 8.0)], "in_review", video_path="/v.mp4")
    _show(client, cut)
    _pin(db, cut, 0, ["200", "888"], "a river")
    _ready(db, cut)
    pexels.count = 15
    assert 'hx-vals=\'{"clip": "888"}\'' in _show(client, cut).text
    _change(client, cut, 0, "888")
    assert _used(db, cut, 0) == ["200", "201"]


def test_the_same_clip_twice_is_better_than_none(client, pexels):  # noqa: F811
    pexels.count = 1
    db, cut = _cut(client, [_beat(0, "a river"), _beat(1, "a river")])
    _show(client, cut)
    assert (_used(db, cut, 0), _used(db, cut, 1)) == (["200"], ["200"])


def test_a_clip_without_link_or_file_says_that_there_is_no_preview(client, pexels):  # noqa: F811
    bare = {"id": "1", "duration": 0.0, "link": "", "preview": "", "image": ""}
    beat = {**_beat(0, "a river"), "clips": {"for": AS._fp("a river"), "use": [bare], "no": [], "all": False}}
    _, cut = _cut(client, [beat])
    assert "No preview here" in _show(client, cut).text


def _during_the_search(client, cut, monkeypatch, change):  # noqa: F811
    real = PexelsVideoSource.choices

    def slow(self, *args):
        with client._session_factory() as other:
            change(other.get(models.Cut, cut.id))
            other.commit()
        return real(self, *args)
    monkeypatch.setattr(PexelsVideoSource, "choices", slow)


def _posted(cut):
    cut.platform_post_id = "p"


def _other_text(cut):
    cut.guide = {**cut.guide, "beats": [_beat(0, "city lights")]}


@pytest.mark.parametrize("change", [_posted, _other_text])
def test_a_change_during_the_search_wins(client, pexels, monkeypatch, change):  # noqa: F811
    db, cut = _cut(client, [_beat(0, "a river")], "failed")
    _during_the_search(client, cut, monkeypatch, change)
    assert _change(client, cut, 0).status_code == 409
    db.expire_all()
    assert "clips" not in cut.guide["beats"][0]


def test_looking_while_a_render_finishes_does_not_make_the_new_video_old(client, pexels, monkeypatch):  # noqa: F811
    db, cut = _cut(client, [_beat(0, "a river")], "failed")

    def finish(row):
        row.video_path, row.status = "/v.mp4", models.CutStatus.in_review
        row.rendered_guide_fingerprint = render_output.compute_guide_fingerprint(row.guide)
    _during_the_search(client, cut, monkeypatch, finish)
    _show(client, cut)
    db.expire_all()
    assert "clips" not in cut.guide["beats"][0]


def test_a_second_tab_does_not_replace_what_the_first_one_stored(client, pexels, monkeypatch):  # noqa: F811
    db, cut = _cut(client, [_beat(0, "a river")])
    stored = {"for": AS._fp("a river"), "use": _chosen("42"), "no": [], "all": False}

    def first(row):
        row.guide = {**row.guide, "beats": [{**_beat(0, "a river"), "clips": stored}]}
    _during_the_search(client, cut, monkeypatch, first)
    _show(client, cut)
    assert _used(db, cut, 0) == ["42"]


def test_a_posted_cut_is_left_alone(client, pexels):  # noqa: F811
    _, cut = _cut(client, [_beat(0, "a river")], "failed", platform_post_id="p")
    assert _show(client, cut).status_code == 409 and _change(client, cut, 0).status_code == 409
    assert pexels.asked == []


def test_footage_instead_of_a_photo_cancels_the_approval(client, pexels):  # noqa: F811
    from datetime import datetime, timezone
    db, cut = _cut(client, [_beat(0, "a river")], "failed", approved_at=datetime(2026, 1, 1, tzinfo=timezone.utc))
    _pin(db, cut, 0, ["Somebody"], "a river", source="wikipedia", kind="photo")
    assert "<img" in _show(client, cut).text
    _change(client, cut, 0)
    db.expire_all()
    assert cut.approved_at is None and _used(db, cut, 0) == ["200"]


def test_nothing_is_open_in_the_database_during_the_search_and_the_download(client, pexels, tmp_path, monkeypatch):  # noqa: F811
    db, cut = _cut(client, [_beat(0, "a river", 10.0)])
    cut.id
    open_now = []
    monkeypatch.setattr(PexelsVideoSource, "choices", lambda self, *a: open_now.append(db.in_transaction()) or [])
    clip_choice.find_next(db, cut)
    source = _Source(tmp_path)
    fetch = source._fetch
    source._fetch = lambda *a, **k: open_now.append(db.in_transaction()) or fetch(*a, **k)
    _resolve(db, cut, source, _chosen("7", "8", "9"))
    assert open_now == [False] * 3


def test_the_cut_is_locked_before_it_is_changed(client, pexels):  # noqa: F811
    _, cut = _cut(client, [_beat(0, "a river")])
    locks = []
    from sqlalchemy.orm import Session
    real = Session.get

    def get(self, model, key, **kwargs):
        locks.append((kwargs.get("with_for_update"), kwargs.get("populate_existing")))
        return real(self, model, key, **kwargs)
    with patch.object(Session, "get", get):
        _change(client, cut, 0)
    assert (True, True) in locks                                    # without the second, PostgreSQL gives the old row


def test_a_turned_down_clip_does_not_come_back_when_the_new_one_fails(client, tmp_path):  # noqa: F811
    db, cut = _cut(client, [_beat(0, "a river")])
    assert _resolve(db, cut, _Source(tmp_path), _chosen("1"), shots=1) == ["1"]
    source = _Source(tmp_path, hits=[1, 2, 3], broken=["8"])
    assert _resolve(db, cut, source, _chosen("8"), shots=1, avoid={"1"}) == ["2"]


def test_it_does_come_back_when_there_is_nothing_else(client, tmp_path):  # noqa: F811
    db, cut = _cut(client, [_beat(0, "a river")])
    _resolve(db, cut, _Source(tmp_path), _chosen("1"), shots=1)
    source = _Source(tmp_path, broken=["8"])
    assert _resolve(db, cut, source, _chosen("8"), shots=1, avoid={"1"}) == ["1"]
    assert db.query(models.CutAsset).count() == 1


def test_if_the_first_chosen_clip_fails_the_next_one_opens_the_scene(client, tmp_path):  # noqa: F811
    db, cut = _cut(client, [_beat(0, "a river", 10.0)])
    source = _Source(tmp_path, broken=["7"])                        # and the search finds nothing
    first = resolve_or_reuse(db, cut, 0, "a river", 4.0, source, shots=3, chosen=_chosen("7", "8", "9"),
                             first_only=True)
    assert [asset.source_ref for asset, _ in first] == ["8"]
    assert _resolve(db, cut, source, _chosen("7", "8", "9")) == ["8", "9"]


def test_the_first_pass_gets_only_one_clip(client, tmp_path):  # noqa: F811
    db, cut = _cut(client, [_beat(0, "a river", 10.0)])
    source = _Source(tmp_path)
    resolve_or_reuse(db, cut, 0, "a river", 4.0, source, shots=3, chosen=_chosen("7", "8", "9"), first_only=True)
    assert source.fetched == ["7"]


def test_pins_of_an_older_text_are_stamped_again(client, pexels, tmp_path):  # noqa: F811
    db, cut = _cut(client, [_beat(0, "a river")])
    _pin(db, cut, 0, ["7"], "an older text")
    got = resolve_or_reuse(db, cut, 0, "a river", 4.0, _Source(tmp_path), shots=1, chosen=_chosen("7"))
    assert [asset.source_ref for asset, _ in got] == ["7"]
    assert AS.pin_is_current(db.query(models.CutAsset).one().resolved_from, "a river")


def test_a_turned_down_clip_of_the_old_video_is_not_listed_again(client, pexels):  # noqa: F811
    db, cut = _cut(client, [_beat(0, "a river", 8.0)], "in_review", video_path="/v.mp4")
    _pin(db, cut, 0, ["555"], "a river")                            # the scene was shorter in that video
    page = _change(client, cut, 0, "555").text
    assert _used(db, cut, 0) == ["200"]
    assert '"clip": "200"' in page and "555" not in page


def test_a_scene_nobody_touched_keeps_its_clip_when_another_scene_takes_the_same(client, tmp_path):  # noqa: F811
    db, cut = _cut(client, [_beat(0, "a river")])
    _resolve(db, cut, _Source(tmp_path, hits=[1]), None, shots=1)
    assert _resolve(db, cut, _Source(tmp_path, hits=[2]), None, shots=1, avoid={"1"}) == ["1"]


class _NoSearch:
    def search(self, name):
        raise AssertionError("nothing failed, so nothing is looked up")


def test_changing_a_later_clip_looks_nothing_up_and_pays_for_nothing(client, tmp_path):  # noqa: F811
    db, cut = _cut(client, [_beat(0, "a river", 10.0)])
    _resolve(db, cut, _Source(tmp_path), _chosen("1", "2", "3"))
    source = _Source(tmp_path)
    source._ask = lambda *a: _NoSearch().search("x")
    with patch.object(AS, "person_names", return_value=["A River"]):
        assert _resolve(db, cut, source, _chosen("1", "4", "3"), avoid={"2"}, wiki=_NoSearch()) == ["1", "4", "3"]
    assert set(source.fetched) <= {"1", "4", "3"}


def test_a_scene_made_shorter_keeps_the_chosen_first_clip(client, tmp_path):  # noqa: F811
    db, cut = _cut(client, [_beat(0, "a river", 8.0)])
    _resolve(db, cut, _Source(tmp_path), _chosen("3", "1"), shots=2)
    assert _resolve(db, cut, _Source(tmp_path, hits=[7]), _chosen("3", "9"), shots=1, avoid={"1"}) == ["3"]


def test_a_generated_clip_is_not_topped_up(client, pexels):  # noqa: F811
    db, cut = _cut(client, [_beat(0, "a river", 10.0)], "failed")
    _pin(db, cut, 0, ["made"], "a river", source="huggingface_video")
    _show(client, cut)
    assert pexels.asked == []


def test_a_video_from_before_the_stamp_is_not_called_old(client, pexels):  # noqa: F811
    _, cut = _cut(client, [_beat(0, "a river")], "in_review", video_path="/v.mp4")
    assert "does not have your latest changes" not in _show(client, cut).text
    assert pexels.asked == []


def test_of_the_old_clips_a_turned_down_one_is_the_last_resort(client, tmp_path):  # noqa: F811
    db, cut = _cut(client, [_beat(0, "a river", 10.0)])
    _resolve(db, cut, _Source(tmp_path), _chosen("1", "2", "3"))
    assert _resolve(db, cut, _Source(tmp_path, broken=["8"]), _chosen("8"), avoid={"1"}) == ["2", "3"]
