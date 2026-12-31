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
    ["HOOK", "RISK (repeat this one)", "**WHY IT'S HARD**", "OUTRO"], ["[HOOK]", "[STEP 1]", "Body:", "[CTA]"],
    ["1. HOOK", "2. BODY", "HOOK - 3 seconds", "Closing (2s):"],
])
def test_the_usual_ways_to_write_a_label(labels):
    words = ["Is it true?", "Save first.", "Spend later.", "Follow me."]
    beats = script_parser.parse("\n".join(f"{a}\n{b}" for a, b in zip(labels, words, strict=True)))
    assert beats and [b.vo_script for b in beats] == words


def test_a_label_with_its_words_on_the_same_line():
    script = "**Hook (0-3s):** Is it true?\nBody: Save first.\nVO: Spend later.\nVisual: a jar\nCTA: Follow me."
    beats = script_parser.parse(script, own_script=True)
    assert [b.vo_script for b in beats] == ["Is it true?", "Save first.\nSpend later.", "Follow me."]
    assert beats[1].visual == "a jar"


def test_an_outline_or_a_list_is_not_a_script():
    for topic in ("Intro: explain what it is\nPoint 1: how it works\nPoint 2: what it costs\nConclusion: start small",
                  "SIP\nELSS\nPPF\nNPS"):
        assert not script_parser.is_structured(topic) and script_parser.parse(topic) is None


def test_a_line_in_capitals_is_spoken_unless_it_is_a_label():
    beats = script_parser.parse("ARGENTINA SQUAD REVIEW\n\nGOALKEEPER\nA.\nDEFENSE\nB.\nATTACK\nC.")
    assert [b.vo_script for b in beats] == ["A.", "B.", "C."]
    beats = script_parser.parse("HOOK\nMONEY IS A HABIT\nSTEP 1: SAVE\nTen percent.\nDON'T PANIC\nIt comes back.\n"
                                "STEP 2: INVEST IT\nCTA\nSAVE 500 A MONTH\n\nIT'S FREE\n\nTHANK YOU", own_script=True)
    # "THANK YOU" is a heading without text for the AI path; word for word, it is spoken
    assert [b.vo_script for b in beats] == ["MONEY IS A HABIT", "Ten percent.\nDON'T PANIC\nIt comes back.", "INVEST IT",
                                            "SAVE 500 A MONTH\nIT'S FREE", "THANK YOU"]


@pytest.mark.parametrize("script,said", [
    ("Is it true?\n\nSAVE FIRST\n\nThen spend what is left.\n\nFollow me.", ["Is it true?", "SAVE FIRST", "Then spend what is left.", "Follow me."]),
    ("IS YOUR MONEY SAFE\n\nSAVE TEN PERCENT\n\nTHEN WAIT\n\nFOLLOW ME", ["IS YOUR MONEY SAFE", "SAVE TEN PERCENT", "THEN WAIT", "FOLLOW ME"]),
    ("Mutual Funds: risky but strong.\n\nFixed Deposits: safe but slow.\n\nSIP: small amounts.",
     ["Mutual Funds: risky but strong.", "Fixed Deposits: safe but slow.", "SIP: small amounts."]),
    ("Meeting Time: 10:30 AM.\n\nSee https://x.in now.\n\nPay ₹500.", ["Meeting Time: 10:30 AM.", "See https://x.in now.", "Pay ₹500."]),
    ("Step 1: Save. Step 2: Wait. Step 3: Spend.", ["Step 1: Save.", "Step 2: Wait.", "Step 3: Spend."]),
    ("1. Save first. 2. Wait a bit. 3. Spend with Dr. Rao.", ["1. Save first.", "2. Wait a bit.", "3. Spend with Dr. Rao."]),
    ("India made 82. Then rain came. Follow me.", ["India made 82.", "Then rain came.", "Follow me."]),
    ("Sound helps.\n\nMusic: it calms you.\n\nFollow me.", ["Sound helps.", "Music: it calms you.", "Follow me."]),
    ("पहले बचाओ। फिर खर्च करो। मुझे फॉलो करो।", ["पहले बचाओ।", "फिर खर्च करो।", "मुझे फॉलो करो।"]),
])
def test_word_for_word(script, said):
    assert [b.vo_script for b in script_parser.parse(script, own_script=True)] == said


@pytest.mark.parametrize("space", [" ", "  ", "\n", "\u00a0 "])
def test_a_name_in_the_middle_of_a_section(space):
    script = f"HOOK\nWho wins?\nMIDFIELD\nArgentina has an engine.{space}Rodrigo De Paul: He runs all day. Nobody rests.\nEND\nFollow me."
    beats = script_parser.parse(script)
    assert [(b.player, b.vo_script) for b in beats] == [
        ("", "Who wins?"), ("", "Argentina has an engine."), ("Rodrigo De Paul", "He runs all day. Nobody rests."), ("", "Follow me.")]
    own = script_parser.parse(script, own_script=True)
    assert own[2].player == "Rodrigo De Paul" and own[2].vo_script == "Rodrigo De Paul: He runs all day. Nobody rests."


def test_notes_over_two_lines_with_brackets_or_before_any_words():
    beats = script_parser.parse("[Visual: first shot]\nHOOK\nHello there.\n[Visual: a kite over a field\nwith red sky]\nBODY\n"
                                "It rose. [Visual: chart [2024] rising]\nEND\nBye now. [Visual: no end", own_script=True)
    assert [(b.vo_script, b.visual) for b in beats] == [
        ("Hello there.", "a kite over a field with red sky"), ("It rose.", "chart [2024] rising"), ("Bye now.", "no end")]
    beats = script_parser.parse("[Visual: first shot]\nHOOK\nHello.\nBODY\nWords.\nEND\nBye.")
    assert beats[0].visual == "first shot"


@pytest.mark.parametrize("script,shown", [
    ("Is it true?\nSave ten percent.\nFollow me.\n[Visual: a phone]", ["", "", "a phone"]),
    ("Is it true?\n[Visual: a]\nSave.\n[Visual: b]\nFollow me.\n[Visual: c]", ["a", "b", "c"]),
    ("[Visual: a]\nIs it true?\nSave.\nFollow me.\n[Music: calm]", ["a", "", ""]),
    ("HOOK [Visual: a]\nIs it true?\nBODY [Visual: b]\nSave.\nCTA: [Visual: c]\nFollow me.", ["a", "b", "c"]),
    ("Hook: Is it true? [Visual: a]\nBody: Save.\nCTA: Follow me. [Visual: c]", ["a", "", "c"]),
    ("HOOK\n(Visual: a) Is it true?\nSTEP 1\nSave. (B-roll: b)\nEND\n(SFX: whoosh) Follow me.", ["a", "b", ""]),
    ("- VO: Is it true?\n**Visual**: a\n\n**VO**: Save.\n\nFollow me.", ["a", "", ""]),
    ("**VO:** Is it true?\n**Visual:** a\n(Visual: x)\n\nSave.\n- Visual: b\n\nFollow me.", ["a", "b", ""]),
])
def test_a_note_is_no_sentence_and_belongs_to_the_words_before_it(script, shown):
    beats = script_parser.parse(script, own_script=True)
    assert [b.vo_script for b in beats] == ["Is it true?", "Save ten percent." if "ten" in script else "Save.", "Follow me."]
    assert [b.visual for b in beats] == shown


def test_no_word_is_lost_repeated_or_moved():
    """Random scripts out of everything above, used word for word: what is said is what was written."""
    import random
    speech = ["Save ten percent.", "THIS IS BIG", "Why? Because: it grows.", "Rodrigo De Paul: he runs.", "At 10:30 we stop!", "DON'T PANIC",
              "₹500 is enough", "SIP: small amounts.", "It is over.  Virgil van Dijk: he wins.", "- a point", "“Quoted” words…", "Dr. Rao said no.", "R&D"]
    silent = ["", "[Visual: a dog]", "(Visual: a cow)", "[Music: calm]", "HOOK", "CTA:", "**BODY**", "Visual: a cat"]
    rnd = random.Random(7)
    done = 0
    for _ in range(3000):
        lines = [(f"{line} w{i}x", True) if spoken and rnd.random() < 0.5 else (line, spoken) for i, (line, spoken) in enumerate(
            rnd.choice([(rnd.choice(speech), True), (rnd.choice(silent), False)]) for _ in range(rnd.randint(1, 14)))]
        whole = ["".join((rnd.choice(["", "[Visual: x] ", "(Visual: x) "]), x, rnd.choice(["", " [SFX: x]", " (SFX: x)"]))) if s else x for x, s in lines]
        beats = script_parser.parse("\n".join(whole), own_script=True)
        assert beats or sum(s for _x, s in lines) < 3, lines
        if beats:
            done += 1
            said = " ".join(b.vo_script for b in beats).split()
            wanted = " ".join(x for x, s in lines if s).split()
            headings = [x for x, s in lines if s and x in ("THIS IS BIG",)]
            if script_parser._labelled(script_parser._split_sections(script_parser._prepare("\n".join(x for x, _s in lines))[0], True)) and headings:
                continue   # in a script with labels, a plain line in capitals over other words is a label
            assert said == wanted, lines
    assert done > 1500


@pytest.mark.parametrize("words", [
    "Here is the truth: money is a habit.", "The real question is: how much do you need?",
    "My advice for New York: do not rent.", "Remember: pay yourself first.", "I said it before: Save.", "The End of Money: it begins.",
])
def test_words_before_a_colon_are_spoken(words):
    assert _strip_label_prefix(words) == words
    beats = script_parser.parse(f"HOOK\nHello there.\nBODY\n{words}\nEND\nBye now.")
    assert [b.vo_script for b in beats] == ["Hello there.", words, "Bye now."]
    assert script_parser.derive_on_screen(words)[0].split()[0] == words.split()[0]


@pytest.mark.parametrize("line", ["DEFENSE: The wall holds.", "Cristian Romero: The wall holds.", "Hook: The wall holds.",
                                  "STEP 1: The wall holds.", "Virgil van Dijk: The wall holds.", "Midfield: The wall holds.", "DEFENSE: Cristian Romero: The wall holds."])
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
                 " " * 50_000 + "x", "**" * 40_000, "AAA" + " " * 60_000 + "x", ("AAA" + " " * 300 + "x\n") * 300, "Ab de " * 20_000,
                 "HOOK (" * 10_000, "[Visual: [" * 10_000, "A. " * 40_000, "Hook - 3" * 9_000):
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
              patch.object(G, "_combined_score", return_value=(score, ["weak"], [])), patch.object(G, "generate_hook_variants", return_value=[]),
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


def test_nothing_is_asked_that_could_add_words(run):
    weak = "HOOK\nIs it true?\nBODY\nWarren Buffett waits.\nMORE\nSIP: ten percent.\nCTA\nFollow me."
    with patch.object(G, "_enrich_with_insight") as enrich, patch.object(G, "_make_conflict_stub") as conflict:
        done = run(weak, "structured", score=5)
        assert not enrich.called and not conflict.called
        assert [b["vo_script"] for b in done.cut.guide["beats"]] == ["Is it true?", "Warren Buffett waits.", "SIP: ten percent.", "Follow me."]
        conflict.return_value = None
        run(weak, "auto", score=99)
        assert enrich.called and conflict.called


def test_a_short_note_of_what_to_show_is_kept(run):
    done = run("HOOK\nWho?\nBODY\nLionel Messi walks.\n[Visual: grass]\nCTA\nBye.", "structured", score=5)
    assert done.cut.guide["beats"][1]["visual_direction"] == "grass"


def test_an_error_with_an_own_script_fails_and_does_not_call_the_ai_writer(run):
    with patch.object(G, "_generate_from_structured_script", side_effect=RuntimeError("the reason")):
        done = run(LABELLED, "structured", score=5)
    assert done.job.status.value == "failed" and "the reason" in done.job.error and not done.standard.called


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
    assert "Scenes 1, 3 played as a black screen" in page


def test_the_page_says_when_the_ai_replaced_a_script(client, db_session):
    cut = _cut(db_session, models.CutStatus.in_review)
    job = models.Job(type=models.JobType.generate, reel_id=cut.reel_id, status=models.JobStatus.done, progress=100, meta={})
    db_session.add(job)
    db_session.commit()
    assert "wrote a new one" not in client.get(f"/api/reels/{cut.reel_id}").text
    db_session.add(models.Job(type=models.JobType.generate, reel_id=cut.reel_id, status=models.JobStatus.done, progress=100,
                              created_at=job.created_at.replace(year=2001), meta={}))
    job.meta = {"structured_fallback": True, "structured_score": 58}
    db_session.commit()
    assert "Your script scored 58" in client.get(f"/api/reels/{cut.reel_id}").text


def test_a_cut_without_a_guide_has_no_form(client, db_session):
    cut = _cut(db_session, models.CutStatus.draft)
    cut.guide = None
    db_session.commit()
    assert "Save changes" not in client.get(f"/api/reels/{cut.reel_id}").text


@pytest.mark.parametrize("status,can", [("in_review", True), ("failed", False)])
def test_a_thumbnail_is_chosen_only_in_review(client, db_session, status, can):
    cut = _cut(db_session, models.CutStatus(status), thumbnail_candidates=["/a.jpg", "/b.jpg"], thumbnail_path="/a.jpg")
    assert ('class="btn-thumbnail' in client.get(f"/api/reels/{cut.reel_id}").text) is can


def test_the_first_of_two_notes_is_shown():
    beats = script_parser.parse("HOOK\nHi.\n[Visual: one]\n[Visual: two]\nBODY\nWords.\n\n[Visual: three]\n\n[Visual: four]\nEND\nBye.")
    assert [b.visual for b in beats] == ["one", "three", ""]
