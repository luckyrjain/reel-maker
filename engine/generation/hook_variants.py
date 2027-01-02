"""Alternate hook-line generation.

One cheap post-acceptance LLM call so the operator can swap the opening line
without paying for a full guide regeneration. Pure content generation — no
Celery task, no db, no Job (it imports Celery only to re-raise its soft time limit) — mirrors engine/generation/beat_enrichment.py's shape.
"""
import json

from celery.exceptions import SoftTimeLimitExceeded

from engine.generation.llm import unwrap_json_list
from engine.hindi import WRITE_IN_HINDI, has_hindi, is_hindi

N_VARIANTS = 3


def build_hook_variant_messages(hook_vo: str, context: str, niche: str) -> list[dict]:
    example = json.dumps([f"hook line {i + 1}" for i in range(N_VARIANTS)])
    return [
        {"role": "system", "content": (
            "Return ONLY valid JSON — a list of strings, no other keys, no markdown."
        )},
        {"role": "user", "content": (
            f"Niche: {niche or 'general'}\n"
            f"Context:\n{context[:800]}\n\n"
            f"Current hook line: \"{hook_vo}\"\n\n"
            f"Write {N_VARIANTS} alternate hook lines for the same short-form video — "
            "similar length and tone to the current one, different angle or phrasing. "
            "Do not introduce facts, names, or events not already present in the context.\n\n"
            f"{WRITE_IN_HINDI + chr(10) * 2 if is_hindi(hook_vo) or has_hindi(hook_vo) and is_hindi(context) else ''}"
            f"Return: {example}"
        )},
    ]


def generate_hook_variants(hook_vo: str, context: str, niche: str, llm) -> list[str]:
    """Best-effort — [] on any failure except Celery's SoftTimeLimitExceeded, which is re-raised (a
    runtime-limit breach must end the task). This is a quality add-on generated after the guide
    already cleared the quality gate, so no other failure may fail the generate job."""
    hook_vo = hook_vo.strip()
    if not hook_vo:
        return []
    messages = build_hook_variant_messages(hook_vo, context, niche)
    try:
        data = unwrap_json_list(llm.complete(messages, json_mode=True))
        variants = [str(v).strip() for v in data if isinstance(v, str) and str(v).strip()]
        return [v for v in variants if v != hook_vo][:N_VARIANTS]
    except SoftTimeLimitExceeded:
        # Celery's soft time limit is an Exception subclass: the broad except below would report a
        # runtime-limit breach as "no result" and let the task run on past its limit.
        raise
    except Exception:
        return []
