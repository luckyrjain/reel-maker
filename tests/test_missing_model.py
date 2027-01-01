"""A configured model that its service no longer offers: the notice on every page and the reel's error."""
import asyncio
from unittest.mock import patch

import httpx
import pytest
from fastapi.testclient import TestClient

from api import main
from api.config import Settings
from engine.generation import llm
from worker.tasks.common import _error_text, is_transient_error

SHIPPED = Settings.model_fields["nvidia_enrichment_model"].default


@pytest.fixture
def config(monkeypatch):
    def set_(**values):
        base = {"nvidia_api_key": "", "use_nvidia_for_generation": False, "llm_base_url": "http://localhost:11434/v1",
                "llm_model": "qwen3:14b", "llm_enrichment_model": "qwen3:14b",
                "nvidia_base_url": "https://integrate.api.nvidia.com/v1",
                "nvidia_generation_model": SHIPPED, "nvidia_enrichment_model": SHIPPED}
        for name, value in (base | values).items():
            monkeypatch.setattr(llm.settings, name, value)
    set_()
    return set_


def _refresh(answers: dict):
    """answers: host -> list of ids, an int status, an exception, or any other JSON body."""
    asked = []

    def get(url, **kwargs):
        asked.append((url, kwargs["headers"]))
        answer = answers.get(httpx.URL(url).host, httpx.ConnectError("refused"))
        if isinstance(answer, Exception):
            raise answer
        request = httpx.Request("GET", url)
        if isinstance(answer, int):
            return httpx.Response(answer, request=request)
        body = {"data": [{"id": i} for i in answer]} if isinstance(answer, list) else answer
        return httpx.Response(200, json=body, request=request)
    with patch("engine.generation.llm.httpx.get", side_effect=get):
        llm.refresh_missing_models()
    return asked


NIM, LOCAL = "integrate.api.nvidia.com", "localhost"
HOSTED = {"nvidia_api_key": "k", "use_nvidia_for_generation": True}


def test_a_retired_hosted_model_names_the_lines_to_change_and_the_apps_own_choice(config):
    config(**HOSTED, nvidia_generation_model="nvidia/old", nvidia_enrichment_model="nvidia/old")
    asked = _refresh({NIM: [SHIPPED]})
    (text,) = llm.missing_models()
    assert "nvidia/old" in text
    assert f"set NVIDIA_GENERATION_MODEL and NVIDIA_ENRICHMENT_MODEL in .env to {SHIPPED} and restart" in text
    assert asked == [(f"https://{NIM}/v1/models", {"Authorization": "Bearer k"})], "one question, with the key"


def test_when_the_apps_own_choice_is_the_retired_one_it_says_to_update(config):
    config(**HOSTED)
    _refresh({NIM: ["nvidia/other"]})
    (text,) = llm.missing_models()
    assert "update the app, or set NVIDIA_GENERATION_MODEL and NVIDIA_ENRICHMENT_MODEL" in text


def test_each_role_is_judged_by_its_own_endpoint(config):
    config(nvidia_api_key="k", nvidia_enrichment_model="nvidia/old")
    _refresh({NIM: [SHIPPED], LOCAL: ["qwen3:14b"]})
    (text,) = llm.missing_models()
    assert "set NVIDIA_ENRICHMENT_MODEL in .env" in text and "GENERATION" not in text and "LLM_MODEL" not in text


def test_a_local_writer_beside_a_hosted_judge_names_the_local_line(config):
    config(nvidia_api_key="k")
    _refresh({NIM: [SHIPPED], LOCAL: ["other"]})
    (text,) = llm.missing_models()
    assert "set LLM_MODEL in .env" in text and "NVIDIA_" not in text


@pytest.mark.parametrize("listed", [["llama3.1:8b"], []])
def test_ollama_without_the_model_says_how_to_get_it(config, listed):
    _refresh({LOCAL: listed})
    (text,) = llm.missing_models()
    assert "run `ollama pull qwen3:14b`" in text and "LLM_MODEL and LLM_ENRICHMENT_MODEL" in text


def test_ollama_lists_a_model_without_a_tag_as_latest(config):
    config(llm_model="mine", llm_enrichment_model="mine")
    _refresh({LOCAL: ["mine:latest"]})
    assert llm.missing_models() == []
    with patch("engine.generation.llm.httpx.get", return_value=httpx.Response(
            200, json={"data": [{"id": "mine:latest"}]}, request=httpx.Request("GET", "http://x"))):
        assert llm.check_model_available("http://x", "mine", {}) == (True, "")


NO_ANSWER = [httpx.ConnectError("refused"), httpx.ReadTimeout("slow"), 401, 404, 503, [], {"data": None}, {}, ["x", {}],
             {"data": [{"name": "x"}]}]


@pytest.mark.parametrize("answer", NO_ANSWER, ids=repr)
def test_no_clear_answer_neither_raises_an_alarm_nor_withdraws_one(config, answer):
    config(**HOSTED, nvidia_generation_model="nvidia/old", nvidia_enrichment_model="nvidia/old")
    _refresh({NIM: answer if answer != ["x", {}] else {"data": ["x", {}]}})
    assert llm.missing_models() == []
    _refresh({NIM: [SHIPPED]})
    before = llm.missing_models()
    _refresh({NIM: answer if answer != ["x", {}] else {"data": ["x", {}]}})
    assert before and llm.missing_models() == before


def test_the_notice_goes_when_the_model_is_back_and_is_logged_once(config, caplog):
    with caplog.at_level("WARNING", logger=llm.__name__):
        _refresh({LOCAL: ["other"]})
        _refresh({LOCAL: ["other"]})
    assert len(caplog.records) == 1
    _refresh({LOCAL: ["qwen3:14b"]})
    assert llm.missing_models() == []


def test_a_password_in_the_address_is_not_shown(config):
    config(llm_base_url="http://me:hunter2@box.lan/v1")
    _refresh({"box.lan": ["other"]})
    (text,) = llm.missing_models()
    assert "box.lan" in text and "hunter2" not in text


def test_every_operator_page_shows_the_notice_escaped(monkeypatch):
    monkeypatch.setitem(llm._missing, ("u", "m"), "gone <b>model</b>")
    client = TestClient(main.app)
    for path in ("/", "/no-such-page"):
        page = client.get(path, headers={"accept": "text/html"}).text
        assert "gone &lt;b&gt;model&lt;/b&gt;" in page
    monkeypatch.delitem(llm._missing, ("u", "m"))
    assert 'role="alert"' not in client.get("/").text


def test_the_check_runs_again_while_the_app_runs_and_survives_an_error(monkeypatch):
    runs = []

    def check():
        runs.append(1)
        if len(runs) == 1:
            raise RuntimeError("boom")
    monkeypatch.setattr(main, "refresh_missing_models", check)
    monkeypatch.setattr(main, "MODEL_CHECK_EVERY_S", 0)

    async def go():
        task = asyncio.create_task(main._watch_models())
        for _ in range(500):
            if len(runs) >= 3:
                break
            await asyncio.sleep(0.01)
        task.cancel()
    asyncio.run(go())
    assert len(runs) >= 3


def test_starting_the_app_starts_the_check(monkeypatch):
    import threading
    started = threading.Event()
    monkeypatch.setattr(main, "validate_configured_models", list)
    monkeypatch.setattr(main, "refresh_missing_models", started.set)
    with TestClient(main.app):
        assert started.wait(5)


def _complete(status):
    provider = llm.OllamaProvider("https://me:hunter2@integrate.api.nvidia.com/v1", "nvidia/old", "key")
    response = httpx.Response(status, request=httpx.Request("POST", "https://x"))
    with patch("engine.generation.llm.httpx.post", return_value=response):
        provider.complete([])


@pytest.mark.parametrize("status", [404, 410])
def test_a_call_to_a_retired_model_says_so_in_words_and_is_not_retried(status):
    with pytest.raises(llm.ModelUnavailable) as caught:
        _complete(status)
    text = _error_text(caught.value)
    assert "integrate.api.nvidia.com does not offer the model nvidia/old" in text and ".env" in text
    assert "hunter2" not in text
    assert caught.value.response.status_code == status and not is_transient_error(caught.value)


@pytest.mark.parametrize("status,again", [(401, False), (429, True), (503, True)])
def test_other_errors_are_as_before(status, again):
    with pytest.raises(httpx.HTTPStatusError) as caught:
        _complete(status)
    assert type(caught.value) is httpx.HTTPStatusError and is_transient_error(caught.value) is again
