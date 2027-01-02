"""Trial entry (ticket B9): approving many items, the "Ready for the trial?" page, and P0-40 to P0-42 of
docs/specs/2026-12-learning-p0-build-spec.md. The real containers are tried by tests/learning_stack.py."""
# ruff: noqa: F811  (fixtures imported from the other learning tests)
import re
import socket
from pathlib import Path

from api.config import settings
from api.models import LearningApproval, LearningChild, LearningDevice, LearningPackage
from engine.learning import backup as B
from engine.learning import children as C
from engine.learning import packages as P
from engine.learning import play, ready
from test_child_app import KEY, clock, device, learn, start  # noqa: F401
from test_learning_packages import SVG, URL, _media_dir, add, approve, bundle, check, client, image, lesson, released  # noqa: F401

SOUND = b"ID3 a test recording"
AUDIO = image(SOUND, "Read aloud") | {"kind": "audio"}


def spoken(content):
    parts = content["scenes"] if content["type"] == "LESSON" else [content]
    for part in parts:
        part["media"] = [AUDIO]
    return content


def everything():
    """The six skills, complete: 72 items, as in the real content."""
    for skill in play.SKILL_NAMES:
        extra = {"covers": ["wheel"]} if skill == "G01" else {}
        yield spoken(lesson(f"{skill}-F90"))
        for i, role in enumerate(["ACQUIRE"] * 5 + ["TRANSFER"] * 3 + ["DELAYED"] * 3, 1):
            yield spoken(check(f"{skill}-F{i:02}", role=role, prompt=f"{skill} question {i}?", **extra))


def problems(db):
    return {c.title: c.problems for c in ready.report(db) if c.problems}


def go_public(db, contents):
    P.import_bundle(db, bundle(*contents, media=(SOUND,)))
    codes = [P.version_code(c) for c in contents]
    for code in codes:
        approve(db, code)
        P.release(db, code)
    return codes


# --- approving many items -------------------------------------------------------------------

def test_approving_goes_straight_to_the_next_item_and_ends_at_the_list(client, db_session):
    codes = [add(db_session, c) for c in (lesson(), check("M03-F01"), check("M03-F02"))]
    gone = add(db_session, check("M03-F03"))
    P.revoke(db_session, gone, reason="other")  # never approved, and not waiting for it either
    assert f'<a href="{URL}/{codes[0]}">Review and approve' in client.get(URL).text  # the lesson first
    page = client.get(f"{URL}/{codes[0]}").text
    assert "3 still to check" in page and f'href="{URL}/{codes[1]}"' in page and 'value=""' in page
    # out of order: from the last one back to the first
    r = client.post(f"{URL}/{codes[2]}/approvals", data={"name": "A. Parent"})
    assert r.status_code == 409  # APP-3: it was never opened
    client.get(f"{URL}/{codes[2]}")
    r = client.post(f"{URL}/{codes[2]}/approvals", data={"name": "A. Parent"})
    assert r.headers["location"] == f"{URL}/{codes[0]}"
    r = client.post(f"{URL}/{codes[0]}/approvals", data={"name": "A. Parent"})
    assert r.headers["location"] == f"{URL}/{codes[1]}"
    page = client.get(f"{URL}/{codes[1]}").text
    assert 'value="A. Parent"' in page and "1 still to check" in page and "without approving" not in page
    r = client.post(f"{URL}/{codes[1]}/approvals", data={"name": "A. Parent"})
    assert r.headers["location"] == URL and "one by one" not in client.get(URL).text


def test_a_teachers_name_is_never_suggested_as_the_parents(client, db_session):
    code = add(db_session)
    approve(db_session, code, parent=False)
    assert "A. Teacher" not in re.search(r'<input name="name"[^>]*>', client.get(f"{URL}/{code}").text)[0]


def test_one_button_releases_only_what_has_both_approvals(client, db_session, _media_dir):
    assert "Release the" not in client.get(URL).text
    both, broken = add(db_session, check("M03-F01")), add(db_session, spoken_only())
    teacher, parent = add(db_session, check("M03-F03")), add(db_session, check("M03-F04"))
    for code in (both, broken):
        approve(db_session, code)
    approve(db_session, teacher, parent=False)
    approve(db_session, parent, teacher=False)
    P.media_path(AUDIO["sha256"]).write_bytes(b"ID3 changed")
    assert "Release the 2 approved items" in client.get(URL).text
    r = client.post("/api/learning/releases")
    assert r.status_code == 409 and "Released 1." in r.text and P.short_code(broken) in r.text
    status = {p.code: p.status for p in db_session.query(LearningPackage)}
    assert status == {both: "released", broken: "approved", teacher: "draft", parent: "draft"}


def spoken_only():
    content = spoken(check("M03-F02"))
    P.store_media(AUDIO["sha256"], SOUND)
    return content


# --- the page ----------------------------------------------------------------------------------

def test_an_empty_installation_has_everything_to_do(client, db_session):
    assert len(problems(db_session)) == 6
    page = client.get("/api/learning/ready").text
    assert "6 of 6 checks" in page and "✓ Done" not in page and "Everything the app can check" not in page
    assert "/api/learning/ready" in client.get(URL).text


def test_every_check_passes_only_when_its_own_thing_is_in_order(client, device, db_session, monkeypatch, _media_dir, clock):
    codes = go_public(db_session, list(everything()))
    device("Asha")
    monkeypatch.setattr(settings, "learning_child_host", "home.local")
    child = db_session.query(LearningChild).one()
    B.spare_key(db_session, child.id)
    B.confirm_key_saved(db_session, child.id, child.key_code)
    B.back_up(db_session)
    assert problems(db_session) == {}
    assert "Everything the app can check is in order" in client.get("/api/learning/ready").text

    def only(title, text):
        db_session.flush()
        found = problems(db_session)
        assert list(found) == [title] and any(text in p for p in found[title]), found
        db_session.rollback()

    for i, text in ((0, "the lesson"), (3, "1 practice question."), (6, "1 using it in a new way"), (9, "1 remembering it later")):
        db_session.get(LearningPackage, codes[i]).status = "revoked"
        only("Every subject in use is complete", text)
    db_session.query(LearningApproval).filter_by(package_code=codes[5], role="educator").delete()
    only("Every released item was checked by someone else and approved by a parent", P.short_code(codes[5]))
    good = P.media_path(AUDIO["sha256"]).read_bytes()
    P.media_path(AUDIO["sha256"]).write_bytes(b"ID3 changed")
    only("Every released item can be heard and its files are intact", "L")
    P.media_path(AUDIO["sha256"]).write_bytes(good)
    child.key_saved_at = None
    only("Backups work and the spare keys are stored", "Asha")
    monkeypatch.setattr(settings, "learning_child_host", "localhost")
    only("The tablet can reach this computer", "still set to 'localhost'")
    monkeypatch.setattr(settings, "learning_child_host", "home.local")
    for change in ({"status": "paused"}, {"age_band": C.OTHER_BAND}):
        for name, value in change.items():
            setattr(db_session.query(LearningChild).one(), name, value)
        only("A child and a device are connected", "No child")
    C.revoke_device(db_session, db_session.query(LearningDevice).one().id)
    only("A child and a device are connected", "No device")
    device_row = db_session.query(LearningDevice).one()
    device_row.revoked_at = None
    db_session.commit()
    clock.tick(days=2)
    only("Backups work and the spare keys are stored", "today or yesterday")


def subjects(db):
    return problems(db).get("Every subject in use is complete", [])


def test_lessons_made_by_the_app_are_enough(db_session):
    topic = {"topic": "Kites"}
    roles = ["ACQUIRE"] * 3 + ["TRANSFER", "DELAYED"]
    codes = go_public(db_session, [spoken(lesson("S01-F90")) | topic] + [
        spoken(check(f"S01-F{i:02}", role=role, prompt=f"Question {i}?")) | topic for i, role in enumerate(roles, 1)])
    assert subjects(db_session) == []
    db_session.get(LearningPackage, codes[1]).status = "revoked"
    db_session.flush()
    assert subjects(db_session) == ["Kites still needs 1 practice question."]
    db_session.get(LearningPackage, codes[0]).status = "revoked"
    db_session.flush()
    assert "Kites still needs the lesson, 1 practice question." in subjects(db_session)


def test_a_built_in_skill_that_waits_for_one_that_is_missing_is_named(db_session):
    go_public(db_session, [c for c in everything() if c["skill"] == "M03"])
    assert subjects(db_session) == ['Add within 100, without carrying waits for "Count to 20", which is not released.']


def test_an_item_without_a_recording_is_named(db_session):
    code = released(db_session)
    assert any(P.short_code(code) in p and "recording" in p
               for p in problems(db_session)["Every released item can be heard and its files are intact"])


# --- P0-40: nothing leaves during a child's session ------------------------------------------------

def test_a_whole_sitting_opens_no_connection_and_names_no_other_site(device, db_session, monkeypatch):
    go_public(db_session, [c for c in everything() if c["skill"] == "L02"][:3])
    client = device("Asha")
    calls = []
    monkeypatch.setattr(socket.socket, "connect", lambda self, address: calls.append(address))
    monkeypatch.setattr(socket, "getaddrinfo", lambda *a, **k: calls.append(a))
    pages = [client.get("/home").text]
    learn(client)
    for n in range(2):
        code = start(client)
        pages.append(client.get(f"/activities/{code}").text)
        assert client.get(f"/media/{AUDIO['sha256']}").content == SOUND
        client.post(f"/activities/{code}/hint")
        client.post(f"/activities/{code}/answer", data={"choice": 1 + 2 * n, "key": f"{n}{KEY}"})
        pages.append(client.get(f"/activities/{code}").text)
    pages += [client.get("/home").text, client.get("/journal").text]
    assert calls == []
    style = Path("ui/child/static").glob("*")
    for text in pages + [p.read_text() for p in style]:
        assert not re.search(r"(?:https?:)?//[\w.-]+\.\w", text) and "<script" not in text
    # P0-42: no failures, scores or percentages on the child's own view
    assert not re.search(r"%|\bwrong\b|\bscore\b|\d+ (?:of|out of) \d+", pages[-1], re.I)


def test_the_child_apps_container_has_no_way_out_and_only_the_proxy_is_public():
    text = Path("docker-compose.yml").read_text()
    services = dict(re.findall(r"^  ([\w-]+):\n((?:    .*\n|\n)+)", text.split("\nnetworks:")[0], re.M))
    assert "    networks: [child_network]\n" in services["child"] and "env_file:" not in services["child"]
    assert "ports:" not in services["child"]
    assert re.search(r"^  child_network:\n    internal: true$", text, re.M)
    public = {name: re.findall(r'- "(\d[^"]*)"', body)
              for name, body in services.items() if "ports:" in body}
    assert [p for ports in public.values() for p in ports if not p.startswith("127.0.0.1:")] == ["443:443"]
