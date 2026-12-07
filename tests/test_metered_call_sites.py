"""The wiring of the metered stages that the end-to-end characterization cannot see (review round 1 of
docs/specs/2026-12-metered-llm-design.md): the two best-effort stages are skipped once the paid-call
budget is spent, the judge is not, and the quality threshold follows the generation provider's label.
"""
import json
from types import SimpleNamespace
from unittest.mock import patch

import pytest

from api import models
from api.config import settings
from engine.generation.guide_schema import MasterGuide
from tests.test_llm_stage_events import _GUIDE, _FakeEndpoint, _reel_and_job, scenario, sf  # noqa: F401


class _MustNotBeCalled:
    billing_label, model = "nvidia", "enr-nim"

    def complete(self, messages, json_mode=True):
        raise AssertionError("a best-effort stage called the LLM after the budget was spent")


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


def _events(db, reel_id):
    return db.query(models.StageEvent).filter_by(reel_id=reel_id).all()


def test_caption_regeneration_is_skipped_once_the_budget_is_spent(ctx):
    from worker.tasks.generate import _maybe_regenerate_caption_hashtags
    guide = _guide()
    with patch("engine.observability.paid_call_count", return_value=10**6), \
            patch("worker.tasks.generate.get_enrichment_provider", return_value=_MustNotBeCalled()):
        _maybe_regenerate_caption_hashtags(ctx, guide)
    assert (guide.cuts[0].caption, guide.cuts[0].hashtags) == ("the caption", ["a", "b", "c", "d", "e"])
    assert _events(ctx.db, ctx.reel.id) == []


def test_hook_variants_are_skipped_once_the_budget_is_spent(ctx):
    from worker.tasks.generate import _maybe_generate_hook_variants
    with patch("engine.observability.paid_call_count", return_value=10**6), \
            patch("worker.tasks.generate.get_enrichment_provider", return_value=_MustNotBeCalled()):
        assert _maybe_generate_hook_variants(ctx, _guide()) == []
    assert _events(ctx.db, ctx.reel.id) == []


class _CaptionOnly:
    billing_label, model = "nvidia", "enr-nim"
    last_usage = {}

    def complete(self, messages, json_mode=True):
        return json.dumps({"caption": "a new caption", "hashtags": []})


def test_a_reply_with_too_few_hashtags_is_discarded_and_recorded_as_not_replaced(ctx):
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
        return json.dumps({k: 10 for k in ("factual_accuracy", "expertise_depth", "natural_speech",
                                           "hallucination_risk", "shareability")})


def test_the_judge_runs_and_is_recorded_even_when_the_budget_is_spent(ctx):
    """The budget is enforced before each attempt, never inside one: a judge call must not be
    skipped mid-attempt (best_effort would hand _combined_score a None to unpack)."""
    from worker.tasks.generate import _combined_score
    with patch("engine.observability.paid_call_count", return_value=10**6), \
            patch("worker.tasks.generate.get_enrichment_provider", return_value=_Judge()):
        combined, _ = _combined_score(90, [], _guide(), "c", db=ctx.db, reel_id=ctx.reel.id, attempt=2)
    assert combined == int(90 * 0.4 + 50 * 0.6)
    (ev,) = _events(ctx.db, ctx.reel.id)
    assert (ev.stage, ev.score, ev.attempt) == ("judge", 50, 2)


def test_the_quality_threshold_follows_the_generation_label(scenario, sf):  # noqa: F811
    """A combined score of 70 clears the local threshold (65) but not NVIDIA's (80): one standard
    attempt when generation is local, all three (best-of-3 accepted) when it is NVIDIA."""
    from worker.tasks.generate import generate_guide
    job_id, _ = _reel_and_job(sf, "Plain prose about the Argentina back line.", models.ReelStatus.generating,
                              models.JobType.generate)
    endpoint = _FakeEndpoint()
    with patch("httpx.post", endpoint), \
            patch("worker.tasks.generate.score_guide", return_value=(90, [])), \
            patch("worker.tasks.generate._combined_score", return_value=(70, [])):
        generate_guide(job_id)
    attempts = [c[0] for c in endpoint.calls].count("generate")
    assert attempts == (3 if settings.use_nvidia_for_generation else 1)
