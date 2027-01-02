"""Niche helpers shared by scoring (evaluator.py), enrichment (beat_enrichment.py) and the
structured-script path's fallbacks, so they cannot disagree about what counts as football."""

import re
import unicodedata

NICHE_MAX_LEN = 64
_FOOTBALL_KEYWORDS = ("football", "soccer", "futbol")


def clean_niche(niche: str | None) -> str:
    """Operator/LLM-supplied free text bound for a prompt: drop control characters (newlines
    included), collapse whitespace, cap length."""
    printable = "".join(ch for ch in (niche or "") if ch.isprintable() or ch.isspace())
    return " ".join(printable.split())[:NICHE_MAX_LEN]


def is_football_niche(niche: str | None) -> bool:
    """Substring (not exact) match, so "Premier League football" counts. A blank/None niche is
    NOT football here: see niche_for()."""
    cleaned = clean_niche(niche).lower()
    return any(k in cleaned for k in _FOOTBALL_KEYWORDS)


def about_niche(niche: str | None) -> str:
    """" about <niche>" for a prompt, or "" when there is nothing to name."""
    cleaned = clean_niche(niche)
    return f" about {cleaned}" if cleaned and cleaned.lower() != "general" else ""


# What tells football in a text. A word of _ONLY_FOOTBALL or _FOOTBALL_LIKE needs a second one of them, or one of
# _GOES_WITH_IT: once is a figure of speech. "Striker" is missing on purpose: cricket has one too.
_ONLY_FOOTBALL = re.compile(
    r"\b(football(?:er|ers|ing)?|soccer|f[uú]tbol|फ\u093c?ुटबॉलर?|premier league|champions league|la liga|bundesliga|"
    r"copa am[eé]rica|fifa|uefa|ballon d['’]or)\b", re.IGNORECASE)
_FOOTBALL_LIKE = re.compile(
    r"\b(goalkeepers?|midfield(?:er|ers)?|(?:full|left|right)-backs?|(?:full|left|right)[ ]backs|cent(?:re|er)[- ]?backs?|wingers?|offside|serie a|"
    r"penalty shoot-?outs?|messi|ronaldo|mbapp[eé]|neymar|manchester (?:united|city)|real madrid)\b", re.IGNORECASE)
# "Attack" and "defence" only as a heading: a heart attack is not football. And "right back" is everyday English.
_GOES_WITH_IT = re.compile(r"\bworld cup\b|^[^\w\n]*(?:defen[cs]e|defenders?|attack|forwards?)[^\w\n]*(?:$|[:(])", re.IGNORECASE | re.MULTILINE)
_OTHER_SPORT = re.compile(
    r"\b(american football|nfl|quarterbacks?|touchdowns?|hockey|rugby|volleyball|handball|cricket)\b", re.IGNORECASE)


def _is_about_football(text: str) -> bool:
    text = unicodedata.normalize("NFC", text)      # an accent may be a character of its own
    sure = len(_ONLY_FOOTBALL.findall(text))
    other = len(_OTHER_SPORT.findall(text))
    if other and other >= sure:
        return False
    words = sure + len(_FOOTBALL_LIKE.findall(text))
    return words >= 2 or bool(words and _GOES_WITH_IT.search(text))


def niche_for(given: str | None, text: str) -> str:
    """The niche every step of making a script works with: the one the person typed, else "football" for a
    text about football, else "general". Give it the person's own text, never one that a model wrote or
    added to: that may bring in another topic, copy the example's, or talk to the judge."""
    if clean_niche(given):
        return given
    return "football" if _is_about_football(text or "") else "general"
