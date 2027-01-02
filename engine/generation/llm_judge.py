"""
LLM-based quality judge for generated reel guides.

Evaluates five semantic dimensions that rule-based heuristics cannot reliably measure:
  - Factual accuracy   (facts grounded in source context)
  - Expertise depth    (tactical/analytical depth beyond surface claims)
  - Natural speech     (conversational vs Wikipedia tone)
  - Hallucination risk (claims traceable to source vs invented)
  - Shareability       (bold opinions, surprising comparisons, predictions)

Called from worker/tasks/generate.py after score_guide() passes the minimum rule bar.
Falls back to a neutral score (50) on any LLM/parse error so generation never blocks, except
Celery's SoftTimeLimitExceeded, which is re-raised. The caller runs it through
metered_llm.metered_call(), which records the StageEvent.

Two of the five are also FLOORS, not just weights. Everything else here is a weighted signal, which
means an engaging-but-wrong script can outscore a dull-but-correct one and best-of-N can ship the
least-bad of three attempts that all failed — so "the operator should notice" was the only thing
standing between a confidently wrong guide and a platform. `floor_failures()` reports the dimensions
that fell below their floor; the caller refuses the guide outright rather than scoring it lower.
See docs/product.md ("Factual accuracy and groundedness are floors, not weights").
"""

import json

from celery.exceptions import SoftTimeLimitExceeded
from pydantic import BaseModel, Field

from engine.generation.guide_schema import MasterGuide
from engine.generation.llm import LLMProvider
from engine.generation.niche import about_niche, is_football_niche
from engine.hindi import guide_is_hindi


class _JudgeResult(BaseModel):
    factual_accuracy: int = Field(ge=0, le=20)
    factual_accuracy_issue: str | None = None
    expertise_depth: int = Field(ge=0, le=20)
    expertise_depth_issue: str | None = None
    natural_speech: int = Field(ge=0, le=20)
    natural_speech_issue: str | None = None
    hallucination_risk: int = Field(ge=0, le=20)
    hallucination_risk_issue: str | None = None
    shareability: int = Field(ge=0, le=20)
    shareability_issue: str | None = None


UNAVAILABLE = "LLM judge unavailable"

_SYSTEM = """\
You are a quality judge for short-form {video}.
Score the GENERATED SCRIPT against the SOURCE CONTEXT on 5 dimensions (each 0-20).
Return ONLY valid JSON — no markdown, no commentary.\
"""

_HINDI = (
    "\nThe script is in Hindi on purpose, with the visuals in English. Judge it as a Hindi speaker would: "
    "the examples below are in English only to show the style. Write the issues in English."
)

_USER_TEMPLATE = """\
SOURCE CONTEXT:
{context}

GENERATED SCRIPT:
{beats}

Score each dimension 0-20.
Provide a one-line issue description only if the score is below 15 (set to null if score >= 15).

Scoring guide:

factual_accuracy (0-20)
  Does every claim match the source? {invented}
  0 = multiple invented facts
  10 = mostly accurate, one or two unsupported claims
  20 = fully grounded — every fact traceable to the source

expertise_depth (0-20)
  Would a knowledgeable analyst find this insightful?
  0 = generic ("{generic}")
  10 = some depth, occasional {observation}
  20 = explains WHY, non-obvious {insight} throughout

natural_speech (0-20)
  Does narration sound like a confident presenter or stiff Wikipedia text?
  0 = formal ("{formal}")
  10 = mixed — some punchy lines, some academic phrasing
  20 = fully conversational and punchy ("{punchy}")

hallucination_risk (0-20)
  How grounded is the script in the provided source?
  0 = fabricates most content — quotes, stats, records not in source
  10 = some claims added beyond source (may be common knowledge)
  20 = everything traceable to source — no invented content

shareability (0-20)
  Would someone forward this to a friend?
  0 = dry facts with no opinion or surprise
  10 = one engaging hook or bold claim
  20 = multiple share-worthy moments: surprising comparison, unpopular opinion, strong prediction

Return exactly this JSON:
{{
  "factual_accuracy": <0-20>,
  "factual_accuracy_issue": <"one-line issue" or null>,
  "expertise_depth": <0-20>,
  "expertise_depth_issue": <"one-line issue" or null>,
  "natural_speech": <0-20>,
  "natural_speech_issue": <"one-line issue" or null>,
  "hallucination_risk": <0-20>,
  "hallucination_risk_issue": <"one-line issue" or null>,
  "shareability": <0-20>,
  "shareability_issue": <"one-line issue" or null>
}}\
"""


# A judge that looks for tactics marks a good script about money or bees down for having none.
_FOOTBALL = {
    "invented": "No invented stats, wrong positions, fabricated records.",
    "generic": "Messi is great",
    "observation": "tactical observation",
    "insight": "tactical/positional insight",
    "formal": "demonstrates exceptional qualities in his role",
    "punchy": "Messi makes football look unfair",
}
_ANY_TOPIC = {
    "invented": "No invented numbers, names, dates or records.",
    "generic": "Saving money is important",
    "observation": "specific observation",
    "insight": "insight",
    "formal": "this approach demonstrates significant benefits",
    "punchy": "Your bank loves that you never check this",
}


def _format_beats(guide: MasterGuide) -> str:
    lines = []
    for cut in guide.cuts:
        for beat in cut.beats:
            vo = beat.vo_script[:200] if beat.vo_script else "(silent)"
            lines.append(
                f"[{beat.index}] {beat.type} ({beat.duration_s:.0f}s)\n"
                f"  VO: {vo}\n"
                f"  Visual: {beat.visual_direction[:120]}"
            )
    return "\n\n".join(lines)


def build_judge_messages(context: str, guide: MasterGuide) -> list[dict]:
    football = is_football_niche(guide.niche)
    video = "sports video scripts" if football else f"video scripts{about_niche(guide.niche)}"
    return [
        {"role": "system", "content": _SYSTEM.format(video=video) + (_HINDI if guide_is_hindi(guide) else "")},
        {"role": "user", "content": _USER_TEMPLATE.format(
            context=context[:1500],
            beats=_format_beats(guide),
            **(_FOOTBALL if football else _ANY_TOPIC),
        )},
    ]


#: Per-dimension floors, out of 20. A guide failing either is refused, whatever its total.
#: Only these two: they are the dimensions the judge is already asked to score against the SOURCE,
#: so a floor here is grounded in a signal that has been in use. A floor on a dimension nobody has
#: calibrated (age-appropriateness, say) would reject good content at a rate nobody can predict —
#: that needs its own judged dimension and a calibration set first, not a number guessed here.
FLOORS = {
    "factual_accuracy": 12,
    "hallucination_risk": 12,
}


class Judgement:
    """A judge result the caller can gate on, not just a number.

    The judge used to add the five dimensions into one 0–100 and throw the structure away, so the
    data for a hard gate was already being produced and discarded. `dimensions` is None when the
    judge did not run (an LLM or parse failure, which falls back to a neutral 50): no dimensions
    means no floor was MEASURED, and `floor_failures()` is empty — deliberately fail-open, because
    refusing every guide whenever the judge is unreachable would turn a provider outage into a total
    outage, and a person still approves every cut.
    """

    __slots__ = ("score", "issues", "dimensions")

    def __init__(self, score: int, issues: list[str], dimensions: dict[str, int] | None):
        self.score = score
        self.issues = issues
        self.dimensions = dimensions

    def floor_failures(self) -> list[str]:
        """The dimensions that scored below their floor, as operator-readable strings."""
        if self.dimensions is None:
            return []
        return [
            f"{name.replace('_', ' ')} scored {self.dimensions[name]}/20, below the floor of {floor}"
            for name, floor in FLOORS.items()
            if name in self.dimensions and self.dimensions[name] < floor
        ]


def judge(
    context: str,
    guide: MasterGuide,
    provider: LLMProvider,
) -> Judgement:
    """Run the LLM quality judge and keep its per-dimension scores.


    On any LLM or parse failure, returns (50, [warning message]) so generation
    continues without blocking — the rule-based score still gates quality. Celery's
    SoftTimeLimitExceeded is the exception: it is re-raised.
    """
    messages = build_judge_messages(context, guide)
    try:
        raw = provider.complete(messages, json_mode=True)
        data = json.loads(raw)
        result = _JudgeResult.model_validate(data)
    except SoftTimeLimitExceeded:
        # Celery's soft time limit is an Exception subclass: the broad except below would report a
        # runtime-limit breach as "no result" and let the task run on past its limit.
        raise
    except Exception as exc:
        # No dimensions: nothing was measured, so no floor can have been failed. See Judgement.
        return Judgement(50, [f"{UNAVAILABLE} (neutral score applied): {exc}"], None)

    score = (
        result.factual_accuracy
        + result.expertise_depth
        + result.natural_speech
        + result.hallucination_risk
        + result.shareability
    )

    issues = [
        label
        for label in [
            result.factual_accuracy_issue  and f"Factual accuracy: {result.factual_accuracy_issue}",
            result.expertise_depth_issue   and f"Expertise depth: {result.expertise_depth_issue}",
            result.natural_speech_issue    and f"Natural speech: {result.natural_speech_issue}",
            result.hallucination_risk_issue and f"Hallucination risk: {result.hallucination_risk_issue}",
            result.shareability_issue      and f"Shareability: {result.shareability_issue}",
        ]
        if label
    ]

    return Judgement(
        max(0, min(100, score)),
        issues,
        {
            "factual_accuracy": result.factual_accuracy,
            "expertise_depth": result.expertise_depth,
            "natural_speech": result.natural_speech,
            "hallucination_risk": result.hallucination_risk,
            "shareability": result.shareability,
        },
    )

