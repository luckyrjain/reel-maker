"""Niche helpers shared by scoring (evaluator.py), enrichment (beat_enrichment.py) and the
structured-script path's fallbacks, so they cannot disagree about what counts as football."""

import re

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


# Words that only football uses. "World Cup" and "striker" are missing on purpose: cricket has both.
_FOOTBALL_TEXT = re.compile(
    r"\b(football(?:er|ers|ing)?|soccer|futbol|goalkeepers?|midfield(?:er|ers)?|full[- ]?backs?|cent(?:re|er)[- ]?backs?|"
    r"penalty shoot-?outs?|premier league|champions league|la liga|serie a|bundesliga|copa am[eé]rica|fifa|uefa)\b",
    re.IGNORECASE,
)


def niche_for(given: str | None, text: str) -> str:
    """The niche every step of making a script works with: the one the person typed, else "football" for a
    text that says so at least twice, else "general". Never one that a model wrote: it may rename the
    topic between two steps, copy the example's, or talk to the judge."""
    if clean_niche(given):
        return given
    return "football" if len(_FOOTBALL_TEXT.findall(text)) >= 2 else "general"
