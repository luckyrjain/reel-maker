"""Celery's SoftTimeLimitExceeded is an Exception subclass. Each LLM helper that degrades on failure
must still let it through: swallowing it would report a runtime-limit breach as "no result" and the
task would run on past its limit. One test per `except SoftTimeLimitExceeded: raise` clause (each
fails without its clause), next to a check that an ordinary error still degrades as before. Review
round 13 added one test per helper whose reply parsing could raise it (four helpers): a soft limit
landing while the reply is parsed propagates too.

docs/specs/2026-12-metered-llm-design.md, commit 1. C2 pinned the same rule for the sourcers in
tests/test_sourcer_soft_limit.py.
"""
import pytest
from celery.exceptions import SoftTimeLimitExceeded

from engine.generation.beat_enrichment import _enrich_batch, _make_conflict_stub
from engine.generation.context_enricher import llm_enrich
from engine.generation.guide_schema import Beat, MasterGuide, PlatformGuide
from engine.generation.hook_variants import generate_hook_variants
from engine.generation.llm_judge import judge_guide
from engine.generation.script_parser import BeatStub


class _Raising:
    def __init__(self, exc):
        self.exc = exc
        self.calls = 0

    def complete(self, messages, json_mode=True):
        self.calls += 1
        raise self.exc


def _stub():
    return BeatStub(index=0, beat_type="body", section="", player="Lionel Messi",
                    vo_script="Messi drops deep", duration_s=4.0, on_screen_text=["x"])


def _guide():
    beats = [Beat(index=i, type=t, duration_s=5, visual_direction="v", on_screen_text=["t"], vo_script="vo")
             for i, t in enumerate(("hook", "body", "cta"))]
    return MasterGuide(title="t", niche="football", cuts=[PlatformGuide(
        platform="youtube_shorts", target_length_s=30, caption="c", hashtags=list("abcde"), beats=beats)])


_HELPERS = {
    "_enrich_batch": (lambda llm: _enrich_batch([_stub()], "ctx", llm, "football"), {}),
    "_make_conflict_stub": (lambda llm: _make_conflict_stub("ctx", llm, index=0), None),
    "judge_guide": (lambda llm: judge_guide("ctx", _guide(), llm)[0], 50),
    "generate_hook_variants": (lambda llm: generate_hook_variants("A hook line", "ctx", "football", llm), []),
    "llm_enrich": (lambda llm: llm_enrich("ctx", "football", llm), None),
}


@pytest.mark.parametrize("name", sorted(_HELPERS))
def test_soft_time_limit_propagates_from_the_helper(name):
    call, _ = _HELPERS[name]
    llm = _Raising(SoftTimeLimitExceeded())
    with pytest.raises(SoftTimeLimitExceeded):
        call(llm)
    assert llm.calls == 1


@pytest.mark.parametrize("name", sorted(_HELPERS))
def test_an_ordinary_error_still_degrades_to_the_helpers_fallback(name):
    call, fallback = _HELPERS[name]
    assert call(_Raising(RuntimeError("boom"))) == fallback



class _Replying:
    def complete(self, messages, json_mode=True):
        return "{}"


# Review round 13: the clause must also cover the reply's parsing, not only complete(): each helper's
# parser is patched to raise the soft limit after a normal reply.
@pytest.mark.parametrize("name,parser", [
    ("_enrich_batch", "engine.generation.beat_enrichment.unwrap_json_list"),
    ("_make_conflict_stub", "engine.generation.beat_enrichment.json.loads"),
    ("judge_guide", "engine.generation.llm_judge.json.loads"),
    ("generate_hook_variants", "engine.generation.hook_variants.unwrap_json_list"),
])
def test_a_soft_time_limit_while_the_reply_is_parsed_propagates(name, parser):
    from unittest.mock import patch
    call, _ = _HELPERS[name]
    with patch(parser, side_effect=SoftTimeLimitExceeded()), pytest.raises(SoftTimeLimitExceeded):
        call(_Replying())
