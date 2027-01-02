"""Removing downloaded clips and voice files that no render used for long (engine/render/stored_files.py),
and a later render getting them back."""
import os
import time
from pathlib import Path
from unittest.mock import patch

import pytest

from api import models
from api.config import settings
from engine.render import stored_files
from engine.render.asset_sourcer import SourcedAsset, _fp, resolve_or_reuse
from engine.render.tts import EdgeTTSProvider, KokoroProvider
from tests.test_clip_choice import _beat, _change, _cut, _pin, _show, _used, pexels  # noqa: F401
from tests.test_cuts_publish_router import client  # noqa: F401
from worker.celery_app import celery_app
from worker.tasks import maintenance

DAY = 24 * 60 * 60


@pytest.fixture()
def store(tmp_path, monkeypatch):
    monkeypatch.setattr(settings, "asset_store_dir", str(tmp_path / "assets"))
    return tmp_path / "assets"


def _file(path: Path, days: float, size: int = 5) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(b"x" * size)
    os.utime(path, (time.time() - days * DAY,) * 2)
    return path


def _asset(db, source, ref, path):
    asset = models.Asset(type="footage", source=source, source_ref=ref, local_path=str(path), safe_to_publish=True)
    db.add(asset)
    db.commit()
    return asset


KEY = "0123456789abcdef0123"


def test_only_old_downloads_and_voice_files_go(db_session, store, tmp_path):
    gone = [_file(store / "footage/pexels_1.mp4", 91), _file(store / "wiki/wiki_7.jpg", 91),
            _file(store / "wiki/wiki_t0a.png", 400), _file(store / f"tts/{KEY}.mp3", 91),
            _file(store / f"tts/{KEY}.words.json", 91), _file(store / f"tts/{KEY}.wav", 91)]
    stay = [_file(store / "footage/pexels_2.mp4", 89), _file(store / f"tts/{KEY[::-1]}.mp3", 89),
            _file(store / "hf/hf_abc.png", 999), _file(store / "hfvid/hfvid_abc.mp4", 999),          # paid for
            _file(store / "wiki/wiki_7.jpg.0a1b2c3d4e5f.refused", 999), _file(store / "tts/silence_1s.wav", 999),
            _file(store / "tts/our own recording.mp3", 999), _file(store / "footage/holiday.mp4", 999),
            _file(store / "footage/deeper/pexels_3.mp4", 999), _file(tmp_path / "videos/1/youtube_shorts.mp4", 999)]
    assert stored_files.remove_unused(db_session) == (6, 30)
    assert [p for p in gone if p.exists()] == [] and [p for p in stay if not p.exists()] == []


def test_an_abandoned_temp_voice_file_is_reclaimed(db_session, store):
    """A SIGKILL mid-write leaves a temp file behind, and anything the name pattern does not match is
    never reclaimed by any sweep — it sits in ASSET_STORE_DIR/tts for good. Both providers' shapes:
    edge writes `{key}.mp3.tmp` and its word times `{key}.words.json.tmp`, Kokoro `{key}.<hex>.tmp.wav`
    (unique per call). Ageing them out is safe because the sweep only touches files untouched for
    KEEP_UNUSED_FILES_DAYS, never a write in progress."""
    gone = [_file(store / f"tts/{KEY}.mp3.tmp", 91), _file(store / f"tts/{KEY}.words.json.tmp", 91),
            _file(store / f"tts/{KEY}.0a1b2c3d.tmp.wav", 91)]
    stay = [_file(store / f"tts/{KEY[::-1]}.mp3.tmp", 89), _file(store / "tts/notes.tmp", 999),
            _file(store / f"tts/{KEY}.0a1b.tmp.wav", 999),  # hex, but 4 digits: not ours
            _file(store / f"tts/{KEY}.zz.tmp.wav", 999)]     # not hex at all: not ours
    stored_files.remove_unused(db_session)
    assert [p for p in gone if p.exists()] == []
    assert [p for p in stay if not p.exists()] == []


def test_a_link_to_another_place_is_left_alone(db_session, store, tmp_path):
    target = _file(tmp_path / "mine.mp4", 999)
    (store / "footage").mkdir(parents=True)
    (store / "footage/pexels_1.mp4").symlink_to(target)
    assert stored_files.remove_unused(db_session) == (0, 0) and target.exists()


@pytest.mark.parametrize("days", [0, -1])
def test_zero_days_keeps_everything(db_session, store, monkeypatch, days):
    monkeypatch.setattr(settings, "keep_unused_files_days", days)
    old = _file(store / "footage/pexels_1.mp4", 9999)
    assert stored_files.remove_unused(db_session) == (0, 0) and old.exists()


def test_nothing_stored_yet(db_session, store):
    assert stored_files.remove_unused(db_session) == (0, 0)


def test_the_row_forgets_its_file_but_keeps_its_licence(db_session, store):
    removed = _asset(db_session, "pexels", "1", _file(store / "footage/pexels_1.mp4", 91))
    photo = _asset(db_session, "wikipedia", "1", _file(store / "wiki/wiki_1.jpg", 91))
    used = _asset(db_session, "pexels", "2", _file(store / "footage/pexels_2.mp4", 1))
    other = _asset(db_session, "huggingface", "1", store / "hf/hf_1.png")
    stored_files.remove_unused(db_session)
    db_session.expire_all()
    assert (removed.local_path, photo.local_path, removed.safe_to_publish) == (None, None, True)
    assert used.local_path and other.local_path


def test_the_row_is_saved_before_the_file_goes(db_session, store):
    asset = _asset(db_session, "pexels", "1", _file(store / "footage/pexels_1.mp4", 91))
    unlink = Path.unlink

    def checked(path, **kw):
        db_session.rollback()               # what the database would still know after a crash right here
        assert asset.local_path is None
        unlink(path, **kw)

    with patch.object(Path, "unlink", checked):
        assert stored_files.remove_unused(db_session)[0] == 1


def test_a_row_that_points_to_another_file_keeps_it(db_session, store):
    asset = _asset(db_session, "wikipedia", "1", _file(store / "wiki/wiki_1.png", 1))
    _file(store / "wiki/wiki_1.jpg", 91)
    assert stored_files.remove_unused(db_session)[0] == 1 and asset.local_path.endswith("wiki_1.png")


def test_a_file_that_cannot_be_removed_does_not_stop_the_rest(db_session, store, caplog):
    first, second = _file(store / "footage/pexels_1.mp4", 91), _file(store / "footage/pexels_2.mp4", 91)
    unlink = Path.unlink

    def stuck(path, **kw):
        if path == first:
            raise PermissionError("no")
        unlink(path, **kw)

    with patch.object(Path, "unlink", stuck):
        assert stored_files.remove_unused(db_session) == (1, 5)
    assert first.exists() and not second.exists() and "could not remove" in caplog.text


def test_a_voice_file_that_a_lesson_takes_meanwhile_stays(db_session, store, monkeypatch):
    taken = _file(store / f"tts/{KEY}.mp3", 91)
    listed = stored_files._old_files

    def then_taken(*args):
        found = list(listed(*args))
        stored_files.mark_used(taken)
        return found

    monkeypatch.setattr(stored_files, "_old_files", then_taken)
    assert stored_files.remove_unused(db_session) == (0, 0) and taken.exists()


def test_mark_used_makes_a_file_new_and_forgives_a_missing_one(tmp_path):
    old = _file(tmp_path / "a", 200)
    stored_files.mark_used(old)
    assert time.time() - old.stat().st_mtime < 60
    stored_files.mark_used(tmp_path / "missing")


def test_a_voice_file_that_is_used_again_counts_as_new(tmp_path):
    from engine.render.spoken_captions import words_path
    edge = EdgeTTSProvider(tmp_path)
    with patch("hashlib.sha256") as sha:
        sha.return_value.hexdigest.return_value = KEY
        voice = _file(tmp_path / f"{KEY}.mp3", 200)
        words = _file(words_path(voice), 200)
        wav = _file(tmp_path / f"{KEY}.wav", 200)
        assert edge.synthesize("Hello.") == voice and KokoroProvider(tmp_path).synthesize("Hello.") == wav
    assert all(time.time() - p.stat().st_mtime < 60 for p in (voice, words, wav))


class _Source:
    """Pexels: every clip can be downloaded again."""

    def __init__(self, folder, hits=("50", "51")):
        self.folder, self.hits, self.searched, self.fetched = folder, hits, 0, []

    def _get(self, ref):
        return SourcedAsset(source="pexels", source_ref=ref, local_path=_file(self.folder / f"pexels_{ref}.mp4", 0),
                            license_str="pexels_free", duration_s=9.0, safe_to_publish=True)

    def search_many(self, query, min_duration_s, count, used=frozenset(), extra=False):
        self.searched += 1
        return [self._get(ref) for ref in self.hits if ref not in used][:count]

    def fetch_chosen(self, clips, count):
        self.fetched.append([c["id"] for c in clips])
        return [self._get(c["id"]) for c in clips][:count]


def _rendered_long_ago(client, store, beats, refs):  # noqa: F811
    db, cut = _cut(client, beats, status="in_review")
    _pin(db, cut, 0, refs, "a river", folder=store / "footage")
    for asset in db.query(models.Asset):
        asset.local_path = str(_file(store / "footage" / f"pexels_{asset.source_ref}.mp4", 91))
    db.commit()
    assert stored_files.remove_unused(db)[0] == len(refs)
    return db, cut


def test_a_render_gets_removed_clips_again(client, store):  # noqa: F811
    db, cut = _rendered_long_ago(client, store, [_beat(0, "a river")], ["50"])
    source = _Source(store / "footage")
    got = resolve_or_reuse(db, cut, 0, "a river", 4.0, source, shots=1)
    assert [(a.source_ref, p.exists()) for a, p in got] == [("50", True)] and source.searched == 1
    assert db.query(models.Asset).one().local_path == str(store / "footage/pexels_50.mp4")
    resolve_or_reuse(db, cut, 0, "a river", 4.0, source, shots=1)
    assert source.searched == 1  # and keeps them


def test_one_removed_clip_of_two_is_enough_to_look_again(client, store):  # noqa: F811
    db, cut = _rendered_long_ago(client, store, [_beat(0, "a river")], ["50", "51"])
    db.query(models.Asset).filter_by(source_ref="50").one().local_path = str(_file(store / "footage/pexels_50.mp4", 1))
    db.commit()
    got = resolve_or_reuse(db, cut, 0, "a river", 4.0, _Source(store / "footage"), shots=2)
    assert [(a.source_ref, p.exists()) for a, p in got] == [("50", True), ("51", True)]


def test_the_clip_a_person_chose_comes_back_and_not_another(client, store):  # noqa: F811
    db, cut = _rendered_long_ago(client, store, [_beat(0, "a river")], ["7"])
    source = _Source(store / "footage")
    chosen = [{"id": "7", "duration": 9.0, "link": "https://videos.pexels.com/7.mp4"}]
    got = resolve_or_reuse(db, cut, 0, "a river", 4.0, source, shots=1, chosen=chosen)
    assert [(a.source_ref, p.exists()) for a, p in got] == [("7", True)]
    assert source.fetched == [["7"]] and not source.searched


def test_a_kept_clip_that_has_no_link_is_never_removed(client, store):  # noqa: F811
    """Pexels no longer lists it: nothing could bring it back."""
    db, cut = _cut(client, [_beat(0, "a river")], status="in_review")
    cut.guide = {**cut.guide, "beats": [{**cut.guide["beats"][0], "clips": {"for": "any", "no": [], "use": [
        {"id": "777", "duration": 9.0, "link": ""}, {"id": "8", "duration": 9.0, "link": "https://videos.pexels.com/8.mp4"}]}}]}
    db.commit()
    kept, other = _file(store / "footage/pexels_777.mp4", 999), _file(store / "footage/pexels_8.mp4", 999)
    assert stored_files.remove_unused(db)[0] == 1 and kept.exists() and not other.exists()


def test_a_guide_that_is_null_stops_nothing(client, store):  # noqa: F811
    db, cut = _cut(client, [_beat(0, "a river")])
    cut.guide = None
    db.commit()
    _file(store / "footage/pexels_8.mp4", 999)
    assert stored_files.remove_unused(db)[0] == 1


@pytest.mark.parametrize("gone, clicked, left", [(True, "1", ["200"]), (True, "777", ["200"]), (False, "1", ["777", "200"])])
def test_a_removed_clip_that_cannot_come_back_is_not_kept(client, pexels, store, gone, clicked, left):  # noqa: F811
    db, cut = _cut(client, [_beat(0, "a river", 5.0)], status="in_review")
    _pin(db, cut, 0, ["777", "1"], "a river")
    if gone:
        db.query(models.Asset).update({"local_path": None})
        db.commit()
    _change(client, cut, 0, clicked)
    assert _used(db, cut, 0) == left


def test_the_page_lists_no_removed_clip_that_the_render_will_not_show(client, pexels, store):  # noqa: F811
    db, cut = _cut(client, [_beat(0, "a river", 8.0)], status="in_review")
    _pin(db, cut, 0, ["777", "1", "2"], "a river")
    db.query(models.Asset).update({"local_path": None})
    db.commit()
    assert "No preview here" not in _change(client, cut, 0, "777").text
    page = _show(client, cut).text                      # and looking again fills the scene up
    assert "No preview here" not in page and len(_used(db, cut, 0)) > 1


class _Paid:
    api_key = "k"
    last_call_was_generated = True

    def generate(self, prompt):
        raise AssertionError("paid for a picture")


def test_a_clip_that_is_left_is_shown_when_the_search_finds_nothing(client, store):  # noqa: F811
    db, cut = _rendered_long_ago(client, store, [_beat(0, "a river")], ["50", "51"])
    left = _file(store / "footage/pexels_50.mp4", 1)
    db.query(models.Asset).filter_by(source_ref="50").one().local_path = str(left)
    db.commit()
    got = resolve_or_reuse(db, cut, 0, "a river", 4.0, _Source(store / "footage", hits=()), shots=2,
                           hf_video=_Paid(), hf=_Paid())
    assert [(a.source_ref, p) for a, p in got] == [("50", left)]
    assert db.query(models.CutAsset).count() == 2


def test_a_clip_that_was_turned_down_does_not_stop_a_paid_picture(client, store):  # noqa: F811
    db, cut = _rendered_long_ago(client, store, [_beat(0, "a river")], ["50", "51"])
    db.query(models.Asset).filter_by(source_ref="50").one().local_path = str(_file(store / "footage/pexels_50.mp4", 1))
    db.commit()
    with pytest.raises(AssertionError, match="paid"):
        resolve_or_reuse(db, cut, 0, "a river", 4.0, _Source(store / "footage", hits=()), shots=2, avoid={"50"},
                         hf_video=_Paid(), hf=_Paid())


def test_a_black_scene_gets_its_clips_at_the_next_render(client, store):  # noqa: F811
    db, cut = _rendered_long_ago(client, store, [_beat(0, "a river")], ["50"])
    assert resolve_or_reuse(db, cut, 0, "a river", 4.0, _Source(store / "footage", hits=()), shots=1) == [(None, None)]
    assert db.query(models.CutAsset).count() == 1
    got = resolve_or_reuse(db, cut, 0, "a river", 4.0, _Source(store / "footage"), shots=1)
    assert [a.source_ref for a, _ in got] == ["50"]


def test_a_removed_clip_of_another_text_is_not_kept(client, store):  # noqa: F811
    db, cut = _rendered_long_ago(client, store, [_beat(0, "a river")], ["50"])
    resolve_or_reuse(db, cut, 0, "a hill", 4.0, _Source(store / "footage", hits=()), shots=1)
    assert db.query(models.CutAsset).count() == 0


def test_nothing_to_fall_back_on_is_no_crash(client, store):  # noqa: F811
    """A clip that was turned down, its file removed, and nothing else to be found."""
    db, cut = _rendered_long_ago(client, store, [_beat(0, "a river")], ["7"])
    source = _Source(store / "footage", hits=())
    source.fetch_chosen = lambda clips, count: []
    got = resolve_or_reuse(db, cut, 0, "a river", 4.0, source, shots=1, chosen=[{"id": "9"}], avoid={"7"})
    assert got == [(None, None)]


@pytest.mark.parametrize("source, kind", [("pexels", "footage"), ("wikipedia", "photo")])
def test_the_page_says_that_a_removed_clip_has_no_preview(client, pexels, store, source, kind):  # noqa: F811
    db, cut = _cut(client, [_beat(0, "a river")], status="in_review")
    _pin(db, cut, 0, ["50"], "a river", source=source, kind=kind)
    db.query(models.Asset).one().local_path = None
    db.commit()
    page = _show(client, cut).text
    assert "No preview here. Render again to get it." in page and "/clips/None" not in page and "<img" not in page


def test_a_chosen_clip_without_its_file_is_shown_by_its_link(client, pexels, store):  # noqa: F811
    db, cut = _cut(client, [_beat(0, "a river")], status="in_review")
    _pin(db, cut, 0, ["50"], "a river")
    db.query(models.Asset).one().local_path = None
    cut.guide = {**cut.guide, "beats": [{**cut.guide["beats"][0], "clips": {
        "for": _fp("a river"), "no": [], "use": [{"id": "50", "duration": 9.0, "link": "https://videos.pexels.com/video-files/50/big.mp4",
                                             "preview": "https://videos.pexels.com/video-files/50/small.mp4", "image": ""}]}}]}
    db.commit()
    page = _show(client, cut).text
    assert "50/small.mp4" in page and f"/clips/{db.query(models.Asset).one().id}" not in page


def test_it_runs_by_itself_and_never_beside_a_render(client, store):  # noqa: F811
    name = maintenance.remove_unused_files.name
    entry = next(e for e in celery_app.conf.beat_schedule.values() if e["task"] == name)
    assert entry["schedule"] == 6 * 60 * 60 and entry["options"]["expires"] < entry["schedule"]
    assert celery_app.conf.task_routes[name] == celery_app.conf.task_routes["worker.tasks.render.render_cut"] == {"queue": "rendering"}
    _file(store / "footage/pexels_1.mp4", 91)
    with patch.object(maintenance, "SessionLocal", client._session_factory):
        assert maintenance.remove_unused_files() == 1


def test_every_service_has_a_limit_for_its_log():
    import yaml
    services = yaml.safe_load((Path(__file__).parent.parent / "docker-compose.yml").read_text())["services"]
    assert {name for name, s in services.items() if s.get("logging", {}).get("options") != {"max-size": "10m", "max-file": "3"}} == set()
