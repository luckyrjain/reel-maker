# ruff: noqa: F811 -- pytest fixtures are imported by name
"""Evidence stages, what comes next, and the progress views: P0-25 to P0-34 and P0-43 of
docs/specs/2026-12-learning-p0-build-spec.md. Content is invented (see test_learning_packages.py)."""
import itertools
import random
import re
from datetime import datetime, timedelta, timezone

import pytest
from fastapi.testclient import TestClient

from api.db import get_db
from api.main import app as operator_app
from api.models import LearningChild, LearningEvent, LearningShown
from engine.learning import clock as K
from engine.learning import evidence as E
from engine.learning import packages as P
from engine.learning import play
from test_child_app import KEY, clock, device, offered, start  # noqa: F401
from test_learning_packages import _media_dir, check, lesson, released  # noqa: F401

DAY = timedelta(days=1)
HOUR = timedelta(hours=1)
T0 = datetime(2026, 1, 5, 6, 30, tzinfo=timezone.utc)  # noon in the household


def ans(correct, at, role="ACQUIRE", **kw):
    return E.Fact(type="answer", at=at, skill=kw.pop("skill", "M01"), kind="CHECK", role=role,
                  correct=correct, assisted=kw.pop("assisted", False), **kw)


def stage(*facts, skill="M01"):
    return E.replay(facts)[skill].stage


INDEPENDENT = (ans(True, T0), ans(True, T0), ans(True, T0 + DAY))
APPLIED = (*INDEPENDENT, ans(True, T0 + DAY, "TRANSFER"))


# --- section 7: stages ---------------------------------------------------------------------

def test_the_stages_in_order():
    assert stage() == "Not introduced"
    assert stage(E.Fact("open", T0, "M01", "LESSON")) == "Exploring"
    assert stage(ans(False, T0)) == "Exploring"
    assert stage(ans(True, T0, assisted=True)) == "Developing"
    assert stage(*INDEPENDENT) == "Independent"
    assert stage(*APPLIED) == "Applied"
    assert stage(*APPLIED, ans(True, T0 + 8 * DAY, "DELAYED")) == "Retained"


@pytest.mark.parametrize("results,expected", [
    ([(1, 0), (1, 0), (1, 0)], "Developing"),                # P0-26: one day
    ([(0, 0), (1, 0), (1, 1)], "Independent"),               # P0-27
    ([(1, 0), (1, 1)], "Developing"),                        # only two answers
    ([(1, 0), (1, 1), (0, 2)], "Developing"),
    ([(1, 0), (0, 1), (1, 2)], "Developing"),
    ([(0, 0), (0, 0), (1, 1), (1, 1), (1, 2)], "Independent"),
])
def test_independent_needs_the_last_two_right_on_different_days(results, expected):
    assert stage(*(ans(bool(ok), T0 + d * DAY) for ok, d in results)) == expected


def test_a_day_is_the_households_day():
    late = datetime(2026, 1, 5, 18, 29, tzinfo=timezone.utc)  # 23:59 in India
    assert stage(ans(True, T0), ans(True, late), ans(True, late + timedelta(minutes=1))) == "Independent"
    assert stage(ans(True, T0), ans(True, late - HOUR), ans(True, late)) == "Developing"


def test_assisted_answers_and_skips_never_count_as_fresh():
    assert stage(ans(True, T0), ans(True, T0), ans(True, T0 + DAY, assisted=True)) == "Developing"
    skipped = E.Fact("skip", T0 + DAY, "M01", "CHECK", "ACQUIRE")
    assert stage(ans(True, T0), ans(True, T0), skipped) == "Developing"
    assert stage(ans(True, T0), ans(True, T0), skipped, ans(True, T0 + DAY)) == "Independent"


def test_later_wrong_answers_flag_but_never_lower_a_stage():
    wrong = [ans(False, T0 + n * DAY) for n in (2, 3)]
    one, two = E.replay([*INDEPENDENT, wrong[0]])["M01"], E.replay([*INDEPENDENT, *wrong])["M01"]
    assert (one.needs_practice, two.needs_practice) == (False, True) and two.stage == "Independent"
    assert not E.replay([*INDEPENDENT, wrong[0], ans(True, T0 + 2 * DAY), wrong[1]])["M01"].needs_practice
    helped = E.replay([*INDEPENDENT, *wrong, ans(True, T0 + 4 * DAY, assisted=True)])["M01"]
    assert helped.needs_practice
    assert not E.replay([*INDEPENDENT, *wrong, ans(True, T0 + 4 * DAY, "TRANSFER")])["M01"].needs_practice


def test_wrong_answers_before_independent_do_not_flag():
    wrong = [ans(False, T0), ans(False, T0)]
    assert not E.replay(wrong)["M01"].needs_practice
    assert not E.replay([*wrong, *INDEPENDENT])["M01"].needs_practice


def test_transfer_counts_only_after_independent():
    assert stage(ans(True, T0, "TRANSFER"), *INDEPENDENT) == "Independent"
    assert stage(*INDEPENDENT, ans(False, T0 + DAY, "TRANSFER")) == "Independent"
    assert stage(*INDEPENDENT, ans(True, T0 + 9 * DAY, "DELAYED")) == "Independent"


@pytest.mark.parametrize("after,taught_before,expected", [
    (timedelta(hours=168), None, "Retained"), (timedelta(hours=167, minutes=59), None, "Applied"),
    (timedelta(hours=200), 24 * HOUR, "Retained"), (timedelta(hours=200), 23 * HOUR, "Applied"),
])
@pytest.mark.parametrize("teaching", [("hint", "CHECK"), ("skip", "CHECK"), ("open", "LESSON"), ("finish", "LESSON")])
def test_retained_needs_a_week_and_a_day_without_teaching(after, taught_before, expected, teaching):
    at = T0 + DAY + after
    extra = [E.Fact(teaching[0], at - taught_before, "M01", teaching[1])] if taught_before else []
    assert stage(*APPLIED, *extra, ans(True, at, "DELAYED")) == expected


def test_g01_needs_all_three_parts():
    def g(part, at):
        return ans(True, at, skill="G01", covers=frozenset(part))
    without_wheel = [g(["axle"], T0), g(["ramp"], T0), g(["axle"], T0 + DAY), g(["ramp"], T0 + 2 * DAY)]
    assert stage(*without_wheel, skill="G01") == "Developing"
    wrong = ans(False, T0 + 3 * DAY, skill="G01", covers=frozenset(["wheel"]))
    assert stage(*without_wheel, wrong, skill="G01") == "Developing"
    assert stage(*without_wheel, g(["wheel"], T0 + 3 * DAY), skill="G01") == "Independent"


def oracle(facts):
    """Section 7 written a second time, by scanning lists instead of keeping state."""
    if not facts:
        return "Not introduced"
    fresh = [(i, f) for i, f in enumerate(facts) if f.type == "answer" and f.valid and not f.assisted]
    independent = next((i for i, _ in fresh if _independent([f for j, f in fresh if j <= i])), None)
    if independent is None:
        return "Developing" if any(f.type == "answer" and f.valid and f.correct for f in facts) else "Exploring"
    applied = next((i for i, f in fresh if i > independent and f.role == "TRANSFER" and f.correct), None)
    if applied is None:
        return "Independent"
    for i, f in fresh:
        if i > applied and f.role == "DELAYED" and f.correct and f.at - facts[independent].at >= timedelta(hours=168):
            teaching = [g.at for g in facts[:i] if g.kind == "LESSON" or g.type in ("hint", "answer", "skip")]
            if f.at - max(teaching) >= timedelta(hours=24):
                return "Retained"
    return "Applied"


def _independent(fresh):
    if fresh[-1].role != "ACQUIRE":
        return False
    acquire = [f for f in fresh if f.role == "ACQUIRE"]
    return (len(acquire) >= 3 and acquire[-1].correct and acquire[-2].correct
            and K.learning_day(acquire[-1].at) != K.learning_day(acquire[-2].at))


def test_replaying_agrees_with_a_second_implementation_at_every_step():
    rng, seen = random.Random(7), set()
    for _ in range(3000):
        at, facts, live = T0, [], E.Skill("M01")
        for _ in range(rng.randint(1, 14)):
            at += rng.choice([timedelta(0), HOUR, 20 * HOUR, DAY, 7 * DAY])
            kind = rng.choice(["answer"] * 6 + ["hint", "skip", "lesson"])
            if kind == "answer":
                fact = ans(rng.random() < .8, at, rng.choice(["ACQUIRE", "ACQUIRE", "TRANSFER", "DELAYED"]),
                           assisted=rng.random() < .1, valid=rng.random() > .1)
            else:
                fact = E.Fact("open" if kind == "lesson" else kind, at, "M01", "LESSON" if kind == "lesson" else "CHECK")
            facts.append(fact)
            live.apply(fact)
            assert live.stage == stage(*facts) == oracle(facts)
            seen.add(live.stage)
    assert seen == set(E.STAGES) - {"Not introduced"}


def test_the_guessing_odds_told_to_the_parent():
    def reached(n):
        days = [d // 2 for d in range(n)]  # two questions a day
        hits = 0
        for picks in itertools.product([1, 0, 0], repeat=n):
            hits += stage(*(ans(bool(p), T0 + d * DAY) for p, d in zip(picks, days))) == "Independent"
        return hits / 3 ** n
    assert reached(3) == pytest.approx(1 / 9) and reached(5) < .27


# --- section 8: what comes next -------------------------------------------------------------

def stock(db, skill, acquire=5, transfer=3, delayed=3, parts=("wheel", "axle", "ramp")):
    released(db, lesson(f"{skill}-F90"))
    codes, n = {}, 0
    for role, count in (("ACQUIRE", acquire), ("TRANSFER", transfer), ("DELAYED", delayed)):
        for i in range(count):
            n += 1
            extra = {"covers": [parts[i % len(parts)]] if role == "ACQUIRE" else ["wheel"]} if skill == "G01" else {}
            codes[released(db, check(f"{skill}-F{n:02}", role=role, prompt=f"{skill} {role} {i}?", **extra))] = (skill, role)
    return codes


def role_of(db, code):
    package = P.get_package(db, code)
    return package.skill, package.role or "LESSON"


def do(client, db, correct=True, **checks):
    """Open what is offered and answer it. Returns (skill, role)."""
    code = start(client)
    skill, role = role_of(db, code)
    if role == "LESSON":
        client.post(f"/activities/{code}/finish")
    else:  # o2 is right and is shown third
        r = client.post(f"/activities/{code}/answer", data={"choice": 3 if correct else 1, "key": f"{KEY}{code[:8]}"})
        assert r.status_code == 303
    return skill, role


@pytest.fixture()
def parent(db_session):
    operator_app.dependency_overrides[get_db] = lambda: db_session
    with TestClient(operator_app, follow_redirects=False) as c:
        yield c
    operator_app.dependency_overrides.clear()


def page(parent, db):
    r = parent.get(f"/api/learning/children/{db.query(LearningChild).first().id}/progress")
    assert r.status_code == 200
    return r.text


def to_independent(client, db, clock, skill="M01"):
    assert do(client, db) == (skill, "LESSON")
    assert [do(client, db), do(client, db)] == [(skill, "ACQUIRE")] * 2
    clock.tick(days=1)
    assert do(client, db) == (skill, "ACQUIRE")


def test_a_skill_walks_through_every_stage(device, db_session, clock, parent):
    stock(db_session, "M01")
    client = device("Asha")
    assert "No evidence yet" in page(parent, db_session) and "0 of" not in page(parent, db_session)
    do(client, db_session)
    do(client, db_session), do(client, db_session)
    assert offered(client) is None and "Early evidence</strong>" not in page(parent, db_session)
    clock.tick(days=1)
    assert do(client, db_session) == ("M01", "ACQUIRE")
    text = page(parent, db_session)
    assert "<strong>Early evidence</strong>" in text and "Practice: 3 of 3 correct" in text and "Independent" not in text
    assert do(client, db_session, correct=False) == ("M01", "TRANSFER")
    assert do(client, db_session) == ("M01", "TRANSFER")
    assert offered(client) is None and "<strong>Used in a new way</strong>" in page(parent, db_session)
    assert "memory question can come from" in page(parent, db_session)
    clock.tick(hours=167, minutes=59)
    assert offered(client) is None
    clock.tick(minutes=1)
    assert do(client, db_session) == ("M01", "DELAYED")
    text = page(parent, db_session)
    assert "<strong>Remembered later</strong>" in text and "Using it in a new way: 1 of 2 correct" in text
    assert offered(client) is None and "%" not in re.sub(r"<head>.*</head>|style=\"[^\"]*\"", "", text, flags=re.S)


@pytest.mark.parametrize("hours,expected", [(23, None), (24, "DELAYED")])
def test_a_wrong_memory_answer_waits_a_day_for_the_next(device, db_session, clock, hours, expected):
    stock(db_session, "M01")
    client = device("Asha")
    to_independent(client, db_session, clock)
    do(client, db_session)
    clock.tick(days=8)
    assert do(client, db_session, correct=False) == ("M01", "DELAYED")
    clock.tick(hours=hours)
    code = offered(client)
    assert (code and role_of(db_session, code)[1]) == expected


def test_a_skill_waits_for_its_prerequisite(device, db_session, clock, parent):
    stock(db_session, "M01")
    locked = stock(db_session, "M03")
    client = device("Asha")
    assert "Opens after early evidence in: Count to 20" in page(parent, db_session)
    for _ in range(3):
        assert do(client, db_session)[0] == "M01"
    clock.tick(hours=1)  # a new sitting has room for a lesson, but M03 is still closed
    assert offered(client) is None
    assert client.post(f"/activities/{next(iter(locked))}/open").status_code == 404
    clock.tick(days=1)
    do(client, db_session)
    do(client, db_session)
    assert do(client, db_session) == ("M03", "LESSON")


def test_two_wrong_answers_bring_practice_first(device, db_session, clock, parent):
    stock(db_session, "M01")
    client = device("Asha")
    to_independent(client, db_session, clock)
    do(client, db_session, correct=False), do(client, db_session, correct=False)
    assert "Needs practice" in page(parent, db_session)
    clock.tick(hours=1)
    assert do(client, db_session) == ("M01", "ACQUIRE")
    assert "Needs practice" not in page(parent, db_session)
    assert role_of(db_session, offered(client)) == ("M01", "TRANSFER")


def test_g01_serves_an_unproved_part_first(device, db_session, clock, parent):
    released(db_session, lesson("G01-F90"))
    for n, part in enumerate(("wheel", "wheel", "axle", "ramp"), 1):
        released(db_session, check(f"G01-F0{n}", prompt=f"Find the {part} {n}.", covers=[part]))
    client = device("Asha")
    do(client, db_session)
    do(client, db_session), do(client, db_session)
    shown = {f for (f,) in db_session.query(LearningShown.family) if f}
    assert shown == {"G01-F01", "G01-F03"}
    assert "Still to be answered correctly: ramp" in page(parent, db_session)
    clock.tick(days=1)
    do(client, db_session, correct=False)
    assert "Needs new questions about: ramp" in page(parent, db_session)


def test_running_out_of_questions_is_said_and_something_else_is_offered(device, db_session, clock, parent):
    stock(db_session, "L02")
    stock(db_session, "G01", acquire=1)
    client = device("Asha")
    assert [do(client, db_session)[0] for _ in range(2)] == ["G01", "G01"]
    assert "Needs new questions (practice)" in page(parent, db_session)
    clock.tick(hours=1)
    assert do(client, db_session) == ("L02", "LESSON")


def test_the_parent_can_move_an_offer_to_the_front(device, db_session, parent):
    stock(db_session, "G01")
    other = stock(db_session, "M01")
    client = device("Asha")
    child = db_session.query(LearningChild).one()
    url = f"/api/learning/children/{child.id}/next"
    pick = re.search(r'name="code" value="(\w+)"', page(parent, db_session))[1]
    assert role_of(db_session, pick) == ("M01", "LESSON") and role_of(db_session, offered(client))[0] == "G01"
    for bad in ("x", next(iter(other))):
        assert parent.post(url, data={"code": bad}).status_code == 404
    assert parent.post(url, data={"code": pick}).status_code == 303
    assert do(client, db_session) == ("M01", "LESSON")
    db_session.refresh(child)
    assert child.next_code is None


def test_an_unfinished_question_is_the_only_offer_for_its_skill(device, db_session):
    stock(db_session, "M01")
    client = device("Asha")
    do(client, db_session)
    code = start(client)
    offers = play.plan(db_session, db_session.query(LearningChild).one()).offers
    assert [(o.package.code, o.reason) for o in offers] == [(code, "Not finished yet")]


def test_a_lesson_left_for_later_comes_back_in_the_chosen_pictures(device, db_session, clock):
    stock(db_session, "M01")
    railway = released(db_session, lesson("M01-F90", theme="railway"))
    client = device("Asha")
    neutral = start(client)
    client.post("/theme", data={"theme": "railway"})
    assert offered(client) == neutral
    clock.tick(minutes=30)
    assert offered(client) == railway


def test_the_parent_sees_what_comes_after_this_sitting(device, db_session, parent):
    stock(db_session, "M01", acquire=0)
    stock(db_session, "G01", acquire=0)
    client = device("Asha")
    do(client, db_session)
    assert offered(client) is None and "First in line" in page(parent, db_session)


def test_practice_can_run_out_after_the_last_stage():
    state = E.replay([*APPLIED, ans(True, T0 + 9 * DAY, "DELAYED")])["M01"]
    assert play._gap(state, [], lambda *_: []) is None
    state.wrong_in_a_row = 2
    assert play._gap(state, [], lambda *_: []) == "Needs new questions (practice)"


def test_the_counts_are_first_tries_without_a_hint():
    row = {"role": "practice", "valid": True, "skipped": False, "assisted": False, "correct": True}
    rows = [row, row | {"correct": False}, row | {"valid": False}, row | {"assisted": True},
            row | {"skipped": True, "correct": None}, row | {"role": "remembering it later"}]
    assert list(play.counts(rows[::-1]).items()) == [("practice", (1, 2)), ("remembering it later", (1, 1))]


# --- EV-5: revoking -------------------------------------------------------------------------

@pytest.mark.parametrize("reason,expected", [("content_error", "Developing"), ("rights", "Independent")])
def test_only_a_wrong_question_takes_its_evidence_away(device, db_session, clock, parent, reason, expected):
    stock(db_session, "M01")
    client = device("Asha")
    to_independent(client, db_session, clock)
    child = db_session.query(LearningChild).one()
    code = db_session.query(LearningEvent).filter(LearningEvent.type == "answer").first().package_code
    P.revoke(db_session, code, reason=reason)
    assert play.plan(db_session, child).skills["M01"].stage == expected
    assert ("Not counted" in page(parent, db_session)) == (reason == "content_error")
    family = P.get_package(db_session, code).family
    again = released(db_session, check(family, prompt="A corrected question?"))
    assert again not in {o.package.code for o in play.plan(db_session, child).offers}  # still seen


def test_a_later_question_left_open_goes_away_with_the_stage_it_needs(device, db_session, clock):
    stock(db_session, "M01")
    client = device("Asha")
    to_independent(client, db_session, clock)
    transfer = start(client)
    assert role_of(db_session, transfer) == ("M01", "TRANSFER") and offered(client) == transfer
    code = db_session.query(LearningEvent).filter(LearningEvent.type == "answer").first().package_code
    P.revoke(db_session, code, reason="content_error")
    clock.tick(days=1)
    assert role_of(db_session, offered(client)) == ("M01", "ACQUIRE")


def test_a_lesson_revoked_for_an_error_is_taught_again(device, db_session, parent):
    stock(db_session, "M01")
    client = device("Asha")
    code = start(client)
    client.post(f"/activities/{code}/finish")
    P.revoke(db_session, code, reason="content_error")
    assert offered(client) is None and "Needs a lesson" in page(parent, db_session)
    fixed = lesson("M01-F90")
    fixed["scenes"][0]["text"] = "Corrected."
    new = released(db_session, fixed)
    assert [o.package.code for o in play.plan(db_session, db_session.query(LearningChild).one()).offers] == [new]


# --- section 9: views -------------------------------------------------------------------------

def test_zero_correct_is_not_the_same_as_no_evidence(device, db_session, parent):
    stock(db_session, "M01"), stock(db_session, "L02")
    client = device("Asha")
    child = db_session.query(LearningChild).one()
    play.pick_next(db_session, child.id, next(o.package.code for o in play.plan(db_session, child).offers
                                              if o.package.skill == "M01"))
    do(client, db_session)
    code = start(client)
    if role_of(db_session, code)[0] != "M01":
        pytest.fail("the skill in progress comes first")
    client.post(f"/activities/{code}/answer", data={"choice": 1, "key": KEY})
    text = page(parent, db_session)
    assert "Practice: 0 of 1 correct" in text and "No evidence yet" in text and "Not correct" in text
    assert "word 3" in text  # what the child chose
    assert "Released skills: 2. With early evidence or more: 0." in text


def test_the_child_sees_what_is_next_and_never_how_it_went(device, db_session):
    stock(db_session, "M01")
    client = device("Asha")
    do(client, db_session)
    do(client, db_session, correct=False)
    text = client.get("/journal").text
    assert "Coming up next" in text and "Counting to 20" in text
    assert not re.search(r"correct|wrong|evidence|practice\b|\d+ of \d+|%", text, re.I)


def test_the_age_band_is_confirmed_twice_a_year_and_leaving_it_stops_everything(device, db_session, clock, parent):
    stock(db_session, "M01")
    client = device("Asha")
    do(client, db_session)
    child = db_session.query(LearningChild).one()
    url, ask = "/api/learning/children", "still 7, 8 or 9"
    child.band_confirmed_on = K.today() - timedelta(days=181)
    db_session.commit()
    assert ask not in parent.get(url).text
    child.band_confirmed_on = K.today() - timedelta(days=182)
    db_session.commit()
    assert ask in parent.get(url).text and "Please confirm" in page(parent, db_session)
    assert parent.post(f"{url}/{child.id}/age-band", data={"in_band": "true"}).status_code == 303
    assert ask not in parent.get(url).text and client.get("/home").status_code == 200
    parent.post(f"{url}/{child.id}/age-band", data={"in_band": "false"})
    assert client.get("/home").status_code == 403 and "outside the age band" in parent.get(url).text
    assert parent.post(f"{url}/{child.id}/pairing-code").status_code == 409
    assert "Exploring" in page(parent, db_session)
    assert parent.get(f"{url}/99/progress").status_code == 404
