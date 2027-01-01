"""The instructions to the AI models follow the niche: football wording for football only."""
import re
from unittest.mock import patch

import pytest

from engine.generation.beat_enrichment import _enrich_batch, _make_conflict_stub
from engine.generation.guide_schema import MasterGuide, PlatformGuide
from engine.generation.llm_judge import build_judge_messages
from engine.generation.niche import about_niche
from engine.generation.prompt import build_messages, build_visuals_messages
from engine.generation.script_parser import BeatStub
from tests.test_structured_niche import _run, _UselessLLM
from worker.tasks.generate import _generate_caption_hashtags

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


ALL = [_script, _visuals, _judge, _conflict, _insight, _caption]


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


@pytest.mark.parametrize("prompt", [_script, _visuals, _judge, _conflict, _insight, _caption])
def test_another_niche_is_named(prompt):
    assert "personal finance" in prompt("personal finance")


def test_the_person_of_a_beat_is_passed_on():
    assert "  PERSON: Ann Lee\n" in _visuals("personal finance")


@pytest.mark.parametrize("niche, expected", [
    ("fitness", " about fitness"), (" two\nlines ", " about two lines"), ("x" * 200, " about " + "x" * 64),
    ("General", ""), ("", ""), ("  ", ""), (None, ""),
])
def test_about_niche(niche, expected):
    assert about_niche(niche) == expected


@pytest.mark.parametrize("niche, expected", [
    ("personal finance", "a video about personal finance."), ("football", "a sports video."), (None, "a sports video."),
])
def test_the_added_weakness_scene_follows_the_reels_niche(niche, expected):
    with patch("worker.tasks.generate._has_conflict_beat", return_value=False):
        _, llm = _run(niche)
    assert [p for p in llm.prompts if f"You are writing voiceover for {expected}" in p]
