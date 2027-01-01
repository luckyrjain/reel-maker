"""Family topics (TOP-1 to TOP-4 of docs/specs/2026-12-learning-p0-build-spec.md): subjects a family adds itself.
The topics here are invented. A real one is private and does not belong in this repository."""
# ruff: noqa: F811  (fixtures imported from the other learning tests)
import re
from datetime import timedelta

import pytest

from api.models import LearningApproval, LearningChild
from engine.learning import backup as B
from engine.learning import clock as K
from engine.learning import evidence as E
from engine.learning import packages as P
from engine.learning import play, ready
from test_child_app import KEY, clock, content, device, learn, offered, start  # noqa: F401
from test_learning_packages import TEACHER, URL, _media_dir, add, ai_report, approve, bundle, check, client, lesson, ok  # noqa: F401

TOPIC = "Kites of <b>Oz</b>"
SHOWN = "Kites of &lt;b&gt;Oz&lt;/b&gt;"


def kite(family="T07-F01", **changes):
    return check(family, topic=TOPIC, **changes)


def kite_lesson(**changes):
    return lesson("T07-F90", topic=TOPIC, **changes)


def by_elder(db, code):
    P.record_preview(db, code)
    P.approve_as_parent(db, code, name="A. Parent", checked_by="Grandma")


def out(db, content):
    code = add(db, content)
    by_elder(db, code)
    P.release(db, code)
    return code


# --- TOP-1 and TOP-2: codes and names ------------------------------------------------------------

@pytest.mark.parametrize("item", [
    check("T07-F01"), lesson("T07-F01"),                          # a topic needs a name
    check("M03-F01", topic="Sums"), lesson("M03-F01", topic="Sums"),  # a school skill may not have one
    check("T07-F01", topic=""), check("T07-F01", topic=" Kites"), check("T07-F01", topic="k" * 61),
    check("T07-F01", topic="Kites\n"), check("T07-F01", topic="\u200b"), check("T07-F01", topic="\u200d"),
    check("T07-F01", topic="K\u202eites"), check("T07-F01", topic=7),
    lesson(skill="T07\n", topic="Kites", scenes=[lesson()["scenes"][0]]), check("T00-F01", topic="Kites"), check("T000-F01", topic="Kites"), check("T007-F01", topic="Kites"), check("T10000-F01", topic="Kites"), check("X01-F01", topic="Kites"),
    kite(family="T08-F01", skill="T07"),
])
def test_a_wrong_code_or_name_is_refused(db_session, item):
    with pytest.raises(P.PackageError):
        P.import_bundle(db_session, bundle(item))


def test_one_code_keeps_one_name_for_good(db_session):
    other = check("T07-F02", topic="Boats")
    with pytest.raises(P.PackageError, match="T07 is already called"):
        P.import_bundle(db_session, bundle(kite(), other))
    code = add(db_session, kite())
    with pytest.raises(P.PackageError, match="T07 is already called"):
        add(db_session, other)
    assert P.import_bundle(db_session, bundle(check("T08-F02", topic="Boats"), kite())) == (1, 1)
    P.revoke(db_session, code, reason="other")
    with pytest.raises(P.PackageError, match="another number"):  # the child's answers stay under T07
        add(db_session, other)


# --- TOP-3: who has to approve --------------------------------------------------------------------

def test_an_ai_check_does_not_replace_someone_who_knows_the_topic(client, db_session):
    code = add(db_session, kite())
    P.record_ai_check(db_session, ai_report(ok(code)))
    page = client.get(f"{URL}/{code}").text
    assert 'name="checked_by"' in page and "Knows this topic: not yet" in page and "Topic number: T07" in page and "an AI check is not enough" in page and SHOWN in page and TOPIC not in page
    r = client.post(f"{URL}/{code}/approvals", data={"name": "A. Parent"})
    assert r.status_code == 409 and "The name of the person who knows this topic" in r.text
    r = client.post(f"{URL}/{code}/approvals", data={"name": "A. Parent", "checked_by": "a.  parent"})
    assert r.status_code == 409 and "different names" in r.text
    assert set(P.approvals(db_session, code)) == {"ai_check"} and P.get_package(db_session, code).status == "draft"
    with pytest.raises(P.PackageError, match="someone who knows the topic"):
        P.release(db_session, code)
    r = client.post(f"{URL}/{code}/approvals", data={"name": "A. Parent", "checked_by": "Grandma"})
    assert r.status_code == 303 and P.get_package(db_session, code).status == "approved"
    assert "Knows this topic: Grandma" in client.get(f"{URL}/{code}").text and "knows the topic: Grandma and AI" in client.get(URL).text
    P.release(db_session, code)
    assert ready.released_without_teacher(db_session) == 1


@pytest.mark.parametrize("name", ["AI: Claude", "ai:x", "AI", " ai ", "AI (a model)", "AI : x"])
def test_an_ai_cannot_be_named_as_the_person_who_knows(db_session, name):
    code = add(db_session, kite())
    P.record_preview(db_session, code)
    with pytest.raises(P.PackageError, match="AI is not a person"):
        P.approve_as_parent(db_session, code, name="A. Parent", checked_by=name)


def test_the_name_is_shown_escaped_in_the_list_and_the_review_pack(client, db_session):
    code = add(db_session, kite())
    pack = client.post("/api/learning/review-packs", data={"codes": code}).text
    for page in (client.get(URL).text, pack):
        assert SHOWN in page and TOPIC not in page


def test_the_name_is_asked_for_every_item_and_only_for_topics(client, db_session):
    first, second, school = add(db_session, kite()), add(db_session, kite("T07-F02")), add(db_session)
    by_elder(db_session, first)
    assert "Grandma" not in client.get(f"{URL}/{second}").text
    page = client.get(f"{URL}/{school}").text
    assert "checked_by" not in page and "Knows this topic" not in page
    P.approve_as_parent(db_session, school, name="A. Parent", checked_by="Grandma")
    assert set(P.approvals(db_session, school)) == {"parent"}


def test_a_teacher_can_approve_a_topic_too(client, db_session):
    code = add(db_session, kite())
    approve(db_session, code, parent=False)
    assert "checked_by" not in client.get(f"{URL}/{code}").text
    P.approve_as_parent(db_session, code, name="A. Parent")
    P.release(db_session, code)


def test_a_topic_is_not_picked_for_the_teachers_pack_unasked(client, db_session):
    topic, school = add(db_session, kite()), add(db_session)
    page = client.get(URL).text
    assert not re.search(rf'value="{topic}"[^>]*checked', page) and re.search(rf'value="{school}"[^>]*checked', page)


def test_the_ai_checker_and_the_elder_need_different_names(db_session):
    code = add(db_session, kite())
    by_elder(db_session, code)
    with pytest.raises(P.PackageError, match="same name"):
        P.record_ai_check(db_session, ai_report(ok(code), checker="grandma"))


def test_an_ai_note_brings_the_parent_back_but_keeps_the_elders_approval(db_session):
    code = add(db_session, kite())
    by_elder(db_session, code)
    P.record_ai_check(db_session, ai_report(ok(code, notes="Look at the hint.")))
    assert set(P.approvals(db_session, code)) == {"elder", "ai_check"}
    P.record_preview(db_session, code)
    P.approve_as_parent(db_session, code, name="A. Parent")
    assert P.get_package(db_session, code).status == "approved"


# --- TOP-4: what the child and the parent see ---------------------------------------------------------

def test_a_child_learns_a_topic_like_any_other_subject(client, device, db_session, clock):
    out(db_session, kite_lesson())
    codes = [out(db_session, kite(f"T07-F0{i}", role=role)) for i, role in
             enumerate(["ACQUIRE"] * 3 + ["TRANSFER", "DELAYED"], 1)]
    asha = device("Asha")
    home = asha.get("/home").text
    assert SHOWN in home and TOPIC not in home and "T07" not in home
    first = start(asha)
    page = asha.get(f"/activities/{first}").text
    assert SHOWN in page and TOPIC not in page and "T07" not in page
    asha.post(f"/activities/{first}/finish")
    child = db_session.query(LearningChild).one()

    def reply(n):
        code = start(asha)
        assert code == codes[n] and SHOWN in asha.get(f"/activities/{code}").text
        words = [o["text"] for o in play.view(db_session, child, code)["options"]]
        assert asha.post(f"/activities/{code}/answer", data={"choice": words.index("word 2") + 1, "key": f"{n}{KEY}"}).status_code == 303

    reply(0)
    reply(1)
    assert offered(asha) is None  # two practice questions a day
    clock.tick(days=1)
    reply(2)
    reply(3)
    clock.tick(days=8)
    reply(4)
    assert play.plan(db_session, child).skills["T07"].stage == "Retained"
    assert SHOWN in asha.get("/journal").text
    progress = client.get(f"/api/learning/children/{child.id}/progress").text
    assert SHOWN in progress and "Remembered later" in progress and "Released skills: 1. With early evidence or more: 1." in progress
    assert {a["name"] for a in B.export_child(db_session, child.id)["activities"]} == {TOPIC}


def test_a_topic_comes_after_school_and_the_parent_can_put_it_first(client, device, db_session):
    content(db_session, 1, "L02")
    topic = out(db_session, kite_lesson())
    asha = device("Asha")
    child = db_session.query(LearningChild).one()
    assert [o.package.skill for o in play.plan(db_session, child).offers] == ["L02", "T07"]
    assert f"Do {SHOWN} first" in client.get(f"/api/learning/children/{child.id}/progress").text
    client.post(f"/api/learning/children/{child.id}/next", data={"code": topic})
    assert offered(asha) == topic


def test_history_stays_readable_when_a_topic_is_gone(client, device, db_session):
    code = out(db_session, kite_lesson())
    asha = device("Asha")
    learn(asha)
    P.revoke(db_session, code, reason="other")
    child = db_session.query(LearningChild).one()
    assert play.plan(db_session, child).offers == [] and SHOWN in asha.get("/journal").text
    assert client.get(f"/api/learning/children/{child.id}/progress").status_code == 200


def test_the_ready_page_wants_questions_for_a_family_topic_and_someone_who_knows_it(db_session):
    out(db_session, kite_lesson())
    found = {c.title: c.problems for c in ready.report(db_session)}
    (missing,) = found["Every subject in use is complete"]
    assert missing.startswith("Kites of <b>Oz</b>") and "3 practice questions" in missing
    title = "Every released item was checked by someone else and approved by a parent"
    assert found[title] == []
    db_session.query(LearningApproval).filter_by(role="elder").delete()
    assert len({c.title: c.problems for c in ready.report(db_session)}[title]) == 1


def test_a_topic_survives_a_restore_as_approved(db_session):
    code = out(db_session, kite())
    B.lock_after_restore(db_session)
    assert P.get_package(db_session, code).status == "approved"


def test_a_topic_that_failed_an_ai_check_in_use_has_to_be_read_again_after_a_restore(db_session):
    code = out(db_session, kite())
    P.record_ai_check(db_session, ai_report(ok(code, verdict="fix", notes="The hint is wrong.")))
    B.lock_after_restore(db_session)
    assert P.get_package(db_session, code).status == "draft"
    assert set(P.approvals(db_session, code)) == {"elder", "ai_failed"}


@pytest.mark.parametrize("item", [check(), kite()])
def test_an_approval_given_after_a_failure_survives_a_restore(db_session, item):
    code = add(db_session, item)
    P.record_ai_check(db_session, ai_report(ok(code, verdict="fix", notes="The hint is wrong.")))
    approve(db_session, code)  # both have seen the failure
    P.release(db_session, code)
    B.lock_after_restore(db_session)
    assert P.get_package(db_session, code).status == "approved" and "parent" in P.approvals(db_session, code)
    P.release(db_session, code)
    P.record_ai_check(db_session, ai_report(ok(code, verdict="fix", notes="So is the picture.")))
    B.lock_after_restore(db_session)
    assert P.get_package(db_session, code).status == "draft"  # nobody has read this one


def test_a_later_pass_ends_an_earlier_failure_for_a_restore_too(db_session):
    code = out(db_session, kite())
    yesterday = str(K.today() - timedelta(days=1))
    P.record_ai_check(db_session, ai_report(ok(code, verdict="fix", notes="No."), checked_on=yesterday))
    P.record_ai_check(db_session, ai_report(ok(code)))
    B.lock_after_restore(db_session)
    assert P.get_package(db_session, code).status == "approved"


def test_the_one_who_knows_may_also_be_the_teacher_and_may_be_called_ai(db_session):
    code = add(db_session, kite())
    P.record_preview(db_session, code)
    P.approve_as_parent(db_session, code, name="A. Parent", checked_by="Ai Tanaka")
    P.approve_as_educator(db_session, [code], reply=f"Approved {P.short_code(code)}", **TEACHER | {"name": "Ai Tanaka"})
    assert set(P.approvals(db_session, code)) == {"elder", "educator", "parent"}
    with pytest.raises(P.PackageError, match="not a teacher"):
        P.approve_as_educator(db_session, [code], reply=f"Approved {P.short_code(code)}", **TEACHER | {"name": "AI"})


@pytest.mark.parametrize("skill, name", [
    ("T01", "\u092a\u0924\u0902\u0917 \u0915\u094d\u200d\u0937"), ("T10", "\u0645\u06cc\u200c\u062e"), ("T99", "Kites"), ("T100", "Kites"), ("T9999", "Kites")])
def test_every_number_and_script_can_be_used(db_session, skill, name):
    add(db_session, check(f"{skill}-F01", topic=name))
    assert play.skill_names(db_session)[skill] == name


def test_a_topic_has_no_prerequisites():
    assert E.is_open("T07", E.replay([], {"T07"})) and not E.is_open("L04", E.replay([]))


def test_topic_100_comes_after_topic_11(db_session):
    for skill in ("S100", "S11", "S02"):
        add(db_session, check(f"{skill}-F01", topic=skill))
    assert [p.skill for p in P.in_order(db_session)] == ["S02", "S11", "S100"]
