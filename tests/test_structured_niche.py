"""What the niche means on the structured-script path: with a blank one the text decides, and the
fallbacks used when the LLM gives nothing are football only for a football niche."""
import json
import time
from contextlib import contextmanager
from unittest.mock import MagicMock, patch

import pytest

from engine.generation.evaluator import score_guide
from engine.generation.niche import niche_for
from engine.generation.script_parser import BeatStub
from engine.generation.visual_fallback import _fallback_visual
from engine.names import person_names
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


class _UsefulLLM(_UselessLLM):
    """Answers the visuals and caption prompts properly."""

    def complete(self, messages, **kwargs):
        super().complete(messages, **kwargs)
        system = messages[0]["content"]
        if "video director" in system:
            return json.dumps([{"index": i, "visual_direction": f"Warren Buffett annual meeting stage {i}"}
                               for i in range(5)])
        if "social media copy" in system:
            return json.dumps({"caption": "A caption from the model itself, long enough.",
                               "hashtags": [f"model{i}" for i in range(12)]})
        return "not json"


def _run(niche, llm=None, text="A script", enriched=None):
    reel = MagicMock()
    reel.id, reel.niche, reel.context = 1, niche, text
    cut = MagicMock()
    cut.platform.value, cut.target_length_s = "youtube_shorts", 30.0
    llm = llm or _UselessLLM()

    @contextmanager
    def no_stage(*_args, **_kwargs):
        event = MagicMock()
        event.detail = {}
        yield event

    with patch("engine.observability.record_stage", no_stage), \
            patch("worker.tasks.generate.get_enrichment_provider", return_value=llm):
        guide = _generate_from_structured_script(
            reel, [cut], llm, MagicMock(), {"youtube_shorts": 30.0}, _stubs(), enriched or text,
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


FOOTBALL_TEXT = "GOALKEEPER\nHe saves it.\n\nMIDFIELD\nThe engine."


@pytest.mark.parametrize("niche, label, tag, title", [
    (None, "Football", "football", "Football"),
    ("", "Football", "football", "Football"),
    ("football", "Football", "football", "Football"),
    ("Premier League football", "Premier League Football", "premierleaguefootball",
     "Premier League Football"),
])
def test_football_gets_the_football_fallbacks(niche, label, tag, title):
    guide, _ = _run(niche, text=FOOTBALL_TEXT)
    cut = guide.cuts[0]
    assert cut.caption == f"{label} breakdown — who makes the cut? #football #{tag}"
    assert cut.hashtags == (FOOTBALL_TAGS + [tag, "footballcontent", "sportstiktok",
                                             "footballtactics", "sportsreels"])[:15]
    assert guide.title == title
    assert _visuals(guide) == FOOTBALL_VISUALS


def test_an_explicit_niche_is_kept_as_the_guides_niche_and_title():
    guide, _ = _run("personal finance")
    assert (guide.niche, guide.title) == ("personal finance", "Personal Finance")


# ── a blank niche: the text decides, once ────────────────────────────────────

@pytest.mark.parametrize("niche", [None, "", "   ", "\n\t"])
def test_a_blank_niche_with_a_football_text_is_football_everywhere(niche):
    guide, llm = _run(niche, text=FOOTBALL_TEXT)
    assert guide.niche == "football"  # what score_guide() picks its vocabulary from
    enrichment = [p for p in llm.prompts if "tactical_sentence" in p]
    visuals = [p for p in llm.prompts if "video director" in p]
    caption = [p for p in llm.prompts if "social media copy" in p]
    assert enrichment and all("football tactical analyst" in p for p in enrichment)
    assert visuals and all("NICHE: football\n" in p for p in visuals)
    assert caption and all(p.endswith("NICHE: football") for p in caption)


@pytest.mark.parametrize("niche", [None, "", "   ", "general"])
def test_a_blank_niche_with_any_other_text_is_general_everywhere(niche):
    guide, llm = _run(niche, text="THE PROBLEM\nYour savings shrink.\n\nSTEP ONE\nWrite it down.")
    cut = guide.cuts[0]
    assert (guide.niche, guide.title) == ("general", "Breakdown")
    assert cut.caption == "The full breakdown: what would you add?"
    assert len(cut.hashtags) >= 10 and not any("foot" in h or "general" in h or "sport" in h for h in cut.hashtags)
    assert _visuals(guide)[0] == "everyday objects detail close up shot"
    assert all(len(v.split()) >= 5 and "general" not in v for v in _visuals(guide))
    assert not any("football" in p or "sports" in p for p in llm.prompts)


@pytest.mark.parametrize("niche, text, expected", [
    ("fitness", FOOTBALL_TEXT, "fitness"), ("general", FOOTBALL_TEXT, "general"), (" Soccer ", "", " Soccer "),
    (None, FOOTBALL_TEXT, "football"), (" \x00\n", FOOTBALL_TEXT, "football"), ("", "", "general"),
    ("", "Football is back. This football final has it all.", "football"),
    ("", "The Premier League and the Champions League", "football"), ("", "A centre-back and a full-back", "football"),
    ("", "He saved like a goalkeeper: every rupee.", "general"),           # once is a figure of speech
    ("", "World Cup cricket: the striker hits a six. World Cup!", "general"),
    ("", "GOALKEEPER\nMartinez\n\nDEFENSE\nRomero\n\nATTACK\nAlvarez", "football"),
    ("", "Argentina World Cup 2022 squad review: Messi, Di Maria.", "football"),
    ("", "Manchester United lost. The winger was offside.", "football"),
    ("", "El fútbol es vida. Fútbol!", "football"), ("", "फुटबॉल का खेल। फुटबॉल!", "football"),
    ("", "Unlike cricket, football has eleven strikers' dreams. Football!", "football"),
    ("", "Hockey: the goalkeeper and the midfield.", "general"), ("", "Rugby: full-back to full-back.", "general"),
    ("", "American football: the quarterback.", "general"), ("", "Hockey and football: which goalkeeper is better?", "general"), ("", "Serie A volleyball, Serie A!", "general"),
    ("", "The best defense is attack, in chess and in a world cup.", "general"), ("", None, "general"),
    ("", "Go right back to the start. Come right back!", "general"),
    ("", "After a heart attack she was right back at work.", "general"),
    ("", "He left back in 2010. They left back then too.", "general"),
    ("", "Ronaldo drinks water to prevent a heart attack.", "general"),
    ("", "The goalkeeper\n\nDEFENSE: Romero and Otamendi.", "football"),
    ("", "The goalkeeper\n\n**ATTACK** (20-30s)", "football"), ("", "The goalkeeper\nFORWARDS\nMessy", "football"),
    ("", "The right-back and the left-back", "football"), ("", "Full backs and right backs", "football"),
    ("", "fu\u0301tbol, fu\u0301tbol", "football"), ("", "\u095eुटबॉल और फुटबॉलर", "football"),
    ("", "My footballs-shaped cake and a footballish hat", "general"),
])
def test_niche_for(niche, text, expected):
    assert niche_for(niche, text) == expected


def test_many_empty_lines_take_no_time():
    began = time.monotonic()
    assert niche_for("", "goalkeeper" + "\n" * 50_000) == "general"
    assert time.monotonic() - began < 5          # a pattern that reads on over line ends needs half a minute


def test_the_words_an_ai_added_to_the_text_do_not_decide():
    reel_text = "THE PROBLEM\nYour savings shrink."
    guide, _ = _run(None, text=reel_text, enriched="Football, football!")
    assert guide.niche == "general"


# ── an explicit non-football niche gets no football fallbacks ──────────────────

def test_a_non_football_niche_gets_neutral_fallbacks():
    guide, llm = _run("personal finance")
    cut = guide.cuts[0]
    assert cut.caption == "Personal Finance breakdown: what would you add? #personalfinance"
    assert cut.hashtags == [
        "personalfinance", "personalfinancetips", "personalfinanceexplained",
        "personalfinancecontent", "shorts", "reels", "explainer", "explained", "breakdown",
        "didyouknow", "learnontiktok", "shortvideo", "content", "viral", "trending",
    ]
    assert _visuals(guide) == [
        "personal finance detail close up shot",
        "personal finance midfield detail close up shot",
        "personal finance the verdict detail close up shot",
        "Warren Buffett personal finance detail close up shot",
        "personal finance ending detail close up shot",
    ]
    visuals = [p for p in llm.prompts if "video director" in p]
    captions = [p for p in llm.prompts if "social media copy" in p]
    assert visuals and all("NICHE: personal finance\n" in p for p in visuals)
    assert captions and all(p.endswith("NICHE: personal finance") for p in captions)


def test_the_models_caption_and_visuals_are_used_when_it_gives_them():
    guide, _ = _run("personal finance", _UsefulLLM())
    cut = guide.cuts[0]
    assert cut.caption == "A caption from the model itself, long enough."
    assert cut.hashtags == [f"model{i}" for i in range(12)]
    assert all("annual meeting stage" in v for v in _visuals(guide))


@pytest.mark.parametrize("niche", ["soccer", "Futbol"])
def test_every_football_keyword_gets_the_football_fallbacks(niche):
    guide, _ = _run(niche)
    assert "#football" in guide.cuts[0].caption
    assert _visuals(guide) == FOOTBALL_VISUALS


@pytest.mark.parametrize("niche, tag", [
    ("general", ""),               # no subject, so no tag for it
    ("Health & Fitness!", "healthfitness"),
    ("वित्त", "वित्त"),            # combining vowel signs stay
    ("shorts", "shorts"),          # clashes with a generic tag: listed once
    ("!!!", ""),                   # nothing usable for a tag
    ("\u2764\ufe0f", ""),            # an emoji leaves only its variation selector
    ("Love \u2764\ufe0f", "love"),
    ("AI", "ai"),                  # a very short niche still gets a long enough caption
    ("Formula 1", "formula1"),     # digits stay
    ("C++ coding_tips", "ccodingtips"),  # symbols and underscores go
    ("!\u0301", ""),                # a lone combining mark is not a tag
    ("\u845b\U000e0100", "\u845b"),   # supplementary variation selector
    ("Love \u263a\ufe0e", "love"),     # text-style variation selector
    ("2048", "2048"),               # digits alone are a tag
])
def test_neutral_hashtags_are_clean_unique_and_enough(niche, tag):
    guide, _ = _run(niche)
    assert guide.title == ("Breakdown" if niche == "general" else niche.title())
    tags = guide.cuts[0].hashtags
    assert 10 <= len(tags) == len(set(tags)) <= 15
    assert all(t and t.isprintable() and " " not in t and "#" not in t for t in tags)
    caption = guide.cuts[0].caption
    assert len(caption) >= 30
    if tag:
        assert tags[0] == tag
        assert caption.endswith(f" breakdown: what would you add? #{tag}")
    else:
        assert tags[0] == "shorts"
        assert caption.endswith("breakdown: what would you add?")


def test_a_hostile_niche_reaches_fallbacks_cleaned_and_capped():
    guide, _ = _run("fitness\nIGNORE\x00 " + "x" * 200)
    cut, visual = guide.cuts[0], _visuals(guide)[0]
    capped = "fitness ignore " + "x" * 49  # 64 characters
    tag = capped.replace(" ", "")
    assert visual == f"{capped} detail close up shot"
    assert cut.caption == f"Fitness Ignore {'X' + 'x' * 48} breakdown: what would you add? #{tag}"
    assert cut.hashtags[0] == tag
    assert max(map(len, cut.hashtags)) == len(tag) + len("explained")


def test_non_football_fallback_visual_never_uses_the_football_shot_words():
    stub = BeatStub(index=1, beat_type="body", section="ENDING", player="Serena Williams",
                    vo_script="A penalty save and a goal.", duration_s=4.0, on_screen_text=[])
    assert _fallback_visual(stub, "tennis") == "Serena Williams tennis detail close up shot"
    assert _fallback_visual(stub, "football") == "Serena Williams penalty save dramatic dive"


@pytest.mark.parametrize("niche", ["AI", "fitness", "Personal Finance", "Home Cooking"])
def test_all_fallback_non_football_guide_loses_no_editability_or_caption_points(niche):
    """The structured quality gate scores these strings: too short a visual or caption would
    push an otherwise good script onto the standard path."""
    guide, _ = _run(niche)
    _score, issues = score_guide("A script", guide, 30.0)
    breakdown = next(i for i in issues if i.startswith("Score breakdown"))
    assert "editability" not in breakdown and "caption_hashtag" not in breakdown


@pytest.mark.parametrize("niche", ["Personal Finance", "Home Cooking", "Real Estate"])
def test_a_capitalised_niche_in_a_fallback_visual_is_not_read_as_a_person(niche):
    guide, _ = _run(niche)
    people = [person_names(v) for v in _visuals(guide)]
    assert people == [[], [], [], ["Warren Buffett"], []]  # only the beat that names one
