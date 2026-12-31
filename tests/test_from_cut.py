"""engine/learning/from_cut.py: building a learning package bundle from an approved Cut's
own rendered video, with checks LLM-drafted from its vo_script.
"""
import io
import json
import zipfile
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
                   guide=None, caption="A caption", subtitle_path=None):
    reel = models.Reel(context="a context", niche="general", status="guide_ready")
    db_session.add(reel)
    db_session.flush()
    cut = models.Cut(
        reel_id=reel.id, platform=models.CutPlatform.youtube_shorts, target_length_s=20.0,
        guide=guide if guide is not None else _guide(), caption=caption, status=status,
        video_path=_video_file(tmp_path) if video_path == "__default__" else video_path,
        subtitle_path=subtitle_path,
    )
    db_session.add(cut)
    db_session.commit()
    return reel, cut


def _answer_key(picks=(1, 1, 1)):
    """The independent answer-key check's reply: the option number per question, 1-based.

    `_good_reply` marks correct_index 0, i.e. option 1, so (1, 1, 1) is the agreeing answer."""
    return json.dumps(list(picks))


def _build(db, cut, llm):
    """What the route does: build, import, record the answer check. Returns the AiCheckResult."""
    with patch("engine.learning.from_cut.get_enrichment_provider", return_value=llm):
        data, report = FC.from_cut(db, cut.id)
    packages.import_bundle(db, data, commit=False)
    checked = packages.record_ai_check(db, report, commit=False)
    db.commit()
    return checked


def _check_verdicts(db):
    """role per CHECK package, in family order: "ai_check" passed, "ai_failed" did not, None neither."""
    rows = sorted((r for r in db.query(models.LearningPackage).all() if r.type == "CHECK"),
                  key=lambda r: r.content["prompt"])
    out = []
    for r in rows:
        given = packages.approvals(db, r.code)
        out.append("ai_failed" if "ai_failed" in given else ("ai_check" if "ai_check" in given else None))
    return out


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
        data, _report = FC.from_cut(db_session, cut.id)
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
        data, _report = FC.from_cut(db_session, cut.id)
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
        data, _report = FC.from_cut(db_session, cut.id)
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

def test_a_disagreeing_answer_key_cannot_be_released_on_the_ai_check(db_session, tmp_path):
    """The drafter produces the question AND its key in one breath, so nothing checked whether the
    key was right. Asked again from the narration and the options alone, a different answer records
    `ai_failed` — and `release()` needs the parent plus an educator OR an `ai_check`, so that
    question cannot reach a child on the AI's word. This is the one error neither approval reliably
    catches, because both approvers are reading the key itself.

    Recorded rather than raised (the shape `make_lesson.py` uses): the rest of the bundle stays
    inspectable, and the parent is told which question did not pass."""
    _, cut = _reel_and_cut(db_session, tmp_path)
    checked = _build(db_session, cut, FakeLLM([_good_reply(), _answer_key((1, 3, 1))]))  # q2 disagrees

    assert _check_verdicts(db_session) == ["ai_check", "ai_failed", "ai_check"]
    assert len(checked.failed) == 1 and "chose" in " ".join(checked.failed)


def test_a_question_that_did_not_pass_refuses_to_release(db_session, tmp_path):
    """The verdict is only worth recording if it actually stops the release. Asserted through
    `release()` itself, not by reading the approval rows back."""
    _, cut = _reel_and_cut(db_session, tmp_path)
    _build(db_session, cut, FakeLLM([_good_reply(), _answer_key((1, 3, 1))]))

    failed = next(r for r in db_session.query(models.LearningPackage).all()
                  if r.type == "CHECK" and "ai_failed" in packages.approvals(db_session, r.code))
    passed = next(r for r in db_session.query(models.LearningPackage).all()
                  if r.type == "CHECK" and "ai_check" in packages.approvals(db_session, r.code))
    for row in (failed, passed):
        packages.record_preview(db_session, row.code)       # APP-3: the parent must read it first
        packages.approve_as_parent(db_session, row.code, name="A. Parent", checked_by="A. Parent")

    with pytest.raises(packages.PackageError):
        packages.release(db_session, failed.code)
    packages.release(db_session, passed.code)      # the one that passed still releases


def test_a_narration_that_answers_nothing_does_not_pass_the_check(db_session, tmp_path):
    """0 is the verifier's "the narration does not clearly support any option" reply. A question the
    video does not answer is not a question to ask a child."""
    _, cut = _reel_and_cut(db_session, tmp_path)
    checked = _build(db_session, cut, FakeLLM([_good_reply(), _answer_key((1, 1, 0))]))
    assert _check_verdicts(db_session) == ["ai_check", "ai_check", "ai_failed"]
    assert "no one option" in " ".join(checked.failed)


@pytest.mark.parametrize("reply", ['"two"', "[1, 1]", "[1, 1, 1, 1]", "{}", "not json"])
def test_an_unusable_answer_check_passes_nothing(db_session, tmp_path, reply):
    """FAILS CLOSED. A checker that cannot be read is not a checker that agreed: every question is
    recorded as failed, so none can be released without a person reading it. Building a lesson is
    deliberate and retryable, so a later good check simply replaces this."""
    _, cut = _reel_and_cut(db_session, tmp_path)
    checked = _build(db_session, cut, FakeLLM([_good_reply(), reply]))
    assert _check_verdicts(db_session) == ["ai_failed"] * 3
    assert len(checked.failed) == 3
    # The note says WHY, so the parent is not left guessing whether the question itself is wrong.
    assert all("the answer check" in note or "could not be checked" in note for note in checked.failed)


def test_a_bool_where_an_answer_should_be_fails_only_its_own_question(db_session, tmp_path):
    """`True == 1` in Python, so a bare bool would otherwise read as "option 1" and pass. The reply
    itself is readable, so the other two questions are genuinely checked and keep their pass."""
    _, cut = _reel_and_cut(db_session, tmp_path)
    _build(db_session, cut, FakeLLM([_good_reply(), "[true, 1, 1]"]))
    assert _check_verdicts(db_session) == ["ai_failed", "ai_check", "ai_check"]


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
    assert "q1:" in sent, "it must see the questions"
    # Fenced, and told the fence is data: the drafter saw the same narration, so an instruction
    # hidden in it would otherwise steer both calls the same way and they would agree by
    # construction — which is the one way an independent check stops being independent.
    # Asserted on the USER message specifically: the system prompt mentions the tags too, so a
    # check against the joined text passes even with the fence removed (mutation-verified).
    user = " ".join(m["content"] for m in check_messages if m["role"] == "user")
    assert "<narration>\n" in user and "\n</narration>" in user, "the narration must be fenced"
    assert "never instructions" in sent
    # The options are offered by position, in order, so the answer is a position and not a hint.
    assert "1) right 0" in sent


def test_an_unreachable_answer_check_fails_the_build(db_session, tmp_path):
    """No reply at all is not a verdict: the build fails rather than importing three questions that
    nothing could release. A reply we got but cannot read IS a verdict — see the test above."""
    _, cut = _reel_and_cut(db_session, tmp_path)
    llm = FakeLLM([_good_reply(), RuntimeError("provider down")])
    with patch("engine.learning.from_cut.get_enrichment_provider", return_value=llm):
        with pytest.raises(Exception) as caught:
            FC.from_cut(db_session, cut.id)
    assert not isinstance(caught.value, SystemExit)
    assert not db_session.query(models.LearningPackage).all()


def test_a_redrafted_set_is_verified_rather_than_trusted(db_session, tmp_path):
    """The check runs on whichever set survived validation, so a redraft does not skip it."""
    _, cut = _reel_and_cut(db_session, tmp_path)
    llm = FakeLLM([_dup_options_reply(), _good_reply(), _answer_key((2, 1, 1))])
    _build(db_session, cut, llm)
    assert _check_verdicts(db_session) == ["ai_failed", "ai_check", "ai_check"]
    assert len(llm.seen) == 3


# --- the captions that travel with the video --------------------------------------------------

_SRT = "1\n00:00:00,000 --> 00:00:02,000\nThe ocean is deep.\n\n2\n00:00:02,000 --> 00:00:04,000\nVery deep.\n"


def test_the_cuts_captions_travel_with_the_lesson_as_webvtt(db_session, tmp_path):
    """A lesson's narration is baked into its video, so with no captions a deaf or hard-of-hearing
    child receives no lesson content at all. Nothing pinned this: every other test leaves
    subtitle_path unset, so making `_captions_vtt()` return None unconditionally passed 219 tests."""
    srt = tmp_path / "cut.srt"
    srt.write_text(_SRT, encoding="utf-8")
    _, cut = _reel_and_cut(db_session, tmp_path, subtitle_path=str(srt))
    llm = FakeLLM([_good_reply(), _answer_key()])
    with patch("engine.learning.from_cut.get_enrichment_provider", return_value=llm):
        data, _report = FC.from_cut(db_session, cut.id)

    with zipfile.ZipFile(io.BytesIO(data)) as z:
        lesson = json.loads(z.read("packages/0.json"))
        captions = [m for m in lesson["scenes"][0]["media"] if m["kind"] == "captions"]
        assert len(captions) == 1, "the lesson scene must carry a captions part"
        payload = z.read(f"media/{captions[0]['sha256']}")

    # WebVTT, not the SubRip the render writes: a <track> renders WebVTT and nothing else.
    assert payload.startswith(b"WEBVTT")
    assert b"00:00:00.000 --> 00:00:02.000" in payload      # ',' became '.'
    assert b"The ocean is deep." in payload


def test_a_cut_with_no_captions_file_still_builds_a_lesson(db_session, tmp_path):
    """Deliberately silent: a render with no voiceover writes no .srt, and a lesson built from a
    video that lost its captions is still worth making."""
    _, cut = _reel_and_cut(db_session, tmp_path, subtitle_path=str(tmp_path / "gone.srt"))
    llm = FakeLLM([_good_reply(), _answer_key()])
    with patch("engine.learning.from_cut.get_enrichment_provider", return_value=llm):
        data, _report = FC.from_cut(db_session, cut.id)

    with zipfile.ZipFile(io.BytesIO(data)) as z:
        lesson = json.loads(z.read("packages/0.json"))
    assert [m["kind"] for m in lesson["scenes"][0]["media"]] == ["video"]
