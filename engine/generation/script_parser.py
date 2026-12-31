"""
Structured-script parser for the guide generation pipeline.

When the user provides a labelled script (GOALKEEPER / DEFENSE / MIDFIELD sections),
we parse it ourselves instead of asking the LLM to do so.  The LLM is then asked only
for visual_direction descriptions — a much simpler task it handles reliably.
"""
import re
from dataclasses import dataclass, field

WORDS_PER_SEC = 2.3   # comfortable English speech rate
MIN_BEAT_S = 3.0      # shorter floor so 2-word beats aren't padded with silence
MAX_BEAT_S = 30.0

# A label on its own line: in capitals ("CONFLICT / WEAKNESS", "STEP 1:", "**HOOK**", "# DEFENSE"), or
# one of the usual section names in any case ("Hook", "Call to action:").
_NAMED = r"(?:hook|intro|introduction|conflict|weakness|call to action|cta|ending|outro|conclusion|(?:step|part|scene|section|beat|point) \d{1,2})"
_CAPS = r"(?=[A-Z][^A-Za-z\n]*[A-Z])[A-Z][A-Z0-9 /&'’\-]{2,}"
_SECTION_RE = re.compile(rf"^(?:#+\s*)?[*_]{{0,2}}({_CAPS}|(?i:{_NAMED})(?:: *{_CAPS})?)\s*(?:\([^()\n]*\)\s*)?:?[*_]{{0,2}}:?\s*$")
_NAMED_RE = re.compile(rf"(?i:{_NAMED})\b")
# "Hook: Did you know …": a usual section name with its words on the same line.
_INLINE_SECTION_RE = re.compile(rf"^[*_]{{0,2}}((?i:{_NAMED}))[*_]{{0,2}}\s*:[*_]{{0,2}}\s+(\S.*)$")

# "[Visual: a red kite over a field]" says what to show. It is never spoken. Other notes in the same
# form ("[Music: calm]", "[SFX: whoosh]") are not spoken either.
_NOTE_RE = re.compile(r"\[\s*([A-Za-z][A-Za-z \-]{1,20}?)\s*:\s*([^\]\n]*)\]?")
_VISUAL_NOTES = {"visual", "visuals", "video", "footage", "shot", "scene", "b-roll", "broll", "image", "photo"}

# "PlayerName: rest of text", at the start of a line or of a sentence only: in "My advice for New York:
# do not rent" the words before the colon are speech.
_PLAYER_COLON_RE = re.compile(
    r"(?m)(?:(?<=[.!?] )|^[ \t]*)([A-Z][a-z]+(?: [A-Z][a-z]+)+):\s*"
)

# What may stand before a colon without being speech: a label in capitals, a section name, or a person's
# name. "Here is the truth: …" is speech, and stays.
_LABEL_PREFIX_RE = re.compile(
    rf"^(?:(?:{_CAPS}|(?i:{_NAMED})|[A-Z][a-z]+(?: [A-Z][a-z]+)+):\s+)+"
)


def calc_duration(text: str) -> float:
    words = len(text.split())
    # Add 1s buffer for natural pauses; clamp to MIN/MAX
    return round(max(MIN_BEAT_S, min(MAX_BEAT_S, words / WORDS_PER_SEC + 1.0)), 1)


def _clean_vo(text: str) -> str:
    """Strip leading player-name or section-label prefixes from spoken text."""
    return _LABEL_PREFIX_RE.sub("", text.strip()).strip()


def _take_notes(text: str) -> tuple[str, str]:
    """(the text without its notes in square brackets, the first thing to show or "")."""
    shown = [m.group(2).strip() for m in _NOTE_RE.finditer(text) if m.group(1).lower() in _VISUAL_NOTES]
    spoken = re.sub(r"[ \t]+\n|\n{2,}", "\n", _NOTE_RE.sub("", text)).strip()
    return spoken, next((s for s in shown if s), "")


_MAX_LINE_CHARS = 28  # ~fontsize-60 safe width at 1080px

def derive_on_screen(vo: str, max_items: int = 3) -> list[str]:
    """Derive on_screen_text segments from the vo_script — one per sentence, up to max_items."""
    vo = _clean_vo(vo)
    sentences = [s.strip() for s in re.split(r"[.!?—]+", vo) if s.strip()]
    result: list[str] = []
    for sent in sentences:
        words = sent.split()
        if not words:
            continue
        # Build line word-by-word until it would exceed the character limit
        line_words: list[str] = []
        for w in words:
            candidate = " ".join(line_words + [w])
            if len(candidate) > _MAX_LINE_CHARS:
                break
            line_words.append(w)
        result.append(" ".join(line_words) if line_words else words[0][:_MAX_LINE_CHARS])
        if len(result) >= max_items:
            break
    if not result:
        words = vo.split()
        line_words = []
        for w in words:
            if len(" ".join(line_words + [w])) > _MAX_LINE_CHARS:
                break
            line_words.append(w)
        result = [" ".join(line_words) if line_words else vo[:_MAX_LINE_CHARS]]
    return result


def _split_by_player_entries(body: str) -> list[tuple[str, str]]:
    """
    Split a body string on 'PlayerName: ...' patterns wherever they appear.
    Returns [(player_name, text), ...].
    Empty player_name means general commentary.

    Example input:
      "Cristian Romero: Romero defends like every duel is personal.
       Lisandro Martinez: Lisandro is proof... This isn't glamorous."

    Output:
      [("Cristian Romero", "Romero defends like every duel is personal."),
       ("Lisandro Martinez", "Lisandro is proof..."),
       ("", "This isn't glamorous.")]
    """
    entries: list[tuple[str, str]] = []
    pos = 0
    prev_player = ""

    for m in _PLAYER_COLON_RE.finditer(body):
        # Text before this match belongs to the previous player (or is intro)
        chunk = body[pos:m.start()].strip()
        if chunk:
            entries.append((prev_player, chunk))
        prev_player = m.group(1)
        pos = m.end()

    # Remaining text
    remaining = body[pos:].strip()
    if remaining:
        # Check if remaining contains a clear "general commentary" portion
        # (sentences that don't start with a name) — split off from player text
        sentences = re.split(r"(?<=[.!?])\s+", remaining)
        player_lines = []
        general_lines = []
        for sent in sentences:
            # If sentence starts with a previously-seen player name or looks generic, it's general
            if _PLAYER_COLON_RE.match(sent):
                player_lines.append(sent)
            else:
                general_lines.append(sent)

        if player_lines:
            # These are sub-entries within the last player block
            for sub in player_lines:
                m2 = _PLAYER_COLON_RE.match(sub)
                if m2:
                    entries.append((prev_player, ""))
                    prev_player = m2.group(1)
                    entries.append((prev_player, sub[m2.end():].strip()))
                    prev_player = ""
                else:
                    general_lines.insert(0, sub)

        player_text = " ".join(player_lines).strip() if player_lines else remaining if not general_lines else ""
        general_text = " ".join(general_lines).strip()

        if not player_lines and remaining:
            entries.append((prev_player, remaining))
        else:
            if player_text:
                entries.append((prev_player, player_text))
            if general_text:
                entries.append(("", general_text))

    # Remove empty text entries
    return [(p, t) for p, t in entries if t.strip()]


def _split_sections(context: str) -> list[tuple[str, str]]:
    """
    Return [(label, body_text), ...] including a synthetic '' label for any
    intro text that appears before the first section header.
    """
    parts: list[tuple[str, str]] = []
    current_label = ""
    waiting = ""   # the label before current_label, if nothing stood under it
    current_lines: list[str] = []

    for line in context.splitlines():
        m = _SECTION_RE.match(line.strip())
        inline = None if m and ":" not in m.group(0).rstrip(":*_ ") else _INLINE_SECTION_RE.match(line.strip())
        if inline and m and not re.search(r"\d", inline.group(1)):
            m = None   # "CTA: BUY NOW": the words after the name are speech; in "STEP 1: SAVE" they are a title
        elif inline and m:
            inline = None
        m = m or inline
        if m:
            body = "\n".join(current_lines).strip()
            if not body and waiting and not _NAMED_RE.match(current_label):
                # A label, then a second line in capitals, then the next label: "HOOK / MONEY IS A HABIT".
                # The second line is what is said, not one more label.
                body = current_label
                parts.append((waiting, body))
            else:
                if body:
                    parts.append((current_label, body))
                waiting = "" if body else current_label
            current_label = m.group(1).strip()
            current_lines = [inline.group(2)] if inline else []
        else:
            current_lines.append(line)

    body = "\n".join(current_lines).strip()
    if not body and waiting and not _NAMED_RE.match(current_label):
        body, current_label = current_label, waiting
    if body:
        parts.append((current_label, body))

    return parts


@dataclass
class BeatStub:
    index: int
    beat_type: str           # hook / body / cta
    section: str
    player: str              # primary player name, empty if none
    vo_script: str
    duration_s: float
    on_screen_text: list[str] = field(default_factory=list)
    visual: str = ""         # what the script itself says to show


def _section_to_beats(label: str, body: str, start_index: int) -> list[BeatStub]:
    """Parse one section body into BeatStubs — one per player + one for general lines."""
    beats: list[BeatStub] = []
    idx = start_index

    entries = _split_by_player_entries(body)
    if not entries:
        # Whole body is one general beat
        return beats

    for player, text in entries:
        spoken, visual = _take_notes(text)
        vo = _clean_vo(spoken)
        if not vo:
            if beats and visual and not beats[-1].visual:
                beats[-1].visual = visual
            continue
        beats.append(BeatStub(
            index=idx, beat_type="body", section=label, player=player,
            vo_script=vo, duration_s=calc_duration(vo),
            on_screen_text=derive_on_screen(vo), visual=visual,
        ))
        idx += 1

    return beats


def is_structured(context: str) -> bool:
    """True when context has ≥3 labelled sections — the same test parse() applies.

    Single source of truth: callers that only need the yes/no answer (the
    enrichment guard) must use this rather than their own header regex, or the
    two can disagree about the same input.
    """
    return len([s for s in _split_sections(context) if s[0]]) >= 3


def _without_headers(context: str) -> list[tuple[str, str]]:
    """A script without three labels, in parts: its paragraphs, or else its sentences in groups."""
    text = "\n\n".join(body for _label, body in _split_sections(context))
    parts = [p.strip() for p in re.split(r"\n\s*\n", text) if _take_notes(p)[0]]
    if len(parts) < 3:
        parts, words = [], 0
        for sentence in re.split(r"(?<=[.!?।])\s+|\n+", text):
            if not sentence.strip():
                continue
            # the first sentence is the hook; after it, a new part about every 25 words
            if not parts or len(parts) == 1 or words >= 25:
                parts.append(sentence.strip())
                words = 0
            else:
                parts[-1] += "\n" + sentence.strip()
            words += len(sentence.split())
        if len(parts) == 2:   # a short script: the last sentence is the closing line
            head, _, last = parts[1].rpartition("\n")
            parts = [parts[0], head, last] if head else parts
    return [("", p) for p in parts]


def parse(context: str, own_script: bool = False) -> list[BeatStub] | None:
    """
    Return a list of BeatStubs if context is a structured labelled script,
    otherwise return None.

    Requires at least 3 distinct section headers to be treated as structured. With `own_script` (the
    person said "I wrote a script") a text without them is split by its paragraphs or sentences, so that
    their words are used; None then means that it is too short for a reel.
    """
    if is_structured(context):
        sections = _split_sections(context)
    elif own_script:
        sections = _without_headers(context)
    else:
        return None

    beats: list[BeatStub] = []

    for s_idx, (label, body) in enumerate(sections):
        section_beats = _section_to_beats(label, body, len(beats))
        if not section_beats:
            continue
        # First beat of the first section (or intro block) → hook
        if not beats and section_beats:
            section_beats[0].beat_type = "hook"
        beats.extend(section_beats)

    if not beats or (own_script and len(beats) < 3):
        return None

    # Last beat → cta
    beats[-1].beat_type = "cta"

    # Re-number sequentially
    for i, b in enumerate(beats):
        b.index = i

    return beats
