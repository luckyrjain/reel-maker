"""New questions for a lesson in use, stopping and repairing a lesson, and watching it again (MAKE-9, MAKE-10, SES-10, SES-11),
with the checks that keep bad drafts away from the parent. The AI model is a stand-in and every subject is invented."""
# ruff: noqa: F811  (fixtures imported from the other learning tests)
import json

import httpx
import pytest

from api.models import LearningChapter, LearningChild, LearningCourse, LearningPackage, LearningShown, LearningStudio
from engine.learning import children
from engine.learning import courses as C
from engine.learning import lesson_video as V
from engine.learning import make_lesson as M
from engine.learning import packages as P
from engine.learning import play, studio
from test_child_app import KEY, check, clock, content, device, learn, lesson, offered, released, start  # noqa: F401
from test_learning_make import URL, Model, Replies, approve, draft, live, made, question  # noqa: F401
from test_learning_make import studio as voice_and_film  # noqa: F401
from test_learning_packages import _media_dir, bundle, client  # noqa: F401
from test_learning_studio import few, model, only_kites, steps  # noqa: F401


def new_questions(first=11):
    return {"questions": [question(first + i, role) for i, role in enumerate(["ACQUIRE"] * 6 + ["TRANSFER"] * 2 + ["DELAYED"] * 2)]}


class Writer(Model):
    """Writes a lesson, and other questions when only questions are asked for."""
    def __init__(self, *sets):
        super().__init__()
        self.sets = list(sets) or [new_questions()]

    def complete(self, messages, json_mode=True):
        system = messages[0]["content"]
        if system.startswith("You write") and "This time the lesson is there already" in system:
            self.asked.append(messages)
            now = self.sets.pop(0) if len(self.sets) > 1 else self.sets[0]
            if isinstance(now, BaseException):
                raise now
            self.drafts = [now]
            return json.dumps(now)
        return super().complete(messages, json_mode)


@pytest.fixture()
def writer(monkeypatch):
    def use(*sets):
        fake = Writer(*sets)
        for module in (M, studio):
            monkeypatch.setattr(module, "get_enrichment_provider", lambda: fake)
        return fake
    use()
    return use


@pytest.fixture()
def in_use(client, db_session, writer):
    made(db_session)
    approve(client)
    return "S01"


def use_up(client, clock, days=8):
    """A child that skips every question."""
    learn(client)
    for _ in range(days):
        while offered(client):
            client.post(f"/activities/{start(client)}/skip")
        clock.tick(hours=24)


# --- MAKE-9: more questions -------------------------------------------------------------------------------

def test_new_questions_join_a_lesson_in_use_after_the_parents_approval(client, db_session, writer, in_use, voice_and_film):
    before = {p.code: p.status for p in live(db_session)}
    film = [p for p in live(db_session) if p.type == "LESSON"]
    fake = writer()
    assert "Make more questions" in client.get(f"{URL}/S01").text
    M.run(db_session, M.request_more(db_session, "S01").id)
    rows = live(db_session)
    new = [p for p in rows if p.code not in before]
    assert len(new) == 10 and {p.status for p in new} == {"draft"} and {p.type for p in new} == {"CHECK"}
    assert {p.code: p.status for p in rows if p.code in before} == before and [p for p in rows if p.type == "LESSON"] == film
    assert len({p.family for p in rows if p.family}) == len(rows) - 1  # the child's app never takes a new one for an old one
    asked = fake.asked[0][1]["content"]
    assert "Which is kite 1?" in asked.split("Asked already:")[1] and "Kites fly, part 0." in asked
    page = client.get(f"{URL}/S01").text
    assert "New questions for it wait for you" in page and page.count("Nobody uses this yet.") == 10 and "Make more questions" not in page
    assert studio.waiting(db_session) == ["S01"]
    assert approve(client).status_code == 200 and {p.status for p in live(db_session)} == {"released"} and studio.waiting(db_session) == []


def test_the_studio_makes_them_by_itself_when_a_child_has_none_left(client, db_session, writer, in_use, device, clock, few):
    studio.start(db_session, 5)
    for c in db_session.query(LearningCourse):
        c.active = False
    db_session.commit()
    asha = device("Asha")
    assert studio.work(db_session) is None
    use_up(asha, clock)
    child = db_session.query(LearningChild).one()
    assert play.plan(db_session, child).gaps["S01"].startswith("Needs new questions")
    assert steps(db_session, 3) == ["made", None, None] and studio.waiting(db_session) == ["S01"]  # once, until the parent has looked
    approve(client)
    assert offered(asha) and "S01" not in play.plan(db_session, child).gaps


def no_courses(db):
    studio.start(db, 5)
    for c in db.query(LearningCourse):
        c.active = False
    db.commit()


def test_new_questions_that_fail_are_tried_again_ever_more_rarely(client, db_session, writer, in_use, device, clock, few):
    no_courses(db_session)
    use_up(device("Asha"), clock)
    writer(httpx.ConnectError("no"))
    days = []
    for day in range(50):
        days += [day] * steps(db_session, 2).count("failed")
        clock.tick(hours=24, minutes=1)
    assert days == [0, 1, 3, 7, 15, 31, 47] and {p.status for p in live(db_session)} == {"released"}
    page, table = client.get(f"{URL}/S01").text, client.get(URL).text
    assert "New questions for this lesson could not be made" in page and "Try again" in page and "could not be made" in table
    writer()
    clock.tick(days=16)
    assert steps(db_session, 1) == ["made"]
    assert "could not be made" not in client.get(f"{URL}/S01").text


def test_new_questions_that_were_refused_are_not_made_again(client, db_session, writer, in_use, device, clock, few):
    no_courses(db_session)
    use_up(device("Asha"), clock)
    assert steps(db_session, 1) == ["made"]
    client.post(f"{URL}/S01/skip")
    for _ in range(5):
        clock.tick(hours=48)
        assert set(steps(db_session, 2)) <= {None}
    assert M.latest(db_session, "S01").version == 1 and "Make more questions" in client.get(f"{URL}/S01").text


def test_new_questions_leave_room_for_a_correction(client, db_session, writer, in_use):
    M.latest(db_session, "S01").version = M.MAX_VERSIONS - M.KEPT_FOR_CHANGES
    db_session.commit()
    assert not M.can_have_more(db_session, "S01") and "Make more questions" not in client.get(f"{URL}/S01").text
    client.post(f"{URL}/S01/stop", data={"reason": "other"})
    assert M.change(db_session, "S01", "Shorter.").version == M.MAX_VERSIONS - M.KEPT_FOR_CHANGES + 1
    row = M.latest(db_session, "S01")
    row.version, row.status = M.MAX_VERSIONS, "ready"
    db_session.commit()
    assert "Make it again with this change" not in client.get(f"{URL}/S01").text


@pytest.mark.parametrize("status", ["queued", "working", "failed"])
def test_stopping_a_lesson_ends_the_new_questions_for_it(client, db_session, writer, in_use, status):
    row = M.request_more(db_session, "S01")
    row.status = status
    db_session.commit()
    assert "Stop using this whole lesson" in client.get(f"{URL}/S01").text  # also while they are being made
    client.post(f"{URL}/S01/stop", data={"reason": "content_error"})
    page = client.get(f"{URL}/S01").text
    assert live(db_session) == [] and M.latest(db_session, "S01").step == "Removed" and "No child sees it" in page and "Make it again" in page
    assert M.run(db_session, row.id) is False
    with pytest.raises(P.PackageError):
        M.retry(db_session, "S01")


def test_a_stopped_video_does_not_hold_up_the_other_lessons(client, db_session, writer, in_use, device, clock, few):
    no_courses(db_session)
    use_up(device("Asha"), clock)
    writer(httpx.ConnectError("no"))
    assert steps(db_session, 1) == ["failed"]
    writer()
    P.revoke(db_session, next(p.code for p in live(db_session) if p.type == "LESSON"), reason="other")
    with pytest.raises(P.PackageError, match="stopped"):
        M.retry(db_session, "S01")
    for c in db_session.query(LearningCourse):
        c.active = True
    db_session.commit()
    clock.tick(hours=48)
    assert studio._needs_questions(db_session) is None and steps(db_session, 1) == ["planned"]
    assert not studio._more_will_come(db_session, "S01")  # and its own course does not wait for them


def test_stopping_takes_waiting_questions_too_and_locks_first(client, db_session, writer, in_use, monkeypatch):
    from sqlalchemy.orm import Query
    M.run(db_session, M.request_more(db_session, "S01").id)
    locked, real = [], Query.with_for_update
    monkeypatch.setattr(Query, "with_for_update", lambda self, **kw: locked.append(self.column_descriptions[0]["name"]) or real(self, **kw))
    P.stop_lesson(db_session, "S01", "other")
    assert live(db_session) == [] and locked[0] == "LearningLesson"  # so that a worker that is saving finishes first


def test_a_course_waits_while_new_questions_are_on_their_way(client, db_session, writer, in_use):
    def coming():
        db_session.expire_all()
        return studio._more_will_come(db_session, "S01")
    assert coming()
    row = M.request_more(db_session, "S01")
    for row.status in ("queued", "failed"):
        db_session.commit()
        assert coming()
    row.version = M.MAX_VERSIONS  # the last set there can be
    db_session.commit()
    assert coming()
    row.status = "queued"
    db_session.commit()
    M.run(db_session, row.id)
    assert coming()  # it waits for the parent
    client.post(f"{URL}/S01/skip")
    M.latest(db_session, "S01").version = 1
    db_session.commit()
    assert M.can_have_more(db_session, "S01") and not coming()  # refused


def test_questions_without_their_lesson_cannot_be_approved(client, db_session, writer, in_use):
    M.run(db_session, M.request_more(db_session, "S01").id)
    P.revoke(db_session, next(p.code for p in live(db_session) if p.type == "LESSON"), reason="other")
    page = client.get(f"{URL}/S01").text
    assert "Approve and release" not in page and "Stop using this whole lesson" in page
    with pytest.raises(P.PackageError, match="lesson itself was stopped"):
        P.approve_and_release(db_session, "S01", shown=P.pack_code([p.code for p in P.of_skill(db_session, "S01")]), name="A")


def test_a_course_goes_on_when_no_new_questions_will_come(client, db_session, writer, in_use, device, clock, few):
    use_up(device("Asha"), clock)
    assert studio._understood(db_session) == [set()]  # new ones will be made
    M.latest(db_session, "S01").draft = None  # restored from an old backup, or imported: nothing to write from
    db_session.commit()
    assert studio._understood(db_session) == [{"S01"}]


def test_the_same_questions_again_are_not_new(client, db_session, writer, in_use):
    writer(new_questions(1))  # kite 1 to 8 were asked already
    row = M.request_more(db_session, "S01")
    with pytest.raises(P.PackageError, match="asked already"):
        M.run(db_session, row.id)
    assert {p.status for p in live(db_session)} == {"released"} and M.latest(db_session, "S01").status == "failed"


def test_when_no_more_questions_can_be_made(client, db_session, writer):
    made(db_session)
    with pytest.raises(P.PackageError):
        M.request_more(db_session, "S01")  # not in use yet: change it instead
    approve(client)
    row = M.request_more(db_session, "S01")
    with pytest.raises(P.PackageError):
        M.request_more(db_session, "S01")
    P.stop_lesson(db_session, "S01", "other")
    assert M.run(db_session, row.id) is False
    assert live(db_session) == [] and client.post(f"{URL}/S99/more").status_code == 404


def test_new_questions_the_parent_does_not_want_go_and_the_lesson_stays(client, db_session, writer, in_use):
    M.run(db_session, M.request_more(db_session, "S01").id)
    assert "I do not want these new questions" in client.get(f"{URL}/S01").text
    client.post(f"{URL}/S01/skip")
    assert {p.status for p in live(db_session)} == {"released"} and len(live(db_session)) == 9


# --- MAKE-10: a lesson that turns out to be wrong ---------------------------------------------------------------

def test_a_wrong_lesson_is_stopped_at_once_and_made_again(client, db_session, writer, in_use, device):
    asha = device("Asha")
    assert client.post(f"{URL}/S01/stop", data={"reason": ""}).status_code == 409 and offered(asha)
    client.post(f"{URL}/S01/stop", data={"reason": "content_error"})
    page = client.get(f"{URL}/S01").text
    assert live(db_session) == [] and offered(asha) is None and "No child sees it" in page and "Make it again" in page
    assert client.post(f"{URL}/S01/change", data={"note": "Kites need a string."}).status_code in (200, 303)
    M.run(db_session, M.retry(db_session, "S01").id)  # no background worker here
    approve(client)
    assert play.name_of(play.next_activity(db_session, db_session.query(LearningChild).one())) == "Kites"
    assert client.post(f"{URL}/S99/stop", data={"reason": "other"}).status_code in (404, 409)


def test_the_list_and_the_page_say_when_only_the_lesson_was_stopped(client, db_session, writer, in_use):
    P.revoke(db_session, next(p.code for p in live(db_session) if p.type == "LESSON"), reason="other")
    assert "The lesson itself was stopped" in client.get(URL).text and "only questions about it" in client.get(f"{URL}/S01").text


def test_a_corrected_lesson_is_shown_and_does_not_close_the_course(db_session, monkeypatch):
    from engine.learning import evidence as E
    done = E.Skill("S01", shown=True, taught=False, independent_at=1, applied_at=1)
    assert not C.is_behind(done, "retained_at", lambda skill, role: ["a lesson"] if role is None else [])
    assert C.is_behind(E.Skill("S01", shown=True), "independent_at", lambda skill, role: ["a lesson"] if role is None else [])


def test_a_course_can_be_put_first(client, db_session, model, few):
    studio.start(db_session, 5)
    boats = db_session.query(LearningCourse).filter(LearningCourse.name == "Boats").one()
    assert studio.next_step(db_session)[1].name == "Kites"
    assert "comes next" in client.post(f"/api/learning/courses/{boats.id}/next").text and studio.next_step(db_session)[1].name == "Boats"
    clouds = db_session.query(LearningCourse).filter(LearningCourse.name == "Clouds").one()
    client.post(f"/api/learning/courses/{clouds.id}/next")
    assert studio.next_step(db_session)[1].name == "Clouds"  # the last wish counts most
    assert client.post("/api/learning/courses/999/next").status_code == 404


# --- SES-10 and SES-11: the child ------------------------------------------------------------------------------------

def test_no_new_lesson_while_three_wait_for_their_questions(db_session, device, clock):
    for n in range(1, 6):
        skill = f"S{n:02}"
        released(db_session, lesson(f"{skill}-F90") | {"topic": f"Topic {n}"})
        for i in range(1, 7):
            released(db_session, check(f"{skill}-F{i:02}") | {"topic": f"Topic {n}"})
    asha, child = device("Asha"), db_session.query(LearningChild).one()
    for n in range(3):
        play.pick_next(db_session, child.id, next(o.package.code for o in play.plan(db_session, child).offers if o.package.skill == f"S{n + 1:02}"))
        learn(asha)
        clock.tick(hours=1)
    plan = play.plan(db_session, child)
    assert [o.package.skill for o in plan.offers if o.later] == ["S04", "S05"]
    assert play.next_activity(db_session, child).type == "CHECK"
    code = next(o.package.code for o in plan.offers if o.package.skill == "S05")
    play.pick_next(db_session, child.id, code)  # the parent decides otherwise
    assert offered(asha) == code


@pytest.mark.parametrize("why", ["understood", "used up"])
def test_a_subject_that_is_understood_or_has_no_questions_does_not_hold_up_new_lessons(db_session, device, clock, why):
    for n in range(1, 5):
        released(db_session, lesson(f"S{n:02}-F90") | {"topic": f"Topic {n}"})
        for i in range(1, 7):
            released(db_session, check(f"S{n:02}-F{i:02}") | {"topic": f"Topic {n}"})
    asha, child = device("Asha"), db_session.query(LearningChild).one()
    for n in range(3):
        play.pick_next(db_session, child.id, next(o.package.code for o in play.plan(db_session, child).offers if o.package.skill == f"S{n + 1:02}"))
        learn(asha)
        clock.tick(hours=1)
    assert next(o for o in play.plan(db_session, child).offers if o.package.skill == "S04").later
    if why == "used up":
        for p in db_session.query(LearningPackage).filter(LearningPackage.skill == "S01", LearningPackage.type == "CHECK").all():
            P.revoke(db_session, p.code, reason="other")
    else:
        for _ in range(12):
            plan = play.plan(db_session, child)
            if plan.skills["S01"].independent_at:
                break
            code = next((o.package.code for o in plan.offers if o.package.skill == "S01"), None)
            if code:
                play.pick_next(db_session, child.id, code)
                code = start(asha)
                asha.post(f"/activities/{code}/answer", data={"choice": 3, "key": f"{KEY}{code[:8]}"})
                asha.post(f"/activities/{code}/finish")
            clock.tick(hours=25)
        assert play.plan(db_session, child).skills["S01"].independent_at
    assert not next(o for o in play.plan(db_session, child).offers if o.package.skill == "S04").later


def writes(writer, n):
    """What the writer writes next has questions of its own, as no question is asked in two lessons."""
    roles = ["ACQUIRE"] * 6 + ["TRANSFER"] * 2 + ["DELAYED"] * 2
    fake = writer({"questions": [question(1000 * n + i, role) for i, role in enumerate(roles)]})
    fake.drafts = [draft(questions=[question(100 * n + i, role) for i, role in enumerate(roles)])]


@pytest.fixture()
def used_up(client, db_session, writer, device, clock):
    """Three lessons made here, each watched and with no practice question left, and a fourth one not seen yet."""
    for n in range(1, 5):
        writes(writer, n)
        made(db_session, topic=f"Topic {n}")
        approve(client, f"S{n:02}")
    asha, child = device("Asha"), db_session.query(LearningChild).one()
    for n in range(1, 4):
        play.pick_next(db_session, child.id, next(o.package.code for o in play.plan(db_session, child).offers if o.package.skill == f"S{n:02}"))
        learn(asha)
        clock.tick(hours=1)
        for p in live(db_session, f"S{n:02}"):
            if p.role == "ACQUIRE":
                P.revoke(db_session, p.code, reason="other", commit=False)
    db_session.commit()

    def held_up():
        return next(o for o in play.plan(db_session, child).offers if o.package.skill == "S04").later
    return held_up


def test_used_up_questions_hold_up_new_lessons_only_while_more_are_coming(db_session, used_up, clock):
    assert not used_up()  # the studio is off: nobody makes more
    db_session.add(LearningStudio(id=1, on=True, stock=5))
    db_session.flush()
    assert used_up()  # they will be made by themselves
    last = M.latest(db_session, "S02")
    last.more = True
    for status, step, coming in (("failed", "Stopped", False), ("ready", "Removed", False), ("queued", "", True), ("working", "", True)):
        last.status, last.step, last.updated_at = status, step, clock()
        assert used_up() is coming, status
    db_session.get(LearningStudio, 1).on = False
    for n in (1, 3):
        row = M.latest(db_session, f"S{n:02}")
        row.status, row.updated_at = "working", clock()
    assert used_up()  # being made, whoever asked for them
    clock.tick(seconds=M.STALE.total_seconds() + 1)
    assert not used_up()  # the worker died
    db_session.get(LearningStudio, 1).on = True
    for n in (1, 2, 3):
        row = M.latest(db_session, f"S{n:02}")
        row.status, row.step, row.version = "ready", "", M.MAX_VERSIONS - M.KEPT_FOR_CHANGES - 1
    assert used_up()
    row.version += 1
    assert not used_up()  # no more can be made of this lesson
    row.version -= 1
    assert used_up()
    db_session.get(LearningStudio, 1).on = False
    assert not used_up()  # the parent switched it off
    db_session.get(LearningStudio, 1).on = True
    row.draft = None
    assert not used_up()  # nothing to write more questions from
    row.draft = draft()
    lesson_of_3 = next(p for p in live(db_session, "S03") if p.type == "LESSON")
    lesson_of_3.status = "approved"
    db_session.flush()
    assert not used_up()  # the lesson itself is stopped: no questions are made for it, and none can be approved
    lesson_of_3.status = "released"
    db_session.get(LearningStudio, 1).on = False
    db_session.flush()
    assert not used_up()


def test_what_waits_for_the_parent_has_to_be_new_practice(db_session, used_up):
    for n in (1, 2):
        M.latest(db_session, f"S{n:02}").status, M.latest(db_session, f"S{n:02}").updated_at = "working", play.clock.now()
    waiting = next(p for p in live(db_session, "S03") if p.role == "DELAYED")
    waiting.status = "approved"
    db_session.flush()
    assert not used_up()  # a question for later is no practice
    waiting.role = "ACQUIRE"
    db_session.flush()
    assert used_up()
    child = db_session.query(LearningChild).one()
    db_session.add(LearningShown(child_id=child.id, package_code=waiting.code, family=waiting.family, option_order=["o1", "o2", "o3"], shown_at=play.clock.now()))
    db_session.flush()
    assert not used_up()  # the child has seen this question: a correction of it is never asked again
    waiting.status = "draft"
    lesson_of_3 = next(p for p in live(db_session, "S03") if p.type == "LESSON")
    lesson_of_3.status = "approved"
    db_session.flush()
    assert not used_up()


def test_a_family_topic_holds_nothing_up_because_nobody_makes_its_questions(db_session, used_up):
    db_session.add(LearningStudio(id=1, on=True, stock=5))
    db_session.flush()
    assert used_up()
    for p in live(db_session, "S03"):
        p.skill = "T03"
    M.latest(db_session, "S03").skill = "T03"
    db_session.flush()
    assert play.plan(db_session, db_session.query(LearningChild).one()).skills["T03"].taught
    assert not used_up()


def test_new_questions_that_wait_for_the_parent_hold_up_new_lessons_and_come_first(client, db_session, used_up, writer):
    for n in (1, 2, 3):
        writes(writer, 10 + n)
        M.run(db_session, M.request_more(db_session, f"S{n:02}").id)
    writes(writer, 20)
    made(db_session, topic="Another")
    assert used_up()
    assert studio.waiting(db_session) == ["S01", "S02", "S03", "S05"]
    writes(writer, 21)
    made(db_session, topic="Earlier")
    first = LearningCourse(name="Earlier", planned_level=1)
    db_session.add(first)
    db_session.flush()
    db_session.add(LearningChapter(course_id=first.id, level=1, position=1, title="Earlier", skill="S06"))
    db_session.add(LearningChapter(course_id=first.id, level=2, position=1, title="Deeper", skill="S03"))
    db_session.flush()
    assert studio.waiting(db_session) == ["S01", "S02", "S03", "S05", "S06"]
    approve(client, "S01")
    assert used_up()  # now there are questions again, and the child still has to answer them


# --- hints and answers can be heard, when they are due --------------------------------------------------------------

def test_the_hint_and_the_answer_are_recorded_and_sent_only_when_due(client, db_session, writer, in_use, voice_and_film, device):
    asha = device("Asha")
    learn(asha)
    code = start(asha)
    c = P.get_package(db_session, code).content
    (hint,), (told,) = c["hint_media"], c["explanation_media"]
    right = c["options"][int(c["correct_option_id"][1]) - 1]["text"]
    assert P.read_media(hint["sha256"]) == b"ID3" + V.spoken(c["hint"]).encode()
    heard = P.read_media(told["sha256"]).decode()
    assert f"The answer is: {right}" in heard and V.spoken(c["explanation"]) in heard
    parent = client.get(f"{URL}/S01").text
    assert hint["sha256"] in parent and told["sha256"] in parent

    def sent(item):
        page = asha.get(f"/activities/{code}").text
        status = asha.get(f"/media/{item['sha256']}").status_code
        assert (item["sha256"] in page) == (status == 200)
        return status == 200
    assert (sent(hint), sent(told)) == (False, False)
    asha.post(f"/activities/{code}/hint")
    assert (sent(hint), sent(told)) == (True, False)
    asha.post(f"/activities/{code}/skip")
    assert sent(told)


def test_a_question_without_these_recordings_still_works(device, db_session):
    content(db_session)
    asha = device("Asha")
    learn(asha)
    code = start(asha)
    asha.post(f"/activities/{code}/hint")
    assert "A helpful clue." in (page := asha.get(f"/activities/{code}").text) and "<audio" not in page
    asha.post(f"/activities/{code}/skip")
    assert "Because of this." in (page := asha.get(f"/activities/{code}").text) and "<audio" not in page


@pytest.mark.parametrize("kind", ["image", "video", "captions"])
def test_a_hint_can_only_be_a_recording(kind):
    item = {"kind": kind, "sha256": "0" * 64, "alt": "x", "rights": "x"}
    with pytest.raises(P.PackageError, match="hint_media"):
        P.validate_content(check() | {"hint_media": [item]})
    P.validate_content(check() | {"hint_media": [item | {"kind": "audio"}]})


def test_a_finished_lesson_can_be_watched_again(device, db_session, clock):
    content(db_session)
    asha = device("Asha")
    assert "when you have finished them" in asha.get("/again").text
    code = learn(asha) or db_session.query(LearningPackage).filter(LearningPackage.type == "LESSON").one().code
    other = db_session.query(LearningPackage).filter(LearningPackage.type == "CHECK").first().code
    clock.tick(hours=30)
    assert asha.get(f"/activities/{code}").status_code == 404 and code in asha.get("/again").text and other not in asha.get("/again").text
    assert asha.post(f"/activities/{code}/open").status_code == 303 and "screen 1." in asha.get(f"/activities/{code}").text
    assert offered(asha)  # questions go on, and it is not the one new lesson of this sitting
    child = db_session.query(LearningChild).one()
    assert play.plan(db_session, child).in_sitting["LESSON"] == 0
    P.revoke(db_session, code, reason="other")
    assert code not in asha.get("/again").text and asha.post(f"/activities/{code}/open").status_code == 404


def test_the_voice_and_the_screen_have_the_options_in_the_same_order(client, db_session, writer, in_use, device, monkeypatch):
    monkeypatch.setattr(play.secrets.SystemRandom, "shuffle", lambda self, x: x.reverse())
    asha = device("Asha")
    learn(asha)
    code = start(asha)
    stored = [o["option_id"] for o in P.get_package(db_session, code).content["options"]]
    assert db_session.query(LearningShown).filter(LearningShown.package_code == code).one().option_order == stored


def test_a_question_without_a_recording_is_shuffled(device, db_session, monkeypatch):
    content(db_session)
    asha = device("Asha")
    monkeypatch.setattr(play.secrets.SystemRandom, "shuffle", lambda self, x: x.reverse())
    learn(asha)
    code = start(asha)
    stored = [o["option_id"] for o in P.get_package(db_session, code).content["options"]]
    assert db_session.query(LearningShown).filter(LearningShown.package_code == code).one().option_order == stored[::-1]


def test_an_unexpected_error_gives_a_page_with_a_way_on(asha_client, monkeypatch):
    monkeypatch.setattr(play, "next_activity", lambda *a, **k: 1 / 0)
    r = asha_client.get("/home")
    assert r.status_code == 500 and "Try again" in r.text and "ZeroDivision" not in r.text
    assert r.headers["Content-Security-Policy"].startswith("default-src 'none'") and r.headers["Cache-Control"] == "private, no-store"


@pytest.fixture()
def asha_client(device, db_session):
    return device("Asha")


@pytest.mark.parametrize("alias, fine", [("मीरा", True), ("José", True), ("Asha", True), ("ா", False), ("a b", False), ("a_b", False), ("x" * 21, False), ("", False), ("<b>", False)])
def test_nicknames(db_session, alias, fine):
    if fine:
        assert children.add_child(db_session, alias, confirmed_age_band=True).alias == alias
    else:
        with pytest.raises(children.ChildError):
            children.add_child(db_session, alias, confirmed_age_band=True)


# --- what may not reach the parent -----------------------------------------------------------------------------------------

def first_question(**changes):
    return draft(questions=[question(1, **changes)] + draft()["questions"][1:])


@pytest.mark.parametrize("changes", [
    dict(options=["red", "blue", "All of the above"]), dict(options=["red", "blue", "none of these"]), dict(options=["red", "blue", "Both 1 and 2"]),
    dict(explanation="The third option is right."), dict(explanation="Option 2 is right."), dict(hint="Look at the last answer."), dict(explanation="Answer B is right.")])
def test_nothing_points_to_the_place_of_an_option(changes):
    with pytest.raises(M.Rejected, match="any order"):
        M.clean(first_question(**changes), family=False)


@pytest.mark.parametrize("text", ["The answer 3 comes from 1 + 2.", "The second planet is Venus.", "An answer a child gives.", "The first sweet is red."])
def test_ordinary_words_are_not_taken_for_a_place(text):
    M.clean(first_question(explanation=text), family=False)


@pytest.mark.parametrize("text, found", [
    ("None", False), ("N/A", False), ("No problem.", False), ("no problems found", False), ("No clear mistakes here.", False), ("It is fine.", False), ("OK", False), ("-", False), ("", False),
    ("The question is correct.", False), (None, False), ("No right answer.", True), ("Two options are right.", True), ("None of the options is right.", True), ("Not fine.", True), ("There is no problem with 2, but 3 is wrong.", True)])
def test_a_polite_checker_that_found_nothing(text, found):
    assert M._is_problem(text) is found


@pytest.mark.parametrize("text, wrong", [
    ("₹45 + ₹30 = ₹85", True), ("₹45 + ₹30 = ₹75", False), ("45 rupees + 30 rupees = 85 rupees", True), ("10 cm + 5 cm = 20 cm", True), ("10 cm + 5 cm = 15 cm", False),
    ("1,000 + 500 = 1,600", True), ("1,000 + 500 = 1,500", False), ("1,00,000 + 1 = 1,00,001", False), ("1 apple + 2 apples = 4 apples", True), ("1 apple + 2 apples = 3 apples", False),
    ("1 m + 50 cm = 150 cm", False), ("2.5 kg + 1 kg = 3.5 kg", False), ("3 + 4 makes 8", True), ("Rs. 5 + Rs. 5 = Rs. 11", True), ("5 + 3 is 3 more than 5", False)])
def test_sums_with_money_units_and_commas(text, wrong):
    assert bool(M.wrong_sums(text)) is wrong


@pytest.mark.parametrize("hint, right, given", [("It is a red kite.", "red kite", True), ("Think of 3 + 4 = 7.", "7", True), ("Is it red kite or blue kite?", "red kite", False), ("Think of 70.", "7", False), ("Look up.", "red kite", False)])
def test_a_hint_that_says_the_answer(hint, right, given):
    q = question(1, hint=hint, options=[right, "blue kite", "9"], correct=1, prompt="Which one?")
    assert M._gives_away(q) is given


def test_a_minus_is_not_drawn_with_a_plus():
    scenes = draft()["scenes"]
    scenes[0] = {"say": "Now 7 − 3 = 4 apples are left.", "show": {"kind": "count", "emoji": "🍎", "groups": [7, 3]}}
    with pytest.raises(M.Rejected, match="shows \\+"):
        M.clean(draft(scenes=scenes), family=False)
    scenes[0]["show"]["groups"] = [4]
    M.clean(draft(scenes=scenes), family=False)


def test_a_gap_is_shown_as_dots_and_read_as_blank():
    q = M.clean(first_question(prompt="The kite ____ in the wind."), family=False)["questions"][0]
    assert q["prompt"] == "The kite … in the wind." and M._narration(q).startswith("The kite blank in the wind.")


@pytest.mark.parametrize("emoji, family, drawn", [("🔫", False, False), ("🍺", True, False), ("🚬", False, False), ("🕌", True, True), ("🛕", True, True), ("🍎", False, True)])
def test_what_is_drawn(emoji, family, drawn):
    assert (M._emoji(emoji, family) is not None) is drawn


def test_a_warning_written_by_a_person_reaches_the_writer_and_the_reviewer(client, db_session, model, few):
    studio.start(db_session, 5)
    only_kites(db_session)
    db_session.query(LearningCourse).filter(LearningCourse.name == "Kites").update({"brief": "Never near electric wires. " + "x" * 1900})
    db_session.commit()
    fake = model()
    assert steps(db_session, 2) == ["planned", "made"]
    by_kind = {m[0]["content"][:9]: str([x["content"] for x in m[1:]]) for m in fake.asked}
    assert all("Never near electric wires." in by_kind[k] for k in ("You plan ", "You write", "You check"))
    assert "Never near electric wires." in client.get(f"{URL}/S01").text


def test_the_right_option_moves_with_the_mixed_options(db_session, model):
    made(db_session, "Kites")
    places = set()
    for p in live(db_session):
        if p.type == "CHECK":
            right = next(o["text"] for o in p.content["options"] if o["option_id"] == p.content["correct_option_id"])
            key = next(q for q in draft()["questions"] if p.content["prompt"].endswith(q["prompt"]))
            assert right == key["options"][key["correct"] - 1] and "ai_check" in P.approvals(db_session, p.code)
            places.add(p.content["correct_option_id"])
    assert len(places) == 3


def test_two_lessons_do_not_ask_the_same(db_session, monkeypatch):
    monkeypatch.setattr(M, "get_enrichment_provider", lambda: Model())
    made(db_session, "Kites")
    second = made(db_session, "More kites")
    assert all("ai_failed" in P.approvals(db_session, p.code) for p in live(db_session, second.skill) if p.type == "CHECK")


def test_a_text_the_database_cannot_read_again_is_refused():
    good = check("S01-F01") | {"topic": "Kites"}
    P.validate_content(good)
    for bad in ("a\x00b", "a\ud800b", "a\x9fb"):
        with pytest.raises(P.PackageError, match="control characters"):
            P.validate_content(good | {"hint": bad})


@pytest.mark.parametrize("body", [b'{"type": ' + b"9" * 5000 + b"}", b'{"hint": "\\ud800"}', b"\xff"])
def test_damaged_imports_are_refused_with_a_message(db_session, body):
    import io
    import zipfile
    out = io.BytesIO()
    with zipfile.ZipFile(out, "w") as z:
        z.writestr("packages/a.json", body)
    with pytest.raises(P.PackageError):
        P.import_bundle(db_session, out.getvalue())


def test_things_appear_with_their_own_word_and_not_with_the_article():
    show = {"kind": "points", "items": [{"text": "The Sun"}, {"text": "The Moon"}]}
    words = [("The", 0.0), ("sun", 0.5), ("is", 1.0), ("the", 1.5), ("biggest", 2.0), ("Then", 5.0), ("the", 5.5), ("moon", 6.0)]
    assert V.appear_at(show, words, 8.0)[1] == 6.0
