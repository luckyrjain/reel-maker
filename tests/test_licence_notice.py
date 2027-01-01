"""A picture that may not be posted is told on the cut's card before Approve, and Publish refuses it early."""
import re
from unittest.mock import patch

import pytest

from api import models
from tests.test_cuts_publish_router import _HX, _make_cut, client  # noqa: F401

_NOTE = "This version cannot be posted as it is"


def _add_picture(client, cut_id, scene=2, safe=False, licence="CC BY-SA 4.0"):  # noqa: F811
    with client._session_factory() as db:
        cut = db.get(models.Cut, cut_id)
        cut.guide = {"platform": "youtube_shorts", "target_length_s": 30, "beats": [
            {"index": i, "type": "body", "vo_script": "words", "visual_direction": "Ada Lovelace",
             "on_screen_text": ["words"], "duration_s": 3.0} for i in range(3)]}
        asset = models.Asset(type="photo", source="wikipedia", source_ref=f"p{scene}", local_path="/x.jpg",
                             license=licence, safe_to_publish=safe)
        db.add(asset)
        db.flush()
        db.add(models.CutAsset(cut_id=cut_id, asset_id=asset.id, beat_index=scene, order_in_beat=0))
        db.commit()


def _card(client, cut_id):  # noqa: F811
    page = client.get(f"/api/cuts/{cut_id}/card")
    assert page.status_code == 200
    return re.sub(r"\s+", " ", page.text)


def _publish_button(client, cut_id):  # noqa: F811
    return f'hx-post="/api/cuts/{cut_id}/publish"' in _card(client, cut_id)


@pytest.mark.parametrize("whole_page", [False, True])
def test_it_is_told_before_approving_and_approving_stays_possible(client, whole_page):  # noqa: F811
    cut_id = _make_cut(client._session_factory, models.CutStatus.in_review)
    _add_picture(client, cut_id)
    page = re.sub(r"\s+", " ", client.get("/api/reels/1").text) if whole_page else _card(client, cut_id)
    assert _NOTE in page
    assert "Scene 3 uses a picture that may not be posted (licence: CC BY-SA 4.0)" in page
    assert "You can still approve it" in page and f"/api/cuts/{cut_id}/approve" in page
    assert client.post(f"/api/cuts/{cut_id}/approve", headers=_HX).status_code == 200


def test_an_unknown_licence_is_called_unknown(client):  # noqa: F811
    cut_id = _make_cut(client._session_factory, models.CutStatus.in_review)
    _add_picture(client, cut_id, licence=None)
    assert "(licence: unknown)" in _card(client, cut_id)


@pytest.mark.parametrize("status", ["in_review", "approved", "failed"])
def test_a_free_picture_changes_nothing(client, status):  # noqa: F811
    cut_id = _make_cut(client._session_factory, models.CutStatus(status), approved=status != "in_review")
    _add_picture(client, cut_id, safe=True)
    assert _NOTE not in _card(client, cut_id)
    assert _publish_button(client, cut_id) is (status != "in_review")
    assert ("ready to publish" in _card(client, cut_id)) is (status == "approved")


def test_no_note_before_there_is_a_video(client):  # noqa: F811
    cut_id = _make_cut(client._session_factory, models.CutStatus.draft, video_path=None)
    _add_picture(client, cut_id)
    assert _NOTE not in _card(client, cut_id)


@pytest.mark.parametrize("status", ["approved", "failed"])
def test_publish_is_not_offered_and_is_refused_without_failing_the_cut(client, status):  # noqa: F811
    cut_id = _make_cut(client._session_factory, models.CutStatus(status), approved=True)
    assert _publish_button(client, cut_id)
    _add_picture(client, cut_id)
    assert _NOTE in _card(client, cut_id) and not _publish_button(client, cut_id)
    with patch("api.routers.cuts.publish_cut") as task:
        answer = client.post(f"/api/cuts/{cut_id}/publish", headers=_HX)
    assert answer.status_code == 409 and "may not be posted" in answer.json()["detail"]
    task.delay.assert_not_called()
    with client._session_factory() as db:
        assert db.get(models.Cut, cut_id).status.value == status
        assert db.query(models.Job).count() == 0


def test_a_post_that_is_live_can_still_be_recorded(client):  # noqa: F811
    cut_id = _make_cut(client._session_factory, models.CutStatus.failed, approved=True)
    _add_picture(client, cut_id)
    with client._session_factory() as db:
        db.get(models.Cut, cut_id).platform_post_id = "live"
        db.commit()
    assert _NOTE not in _card(client, cut_id) and _publish_button(client, cut_id)
    with patch("api.routers.cuts.publish_cut") as task:
        assert client.post(f"/api/cuts/{cut_id}/publish", headers=_HX).status_code == 200
    task.delay.assert_called_once()


def test_the_list_of_clips_marks_the_picture(client):  # noqa: F811
    cut_id = _make_cut(client._session_factory, models.CutStatus.in_review)
    _add_picture(client, cut_id)
    from engine.render.asset_sourcer import _fp
    _add_picture(client, cut_id, scene=1, safe=True)
    with client._session_factory() as db:
        for pin in db.query(models.CutAsset):
            pin.resolved_from = _fp("Ada Lovelace")
        db.commit()
    page = client.post(f"/api/cuts/{cut_id}/clips", headers=_HX).text
    assert page.count("<img") == 2
    assert page.count("May not be posted.") == 1 and "Use video clips instead" in page


def test_each_version_on_the_page_has_its_own_answer(client):  # noqa: F811
    first = _make_cut(client._session_factory, models.CutStatus.approved)
    with client._session_factory() as db:
        old = db.get(models.Cut, first)
        db.add(models.Cut(reel_id=old.reel_id, platform=models.CutPlatform.instagram_reels, video_path="/v.mp4",
                          status=models.CutStatus.approved, approved_at=old.approved_at))
        db.commit()
    _add_picture(client, first)
    page = client.get("/api/reels/1").text
    assert page.count(_NOTE) == 1
    assert f'hx-post="/api/cuts/{first + 1}/publish"' in page and f'hx-post="/api/cuts/{first}/publish"' not in page


@pytest.mark.parametrize("status,platform", [("approved", "youtube_shorts"), ("approved", "tiktok"),
                                             ("failed", "youtube_shorts"), ("in_review", "youtube_shorts")])
def test_the_card_does_not_say_the_opposite(client, status, platform):  # noqa: F811
    cut_id = _make_cut(client._session_factory, models.CutStatus(status), approved=status != "in_review")
    with client._session_factory() as db:
        db.get(models.Cut, cut_id).platform = models.CutPlatform(platform)
        db.commit()
    _add_picture(client, cut_id)
    page = _card(client, cut_id)
    assert _NOTE in page
    for words in ("ready to publish", "upload it in the TikTok app", "retry publish", "Before retrying publish"):
        assert words not in page
    assert ("press “Back to review”" in page) is (status == "approved")
    assert ("You can still approve it" in page) is (status == "in_review")


@pytest.mark.parametrize("status", ["rendering", "publishing"])
def test_no_advice_while_it_cannot_be_followed(client, status):  # noqa: F811
    cut_id = _make_cut(client._session_factory, models.CutStatus(status))
    _add_picture(client, cut_id)
    assert _NOTE not in _card(client, cut_id)


def test_two_pictures_of_a_scene_are_one_line_and_the_scenes_are_in_order(client):  # noqa: F811
    cut_id = _make_cut(client._session_factory, models.CutStatus.in_review)
    _add_picture(client, cut_id, scene=2)
    _add_picture(client, cut_id, scene=0, licence="<script>x</script>\u202e")
    with client._session_factory() as db:
        asset = models.Asset(type="photo", source="wikipedia", source_ref="two", license="GFDL", local_path="/y.jpg")
        db.add(asset)
        db.flush()
        db.add(models.CutAsset(cut_id=cut_id, asset_id=asset.id, beat_index=2, order_in_beat=1))
        same = models.Asset(type="photo", source="wikipedia", source_ref="three", license="GFDL", local_path="/z.jpg")
        db.add(same)
        db.flush()
        db.add(models.CutAsset(cut_id=cut_id, asset_id=same.id, beat_index=2, order_in_beat=2))
        db.commit()
        from engine.publish.gate import assert_safe_to_publish, unsafe_assets
        assert [u["beat_index"] for u in unsafe_assets(db, cut_id)] == [0, 2, 2, 2]
        with pytest.raises(ValueError, match="scene 1: .*; scene 3: .*; scene 3: "):
            assert_safe_to_publish(db, cut_id)
    page = _card(client, cut_id)
    assert "Scene 3 uses pictures that may not be posted (licence: CC BY-SA 4.0, GFDL)" in page
    assert "<script>x" not in page and "\u202e" not in page and "&lt;script&gt;x" in page
    assert page.index("Scene 1 uses") < page.index("Scene 3 uses")


def test_the_picture_of_a_scene_that_is_gone_does_not_stop_the_next_video(db_session):
    """A shorter script was copied over this one. Runs the real render task up to its video."""
    from unittest.mock import MagicMock

    from engine.publish.gate import assert_video_matches_pins, unsafe_assets
    from worker.tasks.render import render_cut

    db = db_session
    reel = models.Reel(context="x", status=models.ReelStatus.guide_ready, voiceover_mode="silent")
    db.add(reel)
    db.flush()
    beats = [{"index": i, "type": "body", "vo_script": "", "visual_direction": "a river", "on_screen_text": [],
              "duration_s": 3.0} for i in (1, 2, 3)]                # some models count from 1
    cuts = [models.Cut(reel_id=reel.id, platform=p, status=models.CutStatus.rendering,
                       guide={"platform": p, "target_length_s": 30, "beats": beats, "caption": "c", "hashtags": list("abcde")})
            for p in ("youtube_shorts", "tiktok")]
    db.add_all(cuts)
    asset = models.Asset(type="photo", source="wikipedia", source_ref="p", local_path="/x.jpg")
    db.add(asset)
    db.flush()
    for cut in cuts:
        for scene in (3, 4):
            db.add(models.CutAsset(cut_id=cut.id, asset_id=asset.id, beat_index=scene, order_in_beat=0))
    job = models.Job(type=models.JobType.render, reel_id=reel.id, cut_id=cuts[0].id, status=models.JobStatus.pending)
    db.add(job)
    db.commit()
    names = ("get_asset_sourcer", "get_wiki_sourcer", "get_hf_sourcer", "get_hf_video_sourcer", "get_tts_provider")
    with (
        patch("worker.tasks.common.SessionLocal", return_value=db), patch.object(db, "close"),
        patch.multiple("worker.tasks.render", **{name: MagicMock() for name in names}),
        patch("worker.tasks.render.resolve_or_reuse", return_value=[(MagicMock(), None)]),
        patch("worker.tasks.render.composite_cut", return_value=(9.0, ["t.jpg"], None)),
    ):
        render_cut(job.id)
    assert db.get(models.Job, job.id).status == models.JobStatus.done
    assert [u["beat_index"] for u in unsafe_assets(db, cuts[0].id)] == [3]
    assert_video_matches_pins(db, cuts[0])                          # the removal came before the stamp
    assert [u["beat_index"] for u in unsafe_assets(db, cuts[1].id)] == [3, 4]       # another cut's stay
