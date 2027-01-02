"""Beat-level insight enrichment and conflict-beat synthesis.

Pure content generation — no db, no Job, no Celery task (it only re-raises Celery's
SoftTimeLimitExceeded). Both prompts carry an
explicit topic fence ("Do not introduce matches, tournaments, scorelines, or
players not mentioned...") to stop the LLM drifting into unrelated events.
"""
import json
import re as _re

from celery.exceptions import SoftTimeLimitExceeded

from engine.generation.evaluator import _INSIGHT_TACTICAL_UNIVERSAL
from engine.generation.llm import unwrap_json_list
from engine.generation.niche import about_niche, clean_niche, is_football_niche
from engine.generation.script_parser import BeatStub, calc_duration, derive_on_screen
from engine.hindi import is_hindi


_TACTICAL_MARKERS = _re.compile(
    r"\b(allows?|enables?|because|which means|forces?|creates?|"
    r"press(?:ing)?|transition|high line|formation|shape|space|channel|"
    r"recover|position|structure|movement|role|system)\b",
    _re.IGNORECASE,
)


def _is_shallow_beat(stub: BeatStub, niche: str | None) -> bool:
    """niche selects the tactical-marker vocabulary — football gets the football-specific
    regex above, every other niche gets evaluator.py's own universal vocabulary (the same
    niche-branching evaluator.py already does for its Insight Density axis, reused here
    rather than re-invented — see docs/specs/2026-09-beat-enrichment-niche-branching-
    module-design.md)."""
    tactical_re = _TACTICAL_MARKERS if is_football_niche(niche) else _INSIGHT_TACTICAL_UNIVERSAL
    return (
        stub.beat_type == "body"
        and bool(stub.player)
        and (
            len(stub.vo_script.split()) < 25
            or not tactical_re.search(stub.vo_script)
        )
    )


_ENRICH_BATCH = 3


def _enrich_batch(batch: list[BeatStub], context: str, llm, niche: str | None) -> dict[int, str]:
    beat_lines = "\n".join(
        f'  {{"index": {s.index}, "player": "{s.player}", "vo": "{s.vo_script[:100]}"}}'
        for s in batch
    )
    is_football = is_football_niche(niche)
    niche_label = clean_niche(niche) or "general"
    system_content = (
        "You are a football tactical analyst. "
        "Return ONLY valid JSON — a list, one object per beat, "
        "each with 'index' (int) and 'tactical_sentence' (string)."
    ) if is_football else (
        f"You are a content analyst for a {niche_label} video. "
        "Return ONLY valid JSON — a list, one object per beat, "
        "each with 'index' (int) and 'tactical_sentence' (string)."
    )
    example = (
        "BAD: 'Romero defends with passion.'\n"
        "GOOD: 'Romero's line-stepping lets Argentina defend 15 yards higher, "
        "creating turnovers in dangerous zones.'"
    ) if is_football else (
        "BAD: 'Buffett invests with wisdom.'\n"
        "GOOD: 'Buffett's long-term-holding discipline lets him avoid panic-selling "
        "during downturns, compounding returns others give up early.'"
    )
    fence = (
        "IMPORTANT: Only reference players, events, and facts already present in "
        "each beat. Do not introduce matches, tournaments, scorelines, or players "
        "not mentioned in the beat text.\n\n"
    ) if is_football else (
        "IMPORTANT: Only reference people, events, and facts already present in "
        "each beat. Do not introduce events, numbers, or people "
        "not mentioned in the beat text.\n\n"
    )
    messages = [
        {"role": "system", "content": system_content},
        {"role": "user", "content": (
            f"CONTEXT:\n{context[:800]}\n\n"
            "For each beat write ONE sentence: what this person's expertise or action "
            "ENABLES, not how they feel. Use specific mechanisms.\n\n"
            f"{example}\n\n"
            f"{fence}"
            f"Beats:\n[\n{beat_lines}\n]\n\n"
            'Return: [{"index": 0, "tactical_sentence": "..."}, ...]'
        )},
    ]
    try:
        items = unwrap_json_list(llm.complete(messages, json_mode=True), lone_object_as_item=True)
        return {item["index"]: item.get("tactical_sentence", "").strip() for item in items
                if isinstance(item, dict)}
    except SoftTimeLimitExceeded:
        # Celery's soft time limit is an Exception subclass: the broad except below would report a
        # runtime-limit breach as "no result" and let the task run on past its limit.
        raise
    except Exception:
        return {}


def _enrich_with_insight(stubs: list[BeatStub], context: str, llm, niche: str | None) -> None:
    if is_hindi(" ".join(s.vo_script for s in stubs)):
        return   # what "shallow" means is a list of English words: every Hindi beat would count as shallow
    shallow = [s for s in stubs if _is_shallow_beat(s, niche)]
    if not shallow:
        return
    stub_map = {s.index: s for s in shallow}
    for i in range(0, len(shallow), _ENRICH_BATCH):
        batch = shallow[i:i + _ENRICH_BATCH]
        sentences = _enrich_batch(batch, context, llm, niche)
        for idx, sentence in sentences.items():
            stub = stub_map.get(idx)
            if stub and sentence and len(sentence.split()) >= 5:
                stub.vo_script = stub.vo_script.rstrip(" .") + ". " + sentence
                words = len(stub.vo_script.split())
                stub.duration_s = round(max(3.0, min(20.0, words / 2.3 + 1.0)), 1)


_CONFLICT_RE = _re.compile(
    r"\b(but|however|weakness|problem|concern|risk|challenge|"
    r"fragile|exposed|vulnerable|despite|worry|danger|question)\b",
    _re.IGNORECASE,
)


def _has_conflict_beat(stubs: list[BeatStub]) -> bool:
    return any(_CONFLICT_RE.search(s.vo_script) for s in stubs if s.beat_type == "body")


def _make_conflict_stub(context: str, llm, index: int, niche: str | None) -> tuple[BeatStub, str] | None:
    if is_football_niche(niche):
        video, subject, people, person = "a sports video", "for this squad", "players", "player"
        others = "matches, tournaments, scorelines, or players"
    else:
        video, subject, people, person = f"a video{about_niche(niche)}", "in this topic", "people", "person"
        others = "events, numbers, or people"
    messages = [
        {"role": "system", "content":
            f"You are writing voiceover for {video}. "
            "Return ONLY valid JSON with keys 'vo_script' and 'visual_direction'."},
        {"role": "user", "content": (
            f"CONTEXT:\n{context[:1200]}\n\n"
            "Write 2-3 sentences of voiceover identifying ONE genuine weakness, risk, or "
            f"challenge {subject}. Be specific and factual. Conversational, not academic.\n\n"
            f"IMPORTANT: Only reference {people}, events, and challenges present in the CONTEXT "
            f"above. Do not introduce {others} not mentioned "
            "in the context.\n\n"
            "Also write a visual_direction (max 12 words) that an editor can use to source footage. "
            f"Start with a {person}'s full name if one is relevant.\n\n"
            '{"vo_script": "...", "visual_direction": "..."}'
        )},
    ]
    try:
        raw = llm.complete(messages, json_mode=True)
        data = json.loads(raw)
        vo = data.get("vo_script", "").strip()
        visual = data.get("visual_direction", "").strip()
        if not vo:
            return None
        stub = BeatStub(
            index=index, beat_type="body", section="CONFLICT",
            player="", vo_script=vo, duration_s=calc_duration(vo),
            on_screen_text=derive_on_screen(vo),
        )
        return stub, visual
    except SoftTimeLimitExceeded:
        # Celery's soft time limit is an Exception subclass: the broad except below would report a
        # runtime-limit breach as "no result" and let the task run on past its limit.
        raise
    except Exception:
        return None
