"""Tests for TTS provider selection.

The default used to be "chatterbox", which matches no implementation and fell
through to SilentProvider. Because SilentProvider returns one fixed 1 s file for
every beat, render_cut's "override duration_s with measured audio length" step
then collapsed a 45 s reel to ~1 s per beat — a silent, truncated video that the
pipeline still reported as `done`.
"""
import asyncio
import re
import tomllib
from pathlib import Path
from unittest.mock import patch

import pytest
from celery.exceptions import SoftTimeLimitExceeded

from api.config import Settings
from engine.render.tts import EdgeTTSProvider, KokoroProvider, SilentProvider, get_tts_provider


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


def test_tts_provider_kokoro_without_the_package_falls_back_to_edge(tmp_path, monkeypatch, caplog):
    """One of the two ways kokoro is unavailable. `sys.modules["kokoro_onnx"] = None` makes the
    import raise even where the package IS installed, so this asserts the fallback rather than
    merely the absence."""
    import logging
    import sys

    pytest.importorskip("edge_tts")
    monkeypatch.setitem(sys.modules, "kokoro_onnx", None)
    with caplog.at_level(logging.WARNING, logger="engine.render.tts"):
        with patch("engine.render.tts.settings") as mock_settings:
            mock_settings.tts_provider = "kokoro"
            mock_settings.edge_voice = ""
            provider = get_tts_provider(tmp_path, voice="en-GB-RyanNeural")

    assert isinstance(provider, EdgeTTSProvider), "must fall through to edge, not to silence"
    assert provider.voice == "en-GB-RyanNeural", "and the per-reel edge voice still applies"
    assert "kokoro-onnx could not be imported" in caplog.text, "the operator has to be told why"
    # The command in the warning must be one that exists. It said `.[kokoro]` once — there is no
    # such extra, so pip exits 0 having installed nothing and the same warning returns forever.
    extras = tomllib.loads(Path("pyproject.toml").read_text())["project"]["optional-dependencies"]
    named = re.search(r'pip install -e "\.\[([a-z,]+)\]"', caplog.text)
    assert named, caplog.text
    asked = named.group(1).split(",")
    assert all(e in extras for e in asked), f"{named.group(1)} is not an extra"
    # Membership alone passed for `.[dev]` — a real extra that installs no kokoro, so pip exits 0
    # and the same warning returns forever: the exact H3 failure, straight past the guard written
    # for it. The named extra has to actually contain the thing.
    assert any("kokoro" in dep for e in asked for dep in extras[e]), f"{asked} installs no kokoro"


def _plausible_models(folder):
    """Both model files at believable sizes, sparse so no real bytes are written.

    kokoro_model_files() checks size as well as existence, because a 350 MB fetch fails by
    truncating far more often than by leaving nothing behind."""
    from engine.render.tts import KOKORO_MODEL, KOKORO_VOICES, MIN_MODEL_BYTES, MIN_VOICES_BYTES

    folder.mkdir(parents=True, exist_ok=True)
    for name, size in ((KOKORO_MODEL, MIN_MODEL_BYTES), (KOKORO_VOICES, MIN_VOICES_BYTES)):
        with open(folder / name, "wb") as fh:
            fh.truncate(size)
    return folder


def test_tts_provider_kokoro_without_the_model_files_falls_back_to_edge(tmp_path, caplog):
    """The second way, and the reason the check is at SELECTION time rather than at synthesis: the
    two model files are ~350 MB and not in the repo, so the package being importable proves nothing.
    A render that gets four minutes in and then dies on a missing download is a far worse failure
    than starting on edge-tts with a message."""
    import logging

    pytest.importorskip("edge_tts")
    pytest.importorskip("kokoro_onnx")
    with caplog.at_level(logging.WARNING, logger="engine.render.tts"):
        with patch("engine.render.tts.settings") as mock_settings:
            mock_settings.tts_provider = "kokoro"
            mock_settings.edge_voice = ""
            mock_settings.kokoro_model_dir = str(tmp_path / "not-downloaded")
            provider = get_tts_provider(tmp_path, voice="en-GB-RyanNeural")

    assert isinstance(provider, EdgeTTSProvider)
    assert "kokoro-v1.0.onnx" in caplog.text and "voices-v1.0.bin" in caplog.text


def test_kokoro_model_files_needs_both(tmp_path):
    """Either file alone is not enough, and a half-finished download must not look ready."""
    from engine.render.tts import (KOKORO_MODEL, KOKORO_VOICES, MIN_MODEL_BYTES,
                                   MIN_VOICES_BYTES, kokoro_model_files)

    with patch("engine.render.tts.settings") as mock_settings:
        mock_settings.kokoro_model_dir = str(tmp_path)
        assert kokoro_model_files() is None, "empty folder"
        with open(tmp_path / KOKORO_MODEL, "wb") as fh:
            fh.truncate(MIN_MODEL_BYTES)
        assert kokoro_model_files() is None, "the model alone is not enough"
        with open(tmp_path / KOKORO_VOICES, "wb") as fh:
            fh.truncate(MIN_VOICES_BYTES)
        assert kokoro_model_files() == (tmp_path / KOKORO_MODEL, tmp_path / KOKORO_VOICES)


def test_voice_override_is_ignored_for_kokoro(tmp_path):
    """Kokoro's voice IDs (e.g. 'af_heart') are a different namespace than edge-tts's — an edge
    voice name must never reach KokoroProvider.

    This used to be permanently skipped: `kokoro` caps itself at Python < 3.13 (through its `misaki`
    dependency) so it could not be installed at all. On `kokoro-onnx` it runs wherever the package
    and the model files are present."""
    pytest.importorskip("kokoro_onnx")
    _plausible_models(tmp_path)
    with patch("engine.render.tts.settings") as mock_settings:
        mock_settings.tts_provider = "kokoro"
        mock_settings.kokoro_model_dir = str(tmp_path)
        provider = get_tts_provider(tmp_path, voice="en-US-JennyNeural")
    assert isinstance(provider, KokoroProvider)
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


@pytest.mark.kokoro_audio
def test_kokoro_really_synthesizes_intelligible_speech(tmp_path):
    """The one test that proves the port works rather than that it wires up.

    Marked and deselected by default because it needs the ~350 MB model download; run it with
    `-m kokoro_audio` after following README's TTS section. Intelligibility is checked by
    transcribing the audio BACK with Whisper — a duration or a non-zero peak would pass for a
    buzz, and "it sounds right" is not something a test can assert by listening."""
    import re

    pytest.importorskip("kokoro_onnx")
    whisper = pytest.importorskip("whisper")
    from engine.render.tts import audio_duration, kokoro_model_files

    if kokoro_model_files() is None:
        pytest.skip("the kokoro model files are not downloaded (see README's TTS section)")

    spoken = "A whale is a mammal, so it breathes air just like you do."
    provider = KokoroProvider(tmp_path)
    out = provider.synthesize(spoken)

    assert out.exists() and out.suffix == ".wav"
    assert not list(tmp_path.glob("*.tmp.wav")), "the temp file must not survive a successful write"
    duration = audio_duration(out)
    assert duration is not None and 2.0 < duration < 8.0, f"implausible length: {duration}"

    heard = whisper.load_model("tiny").transcribe(str(out), fp16=False)["text"]
    words = lambda s: set(re.sub(r"[^a-z ]", "", s.lower()).split())
    overlap = len(words(spoken) & words(heard)) / len(words(spoken))
    assert overlap > 0.8, f"only {overlap:.0%} of the words came back: {heard!r}"

    assert provider.synthesize(spoken) == out, "a second call must hit the cache"


def _stub_kokoro(provider, samples=None):
    """A KokoroProvider whose model is already 'loaded', so these run without the 350 MB download.

    `create` takes voice and lang as REQUIRED keywords and records every call. The first version
    defaulted `lang`, which made dropping `lang=self.lang` at the call site invisible, and recorded
    nothing, which left `voice` and the returned sample rate unpinned — four mutants survived on
    that alone. A permissive stub is how a mocked suite passes while the real call is wrong."""
    import numpy as np

    class _Fake:
        def __init__(self):
            self.calls = []

        def create(self, text, *, voice, lang):
            self.calls.append({"text": text, "voice": voice, "lang": lang})
            return (samples if samples is not None else np.zeros(2400, dtype=np.float32)), 24000

    provider._kokoro = _Fake()
    provider._init = lambda: None
    return provider


def test_the_voice_and_language_reach_the_model_and_the_sample_rate_is_its_own(tmp_path):
    """What the provider actually asks the model for. Every other test here stubs the model, so
    nothing pinned that `voice` and `lang` are forwarded at all, or that the .wav is written at the
    rate the model returned rather than a hardcoded one."""
    pytest.importorskip("soundfile")
    import soundfile as sf

    provider = _stub_kokoro(KokoroProvider(tmp_path, lang="en-gb", voice="bf_emma"))
    out = provider.synthesize("Hello there.")

    assert provider._kokoro.calls == [{"text": "Hello there.", "voice": "bf_emma", "lang": "en-gb"}]
    info = sf.info(str(out))
    assert info.samplerate == 24000, "the rate must come from the model's own return value"

    # And the defaults, which passing both explicitly above leaves unpinned: a wrong default lang
    # is a whole reel phonemized as the wrong language, with nothing in the log about it.
    default = _stub_kokoro(KokoroProvider(tmp_path))
    default.synthesize("Hello there.")
    assert default._kokoro.calls == [{"text": "Hello there.", "voice": "af_heart", "lang": "en-us"}]


def test_two_voices_do_not_share_one_cached_file(tmp_path):
    """The voice is in the cache key. Without it two reels on different voices collide on the same
    .wav and the second silently gets the first one's audio — which `out.exists()` would then serve
    for good. edge's own key does the same."""
    pytest.importorskip("soundfile")
    a = _stub_kokoro(KokoroProvider(tmp_path, voice="af_heart")).synthesize("Same words.")
    b = _stub_kokoro(KokoroProvider(tmp_path, voice="am_adam")).synthesize("Same words.")
    assert a != b, "a different voice must not reuse the first voice's file"
    assert a.exists() and b.exists()


def test_a_failed_write_leaves_no_file_at_the_cache_path(tmp_path):
    """Every caller checks `out.exists()`, so a truncated file at the cache path would be reused
    forever. Written to a temp name and replaced, and the temp is removed when the write fails."""
    pytest.importorskip("soundfile")
    provider = _stub_kokoro(KokoroProvider(tmp_path))

    def half_written(path, *a, **k):
        """Creates the file and THEN fails — a mock that raises first cannot tell the cases apart:
        with no file created, writing straight to the cache path looks just as clean."""
        Path(path).write_bytes(b"RIFF....partial")
        raise OSError("disk full")

    with patch("soundfile.write", side_effect=half_written):
        with pytest.raises(OSError):
            provider.synthesize("This will not be written.")
    assert list(tmp_path.glob("*.wav")) == [], "no half-written cache file"
    assert list(tmp_path.glob("*.tmp.wav")) == [], "and no temp file left behind"

def test_a_truncated_download_is_not_mistaken_for_the_model(tmp_path, caplog):
    """Existence is not usability. A 350 MB fetch fails by TRUNCATING more often than by leaving
    nothing, and `curl` without --fail writes a 404 body to the target path — both of which
    `is_file()` reports as present, which would put the onnxruntime parse error back inside the
    render that this check exists to keep it out of."""
    import logging

    from engine.render.tts import KOKORO_MODEL, KOKORO_VOICES, kokoro_model_files

    _plausible_models(tmp_path)
    (tmp_path / KOKORO_MODEL).write_bytes(b"<html>404: Not Found</html>")
    with caplog.at_level(logging.WARNING, logger="engine.render.tts"):
        with patch("engine.render.tts.settings") as mock_settings:
            mock_settings.kokoro_model_dir = str(tmp_path)
            assert kokoro_model_files() is None, "an HTML error body is not a 325 MB model"
    assert "too small" in caplog.text

    # And the other file, so the check cannot be passing on the model's size alone.
    caplog.clear()
    _plausible_models(tmp_path)
    (tmp_path / KOKORO_VOICES).write_bytes(b"<html>404: Not Found</html>")
    with patch("engine.render.tts.settings") as mock_settings:
        mock_settings.kokoro_model_dir = str(tmp_path)
        assert kokoro_model_files() is None, "a 404 body on the voices file is a failed download"


def test_a_truncated_download_falls_back_to_edge_at_selection(tmp_path, caplog):
    """The floor has to be wired into the SELECTION, not just available as a helper — otherwise the
    render still starts on Kokoro and dies minutes later inside `_init`."""
    import logging

    from engine.render.tts import KOKORO_MODEL

    pytest.importorskip("edge_tts")
    pytest.importorskip("kokoro_onnx")
    models = _plausible_models(tmp_path / "models")
    (models / KOKORO_MODEL).write_bytes(b"truncated")
    with caplog.at_level(logging.WARNING, logger="engine.render.tts"):
        with patch("engine.render.tts.settings") as mock_settings:
            mock_settings.tts_provider = "kokoro"
            mock_settings.edge_voice = ""
            mock_settings.kokoro_model_dir = str(models)
            provider = get_tts_provider(tmp_path, voice="en-GB-RyanNeural")
    assert isinstance(provider, EdgeTTSProvider)


def test_the_kokoro_temp_name_is_unique_per_call(tmp_path):
    """A fixed temp name lets two writers of the same text+voice land on one path, and one
    `replace()` then finds the other's file gone — the bug class `asset_sourcer._tmp_path_for`
    already exists for, and which this repo has had once before."""
    pytest.importorskip("kokoro_onnx")
    pytest.importorskip("soundfile")
    seen = []

    def record(path, *_a, **_k):
        seen.append(Path(path).name)
        Path(path).write_bytes(b"RIFF....")

    provider = _stub_kokoro(KokoroProvider(tmp_path))
    with patch("soundfile.write", side_effect=record):
        first = provider.synthesize("the same words")
        first.unlink()  # force a second real write of the identical text+voice
        provider.synthesize("the same words")

    assert len(seen) == 2
    assert seen[0] != seen[1], f"both writes used the same temp name: {seen[0]}"
    assert all(n.endswith(".tmp.wav") for n in seen), seen
    # And a SUCCESSFUL write must leave none behind. That was asserted only inside the deselected
    # kokoro_audio test, so a copy-instead-of-rename leaked one temp file per synthesis — which the
    # widened sweep then keeps on disk for 90 days.
    assert list(tmp_path.glob("*.tmp.wav")) == [], "a successful write left its temp file behind"

@pytest.mark.parametrize("raised", [ImportError, OSError])
def test_a_kokoro_import_that_fails_either_way_falls_back_to_edge(tmp_path, monkeypatch, raised):
    """`except (ImportError, OSError)`. onnxruntime can fail its native load as OSError (no AVX, a
    missing libstdc++), which would otherwise escape get_tts_provider and fail the whole render job
    rather than fall back. The OSError half shipped with no test and no mutant: removing it from the
    tuple passed the entire suite."""
    import builtins

    pytest.importorskip("edge_tts")
    real_import = builtins.__import__

    def fake_import(name, *a, **k):
        if name == "kokoro_onnx":
            raise raised("simulated")
        return real_import(name, *a, **k)

    monkeypatch.setattr(builtins, "__import__", fake_import)
    with patch("engine.render.tts.settings") as mock_settings:
        mock_settings.tts_provider = "kokoro"
        mock_settings.edge_voice = ""
        provider = get_tts_provider(tmp_path, voice="en-GB-RyanNeural")
    assert isinstance(provider, EdgeTTSProvider)


def test_an_unreadable_model_file_falls_back_instead_of_failing_the_render(tmp_path, caplog):
    """`is_file()` swallows OSError and `stat()` does not, so an unreadable or vanished file used to
    raise straight out of get_tts_provider — and `worker/tasks/render.py` calls that with no handler,
    so the render JOB failed. That is the single outcome kokoro_model_files exists to prevent."""
    import logging

    from engine.render.tts import kokoro_model_files

    _plausible_models(tmp_path)
    with caplog.at_level(logging.WARNING, logger="engine.render.tts"):
        with patch("engine.render.tts.settings") as mock_settings:
            mock_settings.kokoro_model_dir = str(tmp_path)
            with patch("pathlib.Path.stat", side_effect=OSError("Stale NFS file handle")):
                assert kokoro_model_files() is None
    assert "cannot read the Kokoro model files" in caplog.text


@pytest.mark.parametrize("blank", ["", "   ", "\n\t "])
def test_blank_text_never_reaches_the_model(tmp_path, blank):
    """render_cut gates on `vo_script.strip()`, so this is defence in depth — but it is also what
    keeps a beat of whitespace from raising inside kokoro-onnx, which refuses text that yields no
    phonemes. Both the short-circuit and its `.strip()` were unpinned."""
    pytest.importorskip("soundfile")
    provider = _stub_kokoro(KokoroProvider(tmp_path))
    out = provider.synthesize(blank)
    assert out.name == "silence_1s.wav", "blank text must come back as the shared silent file"
    assert provider._kokoro.calls == [], "and must never reach the model"


def test_the_model_is_loaded_once_per_process_not_once_per_beat(tmp_path):
    """The whole reason `_init` exists: ~0.8 s and a few hundred MB. Every other test stubs `_init`
    away, so 'once per process' was asserted nowhere and `if self._kokoro is None` could be `if
    True` with the suite still green — a reload per beat, which on a 16-beat reel is minutes."""
    pytest.importorskip("kokoro_onnx")
    pytest.importorskip("soundfile")
    import numpy as np

    built = []

    class _Fake:
        def __init__(self, model, voices):
            built.append((model, voices))

        def create(self, text, *, voice, lang):
            return np.zeros(2400, dtype=np.float32), 24000

    models = _plausible_models(tmp_path / "models")
    provider = KokoroProvider(tmp_path)
    with patch("kokoro_onnx.Kokoro", _Fake):
        with patch("engine.render.tts.settings") as mock_settings:
            mock_settings.kokoro_model_dir = str(models)
            provider.synthesize("first beat")
            provider.synthesize("second beat")
    assert len(built) == 1, f"the model was constructed {len(built)} times"


def test_init_says_which_files_are_missing(tmp_path):
    """The model files can vanish between selection and the first beat. Without this check the
    operator gets `TypeError: cannot unpack non-sequence NoneType` instead of a message naming the
    files and the directory."""
    from engine.render.tts import KOKORO_MODEL

    pytest.importorskip("kokoro_onnx")
    provider = KokoroProvider(tmp_path)
    with patch("engine.render.tts.settings") as mock_settings:
        mock_settings.kokoro_model_dir = str(tmp_path / "gone")
        with pytest.raises(FileNotFoundError, match=KOKORO_MODEL):
            provider._init()

def test_the_text_is_normalized_before_it_is_spoken_or_keyed(tmp_path):
    """edge normalizes; this path did not, and before the port it could not be reached at all to
    notice. Two consequences, both silent: the voice says "isnt" and mispronounces accented names,
    and spoken_captions._word_starts normalizes the WRITTEN words before matching them against the
    transcript — so unnormalized audio makes that match miss and the beat quietly drops to
    proportional caption timing. It must also run before the key, or cached audio stops matching."""
    pytest.importorskip("soundfile")
    from engine.render.tts import _normalize_for_tts

    raw = "It isnt Martínez, it doesnt matter."
    provider = _stub_kokoro(KokoroProvider(tmp_path))
    out = provider.synthesize(raw)

    spoken = provider._kokoro.calls[0]["text"]
    assert spoken == _normalize_for_tts(raw) != raw, spoken
    assert "isn't" in spoken and "Martinez" in spoken

    # Keyed on the normalized text: the same beat re-submitted must hit the cache, not re-synthesize.
    assert provider.synthesize(raw) == out
    assert len(provider._kokoro.calls) == 1

    # And that is what keying AFTER normalizing buys — two spellings of the same sentence are one
    # file and one synthesis, not the same audio stored twice under two keys.
    assert provider.synthesize("It isn't Martínez, it doesn't matter.") == out
    assert len(provider._kokoro.calls) == 1


def test_two_languages_do_not_share_one_cached_file(tmp_path):
    """`lang` is a constructor parameter, so it belongs in the key for the same reason `voice` does —
    otherwise the second language silently serves the first one's audio, for good, since every
    caller checks `out.exists()`."""
    pytest.importorskip("soundfile")
    line = "Hello there."
    us = _stub_kokoro(KokoroProvider(tmp_path, lang="en-us")).synthesize(line)
    gb = _stub_kokoro(KokoroProvider(tmp_path, lang="en-gb")).synthesize(line)
    assert us != gb, "both languages landed on one .wav"
