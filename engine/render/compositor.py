"""
MoviePy 2.x compositor: assembles a list of beats into a 9:16 MP4.

Pipeline:
  1. MoviePy builds the video+audio track (footage, Ken Burns, VO mix) — no text.
  2. A single FFmpeg drawtext pass burns timed text overlays onto the finished file.
     Each on_screen_text segment is shown for its proportional slice of the beat's
     duration so text tracks the voice rather than being a static block.
"""
import logging
import math
import os
import re
import subprocess
import tempfile
import uuid
from contextlib import ExitStack, contextmanager
from functools import lru_cache
from pathlib import Path

import numpy as np
from moviepy import (
    AudioFileClip,
    CompositeAudioClip,
    CompositeVideoClip,
    ImageClip,
    VideoFileClip,
    concatenate_videoclips,
)
from moviepy.audio.fx import AudioFadeIn, AudioFadeOut
from PIL import Image, ImageDraw, ImageFont

from engine.hindi import has_hindi
from engine.render import shots

_log = logging.getLogger(__name__)

TARGET_W = 1080
TARGET_H = 1920
FPS = 30
TEXT_Y_CENTER = 0.73  # as fraction of height
_IMAGE_EXTS = {".jpg", ".jpeg", ".png", ".webp"}


def _get_font(size: int) -> ImageFont.FreeTypeFont | ImageFont.ImageFont:
    candidates = [
        "/System/Library/Fonts/Helvetica.ttc",
        "/System/Library/Fonts/Supplemental/Arial.ttf",
        "/usr/share/fonts/truetype/dejavu/DejaVuSans-Bold.ttf",
        "/usr/share/fonts/truetype/liberation/LiberationSans-Bold.ttf",
        "/usr/share/fonts/TTF/DejaVuSans-Bold.ttf",
    ]
    for path in candidates:
        if Path(path).exists():
            try:
                return ImageFont.truetype(path, size)
            except Exception:
                continue
    return ImageFont.load_default(size=size)


def _render_text_overlay(lines: list[str]) -> np.ndarray:
    """Return a TARGET_H × TARGET_W × 4 RGBA numpy array with the text burned in."""
    img = Image.new("RGBA", (TARGET_W, TARGET_H), (0, 0, 0, 0))
    if not lines:
        return np.array(img)

    draw = ImageDraw.Draw(img)
    pad = 14
    max_line_w = int(TARGET_W * 0.88)

    # Shrink font until every line fits within max_line_w
    font = _get_font(70)
    for size in range(70, 24, -2):
        font = _get_font(size)
        if all(draw.textbbox((0, 0), l, font=font)[2] <= max_line_w for l in lines):
            break

    line_sizes: list[tuple[int, int]] = []
    for line in lines:
        bb = draw.textbbox((0, 0), line, font=font)
        line_sizes.append((bb[2] - bb[0], bb[3] - bb[1]))

    total_h = sum(h for _, h in line_sizes) + pad * max(0, len(lines) - 1)
    y_center_px = int(TARGET_H * TEXT_Y_CENTER)
    y = y_center_px - total_h // 2
    y = max(int(TARGET_H * 0.12), min(y, int(TARGET_H * 0.88) - total_h))

    for line, (w, h) in zip(lines, line_sizes):
        x = (TARGET_W - w) // 2
        for dx, dy in ((-2, 2), (2, 2), (0, 3), (-2, -2), (2, -2)):
            draw.text((x + dx, y + dy), line, font=font, fill=(0, 0, 0, 210))
        draw.text((x, y), line, font=font, fill=(255, 255, 255, 255))
        y += h + pad

    return np.array(img)


def _fit_image_9_16(img: Image.Image) -> Image.Image:
    scale = max(TARGET_H / img.height, TARGET_W / img.width)
    new_w, new_h = int(img.width * scale), int(img.height * scale)
    img = img.resize((new_w, new_h), Image.LANCZOS)
    left, top = (new_w - TARGET_W) // 2, (new_h - TARGET_H) // 2
    return img.crop((left, top, left + TARGET_W, top + TARGET_H))


def _ken_burns(frame: np.ndarray, duration_s: float) -> "CompositeVideoClip":
    """Slow 8% zoom-in using pre-computed keyframes (avoids per-frame PIL overhead)."""
    h, w = frame.shape[:2]
    pil_img = Image.fromarray(frame)
    # ~10 keyframes/s is smooth enough for an 8% zoom; cap at 60 to bound memory
    n = max(2, min(int(duration_s * 10), 60))
    kf_dur = duration_s / n
    clips = []
    for i in range(n):
        t_mid = (i + 0.5) * kf_dur
        zoom = 1.0 + 0.08 * (t_mid / duration_s)
        cw, ch = int(w / zoom), int(h / zoom)
        x1, y1 = (w - cw) // 2, (h - ch) // 2
        resized = np.array(pil_img.crop((x1, y1, x1 + cw, y1 + ch)).resize((w, h), Image.BILINEAR))
        clips.append(ImageClip(resized).with_duration(kf_dur))
    return concatenate_videoclips(clips)


def _crop_to_9_16(clip: VideoFileClip) -> VideoFileClip:
    scale = max(TARGET_H / clip.h, TARGET_W / clip.w)
    new_w = int(clip.w * scale)
    new_h = int(clip.h * scale)
    clip = clip.resized((new_w, new_h))
    return clip.cropped(
        x_center=new_w / 2,
        y_center=new_h / 2,
        width=TARGET_W,
        height=TARGET_H,
    )


@contextmanager
def _closing(reader):
    """Wrap a MoviePy reader (VideoFileClip/AudioFileClip) so registering it on an
    ExitStack via `stack.enter_context(_closing(reader))` closes it on unwind
    WITHOUT letting a close()-time failure mask whatever exception triggered that
    unwind in the first place.

    A raw `stack.enter_context(reader)` does not have this property: ExitStack's
    own unwind does not suppress an exception raised by a registered context's
    __exit__ — it replaces whatever exception was propagating with that one. A
    real VideoFileClip reader's close() calls into FFMPEG_VideoReader.close(),
    which can itself raise (e.g. terminating/waiting on an already-dead ffmpeg
    subprocess) — plausible exactly when the render is failing because of
    corrupt/malformed input media, i.e. the same condition that's already raising
    the real error this stack is unwinding for. Without this wrapper, a reader's
    close() failure during cleanup would silently replace an operator-relevant
    corrupt-media error with an unrelated "close failed" message in job.error —
    this codebase's own invariant elsewhere (see worker/tasks/common.py's
    "errors while recording a failure ... never mask the original exception")
    otherwise holds everywhere except here without this wrapper.
    """
    try:
        yield reader
    finally:
        try:
            reader.close()
        except Exception:
            _log.exception("Failed to close a MoviePy reader during cleanup")


def _build_media_sub_clip(media_path: Path | None, duration_s: float, stack: ExitStack):
    """Build a single 9:16 clip from one image or video file.

    Every real VideoFileClip this call opens is registered on `stack` (via
    `_closing()`, see its own docstring) at the moment it's opened, so the
    caller's own `with ExitStack()` block guarantees it gets closed on every
    exit path — including a later open/transform in this same call raising —
    without this function needing to track or return anything itself. Neither
    concatenate_videoclips() (the default "chain" method only retains clip
    references when a clip has a mask) nor CompositeVideoClip.close() (only
    closes its synthetic bg/audio, never its .clips list) reach these nested
    readers, which is exactly why registration happens here rather than being
    left to a caller to notice. See
    docs/specs/2026-09-compositor-reader-ownership-module-design.md.
    """
    if not (media_path and media_path.exists()):
        black = np.zeros((TARGET_H, TARGET_W, 3), dtype=np.uint8)
        return ImageClip(black).with_duration(duration_s)
    if media_path.suffix.lower() in _IMAGE_EXTS:
        img = Image.open(media_path).convert("RGB")
        frame = np.array(_fit_image_9_16(img))
        return _ken_burns(frame, duration_s)

    raw = stack.enter_context(_closing(VideoFileClip(str(media_path), audio=False)))
    if raw.duration < duration_s:
        loops = math.ceil(duration_s / raw.duration) + 1
        # The probe clip is discarded in favor of N loop copies below. Closing
        # it here (rather than waiting for stack-exit) frees it right away
        # instead of holding an unused ffmpeg reader open for the whole
        # render; Clip.close() is idempotent (`if self.reader: ...`), so the
        # stack closing it again at exit is a verified no-op. Swallowed like
        # every other reader close in this module (see _closing()) — a
        # close()-time failure here must not abort an otherwise-successful
        # render over a discarded probe clip.
        try:
            raw.close()
        except Exception:
            _log.exception("Failed to close the discarded probe clip for %s", media_path)
        raw = concatenate_videoclips([
            stack.enter_context(_closing(VideoFileClip(str(media_path), audio=False)))
            for _ in range(loops)
        ])
    return _crop_to_9_16(raw).subclipped(0, duration_s)


_FONT_CANDIDATES = [
    "/System/Library/Fonts/Helvetica.ttc",
    "/System/Library/Fonts/Supplemental/Arial.ttf",
    "/usr/share/fonts/truetype/dejavu/DejaVuSans-Bold.ttf",
    "/usr/share/fonts/truetype/liberation/LiberationSans-Bold.ttf",
    "/usr/share/fonts/TTF/DejaVuSans-Bold.ttf",
]


# Fonts that have the Hindi letters AND the English ones, because drawtext takes one font for a line
# and "SIP में ₹500" needs both. (Noto Sans Devanagari has no English letters.)
_HINDI_FONT_CANDIDATES = [
    "/usr/share/fonts/truetype/lohit-devanagari/Lohit-Devanagari.ttf",
    "/System/Library/Fonts/Kohinoor.ttc",
    "/usr/share/fonts/lohit-devanagari-fonts/Lohit-Devanagari.ttf",
]


def _ffmpeg_font(line: str = "") -> str:
    for p in _HINDI_FONT_CANDIDATES if has_hindi(line) else _FONT_CANDIDATES:
        if Path(p).exists():
            return p
    return ""


@lru_cache(maxsize=1)
def _ffmpeg_joins_letters() -> bool:
    """Hindi letters change shape and place beside each other. drawtext does that since ffmpeg 6.1, the
    version that also brought `y_align`; an older one draws "कि" as "क" with the sign on the wrong side."""
    shown = subprocess.run(["ffmpeg", "-hide_banner", "-h", "filter=drawtext"], capture_output=True, text=True)
    return "y_align" in shown.stdout


def require_letters(text: str) -> None:
    """Stop before any work when this computer cannot draw the Hindi in `text`: a finished video with
    empty boxes looks like a success."""
    if not has_hindi(text):
        return
    if not _ffmpeg_font(text):
        raise ValueError("This reel has Hindi in it, and no font for Hindi letters is installed. "
                         "Rebuild the app (docker compose build), or install fonts-lohit-deva.")
    if not _ffmpeg_joins_letters():
        raise ValueError("This reel has Hindi in it, and this ffmpeg cannot join Hindi letters. It needs ffmpeg 6.1 or newer.")


def _fit_font_size(line: str) -> int:
    """The normal size, or smaller for a line (capitals, mostly) that would not fit the width."""
    font = _ffmpeg_font(line)
    size = _FONT_SIZE * _HINDI_SCALE_PCT // 100 if has_hindi(line) else _FONT_SIZE
    if not font:
        return size
    from PIL import ImageFont
    width = ImageFont.truetype(font, size).getlength(line)
    limit = TARGET_W * 0.95
    return size if width <= limit else max(1, int(size * limit / width))


def _pieces(line: str) -> list[tuple[str, str]]:
    """(text, x position) for each drawtext that a line needs. HarfBuzz takes the rules for joining letters
    from the first letter of the text, and drawtext gives it the whole line: in "SIP में निवेश" those are the
    English ones, and the Hindi comes out as loose signs on top of each other. So the English words before the
    first Hindi word are drawn on their own. English after Hindi needs nothing."""
    middle = "(w-text_w)/2"
    first = next((m for m in re.finditer(r"\S+", line) if has_hindi(m.group())), None)
    at = first.start() + re.search("[\u0900-\u097f]", first.group()).start() if first else 0   # "SIP-वाला"
    font = _ffmpeg_font(line)
    if not re.search("[A-Za-z]", line[:at]) or not font:
        return [(line, middle)]
    from PIL import ImageFont
    sized = ImageFont.truetype(font, _fit_font_size(line))
    head, whole = sized.getlength(_curly(line[:at])), sized.getlength(_curly(line[:at])) + sized.getlength(_curly(line[at:]))
    left = (TARGET_W - whole) / 2
    return [(line[:at].rstrip(), f"{left:.0f}"), (line[at:], f"{left + head:.0f}")]


def _look(line: str, color: str) -> str:
    """Font, and for Hindi the strokes around it: its font has one weight only, which is thin next to the
    bold English one. `y_align=font` keeps the bar on top of the letters at one height from line to line."""
    font = _ffmpeg_font(line)
    clause = f":fontfile={font}" if font else ""
    return clause + (f":borderw={_HINDI_STROKE}:bordercolor={color}:y_align=font" if has_hindi(line) else "")


def _curly(text: str) -> str:
    return text.replace("'", "’")   # curly apostrophe — safe in filter string


def _escape_drawtext(text: str) -> str:
    """Escape text for FFmpeg drawtext filter.

    No `%` handling here on purpose — drawtext's `%`-expansion engine is
    disabled wholesale via `:expansion=none` on the filter itself (see
    _build_text_filter()), not per-character escaping. The old `\\%`
    escape never actually reached drawtext as an escape: ffmpeg's own
    generic option-value parser strips a single backslash before
    drawtext's `%`-expansion parser sees the value, so `\\%` arrived
    there indistinguishable from a bare `%` — itself a "Stray %" parse
    error with expansion left at its default. Confirmed against real
    ffmpeg that a bare `%`, the old `\\%` escape, and `%%` all fail
    identically. With expansion=none, `\\%` and `%` render byte-identical
    (verified by real-ffmpeg frame comparison) — either would work, but a
    bare `%` is simpler and matches every other unescaped character this
    function leaves alone.
    """
    text = text.replace("\\", "\\\\")
    text = _curly(text)
    text = text.replace(":", "\\:")
    return text


def _whisper_timestamps(
    lines: list[str],
    segments: list,  # list[CaptionSegment] — avoided import for optional dep
    beat_start: float,
    beat_dur: float,
) -> list[tuple[str, float, float]]:
    """Map on_screen_text lines to Whisper word-level timestamps.

    Divides the Whisper word stream proportionally across the N lines,
    producing absolute (start, end) times anchored to beat_start.

    Requires len(segments) >= len(lines): with fewer words than lines the
    slice arithmetic wraps to segments[-1] and lines overlap on screen.
    The caller checks this and falls back to proportional timing.
    """
    n = len(lines)
    m = len(segments)
    result = []
    for i, line in enumerate(lines):
        first = segments[i * m // n]
        last = segments[min((i + 1) * m // n, m) - 1]
        abs_start = max(beat_start, beat_start + first.start_s)
        abs_end = min(beat_start + beat_dur, beat_start + last.end_s)
        abs_end = max(abs_start + 0.4, abs_end)  # floor so flash is readable
        result.append((line, abs_start, abs_end))
    return result


def _build_beat_transcripts(beat_vo_paths: list[Path | None]) -> list:
    """One `transcribe_audio()` call per beat with VO audio — `None` for beats with
    no/missing audio. Always called at `transcribe_audio()`'s default
    `beat_offset_s=0.0` for every beat, never a per-beat cumulative offset: this list
    (via `.words`) feeds `_build_text_filter()` -> `_whisper_timestamps()`, which
    itself adds each beat's cumulative start time to convert beat-relative ->
    absolute. Passing a non-zero offset here would double-apply that shift and
    silently corrupt burned-in-text timing for every beat past the first — see
    `engine/render/captions.py::TranscriptResult`'s docstring and CLAUDE.md's Key
    conventions entry for this exact rule. `composite_cut()` also reads `.segments`
    off this same list to build SRT cues, shifting those itself at that call site
    (never inside `transcribe_audio()`) for the identical reason.
    """
    from engine.render.captions import transcribe_audio
    return [
        transcribe_audio(vp) if vp and vp.exists() else None
        for vp in beat_vo_paths
    ]


def _build_spoken_captions(beats: list[dict], durations: list[float],
                           vo_paths: list[Path | None], transcripts: list) -> list[list]:
    """Captions of what is said, per beat; [] for a beat whose on-screen lines the operator wrote
    (or that has none), which keeps those lines. Beat-relative, like `transcripts`."""
    from engine.render.spoken_captions import is_automatic, load_words, spoken_captions
    result: list[list] = []
    for beat, duration, vo_path, tr in zip(beats, durations, vo_paths, transcripts):
        vo = beat.get("vo_script")
        if not is_automatic(vo, beat.get("on_screen_text")):
            result.append([])
            continue
        words = load_words(vo_path) or ([(w.text, w.start_s) for w in tr.words] if tr else [])
        result.append(spoken_captions(vo, duration, words))
    return result


_FONT_SIZE = 60
_HINDI_STROKE = 2
_HINDI_SCALE_PCT = 115       # the Hindi font draws smaller letters at the same size
_TEXT_Y = int(TARGET_H * TEXT_Y_CENTER) - _FONT_SIZE // 2  # single centred line at 73%
DEFAULT_TEXT_COLOR = "white"

# Curated named colors ffmpeg's drawtext filter recognizes, offered on the create-reel
# form — deliberately not a free-text/hex field. `text_color` is interpolated directly
# into the filter string as `fontcolor={text_color}` with no escaping (unlike the text
# content itself, which _escape_drawtext() sanitizes); an unvalidated value here would
# be a filter-graph injection point, not just a rendering-quality one. (value, display label).
CURATED_TEXT_COLORS: list[tuple[str, str]] = [
    (DEFAULT_TEXT_COLOR, "White — default"),
    ("yellow", "Yellow"),
    ("cyan", "Cyan"),
    ("red", "Red"),
    ("orange", "Orange"),
    ("black", "Black"),
]
_CURATED_TEXT_COLOR_NAMES = {c for c, _ in CURATED_TEXT_COLORS}


# Shortest on-screen / caption window the proportional fallbacks will place.
_MIN_SPAN_S = 0.3

# VO sentence boundaries for the proportional fallbacks: . ! ?, the Hindi full stops and the em dash.
_SENTENCE_SPLIT_RE = re.compile(r"[.!?\u0964\u0965\u2014]+")


def _split_vo_sentences(vo: str | None) -> list[str]:
    """Non-empty, stripped VO sentences — the weights unit of both no-Whisper timing
    fallbacks (`_build_text_filter()`'s drawtext windows, `_proportional_caption_cues()`)."""
    return [s.strip() for s in _SENTENCE_SPLIT_RE.split(vo or "") if s.strip()]


def _proportional_spans(
    weights: list[int],
    total_weight: float,
    duration: float,
    start: float = 0.0,
) -> list[tuple[int, float, float]]:
    """Place items one after another across `duration`, each taking its share
    `weight / total_weight` of it. Returns `(index, span_start, span_end)` per PLACED
    item, in absolute time (`start` is the beat's own start; pass 0.0 for beat-relative).

    `total_weight` is explicit rather than `sum(weights)` because the drawtext caller
    divides by the word count of ALL VO sentences while placing only its (<= 5)
    on-screen lines. Policy shared by both callers, deliberately in one place:
    a span is at least `_MIN_SPAN_S`; nothing is placed once the cursor reaches the
    end; the last placed span is stretched to exactly the end (which is also what
    bounds a span that would overrun it — no separate clamp is needed).

    Known quirk, preserved verbatim from the two original copies: when
    `duration / n < _MIN_SPAN_S` the floor makes the cursor outrun the beat, so later
    items are not placed at all.
    """
    end = start + duration
    spans: list[tuple[int, float, float]] = []
    t = start
    for i, w in enumerate(weights):
        seg = max(_MIN_SPAN_S, duration * w / total_weight)
        if t < end:
            spans.append((i, t, t + seg))
        t += seg
    if spans:
        i, span_start, _ = spans[-1]
        spans[-1] = (i, span_start, end)
    return spans


def _build_text_filter(
    beats: list[dict],
    beat_durations: list[float],
    beat_transcripts: list[list | None] | None = None,
    text_color: str = DEFAULT_TEXT_COLOR,
    spoken: list[list] | None = None,
) -> str:
    """
    Build an FFmpeg drawtext filter chain.

    Each on_screen_text line is shown sequentially for its proportional share
    of the beat's duration (duration / n lines). When Whisper transcripts are
    available, _whisper_timestamps() maps lines to word-level timestamps instead.

    `spoken` (see _build_spoken_captions()) replaces a beat's lines with captions of what is
    said, already timed relative to the beat.
    """
    if text_color not in _CURATED_TEXT_COLOR_NAMES:
        text_color = DEFAULT_TEXT_COLOR   # defense in depth — see CURATED_TEXT_COLORS' docstring
    parts: list[str] = []
    t_start = 0.0

    for bi, (beat, duration) in enumerate(zip(beats, beat_durations)):
        lines = (beat.get("on_screen_text") or [])[:5]
        cues = spoken[bi] if spoken else []
        if not lines and not cues:
            t_start += duration
            continue

        n = len(lines)
        transcripts = (beat_transcripts[bi]
                       if beat_transcripts and bi < len(beat_transcripts)
                       else None)

        if cues:
            timed = [(c.text, t_start + c.start_s, t_start + c.end_s) for c in cues]
        elif transcripts and len(transcripts) >= n:
            timed = _whisper_timestamps(lines, transcripts, t_start, duration)
        else:
            # Word-count proportional: longer sentences stay on screen longer.
            # Use ALL VO sentences for the denominator so each line's duration
            # reflects its true fraction of the audio, even when on_screen_text
            # has fewer lines than sentences.
            all_wcs = [len(s.split()) for s in _split_vo_sentences(beat.get("vo_script", ""))]
            W_total = sum(all_wcs) if all_wcs else n
            # Per-line word counts: real sentence for the first len(sentences) lines,
            # weight=1 for any extra lines beyond the sentence count.
            line_wcs = [all_wcs[i] if i < len(all_wcs) else 1 for i in range(n)]
            timed = [
                (lines[i], seg_start, seg_end)
                for i, seg_start, seg_end in _proportional_spans(
                    line_wcs, W_total, duration, t_start
                )
            ]

        for line, seg_start, seg_end in timed:
            for piece, x in _pieces(line):
                escaped = _escape_drawtext(piece)
                parts.append(
                    f"drawtext=enable='between(t,{seg_start:.3f},{seg_end:.3f})'"
                    f":text='{escaped}'"
                    f":expansion=none"
                    f"{_look(line, text_color)}"
                    f":fontsize={_fit_font_size(line)}:fontcolor={text_color}"
                    f":shadowcolor=black@0.85:shadowx=2:shadowy=2"
                    f":x={x}:y={_TEXT_Y}"
                )

        t_start += duration

    return ",".join(parts) if parts else "null"


def _center_crop_half(clip):
    """Crop an already-9:16 (TARGET_W x TARGET_H) clip to its centered half-width
    strip, for the 2-up collage layout. A pure lazy MoviePy transform — like
    .resized()/.subclipped() elsewhere in this file, it shares the underlying
    reader via shallow copy and opens no new VideoFileClip. Both _ken_burns()'s
    zoom keyframes and this crop are centered on the same full frame, so nesting
    them stays centered at every timestamp — no independent drift."""
    return clip.cropped(
        x_center=clip.w / 2, y_center=clip.h / 2,
        width=TARGET_W // 2, height=TARGET_H,
    )


def _build_collage_clip(media_paths: list[Path | None], duration_s: float, stack: ExitStack):
    """2-up side-by-side layout for a beat with exactly two resolved media items,
    e.g. a beat naming two people, each with their own Wikipedia photo (the
    realistic multi-item case — see engine/render/asset_sourcer.py::
    resolve_beat_assets()'s Wikipedia branch). Both items play for the FULL beat
    duration side by side, instead of _build_beat_clip()'s default sequential
    cycling (duration split N ways). Only used for exactly 2 items — see
    docs/specs/2026-09-multi-image-collage-system-design.md for why 3+ falls
    back to sequential rather than a grid.

    Both _build_media_sub_clip() calls below register any real VideoFileClip
    they open directly onto `stack` as they open it — this function needs no
    partial-failure handling of its own: whichever call raises, or if
    _center_crop_half()/CompositeVideoClip(...) raises after both already
    succeeded, `stack`'s own unwind on exit closes everything already
    registered. (A security review on the original manual-tuple version of
    this function caught that its first draft's try/except only covered the
    second _build_media_sub_clip() call, leaking both readers if the
    crop/composite step itself failed — ExitStack makes that class of gap
    structurally impossible rather than dependent on the try block's exact
    boundary.) bg_color=(0, 0, 0) on the composite avoids MoviePy's
    transparent/alpha-mask compositing path (real per-frame work) — the two
    halves already tile the full frame edge to edge, so no background pixel is
    ever visible anyway.
    """
    left_clip = _build_media_sub_clip(media_paths[0], duration_s, stack)
    right_clip = _build_media_sub_clip(media_paths[1], duration_s, stack)
    left = _center_crop_half(left_clip).with_position((0, 0))
    right = _center_crop_half(right_clip).with_position((TARGET_W // 2, 0))
    return CompositeVideoClip([left, right], size=(TARGET_W, TARGET_H), bg_color=(0, 0, 0))


def _build_footage_clip(clips: list[Path], duration_s: float, stack: ExitStack):
    """The beat's footage as one file of shots (see shots.py), read by one VideoFileClip. The folder is
    put on `stack` before the reader, so the reader is closed first."""
    folder = stack.enter_context(tempfile.TemporaryDirectory(prefix="shots_", ignore_cleanup_errors=True))
    joined = Path(folder) / "beat.mp4"
    shots.build(clips, duration_s, joined, width=TARGET_W, height=TARGET_H, fps=FPS)
    reader = stack.enter_context(_closing(VideoFileClip(str(joined), audio=False)))
    return reader.subclipped(0, duration_s)


def _build_beat_clip(
    media_paths: list[Path | None],
    duration_s: float,
    stack: ExitStack,
):
    """Build the video clip for a beat — no text overlay (added by FFmpeg pass).

    Every real VideoFileClip opened across this beat's media items is
    registered on `stack` by _build_media_sub_clip()/_build_collage_clip()
    themselves, at the moment each is opened — this function needs no local
    readers list or partial-failure cleanup of its own: whichever item's
    build call raises, `stack`'s own unwind on exit closes everything already
    registered, including readers opened by earlier, already-succeeded items
    in this same beat.
    """
    duration_s = max(duration_s, 0.5)

    if not media_paths:
        media_paths = [None]

    # Footage: a new shot every few seconds. Two clips of footage take turns; only two photos (two people
    # named in one beat) are shown side by side.
    # A clip that is gone from the disk is left out, as long as another one is there.
    there = [p for p in media_paths if p is not None and p.exists()]
    if there and all(p.suffix.lower() not in _IMAGE_EXTS for p in there):
        return _build_footage_clip(there, duration_s, stack)

    # Exactly 2 items -> side-by-side collage, both playing the full beat
    # duration. This branch must stay AFTER the duration floor and the
    # empty-list guard above — placed earlier, a short real beat would reach
    # _build_collage_clip() with an unfloored (possibly near-zero) duration,
    # diverging from every other path's guarantee. See
    # docs/specs/2026-09-multi-image-collage-system-design.md Correction 2.
    if len(media_paths) == 2:
        return _build_collage_clip(media_paths, duration_s, stack)

    per = duration_s / len(media_paths)
    sub_clips = [_build_media_sub_clip(p, per, stack) for p in media_paths]
    return concatenate_videoclips(sub_clips) if len(sub_clips) > 1 else sub_clips[0]


_MUSIC_VOLUME = 0.18       # music level under narration, once ducked further by sidechaincompress
_MUSIC_ONLY_VOLUME = 0.7   # music level when there's no VO to duck against


def _build_ffmpeg_args(
    notxt_path: Path,
    tmp_path: Path,
    text_filter: str,
    music_path: Path | None,
    has_vo_audio: bool,
    total_duration: float = 0.0,
) -> list[str]:
    """Build the ffmpeg drawtext (+ optional music mixing) command.

    Kept as a pure function (no subprocess execution) so the filter graph is
    unit-testable without needing a real ffmpeg binary.
    """
    if music_path is None:
        return [
            "ffmpeg", "-y", "-i", str(notxt_path),
            "-vf", text_filter,
            "-c:a", "copy",
            "-c:v", "libx264",
            str(tmp_path),
        ]

    # The music input is looped indefinitely (-stream_loop -1 below) — atrim
    # gives ffmpeg an explicit, unambiguous stop point for it. Relying on
    # -shortest alone is not enough: without a bound in the filtergraph itself,
    # an infinite input into a filter chain with no other duration reference
    # (the has_vo_audio=False case has no [0:a] at all) can make ffmpeg's
    # internal filter buffering misbehave — reproduced in testing as a bogus
    # "No space left on device" filtering error with plenty of real disk free.
    trim = f"atrim=duration={total_duration:.3f},"

    if has_vo_audio:
        # Duck music under the VO via sidechaincompress — smooth, proportional
        # volume reduction driven by the VO's envelope. (CLAUDE.md's roadmap
        # notes mention "agate" as the planned approach; sidechaincompress is
        # used instead — agate is a hard on/off noise gate, not the smooth
        # ducking a narrated video actually wants. normalize=0 on amix keeps
        # the VO at its original level; without it amix halves both inputs'
        # volume to prevent clipping, which would quietly undercut the VO.)
        filter_complex = (
            f"[0:v]{text_filter}[vout];"
            f"[1:a]{trim}volume={_MUSIC_VOLUME}[music];"
            f"[music][0:a]sidechaincompress=threshold=0.05:ratio=8:attack=5:release=300[ducked];"
            f"[0:a][ducked]amix=inputs=2:duration=first:dropout_transition=0:normalize=0[aout]"
        )
    else:
        # No VO to duck against (music_only/silent voiceover_mode) — just mix
        # the looped/trimmed music track in at a normal listening level.
        filter_complex = f"[0:v]{text_filter}[vout];[1:a]{trim}volume={_MUSIC_ONLY_VOLUME}[aout]"

    return [
        "ffmpeg", "-y",
        "-i", str(notxt_path),
        "-stream_loop", "-1", "-i", str(music_path),
        "-filter_complex", filter_complex,
        "-map", "[vout]", "-map", "[aout]",
        "-c:v", "libx264", "-c:a", "aac",
        "-shortest",  # music is looped indefinitely (-stream_loop -1) — must be capped
        str(tmp_path),
    ]


def _proportional_caption_cues(vo_script: str, duration: float) -> list:
    """Fallback per-beat SRT cues when a beat's Whisper `.segments` came back empty
    (Whisper not installed, or the beat has no VO audio at all). Reuses the exact
    same proportional word-count-based timing technique `_build_text_filter()`
    already uses for its own no-Whisper fallback (`re.split(r"[.!?—]+", vo)`) — not a
    second implementation — applied to every VO sentence rather than only the
    (5-line-capped) `on_screen_text` summary: a real caption track should cover the
    full VO, not a truncated highlight reel of it (see
    docs/specs/2026-09-srt-caption-export-system-design.md §3.2). Returns
    beat-relative `CaptionSegment` cues — the caller shifts to absolute time.
    """
    from engine.render.captions import CaptionSegment

    sentences = _split_vo_sentences(vo_script)
    if not sentences:
        return []

    word_counts = [len(s.split()) for s in sentences]
    total_words = sum(word_counts) or len(sentences)
    return [
        CaptionSegment(text=sentences[i], start_s=start, end_s=end)
        for i, start, end in _proportional_spans(word_counts, total_words, duration)
    ]


# Extra candidate timestamps as fractions of total duration, sampled alongside the
# original ~0.5s-in frame (kept first/unchanged so a caller that only reads
# thumbnail_candidates[0] sees exactly the old single-frame behavior).
_THUMBNAIL_CANDIDATE_FRACTIONS = (0.25, 0.6, 0.85)


def _write_thumbnail_candidates(final, thumbnail_path: Path) -> list[Path]:
    thumbnail_path.parent.mkdir(parents=True, exist_ok=True)
    timestamps = [min(0.5, final.duration - 0.05)] + [
        min(max(frac * final.duration, 0.1), final.duration - 0.05)
        for frac in _THUMBNAIL_CANDIDATE_FRACTIONS
    ]
    paths = []
    for i, t in enumerate(timestamps):
        path = thumbnail_path if i == 0 else thumbnail_path.with_name(
            f"{thumbnail_path.stem}_{i}{thumbnail_path.suffix}"
        )
        frame = final.get_frame(max(t, 0.0))
        Image.fromarray(frame).save(str(path))
        paths.append(path)
    return paths


def composite_cut(
    beats: list[dict],
    beat_video_paths: list[list[Path | None]],
    beat_vo_paths: list[Path | None],
    output_path: Path,
    thumbnail_path: Path,
    music_path: Path | None = None,
    text_color: str = DEFAULT_TEXT_COLOR,
) -> tuple[float, list[Path], Path | None]:
    """
    Assemble beats into a single 9:16 MP4.
    Returns (total duration in seconds, thumbnail candidate paths — [0] is
    thumbnail_path itself, subtitle .srt path or None if there was nothing to
    caption — e.g. every beat's vo_script is empty, as in silent voiceover_mode).
    """
    output_path.parent.mkdir(parents=True, exist_ok=True)
    thumbnail_path.parent.mkdir(parents=True, exist_ok=True)

    beat_clips = []
    vo_tracks: list[AudioFileClip] = []
    beat_durations: list[float] = []
    t = 0.0
    final = None
    # Both intermediates are named per ATTEMPT, not per cut. The job fencing in
    # worker/tasks/common.py keeps a superseded run from writing the database, but it says nothing
    # about the filesystem: the reaper can resume a stale `render` job while the original process is
    # still alive (a false-positive staleness detection is a documented, non-exotic case), and two
    # renders of one cut sharing a fixed temp name is exactly the bug asset_sourcer._tmp_path_for
    # already exists to prevent — one writer's os.replace finding the other's file gone.
    attempt = uuid.uuid4().hex[:8]
    notxt_path = output_path.with_suffix(f".{attempt}.notxt.mp4")
    # Named per attempt, so unlike the old fixed name nothing ever overwrites it: both intermediates
    # have to be removed on EVERY exit, not just the ffmpeg-exit-code path (see the finally below).
    tmp_path = output_path.with_suffix(f".{attempt}.tmp.mp4")

    # `stack` owns closing every real VideoFileClip/AudioFileClip opened
    # anywhere in this render, at whatever depth — _build_beat_clip() and its
    # callees register readers onto it directly as they open them, and the VO
    # loop below registers each beat's AudioFileClip the same way. Its own
    # unwind on this `with` block's exit (happy path or exception, from any
    # nesting depth) is what guarantees closure — no manual readers list or
    # per-layer try/except/close-and-reraise is needed anywhere in this call
    # chain anymore. See docs/specs/2026-09-compositor-reader-ownership-
    # module-design.md for why this replaced the previous manual
    # (clip, readers)-tuple threading, which independently missed this exact
    # closure discipline 5 times across 2 PRs.
    #
    # `final` (the whole-reel CompositeVideoClip) is NOT put on `stack` — it's
    # a single top-level object, already explicitly closed in the inner
    # try/finally below, and was never part of the 5x-recurrence bug class
    # (that was specifically about *nested* readers CompositeVideoClip.close()
    # doesn't cascade to).
    #
    # The inner try/finally still exists for `final`/`notxt_path` cleanup —
    # _write_thumbnail_candidates() and the per-beat loop both stay INSIDE it
    # (two separate review-caught corrections from before this refactor,
    # still load-bearing): either raising outside it would skip `final`'s own
    # close below.
    with ExitStack() as stack:
        try:
            for beat, media_paths, vo_path in zip(beats, beat_video_paths, beat_vo_paths):
                duration = float(beat.get("duration_s", 5.0))
                beat_durations.append(duration)

                beat_clips.append(_build_beat_clip(media_paths, duration, stack))

                if vo_path and vo_path.exists():
                    try:
                        track = stack.enter_context(_closing(AudioFileClip(str(vo_path))))
                        if track.duration > duration:
                            track = track.subclipped(0, duration)
                        track = track.with_effects(
                            [AudioFadeIn(0.12), AudioFadeOut(0.12)]
                        ).with_start(t)
                        vo_tracks.append(track)
                    except Exception:
                        _log.exception("Failed to load VO track %s for beat at t=%.2fs — beat will be silent", vo_path, t)
                        # The AudioFileClip (if it got as far as opening) is
                        # already registered on `stack` the moment it opened,
                        # regardless of whether a later transform
                        # (.subclipped()/.with_effects()/.with_start()) is
                        # what actually raised — no separate close-on-except
                        # needed here; `stack` closes it when this `with`
                        # block exits either way.

                t += duration

            final = concatenate_videoclips(beat_clips, method="compose")

            if vo_tracks:
                final = final.with_audio(CompositeAudioClip(vo_tracks))

            # Candidate thumbnails at a few points across the reel (no text yet —
            # that's added below). thumbnail_candidates[0] is always thumbnail_path
            # itself, so a caller that ignores the rest of the list gets exactly the
            # old single-frame behavior at exactly the old timestamp.
            thumbnail_candidates = _write_thumbnail_candidates(final, thumbnail_path)

            final.write_videofile(
                str(notxt_path),
                fps=FPS,
                codec="libx264",
                audio_codec="aac",
                logger=None,
            )
            total_duration = float(final.duration)

            # Attempt Whisper transcription per beat — one call serves both the
            # burned-in-text timing below (.words) and the SRT cues built after it
            # (.segments). Falls back to proportional timing if Whisper is not installed.
            transcripts = _build_beat_transcripts(beat_vo_paths)
            beat_transcripts: list[list | None] = [
                (tr.words or None) if tr else None for tr in transcripts
            ]
            spoken = _build_spoken_captions(beats, beat_durations, beat_vo_paths, transcripts)
            text_filter = _build_text_filter(beats, beat_durations, beat_transcripts, text_color, spoken)
            # Write to a temp path first; atomic replace so a killed process never
            # leaves a half-written servable file.
            ffmpeg_args = _build_ffmpeg_args(
                notxt_path, tmp_path, text_filter,
                music_path=music_path, has_vo_audio=bool(vo_tracks),
                total_duration=total_duration,
            )
            result = subprocess.run(ffmpeg_args, capture_output=True)
            if result.returncode != 0:
                raise RuntimeError(
                    f"FFmpeg text/audio pass failed (exit {result.returncode}):\n"
                    + result.stderr.decode(errors="replace")
                )
            os.replace(tmp_path, output_path)

            # Build SRT cues from the same Whisper pass: each beat's .segments (or, when
            # Whisper produced none for that beat — not installed, or the beat has no VO
            # audio — the same proportional vo_script-sentence-split fallback
            # _build_text_filter() already uses above) shifted from beat-relative to the
            # reel's absolute timeline via an EXPLICIT running sum over beat_durations.
            # This deliberately does NOT reuse the `t` loop variable from the first loop
            # above — that loop has already run to completion by this point and `t` holds
            # only the reel's final total duration, not a per-beat cumulative offset.
            # This mirrors exactly what _whisper_timestamps() already does for .words,
            # just performed here instead of inside transcribe_audio() — see
            # engine/render/captions.py::TranscriptResult's docstring and CLAUDE.md's Key
            # conventions entry for this offset-handling rule.
            from engine.render import srt as srt_writer
            from engine.render.captions import CaptionSegment

            srt_cues: list[CaptionSegment] = []
            cue_offset = 0.0
            for bi, (beat, duration) in enumerate(zip(beats, beat_durations)):
                tr = transcripts[bi] if bi < len(transcripts) else None
                beat_segments = spoken[bi] or (tr.segments if tr else [])
                if not beat_segments:
                    beat_segments = _proportional_caption_cues(beat.get("vo_script", ""), duration)
                for cue in beat_segments:
                    srt_cues.append(
                        CaptionSegment(
                            text=cue.text,
                            start_s=cue_offset + cue.start_s,
                            end_s=cue_offset + cue.end_s,
                        )
                    )
                cue_offset += duration

            subtitle_path = srt_writer.write_srt(srt_cues, output_path.with_suffix(".srt"))
        finally:
            notxt_path.unlink(missing_ok=True)
            tmp_path.unlink(missing_ok=True)   # a no-op once os.replace moved it
            try:
                final.close()
            except Exception:
                pass

    return total_duration, thumbnail_candidates, subtitle_path
