"""The provider factories label each provider with what its calls are billed as, from the same branch
that picks the endpoint (docs/specs/2026-12-metered-llm-design.md, decision 2), and
is_nvidia_generation() reads that label (decision 9).

The truth tables below cover every combination of the three settings involved. The "old" columns are
the expressions the call sites used before the move (`"nvidia" if settings.nvidia_api_key else
"ollama"` for enrichment/judge, the old is_nvidia_generation() for generation). The generation label
never changed. The enrichment label changed in one configuration, deliberately (review round 1): no
key and LLM_BASE_URL pointed at NVIDIA by hand is now billed as NVIDIA, like generation on that URL,
instead of free. "nvidia" in the URL is matched case-sensitively, as on main (review round 15).
"""
import itertools

import pytest

from api.config import settings
from engine.generation import llm
from engine.generation.llm import NVIDIA, OLLAMA, OllamaProvider

_COMBOS = list(itertools.product(["", "test-key"], [False, True],
                                 ["http://localhost:11434/v1", "https://integrate.api.nvidia.com/v1",
                                  # any URL containing "nvidia", not only the canonical NIM one (round 11)
                                  "http://proxy.internal/nvidia/v1",
                                  # case-sensitive, as on main: an upper-case URL is labelled ollama and
                                  # sent no key (review round 15 reverted round 13's case rule, which
                                  # sent the key to any host naming NVIDIA in any case; design section 7)
                                  "https://integrate.api.NVIDIA.com/v1"]))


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
    # the key goes wherever an NVIDIA endpoint is called (the NIM branch or a hand-set NVIDIA URL)
    assert provider._headers == ({"Authorization": f"Bearer {key}"} if key and old else {})


@pytest.mark.parametrize("key,use_nvidia,base_url", _COMBOS)
def test_enrichment_label_matches_the_old_call_site_expression(configure, key, use_nvidia, base_url):
    configure(key, use_nvidia, base_url)
    provider = llm.get_enrichment_provider()
    old = NVIDIA if key else OLLAMA
    manual_nvidia_without_key = not key and "nvidia" in base_url
    assert provider.billing_label == (NVIDIA if manual_nvidia_without_key else old)
    # the key goes to the NIM branch only; the hand-set LLM_BASE_URL fallback never sends it
    assert provider._headers == ({"Authorization": f"Bearer {key}"} if key else {})


_NIM_URLS = ["https://integrate.api.nvidia.com/v1", "https://llm-gateway.example.com/v1"]


@pytest.mark.parametrize("nim_url", _NIM_URLS)
@pytest.mark.parametrize("key,use_nvidia,base_url", _COMBOS)
def test_a_provider_is_labelled_nvidia_exactly_when_it_calls_the_nim_endpoint_or_an_nvidia_url(
        configure, monkeypatch, key, use_nvidia, base_url, nim_url):
    """The label is set where the endpoint is picked, not guessed from the URL: the NIM branch is
    NVIDIA even behind a gateway whose URL does not say "nvidia" (review round 5)."""
    configure(key, use_nvidia, base_url)
    monkeypatch.setattr(settings, "nvidia_base_url", nim_url)
    for provider in (llm.get_llm_provider(), llm.get_enrichment_provider()):
        calls_nim = provider.base_url == nim_url.rstrip("/")
        assert (provider.billing_label == NVIDIA) == (calls_nim or "nvidia" in provider.base_url)


@pytest.mark.parametrize("nim_url", _NIM_URLS)
@pytest.mark.parametrize("use_nvidia", [False, True])
def test_the_key_branches_are_labelled_nvidia_whatever_the_nim_url(configure, monkeypatch, use_nvidia, nim_url):
    configure("test-key", use_nvidia, "http://localhost:11434/v1")
    monkeypatch.setattr(settings, "nvidia_base_url", nim_url)
    assert llm.get_enrichment_provider().billing_label == NVIDIA
    assert llm.get_llm_provider().billing_label == (NVIDIA if use_nvidia else OLLAMA)
    assert llm.is_nvidia_generation() is use_nvidia


def test_the_constants_are_the_strings_the_cap_counts():
    assert (NVIDIA, OLLAMA) == ("nvidia", "ollama")


@pytest.mark.parametrize("url,label", [
    ("http://x", OLLAMA), ("http://localhost:11434/v1", OLLAMA),
    ("https://integrate.api.nvidia.com/v1", NVIDIA), ("http://proxy/nvidia/v1", NVIDIA),
    ("http://proxy/NVIDIA/v1", OLLAMA),   # case-sensitive, as on main (design section 7)
])
def test_a_hand_built_provider_is_labelled_by_its_url(url, label):
    """Only the factories build providers in production; one built by hand without a label follows
    its URL, so an NVIDIA endpoint is never treated as free."""
    assert OllamaProvider(base_url=url, model="m").billing_label == label


def test_an_explicit_label_wins_over_the_url():
    assert OllamaProvider(base_url="http://proxy/nvidia/v1", model="m", billing_label=OLLAMA).billing_label == OLLAMA


@pytest.mark.parametrize("label", ["", "custom", "Ollama", "NVIDIA"])
def test_an_explicit_label_is_kept_as_given(label):
    """The provider stores what it is told; metered_call decides what that is billed as."""
    assert OllamaProvider("http://h/v1", "m", billing_label=label).billing_label == label
