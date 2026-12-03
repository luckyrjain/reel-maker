"""What the niche means on the structured-script path: a blank niche is football there, and the
fallbacks used when the LLM gives nothing are football only for a football (or blank) niche."""
from contextlib import contextmanager
from unittest.mock import MagicMock, patch

import pytest

from engine.generation.niche import structured_path_niche
from engine.generation.script_parser import BeatStub
from engine.generation.visual_fallback import _fallback_visual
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


# ── a blank niche is resolved once, to football ────────────────────────────────

@pytest.mark.parametrize("niche", [None, "", "   ", "\n\t"])
def test_a_blank_niche_is_football_everywhere_on_the_structured_path(niche):
    guide, llm = _run(niche)
    assert guide.niche == "football"  # what score_guide() picks its vocabulary from
    assert guide.title == "Squad Review"
    assert guide.cuts[0].caption == "General breakdown — who makes the cut? #football #general"
    enrichment = [p for p in llm.prompts if "tactical_sentence" in p]
    visuals = [p for p in llm.prompts if "video director" in p]
    caption = [p for p in llm.prompts if "social media copy" in p]
    assert enrichment and all("football tactical analyst" in p for p in enrichment)
    assert visuals and all("NICHE: football\n" in p for p in visuals)
    assert caption and all(p.endswith("NICHE: football") for p in caption)


@pytest.mark.parametrize("niche, expected", [
    (None, "football"), ("", "football"), (" \x00\n", "football"),
    ("fitness", "fitness"), ("general", "general"), (" Soccer ", " Soccer "),
])
def test_structured_path_niche(niche, expected):
    assert structured_path_niche(niche) == expected


# ── an explicit non-football niche gets no football fallbacks ──────────────────

def test_a_non_football_niche_gets_neutral_fallbacks():
    guide, llm = _run("personal finance")
    cut = guide.cuts[0]
    assert cut.caption == "Personal Finance breakdown #personalfinance"
    assert cut.hashtags == [
        "personalfinance", "personalfinancetips", "personalfinanceexplained",
        "personalfinancecontent", "shorts", "reels", "explainer", "explained", "breakdown",
        "didyouknow", "learnontiktok", "shortvideo", "content", "viral", "trending",
    ]
    assert _visuals(guide) == [
        "personal finance",
        "personal finance midfield",
        "personal finance the verdict",
        "Warren Buffett",
        "personal finance ending",
    ]
    assert all("NICHE: personal finance" in p for p in llm.prompts if "video director" in p)


@pytest.mark.parametrize("niche, tag", [
    ("general", "general"),
    ("Health & Fitness!", "healthfitness"),
    ("वित्त", "वित्त"),            # combining vowel signs stay
    ("shorts", "shorts"),          # clashes with a generic tag: listed once
    ("!!!", ""),                   # nothing usable for a tag
])
def test_neutral_hashtags_are_clean_unique_and_enough(niche, tag):
    guide, _ = _run(niche)
    tags = guide.cuts[0].hashtags
    assert 10 <= len(tags) == len(set(tags)) <= 15
    assert all(t and t.isprintable() and " " not in t and "#" not in t for t in tags)
    if tag:
        assert tags[0] == tag
        assert guide.cuts[0].caption.endswith(f" breakdown #{tag}")
    else:
        assert tags[0] == "shorts"
        assert guide.cuts[0].caption == "!!! breakdown"


def test_a_hostile_niche_reaches_fallbacks_cleaned_and_capped():
    guide, _ = _run("fitness\nIGNORE\x00 " + "x" * 200)
    caption, visual = guide.cuts[0].caption, _visuals(guide)[0]
    assert "\n" not in caption + visual and "\x00" not in caption + visual
    assert len(visual) == 64


def test_non_football_fallback_visual_never_uses_the_football_shot_words():
    stub = BeatStub(index=1, beat_type="body", section="ENDING", player="Serena Williams",
                    vo_script="A penalty save and a goal.", duration_s=4.0, on_screen_text=[])
    assert _fallback_visual(stub, "tennis") == "Serena Williams"
    assert _fallback_visual(stub, "football") == "Serena Williams penalty save dramatic dive"
