"""The operator's own script reaches the video: nothing he wrote is lost, read out by mistake or replaced."""
import json
import re
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

import pytest

from api import models
from engine.generation import script_parser
from engine.generation.postprocess import _strip_label_prefix
from worker.tasks import generate as G

LABELLED = """HOOK
Your salary is not the problem.
[Visual: Empty wallet on a wooden desk]

STEP 1: PAY YOURSELF
Move ten percent on the first day.
[Visual: Phone screen with a bank transfer]
[Music: calm piano]

CONFLICT / WEAKNESS
But there is a risk. Prices rise faster than savings.

CALL TO ACTION
Follow for part two."""


def spoken(beats):
    return " ".join(b.vo_script for b in beats)


def test_what_to_show_is_shown_and_never_spoken():
    beats = script_parser.parse(LABELLED)
    assert [b.vo_script for b in beats] == [
        "Your salary is not the problem.", "Move ten percent on the first day.",
        "But there is a risk. Prices rise faster than savings.", "Follow for part two."]
    assert [b.visual for b in beats] == ["Empty wallet on a wooden desk", "Phone screen with a bank transfer", "", ""]


def test_the_example_on_the_form_can_be_used_as_it_is():
    page = Path("ui/templates/index.html").read_text()
    example = re.search(r'placeholder="(HOOK.*?)"', page, re.S).group(1)
    beats = script_parser.parse(example)
    assert len(beats) == 4 and all(b.visual for b in beats)
    assert "Visual" not in spoken(beats) and "CONFLICT" not in spoken(beats) and "SECTION" not in spoken(beats)


@pytest.mark.parametrize("labels", [
    ["HOOK:", "STEP 1:", "STEP 2:", "CTA:"], ["**HOOK**", "**STEP 1**", "**STEP 2**", "**CTA**"],
    ["Hook", "Step 1", "Step 2", "Call to action"], ["## HOOK", "## SAVING & SPENDING", "## Q&A", "## END"],
    ["HOOK", "RISK (repeat this one)", "WHY IT'S HARD", "OUTRO"],
])
def test_the_usual_ways_to_write_a_label(labels):
    words = ["Is it true?", "Save first.", "Spend later.", "Follow me."]
    beats = script_parser.parse("\n".join(f"{a}\n{b}" for a, b in zip(labels, words, strict=True)))
    assert beats and [b.vo_script for b in beats] == words


def test_a_label_with_its_words_on_the_same_line():
    beats = script_parser.parse("Hook: Is it true?\nStep 1: Save first.\nStep 2: Spend later.\nCTA: Follow me.")
    assert [b.vo_script for b in beats] == ["Is it true?", "Save first.", "Spend later.", "Follow me."]


def test_a_line_in_capitals_under_a_label_is_spoken():
    beats = script_parser.parse("HOOK\nMONEY IS A HABIT\nSTEP 1: SAVE\nTen percent.\nCTA: FOLLOW ME\nEND\nBYE NOW")
    assert [b.vo_script for b in beats] == ["MONEY IS A HABIT", "Ten percent.", "FOLLOW ME", "BYE NOW"]
    beats = script_parser.parse("HOOK\nMONEY IS\nA HABIT\nSTEP 1\nSAVE FIRST\nTen percent.\nSTEP 2\nCTA\nBye.")
    assert [b.vo_script for b in beats] == ["MONEY IS", "A HABIT", "Ten percent.", "Bye."]


@pytest.mark.parametrize("words", [
    "Here is the truth: money is a habit.", "The real question is: how much do you need?",
    "My advice for New York: do not rent.", "Remember: pay yourself first.", "I said it before: Save.",
])
def test_words_before_a_colon_are_spoken(words):
    assert _strip_label_prefix(words) == words
    beats = script_parser.parse(f"HOOK\nHello there.\nBODY\n{words}\nEND\nBye now.")
    assert [b.vo_script for b in beats] == ["Hello there.", words, "Bye now."]
    assert script_parser.derive_on_screen(words)[0].split()[0] == words.split()[0]


@pytest.mark.parametrize("line", ["DEFENSE: The wall holds.", "Cristian Romero: The wall holds.", "Hook: The wall holds.",
                                  "STEP 1: The wall holds.", "DEFENSE: Cristian Romero: The wall holds."])
def test_a_label_or_a_name_before_a_colon_is_not_spoken(line):
    assert _strip_label_prefix(line) == "The wall holds."


@pytest.mark.parametrize("script,parts", [
    ("One idea.\nMore on it.\n\nThe second idea.\n\nFollow me.", 3),
    ("Is it true? Save ten percent. Then wait. It grows by itself. Follow me.", 3),
    ("HOOK\nIs it true?\nCTA\nSave ten percent. Then wait.", 3),
    ("Is it true? " + "This sentence has exactly seven words here. " * 12 + "Follow me.", 5),
])
def test_an_own_script_without_labels_keeps_every_word(script, parts):
    assert script_parser.parse(script) is None
    beats = script_parser.parse(script, own_script=True)
    assert len(beats) == parts and beats[0].beat_type == "hook" and beats[-1].beat_type == "cta"
    assert spoken(beats).split() == re.sub(r"(?m)^(HOOK|CTA)$", "", script).split()


@pytest.mark.parametrize("script", ["", "Hello.", "Hello. Bye.", "[Visual: a]\n\n[Visual: b]\n\n[Visual: c]"])
def test_a_script_that_is_too_short_says_so(script):
    assert script_parser.parse(script, own_script=True) is None


def test_a_strange_script_takes_no_time():
    import time
    begun = time.monotonic()
    for text in ("A" * 100_000, "A A " * 25_000 + "a", "Ab " * 30_000 + ":", "[a" * 30_000, "[Visual:" * 10_000, "HOOK: " * 20_000 + "x",
                 " " * 50_000 + "x", "**" * 40_000):
        script_parser.parse(text, own_script=True)
        _strip_label_prefix(text)
    assert time.monotonic() - begun < 5


# ── the task ──────────────────────────────────────────────────────────────────

class FakeLLM:
    billing_label, model, last_usage = "ollama", "fake", None

    def __init__(self):
        self.asked = []

    def complete(self, messages, **_kw):
        self.asked.append(messages)
        text = messages[0]["content"]
        if "visual_direction" in text:
            return json.dumps([{"index": i, "visual_direction": f"suggested wide shot number {i} outside"} for i in range(9)])
        return json.dumps({"caption": "A caption.", "hashtags": ["a", "b", "c", "d", "e", "f"]})


@pytest.fixture
def run(db_session):
    def go(context, path, score):
        reel = models.Reel(context=context, niche="money", status=models.ReelStatus.generating)
        db_session.add(reel)
        db_session.flush()
        db_session.add(models.Cut(reel_id=reel.id, platform=models.CutPlatform.youtube_shorts, target_length_s=30))
        job = models.Job(type=models.JobType.generate, reel_id=reel.id, status=models.JobStatus.pending,
                         progress=0, meta={"generation_path": path})
        db_session.add(job)
        db_session.commit()
        llm, standard = FakeLLM(), MagicMock(side_effect=RuntimeError("an AI script was asked for"))
        with (patch("worker.tasks.common.SessionLocal", return_value=db_session), patch.object(db_session, "close"),
              patch.object(G, "get_llm_provider", return_value=llm), patch.object(G, "get_enrichment_provider", return_value=llm),
              patch.object(G, "_combined_score", return_value=(score, ["weak"])), patch.object(G, "generate_hook_variants", return_value=[]),
              patch.object(G, "_run_standard_path_attempts", standard)):
            try:
                G.generate_guide(job.id)
            except (RuntimeError, ValueError):
                pass
        db_session.expire_all()
        return SimpleNamespace(job=db_session.get(models.Job, job.id), cut=reel.cuts[0], standard=standard, llm=llm)
    return go


def test_my_own_script_is_never_replaced_and_nothing_is_added(run):
    done = run(LABELLED, "structured", score=5)
    assert done.job.status.value == "done" and done.job.meta["quality_score"] == 5 and not done.standard.called
    beats = done.cut.guide["beats"]
    assert [b["vo_script"] for b in beats] == [b.vo_script for b in script_parser.parse(LABELLED)]
    assert [b["visual_direction"] for b in beats][:3] == [
        "Empty wallet on a wooden desk", "Phone screen with a bank transfer", "suggested wide shot number 2 outside"]
    assert len(done.llm.asked) == 2          # what to show, and the caption: nothing that writes speech


def test_an_own_script_without_labels_is_used_too(run):
    done = run("Is it true? Save ten percent. Then wait. Follow me.", "structured", score=5)
    assert " ".join(b["vo_script"] for b in done.cut.guide["beats"]).split() == "Is it true? Save ten percent. Then wait. Follow me.".split()


def test_a_too_short_own_script_fails_with_the_reason(run):
    done = run("Hello.", "structured", score=90)
    assert done.job.status.value == "failed" and "at least three sentences" in done.job.error and not done.standard.called


def test_by_default_a_weak_script_still_goes_to_the_ai(run):
    assert run(LABELLED, "auto", score=5).standard.called


def test_an_own_script_is_not_rewritten_before_it_is_used(db_session):
    from worker.tasks import enrich_context as E
    reel = models.Reel(context="Is it true? Save ten percent. Follow me.", status=models.ReelStatus.enriching)
    db_session.add(reel)
    db_session.flush()
    job = models.Job(type=models.JobType.enrich, reel_id=reel.id, status=models.JobStatus.pending, progress=0,
                     meta={"generation_path": "structured"})
    db_session.add(job)
    db_session.commit()
    with (patch("worker.tasks.common.SessionLocal", return_value=db_session), patch.object(db_session, "close"),
          patch.object(E, "evaluate_context", return_value=(5, [])), patch.object(E, "llm_enrich") as rewrite,
          patch.object(E, "generate_guide")):
        E.enrich_context(job.id)
    assert not rewrite.called and reel.enriched_context is None and reel.status.value == "generating"


# ── repairing a beat ──────────────────────────────────────────────────────────

@pytest.fixture
def client(db_session):
    from fastapi.testclient import TestClient
    from api.db import get_db
    from api.main import app
    app.dependency_overrides[get_db] = lambda: db_session
    yield TestClient(app)
    app.dependency_overrides.clear()


def _cut(db, status, **more):
    reel = models.Reel(context="x", status=models.ReelStatus.guide_ready)
    db.add(reel)
    db.flush()
    beats = [dict(index=i, type="body", duration_s=7.1, visual_direction="v", on_screen_text=["t"], vo_script=f"Line {i}.",
                  music_cue=None, transition="cut") for i in range(3)]
    cut = models.Cut(reel_id=reel.id, platform=models.CutPlatform.youtube_shorts, status=status, caption="old",
                     guide={"platform": "youtube_shorts", "target_length_s": 30, "beats": beats}, hook_variants=["Another hook"], **more)
    db.add(cut)
    db.commit()
    return cut


@pytest.mark.parametrize("status,can", [("draft", True), ("in_review", True), ("failed", True),
                                        ("rendering", False), ("approved", False), ("published", False)])
def test_when_a_cut_can_be_edited(client, db_session, status, can):
    cut = _cut(db_session, models.CutStatus(status))
    page = client.get(f"/api/reels/{cut.reel_id}").text
    assert ("Save changes" in page) is can
    assert ("Another hook" in page) is (status == "in_review")
    answer = client.patch(f"/api/cuts/{cut.id}", data={"beat_1_vo_script": "Words the voice can say."})
    assert answer.status_code == (200 if can else 409)
    db_session.refresh(cut)
    assert (cut.guide["beats"][1]["vo_script"] == "Words the voice can say.") is can and cut.status.value == status


def test_a_posted_cut_cannot_be_edited(client, db_session):
    cut = _cut(db_session, models.CutStatus.failed, platform_post_id="abc")
    assert "Save changes" not in client.get(f"/api/reels/{cut.reel_id}").text
    assert client.patch(f"/api/cuts/{cut.id}", data={"caption": "new"}).status_code == 409


@pytest.mark.parametrize("typed,kept", [("45", 30.0), ("0", 1.0), ("-3", 1.0), ("nan", 7.1), ("inf", 7.1), ("7.1", 7.1), ("9.3", 9.3)])
def test_a_beat_keeps_a_length_that_can_be_rendered(client, db_session, typed, kept):
    cut = _cut(db_session, models.CutStatus.in_review)
    assert client.patch(f"/api/cuts/{cut.id}", data={"beat_0_duration_s": typed}).status_code == 200
    db_session.refresh(cut)
    assert cut.guide["beats"][0]["duration_s"] == kept


def test_the_browser_accepts_the_lengths_that_the_app_makes(client, db_session):
    cut = _cut(db_session, models.CutStatus.in_review)
    fields = re.findall(r'<input name="beat_\d_duration_s"[^>]*>', client.get(f"/api/reels/{cut.reel_id}").text)
    assert len(fields) == 3 and all('step="any"' in f for f in fields)   # 7.1 is refused by step="0.5"


def test_the_black_beats_are_counted_like_the_table(client, db_session):
    cut = _cut(db_session, models.CutStatus.in_review, black_frame_beat_indices=[0, 2])
    page = " ".join(client.get(f"/api/reels/{cut.reel_id}").text.split())
    assert "Beats 1, 3 rendered with no footage" in page


def test_the_page_says_when_the_ai_replaced_a_script(client, db_session):
    cut = _cut(db_session, models.CutStatus.in_review)
    job = models.Job(type=models.JobType.generate, reel_id=cut.reel_id, status=models.JobStatus.done, progress=100, meta={})
    db_session.add(job)
    db_session.commit()
    assert "wrote a new one" not in client.get(f"/api/reels/{cut.reel_id}").text
    job.meta = {"structured_fallback": True, "structured_score": 58}
    db_session.commit()
    assert "Your script scored 58" in client.get(f"/api/reels/{cut.reel_id}").text
