"""engine/learning/from_cut.py: building a learning package bundle from an approved Cut's
own rendered video, with checks LLM-drafted from its vo_script.
"""
import json
from pathlib import Path
from unittest.mock import patch

import pytest

from api import models
from api.models import CutStatus
from engine.learning import from_cut as FC
from engine.learning import packages

MP4_BYTES = b"\x00\x00\x00\x18ftypmp42\x00\x00\x00\x00" + b"x" * 10


class FakeLLM:
    """Scripted replies: a string returned, an exception raised. Mirrors
    tests/test_metered_llm.py's FakeLLM exactly."""

    def __init__(self, script, billing_label="nvidia", model="m-1"):
        self.script = list(script)
        self.billing_label = billing_label
        self.model = model
        self.last_usage = {}
        self.seen = []

    def complete(self, messages, json_mode=True):
        self.seen.append((messages, json_mode))
        item = self.script.pop(0)
        if isinstance(item, BaseException):
            raise item
        return item


def _beat(idx, type_, vo, duration=3.0):
    return {"index": idx, "type": type_, "duration_s": duration, "visual_direction": "a shot",
            "on_screen_text": [], "vo_script": vo, "transition": "cut"}


def _guide(vo_texts=("Hello there.", "Here is the main point of the video.", "Thanks for watching.")):
    return {"platform": "youtube_shorts", "target_length_s": 20.0,
            "beats": [_beat(0, "hook", vo_texts[0]), _beat(1, "body", vo_texts[1]), _beat(2, "cta", vo_texts[2])],
            "caption": "A caption.", "hashtags": ["a", "b", "c", "d", "e"]}


def _video_file(tmp_path, data=MP4_BYTES, name="cut.mp4"):
    path = tmp_path / name
    path.write_bytes(data)
    return str(path)


def _reel_and_cut(db_session, tmp_path, *, status=CutStatus.approved, video_path="__default__",
                   guide=None, caption="A caption"):
    reel = models.Reel(context="a context", niche="general", status="guide_ready")
    db_session.add(reel)
    db_session.flush()
    cut = models.Cut(
        reel_id=reel.id, platform=models.CutPlatform.youtube_shorts, target_length_s=20.0,
        guide=guide if guide is not None else _guide(), caption=caption, status=status,
        video_path=_video_file(tmp_path) if video_path == "__default__" else video_path,
    )
    db_session.add(cut)
    db_session.commit()
    return reel, cut


def _answer_key(picks=(1, 1, 1)):
    """The independent answer-key check's reply: the option number per question, 1-based.

    `_good_reply` marks correct_index 0, i.e. option 1, so (1, 1, 1) is the agreeing answer."""
    return json.dumps(list(picks))


def _good_reply(skills=("M01", "M01", "M01")):
    return json.dumps([
        {"skill": s, "prompt": f"Question {i}?", "options": [f"right {i}", f"wrong {i}a", f"wrong {i}b"],
         "correct_index": 0, "hint": f"hint {i}", "explanation": f"because {i}"}
        for i, s in enumerate(skills)
    ])


def _dup_options_reply(skill="M01"):
    return json.dumps([
        {"skill": skill, "prompt": "Question 0?", "options": ["same text", "same text", "different"],
         "correct_index": 0, "hint": "h", "explanation": "e"},
        {"skill": skill, "prompt": "Question 1?", "options": ["a", "b", "c"],
         "correct_index": 0, "hint": "h", "explanation": "e"},
        {"skill": skill, "prompt": "Question 2?", "options": ["a", "b", "c"],
         "correct_index": 0, "hint": "h", "explanation": "e"},
    ])


# --- pre-LLM rejections (len(llm.seen) == 0) --------------------------------------------------

def test_wrong_status_cut_is_rejected(db_session, tmp_path):
    _, cut = _reel_and_cut(db_session, tmp_path, status=CutStatus.draft)
    llm = FakeLLM([])
    with patch("engine.learning.from_cut.get_enrichment_provider", return_value=llm):
        with pytest.raises(packages.PackageError, match="not approved or published"):
            FC.from_cut(db_session, cut.id)
    assert len(llm.seen) == 0


def test_missing_video_path_is_rejected(db_session, tmp_path):
    _, cut = _reel_and_cut(db_session, tmp_path, video_path=None)
    llm = FakeLLM([])
    with patch("engine.learning.from_cut.get_enrichment_provider", return_value=llm):
        with pytest.raises(packages.PackageError, match="no rendered video"):
            FC.from_cut(db_session, cut.id)
    assert len(llm.seen) == 0


def test_missing_file_on_disk_is_rejected(db_session, tmp_path):
    _, cut = _reel_and_cut(db_session, tmp_path, video_path=str(tmp_path / "does-not-exist.mp4"))
    llm = FakeLLM([])
    with patch("engine.learning.from_cut.get_enrichment_provider", return_value=llm):
        with pytest.raises(packages.PackageError, match="missing or unreadable"):
            FC.from_cut(db_session, cut.id)
    assert len(llm.seen) == 0


def test_read_failure_after_a_successful_stat_is_rejected(db_session, tmp_path):
    _, cut = _reel_and_cut(db_session, tmp_path)
    llm = FakeLLM([])
    with patch("engine.learning.from_cut.get_enrichment_provider", return_value=llm), \
         patch.object(Path, "read_bytes", side_effect=OSError("disk error")):
        with pytest.raises(packages.PackageError, match="missing or unreadable"):
            FC.from_cut(db_session, cut.id)
    assert len(llm.seen) == 0


def test_oversized_video_is_rejected(db_session, tmp_path):
    _, cut = _reel_and_cut(db_session, tmp_path, video_path=_video_file(
        tmp_path, data=b"x" * (FC._MAX_VIDEO_BYTES + 1), name="big.mp4"))
    llm = FakeLLM([])
    with patch("engine.learning.from_cut.get_enrichment_provider", return_value=llm):
        with pytest.raises(packages.PackageError, match="too large"):
            FC.from_cut(db_session, cut.id)
    assert len(llm.seen) == 0


def test_blank_vo_script_is_rejected(db_session, tmp_path):
    _, cut = _reel_and_cut(db_session, tmp_path, guide=_guide(vo_texts=("", "  ", "")))
    llm = FakeLLM([])
    with patch("engine.learning.from_cut.get_enrichment_provider", return_value=llm):
        with pytest.raises(packages.PackageError, match="no narration"):
            FC.from_cut(db_session, cut.id)
    assert len(llm.seen) == 0


def test_budget_already_exhausted_is_rejected_before_any_file_read(db_session, tmp_path):
    _, cut = _reel_and_cut(db_session, tmp_path)
    llm = FakeLLM([])
    read_spy = []
    original_read = Path.read_bytes

    def spying_read(self, *a, **kw):
        read_spy.append(self)
        return original_read(self, *a, **kw)

    with patch("engine.learning.from_cut.get_enrichment_provider", return_value=llm), \
         patch("engine.learning.from_cut.metered_llm.enforce_budget",
               side_effect=ValueError("Paid LLM call budget exceeded")), \
         patch.object(Path, "read_bytes", spying_read):
        with pytest.raises(packages.PackageError, match="budget"):
            FC.from_cut(db_session, cut.id)
    assert len(llm.seen) == 0
    assert read_spy == []


# --- happy path and content fidelity ----------------------------------------------------------

def test_a_valid_reply_produces_an_importable_bundle_with_matching_content(db_session, tmp_path):
    _, cut = _reel_and_cut(db_session, tmp_path)
    llm = FakeLLM([_good_reply(), _answer_key()])
    with patch("engine.learning.from_cut.get_enrichment_provider", return_value=llm):
        data = FC.from_cut(db_session, cut.id)
    added, present = packages.import_bundle(db_session, data)
    assert (added, present) == (4, 0)

    rows = db_session.query(models.LearningPackage).order_by(models.LearningPackage.type.desc()).all()
    lessons = [r for r in rows if r.type == "LESSON"]
    checks = [r for r in rows if r.type == "CHECK"]
    assert len(lessons) == 1 and len(checks) == 3

    families = {c.family for c in checks}
    assert len(families) == 1
    import re
    assert re.fullmatch(r"[A-Z][0-9]{2}-F[0-9]{2}", next(iter(families)))
    assert all(c.skill == "M01" for c in checks)
    assert lessons[0].skill == "M01"
    assert lessons[0].family is None
    assert lessons[0].theme == "neutral"

    for c in checks:
        correct = next(o for o in c.content["options"] if o["option_id"] == c.content["correct_option_id"])
        assert correct["text"].startswith("right")

    import hashlib
    with open(cut.video_path, "rb") as f:
        expected_sha256 = hashlib.sha256(f.read()).hexdigest()
    assert lessons[0].content["scenes"][0]["media"][0]["sha256"] == expected_sha256


def test_the_shared_skill_is_the_first_checks_skill_not_a_majority(db_session, tmp_path):
    _, cut = _reel_and_cut(db_session, tmp_path)
    llm = FakeLLM([_good_reply(skills=("M01", "L02", "M04")), _answer_key()])
    with patch("engine.learning.from_cut.get_enrichment_provider", return_value=llm):
        data = FC.from_cut(db_session, cut.id)
    packages.import_bundle(db_session, data)
    rows = db_session.query(models.LearningPackage).all()
    assert all(r.skill == "M01" for r in rows)


# --- skill outside the offered set ------------------------------------------------------------

def test_an_unoffered_skill_on_the_first_attempt_is_rejected_clearly(db_session, tmp_path):
    _, cut = _reel_and_cut(db_session, tmp_path)
    llm = FakeLLM([_good_reply(skills=("G01", "M01", "M01")), _answer_key()])
    with patch("engine.learning.from_cut.get_enrichment_provider", return_value=llm):
        with pytest.raises(packages.PackageError) as exc_info:
            FC.from_cut(db_session, cut.id)
    assert "covers" not in str(exc_info.value)
    assert len(llm.seen) == 1


# --- retry on a validate_content() failure -----------------------------------------------------

def test_duplicate_option_text_triggers_exactly_one_retry(db_session, tmp_path):
    _, cut = _reel_and_cut(db_session, tmp_path)
    llm = FakeLLM([_dup_options_reply(), _good_reply(), _answer_key()])
    with patch("engine.learning.from_cut.get_enrichment_provider", return_value=llm):
        FC.from_cut(db_session, cut.id)
    assert len(llm.seen) == 3, "two drafting calls, then the independent answer-key check"


def test_duplicate_option_text_on_the_retry_too_raises_and_does_not_retry_again(db_session, tmp_path):
    _, cut = _reel_and_cut(db_session, tmp_path)
    llm = FakeLLM([_dup_options_reply(), _dup_options_reply()])
    with patch("engine.learning.from_cut.get_enrichment_provider", return_value=llm):
        with pytest.raises(packages.PackageError):
            FC.from_cut(db_session, cut.id)
    assert len(llm.seen) == 2


def test_retry_uses_the_retrys_own_skill_not_the_stale_first_attempts(db_session, tmp_path):
    _, cut = _reel_and_cut(db_session, tmp_path)
    llm = FakeLLM([_dup_options_reply(skill="M01"), _good_reply(skills=("L02", "L02", "L02")), _answer_key()])
    with patch("engine.learning.from_cut.get_enrichment_provider", return_value=llm):
        data = FC.from_cut(db_session, cut.id)
    packages.import_bundle(db_session, data)
    rows = db_session.query(models.LearningPackage).all()
    assert all(r.skill == "L02" for r in rows)


def test_an_unoffered_skill_on_the_retry_is_still_caught(db_session, tmp_path):
    _, cut = _reel_and_cut(db_session, tmp_path)
    llm = FakeLLM([_dup_options_reply(), _good_reply(skills=("G01", "M01", "M01"))])
    with patch("engine.learning.from_cut.get_enrichment_provider", return_value=llm):
        with pytest.raises(packages.PackageError) as exc_info:
            FC.from_cut(db_session, cut.id)
    assert "covers" not in str(exc_info.value)
    assert len(llm.seen) == 2


# --- malformed LLM reply ------------------------------------------------------------------------

def test_malformed_json_raises_with_no_zip_bytes_produced(db_session, tmp_path):
    _, cut = _reel_and_cut(db_session, tmp_path)
    llm = FakeLLM(["not json"])
    with patch("engine.learning.from_cut.get_enrichment_provider", return_value=llm):
        with pytest.raises(packages.PackageError, match="malformed"):
            FC.from_cut(db_session, cut.id)
    assert len(llm.seen) == 1


@pytest.mark.parametrize("bad_correct_index", ["1", 5, -1, True, None])
def test_a_wrong_typed_or_out_of_range_correct_index_is_a_clean_error_not_a_500(
    db_session, tmp_path, bad_correct_index
):
    _, cut = _reel_and_cut(db_session, tmp_path)
    reply = json.loads(_good_reply())
    reply[0]["correct_index"] = bad_correct_index
    llm = FakeLLM([json.dumps(reply)])
    with patch("engine.learning.from_cut.get_enrichment_provider", return_value=llm):
        with pytest.raises(packages.PackageError, match="correct_index"):
            FC.from_cut(db_session, cut.id)
    assert len(llm.seen) == 1


def test_empty_caption_is_rejected_before_any_llm_call(db_session, tmp_path):
    _, cut = _reel_and_cut(db_session, tmp_path, caption="   ")
    llm = FakeLLM([])
    with patch("engine.learning.from_cut.get_enrichment_provider", return_value=llm):
        with pytest.raises(packages.PackageError, match="no caption"):
            FC.from_cut(db_session, cut.id)
    assert len(llm.seen) == 0


# --- the answer key, checked independently of the model that wrote it -------------------------

def test_a_disagreeing_answer_key_refuses_the_lesson(db_session, tmp_path):
    """The drafter produces the question AND its key in one breath, so nothing checked whether the
    key was right. Asked again from the narration and the options alone, a different answer means the
    lesson is not made — this is the one error neither approval reliably catches, because both
    approvers are reading the key itself."""
    _, cut = _reel_and_cut(db_session, tmp_path)
    llm = FakeLLM([_good_reply(), _answer_key((1, 3, 1))])   # question 2 disagrees
    with patch("engine.learning.from_cut.get_enrichment_provider", return_value=llm):
        with pytest.raises(packages.PackageError, match="Question 2 did not survive the answer check"):
            FC.from_cut(db_session, cut.id)


def test_the_answer_check_is_not_told_which_option_is_marked(db_session, tmp_path):
    """Otherwise it is the model grading its own work, which proves nothing."""
    _, cut = _reel_and_cut(db_session, tmp_path)
    llm = FakeLLM([_good_reply(), _answer_key()])
    with patch("engine.learning.from_cut.get_enrichment_provider", return_value=llm):
        FC.from_cut(db_session, cut.id)

    check_messages, _ = llm.seen[-1]
    sent = " ".join(m["content"] for m in check_messages).lower()
    # Not just the field NAMES: the marked option's VALUE must not leak either, in any spelling.
    # (A first version of this test only checked for "correct_option_id", and a mutation that
    # appended `marked=o1` to each question sailed past it.)
    for leak in ("correct", "marked", "o1", "o2", "o3", "index"):
        assert leak not in sent, f"the answer check was told {leak!r}: it is grading its own work"
    assert "narration:" in sent and "q1:" in sent, "it must see the narration and the questions"
    # The options are offered by position, in order, so the answer is a position and not a hint.
    assert "1) right 0" in sent


def test_a_narration_that_answers_nothing_refuses_the_lesson(db_session, tmp_path):
    """0 is the verifier's "the narration does not clearly support any option" reply. A question the
    video does not answer is not a question to ask a child."""
    _, cut = _reel_and_cut(db_session, tmp_path)
    llm = FakeLLM([_good_reply(), _answer_key((1, 1, 0))])
    with patch("engine.learning.from_cut.get_enrichment_provider", return_value=llm):
        with pytest.raises(packages.PackageError, match="Question 3 did not survive"):
            FC.from_cut(db_session, cut.id)


@pytest.mark.parametrize("reply", ['"two"', "[1, 1]", "[1, 1, 1, 1]", "{}", "not json", "[true, 1, 1]"])
def test_an_unusable_answer_check_refuses_the_lesson(db_session, tmp_path, reply):
    """FAILS CLOSED, unlike the reel pipeline's quality floors: building a lesson is deliberate and
    retryable, so refusing costs a retry rather than anything a child needed."""
    _, cut = _reel_and_cut(db_session, tmp_path)
    llm = FakeLLM([_good_reply(), reply])
    with patch("engine.learning.from_cut.get_enrichment_provider", return_value=llm):
        with pytest.raises(packages.PackageError, match="answer"):
            FC.from_cut(db_session, cut.id)


def test_an_unreachable_answer_check_refuses_the_lesson(db_session, tmp_path):
    _, cut = _reel_and_cut(db_session, tmp_path)
    llm = FakeLLM([_good_reply(), RuntimeError("provider down")])
    with patch("engine.learning.from_cut.get_enrichment_provider", return_value=llm):
        with pytest.raises(Exception) as caught:
            FC.from_cut(db_session, cut.id)
    assert not isinstance(caught.value, SystemExit)


def test_a_redrafted_set_is_verified_rather_than_trusted(db_session, tmp_path):
    """The check runs on whichever set survived validation, so a redraft does not skip it."""
    _, cut = _reel_and_cut(db_session, tmp_path)
    llm = FakeLLM([_dup_options_reply(), _good_reply(), _answer_key((2, 1, 1))])
    with patch("engine.learning.from_cut.get_enrichment_provider", return_value=llm):
        with pytest.raises(packages.PackageError, match="Question 1 did not survive"):
            FC.from_cut(db_session, cut.id)
    assert len(llm.seen) == 3
