"""Shared pytest fixtures."""
import os

import pytest
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker
from sqlalchemy.pool import StaticPool

from api import models


@pytest.fixture()
def db_session():
    """An isolated in-memory SQLite session with the full schema created.

    Each test gets its own engine/connection (StaticPool keeps the single
    :memory: connection alive for the session's lifetime), so tests never
    see each other's rows.
    """
    engine = create_engine(
        "sqlite:///:memory:",
        connect_args={"check_same_thread": False},
        poolclass=StaticPool,
    )
    models.Base.metadata.create_all(engine)
    SessionLocal = sessionmaker(autocommit=False, autoflush=False, bind=engine)
    db = SessionLocal()
    try:
        yield db
    finally:
        db.close()


TEST_PASSWORD = "test-password-0123456789"


@pytest.fixture(autouse=True)
def _operator_login(request, monkeypatch):
    """Set a password, and log every TestClient in, except in `real_auth` tests."""
    from fastapi.testclient import TestClient

    monkeypatch.setattr("api.config.settings.app_password", TEST_PASSWORD)
    if request.node.get_closest_marker("real_auth"):
        return
    original = TestClient.__init__

    def logged_in(self, *args, **kwargs):
        original(self, *args, **kwargs)
        self.auth = ("operator", TEST_PASSWORD)

    monkeypatch.setattr(TestClient, "__init__", logged_in)


@pytest.fixture(autouse=True)
def _permissive_media_sniffing(request, monkeypatch):
    """Make the sourcers' downloaded-bytes check accept anything, except in tests that opt in.

    `engine.render.media_policy.sniff_ok` rejects a download whose first bytes are not a real
    JPEG/PNG/GIF/WebP/TIFF image or MP4/WebM/GIF video. The hundreds of sourcer fakes elsewhere in
    the suite serve placeholder bytes (b"orig", b"video", ...), so they would all fail it for a
    reason that has nothing to do with what they test. Tests that exercise the check itself carry
    `@pytest.mark.real_media_sniffing` (see tests/test_sourcer_sniffing.py) and get the real one.
    """
    if request.node.get_closest_marker("real_media_sniffing"):
        return
    monkeypatch.setattr("engine.render.media_policy.sniff_ok", lambda kind, head: True)


@pytest.fixture(autouse=True)
def _no_real_dns_lookups(request, monkeypatch):
    """Make the sourcers' bounded DNS pre-resolution a no-op that always answers "in time".

    `engine.render.safe_fetch._dns_in_time` resolves the host of every download hop. Real lookups
    in the suite would need the network (and fail offline) for no reason: the fakes never connect.
    Tests of the gate itself carry `@pytest.mark.real_dns` (tests/test_sourcer_dns.py) and get the
    real one, with `socket.getaddrinfo` stubbed.
    """
    if request.node.get_closest_marker("real_dns"):
        return
    monkeypatch.setattr("engine.render.safe_fetch._dns_in_time", lambda host, port, timeout: True)


@pytest.fixture(autouse=True)
def _api_calls_via_httpx(request, monkeypatch):
    """Wire the sourcers' streamed API calls back to `httpx.get` / `httpx.post`, except in `real_api` tests.

    `engine.render.safe_fetch.api_get` / `api_post` stream and size-cap the Pexels / Wikipedia /
    HuggingFace API calls through the `_http_stream` seam. They keep `httpx.get`'s / `httpx.post`'s
    call signature, and ~130 older tests fake those two functions (a fake returns a response-like
    object with `.json()`, which the streaming path could not build a body from). This hands every
    such call to whatever `httpx.get` / `httpx.post` currently is (looked up at call time, so the old
    patches keep working untouched), dropping the one extra keyword, `limit`. Tests of the streaming
    path itself carry `@pytest.mark.real_api` (tests/test_sourcer_api_streaming.py).
    """
    if request.node.get_closest_marker("real_api"):
        return
    import httpx

    monkeypatch.setattr("engine.render.safe_fetch.api_get",
                        lambda url, *, limit=None, **kw: httpx.get(url, **kw))
    monkeypatch.setattr("engine.render.safe_fetch.api_post",
                        lambda url, *, limit=None, **kw: httpx.post(url, **kw))


@pytest.fixture(autouse=True)
def _permissive_image_check(request, monkeypatch):
    """Make the sourcers' "Pillow can read it and it is not enormous" check accept anything.

    `engine.render.media_policy.image_ok` decodes an image with Pillow; the suite's fakes
    serve placeholder bytes (even the "valid-looking" JPEG/PNG heads of test_sourcer_sniffing.py are not
    decodable images). Tests of the check itself carry `@pytest.mark.real_image_check`
    (tests/test_sourcer_image_check.py) and use real images.
    """
    if request.node.get_closest_marker("real_image_check"):
        return
    monkeypatch.setattr("engine.render.media_policy.image_ok", lambda source: True)



# ── the lesson fonts ─────────────────────────────────────────────────────────
#
# A lesson video is drawn with Pillow, so it needs a letter font (Andika or DejaVu) and the CBDT
# build of NotoColorEmoji. The Dockerfile and ci.yml install both; macOS ships neither, and
# Homebrew's noto-color-emoji is the COLRv1 build, which Pillow loads happily and then draws
# nothing from (see lesson_video._emoji_path, which probes a real glyph rather than trusting a
# filename). Point LEARNING_FONTS_DIR at a directory holding them to run these here.
#
# Without this, 147 tests FAILED rather than skipped, and make_lesson.py's own handler reported the
# FontMissing through the router as "the background worker could not be reached" — the wrong cause,
# which has already cost one wrong diagnosis. A suite that is red for a reason nobody can act on
# stops being read.
#
# Only a test that ACTUALLY TRIED TO DRAW is skipped. Three cheaper designs were tried first and
# each over-skipped, every time by a margin only measurable by diffing the pass list before and
# after — not by reading the code:
#
#   - skipping the five affected FILES cost 262 tests that need no font at all;
#   - calling `pytest.skip` from the patched font functions cost 20 more: `Skipped` raised inside a
#     request unwinds through TestClient's anyio portal and leaves it unusable ("This portal is not
#     running" at teardown, which CI reports as a failure), so route-driven tests had to be skipped
#     before the request — i.e. whether or not they drew;
#   - patching `_drawing` as well cost the three tests that assert a value is NOT drawable, which it
#     answers without any font.
#
# So the patched functions raise the real `FontMissing`, exactly as production does, and record that
# they were reached. The failure becomes a skip at REPORT time, which is outside the request and so
# harmless to the portal. The flag is what makes this work where the exception does not survive:
# `make_lesson.run` stamps the lesson row and the router turns it into a page, so by the time the
# test fails there is no exception left to inspect — but the flag was set at the moment of use.
_FONT_WAS_NEEDED: list[str] = []


@pytest.fixture(autouse=True)
def _note_when_a_test_needs_the_lesson_fonts(monkeypatch):
    from engine.learning import lesson_video

    _FONT_WAS_NEEDED.clear()
    if lesson_video.fonts_available():
        return
    # A skip that can hide ~165 tests must not be able to hide them WHERE THEY ARE MEANT TO RUN. CI
    # and the container install the fonts, so their absence there is a broken image, not a
    # developer's laptop — fail loudly rather than going green on nothing.
    if os.environ.get("CI"):
        raise RuntimeError(
            f"the lesson fonts are missing from {lesson_video._FONTS} in CI — the image or the "
            "install step is broken. These tests must not be skipped here."
        )

    def _missing(*_args, **_kwargs):
        _FONT_WAS_NEEDED.append("yes")
        raise lesson_video.FontMissing(
            f"the lesson fonts are not in {lesson_video._FONTS} (Andika/DejaVu + the CBDT build of "
            "NotoColorEmoji). Run this in the container, or set LEARNING_FONTS_DIR."
        )

    # NOT `_drawing`: it answers None for anything that is not a single emoji BEFORE touching a
    # font, and falls through to `_emoji_font` when it does need one.
    monkeypatch.setattr(lesson_video, "_font", _missing)
    monkeypatch.setattr(lesson_video, "_emoji_font", _missing)


@pytest.hookimpl(hookwrapper=True)
def pytest_runtest_makereport(item, call):
    """Turn a failure the missing fonts caused into a skip, once the test itself is over."""
    outcome = yield
    report = outcome.get_result()
    # "setup" as well as "call": several of these build their lesson in a FIXTURE, so the font is
    # reached before the test body runs and the result is an error rather than a failure.
    if report.when in ("setup", "call") and report.failed and _FONT_WAS_NEEDED:
        report.outcome = "skipped"
        report.longrepr = (
            str(item.fspath), (item.location[1] or 0) + 1,
            "this test draws a lesson, and the lesson fonts are not installed "
            "(set LEARNING_FONTS_DIR, or run it in the container)",
        )


@pytest.fixture(autouse=True)
def _no_missing_model_notice(request, monkeypatch):
    """What one test found out about the configured models must not show on the pages of the next."""
    import sys

    from engine.generation import llm
    monkeypatch.setattr(llm, "_missing", {})
    # Its thread would ask for models while a test that starts the app has httpx patched.
    if "api.main" in sys.modules and not request.node.get_closest_marker("real_model_watch"):
        monkeypatch.setattr("api.main._watch_models", lambda stop: None)
