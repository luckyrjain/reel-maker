"""The provider factories label each provider with what its calls are billed as, from the same branch
that picks the endpoint (docs/specs/2026-12-metered-llm-design.md, decision 2), and
is_nvidia_generation() reads that label (decision 9).

The truth tables below cover every combination of the three settings involved. The "old" columns are
the expressions the call sites used before the move (`"nvidia" if settings.nvidia_api_key else
"ollama"` for enrichment/judge, the old is_nvidia_generation() for generation), so the label cannot
have changed for any configuration.
"""
import itertools

import pytest

from api.config import settings
from engine.generation import llm
from engine.generation.llm import NVIDIA, OLLAMA, OllamaProvider

_COMBOS = list(itertools.product(["", "test-key"], [False, True],
                                 ["http://localhost:11434/v1", "https://integrate.api.nvidia.com/v1"]))


@pytest.fixture
def configure(monkeypatch):
    def apply(key, use_nvidia, base_url):
        monkeypatch.setattr(settings, "nvidia_api_key", key)
        monkeypatch.setattr(settings, "use_nvidia_for_generation", use_nvidia)
        monkeypatch.setattr(settings, "llm_base_url", base_url)
    return apply


@pytest.mark.parametrize("key,use_nvidia,base_url", _COMBOS)
def test_generation_label_matches_the_old_is_nvidia_generation(configure, key, use_nvidia, base_url):
    configure(key, use_nvidia, base_url)
    old = bool(key and use_nvidia) or "nvidia" in base_url
    provider = llm.get_llm_provider()
    assert provider.billing_label == (NVIDIA if old else OLLAMA)
    assert llm.is_nvidia_generation() is old


@pytest.mark.parametrize("key,use_nvidia,base_url", _COMBOS)
def test_enrichment_label_matches_the_old_call_site_expression(configure, key, use_nvidia, base_url):
    configure(key, use_nvidia, base_url)
    provider = llm.get_enrichment_provider()
    assert provider.billing_label == (NVIDIA if key else OLLAMA)


@pytest.mark.parametrize("key,use_nvidia,base_url", _COMBOS)
def test_a_provider_labelled_nvidia_calls_an_nvidia_endpoint(configure, key, use_nvidia, base_url):
    """The label is set where the endpoint is picked: an NVIDIA label always goes with an NVIDIA url.
    An Ollama label reaches an NVIDIA host in one configuration only, unchanged from before: the
    enrichment fallback with LLM_BASE_URL pointed at NVIDIA and no key, which sends no key and so
    cannot be billed (NVIDIA rejects it)."""
    configure(key, use_nvidia, base_url)
    for provider in (llm.get_llm_provider(), llm.get_enrichment_provider()):
        if provider.billing_label == NVIDIA:
            assert "nvidia" in provider.base_url
        elif "nvidia" in provider.base_url:
            assert not key and provider._headers == {}


def test_the_constants_are_the_strings_the_cap_counts():
    assert (NVIDIA, OLLAMA) == ("nvidia", "ollama")


def test_a_hand_built_provider_defaults_to_free():
    """Only the factories build providers in production; a provider built by hand (tests) is free."""
    assert OllamaProvider(base_url="http://x", model="m").billing_label == OLLAMA
