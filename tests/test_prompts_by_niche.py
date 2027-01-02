"""The instructions to the AI models follow the niche: football wording for football only."""
import hashlib
import re
from unittest.mock import MagicMock, patch

import pytest

from engine.generation.beat_enrichment import _enrich_batch, _make_conflict_stub
from engine.generation.guide_schema import MasterGuide, PlatformGuide
from engine.generation.llm_judge import build_judge_messages
from engine.generation.evaluator import score_guide
from engine.generation.niche import about_niche
from engine.generation.prompt import build_messages, build_visuals_messages
from engine.generation.script_parser import BeatStub
from tests.test_generate_task import _generation_context, _reel, _valid_guide_raw
from tests.test_structured_niche import _run, _UselessLLM
from worker.tasks.generate import _generate_caption_hashtags, _run_standard_path_attempts

SPORT = re.compile(
    r"football|soccer|player\b(?!\")|squad|tactical(?!_sentence)|\bsports?\b|goalkeeper|penalt|messi|argentin"
    r"|defen|midfield|scoreline|tournament|\bmatches\b|trophy|stadium", re.IGNORECASE)


def _text(messages):
    return "\n".join(m["content"] for m in messages)


def _script(niche):
    return _text(build_messages("a topic", niche, ["youtube_shorts"], "voiceover", {"youtube_shorts": 45.0}))


def _visuals(niche):
    return _text(build_visuals_messages(
        [{"index": 0, "beat_type": "body", "duration_s": 3.0, "vo_script": "She waits.", "player": "Ann Lee"}], niche))


def _judge(niche):
    beats = [{"index": i, "type": t, "duration_s": 3.0, "visual_direction": "a desk", "on_screen_text": ["a"],
              "vo_script": "Hello.", "music_cue": None, "transition": "cut"} for i, t in enumerate(("hook", "body", "cta"))]
    cut = PlatformGuide(platform="youtube_shorts", target_length_s=45.0, beats=beats, caption="c", hashtags=["a"] * 15)
    return _text(build_judge_messages("a topic", MasterGuide(title="t", niche=niche, cuts=[cut])))


def _said_to(call):
    llm = _UselessLLM()
    call(llm)
    return llm.prompts[0]


def _conflict(niche):
    return _said_to(lambda llm: _make_conflict_stub("a topic", llm, 1, niche))


def _insight(niche):
    beat = BeatStub(index=0, beat_type="body", section="S", player="Ann Lee", vo_script="She waits.",
                    duration_s=3.0, on_screen_text=[])
    return _said_to(lambda llm: _enrich_batch([beat], "a topic", llm, niche))


def _caption(niche):
    return _said_to(lambda llm: _generate_caption_hashtags(["She waits."], niche, llm))


def _weak(niche, lines, pictures):
    beats = [{"index": i, "type": "hook" if i == 0 else "cta" if i == len(lines) - 1 else "body", "duration_s": 5.0,
              "visual_direction": picture, "on_screen_text": ["a"], "vo_script": line, "music_cue": None,
              "transition": "cut"} for i, (line, picture) in enumerate(zip(lines, pictures))]
    cut = PlatformGuide(platform="youtube_shorts", target_length_s=45.0, beats=beats, caption="c", hashtags=["a"] * 5)
    return score_guide("Ann Lee made a plan in 2022. It was hard work for many people there.",
                       MasterGuide(title="t", niche=niche, cuts=[cut]), 45)


WEAK = [
    (["The plan was made by Ann Lee in a room.", "He is known for his work. It was a very good thing.",
      "Ann Lee was there and it was good because of pride.", "Subscribe."],
     ["nice thing", "show footage", "goal strike skill", "goal"]),
    (["Is Ann Lee the best?", "It is pride and glory. Her legacy, her dream. She runs.", "The thing is a thing.", "Goodbye all."],
     ["goal one two", "goal strike four five", "goal volley", "goal header"]),
    (["Nothing here.", "Plain words only.", "Plain words only again.", "The end."], ["x", "y", "z", "w"]),
    (["Is it 3 times better?", "Pride, 30 percent more than before, because she waited.",
      "She has 40 percent because she is faster than them.", "Ok."],
     ["a b c d e", "a stadium crowd", "a b", "c"]),
]


def _corrections(niche):
    """What a script that scored too low is told to fix."""
    return "\n".join(i for lines, pictures in WEAK for i in _weak(niche, lines, pictures)[1]
                     if not i.startswith("Score breakdown"))


ALL = [_script, _visuals, _judge, _conflict, _insight, _caption, _corrections]


@pytest.mark.parametrize("niche", ["personal finance", "cricket", "{odd} niche", "general", ""])
@pytest.mark.parametrize("prompt", ALL)
def test_no_football_wording_for_another_niche(prompt, niche):
    text = prompt(niche)
    assert SPORT.findall(text) == []
    assert not re.search(r"\{(?!\w* ?\"|\"|odd)[a-z_]+\}", text)        # no placeholder left
    assert "about general" not in text


@pytest.mark.parametrize("prompt, words", [
    (_script, ["Emiliano Martinez saving a penalty kick", "Lionel Messi dribbling past defenders",
               "MIDFIELD: The engine.", "Was this the greatest final?", "(legacy, history, final, glory, collapse)"]),
    (_visuals, ["PLAYER: Ann Lee", "Player beats: ALWAYS", "Lionel Messi through-ball key pass", "specific players, actions"]),
    (_judge, ["sports video scripts.", "wrong positions", "tactical/positional insight", "Messi makes football look unfair"]),
    (_conflict, ["a sports video.", "for this squad", "Do not introduce matches, tournaments, scorelines, or players"]),
    (_insight, ["football tactical analyst", "Do not introduce matches, tournaments, scorelines, or players"]),
    (_caption, ["sports short-form videos."]),
])
@pytest.mark.parametrize("niche", ["football", "Premier League football"])
def test_football_keeps_its_wording(prompt, words, niche):
    text = prompt(niche)
    assert [w for w in words if w not in text] == []


# The football wording is what the limits were measured with. If one changes on purpose, say so in
# docs/evaluation.md and put the new value here.
@pytest.mark.parametrize("prompt, expected", [
    (_script, "5ab967de562094d3"),
    (_visuals, "177541f7922ba288"),
    (_judge, "97a5545b39dc98cb"),
    (_conflict, "9875676ad5aa98f5"),
    (_insight, "5e1e80682d546f00"),
    (_caption, "7344c88bd910840c"),
    (_corrections, "8bc936661bf4236e"),
])
def test_the_football_instructions_are_unchanged(prompt, expected):
    assert hashlib.sha256(prompt("football").encode()).hexdigest()[:16] == expected


@pytest.mark.parametrize("prompt", [_script, _visuals, _judge, _conflict, _insight, _caption])
def test_another_niche_is_named(prompt):
    assert "beekeeping" in prompt("beekeeping")


def test_every_correction_for_another_niche_was_looked_at():
    text = _corrections("beekeeping")
    for words in ("Bees dance", "specific observation", "named people", "place or object", "glass jar", "doubt, risk",
                  "pride, belief", "spread feeling", "close-ups, wide", "Would you try", "would you try",
                  "your evening", "phone listening"):
        assert words in text, words


@pytest.mark.parametrize("lines, pictures", WEAK)
def test_the_wording_of_the_corrections_changes_no_score(lines, pictures):
    with patch("engine.generation.evaluator._ANY_ADVICE", dict.fromkeys(
            ("insight", "observation", "named", "clip", "specific", "emotion", "positive", "spread", "variety", "ask",
             "ask_short", "direct", "callback"), "-")):
        bare = _weak("beekeeping", lines, pictures)
    assert bare[0] == _weak("beekeeping", lines, pictures)[0]


@pytest.mark.parametrize("given, expected", [("history", "history"), (None, "general"), ("", "general")])
def test_every_step_after_the_script_gets_the_same_niche(given, expected):
    """The model's own "niche" is not believed: here it names another topic than the reel."""
    reel, seen, llm = _reel(), [], MagicMock()
    reel.niche = given
    llm.complete.return_value = _valid_guide_raw().replace('"football"', '"personal finance"')
    assert "personal finance" in llm.complete.return_value
    with (
        patch("engine.observability.paid_call_count", return_value=0),
        patch("worker.tasks.generate._enrich_standard_path_guide", side_effect=lambda guide, *a: seen.append(guide.niche)),
        patch("worker.tasks.generate.score_guide", side_effect=lambda c, guide, *a: seen.append(guide.niche) or (90, [])),
        patch("worker.tasks.generate._combined_score", side_effect=lambda s, i, guide, *a, **k: seen.append(guide.niche) or (90, [], [])),
        patch("worker.tasks.generate._maybe_regenerate_caption_hashtags"),
    ):
        _run_standard_path_attempts(_generation_context(reel, MagicMock(), active_notes=[], llm=llm), stubs=None)
    assert seen == [expected] * 3
    assert f"NICHE: {expected}\n" in llm.complete.call_args.args[0][1]["content"]


@pytest.mark.parametrize("text, expected", [("The goalkeeper and the midfield", "football"), ("Bees", "general")])
def test_the_text_of_the_reel_decides_when_no_niche_was_typed(text, expected):
    reel = _reel()
    reel.niche = None
    ctx = _generation_context(reel, MagicMock(), active_notes=[], llm=MagicMock())
    reel.context, ctx.effective_context = text, "Football, football: words that an AI model added."
    assert ctx.niche == expected


def test_the_person_of_a_beat_is_passed_on():
    assert "  PERSON: Ann Lee\n" in _visuals("personal finance")


@pytest.mark.parametrize("niche, expected", [
    ("fitness", " about fitness"), (" two\nlines ", " about two lines"), ("x" * 200, " about " + "x" * 64),
    ("General", ""), ("", ""), ("  ", ""), (None, ""),
])
def test_about_niche(niche, expected):
    assert about_niche(niche) == expected


@pytest.mark.parametrize("niche, expected", [
    ("personal finance", "a video about personal finance."), ("football", "a sports video."), (None, "a video."),
])
def test_the_added_weakness_scene_follows_the_reels_niche(niche, expected):
    with patch("worker.tasks.generate._has_conflict_beat", return_value=False):
        _, llm = _run(niche)
    assert [p for p in llm.prompts if f"You are writing voiceover for {expected}" in p]
