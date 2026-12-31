"""What every LLM stage writes to its StageEvent row, end to end on SQLite.

The real generate_guide / enrich_context tasks run through job_task with the REAL provider factories,
the real record_stage and paid_call_count; the HTTP call inside OllamaProvider is faked (plus
score_guide, and generate_guide in the context_enrich tests), so the billing label, token counts and
cost come from exactly the code that runs in production. Each fake
reply carries a distinct usage, so a token figure names the calls that produced it.

Written first, against the code before the metered-stage module (docs/specs/2026-12-metered-llm-design.md,
commit 2), as the characterization the move must keep. The move changed it only by the design's
section-5 deltas: every row now carries model_name and detail["calls"] / detail["failed_calls"], and
the standard path's enrich row, which then made no call, went from 0/0 to no token figures.

Review round 1 strengthened it: each role has its own model name and a third settings scenario
("mixed": NVIDIA key set, generation left local) gives the two roles different endpoints and labels,
so a stage handed the other role's provider is caught; the standard path's enrich stage makes a real
call; and the whole detail dict is compared, not just its keys. Later rounds (design sections 13 and
15) adjusted the fixtures; round 21 added a check on the requests rather than the rows: every JSON
stage's request asks for JSON (context_enrich's does not), and round 22 made it name the stages seen.
"""
import json
from unittest.mock import patch

import pytest
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker
from sqlalchemy.pool import StaticPool

from api import models
from api.config import settings

# (prompt_tokens, completion_tokens) per kind of call
USAGE = {
    "generate": (1000, 500),
    "judge": (300, 50),
    "enrich": (200, 40),
    "conflict": (150, 30),
    "visuals": (400, 80),
    "caption": (120, 25),
    "hooks": (110, 20),
    "context": (250, 600),
}

STRUCTURED_CONTEXT = (
    "HOOK\nWho runs this Argentina side?\n"
    "MIDFIELD\nEnzo Fernandez: Enzo controls the tempo.\n"
    "DEFENSE\nCristian Romero: Romero leads the back line.\n"
    "CTA\nFollow for more squad breakdowns.\n"
)

_GUIDE = {
    "title": "t", "niche": "football",
    "cuts": [{
        "platform": "youtube_shorts", "target_length_s": 30, "caption": "the caption",
        "hashtags": ["a", "b", "c", "d", "e"],
        "beats": [
            {"index": 0, "type": "hook", "duration_s": 5, "visual_direction": "stadium wide shot crowd",
             "on_screen_text": ["t"], "vo_script": "Who is the best defender in the world right now?"},
            {"index": 1, "type": "body", "duration_s": 10, "visual_direction": "Cristian Romero tackle",
             "on_screen_text": ["t"], "vo_script": "The back line steps up as one unit."},
            {"index": 2, "type": "cta", "duration_s": 5, "visual_direction": "stadium wide shot crowd",
             "on_screen_text": ["t"], "vo_script": "Follow for more."},
        ],
    }],
}


def _kind(messages):
    system = messages[0]["content"] if messages and messages[0]["role"] == "system" else ""
    user = messages[-1]["content"]
    if "quality judge" in system:
        return "judge"
    if "tactical_sentence" in user:
        return "enrich"
    if "'vo_script' and 'visual_direction'" in system:
        return "conflict"
    if "footage search queries" in system:
        return "visuals"
    if "social media copy" in system:
        return "caption"
    if "a list of strings" in system:
        return "hooks"
    if "content strategist" in system:
        return "context"
    return "generate"


_JUDGE = {k: 20 for k in ("factual_accuracy", "expertise_depth", "natural_speech",
                          "hallucination_risk", "shareability")}


class _Resp:
    def __init__(self, content, usage):
        self._data = {"choices": [{"message": {"content": content}}],
                      "usage": {"prompt_tokens": usage[0], "completion_tokens": usage[1]}}

    def raise_for_status(self):
        pass

    def json(self):
        return self._data


class _FakeEndpoint:
    """Stands in for httpx.post inside OllamaProvider. The first visuals call returns non-JSON, so
    the visuals stage makes two calls."""

    def __init__(self):
        self.calls = []
        self.json_requested = []   # (kind, whether the request asked for a JSON object)

    def __call__(self, url, json=None, headers=None, timeout=None):
        kind = _kind(json["messages"])
        self.calls.append((kind, url, json["model"]))
        self.json_requested.append((kind, "response_format" in json))
        replies = {
            "generate": _dumps(_GUIDE),
            "judge": _dumps(_JUDGE),
            "enrich": _dumps([{"index": i, "tactical_sentence":
                               "His positioning lets the defence push higher and win the ball back"}
                              for i in range(10)]),
            "conflict": _dumps({"vo_script": "But the full backs are exposed when the press is broken.",
                                "visual_direction": "Nahuel Molina recovering run"}),
            "visuals": _dumps([{"index": i, "visual_direction": f"shot {i} stadium crowd"} for i in range(10)]),
            "caption": _dumps({"caption": "Who runs Argentina?", "hashtags": [f"tag{i}" for i in range(15)]}),
            "hooks": _dumps(["Alt hook one?", "Alt hook two?", "Alt hook three?"]),
            "context": "Who runs Argentina right now? Enzo Fernandez and Cristian Romero, in 2026.",
        }
        if kind == "visuals" and sum(1 for c in self.calls if c[0] == "visuals") == 1:
            return _Resp("not json at all", USAGE[kind])
        return _Resp(replies[kind], USAGE[kind])


def _dumps(obj):
    return json.dumps(obj)


@pytest.fixture(params=["nvidia", "ollama", "mixed"])
def scenario(request, monkeypatch):
    """nvidia: both roles on NVIDIA. ollama: both local, no key. mixed: key set but generation left
    local, so enrichment (and the judge) go to NVIDIA and generation stays local."""
    monkeypatch.setattr(settings, "llm_base_url", "http://localhost:11434/v1")
    monkeypatch.setattr(settings, "llm_model", "gen-local")
    monkeypatch.setattr(settings, "llm_enrichment_model", "enr-local")
    monkeypatch.setattr(settings, "nvidia_generation_model", "gen-nim")
    monkeypatch.setattr(settings, "nvidia_enrichment_model", "enr-nim")
    monkeypatch.setattr(settings, "nvidia_price_per_1m_input_tokens", 1.0)
    monkeypatch.setattr(settings, "nvidia_price_per_1m_output_tokens", 2.0)
    monkeypatch.setattr(settings, "max_paid_llm_calls_per_reel", 1000)
    monkeypatch.setattr(settings, "nvidia_api_key", "" if request.param == "ollama" else "test-key")
    monkeypatch.setattr(settings, "use_nvidia_for_generation", request.param == "nvidia")
    return request.param


def _labels(scenario):
    """(generation label, enrichment label) for a scenario."""
    return {"nvidia": ("nvidia", "nvidia"), "ollama": ("ollama", "ollama"), "mixed": ("ollama", "nvidia")}[scenario]


@pytest.fixture
def sf():
    engine = create_engine("sqlite://", connect_args={"check_same_thread": False}, poolclass=StaticPool)
    models.Base.metadata.create_all(engine)
    factory = sessionmaker(bind=engine, autoflush=False)
    with patch("worker.tasks.common.SessionLocal", factory):
        yield factory


def _reel_and_job(sf, context, status, job_type):
    db = sf()
    reel = models.Reel(context=context, niche="football", status=status)
    db.add(reel)
    db.flush()
    db.add(models.Cut(reel_id=reel.id, platform=models.CutPlatform.youtube_shorts, target_length_s=30.0,
                      status=models.CutStatus.draft))
    job = models.Job(type=job_type, reel_id=reel.id, status=models.JobStatus.pending,
                     meta={"generation_path": "auto"})
    db.add(job)
    db.commit()
    ids = job.id, reel.id
    db.close()
    return ids


def _cost(label, tokens_in, tokens_out):
    if label != "nvidia" or not (tokens_in or tokens_out):
        return 0.0
    return round((tokens_in or 0) / 1e6 * 1.0 + (tokens_out or 0) / 1e6 * 2.0, 9)


def _rows(sf, reel_id):
    db = sf()
    events = db.query(models.StageEvent).filter_by(reel_id=reel_id).order_by(models.StageEvent.id).all()
    rows = [(e.stage, e.provider, e.model_name, e.tokens_in, e.tokens_out, round(e.cost_usd or 0.0, 9),
             e.ok, e.attempt, e.score, e.detail) for e in events]
    db.close()
    return rows


def _model(role):
    """The model each role's provider is configured with in the scenario (distinct per role)."""
    if role == "generation":
        return "gen-nim" if settings.use_nvidia_for_generation else "gen-local"
    return "enr-nim" if settings.nvidia_api_key else "enr-local"


#: The judge's own per-dimension scores, persisted on its StageEvent since the floors were added:
#: a refused guide has to be explainable, which means the numbers behind the refusal are kept.
_ALL_TWENTY = {
    "factual_accuracy": 20, "expertise_depth": 20, "natural_speech": 20,
    "hallucination_risk": 20, "shareability": 20,
}


def _row(stage, label, tokens, *, calls, role="enrichment", attempt=None, score=None, detail=None):
    tokens_in, tokens_out = tokens
    return (stage, label, _model(role), tokens_in, tokens_out, _cost(label, tokens_in, tokens_out),
            True, attempt, score, {**(detail or {}), "calls": calls, "failed_calls": 0})


def _times(kind, n):
    return USAGE[kind][0] * n, USAGE[kind][1] * n


def test_structured_path_stage_events(scenario, sf):
    from worker.tasks.generate import generate_guide
    job_id, reel_id = _reel_and_job(sf, STRUCTURED_CONTEXT, models.ReelStatus.generating, models.JobType.generate)
    endpoint = _FakeEndpoint()
    with patch("httpx.post", endpoint), patch("worker.tasks.generate.score_guide", return_value=(90, [])):
        generate_guide(job_id)

    gen_label, label = _labels(scenario)
    assert [c[0] for c in endpoint.calls] == [
        "enrich", "conflict", "visuals", "visuals", "caption", "judge", "hooks"]
    assert _rows(sf, reel_id) == [
        # two shallow player beats, one batch; the appended sentence leaves both under 25 words
        _row("enrich", label, USAGE["enrich"], calls=1, detail={"shallow_beats": 2, "enriched_beats": 0}),
        _row("enrich_conflict", label, USAGE["conflict"], calls=1),
        # the first visuals reply is not JSON, the second is
        _row("visuals", gen_label, _times("visuals", 2), calls=2, role="generation", detail={"attempts": 2}),
        _row("caption_hashtags", label, USAGE["caption"], calls=1),
        _row("judge", label, USAGE["judge"], calls=1, attempt=1, score=100, detail={"reasons": [], "dimensions": _ALL_TWENTY}),
        _row("hook_variants", label, USAGE["hooks"], calls=1, detail={"variant_count": 3}),
    ]


def test_standard_path_stage_events(scenario, sf):
    from worker.tasks.generate import generate_guide
    job_id, reel_id = _reel_and_job(sf, "Plain prose about the Argentina back line and its leaders.",
                                    models.ReelStatus.generating, models.JobType.generate)
    endpoint = _FakeEndpoint()
    with patch("httpx.post", endpoint), patch("worker.tasks.generate.score_guide", return_value=(90, [])):
        generate_guide(job_id)

    gen_label, label = _labels(scenario)
    assert [c[0] for c in endpoint.calls] == ["generate", "enrich", "judge", "caption", "hooks"]
    assert _rows(sf, reel_id) == [
        _row("generate", gen_label, USAGE["generate"], calls=1, role="generation", attempt=1,
             detail={"raw_len": len(json.dumps(_GUIDE))}),
        # the one short body beat names a person in its visual direction: one enrichment call
        _row("enrich", label, USAGE["enrich"], calls=1, attempt=1, detail={"shallow_beats": 1}),
        _row("judge", label, USAGE["judge"], calls=1, attempt=1, score=100, detail={"reasons": [], "dimensions": _ALL_TWENTY}),
        _row("caption_hashtags", label, USAGE["caption"], calls=1, detail={"replaced": True}),
        _row("hook_variants", label, USAGE["hooks"], calls=1, detail={"variant_count": 3}),
    ]


def test_context_enrich_stage_event(scenario, sf):
    from engine.generation.context_enricher import evaluate_context
    from worker.tasks.enrich_context import enrich_context
    job_id, reel_id = _reel_and_job(sf, "Messi.", models.ReelStatus.enriching, models.JobType.enrich)
    endpoint = _FakeEndpoint()
    with patch("httpx.post", endpoint), patch("worker.tasks.enrich_context.generate_guide"):
        enrich_context(job_id)

    score, issues = evaluate_context("Messi.")
    assert score < 60 and issues
    assert [c[0] for c in endpoint.calls] == ["context"]
    assert _rows(sf, reel_id) == [
        _row("context_enrich", _labels(scenario)[1], USAGE["context"], calls=1,
             detail={"score_before": score, "issues": issues}),
    ]


_URL = {"nvidia": "https://integrate.api.nvidia.com/v1/chat/completions",
        "ollama": "http://localhost:11434/v1/chat/completions"}


@pytest.mark.parametrize("path", ["structured", "standard"])
def test_the_endpoint_and_model_follow_the_settings(scenario, sf, path):
    """Pins which endpoint and model each role reaches, so the move cannot reroute a call."""
    from worker.tasks.generate import generate_guide
    context = STRUCTURED_CONTEXT if path == "structured" else "Plain prose about the Argentina back line."
    job_id, _ = _reel_and_job(sf, context, models.ReelStatus.generating, models.JobType.generate)
    endpoint = _FakeEndpoint()
    with patch("httpx.post", endpoint), patch("worker.tasks.generate.score_guide", return_value=(90, [])):
        generate_guide(job_id)
    gen_label, enr_label = _labels(scenario)
    gen = (_URL[gen_label], _model("generation"))
    enr = (_URL[enr_label], _model("enrichment"))
    expected = {"enrich": enr, "conflict": enr, "caption": enr, "judge": enr, "hooks": enr,
                "visuals": gen, "generate": gen}
    assert endpoint.calls
    assert all((url, model) == expected[kind] for kind, url, model in endpoint.calls)


@pytest.mark.parametrize("path", ["structured", "standard"])
def test_every_json_stage_asks_for_json(scenario, sf, path):
    """Review round 21: each JSON stage's json_mode=True reaches the request (a dropped
    response_format makes strict models answer in prose, and the stage silently falls back)."""
    from worker.tasks.generate import generate_guide
    context = STRUCTURED_CONTEXT if path == "structured" else "Plain prose about the Argentina back line."
    job_id, _ = _reel_and_job(sf, context, models.ReelStatus.generating, models.JobType.generate)
    endpoint = _FakeEndpoint()
    with patch("httpx.post", endpoint), patch("worker.tasks.generate.score_guide", return_value=(90, [])):
        generate_guide(job_id)
    expected_kinds = ({"enrich", "conflict", "visuals", "caption", "judge", "hooks"} if path == "structured"
                      else {"generate", "enrich", "judge", "caption", "hooks"})
    assert {kind for kind, _ in endpoint.json_requested} == expected_kinds
    assert all(asked for _, asked in endpoint.json_requested), endpoint.json_requested


def test_context_enrich_reaches_the_enrichment_endpoint(scenario, sf):
    from worker.tasks.enrich_context import enrich_context
    job_id, _ = _reel_and_job(sf, "Messi.", models.ReelStatus.enriching, models.JobType.enrich)
    endpoint = _FakeEndpoint()
    with patch("httpx.post", endpoint), patch("worker.tasks.enrich_context.generate_guide"):
        enrich_context(job_id)
    assert endpoint.calls == [("context", _URL[_labels(scenario)[1]], _model("enrichment"))]
    assert endpoint.json_requested == [("context", False)]   # free text (review round 21)
