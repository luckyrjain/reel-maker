"""Niche helpers shared by scoring (evaluator.py), enrichment (beat_enrichment.py) and the
structured-script path's fallbacks, so they cannot disagree about what counts as football."""

NICHE_MAX_LEN = 64
_FOOTBALL_KEYWORDS = ("football", "soccer", "futbol")


def clean_niche(niche: str | None) -> str:
    """Operator/LLM-supplied free text bound for a prompt: drop control characters (newlines
    included), collapse whitespace, cap length."""
    printable = "".join(ch for ch in (niche or "") if ch.isprintable() or ch.isspace())
    return " ".join(printable.split())[:NICHE_MAX_LEN]


def structured_path_niche(niche: str | None) -> str:
    """The niche a structured-script reel is generated under. That path is football-shaped (its
    section headers and conflict beat), so a blank niche means football there and nowhere else.
    The steps inside _generate_from_structured_script() take the resolved value; only its title
    and fallback caption also need the raw niche."""
    return niche if clean_niche(niche) else "football"


def is_football_niche(niche: str | None) -> bool:
    """Substring (not exact) match, so "Premier League football" counts. A blank/None niche is
    NOT football here: see structured_path_niche()."""
    cleaned = clean_niche(niche).lower()
    return any(k in cleaned for k in _FOOTBALL_KEYWORDS)


def about_niche(niche: str | None) -> str:
    """" about <niche>" for a prompt, or "" when there is nothing to name."""
    cleaned = clean_niche(niche)
    return f" about {cleaned}" if cleaned and cleaned.lower() != "general" else ""


def standard_path_niche(given: str | None, written: str | None) -> str:
    """The niche every step after the script works with: the one the person typed. The model writes
    one too, but it may rename the topic between two steps, copy the example's, or talk to the judge,
    so without a typed one it only decides whether this is football."""
    if clean_niche(given):
        return given
    return "football" if is_football_niche(written) else "general"
