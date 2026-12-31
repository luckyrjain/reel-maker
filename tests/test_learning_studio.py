"""Courses with chapters and levels, and lessons that come by themselves (COURSE-1 to COURSE-7). The AI model is a stand-in and
every subject is invented."""
# ruff: noqa: F811  (fixtures imported from the other learning tests)
import json
from datetime import timedelta
from types import SimpleNamespace

import httpx
import pytest
from celery.exceptions import SoftTimeLimitExceeded
from sqlalchemy import create_engine
from sqlalchemy.exc import InterfaceError, OperationalError
from sqlalchemy.orm import sessionmaker
from sqlalchemy.pool import StaticPool

from api.models import Base, LearningChapter, LearningChild, LearningCourse, LearningLesson, LearningPackage, LearningStudio
from engine.learning import backup as B
from engine.learning import clock as K
from engine.learning import courses as C
from engine.learning import evidence as E
from engine.learning import lesson_video as V
from engine.learning import make_lesson as M
from engine.learning import packages as P
from engine.learning import play, studio
from engine.learning import suggestions as S
from test_child_app import clock, device, offered  # noqa: F401
from test_learning_make import URL, Model, approve, draft, live, made, question  # noqa: F401
from test_learning_make import studio as voice_and_film  # noqa: F401
from test_learning_packages import _media_dir, client  # noqa: F401


class Planner(Model):
    """Plans two chapters for each course and level, and writes a lesson for each."""
    plans = None

    def complete(self, messages, json_mode=True):
        if messages[0]["content"].startswith("You write"):  # no two lessons ask the same
            reply, topic = super().complete(messages, json_mode), messages[1]["content"].split("\n")[0].removeprefix("The topic: ")
            try:
                data = json.loads(reply)
            except ValueError:
                return reply
            return json.dumps(data | {"questions": [q | {"prompt": f"{topic}: {q['prompt']}"} for q in data["questions"]]})
        if messages[0]["content"].startswith("A child"):
            asked = [q | {"prompt": q["prompt"].partition(": ")[2]} for q in json.loads(messages[2]["content"])]
            return super().complete([*messages[:2], messages[2] | {"content": json.dumps(asked)}], json_mode)
        if not messages[0]["content"].startswith("You plan"):
            return super().complete(messages, json_mode)
        self.asked.append(messages)
        if self.plans is not None:
            return self.plans.pop(0) if len(self.plans) > 1 else self.plans[0]
        name = messages[1]["content"].split("\n")[0].removeprefix("The subject: ")
        level = 2 if "ages 9 to 11" in messages[0]["content"] or "aged 9 to 11" in messages[0]["content"] else 1
        return json.dumps({"chapters": [{"title": f"{name} {level} {part}", "teaches": f"About {part}."} for part in ("first", "second")]})


@pytest.fixture()
def model(monkeypatch):
    def use(*drafts, plans=None, **behaviour):
        fake = Planner(*drafts, **behaviour)
        fake.plans = plans
        for module in (M, studio):
            monkeypatch.setattr(module, "get_enrichment_provider", lambda: fake)
        return fake
    use()
    return use


@pytest.fixture()
def few(monkeypatch):
    """Two areas with three subjects instead of all of them."""
    monkeypatch.setattr(S, "AREAS", (S.Area("Sky", "", "", (("Kites", "Wind."), ("Clouds", "Rain."))), S.Area("Sea", "", "", (("Boats", "Float."),))))


def course(db, name):
    return db.query(LearningCourse).filter(LearningCourse.name == name).one()


def titles(db, name):
    return [(c.level, c.position, c.title) for c in C.chapters(db, course(db, name).id)]


def steps(db, n):
    return [studio.work(db) for _ in range(n)]


# --- the parent's one press, and what follows from it ---------------------------------------------------

def test_one_press_plans_and_makes_lessons_until_enough_wait(client, db_session, model, few):
    assert studio.work(db_session) is None  # nothing happens before the parent starts it
    assert "Lessons that come by themselves" in client.get(URL).text
    assert client.post("/api/learning/studio", data={"on": "true", "stock": "5"}).status_code in (200, 303)
    assert [c.name for c in db_session.query(LearningCourse)] == ["Kites", "Clouds", "Boats"]
    done = steps(db_session, 12)
    assert done.count("made") == 5 and done.count("planned") == 3 and done[-1] is None
    assert len(studio.waiting(db_session)) == 5 and not db_session.query(LearningPackage).filter(LearningPackage.status != "draft").count()
    # The areas take turns, and in each the chapters come in order.
    made_titles = [r.topic for r in db_session.query(LearningLesson).order_by(LearningLesson.id)]
    assert made_titles[:4] == ["Kites 1 first", "Boats 1 first", "Kites 1 second", "Boats 1 second"]
    page = client.get(URL).text
    assert "5 lessons wait for you" in page and "5 wait for you" in page and "Kites 1 first" in page and "Level 1, ages 7 to 9" in page


def test_after_an_approval_the_page_leads_to_the_next_one_and_one_more_is_made(client, db_session, model, few):
    studio.start(db_session, 5)
    steps(db_session, 10)
    first, second, *_ = studio.waiting(db_session)
    page = approve(client, first).text
    assert "In use now" in page and f'href="{URL}/{second}"' in page and "(4 left)" in page
    assert steps(db_session, 2)[0] == "made" and len(studio.waiting(db_session)) == 5
    assert "Chapter 1 of “Kites”, level 1" in client.get(f"{URL}/{first}").text


def test_stop_and_a_wrong_number(client, db_session, model, few):
    assert client.post("/api/learning/studio", data={"on": "true", "stock": "7"}).status_code == 422
    studio.start(db_session, 5)
    client.post("/api/learning/studio", data={})
    assert studio.work(db_session) is None and db_session.query(LearningCourse).count() == 3
    studio.start(db_session, 10)
    assert db_session.query(LearningCourse).count() == 3 and db_session.query(LearningStudio).one().stock == 10


def test_every_suggested_subject_becomes_a_course(db_session, model):
    studio.start(db_session, 50)
    assert db_session.query(LearningCourse).count() == sum(len(a.topics) for a in S.AREAS)


def test_a_lesson_that_is_there_already_is_the_first_chapter(client, db_session, model, few):
    made(db_session, topic="kites")
    fake = model()
    studio.start(db_session, 5)
    assert titles(db_session, "Kites") == [(1, 1, "Kites")]
    steps(db_session, 9)
    assert "Earlier chapters: Kites" in next(m for m in fake.asked if "The subject: Kites" in m[1]["content"])[1]["content"]
    assert titles(db_session, "Kites") == [(1, 1, "Kites"), (1, 2, "Kites 1 first"), (1, 3, "Kites 1 second")]


def test_a_course_of_the_parents_own_comes_first(client, db_session, model, few):
    studio.start(db_session, 5)
    page = client.post("/api/learning/courses", data={"topic": "Trains", "kind": "S", "brief": "Steam."}).text
    assert "Added the course" in page and "Your own" in page
    steps(db_session, 2)
    assert db_session.query(LearningLesson).one().topic == "Trains 1 first"
    again = client.post("/api/learning/courses", data={"topic": "trains", "kind": "S"})
    assert again.status_code == 422 and "already a course" in again.text
    family = client.post("/api/learning/courses", data={"topic": "Our recipes", "kind": "T"})
    assert family.status_code == 422 and "one by one" in family.text and db_session.query(LearningCourse).count() == 4
    assert client.post("/api/learning/courses", data={"kind": "S", "topic": "\u092a\u0924\u0902\u0917"}).status_code == 422


def test_a_course_can_be_left_out(client, db_session, model, few):
    studio.start(db_session, 50)
    kites = course(db_session, "Kites")
    client.post(f"/api/learning/courses/{kites.id}/active", data={})
    steps(db_session, 12)
    assert not titles(db_session, "Kites") and db_session.query(LearningLesson).count() == 4
    client.post(f"/api/learning/courses/{kites.id}/active", data={"on": "true"})
    assert steps(db_session, 3) == ["planned", "made", "made"]
    assert client.post("/api/learning/courses/99/active").status_code == 404


def test_a_lesson_the_parent_does_not_want(client, db_session, model, few):
    studio.start(db_session, 5)
    steps(db_session, 10)
    first, second, *_ = studio.waiting(db_session)
    r = client.post(f"{URL}/{first}/skip", follow_redirects=False)
    assert r.headers["location"] == f"{URL}/{second}" and not live(db_session, first)
    steps(db_session, 5)
    assert [x.topic for x in db_session.query(LearningLesson)].count("Kites 1 first") == 1 and "skipped" in client.get(URL).text
    approve(client, second)
    assert client.post(f"{URL}/{second}/skip").status_code == 409
    M.change(db_session, studio.waiting(db_session)[0], "Shorter.")
    busy = db_session.query(LearningLesson).order_by(LearningLesson.id.desc()).first()
    assert client.post(f"{URL}/{busy.skill}/skip").status_code == 409 and live(db_session, busy.skill)


# --- plans ------------------------------------------------------------------------------------------------

def test_a_bad_plan_is_asked_for_again_and_never_blocks_the_rest(db_session, model, few):
    good = json.dumps({"chapters": [{"title": "Why kites fly", "teaches": "Wind."}]})
    fake = model(plans=["no json", json.dumps({"chapters": []}), good])
    studio.start(db_session, 5)
    assert studio.work(db_session) == "planned" and titles(db_session, "Kites") == [(1, 1, "Why kites fly")]
    assert "could not be used" in fake.asked[1][-1]["content"]
    model(plans=[json.dumps({"chapters": [{"title": "Why kites fly", "teaches": "The same title."}]})])
    steps(db_session, 2)
    assert titles(db_session, "Boats") == [(1, 1, "Boats")]  # the subject itself


@pytest.mark.parametrize("chapters", [
    None, [], ["x"], [{"title": "A"}], [{"title": "", "teaches": "x"}], [{"title": "A" * 61, "teaches": "x"}], [{"title": "A", "teaches": "x" * 1001}],
    [{"title": "A", "teaches": "x"}] * 2, [{"title": "KITES", "teaches": "x"}], [{"title": f"A{n}", "teaches": "x"} for n in range(7)],
    [{"title": "\u092a\u0924\u0902\u0917", "teaches": "x"}]])
def test_plans_that_are_refused(chapters):
    with pytest.raises(M.Rejected):
        studio._read_plan({"chapters": chapters}, {"kites"}, False)


# --- levels -------------------------------------------------------------------------------------------------

def test_the_next_level_is_made_once_a_child_understands_this_one(client, db_session, model, few, monkeypatch):
    fake = model()
    studio.start(db_session, 50)
    steps(db_session, 12)
    known, other = set(), set()
    monkeypatch.setattr(studio, "_understood", lambda db: [known, other])
    assert studio.work(db_session) is None  # all of level 1 waits
    kites = [c.skill for c in C.chapters(db_session, course(db_session, "Kites").id)]
    for skill in kites:
        approve(client, skill)
    known.add(kites[0])
    other.add(kites[1])  # two children who know one half each are not ready
    assert studio.work(db_session) is None
    late = C.chapters(db_session, course(db_session, "Kites").id)[1]
    db_session.query(LearningPackage).filter(LearningPackage.skill == kites[1]).update({"status": "draft"})
    known.add(kites[1])
    assert studio.work(db_session) is None and late.skill == kites[1]  # one of its chapters still waits for the parent
    db_session.query(LearningPackage).filter(LearningPackage.skill == kites[1]).update({"status": "released"})
    assert steps(db_session, 4) == ["planned", "made", "made", None]
    assert titles(db_session, "Kites")[2:] == [(2, 1, "Kites 2 first"), (2, 2, "Kites 2 second")]
    lesson = db_session.query(LearningLesson).filter(LearningLesson.topic == "Kites 2 second").one()
    assert lesson.level == 2 and "Kites 1 first; Kites 1 second; Kites 2 first" in lesson.brief
    writer, solver, reviewer = [m[0]["content"] for m in fake.asked[-3:]]
    assert all("aged 9 to 11" in t and "7 to 9 in" not in t for t in (writer, solver, reviewer)) and "Go deeper" in writer
    changed = M.change(db_session, lesson.skill, "Shorter.")
    assert changed.level == 2


def test_nothing_goes_beyond_the_last_level(db_session, model, few, monkeypatch):
    studio.start(db_session, 5)
    for c in db_session.query(LearningCourse):
        c.planned_level = 3
    db_session.commit()
    assert studio.next_step(db_session) is None


def test_what_a_child_understands_is_read_from_the_answers(db_session, monkeypatch):
    db_session.add(LearningChild(alias="Asha", status="active", band_confirmed_on=K.today()))
    db_session.commit()
    skills = {"S01": E.Skill("S01", independent_at=K.now()), "S02": E.Skill("S02", taught=True), "S03": E.Skill("S03", taught=True),
              "S04": E.Skill("S04", taught=True)}
    monkeypatch.setattr(play, "plan", lambda db, child: SimpleNamespace(
        skills=skills, gaps={"S03": "Needs new questions", "S04": "Needs new questions"}, offers=[SimpleNamespace(package=SimpleNamespace(skill="S04"))]))
    monkeypatch.setattr(studio, "_more_will_come", lambda db, skill: skill == "S03")
    assert studio._understood(db_session) == [{"S01", "S04"}]  # used-up questions show nothing while new ones are made (MAKE-9)


# --- what a child may open ----------------------------------------------------------------------------------

def closed(skills, left=lambda skill, role: ["a question"]):
    where = {"S01": (1, 1, 1), "S02": (1, 1, 2), "S03": (1, 2, 1), "S04": (2, 1, 1)}
    all_of = {s: skills.get(s, E.Skill(s)) for s in where}
    return C.closed(where, set(where) | {"M01"}, all_of, left)


def test_chapters_open_in_order_and_a_level_after_the_one_before_is_remembered():
    now = K.now()
    understood, kept = {"shown": True, "taught": True, "independent_at": now}, {"applied_at": now, "retained_at": now}
    assert closed({}) == {"S02", "S03"}
    assert closed({"S01": E.Skill("S01", **understood)}) == {"S03"}
    both = {s: E.Skill(s, **understood) for s in ("S01", "S02")}
    assert closed(both) == {"S03"}
    assert closed({s: E.Skill(s, **understood, **kept) for s in both}) == set()
    applied = {s: E.Skill(s, **understood, applied_at=now) for s in both}
    assert closed(applied) == {"S03"} and closed(applied, lambda skill, role: ["x"] if role != "DELAYED" else []) == set()
    assert closed({"S03": E.Skill("S03", shown=True)}) == {"S02"}  # what was started stays open


def test_a_chapter_without_questions_left_does_not_close_the_rest_for_good():
    stuck = {"S01": E.Skill("S01", shown=True, taught=True)}
    assert closed(stuck, lambda skill, role: [] if role else ["a lesson"]) == {"S03"}
    only_questions = lambda skill, role: ["a question"] if role else []  # noqa: E731  the parent stopped the videos
    assert closed({}, only_questions) == set()


def test_a_child_is_offered_the_first_chapter_only(client, db_session, model, few, device):
    studio.start(db_session, 5)
    steps(db_session, 10)
    asha = device("Asha")
    for skill in studio.waiting(db_session):
        approve(client, skill)
    child = db_session.query(LearningChild).one()
    names = [play.name_of(o.package) for o in play.plan(db_session, child).offers]
    assert names == ["Kites 1 first", "Boats 1 first", "Clouds 1 first"]
    assert offered(asha)


# --- when something goes wrong ----------------------------------------------------------------------------

def test_without_the_ai_service_it_pauses_and_carries_on_by_itself(client, db_session, model, few, clock):
    model(httpx.ConnectError("no"))
    studio.start(db_session, 5)
    assert steps(db_session, 7) == ["planned", "failed", "planned", "failed", "planned", "failed", None]
    row = db_session.query(LearningStudio).one()
    assert row.on and row.failures == 3 and "could not be reached" in row.error and studio.work(db_session) is None
    page = client.get(URL).text
    assert "Pausing." in page and "could not be reached" in page
    model()
    clock.tick(hours=7)
    assert studio.work(db_session) is None  # every subject here has failed once, and gets another try after a day
    clock.tick(hours=20)
    steps(db_session, 9)
    db_session.expire_all()
    assert row.failures == 0 and row.error is None
    assert len(studio.waiting(db_session)) == 5


def test_a_lesson_that_cannot_be_approved_is_not_shown_to_the_parent(client, db_session, model, few, clock):
    model(problems=[(None, "Kites are not alive.")])
    studio.start(db_session, 5)
    assert steps(db_session, 2) == ["planned", "failed"]
    skill = db_session.query(LearningLesson).one().skill
    assert studio.waiting(db_session) == [] and "Kites are not alive" in client.get(f"{URL}/{skill}").text
    model()
    clock.tick(hours=25)
    assert studio.work(db_session) == "made" and studio.waiting(db_session) == [skill] and len(live(db_session, skill)) == 9


def test_a_chapter_gets_three_tries_and_then_the_course_goes_on(db_session, model, few, clock):
    studio.start(db_session, 5)
    only_kites(db_session)
    model("no json")
    for _ in range(5):
        studio.work(db_session)
        clock.tick(hours=25)
    runs = {r.topic: r.run for r in db_session.query(LearningLesson)}
    assert runs == {"Kites 1 first": 3, "Kites 1 second": 1}


def test_two_workers_do_not_work_at_the_same_time_and_a_dead_one_is_replaced(db_session, model, few, clock, monkeypatch):
    studio.start(db_session, 5)
    db_session.query(LearningStudio).update({"busy_until": K.now() + studio.BUSY})
    db_session.commit()
    assert studio.work(db_session) is None
    clock.tick(hours=2)
    assert studio.work(db_session) == "planned"
    row = db_session.query(LearningStudio).one()
    assert row.busy_until is None and row.failures == 1 and "interrupted" in row.error
    monkeypatch.setattr(studio, "_step", lambda db: (None, None))
    for _ in range(2):
        db_session.query(LearningStudio).update({"busy_until": K.now() + studio.BUSY})
        db_session.commit()
        clock.tick(hours=2)
        studio.work(db_session)
    assert row.failures == 3 and K.aware(row.wait_until) > K.now()  # always killed: it pauses


def test_a_step_that_is_stopped_frees_the_studio(db_session, model, few, monkeypatch):
    studio.start(db_session, 5)
    for error in (SoftTimeLimitExceeded(), RuntimeError("secret detail")):
        monkeypatch.setattr(studio, "_step", lambda db, e=error: (_ for _ in ()).throw(e))
        assert studio.work(db_session) == "failed"
    row = db_session.query(LearningStudio).one()
    assert row.busy_until is None and row.failures == 2 and "secret" not in row.error
    monkeypatch.setattr(studio, "_step", lambda db: (_ for _ in ()).throw(SystemExit()))
    with pytest.raises(SystemExit):
        studio.work(db_session)
    db_session.expire_all()
    assert row.busy_until is None


def test_a_lesson_with_the_same_name_made_meanwhile_is_used(db_session, model, few):
    studio.start(db_session, 5)
    studio.work(db_session)
    mine = made(db_session, topic="Kites 1 first")
    assert studio.work(db_session) == "planned"
    assert C.chapters(db_session, course(db_session, "Kites").id)[0].skill == mine.skill
    assert studio.work(db_session) == "planned"
    made(db_session, topic="Boats 1 first", kind="T")  # a family topic needs someone who knows it: never part of a course
    steps(db_session, 1)
    assert C.chapters(db_session, course(db_session, "Boats").id)[0].skipped


def day(db, clock, n):
    """n steps of the beat task, and then the next day."""
    for _ in range(n):
        studio.work(db)
        clock.tick(minutes=2)
    clock.tick(hours=25)


def only_kites(db):
    for name in ("Clouds", "Boats"):
        course(db, name).active = False
    db.commit()


def test_a_long_outage_uses_up_no_tries(db_session, model, few, clock):
    studio.start(db_session, 5)
    only_kites(db_session)
    model(httpx.ConnectError("no"))
    for _ in range(12):
        studio.work(db_session)
        clock.tick(hours=25)
    model()
    assert "made" in steps(db_session, 3)


def test_three_failures_in_a_row_give_a_pause_although_more_could_be_tried(db_session, model, few, clock):
    model(httpx.ConnectError("no"))
    studio.start(db_session, 5)
    studio.add_course(db_session, "Trains", "")
    assert steps(db_session, 8) == ["planned", "failed"] * 3 + [None] * 2 and studio.next_step(db_session) is not None
    model()
    studio.start(db_session, 5)  # the parent repaired it and pressed Save: everything is tried again now
    assert studio.work(db_session) == "made" and db_session.query(LearningLesson).filter(LearningLesson.status == "ready").one().topic == "Trains 1 first"


@pytest.mark.parametrize("error, outage", [
    (httpx.ConnectError("no"), True), (httpx.ReadTimeout("slow"), True), (ConnectionResetError(), True), (TimeoutError(), True), (OSError(28, "disk full"), True),
    (OperationalError("x", {}, Exception()), True), (InterfaceError("x", {}, Exception()), True), (type("NoAudio", (Exception,), {"__module__": "edge_tts.exceptions"})(), True),
    (type("ClientError", (Exception,), {"__module__": "aiohttp.client"})(), True),
    (V.FontMissing("no fonts"), True), (P.PackageError("no usable lesson"), False), (RuntimeError("film"), False), (SoftTimeLimitExceeded(), False),
    *[(httpx.HTTPStatusError("x", request=httpx.Request("POST", "https://ai"), response=httpx.Response(code)), code not in (400, 413, 422))
      for code in (400, 401, 403, 404, 413, 422, 429, 500, 503)]])
def test_what_counts_as_an_outage(error, outage):
    assert studio._is_outage(error) is outage


def test_save_tries_a_subject_again_whose_plan_failed(db_session, model, few):
    studio.start(db_session, 5)
    only_kites(db_session)
    with pytest.MonkeyPatch.context() as m:
        m.setattr(studio, "plan", lambda *a: (_ for _ in ()).throw(httpx.ConnectError("no")))
        assert steps(db_session, 2) == ["failed", None]
    studio.start(db_session, 5)
    assert studio.work(db_session) == "planned"


def test_a_worker_that_is_killed_does_not_hold_up_the_rest(db_session, model, few, monkeypatch, clock):
    class Killed(BaseException):
        pass

    studio.start(db_session, 5)
    studio.work(db_session)
    chapter = C.chapters(db_session)[0]

    def die(db, lesson_id, usable):
        db.query(LearningLesson).filter(LearningLesson.id == lesson_id).update({"status": "working"})
        db.commit()
        raise Killed

    monkeypatch.setattr(M, "run", die)
    with pytest.raises(Killed):
        studio._step(db_session)
    clock.tick(hours=2)
    what, other, _ = studio.next_step(db_session)
    assert (what, other.name) == ("plan", "Clouds") and chapter.next_try is not None
    clock.tick(hours=25)
    with pytest.raises(Killed):
        studio._step(db_session)
    assert chapter.tries == 1
    clock.tick(hours=25)
    with pytest.raises(Killed):
        studio._step(db_session)
    clock.tick(hours=25)
    assert studio._step(db_session) == ("given up", None) and chapter.tries == 3  # killed three times, and not run a fourth time
    assert studio.next_step(db_session)[2].title == "Kites 1 second" and studio.state(db_session).of(chapter) == "given up"


@pytest.mark.parametrize("error, end", [(httpx.ReadTimeout("slow"), ("given up", "waiting")), (httpx.ConnectError("no"), ("failed", "planned"))])
def test_a_chapter_the_model_is_too_slow_for_does_not_hold_its_course_for_good(db_session, model, few, clock, monkeypatch, error, end):
    studio.start(db_session, 50)
    real = M.write

    def write(llm, row, tell, *rest):
        if row.topic == "Kites 1 first":
            raise error
        return real(llm, row, tell, *rest)

    monkeypatch.setattr(M, "write", write)
    for _ in range(5):  # everything else is made on the first day, and nothing on the days after
        day(db_session, clock, 12)
    db_session.expire_all()
    first, second = C.chapters(db_session, course(db_session, "Kites").id)
    assert (studio.state(db_session).of(first), studio.state(db_session).of(second)) == end


@pytest.mark.parametrize("error", [httpx.ReadTimeout("slow"), httpx.ConnectError("no")])
def test_when_nothing_works_no_chapter_loses_a_try_however_often_save_is_pressed(db_session, model, few, error):
    model(error)
    for _ in range(4):
        studio.start(db_session, 5)
        steps(db_session, 8)
    assert {c.tries for c in C.chapters(db_session)} == {0}


def test_an_outage_after_other_lessons_were_made_uses_up_no_tries(db_session, model, few, clock):
    studio.start(db_session, 5)
    steps(db_session, 4)
    clock.tick(hours=1)
    studio.start(db_session, 50)
    model(httpx.ReadTimeout("slow"))
    studio.add_course(db_session, "Trains", "")
    day(db_session, clock, 6)
    last = db_session.query(LearningLesson).filter(LearningLesson.status == "failed").order_by(LearningLesson.id.desc()).first()
    studio.skip(db_session, last.skill)  # a lesson that the parent removed was not made
    for _ in range(4):
        day(db_session, clock, 4)
    assert {c.tries for c in C.chapters(db_session)} == {0} and studio.waiting(db_session)


def test_how_long_a_failed_chapter_and_everything_rests(db_session, model, few, clock):
    studio.start(db_session, 5)
    only_kites(db_session)
    model("no json")
    assert steps(db_session, 2) == ["planned", "failed"]
    clock.tick(hours=23)
    assert studio.work(db_session) is None
    clock.tick(hours=2)
    assert studio.work(db_session) == "failed"
    row = db_session.query(LearningStudio).one()
    studio._failed(row, "x")
    assert row.failures == 3 and K.aware(row.wait_until) - K.now() == timedelta(hours=6)


def test_save_during_a_step_that_then_fails_still_lets_the_chapter_rest(db_session, model, few, monkeypatch):
    studio.start(db_session, 5)
    only_kites(db_session)
    studio.work(db_session)

    def saved_meanwhile(*a, **k):
        studio.start(db_session, 5)
        raise P.PackageError("no")

    monkeypatch.setattr(M, "run", saved_meanwhile)
    assert studio.work(db_session) == "failed"
    db_session.expire_all()
    assert C.chapters(db_session)[0].next_try is not None and studio.next_step(db_session) is None


@pytest.mark.parametrize("ends_badly", [False, True])
def test_a_run_that_the_parent_replaced_is_not_reported_as_made(db_session, model, few, monkeypatch, clock, ends_badly):
    studio.start(db_session, 5)
    only_kites(db_session)
    studio.work(db_session)
    db_session.query(LearningStudio).update({"failures": 2, "error": "x"})
    db_session.commit()
    real = M.bundle

    def slow(row, *a):
        clock.tick(minutes=66)
        M.retry(db_session, row.skill)
        if ends_badly:
            raise RuntimeError("late")
        return real(row, *a)

    monkeypatch.setattr(M, "bundle", slow)
    assert studio.work(db_session) == "replaced"
    db_session.expire_all()
    row = db_session.query(LearningStudio).one()
    assert row.failures == 2 and row.error == "x" and studio.waiting(db_session) == []
    assert C.chapters(db_session)[0].tries == 0 and db_session.query(LearningLesson).one().status == "queued"
    lesson = db_session.query(LearningLesson).one()
    assert M.run(db_session, lesson.id + 1) is False  # nothing to claim


def test_an_error_that_always_comes_back_ends_after_three_tries(db_session, model, few, monkeypatch, clock):
    studio.start(db_session, 5)
    only_kites(db_session)
    monkeypatch.setattr(M, "bundle", lambda *a: {}["x"])
    for _ in range(6):
        studio.work(db_session)
        clock.tick(hours=25)
    assert [c.tries for c in C.chapters(db_session)] == [3, 2]


def test_a_taken_name_never_leaves_a_course_without_chapters(db_session, model, few):
    name = "Very " * 11 + "big"
    made(db_session, topic=name, kind="T")
    model(plans=["no json"])
    studio.start(db_session, 5)
    course_id = studio.add_course(db_session, name, "").id
    assert steps(db_session, 2) == ["planned", "made"]
    (only,) = C.chapters(db_session, course_id)
    assert len(only.title) <= 60 and only.title.startswith("All about Very")


def test_the_last_question_counts_until_it_is_answered(client, db_session, model, few, device):
    from test_child_app import learn, start
    one = [question(n, role) for n, role in enumerate(["ACQUIRE"] * 3 + ["TRANSFER", "DELAYED"], 1)]
    model(draft(questions=one))
    studio.start(db_session, 5)
    only_kites(db_session)
    steps(db_session, 3)
    asha = device("Asha")
    for skill in studio.waiting(db_session):
        approve(client, skill)
    learn(asha)
    first = C.chapters(db_session)[0].skill
    child = db_session.query(LearningChild).one()
    for p in live(db_session, first)[1:3]:  # two of the three practice questions are gone
        if p.role == "ACQUIRE":
            P.revoke(db_session, p.code, reason="other")
    code = start(asha)
    plan = play.plan(db_session, child)
    assert [o.package.code for o in plan.offers] == [code] and studio._understood(db_session) == [set()]
    asha.post(f"/activities/{code}/skip")
    assert [play.name_of(o.package) for o in play.plan(db_session, child).offers] == ["Kites 1 second"]
    assert studio._understood(db_session) == [set()]  # skipped, not understood: no next level yet


def test_a_subject_whose_plan_always_fails_holds_up_nothing(db_session, model, few):
    fake = model()
    real = fake.complete

    def complete(messages, json_mode=True):
        if "The subject: Kites" in messages[1]["content"]:
            raise httpx.ReadTimeout("slow")
        return real(messages, json_mode)

    fake.complete = complete
    studio.start(db_session, 5)
    done = steps(db_session, 7)
    assert done[0] == "failed" and done.count("made") == 4 and not titles(db_session, "Kites")


def test_the_longest_brief_can_be_used(client, db_session, model, few):
    model(plans=["no json"])
    studio.start(db_session, 5)
    client.post("/api/learning/courses", data={"topic": "Trains", "kind": "S", "brief": "x " * 990})
    assert steps(db_session, 2) == ["planned", "made"] and titles(db_session, "Trains") == [(1, 1, "Trains")]
    first = C.chapters(db_session, course(db_session, "Trains").id)[0]
    db_session.add_all(LearningChapter(course_id=first.course_id, level=1, position=n, title=f"{n} " + "y" * 57, brief="z" * 1000) for n in range(2, 30))
    db_session.commit()
    assert studio.work(db_session) == "made"


def test_a_removed_lesson_stays_removed_when_a_late_message_arrives(client, db_session, model, few, clock):
    studio.start(db_session, 5)
    steps(db_session, 2)
    skill = studio.waiting(db_session)[0]
    late = M.change(db_session, skill, "Shorter.")
    clock.tick(hours=2)
    assert client.post(f"{URL}/{skill}/skip", follow_redirects=False).status_code == 303
    M.run(db_session, late.id)
    assert not live(db_session, skill) and studio.waiting(db_session) == [] and "This lesson was removed" in client.get(f"{URL}/{skill}").text
    chapter = C.chapters(db_session, course(db_session, "Kites").id)[1]
    assert not chapter.skipped  # the parent was faster than the worker, which already chose this chapter
    db_session.query(LearningChapter).filter(LearningChapter.id == chapter.id).update({"skipped": True}, synchronize_session=False)
    assert studio._lesson_for(db_session, course(db_session, "Kites"), chapter) is None


def test_a_failed_lesson_outside_a_course_can_be_removed(client, db_session, model):
    model("no json")
    with pytest.raises(M.PackageError):
        made(db_session)
    assert "I do not want this lesson" in client.get(f"{URL}/S01").text
    assert client.post(f"{URL}/S01/skip", follow_redirects=False).status_code == 303
    page = client.get(f"{URL}/S01").text
    assert "I do not want this lesson" not in page and "Could not be made" not in client.get(URL).text


def test_a_worker_that_slept_does_not_free_the_studio_of_another(db_session, model, few, monkeypatch, clock):
    studio.start(db_session, 5)
    other = K.now() + timedelta(hours=9)

    def slept(db):
        db.query(LearningStudio).update({"busy_until": other})
        db.commit()
        return "failed", "late news"

    monkeypatch.setattr(studio, "_step", slept)
    studio.work(db_session)
    db_session.expire_all()
    row = db_session.query(LearningStudio).one()
    assert K.aware(row.busy_until) == other and row.error is None


def test_an_import_under_the_number_of_a_failed_chapter(db_session, model, few):
    from test_learning_packages import add, check
    model("no json")
    studio.start(db_session, 5)
    steps(db_session, 2)
    add(db_session, check("S01-F01", topic="Dinosaurs"))
    db_session.expire_all()
    assert C.chapters(db_session, course(db_session, "Kites").id)[0].skill is None


def test_a_lesson_made_after_start_becomes_the_first_chapter_of_its_course(db_session, model, few):
    studio.start(db_session, 5)
    made(db_session, topic="Kites")
    made(db_session, topic="Boats", kind="T")
    model(plans=["no json"])
    steps(db_session, 1)
    assert titles(db_session, "Kites") == [(1, 1, "Kites")]
    steps(db_session, 1)
    assert titles(db_session, "Boats") == [(1, 1, "All about Boats")]


def test_the_page_says_when_there_is_nothing_to_do(client, db_session, model, few):
    client.post("/api/learning/courses", data={"topic": "Trains", "kind": "S"})
    assert "Suggested for ages 7 to 9" in client.get(URL).text  # not started yet
    studio.start(db_session, 50)
    steps(db_session, 14)
    page = client.get(URL).text
    assert "Nothing can be made right now" in page and "Suggested for ages" not in page


def test_courses_come_back_with_a_restore_and_are_switched_off(db_session, model, few, tmp_path, monkeypatch):
    for name in ("backup", "keys"):
        monkeypatch.setattr(f"api.config.settings.learning_{name}_dir", str(tmp_path / name))
    studio.start(db_session, 5)
    steps(db_session, 4)
    model("no json")
    steps(db_session, 1)  # a chapter that failed has a number and no content
    db_session.query(LearningStudio).update({"busy_until": K.now() + studio.BUSY})  # the backup is taken during a step
    db_session.commit()
    before = [(c.title, c.level, c.position) for c in C.chapters(db_session)]
    folder = B.back_up(db_session)
    engine = create_engine("sqlite://", poolclass=StaticPool, connect_args={"check_same_thread": False})
    Base.metadata.create_all(engine)
    empty = sessionmaker(engine, autoflush=False)()
    B.restore(empty, folder)
    assert [(c.title, c.level, c.position) for c in C.chapters(empty)] == before
    assert set(C.places(empty)) == {s for (s,) in empty.query(LearningPackage.skill).distinct()}
    assert not empty.query(LearningStudio).one().on and studio.work(empty) is None
    model()
    studio.start(empty, 5)
    assert "made" in steps(empty, 2)


def test_the_beat_task_runs_one_step(db_session, model, few, monkeypatch):
    from worker.tasks import learning_lesson
    monkeypatch.setattr(learning_lesson, "SessionLocal", lambda: SimpleNamespace(close=lambda: None))
    monkeypatch.setattr(studio, "work", lambda db: "made")
    assert learning_lesson.keep_lessons_coming() == "made"
    from worker.celery_app import celery_app
    name = "worker.tasks.learning_lesson.keep_lessons_coming"
    assert celery_app.conf.beat_schedule["keep-lessons-coming"]["task"] == name == learning_lesson.keep_lessons_coming.name
    assert studio.BUSY.total_seconds() > learning_lesson.keep_lessons_coming.time_limit
