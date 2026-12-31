"""
Post-processing applied to every generated MasterGuide before it is saved.

Fixes two recurring LLM mistakes that cannot be caught by Pydantic validation:
  1. Section-header prefixes leaked into vo_script  ("MIDFIELD: The engine.")
  2. on_screen_text filled with section labels      (["MIDFIELD"]) instead of
     punchy words from the actual spoken line.
"""
import re

from engine.generation.guide_schema import MasterGuide
from engine.generation.script_parser import _clean_vo, derive_on_screen

# A line that is ONLY an all-caps section label, e.g. "DEFENSE", "ENDING"
_SECTION_LABEL_ONLY = re.compile(r"^[A-Z][A-Z\s]{2,}$")


def _strip_label_prefix(text: str) -> str:
    """Remove leading structural labels from a vo_script string."""
    return _clean_vo(text)


def clean_guide(guide: MasterGuide, voiceover_mode: str, own_script: bool = False) -> MasterGuide:
    """
    Mutate guide in-place to fix label leakage and on_screen_text mismatches.
    Returns the same object for chaining. The words of an `own_script` are not touched.
    """
    is_vo = voiceover_mode not in ("music_only", "silent")

    for cut in guide.cuts:
        for beat in cut.beats:
            if is_vo and beat.vo_script:
                # Strip structural label prefixes, then always re-derive
                # on_screen_text from the cleaned VO so the compositor's
                # proportional timing matches the spoken sentences exactly.
                if not own_script:
                    beat.vo_script = _strip_label_prefix(beat.vo_script)
                beat.on_screen_text = derive_on_screen(beat.vo_script, max_items=5)
            elif beat.on_screen_text:
                # Non-VO mode: fix section-label-only lines in place.
                fixed = []
                for line in beat.on_screen_text:
                    if _SECTION_LABEL_ONLY.match(line.strip()):
                        fixed.extend(derive_on_screen(beat.vo_script))
                    else:
                        fixed.append(line)
                seen: set[str] = set()
                deduped = []
                for line in fixed:
                    if line not in seen:
                        seen.add(line)
                        deduped.append(line)
                beat.on_screen_text = deduped[:5]

    return guide
