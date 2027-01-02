"""On-screen captions that say what the voice says, when it says it.

`on_screen_text` holds only the first ~28 characters of each sentence, so showing it for the
whole sentence leaves a cut-off line on screen while the voice moves on. When those lines are the
automatic ones, this module replaces them at render time with the full spoken text in short
pieces, each appearing on its first word. Lines the operator wrote are left alone.

Every time in this module is beat-relative; the compositor adds the beat's start.
"""
import json
import re
from pathlib import Path

from engine.generation.script_parser import _MAX_LINE_CHARS, derive_on_screen
from engine.render.captions import CaptionSegment

_SENTENCE_END = re.compile(r"[.!?…।॥][\"'”’)]*$")
_SHORT_FORM = re.compile(r"^(?:Dr|Mr|Mrs|Ms|Rs|St|vs|रु|डॉ|e\.g|i\.e)\.$", re.IGNORECASE)
_PAUSE_END = re.compile(r"[,;:—–]$")
_NO_SPACE = re.compile(r"([।॥])(?=\w)")   # "यह है।वह था"
_HAS_SOUND = re.compile(r"\w")


def words_path(audio_path: Path) -> Path:
    """Where the word times of a voice file are kept, next to it."""
    return audio_path.with_suffix(".words.json")


def load_words(audio_path: Path | None) -> list[tuple[str, float]]:
    """(word, start in seconds) as the speech service reported them; [] if there are none."""
    if audio_path is None:
        return []
    try:
        rows = json.loads(words_path(audio_path).read_text(encoding="utf-8"))
        return [(str(w), float(s)) for w, s in rows]
    except (OSError, ValueError, TypeError):
        return []


def is_automatic(vo: str | None, lines: list[str] | None) -> bool:
    """True when `lines` are what derive_on_screen() makes of `vo` (it is called with a limit
    of 3 or 5), i.e. nobody wrote them by hand. No lines at all means "show no text"."""
    return bool(vo and vo.strip() and lines) and any(
        lines == derive_on_screen(vo, max_items=n) for n in (3, 5))


def split_captions(vo: str) -> list[list[str]]:
    """The spoken words in pieces that fit one line. A piece ends with its sentence; otherwise it
    is filled, preferring to end at a comma, and never leaves one short word alone at the end."""
    pieces: list[list[str]] = []
    line: list[str] = []
    for word in _NO_SPACE.sub(r"\1 ", vo).split():
        if line and len(" ".join([*line, word])) > _MAX_LINE_CHARS:
            pieces.append(line)
            line = []
        line.append(word)
        text = " ".join(line)
        ends = _SENTENCE_END.search(word) and not _SHORT_FORM.match(word)
        if ends or (_PAUSE_END.search(word) and len(text) >= _MAX_LINE_CHARS // 2):
            pieces.append(line)
            line = []
    if line:
        pieces.append(line)
    for before, last in zip(pieces, pieces[1:]):
        moved = " ".join([before[-1], *last])
        if (len(last) == 1 and len(before) > 2 and len(moved) <= _MAX_LINE_CHARS
                and not _SENTENCE_END.search(before[-1]) and not _PAUSE_END.search(before[-1])):
            last.insert(0, before.pop())
    return pieces


def _word_starts(vo_words: list[str], spoken: list[tuple[str, float]]) -> list[float | None]:
    """Start time of each written word. The service reports words its own way ("2-0" may be
    three words, a dash none), so they are matched by position in the text, not by count."""
    from engine.render.tts import _normalize_for_tts

    said = [_normalize_for_tts(w).lower() for w in vo_words]
    text, begins = "", []
    for w in said:
        begins.append(len(text))
        text += w + " "
    starts: list[float | None] = [None] * len(vo_words)
    at = i = 0
    for word, start in spoken:
        found = text.find(word.lower(), at, at + 60)
        if found < 0:
            continue
        at = found + len(word)
        while i + 1 < len(begins) and begins[i + 1] <= found:
            i += 1
        if starts[i] is None:
            starts[i] = start
    return starts


def spoken_captions(vo: str, duration: float, spoken: list[tuple[str, float]]) -> list[CaptionSegment]:
    """The captions of one beat. With word times, each piece starts on its first word and stays
    until the next one. Without them, pieces share the beat by length."""
    pieces = [p for p in split_captions(vo) if any(_HAS_SOUND.search(w) for w in p)]
    if not pieces or duration <= 0:
        return []
    sizes = [len(" ".join(p)) for p in pieces]
    begins = [duration * sum(sizes[:k]) / sum(sizes) for k in range(len(pieces))]

    words = [w for p in pieces for w in p]
    starts = _word_starts(words, spoken)
    sounded = [s for w, s in zip(words, starts) if _HAS_SOUND.search(w)]
    if spoken and sum(s is not None for s in sounded) >= 0.8 * len(sounded):
        k = 0
        timed = []
        for p in pieces:
            timed.append(next((s for s in starts[k:k + len(p)] if s is not None), None))
            k += len(p)
        if None not in timed:
            begins = timed
    begins[0] = 0.0
    ends = [*begins[1:], duration]
    return [CaptionSegment(text=" ".join(p), start_s=b, end_s=min(e, duration))
            for p, b, e in zip(pieces, begins, ends) if b < min(e, duration)]
