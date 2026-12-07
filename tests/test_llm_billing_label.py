"""The provider factories label each provider with what its calls are billed as, from the same branch
that picks the endpoint (docs/specs/2026-12-metered-llm-design.md, decision 2), and
is_nvidia_generation() reads that label (decision 9).

The truth tables below cover every combination of the three settings involved. The "old" columns are
the expressions the call sites used before the move (`"nvidia" if settings.nvidia_api_key else
"ollama"` for enrichment/judge, the old is_nvidia_generation() for generation). The generation label
never changed. The enrichment label changed in one configuration, deliberately (review round 1): no
key and LLM_BASE_URL pointed at NVIDIA by hand is now billed as NVIDIA, like generation on that URL,
instead of free.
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
    old = NVIDIA if key else OLLAMA
    manual_nvidia_without_key = not key and "nvidia" in base_url
    assert provider.billing_label == (NVIDIA if manual_nvidia_without_key else old)


@pytest.mark.parametrize("key,use_nvidia,base_url", _COMBOS)
def test_a_provider_labelled_nvidia_calls_an_nvidia_endpoint(configure, key, use_nvidia, base_url):
    """The label is set where the endpoint is picked: a provider is labelled NVIDIA exactly when it
    calls an NVIDIA url."""
    configure(key, use_nvidia, base_url)
    for provider in (llm.get_llm_provider(), llm.get_enrichment_provider()):
        assert (provider.billing_label == NVIDIA) == ("nvidia" in provider.base_url)


def test_the_constants_are_the_strings_the_cap_counts():
    assert (NVIDIA, OLLAMA) == ("nvidia", "ollama")


@pytest.mark.parametrize("url,label", [
    ("http://x", OLLAMA), ("http://localhost:11434/v1", OLLAMA),
    ("https://integrate.api.nvidia.com/v1", NVIDIA), ("http://proxy/nvidia/v1", NVIDIA),
])
def test_a_hand_built_provider_is_labelled_by_its_url(url, label):
    """Only the factories build providers in production; one built by hand without a label follows
    its URL, so an NVIDIA endpoint is never treated as free."""
    assert OllamaProvider(base_url=url, model="m").billing_label == label


def test_an_explicit_label_wins_over_the_url():
    assert OllamaProvider(base_url="http://proxy/nvidia/v1", model="m", billing_label=OLLAMA).billing_label == OLLAMA
