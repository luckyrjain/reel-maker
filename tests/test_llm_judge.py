"""Tests for judge()'s failure fallback — judging must never block generation (a Celery soft
time limit is the one exception: it is re-raised, see tests/test_llm_helpers_soft_limit.py) — and for
the two per-dimension FLOORS, which are the one part of the quality signal that cannot be waived by
scoring well elsewhere."""
import json

import httpx
import pytest

from engine.generation.guide_schema import Beat, MasterGuide, PlatformGuide
from engine.generation.llm_judge import FLOORS, judge


def _guide() -> MasterGuide:
    beats = [
        Beat(index=0, type="hook", duration_s=3.0, visual_direction="Argentina squad",
             on_screen_text=["One weak spot"], vo_script="One position could cost them everything."),
        Beat(index=1, type="body", duration_s=10.0, visual_direction="Cristian Romero tackle",
             on_screen_text=["Romero presses"], vo_script="Romero's press lets them defend higher."),
        Beat(index=2, type="cta", duration_s=5.0, visual_direction="Argentina celebrating",
             on_screen_text=["Your call"], vo_script="So what do you think? Drop it below."),
    ]
    return MasterGuide(
        title="Test", niche="football",
        cuts=[PlatformGuide(platform="youtube_shorts", target_length_s=30.0,
                            caption="Argentina's one weak spot.", hashtags=["football"] * 10,
                            beats=beats)],
    )


class _RaisingProvider:
    def complete(self, messages, json_mode=True):
        raise httpx.ConnectTimeout("judge unreachable")


class _GarbageProvider:
    def complete(self, messages, json_mode=True):
        return "I think this script is pretty good, honestly."


class _OutOfRangeProvider:
    def complete(self, messages, json_mode=True):
        return '{"factual_accuracy": 99, "expertise_depth": 5, "natural_speech": 5, ' \
               '"hallucination_risk": 5, "shareability": 5}'


def test_provider_exception_returns_neutral_score():
    judged = judge("Argentina squad review.", _guide(), _RaisingProvider())
    score, issues = judged.score, judged.issues
    assert score == 50
    assert issues and "judge unavailable" in issues[0].lower()


def test_unparseable_response_returns_neutral_score():
    judged = judge("Argentina squad review.", _guide(), _GarbageProvider())
    score, issues = judged.score, judged.issues
    assert score == 50
    assert issues


def test_out_of_range_dimension_returns_neutral_score():
    """Pydantic bounds (0-20) reject the payload; that must fall back, not raise."""
    judged = judge("Argentina squad review.", _guide(), _OutOfRangeProvider())
    score, issues = judged.score, judged.issues
    assert score == 50
    assert issues


# ── the non-waivable floors ──────────────────────────────────────────────────

def _reply(**over):
    """A judge reply with every dimension at 20, overridable per dimension."""
    body = {d: 20 for d in ("factual_accuracy", "expertise_depth", "natural_speech",
                            "hallucination_risk", "shareability")}
    body.update(over)
    body.update({f"{d}_issue": None for d in list(body) if not d.endswith("_issue")})
    return json.dumps(body)


class _Scripted:
    def __init__(self, payload):
        self.payload = payload

    def complete(self, messages, json_mode=False):
        return self.payload


def test_a_passing_guide_has_no_floor_failures():
    result = judge("Argentina squad review.", _guide(), _Scripted(_reply()))
    assert result.floor_failures() == []
    assert result.dimensions == {       # the literal: a self-derived comprehension passes against {}
        "factual_accuracy": 20, "expertise_depth": 20, "natural_speech": 20,
        "hallucination_risk": 20, "shareability": 20,
    }


@pytest.mark.parametrize("dimension", ["factual_accuracy", "hallucination_risk"])
def test_a_dimension_below_its_floor_is_reported(dimension):
    """The point of the floors: these two cannot be made up for elsewhere. The guide below scores
    full marks on everything else, so its TOTAL is high — and it is still refused."""
    result = judge("Argentina squad review.", _guide(), _Scripted(_reply(**{dimension: 5})))
    assert result.score >= 80, "the total is deliberately high: a floor is not a weight"
    failures = result.floor_failures()
    assert len(failures) == 1
    assert dimension.replace("_", " ") in failures[0] and "5/20" in failures[0]


def test_the_floor_is_a_floor_not_a_threshold_on_the_total():
    """Exactly at the floor passes; one below does not."""
    at = judge("c", _guide(), _Scripted(_reply(factual_accuracy=FLOORS["factual_accuracy"])))
    below = judge("c", _guide(), _Scripted(_reply(factual_accuracy=FLOORS["factual_accuracy"] - 1)))
    assert at.floor_failures() == []
    assert len(below.floor_failures()) == 1


def test_only_the_two_grounded_dimensions_are_floored():
    """A floor on a dimension nobody has calibrated would reject good content unpredictably, so
    shareability and the rest stay weights. This pins that decision rather than leaving it to drift."""
    assert set(FLOORS) == {"factual_accuracy", "hallucination_risk"}
    result = judge("c", _guide(), _Scripted(_reply(shareability=0, expertise_depth=0, natural_speech=0)))
    assert result.floor_failures() == []


def test_an_unavailable_judge_fails_open_rather_than_refusing_everything():
    """No dimensions means no floor was MEASURED. Refusing every guide whenever the judge is
    unreachable would turn a provider outage into a total outage, and a person still approves
    every cut."""
    result = judge("Argentina squad review.", _guide(), _RaisingProvider())
    assert result.dimensions is None
    assert result.floor_failures() == []
    assert result.score == 50
