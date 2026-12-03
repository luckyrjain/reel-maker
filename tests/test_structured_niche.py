"""What the niche means on the structured-script path: a blank niche is football there, and the
fallbacks used when the LLM gives nothing are football only for a football (or blank) niche."""
from contextlib import contextmanager
from unittest.mock import MagicMock, patch

import pytest

from engine.generation.script_parser import BeatStub
from worker.tasks.generate import _generate_from_structured_script


class _UselessLLM:
    """Answers nothing usable, so every fallback on the path is taken. Records the prompts."""

    def __init__(self):
        self.prompts: list[str] = []

    def complete(self, messages, **_kwargs):
        self.prompts.append("\n".join(m["content"] for m in messages))
        return "not json"


def _stubs():
    def stub(index, beat_type, section, vo, player=""):
        return BeatStub(index=index, beat_type=beat_type, section=section, player=player,
                        vo_script=vo, duration_s=4.0, on_screen_text=["x"])

    return [
        stub(0, "hook", "", "Can this plan work?"),
        stub(1, "body", "MIDFIELD", "There is a real risk here."),
        stub(2, "body", "THE VERDICT", "Nothing moves quickly."),
        stub(3, "body", "NOTES", "Warren Buffett would wait.", player="Warren Buffett"),
        stub(4, "cta", "ENDING", "Follow for more."),
    ]


def _run(niche):
    reel = MagicMock()
    reel.id, reel.niche = 1, niche
    cut = MagicMock()
    cut.platform.value, cut.target_length_s = "youtube_shorts", 30.0
    llm = _UselessLLM()

    @contextmanager
    def no_stage(*_args, **_kwargs):
        event = MagicMock()
        event.detail = {}
        yield event

    with patch("worker.tasks.generate.record_stage", no_stage), \
            patch("worker.tasks.generate.get_enrichment_provider", return_value=llm):
        guide = _generate_from_structured_script(
            reel, [cut], llm, MagicMock(), {"youtube_shorts": 30.0}, _stubs(), "A script",
        )
    return guide, llm


FOOTBALL_TAGS = [
    "football", "soccer", "footballanalysis", "socceranalysis", "footballreels", "sports",
    "sportscontent", "footballpundit", "footballhighlights", "soccerhighlights",
]
FOOTBALL_VISUALS = [
    "national team players celebrating trophy lift",    # the hook has no section
    "midfielder pressing recovery run through-ball vision",
    "football match the verdict intense action",
    "Warren Buffett match action highlight",
    "team trophy lift celebration fans stadium",
]


def _visuals(guide):
    return [b.visual_direction for b in guide.cuts[0].beats]


@pytest.mark.parametrize("niche, label, tag, title", [
    (None, "General", "general", "Squad Review"),
    ("", "General", "general", "Squad Review"),
    ("football", "Football", "football", "Football"),
    ("Premier League football", "Premier League Football", "premierleaguefootball",
     "Premier League Football"),
])
def test_football_and_blank_niches_keep_the_football_fallbacks(niche, label, tag, title):
    guide, _ = _run(niche)
    cut = guide.cuts[0]
    assert cut.caption == f"{label} breakdown — who makes the cut? #football #{tag}"
    assert cut.hashtags == (FOOTBALL_TAGS + [tag, "footballcontent", "sportstiktok",
                                             "footballtactics", "sportsreels"])[:15]
    assert guide.title == title
    assert _visuals(guide) == FOOTBALL_VISUALS


def test_an_explicit_niche_is_kept_as_the_guides_niche_and_title():
    guide, _ = _run("personal finance")
    assert (guide.niche, guide.title) == ("personal finance", "Personal Finance")
