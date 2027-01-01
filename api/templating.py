"""The one Jinja environment for the operator UI, and the filters every page needs.

Each router used to build its own `Jinja2Templates`, so a filter registered in one was invisible to
the others — which is why `safe_text` only ever worked on the insights page. One object here, imported
everywhere, means a filter is registered once — by whoever owns the data it formats, which is not
always this module: `api/routers/learning.py` registers `short_code` on this environment at import
time, because a learning function has no business being imported here (the operator UI must not
learn about lessons — `tests/test_product_boundary.py` lists this file as reel-side).
"""
from fastapi.templating import Jinja2Templates

from api.display import safe_text
from engine.generation.llm import missing_models

# Database enum values are identifiers, not language: `in_review`, `guide_ready`, `music_only`. They
# were the operator's main status signal on every page. The keys cover ReelStatus, CutStatus and
# JobStatus — the three enums share several names (`draft`/`pending`, `failed`) and never disagree
# about what the word should say.
STATUS_LABELS = {
    "draft": "Not started",
    "pending": "Queued",
    "running": "Working",
    "enriching": "Preparing context",
    "generating": "Writing script",
    "guide_ready": "Script ready",
    "rendering": "Rendering",
    "in_review": "Needs review",
    "approved": "Ready to publish",
    "scheduled": "Scheduled",
    "publishing": "Publishing",
    "published": "Published",
    "done": "Done",
    "failed": "Failed",
}

PLATFORM_LABELS = {
    "youtube_shorts": "YouTube Shorts",
    "instagram_reels": "Instagram Reels",
    "tiktok": "TikTok",
}

BEAT_TYPE_LABELS = {"hook": "Hook", "body": "Body", "cta": "Call to action"}

VOICEOVER_LABELS = {"voiceover": "Voiceover", "music_only": "Music only", "silent": "Silent"}


def _label(table: dict[str, str]):
    """Unknown values pass through with their underscores softened, so a new enum member shows up as
    readable text rather than raising on a page the operator needs in order to debug it."""
    return lambda value: table.get(value, str(value).replace("_", " ").capitalize())


templates = Jinja2Templates(directory="ui/templates")
templates.env.globals["missing_models"] = missing_models   # fragments/nav.html
templates.env.filters["safe_text"] = safe_text   # free text read from the DB (niche, hooks, notes)
templates.env.filters["status_label"] = _label(STATUS_LABELS)
templates.env.filters["platform_label"] = _label(PLATFORM_LABELS)
templates.env.filters["beat_type_label"] = _label(BEAT_TYPE_LABELS)
templates.env.filters["voiceover_label"] = _label(VOICEOVER_LABELS)
