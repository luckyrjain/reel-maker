"""The provider factories label each provider with what its calls are billed as, from the same branch
that picks the endpoint (docs/specs/2026-12-metered-llm-design.md, decision 2), and
is_nvidia_generation() reads that label (decision 9).

Two separate rules apply to a hand-set LLM_BASE_URL (design section 7):
- the LABEL is broad (fail closed for the paid-call cap): "nvidia" anywhere in the URL, in any case,
  so NVIDIA behind a gateway path is never treated as free;
- the KEY is narrow: NVIDIA_API_KEY is sent only over https to nvidia.com or a subdomain of it, as
  parsed by httpx (the parser that opens the connection). Only generation ever sends it.
The NIM branches (NVIDIA_BASE_URL, set explicitly) are labelled and keyed as before.

The truth tables below cover every combination of the three settings involved.
"""
import itertools

import pytest

from api.config import settings
from engine.generation import llm
from engine.generation.llm import NVIDIA, OLLAMA, OllamaProvider

_LOCAL = "http://localhost:11434/v1"
_COMBOS = list(itertools.product(["", "test-key"], [False, True],
                                 [_LOCAL, "https://integrate.api.nvidia.com/v1",
                                  # any URL containing "nvidia", not only the canonical NIM one (round 11)
                                  "http://proxy.internal/nvidia/v1",
                                  "https://integrate.api.NVIDIA.com/v1"]))
# the URLs of _COMBOS that may be sent the key by the hand-set branch
_KEYED = {"https://integrate.api.nvidia.com/v1", "https://integrate.api.NVIDIA.com/v1"}


@pytest.fixture
def configure(monkeypatch):
    def apply(key, use_nvidia, base_url):
        monkeypatch.setattr(settings, "nvidia_api_key", key)
        monkeypatch.setattr(settings, "use_nvidia_for_generation", use_nvidia)
        monkeypatch.setattr(settings, "llm_base_url", base_url)
    return apply


@pytest.mark.parametrize("key,use_nvidia,base_url", _COMBOS)
def test_generation_label_and_key(configure, key, use_nvidia, base_url):
    configure(key, use_nvidia, base_url)
    nim = bool(key and use_nvidia)
    paid = nim or "nvidia" in base_url.lower()
    provider = llm.get_llm_provider()
    assert provider.billing_label == (NVIDIA if paid else OLLAMA)
    assert llm.is_nvidia_generation() is paid
    sends_key = bool(key) and (nim or base_url in _KEYED)
    assert provider._headers == ({"Authorization": f"Bearer {key}"} if sends_key else {})


@pytest.mark.parametrize("key,use_nvidia,base_url", _COMBOS)
def test_enrichment_label_and_key(configure, key, use_nvidia, base_url):
    configure(key, use_nvidia, base_url)
    provider = llm.get_enrichment_provider()
    paid = bool(key) or "nvidia" in base_url.lower()
    assert provider.billing_label == (NVIDIA if paid else OLLAMA)
    # the key goes to the NIM branch only; the hand-set LLM_BASE_URL fallback never sends it
    assert provider._headers == ({"Authorization": f"Bearer {key}"} if key else {})


@pytest.mark.parametrize("base_url", [
    "https://nvidia.com/v1",
    "https://integrate.api.nvidia.com",
    "https://integrate.api.nvidia.com/v1/",
    "https://integrate.api.nvidia.com:8443/v1",
    "HTTPS://Integrate.API.Nvidia.COM/v1",
    # NVCF hosts start with a uuid: digits and hyphens
    "https://1a2b3c4d-1111-2222-3333-444455556666.invocation.api.nvcf.nvidia.com/v2",
])
def test_the_hand_set_url_is_sent_the_key_over_https_to_an_nvidia_host(configure, base_url):
    configure("test-key", False, base_url)
    provider = llm.get_llm_provider()
    assert provider._headers == {"Authorization": "Bearer test-key"}
    assert provider.billing_label == NVIDIA


@pytest.mark.parametrize("base_url", [
    # not https
    "http://integrate.api.nvidia.com/v1",
    "http://nvidia-dgx.lan:11434/v1",
    "integrate.api.nvidia.com/v1",
    "//integrate.api.nvidia.com/v1",
    "ws://integrate.api.nvidia.com/v1",
    # "nvidia" somewhere other than the host's domain
    "https://nvidia-dgx.lan/v1",
    "https://llm-gateway.example.com/nvidia/v1",
    "https://llm-gateway.example.com/v1?upstream=nvidia.com",
    "https://llm-gateway.example.com/v1#.nvidia.com",
    "https://evilnvidia.com/v1",
    "https://nvidia-com/v1",
    "https://nvidia.com.example.com/v1",
    "https://nvidia.example.com/v1",
    "https://integrate.api.nvidia.com@example.com/v1",
    # hosts that only look like they end in nvidia.com
    "https://example.com\\.nvidia.com/v1",
    "https://example.com%2f.nvidia.com/v1",
    "https://example.com;.nvidia.com/v1",
    # a trailing dot is not the configured domain; refuse rather than guess
    "https://integrate.api.nvidia.com./v1",
    # a look-alike letter (dotless i) is a different domain
    "https://nv\u0131dia.com/nvidia/v1",
    # URLs httpx cannot parse
    "https://nvidia.com\t/v1",
    "https://\uff4evidia.com/nvidia/v1",
    # a non-UTF-8 byte in the environment variable arrives as a lone surrogate
    "https://integrate.api.nvidia.com/v1\udcff",
])
def test_the_hand_set_url_is_otherwise_sent_no_key_but_stays_billed_as_nvidia(configure, base_url):
    configure("test-key", False, base_url)
    provider = llm.get_llm_provider()
    assert provider._headers == {}
    assert provider.billing_label == NVIDIA
    assert llm.is_nvidia_generation()


@pytest.mark.parametrize("base_url", ["https://llm-gateway.example.com/NVIDIA/v1",
                                      "https://Nvidia-gateway.example.com/v1"])
def test_nvidia_behind_a_gateway_is_never_labelled_free_whatever_its_case(configure, base_url):
    configure("", False, base_url)
    assert llm.get_llm_provider().billing_label == NVIDIA
    assert llm.get_enrichment_provider().billing_label == NVIDIA


_NIM_URLS = ["https://integrate.api.nvidia.com/v1", "https://llm-gateway.example.com/v1",
             "http://nim-proxy.internal:8000/v1"]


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
        assert (provider.billing_label == NVIDIA) == (calls_nim or "nvidia" in provider.base_url.lower())


@pytest.mark.parametrize("nim_url", _NIM_URLS)
@pytest.mark.parametrize("use_nvidia", [False, True])
def test_the_key_branches_are_labelled_nvidia_whatever_the_nim_url(configure, monkeypatch, use_nvidia, nim_url):
    configure("test-key", use_nvidia, "http://localhost:11434/v1")
    monkeypatch.setattr(settings, "nvidia_base_url", nim_url)
    assert llm.get_enrichment_provider().billing_label == NVIDIA
    assert llm.get_llm_provider().billing_label == (NVIDIA if use_nvidia else OLLAMA)
    assert llm.is_nvidia_generation() is use_nvidia


@pytest.mark.parametrize("nim_url", _NIM_URLS)
def test_the_nim_branches_send_the_key_to_whatever_nvidia_base_url_says(configure, monkeypatch, nim_url):
    """NVIDIA_BASE_URL is an explicit statement of where the key goes (a gateway included); the
    https/host rule is for the hand-set LLM_BASE_URL only."""
    configure("test-key", True, _LOCAL)
    monkeypatch.setattr(settings, "nvidia_base_url", nim_url)
    for provider in (llm.get_llm_provider(), llm.get_enrichment_provider()):
        assert provider._headers == {"Authorization": "Bearer test-key"}


def _startup_warnings(monkeypatch):
    monkeypatch.setattr(llm, "check_model_available", lambda *a, **k: (True, ""))
    return llm.validate_configured_models()


def test_startup_warns_when_the_key_is_withheld_from_an_nvidia_labelled_url(configure, monkeypatch):
    configure("test-key", False, "https://user:secret@llm-gateway.example.com/nvidia/v1")
    (warning,) = _startup_warnings(monkeypatch)
    assert "NVIDIA_API_KEY is not sent" in warning
    for name in ("NVIDIA_BASE_URL", "USE_NVIDIA_FOR_GENERATION", "NVIDIA_GENERATION_MODEL"):
        assert name in warning
    # neither the key nor anything from the URL is echoed
    assert "test-key" not in warning and "secret" not in warning and "gateway.example" not in warning


def test_both_models_are_still_checked_after_the_withheld_key_warning(configure, monkeypatch):
    configure("test-key", False, "https://llm-gateway.example.com/nvidia/v1")
    monkeypatch.setattr(llm, "check_model_available", lambda *a, **k: (False, "down"))
    withheld, generation, enrichment = llm.validate_configured_models()
    assert "NVIDIA_API_KEY is not sent" in withheld
    assert generation.startswith("main generation") and enrichment.startswith("enrichment/judge")


def test_startup_warns_for_a_billed_but_unkeyed_url_even_with_no_key_set(configure, monkeypatch):
    """This row used to live in "does not warn", reasoned as "no key to withhold". The withheld
    header is not the only harm: the label is what `paid_call_count()` counts, so every free call to
    this URL is billed against MAX_PAID_LLM_CALLS_PER_REEL and generation starts failing with
    "paid-call budget exhausted" at the cap. That happens with NO key set at all, which is exactly
    when the old condition stayed silent."""
    configure("", False, "https://llm-gateway.example.com/nvidia/v1")
    (warning,) = _startup_warnings(monkeypatch)
    assert "no NVIDIA_API_KEY is set" in warning
    assert "MAX_PAID_LLM_CALLS_PER_REEL" in warning and "budget exhausted" in warning
    assert "gateway.example" not in warning      # still echoes nothing from the URL


@pytest.mark.parametrize("key,use_nvidia,base_url", [
    ("test-key", False, "https://integrate.api.nvidia.com/v1"), # sent
    ("test-key", False, _LOCAL),                                # not an NVIDIA URL
    ("test-key", True, "http://nvidia-dgx.lan/v1"),             # generation does not use LLM_BASE_URL
])
def test_startup_does_not_warn_otherwise(configure, monkeypatch, key, use_nvidia, base_url):
    configure(key, use_nvidia, base_url)
    assert _startup_warnings(monkeypatch) == []


def test_the_constants_are_the_strings_the_cap_counts():
    assert (NVIDIA, OLLAMA) == ("nvidia", "ollama")


@pytest.mark.parametrize("url,label", [
    ("http://x", OLLAMA), ("http://localhost:11434/v1", OLLAMA),
    ("https://integrate.api.nvidia.com/v1", NVIDIA), ("http://proxy/nvidia/v1", NVIDIA),
    ("http://proxy/NVIDIA/v1", NVIDIA),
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


# --- the credential on the wire, not just on the object ------------------------------------------
#
# Every other test here asserts `provider._headers`, a private attribute, and never sends a request.
# A change that left `_headers` correct and attached the key somewhere else — `params={"api_key":
# ...}`, or a field in the JSON body, both of which real providers accept — would pass the whole
# file. These two go through a real httpx client so the assertion is about what leaves the process.

def _recording_transport():
    import httpx

    seen: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(request)
        return httpx.Response(200, json={"choices": [{"message": {"content": "{}"}}], "usage": {}})

    return httpx.MockTransport(handler), seen


def _send(monkeypatch, url: str, api_key: str):
    """One real complete() call through a MockTransport, returning the request it produced."""
    import httpx

    transport, seen = _recording_transport()
    real_post = httpx.post

    def post(u, **kwargs):
        with httpx.Client(transport=transport) as client:
            return client.post(u, **kwargs)

    monkeypatch.setattr(httpx, "post", post)
    try:
        OllamaProvider(base_url=url, model="m", api_key=api_key).complete([{"role": "user", "content": "x"}])
    finally:
        monkeypatch.setattr(httpx, "post", real_post)
    assert len(seen) == 1
    return seen[0]


def test_no_credential_leaves_the_process_for_a_look_alike_host(monkeypatch):
    """The whole point of the change, asserted on the wire: a host that merely NAMES nvidia gets no
    key in the header, none in the query and none in the body."""
    request = _send(monkeypatch, "http://nvidia.evil.com/v1", "")
    body = request.content.decode()
    assert "authorization" not in {k.lower() for k in request.headers}
    assert "api_key" not in str(request.url) and "api_key" not in body
    assert "SECRET" not in body


def test_the_key_does_reach_a_real_nvidia_host_on_the_wire(monkeypatch):
    """The control. Without it the test above passes trivially for a provider that never keys
    anything."""
    request = _send(monkeypatch, "https://integrate.api.nvidia.com/v1", "SECRET")
    assert request.headers["authorization"] == "Bearer SECRET"
