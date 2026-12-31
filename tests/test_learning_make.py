"""Lessons made by the app and approved on one page (MAKE-1 to MAKE-6). The AI model and the voice are stand-ins, and
every topic is invented: a real one does not belong in this repository."""
# ruff: noqa: F811  (fixtures imported from the other learning tests)
import copy
import json
import re
import subprocess
from datetime import timedelta

import httpx
import pytest
from celery.exceptions import SoftTimeLimitExceeded

from api.models import LearningChild, LearningLesson, LearningPackage
from engine.learning import clock as K
from engine.learning import lesson_video as V
from engine.learning import make_lesson as M
from engine.learning import packages as P
from test_child_app import clock, device, offered  # noqa: F401
from test_learning_packages import MP4_BYTES, TEACHER, _media_dir, add, check, client  # noqa: F401
from worker.tasks import learning_lesson

URL = "/api/learning/lessons"


def question(n, role="ACQUIRE", **changes):
    return {"role": role, "prompt": f"Which is kite {n}?", "options": [f"red {n}", f"blue {n}", f"green {n}"], "correct": n % 3 + 1,
            "hint": "Look again.", "explanation": "Because the lesson said so."} | changes


def draft(**changes):
    roles = ["ACQUIRE"] * 4 + ["TRANSFER"] * 2 + ["DELAYED"] * 2
    return {"scenes": [{"say": f"Kites fly, part {i}.", "show": {"kind": "big", "text": "Kites", "emoji": "🪁"}} for i in range(4)],
            "remember": "Kites need wind.", "activity": "Draw a kite.",
            "questions": [question(n, role) for n, role in enumerate(roles, 1)]} | changes


class Model:
    """Plays the writer, the solver and the reviewer. `drafts` are used in turn, the last one again and again."""
    model = "test-model"

    def __init__(self, *drafts, wrong=(), problems=()):
        self.drafts, self.wrong, self.problems, self.asked = list(drafts) or [draft()], wrong, problems, []

    def complete(self, messages, json_mode=True):
        assert json_mode
        self.asked.append(messages)
        system = messages[0]["content"]
        if system.startswith("You write"):
            now = self.drafts.pop(0) if len(self.drafts) > 1 else self.drafts[0]
            if isinstance(now, BaseException):
                raise now
            return now if isinstance(now, str) else json.dumps(now)
        if system.startswith("A child"):
            assert "correct" not in messages[2]["content"] and "explanation" not in messages[2]["content"]
            written = json.dumps(self.drafts[0])
            answers = []
            for q in json.loads(messages[2]["content"]):
                key = next(k for d in [json.loads(written)] for k in d["questions"] if k["prompt"] == q["prompt"])["correct"]
                answers.append({"question": q["question"], "answer": key % 3 + 1 if q["question"] in self.wrong else key, "problem": ""})
            return json.dumps({"answers": answers})
        return json.dumps({"problems": [{"question": n, "problem": text} for n, text in self.problems]})

    def kinds(self):
        return [m[0]["content"][:7] for m in self.asked]


@pytest.fixture(autouse=True)
def studio(monkeypatch, tmp_path):
    """No network, no ffmpeg: recordings and films are a few bytes that differ by text."""
    monkeypatch.setattr("api.config.settings.asset_store_dir", str(tmp_path / "assets"))
    said = []

    def voice(text):
        said.append(text)
        path = tmp_path / f"{len(said)}.mp3"
        path.write_bytes(b"ID3" + text.encode())
        return path

    def film(scenes, title, voice, out):
        out.write_bytes(MP4_BYTES + json.dumps([title, scenes]).encode())
        return out

    monkeypatch.setattr(M, "_voice", voice)
    monkeypatch.setattr(V, "make", film)
    return said


@pytest.fixture()
def model(monkeypatch):
    def use(*drafts, **behaviour):
        fake = Model(*drafts, **behaviour)
        monkeypatch.setattr(M, "get_enrichment_provider", lambda: fake)
        return fake
    use()
    return use


def made(db, topic="Kites", kind="S", brief=""):
    row = M.request(db, topic=topic, kind=kind, brief=brief)
    M.run(db, row.id)
    return row


def live(db, skill="S01"):
    return P.of_skill(db, skill)


def approve(client, skill="S01", **changes):
    page = client.get(f"{URL}/{skill}").text
    shown = re.search(r'name="shown" value="(\w+)"', page)
    return client.post(f"{URL}/{skill}/approve", data={"shown": shown[1] if shown else "", "name": "A. Parent", "first": "true"} | changes)


# --- the whole way ------------------------------------------------------------------------------------

def test_from_a_topic_to_the_child_with_one_approval(client, db_session, model, monkeypatch, device):
    model()
    asha = device("Asha")
    monkeypatch.setattr(learning_lesson.make_lesson, "delay", lambda lesson_id: M.run(db_session, lesson_id))
    r = client.post(URL, data={"topic": "  Kites  of Oz ", "kind": "S", "brief": "Wind"})
    assert (r.status_code, r.headers["location"]) == (303, f"{URL}/S01")
    page = client.get(f"{URL}/S01").text
    assert "Kites of Oz" in page and "Approve and release" in page and page.count("<audio") >= 8 and "<video" in page
    assert "Nobody has checked" not in page and "who knows this topic" not in page.lower()
    assert "Waiting for you" in client.get(URL).text
    r = approve(client)
    assert r.status_code == 200 and "In use now. It comes first for Asha." in r.text
    rows = live(db_session)
    assert len(rows) == 9 and {p.status for p in rows} == {"released"}
    given = P.approvals(db_session, rows[0].code)
    assert given["ai_check"].name == "AI: test-model" and "educator" not in given and given["parent"].name == "A. Parent"
    assert offered(asha) == next(p.code for p in rows if p.type == "LESSON")
    assert "Waiting for you" not in client.get(URL).text and "In use" in client.get(URL).text


def test_the_model_gets_the_topic_and_the_notes_and_nothing_about_a_child(db_session, model):
    db_session.add(LearningChild(alias="Asha-secret", band_confirmed_on=K.today()))
    fake = model()
    made(db_session, brief="Say that wind lifts\U000E0041 them")
    text = json.dumps(fake.asked, ensure_ascii=False)
    assert "The topic: Kites" in text and "Say that wind lifts them" in text and "Asha-secret" not in text
    assert fake.kinds() == ["You wri", "A child", "You che"]


def test_narration_says_every_option_and_reads_sums_as_words(db_session, model, studio):
    model(draft(questions=[question(1, prompt="What is 3 + 4?", options=["7", "8", "6"], correct=1)] + draft()["questions"][1:]))
    made(db_session)
    asked = next(p.content for p in live(db_session) if p.content.get("prompt") == "What is 3 + 4?")
    a, b, c = (o["text"] for o in asked["options"])  # the voice reads them in the order in which they are stored and shown
    assert f"What is 3 plus 4? {a}. Or: {b}. Or: {c}." in studio and {a, b, c} == {"6", "7", "8"}
    assert next(o["text"] for o in asked["options"] if o["option_id"] == asked["correct_option_id"]) == "7"


# --- MAKE-1: numbers and names ----------------------------------------------------------------------------

@pytest.mark.parametrize("bad", [dict(topic=""), dict(topic="x" * 61), dict(kind="G"), dict(kind=""), dict(topic="पतंग"), dict(brief="x" * 2001)])
def test_a_wrong_request_makes_nothing(client, db_session, bad):
    r = client.post(URL, data={"topic": "Kites", "kind": "S", "brief": ""} | bad)
    assert r.status_code == 422 and "Not started" in r.text and db_session.query(LearningLesson).count() == 0


def test_a_number_is_never_used_for_another_topic(db_session, model):
    add(db_session, check("T01-F01", topic="Boats"))
    with pytest.raises(P.PackageError, match="already a lesson called"):
        M.request(db_session, topic="bOATS", kind="T")
    assert M.request(db_session, topic="Kites", kind="T").skill == "T02"
    assert made(db_session, topic="Kites of Oz").skill == "S01"
    for p in live(db_session):
        P.revoke(db_session, p.code, reason="other")
    assert M.request(db_session, topic="Kites of Oz", kind="S").skill == "S02"  # its old answers stay under S01


# --- MAKE-2: the shape of a draft ----------------------------------------------------------------------------

def broken(**changes):
    d = draft()
    d["questions"][0] |= changes
    return d


@pytest.mark.parametrize("bad", [
    {}, {"scenes": draft()["scenes"][:3]}, draft(scenes=draft()["scenes"] * 2), draft(scenes="x"), draft(scenes=[1, 2, 3, 4]),
    draft(remember=""), draft(activity=None), draft(questions=draft()["questions"][:4]), draft(questions=None), draft(questions=[7] * 8),
    broken(correct=0), broken(correct=4), broken(correct=True), broken(correct="one"),  broken(role="OTHER"), broken(options=["a", "b"]),
    broken(options=["a", "A", "b"]), broken(options="abc"), broken(prompt="Which is kite 2?"), broken(hint="क"), broken(hint="h" * 301),
    broken(options=[True, "a", "b"]), broken(prompt={"a": 1}),
    *(draft(scenes=draft()["scenes"][:3] + [{"say": "Hello.", "show": show}]) for show in (
        None, {"kind": "film"}, {"kind": "big", "text": "w" * 21}, {"kind": "points", "items": [{"text": "w" * 21}, {"text": "b"}]}, {"kind": "big"}, {"kind": "points", "items": [{"text": "one"}]}, {"kind": "points", "items": ["a", "b"]},
        {"kind": "count", "emoji": "🍎", "groups": [11]}, {"kind": "count", "emoji": "nope", "groups": [2]}, {"kind": "count", "emoji": "🍎", "groups": []},
        {"kind": "tens", "numbers": [100]}, {"kind": "tens", "numbers": [True]}, {"kind": "tens", "numbers": "12"})),
])
def test_a_draft_of_the_wrong_shape_is_rejected(bad):
    with pytest.raises(M.Rejected):
        M.clean(copy.deepcopy(bad), family=False)


@pytest.mark.parametrize("fine", [{"correct": "2"}, {"hint": "The caterpillar—sometimes green—eats leaves."}, {"explanation": "10+10+10+10+10+10+10=70"}])
def test_a_draft_is_not_refused_for_a_trifle(fine):
    assert M.clean(broken(**fine), family=False)["questions"][0]["correct"] == 2


def test_only_what_was_asked_for_is_kept():
    d = draft(extra="x")
    d["questions"][0] |= {"approved": True, "options": [1, 2, 3]}
    clean = M.clean(d, family=False)
    assert set(clean) == {"scenes", "questions", "remember", "activity"} and "approved" not in clean["questions"][0]
    assert clean["questions"][0]["options"] == ["1", "2", "3"]


@pytest.mark.parametrize("person", ["👩", "👶", "🧘", "😀", "🧑", "🏃", "🎅", "🧙", "🫅", "🤱", "👨\u200d👩\u200d👧", "🛐", "🫂", "💏",
                                    "💑", "⛷", "🎎", "🗣", "🫠", "🚼", "🚻", "🗽", "🌞", "🌚"])
def test_no_person_is_drawn_for_a_family_topic(person):
    d = draft()
    d["scenes"][0]["show"]["emoji"] = person
    assert M.clean(d, family=True)["scenes"][0]["show"]["emoji"] is None
    d["scenes"][0]["show"]["emoji"] = "🪷"
    assert M.clean(d, family=True)["scenes"][0]["show"]["emoji"] == "🪷"


def test_no_drawing_allowed_for_a_family_topic_shows_a_person():
    import unicodedata
    names = [unicodedata.name(chr(c), "") for a, b in M._NO_PEOPLE for c in range(a, b + 1)]
    people = "MAN|WOMAN|PERSON|BOY|GIRL|BABY(?! BOTTLE| CHICK)|PEOPLE|WITH FACE|DOLL|SANTA|CHRISTMAS FATHER|SURFER|RUNNER|LIBERTY|WORSHIP|MOON FACE|SKIER"
    assert [n for n in names if re.search(rf"\b({people})\b", n)] == []


def test_text_that_cannot_be_read_aloud_in_one_go_is_rejected_before_any_recording():
    with pytest.raises(M.Rejected, match="too long together"):
        M.clean(broken(prompt="a " * 140 + "?", options=["b " * 45, "c " * 45, "d " * 45]), family=False)


# --- MAKE-3: the checks --------------------------------------------------------------------------------------------

@pytest.mark.parametrize("text, wrong", [
    ("3 + 4 = 7", 0), ("3 + 4 = 8", 1), ("12 − 5 = 7 and 12 - 5 = 6", 1), ("2 + 3 × 4 = 14", 0), ("2 + 3 × 4 = 20", 1), ("20 ÷ 5 = 4", 0),
    ("20 − 5 − 5 = 10", 0), ("7 ÷ 0 = 0", 1), ("2.5 + 1 = 3.5", 0), ("3 + 4 = 4 + 3", 0), ("3 + 4 = 7.", 0), ("10 + 2 = 1", 1), ("no sums", 0),
    ("1,000 + 1 = 1,001", 0), ("3 x 4 = 13", 1), ("3x4=12", 0), ("10 / 2 = 4", 1), ("1/2 = 2/4", 0), ("9 = 4 + 4", 1), ("8 = 4 + 4", 0),
    ("7 ÷ 2 = 3 remainder 1", 0), ("7 ÷ 2 = 3", 1), ("0.5 + 0.5 + 1 + 1 = 3", 0), ("1" * 400 + " + 1 = 2", 0), ("3 + 4 = 5 + 1", 1),
    ("3 + 4 + 5 = 7 + 5 = 13", 1), ("2 × 3 = 3 + 3 = 7", 1), ("2 × 3 = 3 + 3 = 6", 0), ("7 ÷ 2 = 3 r1", 1), ("7 ÷ 2 = 3 R 1", 1),
    ("7 ÷ 2 = 3, remainder 1", 0), ("7 ÷ 2 = 3 and 1 left", 0), ("7 ÷ 2 = 3 (remainder 1)", 0),
    ("7 ÷ 2 = 3 and 1 is left over", 0), ("7 ÷ 2 = 3, leaving 1", 0), ("7 ÷ 2 = 3 with 1 sweet left over", 0), ("7 ÷ 2 = 4 with 1 left", 1),
    ("7 ÷ 2 = 3. One is left", 1), ("13 ÷ 4 = 3 with 1 leftover", 0), ("13 ÷ 4 = 3r1", 1), ("13 ÷ 4 = 3R1", 1),
    ("13 ÷ 4 = 3, so nothing is left", 1), ("13 ÷ 4 = 3 remainder 3", 1), ("15 ÷ 4 = 3, so give the rest to a friend", 1), ("20 ÷ 6 = 3, look at the left side", 1),
    ("23 ÷ 4 = 5 remainder 13", 1), ("6 ÷ 2 = 4 remainder 0", 1), ("12 ÷ 3 = 4", 0), ("7 ÷ 2 = 3 for 1 child", 1), ("12 ÷ 4 = 3 remainder 1", 1), ("10 ÷ 2 = 5, and 5 sweets are left", 0), ("8 ÷ 2 = 4, leaving 4 for Ravi", 0), ("7 ÷ 2 = 3 remainder 1½", 1),
    ("12 ÷ 4 = 3 remainder 0", 0), ("7 ÷ 2 = 3 remainder 1.5", 1), ("10 ÷ 4 = 2 remainder 2/4", 1), ("7 ÷ 2 = 3 remainder 1 = 4", 1), ("7 ÷ 2 = 3 remainder 1.", 0),
    ("17 ÷ 5 = 3 remainder 3, because 17 − 15 = 2", 1), ("7 ÷ 2 = 3 remainder 2. 9 ÷ 2 = 4 remainder 1.", 1), ("7 ÷ 2 = 3. Turn left at step 1.", 1),
    ("29 ÷ 15 = 1 remainder 14", 0), ("7 ÷ 2 = 3 = 2 + 1 remainder 1", 1), ("7 ÷ 2 = 3 with a remainder of 1", 0), ("7 ÷ 2 = 3 rem. 1", 1), ("3 + 4 = 8 are left", 1), ("5 = 5", 0), ("2 = 2 = 1 + 2", 1),
])
def test_sums_are_worked_out_by_code(text, wrong):
    assert len(M.wrong_sums(text)) == wrong


def test_the_writer_is_told_how_to_write_a_remainder():
    d = draft(remember="So 7 ÷ 2 = 3 r1. And 3 + 4 = 8.")
    words = M.check(Model(d), d).words()
    assert 'its remainder is not written as "remainder 1": 7 ÷ 2 = 3' in words[0] and "remainder" not in words[1]


def test_a_wrong_key_for_a_sum_is_found_even_if_the_model_agrees(db_session, model):
    bad = question(1, prompt="What is 3 + 4?", options=["7", "8", "6"], correct=2)
    found = M.check(Model(draft(questions=[bad] + draft()["questions"][1:])), draft(questions=[bad] + draft()["questions"][1:]))
    assert "the key says 8" in found.questions[1][0] and list(found.questions) == [1]


@pytest.mark.parametrize("place", ["say", "slide", "hint", "explanation"])
def test_a_wrong_sum_is_found_wherever_it_is_written(place):
    d, bad = draft(), "So 3 + 4 = 8."
    if place == "say":
        d["scenes"][0]["say"] = bad
    elif place == "slide":
        d["scenes"][0]["show"]["text"] = bad
    else:
        d["questions"][0][place] = bad
    found = M.check(Model(d), d)
    assert found.words() == [f"{'The lesson' if place in ('say', 'slide') else 'Question 1'}: this sum is wrong: 3 + 4 = 8."]


class Replies(Model):
    """The solver and the reviewer say exactly this."""
    def __init__(self, solver, reviewer):
        super().__init__()
        self.replies = {"A child": solver, "You che": reviewer}

    def complete(self, messages, json_mode=True):
        self.asked.append(messages)
        return json.dumps(self.replies[messages[0]["content"][:7]])


def test_what_the_checker_says_is_read_with_care():
    d = draft()
    answers = [{"question": str(n), "answer": str(q["correct"])} for n, q in enumerate(d["questions"], 1)]
    fake = Replies({"answers": answers}, {"problems": [{"question": "3", "problem": "Three."}]})
    assert M.check(fake, d).words() == ["Question 3: Three."]  # numbers may come as text
    assert "Look again." not in str(fake.asked[0]) and "Look again." in str(fake.asked[1])  # no hint for the one who answers
    answers[0]["problem"] = "Two are right."
    assert M.check(Replies({"answers": answers}, {"problems": []}), d).words() == ["Question 1: Two are right."]
    assert len(M.check(Replies({"answers": []}, {"problems": []}), d).questions) == 8
    with pytest.raises(M.Rejected, match="no list"):
        M.check(Replies({"answers": answers}, {}), d)


def test_the_best_of_three_drafts_is_kept(monkeypatch):
    drafts = [draft(remember=f"Draft {n}.") for n in (1, 2, 3)]
    answers = {n: 1 for n in range(1, 9)}
    found = [M.Findings(["a", "b"], {}, answers), M.Findings(["a"], {}, answers), M.Findings(questions={n: ["x"] for n in range(1, 9)})]
    monkeypatch.setattr(M, "check", lambda llm, d, level, about: found.pop(0))
    kept, _ = M.write(Model(*drafts), LearningLesson(skill="S01", topic="Kites", version=0))
    assert kept["remember"] == "Draft 2."


def test_a_question_the_checker_answers_differently_is_left_out(db_session, model):
    fake = model(wrong=(2,))
    row = made(db_session)
    rows = live(db_session)
    assert len(rows) == 8 and "Which is kite 2?" not in [p.content.get("prompt") for p in rows]
    assert all("ai_check" in P.approvals(db_session, p.code) for p in rows)
    assert len(row.draft["questions"]) == 7 and fake.kinds().count("You wri") == 1  # enough others: no second draft


def test_problems_go_back_to_the_writer_and_what_stays_is_shown_to_the_parent(client, db_session, model):
    fake = model(problems=[(None, "Kites are not alive."), (99, "Odd number."), (2, "Two is odd.")])
    made(db_session)
    assert fake.kinds().count("You wri") == 3
    again = fake.asked[3][-1]["content"]
    assert "Kites are not alive." in again and "Question 2: Two is odd." in again and "Which is kite 2?" in again  # it can see question 2
    page = client.get(f"{URL}/S01").text
    assert "The AI check did not pass this: " in page and "Kites are not alive." in page
    r = approve(client)
    assert r.status_code == 409 and "Nothing is in use yet" in r.text and "the lesson itself" in r.text and "Make it again" in r.text
    assert {p.status for p in live(db_session)} == {"draft"}  # questions without their lesson would lead nowhere
    assert not any("parent" in P.approvals(db_session, p.code) for p in live(db_session))


def test_a_draft_that_cannot_be_used_is_written_again_with_the_reason(db_session, model):
    fake = model("I am sorry", broken(correct=7), "<think>{hm}</think>```json\n" + json.dumps(draft()) + "\n```", draft())
    made(db_session)
    assert '"7 ÷ 2 = 3 remainder 1"' in fake.asked[0][0]["content"] and "never with a hyphen" in fake.asked[0][0]["content"]
    writes = [m for m in fake.asked if m[0]["content"].startswith("You write")]
    assert len(writes) == 3 and len(writes[0]) == 2
    assert "not one JSON object" in writes[1][-1]["content"] and '"correct" must be 1, 2 or 3' in writes[2][-1]["content"]


def test_three_useless_drafts_end_with_a_reason_the_parent_can_read(client, db_session, model):
    model("nothing")
    row = M.request(db_session, topic="Kites", kind="S")
    with pytest.raises(P.PackageError):
        M.run(db_session, row.id)
    assert row.status == "failed" and db_session.query(LearningPackage).count() == 0
    page = client.get(f"{URL}/S01").text
    assert "did not write a usable lesson in 3 tries" in page and "Try again" in page and "Approve and release" not in page


# --- a family topic -----------------------------------------------------------------------------------------------------

def test_a_family_topic_needs_someone_who_knows_it(client, db_session, model):
    fake = model()
    made(db_session, topic="Kites", kind="T")
    assert "belongs to the family" in fake.asked[0][0]["content"]
    assert "Who knows this topic well" in client.get(f"{URL}/T01").text
    r = approve(client, "T01")
    assert r.status_code == 409 and {p.status for p in live(db_session, "T01")} != {"released"}
    assert approve(client, "T01", checked_by="Grandma").status_code == 200
    assert all("elder" in P.approvals(db_session, p.code) and p.status == "released" for p in live(db_session, "T01"))


# --- MAKE-5: changes ------------------------------------------------------------------------------------------------------

def test_a_change_makes_a_new_version_and_removes_the_old_one(client, db_session, model, monkeypatch):
    model()
    made(db_session)
    old = {p.code for p in live(db_session)}
    monkeypatch.setattr(learning_lesson.make_lesson, "delay", lambda lesson_id: None)
    assert client.post(f"{URL}/S01/change", data={"note": "Easier please"}).status_code == 303
    page = client.get(f"{URL}/S01").text
    # The busy page used to carry a 5-second <meta http-equiv="refresh">, which is WCAG 2.2.1
    # failure F41: no way to stop it, on a page that runs for minutes to an hour, throwing away
    # focus and restarting a screen reader from the top each time. It now offers the SAME manual
    # control the 409 branch below already offered — asserted here in the same shape.
    assert "Waiting to start" in page and "Approve and release" not in page
    assert "http-equiv" not in page and f'href="{URL}/S01"' in page
    r = client.post(f"{URL}/S01/approve", data={"shown": P.pack_code(sorted(old)), "name": "A. Parent"})
    assert r.status_code == 409 and "new version is being made" in r.text
    r = client.post(f"{URL}/S01/change", data={"note": "Again"})
    # The property that mattered here — a refused form is not re-submitted, the operator is given a
    # link to the GET page instead — is the line above. The companion assertion that the BUSY page
    # carried `content="5;url=..."` is gone with the meta tag itself: both pages now offer the same
    # manual link (asserted at the top), so there is no auto-reload left on either to contrast.
    assert r.status_code == 409 and "http-equiv" not in r.text and f'href="{URL}/S01"' in r.text
    assert {p.code for p in live(db_session)} == old
    fake = model()  # the same words again: still a new version, with codes of its own
    M.run(db_session, M.latest(db_session, "S01").id)
    assert "asks for this change: Easier please" in fake.asked[0][1]["content"] and "Which is kite 1?" in fake.asked[0][1]["content"]
    new = {p.code for p in live(db_session)}
    assert len(new) == 9 and not new & old
    assert {db_session.get(LearningPackage, c).status for c in old} == {"revoked"}
    assert approve(client).status_code == 200
    r = client.post(f"{URL}/S01/change", data={"note": "Once more"})
    assert r.status_code == 409 and "in use" in r.text


def test_a_failed_change_leaves_the_version_before_ready_to_approve(client, db_session, model):
    made(db_session)
    M.change(db_session, "S01", "Easier")
    model(httpx.ConnectError("no"))
    with pytest.raises(httpx.ConnectError):
        M.run(db_session, M.latest(db_session, "S01").id)
    page = client.get(f"{URL}/S01").text
    assert "could not be reached" in page and "Approve and release" in page
    assert approve(client).status_code == 200
    assert client.post(f"{URL}/S01/retry").status_code == 409  # in use now
    assert "Could not be made" not in client.get(URL).text and "Try again" not in client.get(f"{URL}/S01").text


def test_only_a_lesson_made_here_can_be_changed(client, db_session):
    add(db_session, check("T01-F01", topic="Boats"))
    assert "Make it again" not in client.get(f"{URL}/T01").text
    assert client.post(f"{URL}/T01/change", data={"note": "x"}).status_code == 409
    assert client.get(f"{URL}/T09").status_code == client.get(f"{URL}/nonsense").status_code == client.get(f"{URL}/%00").status_code == 404


# --- MAKE-6: one approval ---------------------------------------------------------------------------------------------------

def test_what_came_after_the_page_was_opened_is_not_approved(client, db_session, model):
    made(db_session)
    shown = re.search(r'name="shown" value="(\w+)"', client.get(f"{URL}/S01").text)[1]
    late = add(db_session, check("S01-F77", topic="Kites"))
    r = client.post(f"{URL}/S01/approve", data={"shown": shown, "name": "A. Parent"})
    assert r.status_code == 409 and "has changed since you opened the page" in r.text
    assert not any(p.status == "released" for p in live(db_session)) and "parent" not in P.approvals(db_session, late)


def test_a_late_note_on_one_item_stops_the_whole_approval(client, db_session, model):
    made(db_session)
    shown = re.search(r'name="shown" value="(\w+)"', client.get(f"{URL}/S01").text)[1]
    last = live(db_session)[-1]
    last.previewed_at = None  # what a new AI note does
    db_session.commit()
    r = client.post(f"{URL}/S01/approve", data={"shown": shown, "name": "A. Parent"})
    assert r.status_code == 409 and not any("parent" in P.approvals(db_session, p.code) for p in live(db_session))


def test_an_item_seen_only_in_another_tab_is_not_approved_from_this_one(client, db_session, model):
    made(db_session)
    shown = re.search(r'name="shown" value="(\w+)"', client.get(f"{URL}/S01").text)[1]
    P.record_preview(db_session, add(db_session, check("S01-F77", topic="Kites")))
    assert client.post(f"{URL}/S01/approve", data={"shown": shown, "name": "A. Parent"}).status_code == 409
    assert {p.status for p in live(db_session)} == {"draft"}


def test_a_failure_half_way_through_the_approval_saves_nothing(client, db_session, model, monkeypatch):
    made(db_session)
    P.media_path(live(db_session)[5].content["media"][0]["sha256"]).unlink()
    r = approve(client)
    assert r.status_code == 409 and "missing or damaged" in r.text
    assert {p.status for p in live(db_session)} == {"draft"} and not any(P.approvals(db_session, p.code).get("parent") for p in live(db_session))


def test_what_children_use_is_never_hidden_by_a_later_version(client, db_session, model):
    made(db_session)
    assert approve(client).status_code == 200
    old = live(db_session)[1]
    late = add(db_session, old.content | {"hint": "Another hint."})
    assert {old.code, late} <= {p.code for p in live(db_session)}
    assert "partly in use" in client.get(URL).text


def failed(db, *places):
    """The AI check of these questions did not pass."""
    items = [{"code": live(db)[n].code, "verdict": "fix", "answer": None, "notes": "Odd."} for n in places]
    P.record_ai_check(db, json.dumps({"report": "ai-check-1", "checker": "m", "checked_on": K.today().isoformat(), "items": items}).encode())


def test_a_question_that_did_not_pass_is_left_out_if_enough_remain(client, db_session, model):
    made(db_session)
    failed(db_session, 1)
    r = approve(client)
    assert r.status_code == 200 and "Left out, because it has not passed a check: &#34;Which is kite 1?&#34;" in r.text
    assert [p.status for p in live(db_session)] == ["released", "draft"] + ["released"] * 7


def test_nothing_is_released_if_too_few_questions_remain(client, db_session, model):
    made(db_session)
    failed(db_session, 1, 2)
    assert approve(client).status_code == 409 and {p.status for p in live(db_session)} == {"draft"}


def test_approving_twice_does_no_harm(client, db_session, model):
    made(db_session)
    shown = re.search(r'name="shown" value="(\w+)"', client.get(f"{URL}/S01").text)[1]
    for _ in range(2):
        assert client.post(f"{URL}/S01/approve", data={"shown": shown, "name": "A. Parent"}).status_code == 200
    assert "Approve and release" not in client.get(f"{URL}/S01").text


def test_an_imported_lesson_uses_the_same_page(client, db_session):
    code = add(db_session, check("M03-F01"))
    page = client.get(f"{URL}/M03").text
    assert "Nobody has checked this yet" in page
    assert approve(client, "M03").status_code == 409  # no teacher and no AI check
    assert db_session.get(LearningPackage, code).status == "draft"
    P.approve_as_educator(db_session, [code], **TEACHER, reply=P.pack_code([code]))
    assert approve(client, "M03").status_code == 200 and db_session.get(LearningPackage, code).status == "released"


# --- when things stop --------------------------------------------------------------------------------------------------------

def test_a_number_that_came_to_nothing_can_be_used_by_an_import(db_session, model):
    row = M.request(db_session, topic="Boats", kind="T")
    with pytest.raises(P.PackageError, match="T01 is already called \"Boats\""):
        add(db_session, check("T01-F01", topic="Kites"))
    db_session.rollback()
    row.status = "failed"
    db_session.commit()
    add(db_session, check("T01-F01", topic="Kites"))
    assert db_session.query(LearningLesson).count() == 0


def test_trying_again_cannot_replace_an_import(client, db_session, model):
    M.request(db_session, topic="Kites", kind="S").status = "failed"
    db_session.commit()
    code = add(db_session, check("S01-F01", topic="Kites"))
    assert client.post(f"{URL}/S01/retry").status_code == 404 and db_session.get(LearningPackage, code).status == "draft"


@pytest.mark.parametrize("skill", [["S01"], {"a": 1}, None, 7])
def test_a_malformed_import_is_refused_in_words(client, db_session, skill):
    from test_learning_packages import bundle
    M.request(db_session, topic="Kites", kind="S")
    with pytest.raises(P.PackageError):
        P.import_bundle(db_session, bundle(check() | {"skill": skill}))


def test_the_second_of_two_decisions_sees_the_first(db_session, model, monkeypatch):
    made(db_session)
    M.change(db_session, "S01", "One").status = "failed"
    db_session.commit()
    real, first = M.latest, iter([M.latest(db_session, "S01")])
    db_session.add(LearningLesson(skill="S01", topic="Kites", version=2, status="queued", updated_at=K.now()))  # the first decision
    db_session.commit()
    monkeypatch.setattr(M, "latest", lambda db, skill: next(first, None) or real(db, skill))
    with pytest.raises(P.PackageError, match="cannot be started again"):
        M.retry(db_session, "S01")


def test_small_things_on_the_pages(client, db_session, model, clock):
    made(db_session)
    r = client.post(f"{URL}/S01/change", data={"note": "n" * 2001})
    assert r.status_code == 409 and "n" * 2001 in r.text  # what was typed is not lost
    M.change(db_session, "S01", "Easier")
    assert "Nothing has started yet" not in client.get(f"{URL}/S01").text
    clock.at += timedelta(minutes=3)
    assert "Nothing has started yet" in client.get(f"{URL}/S01").text
    clock.at += M.STALE
    page = client.get(f"{URL}/S01").text
    assert "Try again" in page and "Or change it" not in page and "Approve and release" in page
    assert approve(client, name="A.\x00 Parent").status_code == 200
    assert P.approvals(db_session, live(db_session)[0].code)["parent"].name == "A. Parent"
    assert "Stopped half way" not in client.get(URL).text and "Try again" not in client.get(f"{URL}/S01").text


def test_a_message_delivered_twice_makes_one_lesson(db_session, model):
    row = made(db_session)
    fake = model()
    M.run(db_session, row.id)
    M.run(db_session, 999)
    assert fake.asked == [] and len(live(db_session)) == 9


def test_a_run_that_was_cut_off_can_be_started_again(client, db_session, model, clock, monkeypatch):
    row = M.request(db_session, topic="Kites", kind="S")
    row.status = "working"
    db_session.commit()
    assert client.post(f"{URL}/S01/retry").status_code == 409
    clock.at += M.STALE + timedelta(seconds=1)
    assert "stopped half way" in client.get(f"{URL}/S01").text and "Stopped half way" in client.get(URL).text
    monkeypatch.setattr(learning_lesson.make_lesson, "delay", lambda lesson_id: M.run(db_session, lesson_id))
    assert client.post(f"{URL}/S01/retry").status_code == 303
    assert row.status == "ready"
    assert client.post(f"{URL}/S01/retry").status_code == 409


def test_a_run_that_was_replaced_writes_nothing_more(db_session, model, clock, monkeypatch):
    row = M.request(db_session, topic="Kites", kind="S")
    real = M.bundle

    def slow(*args):  # while the first run films, the parent starts it again, and that run is still working
        clock.at += M.STALE + timedelta(seconds=1)
        M.retry(db_session, "S01")
        db_session.query(LearningLesson).update({"status": "working", "run": 2})
        db_session.commit()
        return real(*args)

    monkeypatch.setattr(M, "bundle", slow)
    M.run(db_session, row.id)
    assert (row.status, row.run) == ("working", 2) and db_session.query(LearningPackage).count() == 0


def test_a_lesson_is_not_changed_for_ever(db_session, model):
    made(db_session)
    for n in range(1, M.MAX_VERSIONS + 1):
        M.run(db_session, M.change(db_session, "S01", "Again").id)
        assert f"S01-F{n * M.PER_VERSION + 1:02}" in [p.family for p in live(db_session)]
    with pytest.raises(P.PackageError, match="changed many times"):
        M.change(db_session, "S01", "Again")


@pytest.mark.parametrize("step", ["record_ai_check", "revoke"])
def test_a_failure_at_the_very_end_leaves_the_version_before(client, db_session, model, monkeypatch, step):
    made(db_session)
    old = {p.code for p in live(db_session)}
    M.change(db_session, "S01", "Easier")
    with monkeypatch.context() as m, pytest.raises(RuntimeError):
        m.setattr(P, step, lambda *a, **k: (_ for _ in ()).throw(RuntimeError("cut")))
        M.run(db_session, M.latest(db_session, "S01").id)
    assert {p.code for p in live(db_session)} == old and M.latest(db_session, "S01").status == "failed"
    assert approve(client).status_code == 200


def test_a_version_put_in_use_meanwhile_is_not_replaced(client, db_session, model):
    made(db_session)
    M.change(db_session, "S01", "Easier")
    for p in live(db_session):
        P.record_preview(db_session, p.code)
        P.approve_as_parent(db_session, p.code, name="A. Parent")
        P.release(db_session, p.code)
    with pytest.raises(P.PackageError, match="in use now"):
        M.run(db_session, M.latest(db_session, "S01").id)
    assert len(live(db_session)) == 9 and {p.status for p in live(db_session)} == {"released"}


def test_two_requests_at_once_get_two_numbers(db_session, monkeypatch):
    real, taken = M._add, iter([True])

    def add_late(db, topic, kind, brief, *more):
        if next(taken, False):  # the number was free when it was looked up, and another request took it
            real(db, "Boats", kind, "", *more)
            db.add(LearningLesson(skill="S01", topic=topic, version=0, status="queued", updated_at=K.now()))
            db.commit()
        return real(db, topic, kind, brief, *more)

    monkeypatch.setattr(M, "_add", add_late)
    assert M.request(db_session, topic="Kites", kind="S").skill == "S02"


def test_characters_a_database_refuses_never_reach_it(client, db_session, model):
    row = M.request(db_session, topic="Ki\x00tes", kind="S", brief="wi\x00nd")
    assert (row.topic, row.brief) == ("Kites", "wind")
    fake = model(problems=[(1, "bad \x00 \ud83e key")])
    M.run(db_session, row.id)
    text = json.dumps([p.content for p in live(db_session)] + [row.draft], ensure_ascii=False)
    assert row.status == "ready" and not re.search(r"[\x00\ud800-\udfff]", text) and len(fake.asked) == 3
    assert M._tidy({"a": ["x\x00\ud83e", 1, None]}) == {"a": ["x", 1, None]}


def test_no_worker_is_said_at_once(client, db_session, monkeypatch):
    def down(lesson_id):
        raise ConnectionError
    monkeypatch.setattr(learning_lesson.make_lesson, "delay", down)
    client.post(URL, data={"topic": "Kites", "kind": "S"})
    assert "background worker could not be reached" in client.get(f"{URL}/S01").text


def test_a_time_limit_ends_the_run_and_is_not_swallowed(db_session, model):
    model(SoftTimeLimitExceeded())
    row = M.request(db_session, topic="Kites", kind="S")
    with pytest.raises(SoftTimeLimitExceeded):
        M.run(db_session, row.id)
    assert row.status == "failed" and "took too long" in row.error


@pytest.mark.parametrize("error, words", [
    (httpx.HTTPStatusError("x", request=httpx.Request("POST", "https://x"), response=httpx.Response(401)), "refused the key"),
    (httpx.HTTPStatusError("x", request=httpx.Request("POST", "https://x"), response=httpx.Response(404)), "does not have this model"),
    (httpx.HTTPStatusError("x", request=httpx.Request("POST", "https://x"), response=httpx.Response(500)), "error 500"),
    (httpx.ConnectError("x"), "start Ollama"), (httpx.ReadTimeout("x"), "too long to answer"), (KeyError("secret-detail"), "unexpected"), (V.FontMissing("Rebuild the app"), "Rebuild the app"),
])
def test_errors_are_told_in_plain_words(error, words):
    assert words in M.explain(error) and "secret-detail" not in M.explain(error)


def test_the_task_runs_where_a_worker_listens(monkeypatch, db_session, model):
    from worker.celery_app import celery_app
    assert celery_app.conf.task_routes[learning_lesson.make_lesson.name] == {"queue": "learning"}
    assert learning_lesson.make_lesson.soft_time_limit < learning_lesson.make_lesson.time_limit < M.STALE.total_seconds()
    row = M.request(db_session, topic="Kites", kind="S")
    monkeypatch.setattr(learning_lesson, "SessionLocal", lambda: db_session)
    learning_lesson.make_lesson(row.id)
    assert db_session.query(LearningLesson).one().status == "ready"


# --- the film ----------------------------------------------------------------------------------------------------------------

def test_things_appear_when_the_voice_names_them():
    show = {"kind": "steps", "items": [{"text": "Egg"}, {"text": "The caterpillar"}, {"text": "Butterfly"}]}
    words = [("First", 0.0), ("egg,", 0.5), ("then", 1.0), ("caterpillar", 2.0), ("and", 3.0), ("wings", 4.0)]
    assert V.appear_at(show, words, 6.0) == [0.0, 2.0, 4.0]  # the last is never named: evenly spread
    assert V.captions("One two. Three!", [("One", 0.0), ("two", 0.4), ("Three", 1.0)], 2.0) == [(0.0, "One two."), (1.0, "Three!")]
    for text, said in {"12 − 5 = 7, a well-known sum: 2 × 3": "12 minus 5 equals 7, a well-known sum: 2 times 3", "3+4−5": "3 plus 4 minus 5",
                       "1,000 − 500": "1,000 minus 500", "₹50 − ₹20": "₹50 minus ₹20", "10 cm − 3 cm": "10 cm minus 3 cm", "3 x 4": "3 times 4",
                       "10 / 2": "10 divided by 2", "1/2 of 6": "1/2 of 6"}.items():
        assert V.spoken(text) == said


def test_a_hyphen_between_numbers_is_a_sum_or_goes_back_to_the_writer():
    def read(text):
        return M._string(text, "x", 300)
    assert read("So 12-5 = 7 and 3+4 - 5=2.") == "So 12 − 5 = 7 and 3+4 − 5=2." and read("12 — 5 = 7") == "12 − 5 = 7" and read("1,000 - 500 = 500") == "1,000 − 500 = 500"
    for fine in ("A well-known 3-legged stool", "Ages 7 to 9", "Kites - a story", "12 − 5"):
        assert read(fine) == fine
    for unclear in ("What is 12-5?", "Ages 7-9", "1000 – 50 is 950", "2024-25", "8:30-9:30", "10 cm - 3 cm", "₹50 - ₹20", "1-1.5 litres", "2026-12-30", "12 apples - 5 apples = 7 apples",
                    "5½ - 2 = 3½", "10 - (3 + 2) = 5", "What is 10 - (3 + 2)?", "In 1969 – 57 years ago", "12 - ? = 5",
                    "What is (10 + 2) - 5?", "What is ½ - ¼?", "½-¼", "(10+2)-5", "12-? = 5", "12 apples - 5 apples is 7 apples", "9—4", "At 8:30 we eat - then we play"):
        with pytest.raises(M.Rejected, match="write − for minus.*For a pause write a comma"):
            read(unclear)


def test_captions_stay_short_and_keep_every_word():
    say = "Dr. Rao says " + "that kites go up and down " * 12 + "today. Really!"
    words = [("Ten", 0.0), ("is", 1.0), ("10", 2.0), ("divided", 3.0), ("by", 4.0), ("1", 5.0), ("End", 6.0)]
    assert V.captions("Ten is 10 / 1. End.", words, 9.0) == [(0.0, "Ten is 10 ÷ 1."), (6.0, "End.")]
    parts = [text for _, text in V.captions(say, [], 10.0)]
    assert " ".join(parts) == say and max(map(len, parts)) <= V.CAPTION and parts[0].startswith("Dr. Rao says") and parts[-1] == "Really!"


def test_every_accepted_letter_can_be_drawn():
    from PIL import ImageFont
    font = ImageFont.truetype(str(V._FONTS / "andika/Andika-Bold.ttf"), 40)
    box = bytes(font.getmask("\uffff"))
    accepted = [chr(c) for c in range(33, 0x2100) if M._READABLE.fullmatch(chr(c))]
    assert len(accepted) > 200 and [c for c in accepted if bytes(font.getmask(c)) == box] == []


@pytest.mark.parametrize("value, drawn", [("🦋", "🦋"), ("☀️", "☀"), ("A", None), ("🦋🦋", None), ("", None), (None, None), (7, None)])
def test_only_a_single_drawing_is_used(value, drawn):
    assert V.one_emoji(value) == drawn


def test_a_film_with_every_kind_of_slide_is_really_made(tmp_path, monkeypatch):
    # This one drops every patch on purpose — drawing a real film IS its subject — so conftest's
    # point-of-use font skip goes with them. It needs the fonts by nature, so it says so itself.
    if not V.fonts_available():
        pytest.skip("this test draws a real film, and the lesson fonts are not installed")
    monkeypatch.undo()
    voice = tmp_path / "v.mp3"
    subprocess.run(["ffmpeg", "-y", "-loglevel", "error", "-f", "lavfi", "-i", "sine=frequency=300:duration=0.5", str(voice)], check=True)
    items = [{"emoji": "🥚", "text": "Egg"}, {"emoji": None, "text": "A longer label with words"}]
    shows = [{"kind": "big", "text": "Kites", "emoji": "🪁"}, {"kind": "points", "items": items}, {"kind": "steps", "items": items},
             {"kind": "count", "emoji": "🍎", "groups": [3, 10]}, {"kind": "tens", "numbers": [23, 7], "sign": "−"}]
    out = V.make([{"say": "One. Two.", "show": s} for s in shows], "Kites", lambda text: voice, tmp_path / "film.mp4")
    probe = json.loads(subprocess.run(["ffprobe", "-v", "error", "-show_streams", "-show_format", "-of", "json", str(out)],
                                      capture_output=True, check=True).stdout)
    assert [s["codec_name"] for s in probe["streams"]] == ["h264", "aac"] and 8 < float(probe["format"]["duration"]) < 10
    assert P.media_type(out.read_bytes()) == "video/mp4" and [f.name for f in tmp_path.glob("*.part.mp4")] == []
    with pytest.raises(RuntimeError, match="could not be read"):
        V.make([{"say": "x", "show": shows[0]}], "K", lambda text: tmp_path / "missing.mp3", tmp_path / "bad.mp4")
    assert not (tmp_path / "bad.mp4").exists()


def test_the_child_app_cannot_load_the_maker():
    import sys
    code = "import sys, api.child_app; print([m for m in sys.modules if 'make_lesson' in m or 'lesson_video' in m or 'engine.generation' in m])"
    assert subprocess.run([sys.executable, "-c", code], capture_output=True, text=True, check=True).stdout.strip() == "[]"
