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

# ── what is a label, a note or a name ─────────────────────────────────────────
# The rule for every doubt: what might be speech is spoken. A lost sentence is worse than a label read out.

_NUMBERED = r"(?:step|part|scene|section|beat|point) \d{1,2}"
_NAMED = rf"(?:hook|intro|introduction|body|main|main point|conflict|weakness|call to action|cta|ending|end|outro|conclusion|closing|{_NUMBERED})"
_SECONDS = r"\(?\d{1,3}(?: ?[-–] ?\d{1,3})? ?(?:s|secs?|seconds)\)?"
# "Hook", "HOOK:", "Hook (0-3s): Did you know …", "HOOK - 3 seconds"
_NAMED_LINE_RE = re.compile(rf"(?i)^({_NAMED})(?: \([^()]*\))?(?: ?[-–:]? ?{_SECONDS})? ?(?:: ?(.*))?$")
_CAPS_RE = re.compile(r"^[A-Z][A-Z0-9 /&'’\-]{2,}$")
_PLAIN_CAPS_RE = re.compile(r"^[A-Z][A-Z ]{2,}$")

# "[Visual: a red kite over a field]" says what to show. It is never spoken. Other notes in the same form
# ("[Music: calm]", "[SFX: whoosh]") are not spoken either. A note may run over lines and hold brackets.
_NOTE_RE = re.compile(
    r"\[ ?([A-Za-z][A-Za-z \-]{0,20}?) ?:((?:[^\[\]]|\[[^\[\]]{0,80}\]){0,500})\]"
    r"|\[ ?([A-Za-z][A-Za-z \-]{0,20}?) ?:([^\]\n]*)$"
    r"|\( ?((?i:visuals?|b-?roll|sfx)) ?:([^()\n]*)\)"
    r"|^(?: ?[-*•] )? ?((?i:visuals?|b-?roll|sfx)) ?:(.*)$", re.M)
_VISUAL_NOTES = {"visual", "visuals", "video", "footage", "shot", "scene", "b-roll", "broll", "image", "photo"}
_MARK_RE = re.compile("\ufdd0(\\d+)\ufdd1")   # stands for a note while the script is taken apart
_SPEAKER_RE = re.compile(r"(?im)^(?: ?[-*•] )? ?(?:vo|voice ?over|narrator) ?: ?")

_NAME = r"[A-Z][a-zà-ÿ]+(?:(?: (?:de|da|di|dos|del|van|der|den|von|el|al))* [A-Z][a-zà-ÿ]+)+"
# "PlayerName: rest of text", at the start of a line or of a sentence only: in "My advice for New York:
# do not rent" the words before the colon are speech.
_PLAYER_COLON_RE = re.compile(rf"(?m)(?:(?<=[.!?] )|^ ?)({_NAME}): ?")
# What may stand before a colon without being speech, outside a script that is used word for word: a label
# in capitals, a section name or part of a team, or a person's name. "Here is the truth: …" is speech.
_POSITIONS = r"(?:goalkeepers?|defen[cs]e|defenders?|midfield|midfielders?|attack|attackers?|forwards?|strikers?|bench)"
_LABEL_PREFIX_RE = re.compile(rf"^(?:(?:[A-Z][A-Z0-9 /&'’\-]{{2,40}}|(?i:{_NAMED}|{_POSITIONS})|{_NAME}): )+")


def calc_duration(text: str) -> float:
    words = len(text.split())
    # Add 1s buffer for natural pauses; clamp to MIN/MAX
    return round(max(MIN_BEAT_S, min(MAX_BEAT_S, words / WORDS_PER_SEC + 1.0)), 1)


def _clean_vo(text: str) -> str:
    """Strip leading player-name or section-label prefixes from spoken text."""
    return _LABEL_PREFIX_RE.sub("", text.strip()).strip()


_MAX_LINE_CHARS = 28  # ~fontsize-60 safe width at 1080px

def derive_on_screen(vo: str, max_items: int = 3) -> list[str]:
    """Derive on_screen_text segments from the vo_script — one per sentence, up to max_items."""
    vo = _clean_vo(vo)
    sentences = [s.strip() for s in re.split(r"[.!?।॥—]+", vo) if s.strip()]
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


def _split_by_player_entries(body: str, own_script: bool = False) -> list[tuple[str, str]]:
    """
    Split a body on 'PlayerName: ...' at the start of a line or a sentence: [(player_name, text), ...],
    in the order of the script. An empty player_name means general commentary. In a script that is used
    word for word the name stays in the text, because it may be speech ("Mutual Funds: risky").
    """
    entries: list[tuple[str, str]] = []
    pos, player = 0, ""
    for m in _PLAYER_COLON_RE.finditer(body):
        entries.append((player, body[pos:m.start()]))
        player, pos = m.group(1), m.start() if own_script else m.end()
    entries.append((player, body[pos:]))
    return [(p, t.strip()) for p, t in entries if t.strip()]


@dataclass
class _Section:
    label: str
    lines: list[str]
    kind: str = ""        # "named", "caps", or "" for text before the first label
    title: str = ""       # "STEP 1: SAVE FIRST"
    inline: bool = False  # its words began on the line of the label

    def spoken(self) -> str:
        return _MARK_RE.sub("", "\n".join(self.lines)).strip()


def _label(line: str, after_blank: bool) -> tuple[str, str, str | None] | None:
    """(kind, label, words on the same line) if this line is a label."""
    marked = line.startswith("#") or re.fullmatch(r"\*\*.+\*\*:?", line) is not None
    text = line.lstrip("#").replace("**", "").replace("__", "").strip(" *_")
    if text.startswith("[") and text.endswith("]"):
        marked, text = True, text[1:-1].strip()
    m = _NAMED_LINE_RE.match(re.sub(r"^\d{1,2}[.)] ?", "", text))
    if m:
        return "named", m.group(1), (m.group(2) or "").strip() or None
    core = re.sub(r" ?\([^()]*\)$", "", text.rstrip(": ")).strip()
    if not _CAPS_RE.match(core) or len(re.findall("[A-Z]", core)) < 2:
        return None
    # "DON'T PANIC" and "SAVE 500 A MONTH" are speech; "CONFLICT / WEAKNESS" is not.
    sure = marked or core != text or (not re.search(r"\d", core) and ("/" in core or (" & " in core and after_blank)))
    return ("caps", core, None) if sure or _PLAIN_CAPS_RE.match(core) else None


def _split_sections(text: str, own_script: bool = False, only_named: bool = False) -> list[_Section]:
    """The parts of a prepared script (see _prepare). With `only_named`, a line in capitals is speech."""
    sections = [_Section("", [])]
    after_blank = True
    for line in text.split("\n"):
        line = line.strip()
        here = sections[-1]
        marks, bare = "".join(m.group(0) for m in _MARK_RE.finditer(line)), _MARK_RE.sub("", line).strip()
        found = _label(bare, after_blank) if bare else None
        if found and found[0] == "caps":
            # Right under "HOOK" comes what is said, not one more label.
            under = here.kind == "named" and not here.title and not here.spoken() and not after_blank
            if only_named or under:
                found = None
        after_blank = not line
        if not found:
            here.lines.append(line.replace("**", "").replace("__", ""))
            continue
        kind, name, words = found
        new = _Section(name, [], kind)
        numbered = re.fullmatch(rf"(?i){_NUMBERED}", name)
        if marks and not words:   # "HOOK [Visual: a wallet]"
            new.lines = [marks]
        if words and numbered and _CAPS_RE.match(words):
            new.title = words
        elif words:
            new.inline = True
            new.lines = [(f"{name}: {words}" if numbered and own_script else words) + marks]
        sections.append(new)
    for some in sections:
        if not some.spoken():
            # a title or a line in capitals with nothing under it is what is said
            # (outside a script used word for word, "ARGENTINA SQUAD REVIEW" over the first label is a heading)
            alone = some.title or (some.label if some.kind == "caps" and own_script else "")
            some.lines = [alone, *some.lines] if alone else some.lines
            some.inline = True
    return [x for x in sections if x.spoken() or _MARK_RE.search("\n".join(x.lines))]


def _prepare(context: str) -> tuple[str, list[str]]:
    """The script with even spacing and a mark in place of each note, and what each note says to show."""
    # "**HOOK**" keeps its marks, because they show that it is a label; "**Visual:** a jar" does not.
    context = re.sub(r"\*\*([A-Za-z][A-Za-z \-]{0,20})(?::\*\*|\*\* ?:)", r"\1:", context)
    text = re.sub(r"[ \t\u00a0]+", " ", re.sub(r"\r\n?", "\n", context).replace("\ufdd0", "").replace("\ufdd1", ""))
    notes: list[str] = []

    def take(m: re.Match) -> str:
        name = next(g for g in m.group(1, 3, 5, 7) if g).strip().lower()
        said = next((g for g in m.group(2, 4, 6, 8) if g), "")
        notes.append(" ".join(said.split()) if name in _VISUAL_NOTES else "")
        return f"\ufdd0{len(notes) - 1}\ufdd1"
    return _SPEAKER_RE.sub("", _NOTE_RE.sub(take, text)), notes


def without_notes(text: str) -> str:
    """The text without its notes ("[Visual: …]", "(SFX: …)", "Visual: …"), in every form parse() knows."""
    return _MARK_RE.sub(" ", _prepare(text)[0])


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


def _labelled(sections: list[_Section]) -> bool:
    return sum(1 for x in sections if x.kind and not x.inline) >= 3


def is_structured(context: str) -> bool:
    """True when context has ≥3 labelled sections — the same test parse() applies.

    A label counts only when it has a line of its own and words under it: notes like "Intro: explain
    what this is" are a topic for the AI, not a script.

    Single source of truth: callers that only need the yes/no answer (the
    enrichment guard) must use this rather than their own header regex, or the
    two can disagree about the same input.
    """
    return _labelled(_split_sections(_prepare(context)[0]))


def _sentences(text: str) -> list[str]:
    found: list[str] = []
    for part in re.split(r"(?<=[.!?।॥]) |(?<=[।॥])(?=\w)|\n+", text):
        said, before = _MARK_RE.sub("", part).strip(), _MARK_RE.sub("", found[-1]).strip() if found else ""
        if not part.strip():
            continue
        # A note is no sentence, and neither is "Dr." or the "1." of a list.
        if found and (not said or not before or re.search(r"(?:^|\W)(?:Dr|Mr|Mrs|Ms|Rs|St|vs|रु|डॉ)\.$|^\d{1,2}\.$", before)):
            found[-1] += (" " if said and before else "") + part.strip()
        else:
            found.append(part.strip())
    return found


def _by_paragraph(sections: list[_Section]) -> list[tuple[str, str]]:
    """A script without three labels, in parts: its paragraphs, or else its sentences in groups."""
    parts: list[tuple[str, str]] = []
    for section in sections:
        for paragraph in re.split(r"\n\n+", "\n".join(section.lines)):
            if _MARK_RE.sub("", paragraph).strip():
                parts.append((section.label, paragraph.strip()))
            elif paragraph.strip():   # only a note: it belongs to the words before it, or else after it
                if parts:
                    parts[-1] = (parts[-1][0], parts[-1][1] + "\n" + paragraph.strip())
                else:
                    parts.append(("", paragraph.strip()))
    if sum(1 for _l, p in parts if _MARK_RE.sub("", p).strip()) >= 3:
        return parts
    groups, words = [], 0
    for sentence in _sentences("\n".join(p for _l, p in parts)):
        # the first sentence is the hook; after it, a new part about every 25 words
        if len(groups) < 2 or words >= 25:
            groups.append(sentence)
            words = 0
        else:
            groups[-1] += "\n" + sentence
        words += len(sentence.split())
    if len(groups) == 2 and "\n" in groups[1]:   # a short script: the last sentence is the closing line
        groups[1:] = groups[1].rsplit("\n", 1)
    return [("", g) for g in groups]


def parse(context: str, own_script: bool = False) -> list[BeatStub] | None:
    """
    Return a list of BeatStubs if context is a structured labelled script,
    otherwise return None.

    Requires at least 3 distinct section headers to be treated as structured. With `own_script` (the
    person said "I wrote a script") every word is kept, and a text without three labels is split by its
    paragraphs or sentences; None then means that it is too short for a reel.
    """
    text, notes = _prepare(context)
    sections = _split_sections(text, own_script)
    if _labelled(sections):
        parts = [(x.label, "\n".join(x.lines)) for x in sections]
    elif own_script:
        parts = _by_paragraph(_split_sections(text, own_script, only_named=True))
    else:
        return None

    beats: list[BeatStub] = []
    waiting = ""   # something to show that came before any words
    for label, body in parts:
        for player, entry in _split_by_player_entries(body, own_script):
            shown = [notes[int(n)] for n in _MARK_RE.findall(entry) if int(n) < len(notes)]
            visual = next((x for x in shown if x), "")
            vo = re.sub(r" *\n[ \n]*", "\n", re.sub(" {2,}", " ", _MARK_RE.sub("", entry))).strip()
            vo = vo if own_script else _clean_vo(vo)
            if not vo:
                if beats and not beats[-1].visual:
                    beats[-1].visual = visual
                elif not beats:
                    waiting = waiting or visual
                continue
            beats.append(BeatStub(
                index=len(beats), beat_type="body" if beats else "hook", section=label, player=player,
                vo_script=vo, duration_s=calc_duration(vo),
                on_screen_text=derive_on_screen(vo), visual=visual or waiting,
            ))
            waiting = ""

    if not beats or (own_script and len(beats) < 3):
        return None

    # Last beat → cta
    beats[-1].beat_type = "cta"

    return beats
