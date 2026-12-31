"""On-screen captions follow the voice: every spoken word is shown, on its own time."""
import json

import pytest

from engine.generation.script_parser import _MAX_LINE_CHARS, derive_on_screen
from engine.render import compositor
from engine.render.captions import CaptionSegment, TranscriptResult
from engine.render.spoken_captions import (
    is_automatic, load_words, split_captions, spoken_captions, words_path,
)
from engine.render.tts import EdgeTTSProvider, _word_times, get_tts_provider

VO = "Octopuses change color and texture in less than one second. They match rocks, sand and even coral!"


def _spoken(vo, step=0.4):
    """Word times as the service reports them: punctuation dropped."""
    return [(w.strip(".,!?"), round(0.1 + i * step, 2)) for i, w in enumerate(vo.split())]


def test_every_spoken_word_is_shown_in_lines_that_fit():
    pieces = split_captions(VO)
    assert [w for p in pieces for w in p] == VO.split()
    assert all(len(" ".join(p)) <= _MAX_LINE_CHARS for p in pieces)
    # A piece never runs over the end of a sentence.
    assert not any(w.endswith((".", "!")) for p in pieces for w in p[:-1])


def test_no_word_is_left_alone_at_the_end():
    pieces = split_captions("texture in less than one second.")
    assert pieces == [["texture", "in", "less", "than"], ["one", "second."]]


def test_a_word_longer_than_a_line_is_kept_whole():
    assert ["x" * 40] in split_captions(f"a {'x' * 40} b")


def test_each_caption_starts_on_its_first_word():
    spoken = _spoken(VO)
    cues = spoken_captions(VO, 8.0, spoken)
    at = 0
    for i, cue in enumerate(cues):
        assert cue.start_s == (0.0 if i == 0 else spoken[at][1])
        at += len(cue.text.split())
    assert [c.end_s for c in cues] == [*(c.start_s for c in cues[1:]), 8.0]


def test_words_are_matched_by_position_when_the_service_splits_them_differently():
    vo = "Argentina won 2-0 — and Emi Martínez isnt done yet, not even close to done."
    spoken = [("Argentina", .1), ("won", .6), ("2", .9), ("0", 1.2), ("and", 1.8), ("Emmy", 2.0), ("Martinez", 2.4),
              ("isn't", 3.0), ("done", 3.3), ("yet", 3.6), ("not", 4.5), ("even", 4.8), ("close", 5.1), ("to", 5.4),
              ("done", 5.6)]
    start = {c.text.split()[0]: c.start_s for c in spoken_captions(vo, 6.5, spoken)}
    assert " ".join(c.text for c in spoken_captions(vo, 6.5, spoken)) == vo
    assert start == {"Argentina": 0.0, "and": 1.8, "yet,": 3.6}


@pytest.mark.parametrize("spoken", [[], [("something", 0.1), ("else", 0.5)]])
def test_without_usable_word_times_the_captions_share_the_beat(spoken):
    cues = spoken_captions(VO, 8.0, spoken)
    assert " ".join(c.text for c in cues) == VO
    assert cues[0].start_s == 0.0 and cues[-1].end_s == 8.0
    assert all(a.end_s == b.start_s for a, b in zip(cues, cues[1:]))


@pytest.mark.parametrize("vo", ["", "   ", "— …"])
def test_nothing_to_say_gives_no_captions(vo):
    assert spoken_captions(vo, 3.0, []) == []


def test_only_automatic_lines_are_replaced():
    assert is_automatic(VO, derive_on_screen(VO, max_items=5))
    long = "One. Two. Three. Four. Five. Six."
    assert is_automatic(long, derive_on_screen(long, max_items=3))
    assert not is_automatic(VO, ["8 ARMS, 3 HEARTS"])
    assert not is_automatic(VO, derive_on_screen(VO, max_items=5)[:1])  # the operator removed a line
    assert not is_automatic(VO, [])
    assert not is_automatic("", ["music only"])


def _captions(beats, paths, transcripts=None):
    return compositor._build_spoken_captions(beats, [8.0] * len(beats), paths, transcripts or [None] * len(beats))


def test_the_video_text_uses_the_word_times_and_keeps_the_operators_own_lines(tmp_path):
    vo_path = tmp_path / "a.mp3"
    words_path(vo_path).write_text(json.dumps(_spoken(VO)))
    beats = [{"vo_script": VO, "on_screen_text": ["MY OWN LINE"]},
             {"vo_script": VO, "on_screen_text": derive_on_screen(VO, max_items=5)}]
    spoken = _captions(beats, [vo_path, vo_path])
    assert spoken[0] == []
    text = compositor._build_text_filter(beats, [8.0, 8.0], None, "white", spoken)
    assert text.count("MY OWN LINE") == 1
    assert "texture in less than" in text
    second = spoken[1][1]
    assert f"between(t,{8 + second.start_s:.3f},{8 + second.end_s:.3f})" in text


def test_whisper_words_are_used_when_the_voice_file_has_no_word_times(tmp_path):
    words = [CaptionSegment(w, s, s + .3) for w, s in _spoken(VO)]
    beats = [{"vo_script": VO, "on_screen_text": derive_on_screen(VO)}]
    cues = _captions(beats, [tmp_path / "none.mp3"], [TranscriptResult(words=words, segments=[])])[0]
    assert cues == spoken_captions(VO, 8.0, _spoken(VO))


@pytest.mark.parametrize("content", [None, "not json", "[1, 2]", '{"a": 1}'])
def test_missing_or_broken_word_times_are_ignored(tmp_path, content):
    vo_path = tmp_path / "a.mp3"
    if content is not None:
        words_path(vo_path).write_text(content)
    assert load_words(vo_path) == []
    assert load_words(None) == []


def test_word_times_are_read_from_the_service_format(tmp_path):
    f = tmp_path / "m"
    f.write_text('{"type": "WordBoundary", "offset": 1000000, "duration": 5, "text": "Can"}\n'
                 '{"type": "SentenceBoundary", "offset": 1000000, "duration": 5, "text": "Can you"}\n')
    assert json.loads(_word_times(f)) == [["Can", 0.1]]


class _Speech:
    def __init__(self, text, voice, rate="+0%", boundary=None):
        assert boundary == "WordBoundary"

    async def save(self, audio, words):
        open(audio, "wb").write(b"new")
        open(words, "w").write('{"type": "WordBoundary", "offset": 1000000, "duration": 5, "text": "hello"}\n')


def test_an_old_voice_file_is_made_again_to_get_its_word_times(tmp_path, monkeypatch):
    pytest.importorskip("edge_tts")
    monkeypatch.setattr("edge_tts.Communicate", _Speech)
    out = EdgeTTSProvider(tmp_path).synthesize("hello")
    assert load_words(out) == [("hello", 0.1)]
    words_path(out).unlink()
    out.write_bytes(b"old")
    assert EdgeTTSProvider(tmp_path).synthesize("hello").read_bytes() == b"new"


def test_an_old_voice_file_still_works_when_the_service_is_down(tmp_path, monkeypatch):
    pytest.importorskip("edge_tts")
    monkeypatch.setattr("edge_tts.Communicate", _Speech)
    out = EdgeTTSProvider(tmp_path).synthesize("hello")
    words_path(out).unlink()

    class Down(_Speech):
        async def save(self, audio, words):
            raise OSError("no network")

    monkeypatch.setattr("edge_tts.Communicate", Down)
    assert EdgeTTSProvider(tmp_path).synthesize("hello") == out
    assert load_words(out) == [] and not list(tmp_path.glob("*.tmp"))
    with pytest.raises(OSError):
        EdgeTTSProvider(tmp_path).synthesize("never made before")


def test_a_worker_time_limit_is_never_swallowed(tmp_path, monkeypatch):
    pytest.importorskip("edge_tts")
    from celery.exceptions import SoftTimeLimitExceeded
    monkeypatch.setattr("edge_tts.Communicate", _Speech)
    out = EdgeTTSProvider(tmp_path).synthesize("hello")
    words_path(out).unlink()

    class Late(_Speech):
        async def save(self, audio, words):
            raise SoftTimeLimitExceeded()

    monkeypatch.setattr("edge_tts.Communicate", Late)
    with pytest.raises(SoftTimeLimitExceeded):
        EdgeTTSProvider(tmp_path).synthesize("hello")


@pytest.mark.parametrize("chosen, default, used", [
    (None, "en-IN-NeerjaNeural", "en-IN-NeerjaNeural"),
    ("en-US-GuyNeural", "en-IN-NeerjaNeural", "en-US-GuyNeural"),
    (None, "", "en-GB-RyanNeural"),
    (None, "nobody", "en-GB-RyanNeural"),
    ("en-IN-NeerjaNeural", "", "en-IN-NeerjaNeural"),
])
def test_edge_voice_is_the_default_for_reels_that_chose_none(tmp_path, monkeypatch, chosen, default, used):
    pytest.importorskip("edge_tts")
    monkeypatch.setattr("engine.render.tts.settings.tts_provider", "edge")
    monkeypatch.setattr("engine.render.tts.settings.edge_voice", default)
    assert get_tts_provider(tmp_path, voice=chosen).voice == used


@pytest.mark.parametrize("vo, first", [
    ("Dr. Rao has a pet octopus.", ["Dr.", "Rao", "has", "a", "pet", "octopus."]),
    ("See e.g. the reef.", ["See", "e.g.", "the", "reef."]),
    ("No. It is not.", ["No."]),
])
def test_a_short_title_does_not_end_a_sentence(vo, first):
    assert split_captions(vo)[0] == first


def test_a_wide_line_is_made_smaller_so_that_it_fits_the_frame():
    if not compositor._ffmpeg_font():
        pytest.skip("no font on this machine")
    from PIL import ImageFont

    # Grown against the font this machine actually has, not a line that happens to overflow DejaVu
    # Bold: on a narrower system font ("THE BIGGEST MAMMOTH WALKED" in Helvetica) the line already
    # fits at full size, so the test asserted a shrink that correctly never happened and failed for
    # a reason that had nothing to do with the code.
    full = ImageFont.truetype(compositor._ffmpeg_font(), compositor._FONT_SIZE)
    wide = "THE BIGGEST MAMMOTH"
    while full.getlength(wide) <= compositor.TARGET_W:
        wide += " WALKED FAR"
    size = compositor._fit_font_size(wide)
    assert ImageFont.truetype(compositor._ffmpeg_font(), size).getlength(wide) <= compositor.TARGET_W
    assert size < compositor._FONT_SIZE
    assert compositor._fit_font_size("short line") == compositor._FONT_SIZE
    text = compositor._build_text_filter([{"on_screen_text": [wide]}], [2.0])
    assert f":fontsize={size}:" in text


def test_a_rendered_video_and_its_subtitle_file_use_the_word_times(tmp_path, monkeypatch):
    """Through composite_cut() itself, with a real ffmpeg render."""
    import shutil
    if not shutil.which("ffmpeg"):
        pytest.skip("needs ffmpeg")
    import numpy as np
    import soundfile as sf
    for name in ("TARGET_W", "TARGET_H", "_FONT_SIZE", "_TEXT_Y"):
        monkeypatch.setattr(compositor, name, getattr(compositor, name) // 4)
    vo_path = tmp_path / "a.wav"
    sf.write(str(vo_path), np.zeros(24000 * 2, dtype=np.float32), 24000)
    words_path(vo_path).write_text(json.dumps([["One", .1], ["fish", .3], ["Two", 1.25], ["fish", 1.5]]))
    beat = {"duration_s": 2.0, "vo_script": "One fish. Two fish.", "on_screen_text": ["One fish", "Two fish"]}
    filters = []
    build = compositor._build_text_filter
    monkeypatch.setattr(compositor, "_build_text_filter", lambda *a, **k: filters.append(build(*a, **k)) or filters[-1])
    _, _, srt = compositor.composite_cut([beat, beat], [[None], [None]], [vo_path, vo_path],
                                         tmp_path / "o.mp4", tmp_path / "t.jpg")
    assert "between(t,1.250,2.000)" in filters[0] and "between(t,3.250,4.000)" in filters[0]
    assert "00:00:01,250 --> 00:00:02,000\nTwo fish." in srt.read_text()
    assert "00:00:03,250 --> 00:00:04,000\nTwo fish." in srt.read_text()


def test_a_word_the_service_splits_starts_with_its_first_part():
    cues = spoken_captions("They won. 2-0 was fair.", 4.0, [("They", .1), ("won", .4), ("2", 1.5), ("0", 1.9), ("was", 2.3), ("fair", 2.6)])
    assert [c.start_s for c in cues] == [0.0, 1.5]
