"""What each of the three "a JSON object wrapping a list" readers does with every reply shape.

Written first, against the three inline copies (visuals in generate._generate_from_structured_script,
hook_variants.generate_hook_variants, beat_enrichment._enrich_batch), as the characterization the
shared unwrap must keep (docs/specs/2026-12-metered-llm-design.md, commit 6). The odd rows (a JSON
string reply iterated character by character, a non-dict item) are current behaviour, pinned, not
endorsed.
"""
import json
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

import pytest

from engine.generation.beat_enrichment import _enrich_batch
from engine.generation.hook_variants import generate_hook_variants
from engine.generation.script_parser import BeatStub


class _Reply:
    def __init__(self, *raws):
        self.raws = list(raws)

    def complete(self, messages, json_mode=True):
        return self.raws.pop(0)


_SENTENCE = "His positioning lets the back line hold a much higher line"

# ── hook variants ─────────────────────────────────────────────────────────────────────────────

@pytest.mark.parametrize("raw,expected", [
    (json.dumps(["a", "b"]), ["a", "b"]),
    (json.dumps({"variants": ["a", "b"]}), ["a", "b"]),
    (json.dumps({"n": 1, "variants": ["a"], "more": ["z"]}), ["a"]),
    (json.dumps({"meta": {"k": "v"}, "variants": ["a"]}), ["a"]),   # an object value is not the list
    (json.dumps({"n": 1}), []),
    (json.dumps({"index": 0, "x": "y"}), []),
    (json.dumps({"index": 0, "variants": ["a"]}), ["a"]),   # a lone object is not an item here
    (json.dumps("ab"), ["a", "b"]),
    (json.dumps(["a", 3, "", " b "]), ["a", "b"]),
    (json.dumps(5), []),
    ("not json", []),
])
def test_hook_variants_reply_shapes(raw, expected):
    assert generate_hook_variants("Original hook?", "ctx", "football", _Reply(raw)) == expected


# ── enrichment batch ──────────────────────────────────────────────────────────────────────────

def _stub(i):
    return BeatStub(index=i, beat_type="body", section="", player="Lionel Messi",
                    vo_script="Messi drops deep", duration_s=4.0, on_screen_text=["x"])


@pytest.mark.parametrize("raw,expected", [
    (json.dumps([{"index": 0, "tactical_sentence": _SENTENCE}]), {0: _SENTENCE}),
    (json.dumps({"items": [{"index": 1, "tactical_sentence": " s "}]}), {1: "s"}),
    (json.dumps({"index": 2, "tactical_sentence": "lone"}), {2: "lone"}),
    (json.dumps({"n": 1}), {}),
    (json.dumps([{"index": 0}, 7, "x"]), {0: ""}),
    (json.dumps("abc"), {}),
    (json.dumps(5), {}),
    ("not json", {}),
])
def test_enrich_batch_reply_shapes(raw, expected):
    assert _enrich_batch([_stub(0)], "ctx", _Reply(raw), "football") == expected


# ── visuals (structured path) ────────────────────────────────────────────────────────────────

_VD = ["Lionel Messi through ball splitting defence", "Enzo Fernandez long pass switch play",
       "Cristian Romero sliding tackle last ditch"]


def _visuals(*raws):
    """Run the structured path's visuals stage on the given replies. Returns (number of calls the
    stage made, {beat index: visual direction} for the directions that came from the replies)."""
    from worker.tasks.generate import _generate_from_structured_script

    stubs = [BeatStub(index=i, beat_type=t, section="S", player="", vo_script=f"Line {i}.",
                      duration_s=4.0, on_screen_text=["x"]) for i, t in enumerate(("hook", "body", "cta"))]
    replies = list(raws)
    attempts = []

    def fake_metered(db, reel_id, stage, llm, call, **kwargs):
        if stage == "visuals":
            meter = SimpleNamespace(complete=lambda messages, json_mode=True: replies.pop(0), detail={})
            call(meter)
            attempts.append(meter.detail["attempts"])
            return None
        if stage == "caption_hashtags":
            return "A caption that is long enough here", [f"t{i}" for i in range(15)]
        return None

    cut = MagicMock()
    cut.platform.value, cut.target_length_s = "youtube_shorts", 30.0
    with (
        patch("worker.tasks.generate.metered_call", fake_metered),
        patch("worker.tasks.generate._has_conflict_beat", return_value=True),
        patch("worker.tasks.generate.get_enrichment_provider", return_value=MagicMock()),
    ):
        guide = _generate_from_structured_script(SimpleNamespace(id=1, context="", niche="football"), [cut], MagicMock(),
                                                 MagicMock(), {}, stubs, "ctx")
    from_model = {b.index: b.visual_direction for b in guide.cuts[0].beats if b.visual_direction in _VD}
    return attempts[0], from_model


def _items(*pairs):
    return [{"index": i, "visual_direction": _VD[i]} for i in pairs]


@pytest.mark.parametrize("raws,expected", [
    ([json.dumps(_items(0, 1, 2))], (1, {0: _VD[0], 1: _VD[1], 2: _VD[2]})),
    ([json.dumps({"visuals": _items(1)})], (1, {1: _VD[1]})),
    ([json.dumps({"n": 1, "a": _items(0), "b": _items(2)})], (1, {0: _VD[0]})),
    ([json.dumps({"index": 0, "visual_direction": _VD[0]}), json.dumps(_items(2))], (2, {2: _VD[2]})),
    ([json.dumps({"n": 1}), "not json", json.dumps(_items(0))], (3, {0: _VD[0]})),
    ([json.dumps("abc"), json.dumps(5), json.dumps([])], (3, {})),
    ([json.dumps([7, {"index": 0, "visual_direction": _VD[0]}]), json.dumps(_items(1))], (2, {1: _VD[1]})),
    ([json.dumps([{"index": None, "visual_direction": _VD[0]}, {"index": 2, "visual_direction": ""}])] * 3,
     (3, {})),
])
def test_visuals_reply_shapes(raws, expected):
    assert _visuals(*raws) == expected


# ── the shared unwrap itself ──────────────────────────────────────────────────────────────────

@pytest.mark.parametrize("raw,flag,expected", [
    ("[1, 2]", False, [1, 2]),
    ('{"a": 1, "b": [3], "c": [4]}', False, [3]),
    ('{"a": {"k": [1]}, "b": [3]}', False, [3]),
    ('{"a": 1}', False, []),
    ('{}', False, []),
    ('{"a": [], "b": [1]}', False, []),
    ('{"index": 0, "x": [9]}', False, [9]),
    ('{"index": 0, "x": [9]}', True, [{"index": 0, "x": [9]}]),
    ('{"x": [9]}', True, [9]),
    ('"s"', False, "s"),
    ("5", True, 5),
    ("null", False, None),
])
def test_unwrap_json_list(raw, flag, expected):
    from engine.generation.llm import unwrap_json_list
    assert unwrap_json_list(raw, lone_object_as_item=flag) == expected


def test_unwrap_json_list_raises_on_invalid_json():
    from engine.generation.llm import unwrap_json_list
    with pytest.raises(ValueError):
        unwrap_json_list("not json")
