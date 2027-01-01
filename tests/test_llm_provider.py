"""Tests for OllamaProvider's token usage capture (engine/generation/llm.py)."""
import httpx
import pytest
from unittest.mock import MagicMock, patch

from api.config import settings
from engine.generation.llm import (
    OllamaProvider, check_model_available, validate_configured_models,
)


@pytest.fixture(autouse=True)
def _no_local_nvidia_key(monkeypatch):
    """These tests patch the providers; a developer's own NVIDIA_API_KEY (.env) must not add the
    key-withheld startup warning on top of what they assert."""
    monkeypatch.setattr(settings, "nvidia_api_key", "")


def _fake_response(content="hello", usage=None):
    resp = MagicMock()
    resp.raise_for_status.return_value = None
    resp.json.return_value = {
        "choices": [{"message": {"content": content}}],
        **({"usage": usage} if usage is not None else {}),
    }
    return resp


def test_complete_captures_last_usage():
    provider = OllamaProvider(base_url="http://x", model="m")
    usage = {"prompt_tokens": 100, "completion_tokens": 40}
    with patch("engine.generation.llm.httpx.post", return_value=_fake_response(usage=usage)):
        result = provider.complete([{"role": "user", "content": "hi"}])
    assert result == "hello"
    assert provider.last_usage == usage


def test_complete_accumulates_total_usage_across_calls():
    provider = OllamaProvider(base_url="http://x", model="m")
    with patch(
        "engine.generation.llm.httpx.post",
        return_value=_fake_response(usage={"prompt_tokens": 10, "completion_tokens": 5}),
    ):
        provider.complete([{"role": "user", "content": "a"}])
        provider.complete([{"role": "user", "content": "b"}])
    assert provider.total_usage == {"prompt_tokens": 20, "completion_tokens": 10}


def test_complete_missing_usage_defaults_to_empty():
    provider = OllamaProvider(base_url="http://x", model="m")
    with patch("engine.generation.llm.httpx.post", return_value=_fake_response(usage=None)):
        provider.complete([{"role": "user", "content": "hi"}])
    assert provider.last_usage == {}
    assert provider.total_usage == {"prompt_tokens": 0, "completion_tokens": 0}


def test_failed_call_clears_last_usage_and_does_not_add_to_total():
    """A failed call must not leak a prior call's tokens into cost accounting."""
    provider = OllamaProvider(base_url="http://x", model="m")
    ok_resp = _fake_response(usage={"prompt_tokens": 10, "completion_tokens": 5})
    with patch("engine.generation.llm.httpx.post", return_value=ok_resp):
        provider.complete([{"role": "user", "content": "a"}])
    assert provider.last_usage == {"prompt_tokens": 10, "completion_tokens": 5}

    failing_resp = MagicMock()
    failing_resp.raise_for_status.side_effect = RuntimeError("boom")
    with patch("engine.generation.llm.httpx.post", return_value=failing_resp):
        try:
            provider.complete([{"role": "user", "content": "b"}])
        except RuntimeError:
            pass

    assert provider.last_usage == {}
    assert provider.total_usage == {"prompt_tokens": 10, "completion_tokens": 5}


# ── check_model_available / validate_configured_models ──────────────────────────

def _models_response(ids):
    resp = MagicMock()
    resp.raise_for_status.return_value = None
    resp.json.return_value = {"data": [{"id": i} for i in ids]}
    return resp


def test_check_model_available_true_when_model_is_listed():
    with patch("engine.generation.llm.httpx.get", return_value=_models_response(["qwen3:14b", "llama3.1:8b"])):
        ok, detail = check_model_available("http://x", "qwen3:14b", {})
    assert ok is True
    assert detail == ""


def test_check_model_available_false_when_model_is_not_listed():
    with patch("engine.generation.llm.httpx.get", return_value=_models_response(["llama3.1:8b"])):
        ok, detail = check_model_available("http://x", "qwen3:14b", {})
    assert ok is False
    assert "qwen3:14b" in detail and "llama3.1:8b" in detail


def test_check_model_available_false_on_timeout():
    with patch("engine.generation.llm.httpx.get", side_effect=httpx.TimeoutException("slow")):
        ok, detail = check_model_available("http://x", "m", {}, timeout=2.0)
    assert ok is False
    assert "timed out" in detail


def test_check_model_available_false_on_network_error_never_raises():
    with patch("engine.generation.llm.httpx.get", side_effect=httpx.ConnectError("refused")):
        ok, detail = check_model_available("http://x", "m", {})
    assert ok is False
    assert "unreachable" in detail


def test_check_model_available_false_on_non_2xx():
    resp = MagicMock()
    resp.raise_for_status.side_effect = httpx.HTTPStatusError("404", request=MagicMock(), response=MagicMock())
    with patch("engine.generation.llm.httpx.get", return_value=resp):
        ok, detail = check_model_available("http://x", "m", {})
    assert ok is False


def test_check_model_available_handles_non_string_ids_without_raising():
    """A nonstandard OpenAI-compatible proxy can return a non-string `id` (e.g. an
    int). This must degrade to (False, reason) like every other failure mode, not
    raise TypeError out of the sorted()/join() call building the sample list."""
    resp = MagicMock()
    resp.raise_for_status.return_value = None
    resp.json.return_value = {"data": [{"id": 12345}, {"id": "qwen3:14b"}, {"id": None}]}
    with patch("engine.generation.llm.httpx.get", return_value=resp):
        ok, detail = check_model_available("http://x", "missing-model", {})
    assert ok is False
    assert "qwen3:14b" in detail


def test_validate_configured_models_empty_when_both_available():
    with (
        patch("engine.generation.llm.get_llm_provider",
              return_value=OllamaProvider(base_url="http://a", model="gen-model")),
        patch("engine.generation.llm.get_enrichment_provider",
              return_value=OllamaProvider(base_url="http://a", model="enrich-model")),
        patch("engine.generation.llm.httpx.get", return_value=_models_response(["gen-model", "enrich-model"])),
    ):
        assert validate_configured_models() == []


def test_validate_configured_models_dedupes_identical_base_url_and_model():
    """Both roles pointed at the same local Ollama model — must ping it once, not twice."""
    calls = []

    def fake_get(url, **kwargs):
        calls.append(url)
        return _models_response([])  # never listed -> always a miss, to prove dedup by call count

    with (
        patch("engine.generation.llm.get_llm_provider",
              return_value=OllamaProvider(base_url="http://a", model="same-model")),
        patch("engine.generation.llm.get_enrichment_provider",
              return_value=OllamaProvider(base_url="http://a", model="same-model")),
        patch("engine.generation.llm.httpx.get", side_effect=fake_get),
    ):
        warnings = validate_configured_models()
    assert len(calls) == 1
    assert len(warnings) == 1


def test_validate_configured_models_local_ollama_hint_differs_from_nvidia_hint():
    with (
        patch("engine.generation.llm.get_llm_provider",
              return_value=OllamaProvider(base_url="http://localhost:11434/v1", model="m1")),
        patch("engine.generation.llm.get_enrichment_provider",
              return_value=OllamaProvider(base_url="https://integrate.api.nvidia.com/v1", model="m2")),
        patch("engine.generation.llm.httpx.get", return_value=_models_response([])),
    ):
        warnings = validate_configured_models()
    assert len(warnings) == 2
    ollama_warning = next(w for w in warnings if "m1" in w)
    nvidia_warning = next(w for w in warnings if "m2" in w)
    assert "ollama serve" in ollama_warning
    assert "NVIDIA_API_KEY" in nvidia_warning



def _model_hint(warnings: list[str]) -> str:
    """The model-availability hint, which is what these two tests are about.

    A URL that names NVIDIA without being keyed also draws the paid-cap warning (it is billed against
    MAX_PAID_LLM_CALLS_PER_REEL either way), so `(warning,) = ...` would unpack two and fail for a
    reason that has nothing to do with the hint's wording.
    """
    hints = [w for w in warnings if w.startswith(("main generation", "enrichment/judge"))]
    assert len(hints) == 1, warnings
    return hints[0]


@pytest.mark.parametrize("base_url,label,expected", [
    ("https://llm-gateway.example.com/v1", "nvidia", "NVIDIA_API_KEY"),  # NIM behind a gateway URL
    ("http://localhost:11434/v1", None, "ollama serve"),
])
def test_validate_configured_models_hint_follows_the_providers_billing_label(base_url, label, expected):
    provider = OllamaProvider(base_url=base_url, model="m1", billing_label=label)
    with (
        patch("engine.generation.llm.get_llm_provider", return_value=provider),
        patch("engine.generation.llm.get_enrichment_provider", return_value=provider),
        patch("engine.generation.llm.httpx.get", return_value=_models_response([])),
    ):
        warning = _model_hint(validate_configured_models())
    assert expected in warning


def test_the_hint_for_a_local_box_naming_nvidia_does_not_call_it_hosted():
    """The label comes from the URL's text, so it cannot promise a hosted endpoint or that the key
    went there."""
    provider = OllamaProvider(base_url="http://nvidia-dgx.lan:11434/v1", model="m1")
    with (
        patch("engine.generation.llm.get_llm_provider", return_value=provider),
        patch("engine.generation.llm.get_enrichment_provider", return_value=provider),
        patch("engine.generation.llm.httpx.get", return_value=_models_response([])),
    ):
        warning = _model_hint(validate_configured_models())
    assert "hosted" not in warning
    assert "billed as NVIDIA" in warning and "whether this URL is sent NVIDIA_API_KEY" in warning


@pytest.mark.parametrize("data_usage,expected_last", [
    (None, {}),
    ({"prompt_tokens": None, "completion_tokens": None}, {"prompt_tokens": None, "completion_tokens": None}),
], ids=["null-usage", "null-figures"])
def test_complete_tolerates_a_null_usage_or_null_figures(data_usage, expected_last):
    """Review round 15: a null `usage` (not just a missing key) and null figures never fail the call."""
    provider = OllamaProvider(base_url="http://x", model="m")
    resp = MagicMock()
    resp.raise_for_status.return_value = None
    resp.json.return_value = {"choices": [{"message": {"content": "hello"}}], "usage": data_usage}
    with patch("engine.generation.llm.httpx.post", return_value=resp):
        assert provider.complete([{"role": "user", "content": "hi"}]) == "hello"
    assert provider.last_usage == expected_last
    assert provider.total_usage == {"prompt_tokens": 0, "completion_tokens": 0}
