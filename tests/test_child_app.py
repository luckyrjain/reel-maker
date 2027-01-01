"""Child app, pairing, player and scoring: P0-04 to P0-10 and P0-17 to P0-23 of
docs/specs/2026-12-learning-p0-build-spec.md. Content is invented (see test_learning_packages.py)."""
import hashlib
import re
import subprocess
import sys
import threading
from datetime import date, datetime, time, timedelta, timezone

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import create_engine
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import sessionmaker

from api import child_app, models
from api.db import get_db
from api.main import app as operator_app
from api.models import LearningChild, LearningDevice, LearningEvent, LearningPairingCode, LearningShown
from engine.learning import children as C
from engine.learning import clock as K
from engine.learning import packages as P
from engine.learning import play
from test_learning_packages import (  # noqa: F401
    SVG, _media_dir, add, approve, bundle, check, image, lesson, released, video,
)

KEY = "k" * 22
ORDER = ["o3", "o1", "o2"]  # the correct one, o2, is on screen third


class Clock:
    def __init__(self):
        self.at = datetime.now(timezone.utc)

    def __call__(self):
        return self.at

    def tick(self, **delta):
        self.at += timedelta(**delta)


@pytest.fixture(autouse=True)
def clock(monkeypatch):
    # Noon in the household, so a few hours either way stay on one learning day.
    clock = Clock()
    clock.at = datetime.combine(K.today(), time(6, 30), timezone.utc)
    monkeypatch.setattr("engine.learning.clock.now", clock)
    # The tests reach the app as https://localhost; a real household sets its own
    # LEARNING_CHILD_HOST in .env, and child_app answers 400 to any other host.
    monkeypatch.setattr(child_app.settings, "learning_child_host", "localhost")
    monkeypatch.setattr(C, "pairing_lock", C.PairingLock())
    monkeypatch.setattr(play.secrets.SystemRandom, "shuffle", lambda self, x: x.sort(key=ORDER.index))
    return clock


@pytest.fixture()
def device(db_session):
    """Returns a function giving a client paired to a child (or an unpaired one)."""
    child_app.app.dependency_overrides[get_db] = lambda: db_session

    def connect(alias=None):
        c = TestClient(child_app.app, base_url="https://localhost", follow_redirects=False)
        if alias:
            child = C.add_child(db_session, alias, confirmed_age_band=True)
            assert c.post("/pair", data={"code": C.create_pairing_code(db_session, child.id)}).status_code == 303
        return c

    yield connect
    child_app.app.dependency_overrides.clear()


def offered(client):
    match = re.search(r"/activities/(\w+)/open", client.get("/home").text)
    return match and match[1]


def start(client):
    code = offered(client)
    assert client.post(f"/activities/{code}/open").status_code == 303
    return code


def learn(client):
    code = start(client)
    assert client.post(f"/activities/{code}/finish").headers["location"] == "/home"


def content(db, n=3, skill="G01"):
    """A released lesson and n released questions."""
    extra = {"covers": ["wheel"]} if skill == "G01" else {}
    released(db, lesson(f"{skill}-F90", scenes=[
        {"scene_id": f"s{i}", "kind": "teach", "text": f"{skill} screen {i}.", "narration": "Spoken.", "media": []}
        for i in (1, 2)]))
    return [released(db, check(f"{skill}-F0{i}", prompt=f"{skill} question {i}?", hint="A helpful clue.",
                               explanation="Because of this.", **extra)) for i in range(1, n + 1)]


def answers(db):
    return db.query(LearningEvent).filter(LearningEvent.type == "answer").all()


@pytest.fixture()
def asha(device, db_session):
    """A child who has finished the lesson and opened the first question."""
    codes = content(db_session)
    client = device("Asha")
    learn(client)
    client.code = start(client)
    assert client.code == codes[0]
    return client


# --- P0-04, P0-05: a separate app ---------------------------------------------------------

def test_the_child_app_has_only_its_own_routes():
    routes = {(m, r.path) for r in child_app.app.routes for m in (getattr(r, "methods", None) or {"MOUNT"})} - {("HEAD", "/")}
    assert routes == {
        ("MOUNT", "/static"), ("GET", "/"), ("POST", "/pair"), ("GET", "/home"), ("POST", "/theme"), ("GET", "/journal"), ("GET", "/again"),
        ("GET", "/media/{sha256}"), ("GET", "/activities/{code}"),
        *(("POST", f"/activities/{{code}}/{a}") for a in ("open", "finish", "hint", "answer", "skip"))}


def test_the_child_app_loads_no_operator_code():
    code = ("import sys, api.child_app; print([m for m in sys.modules if m.startswith("
            "('api.routers', 'api.main', 'api.oauth', 'api.platform_http', 'worker', 'engine.publish', 'engine.render', 'engine.generation'))])")
    assert subprocess.run([sys.executable, "-c", code], capture_output=True, text=True, check=True).stdout.strip() == "[]"


def test_from_cut_imports_metered_llm_at_module_level():
    # engine.learning.from_cut.py must import engine.generation.metered_llm/llm at MODULE
    # level (not inside from_cut()'s body) -- that's what makes the test above catch an
    # accidental future wiring of from_cut.py into child_app.py automatically, since
    # "engine.generation" is already in that test's forbidden-prefix tuple. A lazy,
    # function-body import would defeat that safety net silently.
    code = "import sys, engine.learning.from_cut; print('engine.generation' in sys.modules)"
    r = subprocess.run([sys.executable, "-c", code], capture_output=True, text=True, check=True)
    assert r.stdout.strip() == "True"


def test_a_wrong_host_and_a_cross_site_post_are_refused(asha):
    assert asha.get("/home", headers={"host": "evil.example"}).status_code == 400
    assert asha.get("/home", headers={"host": "localhost:8100"}).status_code == 200
    for headers in ({"origin": "https://evil.example"}, {"origin": "null"}, {"sec-fetch-site": "cross-site"}):
        assert asha.post(f"/activities/{asha.code}/skip", headers=headers).status_code == 403


def test_every_page_needs_a_paired_device_and_carries_the_security_headers(device):
    client = device()
    for method, path in [("GET", "/home"), ("GET", "/journal"), ("GET", f"/media/{'0' * 64}"), ("POST", "/theme"),
                         ("GET", "/activities/x"), *(("POST", f"/activities/x/{a}") for a in ("open", "finish", "hint", "answer", "skip"))]:
        r = client.request(method, path)
        assert r.status_code == 401 and 'action="/pair"' in r.text, path
        assert "default-src 'none'" in r.headers["content-security-policy"] and "no-store" in r.headers["cache-control"]


# --- P0-06 to P0-10: pairing --------------------------------------------------------------

def test_a_code_works_once_and_expires(device, db_session, clock):
    child = C.add_child(db_session, "Asha", confirmed_age_band=True)
    code = C.create_pairing_code(db_session, child.id)
    assert device().post("/pair", data={"code": code.lower().replace("-", " ")}).status_code == 303
    assert device().post("/pair", data={"code": code}).status_code == 403
    late = C.create_pairing_code(db_session, child.id)
    clock.tick(minutes=10)
    assert device().post("/pair", data={"code": late}).status_code == 403
    old, new = C.create_pairing_code(db_session, child.id), C.create_pairing_code(db_session, child.id)
    assert device().post("/pair", data={"code": old}).status_code == 403
    assert device().post("/pair", data={"code": new}).status_code == 303


def test_five_wrong_codes_lock_pairing_for_ten_minutes(device, db_session, clock):
    child = C.add_child(db_session, "Asha", confirmed_age_band=True)
    client = device()
    for _ in range(5):
        assert "did not work" in client.post("/pair", data={"code": "WRONG"}).text
    good = C.create_pairing_code(db_session, child.id)
    assert "Too many tries" in client.post("/pair", data={"code": good}).text
    clock.tick(minutes=10)
    good = C.create_pairing_code(db_session, child.id)
    assert client.post("/pair", data={"code": good}).status_code == 303


def test_wrong_codes_spread_out_do_not_lock(device, db_session, clock):
    client = device()
    for _ in range(8):
        assert "did not work" in client.post("/pair", data={"code": "WRONG"}).text
        clock.tick(minutes=3)


def test_only_hashes_are_stored_and_the_cookie_is_locked_down(device, db_session):
    child = C.add_child(db_session, "Asha", confirmed_age_band=True)
    code = C.create_pairing_code(db_session, child.id)
    r = device().post("/pair", data={"code": code})
    cookie = r.headers["set-cookie"]
    token = re.match(r"kls_device=([^;]+)", cookie)[1]
    assert all(flag in cookie for flag in ("HttpOnly", "Secure", "SameSite=strict", "Path=/"))
    stored = [db_session.query(LearningPairingCode).one().code_hash, db_session.query(LearningDevice).one().token_hash]
    assert code.replace("-", "") not in stored and token not in stored and all(len(h) == 64 for h in stored)


def test_one_child_cannot_reach_another_childs_activity(asha, device, db_session):
    ravi = device("Ravi")
    # The same released question exists for both, but only Asha has been sent it.
    assert ravi.get(f"/activities/{asha.code}").status_code == 404
    for action in ("open", "hint", "skip", "answer", "finish"):
        r = ravi.post(f"/activities/{asha.code}/{action}", data={"choice": 1, "key": KEY})
        assert r.status_code == 404, action
    sha = image()["sha256"]
    assert asha.get(f"/media/{sha}").content == SVG and ravi.get(f"/media/{sha}").status_code == 404
    assert "Wheels" in asha.get("/journal").text
    assert "Your list starts after your first go." in ravi.get("/journal").text
    assert not answers(db_session)


def test_the_database_refuses_another_childs_event_and_a_second_outcome(tmp_path):
    from sqlalchemy import event
    engine = create_engine(f"sqlite:///{tmp_path}/fk.db")
    event.listen(engine, "connect", lambda conn, _: conn.execute("PRAGMA foreign_keys=ON"))
    models.Base.metadata.create_all(engine)
    with sessionmaker(engine)() as db:
        code = released(db, check())
        a, b = (C.add_child(db, n, confirmed_age_band=True).id for n in ("Asha", "Ravi"))
        db.add(LearningShown(child_id=a, package_code=code, family="M03-F01", option_order=ORDER, shown_at=K.now()))
        db.commit()
        shown = db.query(LearningShown).one().id
        for fields in (dict(child_id=b, seq=1, type="open"), dict(child_id=a, seq=2, type="skip")):
            db.add(LearningEvent(shown_id=shown, package_code=code, at=K.now(), **fields))
            if fields["child_id"] == a:
                db.add(LearningEvent(child_id=a, seq=1, type="answer", shown_id=shown, package_code=code, at=K.now()))
            with pytest.raises(IntegrityError):
                db.commit()
            db.rollback()


def test_disconnect_pause_expiry_and_age_band_all_take_effect_on_the_next_request(asha, db_session, clock):
    child = db_session.query(LearningChild).one()
    assert asha.get("/home").status_code == 200
    C.set_status(db_session, child.id, "paused")
    assert asha.get("/home").status_code == 403
    assert asha.post(f"/activities/{asha.code}/answer", data={"choice": 1, "key": KEY}).status_code == 403
    assert answers(db_session) == []
    C.set_status(db_session, child.id, "active")
    child.age_band = "10-12"
    db_session.commit()
    assert asha.get("/home").status_code == 403
    child.age_band = C.AGE_BAND
    db_session.commit()
    assert asha.get("/home").status_code == 200
    clock.tick(days=90)
    assert asha.get("/home").status_code == 401
    clock.tick(days=-90)
    C.revoke_device(db_session, C.devices(db_session, child.id)[0].id)
    assert asha.post(f"/activities/{asha.code}/skip").status_code == 401


def test_a_paused_child_reads_about_a_break_and_the_tablet_can_go_to_another_child(asha, device, db_session):
    C.set_status(db_session, db_session.query(LearningChild).one().id, "paused")
    page = asha.get("/home").text
    assert "Taking a break" in page and "nothing you did is lost" in page and "Asha" not in page
    assert "needs a code" not in page
    for path in ("/journal", "/again", f"/activities/{asha.code}", f"/media/{image()['sha256']}"):
        r = asha.get(path)
        assert r.status_code == 403 and "Taking a break" in r.text
    assert 'action="/pair"' in page and 'name="code"' in page and 'id="code-help"' in page
    wrong = asha.post("/pair", data={"code": "WRONG-CODE"})
    assert wrong.status_code == 403 and "Taking a break" in wrong.text and "did not work" in wrong.text
    assert "<details class=\"leave\" open>" in wrong.text and 'aria-describedby="code-help code-error"' in wrong.text
    assert wrong.text.count('id="code-error"') == 1
    ravi = C.add_child(db_session, "Ravi", confirmed_age_band=True)
    assert asha.post("/pair", data={"code": C.create_pairing_code(db_session, ravi.id)}).status_code == 303
    assert "Hello, Ravi" in asha.get("/home").text
    # A tablet that was disconnected, or never connected, learns nothing about a pause.
    assert "needs a code" in device().get("/home").text
    assert "needs a code" in device().post("/pair", data={"code": "WRONG-CODE"}).text
    assert "needs a code" in asha.post("/pair", data={"code": "WRONG-CODE"}).text


# --- P0-16, P0-17: only released content, and never the answer early ------------------------

def test_a_revoked_question_cannot_be_opened_answered_or_streamed(asha, db_session):
    P.revoke(db_session, asha.code, reason="content_error")
    assert asha.get(f"/activities/{asha.code}").status_code == 404
    for action in ("open", "hint", "skip", "answer"):
        assert asha.post(f"/activities/{asha.code}/{action}", data={"choice": 1, "key": KEY}).status_code == 404
    assert asha.get(f"/media/{image()['sha256']}").status_code == 404
    assert not answers(db_session) and offered(asha) not in (None, asha.code)


def test_nothing_sent_before_answering_gives_the_answer_away(asha, db_session):
    page = f"/activities/{asha.code}"
    before = asha.get(page).text + asha.get("/home").text + asha.get("/journal").text
    before, keys = re.subn(r'name="key" value="[\w-]+"', "", before)  # random, so it can contain "o1" by chance
    assert keys == 1
    for secret in ("A helpful clue.", "Because of this.", "correct", "o1", "o2", "o3", "The answer", "Test drawing"):
        assert secret not in before, secret
    assert asha.post(f"{page}/answer", data={"choice": 9, "key": KEY}).status_code == 422
    asha.post(f"{page}/hint")
    hinted = asha.get(page).text
    assert "A helpful clue." in hinted and "Because of this." not in hinted and "The answer" not in hinted
    asha.post(f"{page}/answer", data={"choice": 1, "key": KEY})
    after = asha.get(page).text
    assert "Because of this." in after and "<strong>word 2</strong>" in after


# --- P0-18 to P0-23: scoring ----------------------------------------------------------------

def test_the_same_key_gives_one_answer_and_another_key_is_refused(asha, db_session):
    url = f"/activities/{asha.code}/answer"
    for choice in (3, 3, 1):
        assert asha.post(url, data={"choice": choice, "key": KEY}).status_code == 303
    r = asha.post(url, data={"choice": 1, "key": "z" * 22})
    assert r.status_code == 409 and "already answered" in r.text
    assert asha.post(f"/activities/{asha.code}/skip").status_code == 409
    (event,) = answers(db_session)
    assert (event.option_id, event.correct, event.assisted) == ("o2", True, False)


def test_a_key_cannot_be_reused_on_another_question(asha, db_session):
    asha.post(f"/activities/{asha.code}/answer", data={"choice": 3, "key": KEY})
    second = start(asha)
    assert second != asha.code
    assert asha.post(f"/activities/{second}/answer", data={"choice": 3, "key": KEY}).status_code == 409
    assert len(answers(db_session)) == 1


def test_two_answers_at_once_give_one_result(tmp_path):
    """Without the row lock (SQLite has none), the database key still allows one answer."""
    engine = create_engine(f"sqlite:///{tmp_path}/race.db", connect_args={"timeout": 20})
    models.Base.metadata.create_all(engine)
    Session = sessionmaker(engine, autoflush=False)
    with Session() as db:
        code = content(db, 1)[0]
        child = C.add_child(db, "Asha", confirmed_age_band=True)
        first = play.next_activity(db, child).code
        play.open_activity(db, child, first)
        play.finish_lesson(db, child, first)
        play.open_activity(db, child, code)
        child_id = child.id
    barrier, results = threading.Barrier(2), []

    def send(choice):
        with Session() as db:
            child = C.get_child(db, child_id)
            barrier.wait()
            try:
                play.answer(db, child, code, choice=choice, key=str(choice) * 22)
                results.append("ok")
            except (play.Conflict, IntegrityError):
                results.append("conflict")

    threads = [threading.Thread(target=send, args=(n,)) for n in (1, 3)]
    [t.start() for t in threads]
    [t.join() for t in threads]
    assert sorted(results) == ["conflict", "ok"]
    with Session() as db:
        assert len(answers(db)) == 1


def test_reloading_changes_nothing(asha, db_session):
    def state():
        return db_session.query(LearningShown).count(), db_session.query(LearningEvent).count()
    before, page = state(), asha.get(f"/activities/{asha.code}").text
    asha.post(f"/activities/{asha.code}/open")
    again = asha.get(f"/activities/{asha.code}").text
    options = re.compile(r"word \d")
    assert options.findall(page) == options.findall(again) == ["word 3", "word 1", "word 2"]
    assert state() == before and offered(asha) == asha.code


def test_a_hint_marks_the_answer_as_assisted(asha, db_session):
    for _ in range(2):
        asha.post(f"/activities/{asha.code}/hint")
    asha.post(f"/activities/{asha.code}/answer", data={"choice": 3, "key": KEY})
    asha.post(f"/activities/{asha.code}/hint")
    (event,) = answers(db_session)
    assert event.correct and event.assisted
    assert db_session.query(LearningEvent).filter(LearningEvent.type == "hint").count() == 1


def test_a_skip_is_not_a_wrong_answer_and_the_family_is_seen(asha, db_session):
    for _ in range(2):
        assert asha.post(f"/activities/{asha.code}/skip").status_code == 303
    assert "Because of this." in asha.get(f"/activities/{asha.code}").text
    assert asha.post(f"/activities/{asha.code}/answer", data={"choice": 3, "key": KEY}).status_code == 409
    assert not answers(db_session)
    assert db_session.query(LearningEvent).filter(LearningEvent.type == "skip").one().correct is None
    assert offered(asha) not in (None, asha.code)


def test_one_lesson_per_sitting_and_two_new_questions_per_skill_per_day(device, db_session, clock):
    content(db_session, skill="G01")
    content(db_session, skill="L02")
    client = device("Asha")
    for _ in range(2):  # G01, then L02 once a new sitting allows its lesson
        learn(client)
        for _ in range(2):
            client.post(f"/activities/{start(client)}/skip")
        assert "All done for today" in client.get("/home").text
        clock.tick(minutes=30)
    assert offered(client) is None
    clock.tick(days=1)
    client.post(f"/activities/{start(client)}/skip")
    assert offered(client)


def test_the_fourth_question_in_a_sitting_is_not_offered(device, db_session, clock):
    content(db_session, 5, skill="G01")
    second = content(db_session, 5, skill="L02")
    client = device("Asha")
    learn(client)
    clock.tick(minutes=30)
    client.post(f"/activities/{start(client)}/skip")
    clock.tick(minutes=1)
    client.post(f"/activities/{start(client)}/skip")
    clock.tick(minutes=1)
    learn(client)
    client.post(f"/activities/{start(client)}/skip")
    assert offered(client) is None
    assert client.post(f"/activities/{second[1]}/open").status_code == 404
    clock.tick(minutes=30)
    assert offered(client) == second[1]


def test_a_question_left_open_can_still_be_answered_and_a_left_lesson_comes_back(device, db_session, clock):
    content(db_session)
    client = device("Asha")
    code = start(client)
    assert "G01 screen 1." in client.get(f"/activities/{code}").text
    assert "G01 screen 2." in client.get(f"/activities/{code}?screen=2").text
    assert client.get(f"/activities/{code}?screen=3").status_code == 404
    clock.tick(hours=2)
    assert "G01 screen 2." in client.get(f"/activities/{code}?screen=2").text and offered(client) == code  # it may stay on screen for long
    learn(client)
    question = start(client)
    clock.tick(hours=2)
    assert client.post(f"/activities/{question}/answer", data={"choice": 3, "key": KEY}).status_code == 303
    assert "You got it" in client.get(f"/activities/{question}").text


def test_only_the_offered_activity_opens_and_later_stages_wait_for_b5(device, db_session):
    codes = content(db_session, 2)
    later = released(db_session, check("G01-F08", role="TRANSFER", covers=["wheel"]))
    locked = released(db_session, lesson("M03-F90"))  # M03 needs M01
    client = device("Asha")
    for code in (codes[0], later, locked):
        assert client.post(f"/activities/{code}/open").status_code == 404
    learn(client)
    assert client.post(f"/activities/{codes[1]}/open").status_code == 404
    for _ in codes:
        client.post(f"/activities/{start(client)}/skip")
    assert offered(client) is None


def test_a_learning_day_follows_the_household_clock(clock):
    evening = clock.at.replace(hour=18, minute=29)  # 23:59 in India
    assert play.learning_day(evening) != play.learning_day(evening + timedelta(minutes=1))


def test_the_households_date_is_used_even_when_the_server_is_a_day_behind(clock, db_session):
    clock.at = datetime(2026, 12, 27, 19, 30, tzinfo=timezone.utc)  # 01:00 on the 28th in India
    code = add(db_session)
    P.approve_as_educator(db_session, [code], name="A. Teacher", qualification="B.Ed.",
                          approved_on=date(2026, 12, 28), reply=code)
    with pytest.raises(P.PackageError, match="future"):
        P.approve_as_educator(db_session, [code], name="A. Teacher", qualification="B.Ed.",
                              approved_on=date(2026, 12, 29), reply=code)
    assert C.add_child(db_session, "Asha", confirmed_age_band=True).band_confirmed_on == date(2026, 12, 28)


def test_changing_the_pictures_does_not_lose_a_half_done_lesson(device, db_session):
    content(db_session)
    released(db_session, lesson("G01-F90", theme="railway"))
    client = device("Asha")
    code = start(client)
    client.post("/theme", data={"theme": "railway"})
    assert offered(client) == code


def test_a_malformed_request_gets_a_page_not_an_error_dump(asha):
    for r in (asha.get(f"/activities/{asha.code}?screen=x"),
              asha.post(f"/activities/{asha.code}/answer", data={"choice": "x", "key": KEY})):
        assert r.status_code == 422 and r.headers["content-type"].startswith("text/html") and "/home" in r.text


def test_skills_are_labelled_by_what_was_tested():
    assert play.SKILL_NAMES["M03"].endswith("without carrying") and play.SKILL_NAMES["M04"].endswith("without borrowing")


def test_the_child_sees_no_scores_and_can_choose_a_released_theme(asha, db_session):
    asha.post(f"/activities/{asha.code}/answer", data={"choice": 1, "key": KEY})
    text = asha.get("/journal").text + asha.get("/home").text
    assert not re.search(r"wrong|score|streak|%|correct", text, re.I) and "Pictures" not in text
    assert asha.post("/theme", data={"theme": "railway"}).status_code == 404
    released(db_session, lesson("G01-F90", theme="railway"))
    assert "Railway" in asha.get("/home").text
    assert asha.post("/theme", data={"theme": "railway"}).status_code == 303
    assert db_session.query(LearningChild).one().theme == "railway"


# --- parent screens -------------------------------------------------------------------------

def test_the_parent_adds_a_child_pairs_and_disconnects_a_device(device, db_session):
    operator_app.dependency_overrides[get_db] = lambda: db_session
    url = "/api/learning/children"
    try:
        with TestClient(operator_app, follow_redirects=False) as parent:
            for bad in ({"alias": "Asha Rao", "confirmed": "true"}, {"alias": "Asha"}, {"alias": "", "confirmed": "true"}):
                assert parent.post(url, data=bad).status_code == 409
            assert parent.post(url, data={"alias": "Asha", "confirmed": "true"}).status_code == 303
            assert parent.post(url, data={"alias": "asha", "confirmed": "true"}).status_code == 409
            child = db_session.query(LearningChild).one()
            r = parent.post(f"{url}/{child.id}/pairing-code")
            code = re.search(r"[A-Z2-9]{4}-[A-Z2-9]{4}", r.text)[0]
            assert r.headers["cache-control"] == "no-store" and code not in parent.get(url).text
            tablet = device()
            assert tablet.post("/pair", data={"code": code}).status_code == 303
            assert "Hello, Asha" in tablet.get("/home").text
            shown = db_session.query(LearningDevice).one()
            assert parent.post(f"/api/learning/devices/{shown.id}/revoke").status_code == 303
            assert tablet.get("/home").status_code == 401
            assert "No connected device" in parent.get(url).text
            assert parent.post(f"{url}/{child.id}/status", data={"status": "paused"}).status_code == 303
            assert parent.post(f"{url}/{child.id}/pairing-code").status_code == 409
            assert parent.post(f"{url}/{child.id}/status", data={"status": "gone"}).status_code == 409
            for path in (f"{url}/99/pairing-code", f"{url}/99/status", "/api/learning/devices/99/revoke"):
                assert parent.post(path, data={"status": "paused"}).status_code == 404
    finally:
        operator_app.dependency_overrides.clear()


MP4_BYTES = b"\x00\x00\x00\x18ftypmp42\x00\x00\x00\x00" + b"x" * 10


def test_a_lesson_video_with_captions_renders_a_track(device, db_session):
    """The narration is baked into the video, so without a <track> a deaf or hard-of-hearing child
    gets no lesson content at all. It must sit INSIDE the <video>, not beside it."""
    vtt = b"WEBVTT\n\n00:00:00.000 --> 00:00:01.000\nHello.\n"
    v = video(data=MP4_BYTES)
    captions = {"kind": "captions", "sha256": hashlib.sha256(vtt).hexdigest(),
                "alt": "what the video says, as text", "rights": "Test"}
    content = lesson("M01-F91", scenes=[
        {"scene_id": "s1", "kind": "teach", "text": "Watch this.", "narration": "Watch this.",
         "media": [v, captions]},
        {"scene_id": "s2", "kind": "teach", "text": "All done.", "narration": "All done.", "media": []},
    ])
    P.import_bundle(db_session, bundle(content, media=(MP4_BYTES, vtt)))
    code = P.version_code(content)
    approve(db_session, code)
    P.release(db_session, code)

    tablet = device("Priya")
    assert tablet.post(f"/activities/{code}/open").status_code == 303
    page = tablet.get(f"/activities/{code}").text
    assert f'src="/media/{captions["sha256"]}"' in page
    assert 'kind="captions"' in page
    video_tag = page.split("<video", 1)[1].split("</video>", 1)[0]
    assert "<track" in video_tag, "the track must be inside the video element"
    assert tablet.get(f"/media/{captions['sha256']}").headers["content-type"].startswith("text/vtt")


def test_a_whole_sitting_writes_nothing_about_the_child_to_the_logs(asha, caplog):
    """Retention has to mean the database, not the database plus whatever the logs kept.

    A test rather than a habit: nothing today logs an answer, and this is what notices when something
    starts to. The child's alias, what they picked, and whether they were right are all checked."""
    import logging

    caplog.set_level(logging.DEBUG)
    code = asha.code
    asha.post(f"/activities/{code}/hint")
    asha.post(f"/activities/{code}/answer", data={"choice": 1, "key": KEY})
    asha.get("/home")
    asha.get("/journal")

    logged = "\n".join(r.getMessage() for r in caplog.records)
    for leaked in ("Asha", "correct", "o1", "o2", "o3"):
        assert leaked not in logged, f"{leaked!r} reached the logs:\n{logged}"


def test_media_answers_a_byte_range_so_a_video_can_play_and_seek(asha, db_session):
    """A lesson IS a video: Safari asks for one range up front and gives up on a 200 carrying the
    whole file, so without this a multi-MB lesson will not play or seek at all.

    Through the route, so it tests whatever is serving it (api/learning_media.py) rather than a
    helper of its own — the parent screens serve the same bytes through the same function."""
    sha = hashlib.sha256(SVG).hexdigest()
    whole = asha.get(f"/media/{sha}")
    assert whole.status_code == 200
    assert whole.headers["accept-ranges"] == "bytes"
    assert whole.content == SVG

    part = asha.get(f"/media/{sha}", headers={"Range": "bytes=2-5"})
    assert part.status_code == 206
    assert part.content == SVG[2:6]
    assert part.headers["content-range"] == f"bytes 2-5/{len(SVG)}"

    open_ended = asha.get(f"/media/{sha}", headers={"Range": "bytes=3-"})
    assert open_ended.status_code == 206 and open_ended.content == SVG[3:]

    suffix = asha.get(f"/media/{sha}", headers={"Range": "bytes=-4"})
    assert suffix.status_code == 206 and suffix.content == SVG[-4:]

    # A header no media element would send, or one we cannot honour as asked, is answered WHOLE
    # rather than refused: losing a lesson to a header the child did not type is worse than an
    # over-generous answer. A range that merely runs past the end is clamped, not refused.
    for odd in ("bytes=5-2", "items=0-1", "bytes=0-1,4-5", "bytes=x-y", "nonsense"):
        assert asha.get(f"/media/{sha}", headers={"Range": odd}).status_code == 200, odd
    far = asha.get(f"/media/{sha}", headers={"Range": f"bytes=0-{len(SVG) + 99}"})
    assert far.status_code == 206 and far.content == SVG

    # A start past the end is the one case that IS refused, which is what 416 is for: answering it
    # with the whole file would have a player believe it received the part it asked for.
    past = asha.get(f"/media/{sha}", headers={"Range": "bytes=9999-"})
    assert past.status_code == 416 and past.headers["content-range"] == f"bytes */{len(SVG)}"


def test_a_video_lesson_scene_renders_a_video_tag(device, db_session):
    from test_learning_packages import approve, bundle
    v = video(data=MP4_BYTES)
    content = lesson("M01-F90", scenes=[
        {"scene_id": "s1", "kind": "teach", "text": "Watch this.", "narration": "Watch this.",
         "media": [v]},
        {"scene_id": "s2", "kind": "teach", "text": "All done.", "narration": "All done.", "media": []},
    ])
    P.import_bundle(db_session, bundle(content, media=(MP4_BYTES,)))
    code = P.version_code(content)
    approve(db_session, code)
    P.release(db_session, code)

    tablet = device("Priya")
    assert tablet.post(f"/activities/{code}/open").status_code == 303
    page = tablet.get(f"/activities/{code}").text
    assert f'<video controls playsinline preload="metadata" src="/media/{v["sha256"]}"' in page
    assert f'aria-label="Watch: {v["alt"]}"' in page
    # A video that will not play must say so in words rather than showing a black box.
    assert "This video will not play on this tablet" in page
    part = tablet.get(f"/media/{v['sha256']}", headers={"Range": "bytes=0-1"})
    assert part.status_code == 206 and part.content == MP4_BYTES[:2]
    assert part.headers["content-range"] == f"bytes 0-1/{len(MP4_BYTES)}"
