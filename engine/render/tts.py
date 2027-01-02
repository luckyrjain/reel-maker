import asyncio
import hashlib
import os
import json
import logging
import re
import subprocess
import unicodedata
from pathlib import Path

_log = logging.getLogger(__name__)

from celery.exceptions import SoftTimeLimitExceeded

from api.config import settings
from engine.render.spoken_captions import words_path
from engine.render.stored_files import mark_used

# Short words the TTS spells out letter-by-letter because they look like acronyms.
_ACRONYM_FIXES: list[tuple[re.Pattern, str]] = [
    (re.compile(r"\bEmi\b"), "Emmy"),
    (re.compile(r"\bEMI\b"), "Emmy"),
]

# Contractions missing their apostrophe — LLMs frequently omit them, causing
# the TTS engine to spell the word out letter-by-letter.
_CONTRACTION_FIXES: list[tuple[re.Pattern, str]] = [
    (re.compile(r"\bisnt\b", re.IGNORECASE), "isn't"),
    (re.compile(r"\barent\b", re.IGNORECASE), "aren't"),
    (re.compile(r"\bwasnt\b", re.IGNORECASE), "wasn't"),
    (re.compile(r"\bwerent\b", re.IGNORECASE), "weren't"),
    (re.compile(r"\bdoesnt\b", re.IGNORECASE), "doesn't"),
    (re.compile(r"\bdont\b", re.IGNORECASE), "don't"),
    (re.compile(r"\bdidnt\b", re.IGNORECASE), "didn't"),
    (re.compile(r"\bhasnt\b", re.IGNORECASE), "hasn't"),
    (re.compile(r"\bhavent\b", re.IGNORECASE), "haven't"),
    (re.compile(r"\bhadnt\b", re.IGNORECASE), "hadn't"),
    (re.compile(r"\bwont\b", re.IGNORECASE), "won't"),
    (re.compile(r"\bwouldnt\b", re.IGNORECASE), "wouldn't"),
    (re.compile(r"\bcouldnt\b", re.IGNORECASE), "couldn't"),
    (re.compile(r"\bshouldnt\b", re.IGNORECASE), "shouldn't"),
    (re.compile(r"\bcant\b", re.IGNORECASE), "can't"),
    # "its" removed — cannot distinguish possessive from contraction with a regex;
    # TTS engines handle the possessive form correctly without intervention.
    (re.compile(r"\btheyre\b", re.IGNORECASE), "they're"),
    (re.compile(r"\bweve\b", re.IGNORECASE), "we've"),
    (re.compile(r"\btheyve\b", re.IGNORECASE), "they've"),
    (re.compile(r"\byouve\b", re.IGNORECASE), "you've"),
    (re.compile(r"\bive\b", re.IGNORECASE), "I've"),
    (re.compile(r"\bim\b", re.IGNORECASE), "I'm"),
    (re.compile(r"\bwhos\b", re.IGNORECASE), "who's"),
    (re.compile(r"\bwhats\b", re.IGNORECASE), "what's"),
    (re.compile(r"\bthats\b", re.IGNORECASE), "that's"),
    (re.compile(r"\bhes\b", re.IGNORECASE), "he's"),
    (re.compile(r"\bshes\b", re.IGNORECASE), "she's"),
    (re.compile(r"\blets\b", re.IGNORECASE), "let's"),
]


def _normalize_for_tts(text: str) -> str:
    """Prepare text for TTS:
    1. Restore missing apostrophes in contractions (isnt → isn't) so the TTS
       engine pronounces them as words, not letter sequences.
    2. Expand short words that get spelled out as acronyms (Emi → Emmy).
    3. Strip diacritics so accented names (Martínez, Álvarez) are pronounced
       naturally by an English neural voice.
    """
    for pattern, replacement in _CONTRACTION_FIXES:
        text = pattern.sub(replacement, text)
    for pattern, replacement in _ACRONYM_FIXES:
        text = pattern.sub(replacement, text)
    return "".join(
        c for c in unicodedata.normalize("NFD", text)
        if unicodedata.category(c) != "Mn"
    )


class SilentProvider:
    """Fallback: returns a 1 s silence file — no dependencies required."""

    def __init__(self, cache_dir: Path):
        self.cache_dir = cache_dir
        cache_dir.mkdir(parents=True, exist_ok=True)

    def synthesize(self, text: str) -> Path:  # noqa: ARG002
        path = self.cache_dir / "silence_1s.wav"
        if not path.exists():
            import numpy as np
            import soundfile as sf

            sf.write(str(path), np.zeros(24000, dtype=np.float32), 24000)
        return path


KOKORO_MODEL = "kokoro-v1.0.onnx"
KOKORO_VOICES = "voices-v1.0.bin"
KOKORO_DEFAULT_VOICE = "af_heart"
MIN_MODEL_BYTES = 100_000_000   # the real file is ~325 MB
MIN_VOICES_BYTES = 10_000_000    # the real file is ~28 MB


def kokoro_model_files() -> tuple[Path, Path] | None:
    """The two files KokoroProvider needs, or None if either is missing or far too small.

    Checked BEFORE the provider is chosen (get_tts_provider), not at synthesis time: a render that
    gets four minutes in and then dies on a MISSING OR TRUNCATED 325 MB download is a much worse
    failure than falling back to edge-tts with a message. It does not promise more than that — a
    right-sized but corrupt .onnx still raises inside onnxruntime at the first beat.

    Never raises: a caller gets edge-tts, not a failed render.
    """
    base = Path(settings.kokoro_model_dir)
    model, voices = base / KOKORO_MODEL, base / KOKORO_VOICES
    # Size, not just existence. A 350 MB fetch fails by truncating far more often than by leaving
    # nothing, and `curl` without --fail writes a 404 body to the target path — either of which
    # is_file() reports as present, putting the onnxruntime parse error back inside the render this
    # function exists to keep it out of. The floors are an order of magnitude under the real sizes
    # (325 MB / 28 MB), so they reject a stub without pinning a version's exact bytes. They do NOT
    # catch a truncation past the floor, nor a sparse file (st_size is the apparent size).
    try:
        # One stat each, inside the guard. `is_file()` swallows OSError and `stat()` does not, so
        # an unreadable or vanished file (a re-download mid-render, NFS, a chmod) used to raise
        # straight out of get_tts_provider and FAIL THE RENDER JOB — the one outcome this whole
        # function exists to prevent. Reading the size once also means the bytes logged are the
        # bytes compared.
        if not (model.is_file() and voices.is_file()):
            return None
        model_bytes, voices_bytes = model.stat().st_size, voices.stat().st_size
    except OSError as exc:
        _log.warning("cannot read the Kokoro model files in %s (%s) — falling back to edge-tts",
                     settings.kokoro_model_dir, exc)
        return None
    if model_bytes < MIN_MODEL_BYTES or voices_bytes < MIN_VOICES_BYTES:
        _log.warning(
            "%s or %s in %s is too small to be the real model (%d / %d bytes) — treating it as a "
            "failed download", KOKORO_MODEL, KOKORO_VOICES, settings.kokoro_model_dir,
            model_bytes, voices_bytes,
        )
        return None
    return (model, voices)


class KokoroProvider:
    """Local neural TTS, via kokoro-onnx (onnxruntime) rather than the `kokoro` package.

    Why onnx: `kokoro` depends on `misaki`, which caps itself at Python < 3.13, so on 3.13+ it cannot
    be installed at all — the provider was unreachable and its one test permanently skipped.
    `kokoro-onnx` declares < 3.15, runs the same model, and needs onnxruntime instead of torch.

    Unlike edge-tts this sends nothing anywhere: the model runs on this machine. That applies to
    REEL narration only. The kids' app does NOT use it — engine/learning/make_lesson.py::_voice
    constructs EdgeTTSProvider directly and never consults TTS_PROVIDER, so a lesson's text still
    goes to Microsoft whatever this is set to. Wiring it across is not a settings change: a lesson's
    audio is content-hashed into its package and its rights metadata names the voice, so switching
    voices remints every package. See docs/backlog.md K-22.
    """

    def __init__(
        self,
        cache_dir: Path,
        lang: str = "en-us",
        voice: str = KOKORO_DEFAULT_VOICE,
    ):
        self.cache_dir = cache_dir
        self.lang = lang
        self.voice = voice
        self._kokoro = None
        cache_dir.mkdir(parents=True, exist_ok=True)

    def _init(self) -> None:
        """Load the model once per process — ~0.8 s and a few hundred MB, so not per beat."""
        if self._kokoro is None:
            from kokoro_onnx import Kokoro

            files = kokoro_model_files()
            if files is None:
                raise FileNotFoundError(
                    f"{KOKORO_MODEL} and {KOKORO_VOICES} are not in {settings.kokoro_model_dir} "
                    "(see README's TTS section)"
                )
            model, voices = files
            self._kokoro = Kokoro(str(model), str(voices))

    def synthesize(self, text: str) -> Path:
        import soundfile as sf

        if not text.strip():
            return SilentProvider(self.cache_dir).synthesize("")

        # Same normalization edge gets. Without it this voice says "isnt" and "doesnt" literally
        # (LLMs drop the apostrophe constantly) and mispronounces accented names — the three
        # defects _normalize_for_tts exists for, and spoken_captions._word_starts normalizes the
        # written words before matching them against the transcript, so unnormalized audio makes
        # that match miss and the beat silently drops to proportional caption timing. Keying on the
        # normalized text (as edge does) means "isnt" and "isn't" share one file instead of
        # synthesizing the same audio twice under two keys.
        text = _normalize_for_tts(text)
        # Voice AND lang in the key: two reels that differ in either must not share a file. edge's
        # own key does the same with voice and rate.
        key = hashlib.sha256(f"{self.voice}|{self.lang}|{text}".encode()).hexdigest()[:20]
        out = self.cache_dir / f"{key}.wav"
        if out.exists():
            mark_used(out)
            return out

        self._init()
        samples, sample_rate = self._kokoro.create(text, voice=self.voice, lang=self.lang)
        # Same tmp-then-replace as EdgeTTSProvider: a killed process must not leave a truncated file
        # at the cache path, because every caller checks `out.exists()` and would reuse it forever.
        # Unique per call, like asset_sourcer._tmp_path_for: a fixed name lets two writers of the
        # same text+voice land on one temp path, and one replace() then finds the other's file gone.
        tmp = out.with_suffix(f".{os.urandom(4).hex()}.tmp.wav")
        try:
            sf.write(str(tmp), samples, sample_rate)
            tmp.replace(out)
        except Exception:
            tmp.unlink(missing_ok=True)
            raise
        return out


def audio_duration(path: Path) -> float | None:
    """Return audio duration in seconds via ffprobe, or None on failure."""
    try:
        result = subprocess.run(
            ["ffprobe", "-v", "quiet", "-print_format", "json", "-show_streams", str(path)],
            capture_output=True, text=True, timeout=5,
        )
        data = json.loads(result.stdout)
        for stream in data.get("streams", []):
            if stream.get("codec_type") == "audio":
                return float(stream["duration"])
    except Exception:
        pass
    return None


# A curated subset of edge-tts's ~400 voices, offered on the create-reel form so every
# reel doesn't have to sound identical. Deliberately not the full catalog — a free-text
# voice field would let a typo reach edge_tts.Communicate() deep inside a Celery task at
# render time, failing minutes into a job instead of at submission. (value, display label).
CURATED_EDGE_VOICES: list[tuple[str, str]] = [
    ("en-GB-RyanNeural", "Ryan (British, male) — default"),
    ("en-US-GuyNeural", "Guy (American, male)"),
    ("en-US-JennyNeural", "Jenny (American, female)"),
    ("en-GB-SoniaNeural", "Sonia (British, female)"),
    ("en-AU-WilliamNeural", "William (Australian, male)"),
    ("en-AU-NatashaNeural", "Natasha (Australian, female)"),
    ("en-IE-ConnorNeural", "Connor (Irish, male)"),
    ("en-IN-PrabhatNeural", "Prabhat (Indian, male)"),
    ("en-IN-NeerjaNeural", "Neerja (Indian, female)"),
]
_CURATED_EDGE_VOICE_NAMES = {v for v, _ in CURATED_EDGE_VOICES}


def _word_times(metadata: Path) -> str:
    """edge-tts writes one JSON object per word, in units of 100 ns; keep [word, start in s]."""
    rows = [json.loads(line) for line in metadata.read_text(encoding="utf-8").splitlines() if line.strip()]
    return json.dumps([[r["text"], round(r["offset"] / 1e7, 3)] for r in rows if r["type"] == "WordBoundary"])


class EdgeTTSProvider:
    """TTS via Microsoft Edge TTS — free neural voices, no C extensions, Python 3.14 compatible."""

    # British male voice suits football commentary; adjust as needed
    DEFAULT_VOICE = "en-GB-RyanNeural"

    # A hung connection to Microsoft's endpoint must not block a Celery task
    # indefinitely — `job_task`'s soft_time_limit is the real backstop, but that's
    # measured in hours, not seconds, so a single stalled TTS call would otherwise
    # sit silently for the entire generate/render runtime budget.
    SYNTH_TIMEOUT_S = 60.0

    def __init__(self, cache_dir: Path, voice: str = DEFAULT_VOICE):
        self.cache_dir = cache_dir
        self.voice = voice
        cache_dir.mkdir(parents=True, exist_ok=True)

    def synthesize(self, text: str, rate: str = "+0%") -> Path:
        if not text.strip():
            return SilentProvider(self.cache_dir).synthesize("")

        text = _normalize_for_tts(text)
        key = hashlib.sha256((self.voice + rate + text).encode()).hexdigest()[:20]
        out = self.cache_dir / f"{key}.mp3"
        words = words_path(out)
        if out.exists() and words.exists():
            mark_used(out)
            mark_used(words)
            return out

        import edge_tts

        tmp = out.with_suffix(out.suffix + ".tmp")
        tmp_words = words.with_suffix(words.suffix + ".tmp")

        async def _run() -> None:
            # Atomic write: a timeout or dropped connection must never leave a
            # truncated file at `out` — the cache check above (`if out.exists()`)
            # would then reuse that corrupt file forever, the same failure class
            # documented for every other downloader in this codebase.
            try:
                await asyncio.wait_for(
                    edge_tts.Communicate(
                        text, self.voice, rate=rate, boundary="WordBoundary",
                    ).save(str(tmp), str(tmp_words)),
                    timeout=self.SYNTH_TIMEOUT_S,
                )
                tmp_words.write_text(_word_times(tmp_words), encoding="utf-8")
                # Words first: a voice file without its word times is made again.
                tmp_words.replace(words)
                tmp.replace(out)
            except Exception:
                tmp.unlink(missing_ok=True)
                tmp_words.unlink(missing_ok=True)
                raise

        try:
            try:
                asyncio.run(_run())
            except (TimeoutError, asyncio.TimeoutError):
                _log.warning(
                    "edge-tts synth timed out after %.0fs, retrying once", self.SYNTH_TIMEOUT_S
                )
                asyncio.run(_run())
        except SoftTimeLimitExceeded:
            raise
        except Exception:
            # A voice file from before word times were kept still works, with estimated captions.
            if not out.exists():
                raise
            _log.warning("could not fetch word times for %s: caption times are estimated", out.name)
        return out

    def fit_to_length(self, texts: list[str], paths: list[Path], planned_s: list[float]) -> list[Path]:
        """`paths` are the voice files of `texts` at normal speed. If together they are more than 15%
        longer or shorter than planned, all of them are made again at ONE other speed, at most 25%
        faster or slower: a speed for each beat made the voice rush and drag from scene to scene."""
        lengths = [(audio_duration(path), planned) for path, planned in zip(paths, planned_s, strict=True)]
        measured = [(actual, planned) for actual, planned in lengths if actual is not None]
        target = max(sum(planned for _, planned in measured), 1.0)
        drift = sum(actual for actual, _ in measured) / target - 1
        if not measured or abs(drift) <= 0.15:
            return paths
        rate = f"{max(-25, min(25, round(drift * 100))):+d}%"
        try:
            return [self.synthesize(text, rate=rate) for text in texts]
        except SoftTimeLimitExceeded:
            raise
        except Exception:
            _log.warning("could not make the voice at %s: the whole reel keeps its normal speed", rate, exc_info=True)
            return paths


def get_tts_provider(
    cache_dir: Path, voice: str | None = None
) -> "EdgeTTSProvider | KokoroProvider | SilentProvider":
    """`voice` is a per-reel override, only meaningful for EdgeTTSProvider — Kokoro's voice
    IDs (e.g. "af_heart") are a different namespace than edge-tts's (e.g. "en-GB-RyanNeural"),
    so passing an edge voice name through to Kokoro would just fail at synthesis time. Kokoro
    always uses its own default; there is no per-reel voice choice for it in this pipeline.
    An unrecognized value (not in CURATED_EDGE_VOICES) is treated the same as None — see
    api/routers/reels.py::create_reel, which already validates against the curated set before
    it ever reaches here, but this is defense in depth, not the only check."""
    provider = settings.tts_provider.lower()
    if provider == "kokoro":
        try:
            import kokoro_onnx  # noqa: F401
        except (ImportError, OSError):  # onnxruntime can fail its native load as OSError
            _log.warning(
                "TTS_PROVIDER=kokoro but kokoro-onnx could not be imported — falling back to edge-tts. "
                'Run: pip install -e ".[tts]"'
            )
        else:
            # The model files are checked HERE, not at synthesis: a render that dies four minutes in
            # on a missing 325 MB download is a far worse failure than starting on edge-tts.
            if kokoro_model_files() is not None:
                return KokoroProvider(cache_dir)
            _log.warning(
                "TTS_PROVIDER=kokoro but %s and %s are not in %s — falling back to edge-tts. "
                "See README's TTS section for the download.",
                KOKORO_MODEL, KOKORO_VOICES, settings.kokoro_model_dir,
            )
    if provider in ("edge", "kokoro"):  # fall through from failed kokoro import
        try:
            import edge_tts  # noqa: F401
            for choice in (voice, settings.edge_voice):
                if choice in _CURATED_EDGE_VOICE_NAMES:
                    return EdgeTTSProvider(cache_dir, voice=choice)
            if settings.edge_voice:
                _log.warning("Unknown EDGE_VOICE=%r — using %s", settings.edge_voice, EdgeTTSProvider.DEFAULT_VOICE)
            return EdgeTTSProvider(cache_dir)
        except ImportError:
            _log.warning(
                "edge-tts not installed — falling back to SilentProvider (no audio). "
                "Run: pip install edge-tts"
            )
    elif provider != "silent":
        _log.warning(
            "Unknown TTS_PROVIDER=%r — falling back to SilentProvider (no audio). "
            "Valid values: edge, kokoro, silent.",
            settings.tts_provider,
        )
    return SilentProvider(cache_dir)
