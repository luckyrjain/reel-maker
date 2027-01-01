import json
import logging
import re
from typing import Protocol, runtime_checkable

import httpx

from api.config import Settings, settings


_log = logging.getLogger(__name__)


@runtime_checkable
class LLMProvider(Protocol):
    # What a call is billed as (NVIDIA or OLLAMA) and the model id; metered_call() records both.
    # Any billing_label other than exactly OLLAMA is billed as NVIDIA (fail closed for the budget).
    billing_label: str | None
    model: str | None

    def complete(self, messages: list[dict], json_mode: bool = True) -> str: ...


NVIDIA = "nvidia"
OLLAMA = "ollama"


# nvidia.com or a subdomain of it. The character class keeps out hosts that only end in the right
# text (httpx leaves "\\", "%" and ";" inside a host).
_NVIDIA_HOST = re.compile(rb"(?:[a-z0-9-]+\.)*nvidia\.com")


def _names_nvidia(url: str) -> bool:
    """For the billing label: "nvidia" anywhere in the URL, in any case. Deliberately broad (fail closed
    for the paid-call cap), so NVIDIA reached through a gateway path is not treated as free. Never use
    it to decide where a key goes."""
    return "nvidia" in url.lower()


def _may_send_nvidia_key(url: str) -> bool:
    """For a hand-set LLM_BASE_URL: True only for https to nvidia.com or a subdomain. Parsed by httpx,
    the library that sends the request, so this is the host the connection is opened to.

    Deliberately asymmetric with NVIDIA_BASE_URL, which is sent the key on any host AND any scheme,
    plain http included: that one is an explicit operator setting whose default is the real NIM
    endpoint, where LLM_BASE_URL's default is a local URL and "points at NVIDIA" is inferred from its
    text. The inference is what needs the https requirement."""
    try:
        parsed = httpx.URL(url)
    except (httpx.InvalidURL, UnicodeError):  # UnicodeError: a non-UTF-8 byte in the env var
        return False
    return parsed.scheme == "https" and _NVIDIA_HOST.fullmatch(parsed.raw_host) is not None


def unwrap_json_list(raw: str, *, lone_object_as_item: bool = False):
    """Parse a JSON reply that should be a list. Models in json_mode often wrap the list in an
    object ({"items": [...]}): an object yields its first list value ([] when it has none). With
    lone_object_as_item, an object with an "index" key is a single item ([obj]). Any other JSON value
    is returned as parsed, for the caller to judge. Raises ValueError (json.JSONDecodeError) on
    invalid JSON, and TypeError when `raw` is not a string (a reply whose content is null).
    """
    data = json.loads(raw)
    if isinstance(data, dict):
        if lone_object_as_item and "index" in data:
            return [data]
        return next((v for v in data.values() if isinstance(v, list)), [])
    return data


def _host(url: str) -> str:
    """Only the host: a base URL can carry a password."""
    try:
        return httpx.URL(url).host or "the AI service"
    except (httpx.InvalidURL, UnicodeError):
        return "the AI service"


class ModelUnavailable(httpx.HTTPStatusError):
    """The endpoint answered 404 or 410 to a completion. Its text is what the reel page shows; it stays
    an HTTPStatusError because the retry rules and the lesson maker read `response.status_code`."""


class OllamaProvider:
    def __init__(self, base_url: str, model: str, api_key: str = "", *, billing_label: str | None = None):
        self.base_url = base_url.rstrip("/")
        self.model = model
        # What a call through this provider is billed as ("nvidia" is metered, "ollama" is free). The
        # factories below set it from the same branch that picks the endpoint, so the StageEvent's
        # provider, the cost and the paid-call cap (engine/observability.paid_call_count) agree with
        # where the call actually went. Left out, it follows the URL, so a provider built by hand for
        # an NVIDIA endpoint is counted against the cap rather than treated as free.
        if billing_label is None:
            billing_label = NVIDIA if _names_nvidia(self.base_url) else OLLAMA
        self.billing_label = billing_label
        self._headers = {"Authorization": f"Bearer {api_key}"} if api_key else {}
        # Usage from the most recent complete() call (cleared before each call, so a
        # failed call never leaks a prior call's tokens into cost accounting).
        self.last_usage: dict = {}
        # Cumulative usage across every complete() call this instance has made that got a
        # reply with usage (added before the reply's content is read, so a call that then
        # fails is included). No production code reads it since Phase 8l: metered_call()
        # sums last_usage per call instead.
        self.total_usage: dict = {"prompt_tokens": 0, "completion_tokens": 0}

    def complete(self, messages: list[dict], json_mode: bool = True) -> str:
        self.last_usage = {}
        payload: dict = {
            "model": self.model,
            "messages": messages,
            "stream": False,
        }
        if json_mode:
            payload["response_format"] = {"type": "json_object"}

        resp = httpx.post(
            f"{self.base_url}/chat/completions",
            json=payload,
            headers=self._headers,
            timeout=360.0,
        )
        try:
            resp.raise_for_status()
        except httpx.HTTPStatusError as exc:
            if exc.response.status_code not in (404, 410):
                raise
            address = (" If the model is right, check the address in .env: it normally ends in /v1."
                       if exc.response.status_code == 404 else "")
            raise ModelUnavailable(
                f"The AI service at {_host(self.base_url)} does not offer the model {self.model} "
                f"(error {exc.response.status_code}). Set another model in .env, then {_restart()}.{address}", request=exc.request, response=exc.response) from exc
        data = resp.json()
        usage = data.get("usage") or {}
        self.last_usage = usage
        self.total_usage["prompt_tokens"] += usage.get("prompt_tokens") or 0
        self.total_usage["completion_tokens"] += usage.get("completion_tokens") or 0
        return data["choices"][0]["message"]["content"]


def get_llm_provider() -> LLMProvider:
    """Returns the main generation LLM. Routes to NVIDIA NIM when USE_NVIDIA_FOR_GENERATION=true."""
    if settings.nvidia_api_key and settings.use_nvidia_for_generation:
        return OllamaProvider(
            base_url=settings.nvidia_base_url,
            model=settings.nvidia_generation_model,
            api_key=settings.nvidia_api_key,
            billing_label=NVIDIA,
        )
    # LLM_BASE_URL set by hand. Two separate rules: any URL naming NVIDIA is billed as NVIDIA, but the
    # API key is passed along only over https to an nvidia.com host.
    return OllamaProvider(
        base_url=settings.llm_base_url,
        model=settings.llm_model,
        api_key=settings.nvidia_api_key if _may_send_nvidia_key(settings.llm_base_url) else "",
        billing_label=NVIDIA if _names_nvidia(settings.llm_base_url) else OLLAMA,
    )


def is_nvidia_generation() -> bool:
    """True when the main generation LLM is routed through NVIDIA NIM: read off the provider the
    factory builds, so the quality threshold and the billing label cannot drift apart."""
    return get_llm_provider().billing_label == NVIDIA


def get_enrichment_provider() -> LLMProvider:
    """
    Returns the best available provider for enrichment and judge calls.
    Prefers NVIDIA NIM (hosted, powerful) when NVIDIA_API_KEY is set;
    falls back to local Ollama otherwise.
    """
    if settings.nvidia_api_key:
        return OllamaProvider(
            base_url=settings.nvidia_base_url,
            model=settings.nvidia_enrichment_model,
            api_key=settings.nvidia_api_key,
            billing_label=NVIDIA,
        )
    # LLM_BASE_URL pointed at NVIDIA by hand: billed as NVIDIA, like the generation provider on the same
    # URL (it sends no key here, so a hosted endpoint refuses it; a key-adding proxy would bill it).
    return OllamaProvider(base_url=settings.llm_base_url, model=settings.llm_enrichment_model,
                          billing_label=NVIDIA if _names_nvidia(settings.llm_base_url) else OLLAMA)


def _plain(model: str) -> str:
    """Ollama takes "Llama3" and "library/llama3" for what it lists as "llama3:latest". A name that still
    has an owner ("mistralai/Mistral-7B", every NVIDIA name) keeps its case: others compare it exactly."""
    name = re.sub(r"^(registry\.ollama\.ai/)?(library/)?", "", model, flags=re.I).removesuffix(":latest")
    return name if "/" in name else name.lower()


def _lists(ids: set, model: str) -> bool:
    return _plain(model) in {_plain(i) for i in ids if isinstance(i, str)}


def check_model_available(base_url: str, model: str, headers: dict, timeout: float = 5.0) -> tuple[bool, str]:
    """Best-effort — never raises. (True, "") when `model` is listed at
    `{base_url}/models` (the OpenAI-compatible models endpoint both Ollama and NVIDIA
    NIM serve); (False, reason) for a timeout, a network error, a non-2xx response, or
    a response that doesn't list `model`.

    This is exactly how the NVIDIA model-catalog-drift incident documented in
    docs/product-gap-analysis-and-roadmap-2026-08.md was diagnosed after the fact
    (`qwen/qwen3-next-80b-a3b-instruct` returning 410 Gone, confirmed against NVIDIA's
    live /v1/models list) — this function runs that same check proactively, at startup,
    instead of only after every generation job has already failed one at a time.
    """
    try:
        resp = httpx.get(f"{base_url}/models", headers=headers, timeout=timeout)
        resp.raise_for_status()
        ids = {m.get("id") for m in resp.json().get("data", [])}
    except httpx.TimeoutException:
        return False, f"{base_url}/models timed out after {timeout}s"
    except Exception as exc:
        return False, f"{base_url}/models unreachable ({exc})"
    if _lists(ids, model):
        return True, ""
    sample = ", ".join(sorted(i for i in ids if isinstance(i, str))[:5]) or "(none)"
    return False, f"{model!r} not found at {base_url}/models — currently lists: {sample}"


def validate_configured_models() -> list[str]:
    """Best-effort startup check for the main generation and enrichment/judge models —
    called from api/main.py's lifespan hook. Never raises; returns one human-readable
    warning per (base_url, model) pair that isn't available, deduped so pointing both
    roles at the same local Ollama model doesn't check it twice, preceded by one warning
    when NVIDIA_API_KEY is withheld from an LLM_BASE_URL that names NVIDIA.

    A local Ollama model failing this check is routinely a false positive, not a real
    problem: this repo's own documented dev setup starts the API (terminal 1) before
    `ollama serve` (terminal 5) — see README's "Running the app". NVIDIA NIM failing it
    is a much stronger, less ignorable signal (a hosted endpoint being unreachable, or
    a model NVIDIA has deprecated out from under a fixed model-name config, isn't a
    "haven't started it yet" situation) — the message below is worded to reflect that
    difference rather than raising the same alarm level for both.
    """
    checked: set[tuple[str, str]] = set()
    warnings: list[str] = []
    generation = get_llm_provider()
    # The NIM branch always sends the key, so this is only the hand-set LLM_BASE_URL. This warning does
    # not echo the URL (it may carry credentials).
    # Not gated on a key being set. The label and the key are decided separately now, so the state
    # worth warning about is "billed as NVIDIA, not keyed" — which happens with NO key at all, and
    # costs more than a missing header: every free local call is written as a provider="nvidia"
    # StageEvent, paid_call_count() counts it, and generation then fails at
    # MAX_PAID_LLM_CALLS_PER_REEL for calls that cost nothing. A box named `nvidia-dgx.lan` is
    # enough to trigger it.
    if generation.billing_label == NVIDIA and not generation._headers:
        keyed = (
            "so NVIDIA_API_KEY is not sent with generation calls to it"
            if settings.nvidia_api_key
            else "and no NVIDIA_API_KEY is set"
        )
        warnings.append(
            "LLM_BASE_URL names NVIDIA but is not an https URL with a plain nvidia.com host name, "
            f"{keyed} — yet its calls are still counted against MAX_PAID_LLM_CALLS_PER_REEL, so "
            "generation will start failing with \"paid-call budget exhausted\" once the cap is "
            "reached. For a gateway that needs the key, set NVIDIA_BASE_URL, "
            "USE_NVIDIA_FOR_GENERATION=true and NVIDIA_GENERATION_MODEL; for a local host, take "
            "\"nvidia\" out of LLM_BASE_URL"
        )
    for label, provider in (
        ("main generation (LLM_MODEL / NVIDIA_GENERATION_MODEL)", generation),
        ("enrichment/judge (LLM_ENRICHMENT_MODEL / NVIDIA_ENRICHMENT_MODEL)", get_enrichment_provider()),
    ):
        key = (provider.base_url, provider.model)
        if key in checked:
            continue
        checked.add(key)
        ok, detail = check_model_available(provider.base_url, provider.model, provider._headers)
        if ok:
            continue
        # Worded from the billing label alone, which for a hand-set LLM_BASE_URL comes from the URL's
        # text: such a URL may be a local box, and may not be sent the key.
        hint = (
            "harmless if you haven't started `ollama serve` yet"
            if provider.billing_label != NVIDIA
            else "billed as NVIDIA — check whether this URL is sent NVIDIA_API_KEY and whether the model "
                 "was renamed/deprecated"
        )
        warnings.append(f"{label}: {detail} ({hint})")
    return warnings


# What missing_models() shows: (base_url, model) -> a sentence. Filled by refresh_missing_models().
_missing: dict[tuple[str, str], str] = {}


def missing_models() -> list[str]:
    """The notice on every operator page (ui/templates/fragments/nav.html). Never touches the network."""
    return list(_missing.values())


def refresh_missing_models(timeout: float = 5.0) -> None:
    """Ask each configured endpoint for its models and remember which configured model it lacks.

    Only a definite answer counts. An endpoint that is down, refuses, or sends something else leaves the
    last answer as it was: Ollama may not have been started yet, and a bad minute at NVIDIA is not a
    retired model. An empty list says something only about a local Ollama (nothing pulled yet).
    """
    hosted = bool(settings.nvidia_api_key)
    roles = (
        ("NVIDIA_GENERATION_MODEL" if hosted and settings.use_nvidia_for_generation else "LLM_MODEL",
         get_llm_provider()),
        ("NVIDIA_ENRICHMENT_MODEL" if hosted else "LLM_ENRICHMENT_MODEL", get_enrichment_provider()),
    )
    names: dict[tuple[str, str], list[str]] = {}
    providers = {}
    for name, provider in roles:
        key = (provider.base_url, provider.model)
        names.setdefault(key, []).append(name)
        providers[key] = provider
    for key, provider in providers.items():
        try:
            resp = httpx.get(f"{provider.base_url}/models", headers=provider._headers, timeout=timeout)
            resp.raise_for_status()
            ids = {m["id"] for m in resp.json()["data"]}
        except Exception:
            continue
        if not ids and provider.billing_label != OLLAMA:
            continue
        if _lists(ids, provider.model):
            _missing.pop(key, None)
            continue
        text = (f"The AI service at {_host(provider.base_url)} does not offer the model {provider.model}. "
                f"New reels and lessons can fail or come out worse. To fix it, {_fix(provider, names[key], ids)}")
        if key not in _missing:
            _log.warning("%s", text)
        _missing[key] = text


def _restart() -> str:
    # A container gets .env when it is created, so Docker's own "restart" keeps the old values.
    return "run `docker compose up -d`" if settings.computer_from_container else "restart the app and its workers"


def _fix(provider: LLMProvider, names: list[str], ids: set) -> str:
    """What to do about a model that is not in `ids`. Never advises a model the service does not list,
    and "update the app" only where that helps: .env is copied from .env.example with the models written
    out, so an update does not replace a retired one there."""
    lines = " and ".join(names)
    other = f"set {lines} in .env to a model it offers, then {_restart()}."
    if provider.billing_label == OLLAMA:  # only means "not NVIDIA": it can be another local server
        return f"run `ollama pull {provider.model}` if that is Ollama. Otherwise {other}"
    shipped = Settings.model_fields["nvidia_enrichment_model"].default
    if shipped in ids:
        return f"set {lines} in .env to {shipped}, then {_restart()}."
    if provider.model == shipped and names[0].startswith("NVIDIA_"):
        return f"update the app. If that does not help, {other}"
    return other
