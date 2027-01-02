"""Hindi in reels: what counts as Hindi, and what the AI models are told about it.

Two questions, on purpose. has_hindi(): is there any Hindi letter? Then the voice and the letters on
screen must be able to do Hindi, because an English voice skips such a word without a sound and the
usual font draws an empty box. is_hindi(): is the text as a whole in Hindi? Then the script is written
in Hindi too; one Hindi word in an English text does not do that.

Hindi written with English letters ("paise bachao") counts as English here: nothing tells it apart.
"""
import re

from engine.generation.script_parser import without_notes

_LETTER = re.compile("[\u0900-\u0963\u0970-\u097f]")   # without the danda, which other scripts use too
_LATIN = re.compile("[A-Za-z]")
_WORD = re.compile("[\u0900-\u0963\u0970-\u097f]+")

# Hindi as people write it is full of English words: "SIP और mutual fund में invest करना best है".
_SHARE = 0.25
# No Hindi sentence gets far without one of these. Marathi, Nepali and Sanskrit, which use the same letters, do
# not have them, and neither does "5 Hindi words to learn: पानी, खाना".
_SMALL_WORDS = set("है हैं में और को के से नहीं क्या यह भी आप हम".split())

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


def _hindi_words(text: str) -> tuple[list[str], int]:
    """(the words in Hindi letters, how many others), or no words at all when those are few."""
    words = without_notes(text).split()   # the notes in a Hindi script are usually in English
    hindi = [w for w in words if _LETTER.search(w)]
    other = sum(1 for w in words if _LATIN.search(w) and not _LETTER.search(w))
    return (hindi if len(hindi) >= _SHARE * (len(hindi) + other) else []), other


def is_hindi(text: str | None) -> bool:
    hindi, other = _hindi_words(text or "")
    short = not other and 0 < len(hindi) <= 4     # "रुकिए मत!"
    return short or not _SMALL_WORDS.isdisjoint(_WORD.findall(" ".join(hindi)))


def guide_is_hindi(guide) -> bool:
    """Whether a guide is in Hindi: what it says, or what it shows when nobody speaks. (The lines on
    screen are made from the speech anyway.) Going by the letters is enough here, and a few short lines
    may have none of the small words."""
    beats = [b for cut in guide.cuts for b in cut.beats]
    return bool(_hindi_words(" ".join(b.vo_script or "" for b in beats).strip()
                    or " ".join(line for b in beats for line in b.on_screen_text or []))[0])
