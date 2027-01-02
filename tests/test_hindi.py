"""Reels in Hindi: a voice that says the words, letters that are drawn, and AI models that answer in Hindi."""
import json
import logging
import os
import subprocess
from pathlib import Path
from unittest.mock import MagicMock, patch

import pytest
from PIL import Image

from engine.generation.beat_enrichment import _enrich_with_insight
from engine.generation.context_enricher import llm_enrich
from engine.generation.guide_schema import MasterGuide
from engine.generation.hook_variants import build_hook_variant_messages
from engine.generation.llm_judge import Judgement, build_judge_messages
from engine.generation.prompt import build_messages, build_visuals_messages
from engine.generation.script_parser import BeatStub, derive_on_screen, parse
from engine.hindi import PICTURES_IN_ENGLISH, WRITE_IN_HINDI, guide_is_hindi, has_hindi, is_hindi
from engine.render import compositor
from engine.render.spoken_captions import is_automatic, spoken_captions, split_captions
from engine.render.tts import EdgeTTSProvider, KokoroProvider, _normalize_for_tts, get_tts_provider
from tests.test_generate_task import _generation_context, _reel, _valid_guide_raw
from tests.test_structured_niche import _run, _UselessLLM
from worker.tasks import generate
from worker.tasks.generate import _combined_score, _generate_caption_hashtags, _run_standard_path_attempts

VO = "हर महीने SIP में ₹500 डालिए। छोटी रकम भी बड़ी बन सकती है, लेकिन रुकिए मत!"
TOPIC = "पैसे बचाने के आसान तरीके। हर महीने थोड़ा पैसा अलग रखिए।"


def _text(messages):
    return "\n".join(m["content"] for m in messages)


def _guide(lines=("क्या पैसा घट रहा है?", VO, "आज ही शुरू कीजिए।"), shown=None):
    raw = json.loads(_valid_guide_raw())
    for beat, line in zip(raw["cuts"][0]["beats"], lines):
        beat["vo_script"] = line
        beat["on_screen_text"] = shown or [line]
    return json.dumps(raw)


# ── what counts as Hindi ─────────────────────────────────────────────────────

@pytest.mark.parametrize("text,any_hindi,mostly", [
    (VO, True, True),
    ("The word नमस्ते means hello in Hindi.", True, False),
    ("HOOK\n[Visual: an empty wallet on a wooden table]\nक्या आपकी बचत हर साल घट रही है?", True, True),
    ("[Visual: a long and careful look at an old wooden table with an empty wallet on it] पैसा घट रहा है।", True, True),
    ("SIP और mutual fund में invest करना best है", True, True),
    ("Visual: a long and careful look at an old wooden table with an empty wallet on it\nपैसा घट रहा है।", True, True),
    ("(Visual: a long look at an old wooden table with an empty wallet) पैसा घट रहा है।", True, True),
    ("Her grandmother used to say यह भी when she wanted one more story before going to bed.", True, False),
    ("What does नमस्ते mean?", True, False),
    ("5 Hindi words to learn: पानी, खाना, घर, दोस्त, किताब", True, False),
    ("How to use ने and को in Hindi", True, False),
    ("दर महिन्याला थोडे पैसे बाजूला ठेवा आणि बचत करा.", True, False),       # Marathi
    ("हरेक महिना थोरै पैसा बचाउनुहोस् र लगानी गर्नुहोस्।", True, False),   # Nepali
    ("रुकिए मत!", True, True),
    ("paise bachao", False, False),
    ("It ends here।", True, False), ("₹५,०००", True, False),     # to be drawn with the Hindi font, but no Hindi text
    ("", False, False), (None, False, False),
])
def test_what_counts_as_hindi(text, any_hindi, mostly):
    assert (has_hindi(text), is_hindi(text)) == (any_hindi, mostly)


@pytest.mark.parametrize("topic", [
    "भारत का सबसे अमीर आदमी", "चाय पीने का सही तरीका", "बचत की आदत कैसे डालें", "EMI का जाल: कैसे बचें", "दिवाली", "बचत योजना 2026",
    "सुबह जल्दी उठने के फायदे", "SIP या FD: कौन बेहतर?", "दुनिया की सबसे छोटी चिड़िया", "पैसे बचाने वाले पाँच आसान तरीके", "शेर अकेला नहीं सोता",
    "Credit card लेने से पहले यह जान लीजिए", "ISRO ने चाँद पर इतिहास रचा", "मोबाइल की लत छोड़िए", "WhatsApp वाले fraud से बचिए", "छ: महीने में 1 लाख कैसे बचाएं",
    "Top 5 सरकारी योजनाएं", "Diwali सफाई टिप्स", "UPI fraud: सावधान!", "AI आपकी नौकरी खा जाएगा?", "iPhone खरीदना चाहिए?",
    "Morning routine जो ज़िंदगी बदल दे", "र. के. शर्मा ने किताब लिखी है।"])
def test_ordinary_topics_in_hindi(topic):
    assert is_hindi(topic)


@pytest.mark.parametrize("topic", ["पैसे कसे वाचवायचे", "भारतातील सर्वात श्रीमंत माणूस कोण आहे", "पैसा कसरी बचाउने"])
def test_topics_in_marathi_and_nepali(topic):
    assert not is_hindi(topic)


def test_a_silent_guide_counts_by_what_it_shows():
    raw = json.loads(_guide(lines=("", "", ""), shown=["पैसे बचाइए"]))
    assert guide_is_hindi(MasterGuide(**raw))
    spoken = json.loads(_guide(lines=("Is money shrinking?", "It is.", "Start now."), shown=["पैसे बचाइए"]))
    assert not guide_is_hindi(MasterGuide(**spoken))    # the lines on screen will be made from the speech
    assert not guide_is_hindi(MasterGuide(**json.loads(_valid_guide_raw())))


# ── the voice ────────────────────────────────────────────────────────────────

def test_vowel_signs_reach_the_voice_and_accents_do_not():
    assert _normalize_for_tts("पैसे ज़रूरी हैं। Martínez isnt ready") == "पैसे ज़रूरी हैं। Martinez isn't ready"
    assert _normalize_for_tts("love \u2764\ufe0f") == "love \u2764"
    assert _normalize_for_tts("EMI की किस्त, Emi Martínez") == "EMI की किस्त, Emmy Martinez"


@pytest.mark.parametrize("chosen,default,text,used", [
    ("en-IN-NeerjaNeural", "", VO, "hi-IN-SwaraNeural"),
    ("en-US-GuyNeural", "", VO, "hi-IN-MadhurNeural"),
    (None, "", VO, "hi-IN-MadhurNeural"),
    (None, "en-IN-NeerjaNeural", VO, "hi-IN-SwaraNeural"),
    (None, "", "The word नमस्ते means hello.", "hi-IN-MadhurNeural"),   # an English voice would leave it out
    ("hi-IN-SwaraNeural", "", VO, "hi-IN-SwaraNeural"),
    ("hi-IN-SwaraNeural", "", "paise bachao", "hi-IN-SwaraNeural"),
    ("en-IN-NeerjaNeural", "", "Save money.", "en-IN-NeerjaNeural"),
])
def test_hindi_words_get_a_hindi_voice(tmp_path, monkeypatch, chosen, default, text, used):
    monkeypatch.setattr("engine.render.tts.settings.tts_provider", "edge")
    monkeypatch.setattr("engine.render.tts.settings.edge_voice", default)
    assert get_tts_provider(tmp_path, voice=chosen, text=text).voice == used


def test_kokoro_speaks_english_only(tmp_path, monkeypatch, caplog):
    monkeypatch.setattr("engine.render.tts.settings.tts_provider", "kokoro")
    monkeypatch.setitem(__import__("sys").modules, "kokoro", MagicMock())
    assert isinstance(get_tts_provider(tmp_path, text="Save money."), KokoroProvider)
    with caplog.at_level(logging.WARNING):
        assert isinstance(get_tts_provider(tmp_path, text=VO), EdgeTTSProvider)
    assert "English only" in caplog.text


# ── captions ─────────────────────────────────────────────────────────────────

def test_the_hindi_full_stop_ends_a_sentence():
    assert derive_on_screen(VO) == ["हर महीने SIP में ₹500 डालिए", "छोटी रकम भी बड़ी बन सकती है,"]
    assert is_automatic(VO, derive_on_screen(VO))
    assert split_captions("पैसा घटता है। रुकिए मत!") == [["पैसा", "घटता", "है।"], ["रुकिए", "मत!"]]
    assert split_captions("पैसा घटता है।रुकिए मत!") == [["पैसा", "घटता", "है।"], ["रुकिए", "मत!"]]
    assert split_captions("Rs. 500, रु. 500 डॉ. राम") == [["Rs.", "500,", "रु.", "500", "डॉ.", "राम"]]
    assert compositor._split_vo_sentences("एक। दो॥ तीन") == ["एक", "दो", "तीन"]
    beats = parse("पहला वाक्य यह है। दूसरा वाक्य यह है। तीसरा वाक्य यह है।", own_script=True)
    tight = parse("पहला वाक्य यह है।दूसरा वाक्य यह है।तीसरा वाक्य यह है।", own_script=True)
    assert [b.vo_script for b in tight] == [b.vo_script for b in beats]
    short = parse("डॉ. शर्मा ने रु. 500 दिए। दूसरा वाक्य यह है। तीसरा वाक्य यह है।", own_script=True)
    assert short[0].vo_script == "डॉ. शर्मा ने रु. 500 दिए।"
    assert [b.vo_script for b in beats] == ["पहला वाक्य यह है।", "दूसरा वाक्य यह है।", "तीसरा वाक्य यह है।"]


def test_captions_start_on_the_words_that_the_hindi_voice_reports():
    # as Swara really reported it, for "पैसे बचाना आसान है। हर महीने SIP में 500 रुपये डालिए।"
    spoken = [("पैसे", .1), ("बचाना", .64), ("आसान", 1.25), ("है", 1.66), ("हर", 2.84), ("महीने", 3.17), ("SIP", 3.59),
              ("में", 3.88), ("500", 4.05), ("रुपये", 4.64), ("डालिए", 5.03)]
    cues = spoken_captions("पैसे बचाना आसान है। हर महीने SIP में 500 रुपये डालिए।", 6.0, spoken)
    assert [(c.text, c.start_s) for c in cues] == [
        ("पैसे बचाना आसान है।", 0.0), ("हर महीने SIP में 500", 2.84), ("रुपये डालिए।", 4.64)]


def _filter(line, out: Path, color="white"):
    return compositor._build_text_filter([{"on_screen_text": [line], "vo_script": ""}], [2.0], text_color=color, ass_path=out)


def test_only_lines_with_hindi_take_the_other_way(tmp_path):
    font = _hindi_font()
    out = tmp_path / "x.ass"
    beats = [{"on_screen_text": ["SIP 500"], "vo_script": ""}, {"on_screen_text": ["SIP में ₹500"], "vo_script": ""}]
    shown = compositor._build_text_filter(beats, [2.0, 61.5], text_color="orange", ass_path=out)
    english, _, hindi = shown.partition(",ass=")
    assert english == compositor._build_text_filter(beats[:1], [2.0]) .replace("fontcolor=white", "fontcolor=orange")
    assert hindi == f"filename='{out}':fontsdir='{Path(font).parent}'"
    written = out.read_text(encoding="utf-8")
    assert written.count("Dialogue:") == 1 and "0:00:02.00,0:01:03.50,line" in written and written.endswith("SIP में ₹500\n")
    assert "&H0000A5FF,&H0000A5FF,&H0000A5FF" in written       # orange, as blue-green-red


def test_no_word_of_a_line_is_a_command(tmp_path):
    _filter(r"{\pos(1,1)}कि \N दो" + "\nतीन", tmp_path / "x.ass")
    event = (tmp_path / "x.ass").read_text(encoding="utf-8").strip().splitlines()[-1]
    assert event.endswith("}\\{\\\u2060pos(1,1)}कि \\\u2060N दो तीन")


def test_a_computer_that_cannot_draw_hindi_says_so_before_the_work(monkeypatch):
    monkeypatch.setattr(compositor, "_HINDI_FONT_CANDIDATES", [])
    compositor.require_letters("English needs nothing new")
    with pytest.raises(ValueError, match="no font for Hindi letters"):
        compositor.require_letters(VO)
    monkeypatch.setattr(compositor, "_HINDI_FONT_CANDIDATES", [__file__])
    monkeypatch.setattr(compositor, "_ffmpeg_has_libass", lambda: False)
    with pytest.raises(ValueError, match="without libass"):
        compositor.require_letters(VO)


def _hindi_font():
    font = compositor._ffmpeg_font("क")
    if not font:
        assert not os.environ.get("CI"), "fonts-lohit-deva is not installed in CI"
        pytest.skip("needs fonts-lohit-deva")
    return font


def _ink(line: str, folder: Path, color="white"):
    """What the real filter draws of a line, and where."""
    folder.mkdir(exist_ok=True)
    subprocess.run(["ffmpeg", "-v", "error", "-y", "-f", "lavfi", "-i", "color=c=black:s=1080x1920:d=1", "-vf",
                    _filter(line, folder / "x.ass", color), "-frames:v", "1", str(folder / "x.png")], check=True)
    image = Image.open(folder / "x.png").convert("RGB")
    return image, image.convert("L").point(lambda v: 255 if v > 128 else 0).getbbox()


def test_real_ffmpeg_draws_and_joins_the_letters(tmp_path):
    """Two versions of ffmpeg in three get this wrong with drawtext, so it is measured, not assumed."""
    _hindi_font()
    compositor.require_letters("क्ष")
    image, (left, top, right, bottom) = _ink("क्ष", tmp_path / "it's: a", "yellow")     # also as a folder's name
    assert abs((top + bottom) / 2 - 1920 * compositor.TEXT_Y_CENTER) < 40 and abs((left + right) / 2 - 540) < 8
    assert max(image.getcolors(1 << 24))[1] == (0, 0, 0) and any(
        r > 230 and g > 230 and b < 40 for _, (r, g, b) in image.getcolors(1 << 24))
    # joined, the two letters are one sign; not joined, they stand side by side as in "कष"
    apart = _ink("कष", tmp_path / "b")[1]
    assert right - left < 0.8 * (apart[2] - apart[0])


@pytest.mark.parametrize("head,tail", [("SIP ", "में निवेश कीजिए"), ("Credit card ", "की किस्त"), ("₹500 SIP-", "वाला"),
                                       ("don't ", "रुकिए मत"), ("Wait। SIP ", "में निवेश कि")])
def test_a_line_that_starts_in_english_is_joined_as_well(tmp_path, head, tail):
    _hindi_font()
    mixed, box = _ink(head + tail, tmp_path / "a")
    alone, only = _ink(tail, tmp_path / "b")
    width = only[2] - only[0]

    def black_and_white(image, area):
        return image.convert("L").point(lambda v: 255 if v > 128 else 0).crop(area).tobytes()

    ours = black_and_white(mixed, (box[2] - width, only[1], box[2], only[3]))
    differing = sum(a != b for a, b in zip(ours, black_and_white(alone, only), strict=True))
    assert differing < 0.05 * len(ours)                              # loose letters differ in about a third
    assert abs((box[0] + box[2]) / 2 - 540) < 8
    assert box[2] - box[0] > width + 60                              # the English part is there, before it


def test_a_long_line_is_made_to_fit(tmp_path):
    _hindi_font()
    _, (left, _, right, _) = _ink("MUTUAL FUND और शेयर बाज़ार में लंबे समय का निवेश कीजिए", tmp_path / "a")
    assert 20 <= left and right <= 1060


def test_the_font_has_every_letter_of_a_mixed_line():
    from PIL import ImageFont
    font = ImageFont.truetype(_hindi_font(), 60)
    missing = font.getmask("\uffff").getbbox(), bytes(font.getmask("\uffff"))
    for ch in "कखगघचछजझटठडढणतथदधनपफबभमयरलवशषसहअआइईउऊएऐओऔऋॐ०१२३।॥" "AZaz09₹$%&?!.,:;-–—’“”()":
        assert (font.getmask(ch).getbbox(), bytes(font.getmask(ch))) != missing, ch


# ── what the AI models are told ──────────────────────────────────────────────

def _said_to(call):
    llm = _UselessLLM()
    call(llm)
    return llm.prompts[0]


PROMPTS = {
    "script": lambda t: _text(build_messages(t, "money", ["youtube_shorts"], "voiceover", {"youtube_shorts": 45.0})),
    "hooks": lambda t: _text(build_hook_variant_messages(t, t, "money")),
    "caption": lambda t: _said_to(lambda llm: _generate_caption_hashtags([t], "money", llm)),
    "topic": lambda t: _said_to(lambda llm: llm_enrich(t, "money", llm)),
}


@pytest.mark.parametrize("name", PROMPTS)
def test_every_writing_model_is_told_to_write_hindi_only_for_hindi(name):
    assert WRITE_IN_HINDI in PROMPTS[name](TOPIC)
    for english in ("Easy ways to save money.", "The word नमस्ते means hello in Hindi, and it is old."):
        assert "Hindi in Devanagari" not in PROMPTS[name](english)


def _visuals(vo):
    return _text(build_visuals_messages([{"index": 0, "beat_type": "body", "duration_s": 3.0, "vo_script": vo}], "money"))


def test_pictures_are_described_in_english():
    assert PICTURES_IN_ENGLISH in PROMPTS["script"](TOPIC)
    assert PICTURES_IN_ENGLISH in _visuals(VO) and PICTURES_IN_ENGLISH not in _visuals("Save money.")


def test_the_judge_knows_that_hindi_is_meant():
    assert "in Hindi on purpose" in _text(build_judge_messages(TOPIC, MasterGuide(**json.loads(_guide()))))
    assert "Hindi" not in _text(build_judge_messages("a topic", MasterGuide(**json.loads(_valid_guide_raw()))))


def test_a_topic_that_comes_back_in_english_is_not_used():
    llm = MagicMock()
    llm.complete.return_value = "Easy ways to save money."
    assert llm_enrich(TOPIC, "money", llm) is None
    assert llm_enrich("Save money", "money", llm) == "Easy ways to save money."
    llm.complete.return_value = TOPIC + " लेकिन क्यों?"
    assert llm_enrich(TOPIC, "money", llm) == TOPIC + " लेकिन क्यों?"


# ── scoring and the steps that know English words only ───────────────────────

def _judged(score, guide, rule):
    with patch.object(generate, "get_enrichment_provider"), \
            patch.object(generate, "judge", return_value=Judgement(score, ["Shareability: dry"], None)) as judge:
        return _combined_score(rule, ["no English word"], MasterGuide(**json.loads(guide)), TOPIC), judge.called


def test_the_judge_alone_scores_a_hindi_script():
    assert _judged(90, _guide(), rule=20) == ((90, ["Shareability: dry"], []), True)
    assert _judged(90, _valid_guide_raw(), rule=20) == ((20, ["no English word"], []), False)
    assert _judged(90, _valid_guide_raw(), rule=60)[0][0] == 78


def _attempts(answers, topic=TOPIC, scored=90):
    reel = _reel()
    reel.context = topic
    llm = MagicMock()
    llm.complete.side_effect = answers
    ctx = _generation_context(reel, MagicMock(), llm=llm, active_notes=["my note"])
    with patch.object(generate, "metered_call", side_effect=lambda _db, _id, stage, model, call, **_k:
                      call(MagicMock(complete=model.complete, detail={})) if stage == "generate" else None), \
            patch.object(generate, "enforce_budget"), patch.object(generate, "heartbeat"), \
            patch.object(generate, "get_enrichment_provider"), patch.object(generate, "_maybe_regenerate_caption_hashtags"), \
            patch.object(generate, "_combined_score", return_value=(scored, [], [])):
        result = _run_standard_path_attempts(ctx, None)
    return result, [_text(c.args[0]) for c in llm.complete.call_args_list], ctx.job.meta


def test_an_english_script_for_a_hindi_topic_is_asked_for_again():
    result, asked, _ = _attempts([_valid_guide_raw(), _guide()])
    assert guide_is_hindi(result.guide) and len(asked) == 2
    assert "The script was not in Hindi" in asked[1] and "my note" in asked[1]


def test_three_english_scripts_for_a_hindi_topic_are_no_reel():
    result, asked, _ = _attempts([_valid_guide_raw()] * 3)
    assert result.guide is None and "your text is in Hindi" in str(result.exc) and len(asked) == 3


def test_an_english_topic_is_not_checked_for_hindi():
    result, asked, _ = _attempts([_valid_guide_raw()], topic="Save money")
    assert result.guide is not None and len(asked) == 1


def test_a_weak_hindi_script_was_judged_all_the_same():
    """Its rule score is low, which for an English script means that the judge was never asked."""
    result, _, meta = _attempts([_guide()] * 3, scored=40)
    assert result.guide is not None and "floors_unmeasured" not in meta


def test_nothing_is_added_to_a_hindi_script():
    stub = BeatStub(index=0, beat_type="body", section="", player="Warren Buffett", vo_script=VO, duration_s=4.0)
    llm = MagicMock()
    line = BeatStub(index=1, beat_type="body", section="", player="Warren Buffett", vo_script="SIP रोकिए मत", duration_s=4.0)
    _enrich_with_insight([stub, line], TOPIC, llm, "money")
    assert stub.vo_script == VO and not llm.complete.called
    beats = [BeatStub(index=i, beat_type=t, section="", player="", vo_script=VO, duration_s=4.0)
             for i, t in enumerate(("hook", "body", "cta"))]
    with patch("tests.test_structured_niche._stubs", return_value=beats), \
            patch.object(generate, "_make_conflict_stub") as conflict:
        guide, _ = _run("money", text=TOPIC)
    assert not conflict.called and len(guide.cuts[0].beats) == 3
    assert is_hindi(guide.cuts[0].caption)        # the model gave none


def test_a_picture_note_in_hindi_is_put_into_english_by_the_model():
    beats = [BeatStub(index=i, beat_type=t, section="", player="", vo_script=VO, duration_s=4.0, visual=v)
             for i, (t, v) in enumerate((("hook", "खाली बटुआ मेज़ पर"), ("body", "a red kite"), ("cta", "")))]
    llm = MagicMock()
    llm.complete.return_value = json.dumps([{"index": i, "visual_direction": "empty wallet on wooden table"} for i in range(3)])
    with patch("tests.test_structured_niche._stubs", return_value=beats):
        guide, _ = _run("money", llm=llm, text=TOPIC)
    assert [b.visual_direction for b in guide.cuts[0].beats] == [
        "empty wallet on wooden table", "a red kite", "empty wallet on wooden table"]
    asked = [t for t in (_text(c.args[0]) for c in llm.complete.call_args_list) if "BEAT 0" in t][0]
    assert "say it in English): खाली बटुआ मेज़ पर" in asked and asked.count("say it in English") == 1


@pytest.mark.parametrize("raw,answer,kept", [
    (_guide(), Judgement(50, ["LLM judge unavailable (neutral score applied): down"], None), True),
    (_guide(), Judgement(50, ["Shareability: dry"], {"shareability": 2}), False),
    (_valid_guide_raw(), Judgement(50, ["LLM judge unavailable (neutral score applied): down"], None), False),
])
def test_without_a_judge_a_hindi_script_is_kept(raw, answer, kept):
    reel = _reel()
    reel.context = TOPIC
    ctx = _generation_context(reel, MagicMock())
    with patch.object(generate, "_generate_from_structured_script", return_value=MasterGuide(**json.loads(raw))), \
            patch.object(generate, "heartbeat"), patch.object(generate, "score_guide", return_value=(60, [])), \
            patch.object(generate, "get_enrichment_provider"), patch.object(generate, "metered_call", return_value=answer):
        result = generate._try_structured_path(ctx, [])
    assert (result.guide is not None) is kept


# ── the render ───────────────────────────────────────────────────────────────

@pytest.mark.parametrize("mode,said", [("voiceover", True), ("music_only", False)])
def test_the_render_looks_at_what_is_said_and_shown(mode, said):
    from tests.test_render_task import _FAKE_SRT_PATH, _cut, _job
    from tests.test_render_task import _reel as render_reel
    from worker.tasks.render import render_cut
    from api import models

    job, cut, reel = _job(), _cut(), render_reel()
    reel.voiceover_mode = mode
    cut.guide = {**cut.guide, "beats": [{**b, "vo_script": VO, "on_screen_text": ["रुकिए मत"]} for b in cut.guide["beats"]]}
    db = MagicMock()
    db.get.side_effect = lambda model, _id: {models.Job: job, models.Cut: cut}.get(model, reel)
    module = "worker.tasks.render."
    with patch("worker.tasks.common.SessionLocal", return_value=db), patch(module + "get_asset_sourcer"), \
            patch(module + "get_wiki_sourcer"), patch(module + "get_hf_sourcer"), patch(module + "get_hf_video_sourcer"), \
            patch(module + "get_tts_provider") as voice, patch(module + "require_letters") as letters, \
            patch(module + "resolve_or_reuse", return_value=[(MagicMock(), None)]), patch(module + "record_stage"), \
            patch(module + "composite_cut", return_value=(18.0, ["thumb.jpg"], _FAKE_SRT_PATH)):
        render_cut(1)
    assert has_hindi(voice.call_args.kwargs["text"]) is said
    assert "रुकिए मत" in letters.call_args.args[0]


def test_the_form_offers_the_hindi_voices():
    from fastapi.testclient import TestClient
    from api.main import app
    page = TestClient(app).get("/").text
    assert 'value="hi-IN-SwaraNeural"' in page and "Hindi works too" in page
