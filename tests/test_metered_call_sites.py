"""The wiring of the metered stages that the end-to-end characterization cannot see (review rounds 1-17 of
docs/specs/2026-12-metered-llm-design.md): with the paid-call budget spent, only the two best-effort
stages are skipped (every other stage of both paths, the judge and context_enrich still run and are
recorded); the quality threshold follows the generation provider's label and each attempt's rows are
numbered; a soft limit while a visuals reply is parsed ends the task; an over-budget reel fails at
entry before any call; and the budget is checked before every standard attempt, not only the first
(including attempt 1 after a structured fallback, and attempt 2 after attempt 1's own rows, on real
rows). Rounds 13-14 added: the judge's reasons (all, in order) reaching the retry feedback with a
score of 0 recorded, every hook variant returned and a degraded hook-variant call recording a count
of 0, and all 15 regenerated hashtags kept. Round 17: a 25-word body beat is not counted as shallow.
"""
import json
from types import SimpleNamespace
from unittest.mock import patch

import pytest

from api import models
from api.config import settings
from engine.generation.guide_schema import MasterGuide
from engine.generation.llm_judge import Judgement
from tests.test_llm_stage_events import (  # noqa: F401
    STRUCTURED_CONTEXT, _GUIDE, _FakeEndpoint, _reel_and_job, scenario, sf,
)


class _MustNotBeCalled:
    """Records calls instead of raising: the helpers swallow an ordinary exception, so a raise here
    would never surface."""
    billing_label, model = "nvidia", "enr-nim"

    def __init__(self):
        self.calls = 0

    def complete(self, messages, json_mode=True):
        self.calls += 1
        return "{}"


@pytest.fixture
def ctx(db_session):
    from worker.tasks.generate import _GenerationContext
    reel = models.Reel(context="c", niche="football", status=models.ReelStatus.generating)
    db_session.add(reel)
    db_session.commit()
    return _GenerationContext(
        db=db_session, job=SimpleNamespace(meta={}), reel=reel, cuts=[], platforms=["youtube_shorts"],
        target_lengths={"youtube_shorts": 30.0}, max_target=30.0, voiceover_mode="voiceover",
        effective_context="c", active_notes=[], axis_multipliers=None, quality_threshold=80, llm=None,
    )


def _guide():
    return MasterGuide.model_validate(_GUIDE)


#: Dimensions that clear every floor in llm_judge.FLOORS — for tests about something else.
_PASSING_DIMENSIONS = {
    "factual_accuracy": 20, "expertise_depth": 20, "natural_speech": 20,
    "hallucination_risk": 20, "shareability": 20,
}


def _events(db, reel_id):
    return db.query(models.StageEvent).filter_by(reel_id=reel_id).all()


def test_caption_regeneration_is_skipped_once_the_budget_is_spent(ctx):
    from worker.tasks.generate import _maybe_regenerate_caption_hashtags
    guide = _guide()
    llm = _MustNotBeCalled()
    with patch("engine.observability.paid_call_count", return_value=10**6), \
            patch("worker.tasks.generate.get_enrichment_provider", return_value=llm):
        _maybe_regenerate_caption_hashtags(ctx, guide)
    assert llm.calls == 0
    assert (guide.cuts[0].caption, guide.cuts[0].hashtags) == ("the caption", ["a", "b", "c", "d", "e"])
    assert _events(ctx.db, ctx.reel.id) == []


def test_hook_variants_are_skipped_once_the_budget_is_spent(ctx):
    from worker.tasks.generate import _maybe_generate_hook_variants
    llm = _MustNotBeCalled()
    with patch("engine.observability.paid_call_count", return_value=10**6), \
            patch("worker.tasks.generate.get_enrichment_provider", return_value=llm):
        assert _maybe_generate_hook_variants(ctx, _guide()) == []
    assert llm.calls == 0
    assert _events(ctx.db, ctx.reel.id) == []


class _CaptionOnly:
    billing_label, model = "nvidia", "enr-nim"
    last_usage = {}

    def complete(self, messages, json_mode=True):
        return json.dumps({"caption": "a new caption", "hashtags": []})


def test_a_reply_with_too_few_hashtags_is_discarded_and_recorded_as_not_replaced(ctx):
    """_generate_caption_hashtags discards a reply with fewer than 5 hashtags (it returns ("", [])),
    so `replaced` is False through the empty caption; this does not separately pin the `and
    hashtags` half of `replaced = bool(caption and hashtags)`, which that helper never reaches."""
    from worker.tasks.generate import _maybe_regenerate_caption_hashtags
    guide = _guide()
    with patch("worker.tasks.generate.get_enrichment_provider", return_value=_CaptionOnly()):
        _maybe_regenerate_caption_hashtags(ctx, guide)
    assert (guide.cuts[0].caption, guide.cuts[0].hashtags) == ("the caption", ["a", "b", "c", "d", "e"])
    (ev,) = _events(ctx.db, ctx.reel.id)
    assert ev.stage == "caption_hashtags" and ev.detail["replaced"] is False


class _Judge:
    billing_label, model = "nvidia", "enr-nim"
    last_usage = {}

    def complete(self, messages, json_mode=True):
        # 75 in all: distinct from judge_guide's neutral fallback (50), so a failed judge call shows
        return json.dumps({k: 15 for k in ("factual_accuracy", "expertise_depth", "natural_speech",
                                           "hallucination_risk", "shareability")})


def test_the_judge_runs_and_is_recorded_even_when_the_budget_is_spent(ctx):
    """The budget is enforced before each attempt, never inside one: a judge call must not be
    skipped mid-attempt (best_effort would hand _combined_score a None to unpack)."""
    from worker.tasks.generate import _combined_score
    with patch("engine.observability.paid_call_count", return_value=10**6), \
            patch("worker.tasks.generate.get_enrichment_provider", return_value=_Judge()):
        combined, _, _ = _combined_score(90, [], _guide(), "c", db=ctx.db, reel_id=ctx.reel.id, attempt=2)
    assert combined == int(90 * 0.4 + 75 * 0.6)
    (ev,) = _events(ctx.db, ctx.reel.id)
    assert (ev.stage, ev.score, ev.attempt) == ("judge", 75, 2)


def test_the_quality_threshold_follows_the_generation_label(scenario, sf):  # noqa: F811
    """A combined score of 70 clears the local threshold (65) but not NVIDIA's (80): one standard
    attempt when generation is local, all three (best-of-3 accepted) when it is NVIDIA."""
    from worker.tasks.generate import generate_guide
    job_id, reel_id = _reel_and_job(sf, "Plain prose about the Argentina back line.",
                                    models.ReelStatus.generating, models.JobType.generate)
    endpoint = _FakeEndpoint()
    with patch("httpx.post", endpoint), \
            patch("worker.tasks.generate.score_guide", return_value=(90, [])), \
            patch("worker.tasks.generate._combined_score", return_value=(70, [], [])):
        generate_guide(job_id)
    attempts = [c[0] for c in endpoint.calls].count("generate")
    assert attempts == (3 if settings.use_nvidia_for_generation else 1)
    db = sf()
    rows = [(e.stage, e.attempt) for e in db.query(models.StageEvent).filter_by(reel_id=reel_id)
            .order_by(models.StageEvent.id) if e.stage in ("generate", "enrich")]
    db.close()
    assert rows == [(stage, n) for n in range(1, attempts + 1) for stage in ("generate", "enrich")]


@pytest.mark.parametrize("path, kinds, stages", [
    ("structured", ["enrich", "conflict", "visuals", "visuals", "caption", "judge"],
     ["enrich", "enrich_conflict", "visuals", "caption_hashtags", "judge"]),
    ("standard", ["generate", "enrich", "judge"], ["generate", "enrich", "judge"]),
])
def test_only_the_best_effort_stages_are_skipped_when_the_budget_is_spent(scenario, sf, path, kinds, stages):  # noqa: F811
    """Inside a run the budget only skips the best-effort stages (caption regeneration, hook
    variants); every other stage runs and is recorded. The hard gate is switched off here so the
    run gets past it with the budget spent."""
    from worker.tasks.generate import generate_guide
    context = STRUCTURED_CONTEXT if path == "structured" else "Plain prose about the Argentina back line."
    job_id, reel_id = _reel_and_job(sf, context, models.ReelStatus.generating, models.JobType.generate)
    endpoint = _FakeEndpoint()
    with patch("httpx.post", endpoint), \
            patch("worker.tasks.generate.score_guide", return_value=(90, [])), \
            patch("worker.tasks.generate.enforce_budget"), \
            patch("engine.observability.paid_call_count", return_value=10**6):
        generate_guide(job_id)
    assert [c[0] for c in endpoint.calls] == kinds
    db = sf()
    recorded = [e.stage for e in db.query(models.StageEvent).filter_by(reel_id=reel_id)
                .order_by(models.StageEvent.id)]
    job = db.get(models.Job, job_id)
    db.close()
    assert recorded == stages
    assert job.status == models.JobStatus.done


class _OneVariant:
    billing_label, model = "nvidia", "enr-nim"
    last_usage = {}

    def complete(self, messages, json_mode=True):
        return json.dumps({"variants": ["One other line."]})


def test_variant_count_records_how_many_variants_came_back(ctx):
    from worker.tasks.generate import _maybe_generate_hook_variants
    with patch("worker.tasks.generate.get_enrichment_provider", return_value=_OneVariant()):
        assert _maybe_generate_hook_variants(ctx, _guide()) == ["One other line."]
    (ev,) = _events(ctx.db, ctx.reel.id)
    assert ev.detail["variant_count"] == 1


def test_a_soft_limit_while_a_visuals_reply_is_parsed_ends_the_task(scenario, sf):  # noqa: F811
    """The visuals stage parses each reply inside its own try: a soft limit landing there must not
    start another (possibly billed) attempt."""
    from celery.exceptions import SoftTimeLimitExceeded

    from worker.tasks.generate import generate_guide
    job_id, reel_id = _reel_and_job(sf, STRUCTURED_CONTEXT, models.ReelStatus.generating, models.JobType.generate)
    endpoint = _FakeEndpoint()
    with patch("httpx.post", endpoint), \
            patch("worker.tasks.generate.score_guide", return_value=(90, [])), \
            patch("worker.tasks.generate.unwrap_json_list", side_effect=SoftTimeLimitExceeded()), \
            pytest.raises(SoftTimeLimitExceeded):
        generate_guide(job_id)
    assert [c[0] for c in endpoint.calls].count("visuals") == 1
    db = sf()
    visuals = db.query(models.StageEvent).filter_by(reel_id=reel_id, stage="visuals").one()
    job = db.get(models.Job, job_id)
    db.close()
    assert visuals.ok is False
    assert job.status == models.JobStatus.failed


def test_context_enrich_runs_and_is_recorded_when_the_budget_is_spent(scenario, sf):  # noqa: F811
    """Context enrichment is not a best-effort stage: a spent budget does not skip it."""
    from worker.tasks.enrich_context import enrich_context
    job_id, reel_id = _reel_and_job(sf, "Messi.", models.ReelStatus.enriching, models.JobType.enrich)
    endpoint = _FakeEndpoint()
    with patch("httpx.post", endpoint), patch("worker.tasks.enrich_context.generate_guide"), \
            patch("engine.observability.paid_call_count", return_value=10**6):
        enrich_context(job_id)
    assert [c[0] for c in endpoint.calls] == ["context"]
    db = sf()
    recorded = [e.stage for e in db.query(models.StageEvent).filter_by(reel_id=reel_id)]
    db.close()
    assert recorded == ["context_enrich"]


@pytest.mark.parametrize("path", ["structured", "standard"])
def test_an_over_budget_reel_fails_at_entry_before_any_call(scenario, sf, path):  # noqa: F811
    """The entry gate is the only budget check the structured path has: a reel already over its cap
    runs no stage at all."""
    from worker.tasks.generate import generate_guide
    context = STRUCTURED_CONTEXT if path == "structured" else "Plain prose about the Argentina back line."
    job_id, reel_id = _reel_and_job(sf, context, models.ReelStatus.generating, models.JobType.generate)
    endpoint = _FakeEndpoint()
    with patch("httpx.post", endpoint), \
            patch("worker.tasks.generate.score_guide", return_value=(90, [])), \
            patch("engine.observability.paid_call_count", return_value=10**6), \
            pytest.raises(ValueError, match="Paid LLM call budget exceeded"):
        generate_guide(job_id)
    assert endpoint.calls == []
    db = sf()
    job = db.get(models.Job, job_id)
    rows = db.query(models.StageEvent).filter_by(reel_id=reel_id).count()
    db.close()
    assert job.status == models.JobStatus.failed
    assert "Paid LLM call budget exceeded" in job.error
    assert rows == 0
    # the entry gate runs in prepare: its failure neither bumps attempts nor sets started_at
    assert (job.attempts, job.started_at) == (0, None)


def test_the_budget_is_enforced_before_every_standard_attempt_not_only_the_first(scenario, sf):  # noqa: F811
    """Attempt 1 runs under budget and fails the threshold; the budget is then spent, so attempt 2 is
    refused before its generate call."""
    from worker.tasks.generate import generate_guide
    job_id, reel_id = _reel_and_job(sf, "Plain prose about the Argentina back line.",
                                    models.ReelStatus.generating, models.JobType.generate)
    endpoint = _FakeEndpoint()
    counts = iter([0, 0] + [10**6] * 20)   # entry gate, attempt 1 gate, then spent
    with patch("httpx.post", endpoint), \
            patch("worker.tasks.generate.score_guide", return_value=(90, [])), \
            patch("worker.tasks.generate._combined_score", return_value=(10, [], [])), \
            patch("engine.observability.paid_call_count", side_effect=lambda db, reel_id: next(counts)), \
            pytest.raises(ValueError, match="Paid LLM call budget exceeded"):
        generate_guide(job_id)
    assert [c[0] for c in endpoint.calls].count("generate") == 1
    db = sf()
    job = db.get(models.Job, job_id)
    db.close()
    assert job.status == models.JobStatus.failed


@pytest.mark.parametrize("scenario", ["nvidia"], indirect=True)
def test_a_structured_fallback_that_spent_the_budget_is_refused_before_standard_attempt_1(
        scenario, sf, monkeypatch):  # noqa: F811
    """Review round 9: on real rows, no call-order side_effect. The structured path spends the budget
    and fails the quality gate; the gate before standard attempt 1 then refuses the fallback before
    any generate call."""
    from worker.tasks.generate import generate_guide
    monkeypatch.setattr(settings, "max_paid_llm_calls_per_reel", 4)
    job_id, reel_id = _reel_and_job(sf, STRUCTURED_CONTEXT, models.ReelStatus.generating, models.JobType.generate)
    endpoint = _FakeEndpoint()
    with patch("httpx.post", endpoint), patch("worker.tasks.generate.score_guide", return_value=(10, [])), \
            pytest.raises(ValueError, match="Paid LLM call budget exceeded"):
        generate_guide(job_id)
    assert "generate" not in [c[0] for c in endpoint.calls]
    db = sf()
    paid = db.query(models.StageEvent).filter_by(reel_id=reel_id, provider="nvidia").count()
    db.close()
    assert paid >= 4



@pytest.mark.parametrize("scenario", ["nvidia"], indirect=True)
def test_attempt_1s_own_rows_spending_the_budget_refuse_attempt_2(scenario, sf, monkeypatch):  # noqa: F811
    """Review round 10: on real rows, no call-order side_effect. Attempt 1 runs under an empty budget,
    records its paid rows and fails the threshold; the gate before attempt 2 refuses it."""
    from worker.tasks.generate import generate_guide
    monkeypatch.setattr(settings, "max_paid_llm_calls_per_reel", 1)
    job_id, reel_id = _reel_and_job(sf, "Plain prose about the Argentina back line.",
                                    models.ReelStatus.generating, models.JobType.generate)
    endpoint = _FakeEndpoint()
    with patch("httpx.post", endpoint), patch("worker.tasks.generate.score_guide", return_value=(90, [])), \
            patch("worker.tasks.generate._combined_score", return_value=(10, [], [])), \
            pytest.raises(ValueError, match="Paid LLM call budget exceeded"):
        generate_guide(job_id)
    assert [c[0] for c in endpoint.calls].count("generate") == 1
    db = sf()
    rows = db.query(models.StageEvent).filter_by(reel_id=reel_id, stage="generate").all()
    db.close()
    assert [(r.provider, r.attempt) for r in rows] == [("nvidia", 1)]



# ── review round 13 ──────────────────────────────────────────────────────────────────────────

def test_the_judges_reasons_reach_the_retry_feedback_and_a_score_of_zero_is_recorded(ctx):
    from worker.tasks.generate import _combined_score
    with patch("worker.tasks.generate.get_enrichment_provider", return_value=_Judge()), \
            patch("worker.tasks.generate.judge",
                  return_value=Judgement(
                      0, ["judge: thin insight", "judge: flat hook", "judge: thin insight"], None)):
        combined, issues, floors = _combined_score(
            90, ["rule issue"], _guide(), "c", db=ctx.db, reel_id=ctx.reel.id)
    # every reason, in order, repeats included (review round 14: one reason could not show truncation)
    reasons = ["judge: thin insight", "judge: flat hook", "judge: thin insight"]
    assert (combined, issues) == (int(90 * 0.4), ["rule issue", *reasons])
    # No dimensions means nothing was measured, so no floor can have been failed.
    assert floors == []
    (ev,) = _events(ctx.db, ctx.reel.id)
    assert (ev.score, ev.detail["reasons"]) == (0, reasons)


class _ThreeVariants:
    billing_label, model = "nvidia", "enr-nim"
    last_usage = {}

    def complete(self, messages, json_mode=True):
        return json.dumps({"variants": ["Line one.", "Line two.", "Line three."]})


def test_every_hook_variant_that_came_back_is_returned(ctx):
    from worker.tasks.generate import _maybe_generate_hook_variants
    with patch("worker.tasks.generate.get_enrichment_provider", return_value=_ThreeVariants()):
        assert _maybe_generate_hook_variants(ctx, _guide()) == ["Line one.", "Line two.", "Line three."]
    (ev,) = _events(ctx.db, ctx.reel.id)
    assert ev.detail["variant_count"] == 3


@pytest.mark.parametrize("step, asked", [
    ("_maybe_regenerate_caption_hashtags", "_generate_caption_hashtags"),
    ("_maybe_generate_hook_variants", "generate_hook_variants"),
])
def test_with_an_empty_niche_field_these_steps_see_the_niche_of_the_text(ctx, step, asked):
    import worker.tasks.generate as generate
    ctx.reel.niche, ctx.reel.context = None, "Football. Football!"
    with patch.object(generate, "get_enrichment_provider", return_value=_ThreeVariants()), \
            patch.object(generate, asked, return_value=("", [])) as call:
        getattr(generate, step)(ctx, _guide())
    assert "football" in call.call_args.args


class _NoVariants:
    billing_label, model = "nvidia", "enr-nim"
    last_usage = {}

    def __init__(self, reply):
        self.reply = reply

    def complete(self, messages, json_mode=True):
        if isinstance(self.reply, Exception):
            raise self.reply
        return self.reply


@pytest.mark.parametrize("reply", ["{}", RuntimeError("down")], ids=["empty", "raises"])
def test_a_degraded_hook_variant_call_records_a_count_of_zero(ctx, reply):
    """Review round 14: variant_count == 0 is the row's only sign that the call ran and degraded."""
    from worker.tasks.generate import _maybe_generate_hook_variants
    with patch("worker.tasks.generate.get_enrichment_provider", return_value=_NoVariants(reply)):
        assert _maybe_generate_hook_variants(ctx, _guide()) == []
    (ev,) = _events(ctx.db, ctx.reel.id)
    assert (ev.detail["variant_count"], ev.detail["calls"]) == (0, 1)


class _FifteenHashtags:
    billing_label, model = "nvidia", "enr-nim"
    last_usage = {}

    def complete(self, messages, json_mode=True):
        return json.dumps({"caption": "A new caption.", "hashtags": [f"tag{i}" for i in range(15)]})


def test_a_regenerated_caption_keeps_all_fifteen_hashtags(ctx):
    from worker.tasks.generate import _maybe_regenerate_caption_hashtags
    guide = _guide()
    with patch("worker.tasks.generate.get_enrichment_provider", return_value=_FifteenHashtags()):
        _maybe_regenerate_caption_hashtags(ctx, guide)
    for platform_guide in guide.cuts:
        assert (platform_guide.caption, platform_guide.hashtags) == ("A new caption.", [f"tag{i}" for i in range(15)])
    (ev,) = _events(ctx.db, ctx.reel.id)
    assert ev.detail["replaced"] is True


# ── review round 17 ──────────────────────────────────────────────────────────────────────────

class _Replies:
    billing_label, model = "nvidia", "gen-nim"
    last_usage = {}

    def __init__(self, reply):
        self.reply = reply

    def complete(self, messages, json_mode=True):
        return self.reply


def _guide_with_body_words(*counts):
    import copy
    data = copy.deepcopy(_GUIDE)
    beats = data["cuts"][0]["beats"]
    body = next(b for b in beats if b["type"] == "body")
    bodies = []
    for i, n in enumerate(counts):
        beat = dict(body, index=body["index"] + i, vo_script=" ".join(["word"] * n))
        bodies.append(beat)
    hook = beats[0]
    cta = dict(beats[-1], index=body["index"] + len(counts))
    data["cuts"][0]["beats"] = [hook, *bodies, cta]
    return json.dumps(data)


def test_a_body_beat_of_exactly_25_words_is_not_counted_as_shallow(ctx):
    """The standard path's enrich row counts body beats under 25 words (moved verbatim from main)."""
    from worker.tasks.generate import _run_standard_path_attempts
    ctx.llm = _Replies(_guide_with_body_words(24, 25))
    with patch("worker.tasks.generate.heartbeat"), \
            patch("worker.tasks.generate.get_enrichment_provider", return_value=_Replies("{}")), \
            patch("worker.tasks.generate._enrich_standard_path_guide"), \
            patch("worker.tasks.generate.score_guide", return_value=(100, [])), \
            patch("worker.tasks.generate.judge", return_value=Judgement(100, [], _PASSING_DIMENSIONS)), \
            patch("worker.tasks.generate._maybe_regenerate_caption_hashtags"):
        _run_standard_path_attempts(ctx, None)
    (ev,) = [e for e in _events(ctx.db, ctx.reel.id) if e.stage == "enrich"]
    assert ev.detail["shallow_beats"] == 1
