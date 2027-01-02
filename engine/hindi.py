"""Hindi in reels: what counts as Hindi, and what the AI models are told about it.

Two questions, on purpose. has_hindi(): is there any Hindi letter or sign? Then the voice and the letters on
screen must be able to do Hindi, because an English voice skips such a word without a sound and the
usual font draws an empty box. is_hindi(): is the text as a whole in Hindi? Then the script is written
in Hindi too; one Hindi word in an English text does not do that.

Hindi written with English letters ("paise bachao") counts as English here: nothing tells it apart.
"""
import re

from engine.generation.script_parser import without_notes

_SIGN = re.compile("[\u0900-\u097f]")      # letters, digits and the full stop "।": all missing in English fonts
_LETTER = re.compile("[\u0900-\u0963\u0970-\u097f]")   # without the full stop and the digits
_LATIN = re.compile("[A-Za-z]")
_WORD = re.compile("[\u0900-\u0963\u0970-\u097f]+")

# Hindi as people write it is full of English words: "SIP और mutual fund में invest करना best है".
_SHARE = 0.25
# The small words that hold a text together tell its language: "What does नमस्ते mean?" is English, "Top 5
# सरकारी योजनाएं" is not. Marathi and Nepali use the same letters as Hindi, but not the same small words.
_SMALL_WORDS = set("""है हैं हूँ हूं हो था थे थी में का की के को से ने पर तक और या लेकिन तो भी ही कि क्या कैसे कौन क्यों कब कहां कहाँ
    कितना कितने कितनी यह ये वह वो एक सबसे नहीं मत आप हम मैं अपना अपने अपनी वाला वाले वाली लिए साथ बिना कर करें करना करने
    रहा रहे रही""".split())
_NOT_HINDI = set("""आहे आहेत आणि नाही कसे कसा कशी काय साठी मध्ये पण तुम्ही आम्ही करणे
    छ छन् छैन र गर्नुहोस् गर्ने कसरी तपाईं लागि पनि भने""".split())

_ENGLISH_SMALL_WORDS = set("""the a an of and or to in on for with from is are was were be what why how when who which does do did mean
    means meaning explained word words learn say said you your my this that it its""".split())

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
    return bool(_SIGN.search(text or ""))


def _hindi_words(text: str) -> tuple[list[str], list[str]]:
    """(the words in Hindi letters, the English ones), or no words at all when those are few."""
    words = without_notes(text).split()   # the notes in a Hindi script are usually in English
    hindi = [w for w in words if _LETTER.search(w)]
    others = [w for w in words if _LATIN.search(w) and not _LETTER.search(w)]
    return (hindi if len(hindi) >= _SHARE * (len(hindi) + len(others)) else []), others


def is_hindi(text: str | None) -> bool:
    found, others = _hindi_words(text or "")
    words = _WORD.findall(" ".join(found))
    hindi, neighbour = (sum(w in some for w in words) for some in (_SMALL_WORDS, _NOT_HINDI))
    english = sum(w.lower().strip(".,:;!?\"'()") in _ENGLISH_SMALL_WORDS for w in others)
    # "छ: महीने" and "र. के. शर्मा" have a Nepali word in them, so one alone does not decide
    return bool(words) and hindi >= max(english, neighbour) and not (neighbour and not hindi)


def guide_is_hindi(guide) -> bool:
    """Whether a guide is in Hindi: what it says, or what it shows when nobody speaks. (The lines on
    screen are made from the speech anyway.) Going by the letters is enough here, and a few short lines
    may have none of the small words."""
    beats = [b for cut in guide.cuts for b in cut.beats]
    return bool(_hindi_words(" ".join(b.vo_script or "" for b in beats).strip()
                    or " ".join(line for b in beats for line in b.on_screen_text or []))[0])
