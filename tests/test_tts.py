"""Tests for TTS provider selection.

The default used to be "chatterbox", which matches no implementation and fell
through to SilentProvider. Because SilentProvider returns one fixed 1 s file for
every beat, render_cut's "override duration_s with measured audio length" step
then collapsed a 45 s reel to ~1 s per beat — a silent, truncated video that the
pipeline still reported as `done`.
"""
import asyncio
from pathlib import Path
from unittest.mock import patch

import pytest
from celery.exceptions import SoftTimeLimitExceeded

from api.config import Settings
from engine.render.tts import EdgeTTSProvider, SilentProvider, get_tts_provider


def test_default_provider_is_a_real_engine():
    """The shipped default must produce audio, not silently degrade to silence."""
    assert Settings.model_fields["tts_provider"].default == "edge"


def test_unknown_provider_falls_back_to_silent(tmp_path):
    with patch("engine.render.tts.settings") as mock_settings:
        mock_settings.tts_provider = "chatterbox"
        assert isinstance(get_tts_provider(tmp_path), SilentProvider)


def test_edge_provider_selected_when_configured(tmp_path):
    pytest.importorskip("edge_tts")
    with patch("engine.render.tts.settings") as mock_settings:
        mock_settings.tts_provider = "edge"
        assert isinstance(get_tts_provider(tmp_path), EdgeTTSProvider)


# ── per-reel voice override ──────────────────────────────────────────────────

def test_curated_voice_is_threaded_through_to_edge_provider(tmp_path):
    pytest.importorskip("edge_tts")
    with patch("engine.render.tts.settings") as mock_settings:
        mock_settings.tts_provider = "edge"
        provider = get_tts_provider(tmp_path, voice="en-US-JennyNeural")
    assert isinstance(provider, EdgeTTSProvider)
    assert provider.voice == "en-US-JennyNeural"


def test_no_voice_uses_the_provider_default(tmp_path):
    pytest.importorskip("edge_tts")
    with patch("engine.render.tts.settings") as mock_settings:
        mock_settings.tts_provider = "edge"
        provider = get_tts_provider(tmp_path, voice=None)
    assert provider.voice == EdgeTTSProvider.DEFAULT_VOICE


def test_uncurated_voice_falls_back_to_the_default_instead_of_reaching_edge_tts(tmp_path):
    """Defense in depth — api/routers/reels.py already validates against
    CURATED_EDGE_VOICES before storing Reel.tts_voice, but get_tts_provider() must
    not blindly forward an arbitrary string to edge_tts.Communicate() either."""
    pytest.importorskip("edge_tts")
    with patch("engine.render.tts.settings") as mock_settings:
        mock_settings.tts_provider = "edge"
        provider = get_tts_provider(tmp_path, voice="not-a-real-voice")
    assert provider.voice == EdgeTTSProvider.DEFAULT_VOICE


def test_tts_provider_kokoro_without_kokoro_falls_back_to_edge(tmp_path, monkeypatch, caplog):
    """The branch that actually runs on every machine WITHOUT kokoro — which is CI, the container and
    any host on Python 3.13+, since kokoro declares `requires_python = <3.13`. It had no test, while
    the branch that cannot run there (below) had one.

    `sys.modules["kokoro"] = None` is what makes `import kokoro` raise ImportError even where the
    package is installed, so this asserts the fallback rather than merely the absence of kokoro."""
    import logging
    import sys

    pytest.importorskip("edge_tts")
    monkeypatch.setitem(sys.modules, "kokoro", None)
    with caplog.at_level(logging.WARNING, logger="engine.render.tts"):
        with patch("engine.render.tts.settings") as mock_settings:
            mock_settings.tts_provider = "kokoro"
            mock_settings.edge_voice = ""
            provider = get_tts_provider(tmp_path, voice="en-GB-RyanNeural")

    assert isinstance(provider, EdgeTTSProvider), "kokoro missing must fall through to edge, not silence"
    assert provider.voice == "en-GB-RyanNeural", "and the per-reel edge voice still applies"
    assert "kokoro is not installed" in caplog.text, "the operator has to be told why"


def test_voice_override_is_ignored_for_kokoro(tmp_path):
    """Kokoro's voice IDs (e.g. 'af_heart') are a different namespace than edge-tts's —
    an edge voice name must never reach KokoroProvider.

    Skipped wherever kokoro is absent, which is everywhere this project runs today: it declares
    `requires_python = <3.13,>=3.10` and the venv here is 3.14. `get_tts_provider` does a real
    `import kokoro`, so there is no way to exercise this branch without the package — the
    fallback above is the half that can be tested everywhere, and now is."""
    pytest.importorskip("kokoro")
    with patch("engine.render.tts.settings") as mock_settings:
        mock_settings.tts_provider = "kokoro"
        provider = get_tts_provider(tmp_path, voice="en-US-JennyNeural")
    assert provider.voice == "af_heart"   # KokoroProvider's own default, untouched


def test_silent_provider_returns_one_shared_file(tmp_path):
    """Why render_cut must not measure SilentProvider output for beat durations."""
    provider = SilentProvider(tmp_path)
    assert provider.synthesize("a long beat of narration") == provider.synthesize("short")


# ── one speed for the whole reel ──────────────────────────────────────────


@pytest.mark.parametrize("lengths, planned, rate", [
    ([14.0, 6.0], [10.0, 10.0], None),            # one long, one short: together they fit
    ([11.5, 11.5], [10.0, 10.0], None),           # 15% is still fine
    ([11.6, 11.6], [10.0, 10.0], "+16%"),
    ([8.0, 8.0], [10.0, 10.0], "-20%"),
    ([20.0, 4.0], [10.0, 10.0], "+20%"),          # the sum counts, not the average of each beat
    ([14.0, 14.0], [10.0, 10.0], "+25%"),         # never more than 25%
    ([3.0, 3.0], [10.0, 10.0], "-25%"),
    ([12.0, None], [10.0, 40.0], "+20%"),         # what cannot be measured counts on neither side
    ([None, None], [10.0, 10.0], None),
    ([0.5, 0.5], [0.0, 0.0], None),
])
def test_all_beats_get_the_same_speed(tmp_path, lengths, planned, rate):
    provider = EdgeTTSProvider(tmp_path)
    paths = [tmp_path / "a.mp3", tmp_path / "b.mp3"]
    with (patch("engine.render.tts.audio_duration", side_effect=lambda path: lengths[paths.index(path)]),
          patch.object(provider, "synthesize", side_effect=lambda text, rate: tmp_path / f"{text}{rate}") as made):
        fitted = provider.fit_to_length(["one", "two"], paths, planned)
    if rate is None:
        assert fitted == paths and not made.called
    else:
        assert fitted == [tmp_path / f"one{rate}", tmp_path / f"two{rate}"]


@pytest.mark.parametrize("error", [ConnectionError("down"), SoftTimeLimitExceeded()])
def test_a_failure_half_way_keeps_normal_speed_for_every_beat(tmp_path, error):
    provider = EdgeTTSProvider(tmp_path)
    paths = [tmp_path / "a.mp3", tmp_path / "b.mp3"]
    with (patch("engine.render.tts.audio_duration", return_value=14.0),
          patch.object(provider, "synthesize", side_effect=[tmp_path / "fast.mp3", error])):
        if isinstance(error, SoftTimeLimitExceeded):
            with pytest.raises(SoftTimeLimitExceeded):
                provider.fit_to_length(["one", "two"], paths, [10.0, 10.0])
        else:
            assert provider.fit_to_length(["one", "two"], paths, [10.0, 10.0]) == paths


# ── synthesize() network hang/failure hardening ──────────────────────────


# What edge-tts writes: one JSON object per word, times in units of 100 ns
_WORDS = ('{"type": "WordBoundary", "offset": 1000000, "duration": 4000000, "text": "hello"}\n'
          '{"type": "WordBoundary", "offset": 6250000, "duration": 4000000, "text": "world"}\n')


def test_synthesize_writes_atomically_no_tmp_file_left_behind(tmp_path):
    pytest.importorskip("edge_tts")
    provider = EdgeTTSProvider(tmp_path)

    class FakeCommunicate:
        def __init__(self, text, voice, rate="+0%", boundary=None):
            pass

        async def save(self, path, words):
            Path(path).write_bytes(b"fake-mp3")
            Path(words).write_text(_WORDS)

    with patch("edge_tts.Communicate", FakeCommunicate):
        out = provider.synthesize("hello world")

    assert out.exists()
    assert out.read_bytes() == b"fake-mp3"
    assert not out.with_suffix(out.suffix + ".tmp").exists()


def test_synthesize_cleans_up_tmp_file_when_the_final_replace_fails(tmp_path):
    """A successful download followed by a failed rename (disk full, permission
    error) must not leak the `.tmp` file — `tmp.replace(out)` has to be inside
    the same try/except as the write, not after it. Discriminates true atomic
    write from a version that only guards the download step: on a version where
    `tmp.replace(out)` sits outside the try/except, this scenario leaks the
    `.tmp` file because nothing ever cleans it up."""
    pytest.importorskip("edge_tts")
    provider = EdgeTTSProvider(tmp_path)

    class FakeCommunicate:
        def __init__(self, text, voice, rate="+0%", boundary=None):
            pass

        async def save(self, path, words):
            Path(path).write_bytes(b"fake-mp3")
            Path(words).write_text(_WORDS)

    with patch("edge_tts.Communicate", FakeCommunicate), \
         patch("pathlib.Path.replace", side_effect=OSError("disk full")):
        with pytest.raises(OSError):
            provider.synthesize("hello world")

    leftovers = list(tmp_path.glob("*.mp3")) + list(tmp_path.glob("*.tmp"))
    assert leftovers == [], f"leftover file(s) after a failed rename: {leftovers}"


def test_synthesize_retries_once_after_a_timeout(tmp_path):
    """A hung connection to the edge-tts endpoint must not block forever —
    it gets one retry after SYNTH_TIMEOUT_S, not an indefinite stall."""
    pytest.importorskip("edge_tts")
    provider = EdgeTTSProvider(tmp_path)
    provider.SYNTH_TIMEOUT_S = 0.05
    attempts = []

    class FakeCommunicate:
        def __init__(self, text, voice, rate="+0%", boundary=None):
            pass

        async def save(self, path, words):
            attempts.append(1)
            if len(attempts) == 1:
                await asyncio.sleep(1)  # exceeds SYNTH_TIMEOUT_S, forces a timeout
            Path(path).write_bytes(b"fake-mp3")
            Path(words).write_text(_WORDS)

    with patch("edge_tts.Communicate", FakeCommunicate):
        out = provider.synthesize("hello world")

    assert len(attempts) == 2, "expected exactly one retry after the timeout"
    assert out.exists()


def test_synthesize_failed_attempt_does_not_cache_a_truncated_file(tmp_path):
    """A write failure must not leave a partial file at the cache path — the
    `if out.exists()` cache check above would otherwise reuse that corrupt file
    forever, the same failure class this codebase already guards against for
    every other downloader (see CLAUDE.md's Atomic file writes convention)."""
    pytest.importorskip("edge_tts")
    provider = EdgeTTSProvider(tmp_path)

    class FailingCommunicate:
        def __init__(self, text, voice, rate="+0%", boundary=None):
            pass

        async def save(self, path, words):
            Path(path).write_bytes(b"partial-garbage")
            raise RuntimeError("network dropped mid-write")

    with patch("edge_tts.Communicate", FailingCommunicate):
        with pytest.raises(RuntimeError):
            provider.synthesize("hello world")

    leftovers = list(tmp_path.glob("*.mp3")) + list(tmp_path.glob("*.tmp"))
    assert leftovers == [], f"leftover cache-poisoning file(s): {leftovers}"
