"""The topics that the Lessons page suggests (MAKE-8)."""
# ruff: noqa: F811  (fixtures imported from the other learning tests)
import re

from api.models import LearningLesson
from engine.learning import lesson_video as V
from engine.learning import make_lesson as M
from engine.learning import play
from engine.learning import suggestions as S
from test_child_app import clock  # noqa: F401
from test_learning_make import URL, made, model, studio  # noqa: F401
from test_learning_packages import _media_dir, client  # noqa: F401
from worker.tasks import learning_lesson

TOPICS = [(t, brief) for area in S.AREAS for t, brief in area.topics]


def test_every_suggestion_can_be_asked_for_as_it_is(db_session):
    assert len({t.casefold() for t, _ in TOPICS}) == len(TOPICS) == 54 and len(S.AREAS) == 9
    assert {s for a in S.AREAS for s in a.skills} == set(play.SKILL_NAMES)
    for topic, brief in TOPICS:
        row = M.request(db_session, topic=topic, kind="S", brief=brief)
        assert (row.topic, row.brief) == (topic, brief) and "born" not in brief and V.spoken(topic) == topic


def test_the_area_with_the_fewest_lessons_comes_first():
    first = S.suggest({}, set())
    assert [s["area"] for s in first] == list(S.AREAS) and first[0]["next"]["topic"] == "Skip counting to times tables"
    names = {"M01": "Count to 20", "S01": "skip counting to TIMES tables", "S02": "Kites"}
    some = S.suggest(names, set(names))
    numbers = some[-1]
    assert numbers["area"].name == "Numbers" and numbers["made"] == 2 and numbers["next"]["topic"] == "Sharing equally"
    names = {f"S{i}": t for i, (t, _) in enumerate(S.AREAS[4].topics + S.AREAS[0].topics[:5])} | {s: s for s in S.AREAS[0].skills}
    *_, numbers, full = S.suggest(names, set(names))
    assert numbers["made"] == 8 and full["made"] == 6  # complete, so it is last although it has fewer
    assert full["area"] is S.AREAS[4] and full["next"] is None and full["later"] == []


def test_a_lesson_that_is_being_made_or_failed_is_not_suggested_and_not_counted(client, db_session):
    M.request(db_session, topic="Skip counting to times tables", kind="S")
    page = client.get(URL).text
    assert 'value="Skip counting to times tables"' not in page and "Next: Sharing equally" in page and "1 lesson so far" not in page


def test_one_press_makes_a_suggested_lesson_and_it_is_not_suggested_again(client, db_session, model, monkeypatch):
    monkeypatch.setattr(learning_lesson.make_lesson, "delay", lambda lesson_id: M.run(db_session, lesson_id))
    page = client.get(URL).text
    assert page.count('name="kind" value="S"') == len(TOPICS)
    form = re.search(r'name="topic" value="(Naming my feelings)".*?name="kind" value="(S)".*?name="brief" value="([^"]+)"', page, re.S)
    r = client.post(URL, data=dict(zip(("topic", "kind", "brief"), form.groups())))
    assert r.status_code == 303 and db_session.query(LearningLesson).one().status == "ready"
    page = client.get(URL).text
    assert 'value="Naming my feelings"' not in page and "Next: Calming down when angry" in page and "1 lesson so far" in page


def test_a_lesson_that_was_removed_is_suggested_again(client, db_session, model):
    from engine.learning import packages
    made(db_session, topic="Day and night")
    assert 'value="Day and night"' not in client.get(URL).text
    for p in packages.of_skill(db_session, "S01"):
        packages.revoke(db_session, p.code, reason="other")
    assert 'value="Day and night"' in client.get(URL).text
