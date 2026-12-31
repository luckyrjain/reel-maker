"""Tests for api/auth.py — nothing is reachable without the login except two guarded routes."""
import time
from pathlib import Path

import pytest
import yaml
from fastapi.testclient import TestClient
from starlette.routing import Mount, Route

from api.auth import SIGNED_VIDEO_TTL_S, signed_video_path
from api.db import get_db
from api.main import app
from tests.conftest import TEST_PASSWORD

pytestmark = pytest.mark.real_auth
LOGIN = ("anyone", TEST_PASSWORD)


@pytest.fixture()
def client(db_session):
    app.dependency_overrides[get_db] = lambda: db_session
    with TestClient(app, follow_redirects=False) as c:
        yield c
    app.dependency_overrides.clear()


def _all_routes(routes, prefix=""):
    for route in routes:
        if isinstance(route, Mount):
            yield "GET", f"{prefix}{route.path}/main.css"
        elif isinstance(route, Route):
            for method in route.methods:
                path = prefix + route.path.replace("{provider}", "youtube")
                for name in route.param_convertors:
                    path = path.replace("{%s}" % name, "1")
                yield method, path
        else:  # newer FastAPI keeps included routers nested
            nested = getattr(route, "original_router", None)
            assert nested is not None, f"unrecognised route type {route!r}"
            yield from _all_routes(nested.routes, prefix + route.include_context.prefix)


def test_every_route_needs_the_login(client):
    routes = set(_all_routes(app.routes))
    assert ("POST", "/api/cuts/1/publish") in routes and len(routes) > 25
    open_routes = {(m, p) for m, p in routes if client.request(m, p).status_code != 401}
    assert open_routes <= {("GET", "/api/credentials/youtube/callback")}


@pytest.mark.parametrize("auth", [("operator", "wrong"), ("operator", ""), (TEST_PASSWORD, "")])
def test_wrong_login_is_refused(client, auth):
    assert client.get("/", auth=auth).status_code == 401


@pytest.mark.parametrize("header", ["Basic", "Basic !!!", "Basic bm9jb2xvbg==", f"Bearer {TEST_PASSWORD}"])
def test_malformed_login_is_refused(client, header):
    assert client.get("/", headers={"Authorization": header}).status_code == 401


def test_right_password_is_accepted(client):
    assert client.get("/", auth=LOGIN).status_code == 200


@pytest.mark.parametrize("password", ["", "short"])
def test_missing_or_short_password_locks_everything(client, monkeypatch, password):
    monkeypatch.setattr("api.config.settings.app_password", password)
    assert client.get("/", auth=("operator", password)).status_code == 503
    with pytest.raises(ValueError):
        signed_video_path(1)


def test_oauth_callback_is_reachable_but_needs_a_valid_state(client):
    r = client.get("/api/credentials/youtube/callback?code=x&state=forged")
    assert r.status_code == 400 and "state" in r.text


def test_signed_video_link_opens_only_that_cut(client):
    link = signed_video_path(1)
    assert client.get(link).status_code == 404  # past the login; no such cut in the test DB
    assert client.head(link).status_code == 405  # past the login; the route is GET only
    assert client.get(link.replace("/cuts/1/", "/cuts/2/")).status_code == 401
    assert client.get(link.replace("/video", "/subtitles")).status_code == 401
    assert client.get(link[:-1] + ("0" if link[-1] != "0" else "1")).status_code == 401
    assert client.post(link).status_code == 401


def test_signed_video_link_expires_and_cannot_be_extended(client):
    old = signed_video_path(1, now=time.time() - SIGNED_VIDEO_TTL_S - 5)
    assert client.get(old).status_code == 401
    expires = old.split("expires=")[1].split("&")[0]
    assert client.get(old.replace(expires, str(int(time.time()) + 999))).status_code == 401


@pytest.mark.parametrize("headers", [
    {"Origin": "https://evil.example"}, {"Origin": "null"},
    {"Sec-Fetch-Site": "cross-site"}, {"Sec-Fetch-Site": "same-site"},
])
def test_cross_site_change_is_refused_even_with_the_login(client, headers):
    assert client.post("/api/cuts/1/publish", auth=LOGIN, headers=headers).status_code == 403


@pytest.mark.parametrize("headers", [
    {}, {"Origin": "http://testserver", "Sec-Fetch-Site": "same-origin"},
])
def test_own_pages_and_curl_can_make_changes(client, headers):
    assert client.post("/api/cuts/1/publish", auth=LOGIN, headers=headers).status_code == 404


def test_compose_publishes_ports_to_this_machine_only():
    """The one exception is the child app's HTTPS proxy, which starts only when asked for (NET-1)."""
    services = yaml.safe_load((Path(__file__).parent.parent / "docker-compose.yml").read_text())["services"]
    open_ports = {name: s["ports"] for name, s in services.items()
                  if not all(str(p).startswith("127.0.0.1:") for p in s.get("ports", []))}
    assert open_ports == {"proxy": ["443:443"]} and services["proxy"]["profiles"] == ["learning"]
    assert "env_file" not in services["child"]  # the child app never holds the operator's secrets
    proxy = (Path(__file__).parent.parent / "Caddyfile").read_text()
    assert proxy.count("reverse_proxy") == 1 and "child:8100" in proxy


def test_no_other_page_can_show_this_app_inside_itself(client):
    for r in (client.get("/"), client.get("/", headers={"Authorization": "Basic x"})):
        assert r.headers["X-Frame-Options"] == "DENY" and "frame-ancestors 'none'" in r.headers["Content-Security-Policy"]


@pytest.mark.parametrize("url, found", [
    ("http://localhost:11434/v1", "http://host.docker.internal:11434/v1"), ("http://127.0.0.1:11434/v1", "http://host.docker.internal:11434/v1"),
    ("https://localhost.example.com/v1", "https://localhost.example.com/v1"), ("https://api.example.com/v1", "https://api.example.com/v1")])
def test_ollama_on_this_computer_is_found_from_a_container(url, found):
    from api.config import Settings
    assert Settings(_env_file=None, llm_base_url=url, computer_from_container="host.docker.internal").llm_base_url == found
    assert Settings(_env_file=None, llm_base_url=url, computer_from_container="").llm_base_url == url
