"""Hindi in reels: what counts as Hindi, and what the AI models are told about it.

Two questions, on purpose. has_hindi(): is there any Hindi letter? Then the voice and the letters on
screen must be able to do Hindi, because an English voice skips such a word without a sound and the
usual font draws an empty box. is_hindi(): is the text as a whole in Hindi? Then the script is written
in Hindi too; one Hindi word in an English text does not do that.

Hindi written with English letters ("paise bachao") counts as English here: nothing tells it apart.
"""
import re

_LETTER = re.compile("[\u0900-\u0963\u0970-\u097f]")   # without the danda, which other scripts use too
_LATIN = re.compile("[A-Za-z]")
_NOTE = re.compile(r"\[[^\[\]]*\]")   # "[Visual: an empty wallet]" in a script in Hindi is usually in English

# Hindi as people write it is full of English words: "SIP और mutual fund में invest करना best है".
_SHARE = 0.25

WRITE_IN_HINDI = (
    "LANGUAGE: the topic is in Hindi, so everything the viewer hears or reads must be in natural, everyday "
    "Hindi in Devanagari letters. English words that people use in Hindi may stay in English letters. "
    "Any instruction about English phrases means their Hindi equivalent."
)
# Pexels is searched in English, and a person's photo is found by the English form of the name.
PICTURES_IN_ENGLISH = (
    "Write every visual_direction in ENGLISH, with names of people in English letters, "
    "also when the voiceover is in Hindi: the footage search understands only English."
)


def has_hindi(text: str | None) -> bool:
    return bool(_LETTER.search(text or ""))


def is_hindi(text: str | None) -> bool:
    words = _NOTE.sub(" ", text or "").split()
    hindi = sum(1 for w in words if _LETTER.search(w))
    other = sum(1 for w in words if _LATIN.search(w) and not _LETTER.search(w))
    return hindi > 0 and hindi >= _SHARE * (hindi + other)


def guide_is_hindi(guide) -> bool:
    """Whether what a guide (or one platform's part of it) says and shows is in Hindi."""
    cuts = getattr(guide, "cuts", None) or [guide]
    return is_hindi(" ".join(part for cut in cuts for b in cut.beats for part in (b.vo_script or "", *(b.on_screen_text or []))))
