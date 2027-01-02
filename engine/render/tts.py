import asyncio
import hashlib
import json
import logging
import re
import subprocess
import unicodedata
from pathlib import Path

_log = logging.getLogger(__name__)

from celery.exceptions import SoftTimeLimitExceeded

from api.config import settings
from engine.hindi import has_hindi
from engine.render.spoken_captions import words_path
from engine.render.stored_files import mark_used

# Short words the TTS spells out letter-by-letter because they look like acronyms.
_ACRONYM_FIXES: list[tuple[re.Pattern, str]] = [
    (re.compile(r"\bEmi\b"), "Emmy"),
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
    3. Strip accents so accented names (Martínez, Álvarez) are pronounced
       naturally by an English neural voice. Only the accents of Latin letters: the
       vowel signs of Hindi are marks too, and "पैसे" without them is "पस". The
       invisible marks that choose the look of an emoji go as well.
    """
    for pattern, replacement in _CONTRACTION_FIXES:
        text = pattern.sub(replacement, text)
    for pattern, replacement in _ACRONYM_FIXES:
        text = pattern.sub(replacement, text)
    return unicodedata.normalize("NFC", "".join(
        c for c in unicodedata.normalize("NFD", text) if not ("\u0300" <= c <= "\u036f" or "\ufe00" <= c <= "\ufe0f")
    ))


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


class KokoroProvider:
    """TTS via the kokoro library (pip install kokoro soundfile)."""

    def __init__(
        self,
        cache_dir: Path,
        lang_code: str = "a",
        voice: str = "af_heart",
    ):
        self.cache_dir = cache_dir
        self.lang_code = lang_code
        self.voice = voice
        self._pipeline = None
        cache_dir.mkdir(parents=True, exist_ok=True)

    def _init(self) -> None:
        if self._pipeline is None:
            from kokoro import KPipeline

            self._pipeline = KPipeline(lang_code=self.lang_code)

    def synthesize(self, text: str) -> Path:
        import numpy as np
        import soundfile as sf

        if not text.strip():
            return SilentProvider(self.cache_dir).synthesize("")

        key = hashlib.sha256(text.encode()).hexdigest()[:20]
        out = self.cache_dir / f"{key}.wav"
        if out.exists():
            mark_used(out)
            return out

        self._init()
        chunks = [audio for _, _, audio in self._pipeline(text, voice=self.voice)]
        audio_data = np.concatenate(chunks) if chunks else np.zeros(24000, dtype=np.float32)
        sf.write(str(out), audio_data, 24000)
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
    ("hi-IN-SwaraNeural", "Swara (Hindi, female)"),
    ("hi-IN-MadhurNeural", "Madhur (Hindi, male)"),
]
_CURATED_EDGE_VOICE_NAMES = {v for v, _ in CURATED_EDGE_VOICES}
_FEMALE_EDGE_VOICES = {v for v, label in CURATED_EDGE_VOICES if "female" in label}


def _voice_that_can_say(voice: str, text: str) -> str:
    """`voice`, or the Hindi voice of the same kind when `text` has Hindi letters in it: an English
    voice leaves those words out without any error. The Hindi voices read English words as well."""
    if voice.startswith("hi-") or not has_hindi(text):
        return voice
    return "hi-IN-SwaraNeural" if voice in _FEMALE_EDGE_VOICES else "hi-IN-MadhurNeural"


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
    cache_dir: Path, voice: str | None = None, text: str = ""
) -> "EdgeTTSProvider | KokoroProvider | SilentProvider":
    """`voice` is a per-reel override, only meaningful for EdgeTTSProvider — Kokoro's voice
    IDs (e.g. "af_heart") are a different namespace than edge-tts's (e.g. "en-GB-RyanNeural"),
    so passing an edge voice name through to Kokoro would just fail at synthesis time. Kokoro
    always uses its own default; there is no per-reel voice choice for it in this pipeline.
    An unrecognized value (not in CURATED_EDGE_VOICES) is treated the same as None — see
    api/routers/reels.py::create_reel, which already validates against the curated set before
    it ever reaches here, but this is defense in depth, not the only check.

    `text` is everything the voice will say. With Hindi in it, the voice is a Hindi one (see
    _voice_that_can_say()), for the whole reel, and Kokoro, whose voice is English, is not used."""
    provider = settings.tts_provider.lower()
    if provider == "kokoro" and has_hindi(text):
        _log.warning("The Kokoro voice is English only: this reel has Hindi in it and gets an edge-tts voice")
        provider = "edge"
    if provider == "kokoro":
        try:
            import kokoro  # noqa: F401
            return KokoroProvider(cache_dir)
        except ImportError:
            _log.warning(
                "TTS_PROVIDER=kokoro but kokoro is not installed — falling back to edge-tts. "
                "Run: pip install kokoro soundfile"
            )
    if provider in ("edge", "kokoro"):  # fall through from failed kokoro import
        try:
            import edge_tts  # noqa: F401
            for choice in (voice, settings.edge_voice):
                if choice in _CURATED_EDGE_VOICE_NAMES:
                    return EdgeTTSProvider(cache_dir, voice=_voice_that_can_say(choice, text))
            if settings.edge_voice:
                _log.warning("Unknown EDGE_VOICE=%r — using %s", settings.edge_voice, EdgeTTSProvider.DEFAULT_VOICE)
            return EdgeTTSProvider(cache_dir, voice=_voice_that_can_say(EdgeTTSProvider.DEFAULT_VOICE, text))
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
