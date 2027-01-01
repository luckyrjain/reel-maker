"""Learning content packages: P0-11 to P0-16 of docs/specs/2026-12-learning-p0-build-spec.md.

All content here is invented for the tests. Real questions and answers must not be committed:
this repository is public.
"""
import copy
import hashlib
import io
import json
import re
import zipfile
from datetime import timedelta

import pytest
from fastapi.testclient import TestClient
from sqlalchemy.exc import IntegrityError

from api.db import get_db
from api.main import app
from api.models import LearningApproval, LearningPackage
from engine.learning import backup, clock
from engine.learning import packages as P
from engine.learning import ready

SVG = b'<svg xmlns="http://www.w3.org/2000/svg"><circle r="4"/></svg>'
MP4_BYTES = b"\x00\x00\x00\x18ftypmp42\x00\x00\x00\x00" + b"x" * 10
TEACHER = dict(name="A. Teacher", qualification="B.Ed.", approved_on=clock.today())


def image(data=SVG, alt="A shape"):
    return {"kind": "image", "sha256": hashlib.sha256(data).hexdigest(), "alt": alt, "rights": "Test drawing"}


def video(data=SVG, alt="A test video"):
    return {"kind": "video", "sha256": hashlib.sha256(data).hexdigest(), "alt": alt, "rights": "Test video"}


def check(family="M03-F01", **changes):
    return {"type": "CHECK", "schema_version": 1, "skill": family.split("-")[0], "role": "ACQUIRE", "family": family,
            "prompt": "Pick the test word.", "narration": "Pick the test word.", "media": [image()],
            "options": [{"option_id": f"o{i}", "text": f"word {i}", "media": []} for i in (1, 2, 3)],
            "correct_option_id": "o2", "hint": "A hint.", "explanation": "An explanation."} | changes


def lesson(family="M03-F09", **changes):
    scene = {"kind": "teach", "text": "Text.", "narration": "Text.", "media": []}
    return {"type": "LESSON", "schema_version": 1, "skill": family.split("-")[0], "theme": "neutral", "scenes": [
        scene | {"scene_id": "s1"}, scene | {"scene_id": "s2", "kind": "worked_example", "family": family}]} | changes


def bundle(*contents, media=(SVG,), extra=None):
    out = io.BytesIO()
    with zipfile.ZipFile(out, "w", zipfile.ZIP_DEFLATED) as z:
        for i, c in enumerate(contents):
            z.writestr(f"packages/{i}.json", c if isinstance(c, str) else json.dumps(c))
        for i, m in enumerate(media):
            z.writestr(f"media/{i}", m)
        for name, body in (extra or {}).items():
            z.writestr(name, body)
    return out.getvalue()


@pytest.fixture(autouse=True)
def _media_dir(tmp_path, monkeypatch):
    for name in ("media", "backup", "keys"):
        monkeypatch.setattr(f"api.config.settings.learning_{name}_dir", str(tmp_path / name))
    return tmp_path / "media"


@pytest.fixture()
def client(db_session):
    app.dependency_overrides[get_db] = lambda: db_session
    with TestClient(app, follow_redirects=False) as c:
        yield c
    app.dependency_overrides.clear()


def add(db, content=None):
    content = content or check()
    P.import_bundle(db, bundle(content))
    return P.version_code(content)


def approve(db, code, teacher=True, parent=True):
    if teacher:
        P.approve_as_educator(db, [code], reply=f"Approved {P.short_code(code)}", **TEACHER)
    if parent:
        P.record_preview(db, code)
        P.approve_as_parent(db, code, name="A. Parent")


def released(db, content=None):
    code = add(db, content)
    approve(db, code)
    P.release(db, code)
    return code


# --- P0-11: shape ------------------------------------------------------------------------

def without(content, key):
    return {k: v for k, v in content.items() if k != key}


def same_options(key, value):
    c = copy.deepcopy(check())
    c["options"][0][key] = value
    return c


@pytest.mark.parametrize("content", [
    check(surprise=1), without(check(), "correct_option_id"), without(check(), "hint"),
    check(options=check()["options"][:2]), check(correct_option_id="o4"), check(role="PRACTICE"),
    check(prompt=""), check(skill="M04"), check(skill="Z99", family="Z99-F01"), check(schema_version=2),
    same_options("option_id", "o2"), same_options("text", " WORD 2"), check("G01-F01"),
    lesson(surprise=1), lesson(scenes=[]), lesson(skill="M04"),
    lesson(scenes=[lesson()["scenes"][0], lesson()["scenes"][0]]),
    lesson(scenes=[without(lesson()["scenes"][1], "family")]),
    {"type": "OTHER"}, [], "text", None,
])
def test_a_malformed_package_is_rejected_and_nothing_is_imported(db_session, _media_dir, content):
    with pytest.raises(P.PackageError):
        P.import_bundle(db_session, bundle(check("M03-F05"), content))
    assert db_session.query(LearningPackage).count() == 0
    assert not _media_dir.exists()


def test_g01_checks_say_which_parts_they_prove(db_session):
    add(db_session, check("G01-F01", covers=["wheel"]))


def test_a_valid_bundle_imports_once(db_session):
    data = bundle(check(), lesson())
    assert P.import_bundle(db_session, data) == (2, 0)
    assert P.import_bundle(db_session, data) == (0, 2)
    assert {p.status for p in db_session.query(LearningPackage)} == {"draft"}


# --- P0-12: version code -------------------------------------------------------------------

def test_version_code_ignores_key_order_and_changes_with_any_content():
    c = check()
    assert P.version_code(dict(reversed(c.items()))) == P.version_code(c)
    assert P.version_code(check(hint="A hint!")) != P.version_code(c)


def test_changing_one_media_byte_changes_the_version_code():
    other = SVG.replace(b'r="4"', b'r="5"')
    assert P.version_code(check(media=[image(other)])) != P.version_code(check())


def test_media_must_be_present_and_match_its_hash(db_session):
    with pytest.raises(P.PackageError, match="missing or damaged"):
        P.import_bundle(db_session, bundle(check(), media=[SVG + b" "]))


def test_a_new_version_starts_without_approvals(db_session):
    approve(db_session, add(db_session))
    new = add(db_session, check(hint="Better hint."))
    assert P.approvals(db_session, new) == {} and P.get_package(db_session, new).status == "draft"


# --- P0-13: families -----------------------------------------------------------------------

@pytest.mark.parametrize("first,second", [(lesson("M03-F01"), check("M03-F01")), (check("M03-F01"), lesson("M03-F01"))])
def test_a_family_cannot_be_in_a_lesson_and_a_check(db_session, first, second):
    with pytest.raises(P.PackageError, match="M03-F01"):
        P.import_bundle(db_session, bundle(first, second))
    add(db_session, first)
    with pytest.raises(P.PackageError, match="M03-F01"):
        add(db_session, second)
    assert db_session.query(LearningPackage).count() == 1


# --- bundles and media files are untrusted ---------------------------------------------------

@pytest.mark.parametrize("data", [
    b"", b"not a zip", bundle(), bundle("{"), bundle("\ud800".encode("utf-8", "surrogatepass").decode("latin-1")),
    bundle("[" * 200_000), bundle(check(), extra={"notes.txt": "x"}), bundle(check(), extra={"../../evil": "x"}),
])
def test_an_unreadable_bundle_is_a_clean_refusal(db_session, data):
    with pytest.raises(P.PackageError):
        P.import_bundle(db_session, data)


def test_bundle_limits_count_real_bytes(db_session, monkeypatch):
    monkeypatch.setattr(P, "MAX_UNPACKED_BYTES", 5000)
    with pytest.raises(P.PackageError, match="too large when unpacked"):
        P.import_bundle(db_session, bundle(check(), media=[SVG, b"\0" * 6000]))
    monkeypatch.setattr(P, "MAX_BUNDLE_FILES", 1)
    with pytest.raises(P.PackageError, match="too many files"):
        P.import_bundle(db_session, bundle(check()))


@pytest.mark.parametrize("body", [
    b"<html>", b"GIF89a", SVG.replace(b"<circle", b"<script>x</script><circle"),
    SVG.replace(b"<circle", b"<circle onload = 'x'"), SVG.replace(b"<circle", b"<a href='x'/><circle"),
    b"<!DOCTYPE x>" + SVG, b'<?xml version="1.0"?><!DOCTYPE x>' + SVG,
])
def test_unsupported_or_active_media_is_refused(db_session, body):
    with pytest.raises(P.PackageError):
        P.import_bundle(db_session, bundle(check(media=[image(body)]), media=[body]))


def test_a_picture_cannot_be_passed_off_as_audio(db_session):
    with pytest.raises(P.PackageError, match="not audio"):
        P.import_bundle(db_session, bundle(check(media=[image() | {"kind": "audio"}])))


def test_video_media_kind_is_accepted_by_schema():
    # Schema validation should accept video without raising
    P.validate_content(check(media=[video()]))


def test_an_unknown_media_kind_is_rejected_by_schema():
    with pytest.raises(P.PackageError):
        P.validate_content(check(media=[image() | {"kind": "film"}]))


def test_media_type_sniffs_mp4_files(db_session):
    assert P.media_type(MP4_BYTES) == "video/mp4"


@pytest.mark.parametrize("bad_bytes", [
    b"ftyp" + b"\x00" * 20,  # ftyp at offset 0, not 4
    b"\x00\x00\x00",  # too short to contain a box type
])
def test_media_type_rejects_near_miss_sequences(db_session, bad_bytes):
    with pytest.raises(P.PackageError, match="unsupported media file"):
        P.media_type(bad_bytes)


def test_every_part_has_audio_accepts_video():
    c = check(media=[video()])
    assert P.every_part_has_audio(c) is True

    l = lesson()
    l["scenes"][0]["media"] = [video()]
    l["scenes"][1]["media"] = [video()]
    assert P.every_part_has_audio(l) is True


def test_every_part_has_audio_still_rejects_no_audio_or_video():
    c = check(media=[image()])
    assert P.every_part_has_audio(c) is False

    l = lesson()
    l["scenes"][0]["media"] = [image()]
    l["scenes"][1]["media"] = [image()]
    assert P.every_part_has_audio(l) is False


# --- P0-14: approvals and release -------------------------------------------------------------

@pytest.mark.parametrize("teacher,parent", [(False, False), (True, False), (False, True)])
def test_release_needs_both_approvals(db_session, teacher, parent):
    code = add(db_session)
    approve(db_session, code, teacher, parent)
    with pytest.raises(P.PackageError, match="release needs"):
        P.release(db_session, code)
    assert P.get_package(db_session, code).status == "draft"


def test_release_needs_approvals_even_if_the_status_says_approved(db_session):
    code = add(db_session)
    P.get_package(db_session, code).status = "approved"
    db_session.commit()
    with pytest.raises(P.PackageError, match="release needs"):
        P.release(db_session, code)


def test_approval_of_another_version_does_not_count(db_session):
    old, new = add(db_session), add(db_session, check(hint="Better hint."))
    with pytest.raises(P.PackageError, match=P.short_code(new)):
        P.approve_as_educator(db_session, [new], reply=f"Approved {P.short_code(old)}", **TEACHER)
    assert db_session.query(LearningApproval).count() == 0


def test_both_approvals_allow_release_in_either_order(db_session):
    a, b = add(db_session), add(db_session, check("M03-F02"))
    approve(db_session, a)
    approve(db_session, b, teacher=False)
    approve(db_session, b, parent=False)
    for code in (a, b):
        P.release(db_session, code)
        assert P.servable_package(db_session, code).code == code


def test_the_pack_code_approves_exactly_that_set(db_session):
    a, b, c = (add(db_session, check(f"M03-F0{i}")) for i in (1, 2, 3))
    reply = f"All good: {P.pack_code([b, a]).upper()}"
    with pytest.raises(P.PackageError, match="does not quote"):
        P.approve_as_educator(db_session, [a, b, c], reply=reply, **TEACHER)
    db_session.rollback()
    assert db_session.query(LearningApproval).count() == 0
    P.approve_as_educator(db_session, [a, b], reply=reply, **TEACHER)
    assert "educator" in P.approvals(db_session, a) and "educator" not in P.approvals(db_session, c)


@pytest.mark.parametrize("change,message", [
    ({"name": " "}, "name"), ({"qualification": ""}, "Qualification"), ({"reply": ""}, "reply"),
    ({"approved_on": clock.today() + timedelta(days=1)}, "future"),
])
def test_educator_approval_needs_a_full_record(db_session, change, message):
    code = add(db_session)
    with pytest.raises(P.PackageError, match=message):
        P.approve_as_educator(db_session, [code], **({"reply": code} | TEACHER | change))


def test_educator_and_parent_must_differ_and_parent_must_preview(db_session):
    code = add(db_session)
    with pytest.raises(P.PackageError, match="preview"):
        P.approve_as_parent(db_session, code, name="A. Parent")
    approve(db_session, code, parent=False)
    P.record_preview(db_session, code)
    with pytest.raises(P.PackageError, match="different names"):
        P.approve_as_parent(db_session, code, name=" a.  TEACHER ")


def test_only_one_version_of_a_question_can_be_released(db_session):
    old = released(db_session)
    new = add(db_session, check(hint="Better hint."))
    approve(db_session, new)
    with pytest.raises(P.PackageError, match="already released"):
        P.release(db_session, new)
    P.revoke(db_session, old, reason="content_error")
    P.release(db_session, new)


def test_release_refuses_media_changed_on_disk(db_session, _media_dir):
    code = add(db_session)
    approve(db_session, code)
    (_media_dir / image()["sha256"]).write_bytes(b"changed")
    with pytest.raises(P.PackageError, match="damaged"):
        P.release(db_session, code)


# --- P0-16: only released content can be served -------------------------------------------------

def test_only_released_content_is_servable(db_session):
    code, sha = add(db_session), image()["sha256"]
    for step in (lambda: None, lambda: approve(db_session, code)):
        step()
        with pytest.raises(LookupError):
            P.servable_package(db_session, code)
    P.release(db_session, code)
    assert P.servable_media(db_session, code, sha) == SVG
    with pytest.raises(LookupError):
        P.servable_media(db_session, code, "0" * 64)
    P.revoke(db_session, code, reason="rights")
    for lookup in (lambda: P.servable_package(db_session, code), lambda: P.servable_media(db_session, code, sha)):
        with pytest.raises(LookupError):
            lookup()


def test_revoked_is_final(db_session):
    code = released(db_session)
    with pytest.raises(P.PackageError, match="reason"):
        P.revoke(db_session, code, reason="because")
    P.revoke(db_session, code, reason="rights")
    for action in (lambda: P.release(db_session, code), lambda: P.revoke(db_session, code, reason="other")):
        with pytest.raises(P.PackageError):
            action()
    assert add(db_session) == code and P.get_package(db_session, code).status == "revoked"


# --- screens --------------------------------------------------------------------------------------

URL = "/api/learning/packages"


def test_the_whole_flow_through_the_screens(client, db_session):
    assert "No learning content yet" in client.get(URL).text
    r = client.post(URL, files={"bundle": ("b.zip", bundle(check()))})
    assert r.status_code == 200 and "Imported 1" in r.text
    code = P.version_code(check())
    page = f"{URL}/{code}"
    assert client.post(f"{page}/approvals", data={"name": "A. Parent"}).status_code == 409
    r = client.get(page)
    assert r.status_code == 200 and "no recorded narration" in r.text and code in r.text
    assert client.post(f"{page}/approvals", data={"name": "A. Parent"}).status_code == 303
    assert client.post(f"{page}/release").status_code == 409
    form = {"codes": [code], "name": "A. Teacher", "qualification": "B.Ed.",
            "approved_on": clock.today().isoformat(), "reply": P.pack_code([code])}
    assert client.post("/api/learning/educator-approvals", data=form | {"approved_on": "soon"}).status_code == 409
    assert "Recorded" in client.post("/api/learning/educator-approvals", data=form).text
    assert client.post(f"{page}/release").status_code == 303
    assert "released" in client.get(page).text
    assert client.post(f"{page}/revoke", data={"reason": "rights"}).status_code == 303
    assert P.get_package(db_session, code).status == "revoked"


def test_a_bad_upload_and_unknown_ids_are_clean_errors(client):
    r = client.post(URL, files={"bundle": ("b.zip", b"nope")})
    assert r.status_code == 422 and "Nothing was imported" in r.text
    for path in (f"{URL}/nope", "/api/learning/media/nope", f"/api/learning/media/{'0' * 64}"):
        assert client.get(path).status_code == 404
    assert client.post(f"{URL}/nope/release").status_code == 404


def test_make_a_lesson_from_cut_succeeds_and_shows_on_the_list_page(client, db_session, tmp_path):
    from unittest.mock import patch

    from test_from_cut import FakeLLM, _answer_key, _good_reply, _reel_and_cut

    _, cut = _reel_and_cut(db_session, tmp_path)
    cuts_page = client.get(URL).text
    assert f"#{cut.id}" in cuts_page

    with patch("engine.learning.from_cut.get_enrichment_provider", return_value=FakeLLM([_good_reply(), _answer_key()])):
        r = client.post(f"{URL}/from-cut/{cut.id}")
    assert r.status_code == 200 and "Imported 4" in r.text
    # The route, not just from_cut(), must record the answer check: without it every question would
    # look as if a checker had passed it, when nothing had checked the key at all.
    checks = [p for p in P.in_order(db_session) if p.type == "CHECK"]
    assert len(checks) == 3
    assert all("ai_check" in P.approvals(db_session, p.code) for p in checks)


def test_make_a_lesson_from_cut_records_a_failed_answer_check_and_says_so(client, db_session, tmp_path):
    """A question whose key the independent check disagrees with must come out of this route marked
    `ai_failed` — so `release()` needs a person — and the parent must be told which one, on the page
    they are already looking at. A mutation that dropped `record_ai_check()` from the route passed
    every test in tests/test_from_cut.py, because those call it themselves."""
    from unittest.mock import patch

    from test_from_cut import CutStatus, FakeLLM, _answer_key, _good_reply, _reel_and_cut

    _, cut = _reel_and_cut(db_session, tmp_path, status=CutStatus.approved)
    with patch("engine.learning.from_cut.get_enrichment_provider",
               return_value=FakeLLM([_good_reply(), _answer_key((1, 3, 1))])):   # question 2 disagrees
        r = client.post(f"{URL}/from-cut/{cut.id}")

    assert r.status_code == 200 and "Imported 4" in r.text
    assert "Not passed" in r.text and "chose" in r.text
    roles = [P.approvals(db_session, p.code) for p in P.in_order(db_session) if p.type == "CHECK"]
    assert sum("ai_failed" in given for given in roles) == 1
    assert sum("ai_check" in given for given in roles) == 2


def test_make_a_lesson_from_cut_without_the_ai_model_is_a_clean_error(client, db_session, tmp_path):
    from unittest.mock import Mock, patch

    import httpx
    from test_from_cut import _reel_and_cut

    _, cut = _reel_and_cut(db_session, tmp_path)
    gone = httpx.HTTPStatusError("x", request=httpx.Request("POST", "https://x"), response=httpx.Response(410))
    llm = Mock(complete=Mock(side_effect=gone), billing_label="ollama", model="m", last_usage={})
    with patch("engine.learning.from_cut.get_enrichment_provider", return_value=llm):
        r = client.post(f"{URL}/from-cut/{cut.id}")
    assert r.status_code == 502 and "Nothing was imported. The AI service does not have this model" in r.text
    assert P.in_order(db_session) == []


def test_make_a_lesson_from_cut_on_a_draft_cut_is_a_clean_error(client, db_session, tmp_path):
    from test_from_cut import CutStatus, _reel_and_cut

    _, cut = _reel_and_cut(db_session, tmp_path, status=CutStatus.draft)
    r = client.post(f"{URL}/from-cut/{cut.id}")
    assert r.status_code == 422 and "Nothing was imported" in r.text and "not approved or published" in r.text


def test_content_is_escaped(client, db_session):
    code = add(db_session, check(prompt="<script>alert(1)</script>"))
    for text in (client.get(URL).text, client.get(f"{URL}/{code}").text,
                 client.post("/api/learning/review-packs", data={"codes": [code]}).text):
        assert "<script>alert" not in text and "&lt;script&gt;alert" in text


def test_media_is_served_locked_down(client, db_session):
    add(db_session)
    r = client.get(f"/api/learning/media/{image()['sha256']}")
    assert r.content == SVG and r.headers["content-type"].startswith("image/svg+xml")
    assert "sandbox" in r.headers["content-security-policy"] and r.headers["x-content-type-options"] == "nosniff"


# --- P0-15: the review pack -------------------------------------------------------------------------

def test_the_review_pack_is_complete_and_self_contained(client, db_session):
    contents = [check(), check("M03-F02", prompt="Another question."), lesson()]
    codes = [add(db_session, c) for c in contents]
    r = client.post("/api/learning/review-packs", data={"codes": codes})
    assert r.status_code == 200 and "attachment" in r.headers["content-disposition"]
    assert P.pack_code(codes) in r.text
    for c, code in zip(contents, codes):
        assert P.short_code(code) in r.text
        texts = ([s["text"] for s in c["scenes"]] if c["type"] == "LESSON" else
                 [c["prompt"], c["hint"], c["explanation"], *(o["text"] for o in c["options"]), "word 2 ✓ correct"])
        assert all(t in r.text for t in texts)
    assert "data:image/svg+xml;base64," in r.text
    assert not re.findall(r'(?:src|href)="(?!data:)', r.text)
    assert client.post("/api/learning/review-packs").status_code == 422


# --- parts of a file, which iPhones and iPads need to play a video ------------------------------------

@pytest.mark.parametrize("asked,status,body,where", [
    ("bytes=0-1", 206, MP4_BYTES[:2], "0-1"), ("bytes=4-", 206, MP4_BYTES[4:], f"4-{len(MP4_BYTES) - 1}"),
    ("bytes=-3", 206, MP4_BYTES[-3:], f"{len(MP4_BYTES) - 3}-{len(MP4_BYTES) - 1}"),
    ("bytes=0-99999", 206, MP4_BYTES, f"0-{len(MP4_BYTES) - 1}"), ("bytes=-99999", 206, MP4_BYTES, f"0-{len(MP4_BYTES) - 1}"),
    (f"bytes={len(MP4_BYTES)}-", 416, b"", "*"), ("bytes=-0", 416, b"", "*"),
    (None, 200, MP4_BYTES, None), ("bytes=5-2", 200, MP4_BYTES, None), ("bytes=-", 200, MP4_BYTES, None),
    ("bytes=0-1,3-4", 200, MP4_BYTES, None), ("lines=0-1", 200, MP4_BYTES, None), ("bytes=" + "9" * 5000 + "-", 200, MP4_BYTES, None),
])
def test_part_of_a_media_file(client, asked, status, body, where):
    sha = video(MP4_BYTES)["sha256"]
    P.store_media(sha, MP4_BYTES)
    r = client.get(f"/api/learning/media/{sha}", headers={"Range": asked} if asked else {})
    assert (r.status_code, r.content) == (status, body) and r.headers["accept-ranges"] == "bytes"
    assert r.headers.get("content-range") == (where and f"bytes {where}/{len(MP4_BYTES)}")
    assert "sandbox" in r.headers["content-security-policy"]


def test_a_part_is_not_sent_for_a_condition_the_app_cannot_check(client):
    sha = video(MP4_BYTES)["sha256"]
    P.store_media(sha, MP4_BYTES)
    r = client.get(f"/api/learning/media/{sha}", headers={"Range": "bytes=0-1", "If-Range": '"old"'})
    assert r.status_code == 200 and r.content == MP4_BYTES


def test_the_parent_sees_the_video_before_approving_it(client, db_session):
    content = lesson(scenes=[{"scene_id": "s1", "kind": "teach", "text": "Watch.", "narration": "Watch.", "media": [video(MP4_BYTES)]}])
    P.import_bundle(db_session, bundle(content, media=(MP4_BYTES,)))
    text = client.get(f"{URL}/{P.version_code(content)}").text
    assert re.search(rf'<video [^>]*src="/api/learning/media/{video(MP4_BYTES)["sha256"]}"', text) and "<audio" not in text


# --- the AI check (APP-4) ------------------------------------------------------------------------------

def ai_report(*items, **changes):
    return json.dumps({"report": "ai-check-1", "checker": "Test model", "checked_on": clock.today().isoformat(),
                       "items": list(items)} | changes).encode()


def ok(code, answer="o2", **changes):
    return {"code": code, "verdict": "ok", "answer": answer, "notes": ""} | changes


def test_an_ai_check_and_the_parent_can_release_and_it_is_never_a_teacher(client, db_session):
    code = add(db_session)
    r = client.post("/api/learning/ai-checks", files={"report": ("r.json", ai_report(ok(code, notes="Look at the hint.")))})
    assert r.status_code == 200 and "Recorded the AI check of 1 that passed." in r.text and "AI, with a note" in r.text
    given = P.approvals(db_session, code)
    assert set(given) == {"ai_check"} and given["ai_check"].name == "AI: Test model" and given["ai_check"].qualification is None
    with pytest.raises(P.PackageError, match="release needs"):  # the AI alone is not enough
        P.release(db_session, code)
    db_session.rollback()
    page = client.get(f"{URL}/{code}").text
    assert "AI check, not a teacher: AI: Test model" in page and "Teacher: not yet" in page and "Look at the hint." in page
    approve(db_session, code, teacher=False)
    P.release(db_session, code)
    assert "1 released item went out without a teacher's approval, on an AI check" in client.get("/api/learning/ready").text
    approve(db_session, code, parent=False)  # a teacher can still look at it later
    assert set(P.approvals(db_session, code)) == {"ai_check", "educator", "parent"}
    assert P.get_package(db_session, code).status == "released"
    assert "without a teacher" not in client.get("/api/learning/ready").text


@pytest.mark.parametrize("item,message", [
    ({"answer": "o1"}, "chose another answer"), ({"answer": None}, "gave no answer"),
    ({"verdict": "fix", "notes": "Two answers are right."}, "Two answers are right."), ({"verdict": "fix"}, "no reason given"),
])
def test_an_item_that_did_not_pass_gets_no_approval(client, db_session, item, message):
    good, bad = add(db_session), add(db_session, check("M03-F02"))
    r = client.post("/api/learning/ai-checks", files={"report": ("r.json", ai_report(ok(good), ok(bad) | item))})
    assert "Recorded the AI check of 1 that passed." in r.text and f"M03 M03-F02 ({P.short_code(bad)}): " in r.text and message in r.text
    assert "ai_check" in P.approvals(db_session, good) and set(P.approvals(db_session, bad)) == {"ai_failed"}


def test_an_ai_check_applies_once_and_only_to_the_exact_version(db_session):
    old, new = add(db_session), add(db_session, check(hint="Better hint."))
    assert P.record_ai_check(db_session, ai_report(ok(old), ok("0" * 64))) == P.AiCheckResult(recorded=1, unknown=1)
    assert not P.approvals(db_session, new)
    assert P.record_ai_check(db_session, ai_report(ok(old))) == P.AiCheckResult(repeated=1)
    a_lesson = add(db_session, lesson())
    assert P.record_ai_check(db_session, ai_report(ok(a_lesson, answer=None))).recorded == 1
    P.revoke(db_session, new, reason="other")
    assert P.record_ai_check(db_session, ai_report(ok(new))) == P.AiCheckResult(repeated=1)


@pytest.mark.parametrize("data", [
    b"", b"\xff", b"[]", b"{}", b"[" * 100_000, ai_report(report="other"), ai_report(items={}), ai_report(items=[1]),
    ai_report(checker=5), ai_report(checker=" "), ai_report(checked_on="soon"), ai_report(checked_on="2999-01-01"),
    ai_report(ok("a", verdict="fine")), ai_report(ok("a", notes=None)), ai_report(ok("a"), ok("a")), ai_report(ok(["a"])),
    ai_report(ok("a", notes="\0")), ai_report(ok("a", notes="\ud800")),
    ai_report(ok("a")) + b" " * P.MAX_REPORT_BYTES,
])
def test_a_bad_report_records_nothing(client, db_session, data):
    add(db_session)
    r = client.post("/api/learning/ai-checks", files={"report": ("r.json", data)})
    assert r.status_code == 422 and "Nothing was recorded" in r.text
    assert db_session.query(LearningApproval).count() == 0


def test_a_parent_cannot_pose_as_the_teacher_later(db_session):
    code = add(db_session)
    P.record_ai_check(db_session, ai_report(ok(code)))
    approve(db_session, code, teacher=False)
    with pytest.raises(P.PackageError, match="different names"):
        P.approve_as_educator(db_session, [code], **{"reply": code} | TEACHER | {"name": "a. parent"})


BAD = {"verdict": "fix", "notes": "KEY IS WRONG"}


def yesterday(days=1):
    return (clock.today() - timedelta(days=days)).isoformat()


def failing(code, **changes):
    return ai_report(ok(code) | BAD, **changes)


def test_a_failed_check_stays_visible_until_the_parent_has_read_it(client, db_session):
    code = add(db_session)
    approve(db_session, code, teacher=False)
    r = client.post("/api/learning/ai-checks", files={"report": ("r.json", failing(code, checked_on=yesterday()))})
    assert "KEY IS WRONG" in r.text and "AI: not passed" in client.get("/api/learning/packages").text
    assert set(P.approvals(db_session, code)) == {"ai_failed"}  # the parent has to look again
    with pytest.raises(P.PackageError, match="preview"):  # not from a tab that was already open
        P.approve_as_parent(db_session, code, name="A. Parent")
    assert "The AI check did not pass this: KEY IS WRONG" in client.get(f"/api/learning/packages/{code}").text
    P.approve_as_parent(db_session, code, name="A. Parent")
    assert P.get_package(db_session, code).status == "draft"  # a failure allows nothing
    with pytest.raises(P.PackageError, match="release needs"):
        P.release(db_session, code)
    assert P.record_ai_check(db_session, ai_report(ok(code))).recorded == 1  # and a later pass does not hide it
    assert P.get_package(db_session, code).status == "approved"
    assert "did not pass this: KEY IS WRONG" in client.get(f"/api/learning/packages/{code}").text


def test_a_later_failure_takes_the_pass_away_and_is_always_reported(client, db_session):
    draft, used = add(db_session), add(db_session, check("M03-F02"))
    P.record_ai_check(db_session, ai_report(ok(draft), ok(used)))
    approve(db_session, draft, teacher=False)
    approve(db_session, used, teacher=False)
    P.release(db_session, used)
    for _ in range(2):  # reading it a second time still says so
        got = P.record_ai_check(db_session, ai_report(ok(draft) | BAD, ok(used) | BAD))
        assert len(got.failed) == 2 and sum("in use now" in f for f in got.failed) == 1
    assert got.repeated == 2 and got.reopened == 0
    assert set(P.approvals(db_session, draft)) == {"ai_failed"} and P.get_package(db_session, draft).status == "draft"
    assert set(P.approvals(db_session, used)) == {"ai_failed", "parent"} and P.get_package(db_session, used).status == "released"
    assert f"M03 {P.short_code(used)} was not." in client.get("/api/learning/ready").text


def test_a_report_never_undoes_a_later_one(client, db_session):
    code = add(db_session)
    P.record_ai_check(db_session, ai_report(ok(code), checked_on=yesterday(3)))
    P.record_ai_check(db_session, failing(code, checked_on=yesterday()))
    for days in (3, 2, 1):  # of the same day, the failure counts
        assert P.record_ai_check(db_session, ai_report(ok(code), checked_on=yesterday(days))) == P.AiCheckResult(repeated=1)
    old = P.record_ai_check(db_session, ai_report(ok(code) | BAD | {"notes": "Typo."}, checked_on=yesterday(2)))
    assert "Typo. This is from" in old.failed[0]  # told, but not kept in place of the later one
    assert P.approvals(db_session, code)["ai_failed"].reply == "KEY IS WRONG"
    assert P.record_ai_check(db_session, ai_report(ok(code))).recorded == 1
    approve(db_session, code, teacher=False)
    assert "AI, after an earlier failure" in client.get("/api/learning/packages").text
    assert P.record_ai_check(db_session, failing(code, checked_on=yesterday())) == P.AiCheckResult(repeated=1)
    P.record_ai_check(db_session, ai_report(ok(code, notes="Old note."), checked_on=yesterday(2)))
    assert P.get_package(db_session, code).status == "approved"  # not undone by any of these
    # the same words on a later day are news, and a later report replaces an earlier one
    assert len(P.record_ai_check(db_session, failing(code)).failed) == 1
    assert {r: a.reply for r, a in P.approvals(db_session, code).items()} == {"ai_failed": "KEY IS WRONG"}


@pytest.mark.parametrize("before", [[0], [3, 0]])
def test_an_old_failure_is_told_but_does_not_undo_a_later_pass(db_session, before):
    code = add(db_session)
    for days in before:  # the second pass says nothing new, but is the one that counts
        P.record_ai_check(db_session, ai_report(ok(code), checked_on=yesterday(days)))
    approve(db_session, code, teacher=False)
    got = P.record_ai_check(db_session, failing(code, checked_on=yesterday(2)))
    assert "KEY IS WRONG This is from" in got.failed[0]
    assert set(P.approvals(db_session, code)) == {"ai_check", "parent"} and P.get_package(db_session, code).status == "approved"


def test_an_old_failure_with_other_words_is_told_even_when_one_is_on_record(db_session):
    code = add(db_session)
    P.record_ai_check(db_session, failing(code, checked_on=yesterday(2)))
    assert "before the check on record" not in P.record_ai_check(db_session, failing(code, checked_on=yesterday())).failed[0]
    P.record_ai_check(db_session, ai_report(ok(code)))
    assert "Typo." in P.record_ai_check(db_session, ai_report(ok(code) | BAD | {"notes": "Typo."}, checked_on=yesterday())).failed[0]


def test_two_reports_of_one_day_are_both_kept(db_session):
    bad, noted = add(db_session), add(db_session, check("M03-F02"))
    for text in ("One.", "Two."):
        P.record_ai_check(db_session, ai_report(ok(bad) | BAD | {"notes": text}, ok(noted, notes=text)))
    assert P.approvals(db_session, bad)["ai_failed"].reply == P.approvals(db_session, noted)["ai_check"].reply == "One.\n\nTwo."
    approve(db_session, noted, teacher=False)
    for again in ({"notes": "One."}, {"notes": ""}):
        P.record_ai_check(db_session, ai_report(ok(noted) | again))
    assert P.get_package(db_session, noted).status == "approved"
    assert P.approvals(db_session, noted)["ai_check"].reply == "One.\n\nTwo."
    P.record_ai_check(db_session, ai_report(ok(noted, notes="Tw")))  # part of another text is still a new one
    assert P.approvals(db_session, noted)["ai_check"].reply == "One.\n\nTwo.\n\nTw"


def test_a_note_on_an_item_in_use_is_pointed_out(client, db_session):
    code = released(db_session)
    r = client.post("/api/learning/ai-checks", files={"report": ("r.json", ai_report(ok(code, notes="Look.")))})
    assert "1 in use came with a new note" in r.text and P.get_package(db_session, code).status == "released"


def test_an_open_tab_shows_what_is_new_and_then_approves(client, db_session):
    code = add(db_session)
    client.get(f"{URL}/{code}")
    P.record_ai_check(db_session, ai_report(ok(code, notes="Look again.")))
    r = client.post(f"{URL}/{code}/approvals", data={"name": "A. Parent"})
    assert r.status_code == 409 and "Look again." in r.text
    assert client.post(f"{URL}/{code}/approvals", data={"name": "A. Parent"}).status_code == 303


def test_a_note_that_arrives_after_the_parents_approval_has_to_be_read(client, db_session):
    noted, plain = add(db_session), add(db_session, check("M03-F02"))
    for code in (noted, plain):
        approve(db_session, code, teacher=False)
    r = client.post("/api/learning/ai-checks", files={"report": ("r.json", ai_report(ok(noted, notes="Look again."), ok(plain)))})
    assert "1 that you had approved came back with a note" in r.text
    assert [P.get_package(db_session, c).status for c in (noted, plain)] == ["draft", "approved"]
    approve(db_session, noted, teacher=False)
    assert P.record_ai_check(db_session, ai_report(ok(noted, notes="Look again."))) == P.AiCheckResult(repeated=1)
    assert P.get_package(db_session, noted).status == "approved"


def test_a_teacher_outweighs_an_ai_failure_and_both_are_shown(client, db_session):
    code = add(db_session)
    P.record_ai_check(db_session, failing(code))
    approve(db_session, code)
    P.release(db_session, code)
    assert "teacher and AI: not passed" in client.get("/api/learning/packages").text


def test_nothing_is_recorded_about_a_revoked_item(db_session):
    code = add(db_session)
    P.revoke(db_session, code, reason="other")
    assert P.record_ai_check(db_session, failing(code)) == P.AiCheckResult(repeated=1)
    assert not P.approvals(db_session, code)


def test_the_ai_the_teacher_and_the_parent_need_different_names(db_session):
    code = add(db_session)
    P.record_ai_check(db_session, ai_report(ok(code), checker="A.  Teacher"))
    for name, message in (("a. teacher", "different names"), ("AI: Someone", "not a teacher")):
        with pytest.raises(P.PackageError, match=message):
            P.approve_as_educator(db_session, [code], **{"reply": code} | TEACHER | {"name": name})
    other = add(db_session, check("M03-F02"))
    approve(db_session, other)
    for checker in ("A. Parent", "a. teacher"):
        with pytest.raises(P.PackageError, match="same name"):
            P.record_ai_check(db_session, ai_report(ok(other), checker=checker))


def test_a_question_without_an_answer_does_not_pass_and_a_windows_file_is_read(db_session):
    code = add(db_session)
    got = P.record_ai_check(db_session, b"\xef\xbb\xbf" + ai_report(ok(code, answer=None)))
    assert got.recorded == 0 and "gave no answer" in got.failed[0]


def test_a_teachers_reply_for_a_pack_survives_what_happened_since(client, db_session):
    gone, had, left = (add(db_session, check(f"M03-F0{n}")) for n in (1, 2, 3))
    codes = [gone, had, left]
    pack = P.pack_code(codes)
    P.revoke(db_session, gone, reason="other")
    approve(db_session, had, parent=False)
    form = {"codes": codes, "name": "B. Teacher", "qualification": "B.Ed.", "reply": pack, "approved_on": clock.today().isoformat()}
    r = client.post("/api/learning/educator-approvals", data=form)
    assert "approval of 1. Left out 2" in r.text and not P.approvals(db_session, gone)
    assert P.approvals(db_session, had)["educator"].name == "A. Teacher" and "educator" in P.approvals(db_session, left)
    assert client.post("/api/learning/educator-approvals", data=form).status_code == 409


@pytest.mark.parametrize("first, second", [("M03-F09", "M03-F08"), ("M03-F08", "M03-F09")])
def test_of_two_versions_the_later_one_is_released_and_the_older_one_is_marked(client, db_session, first, second):
    old, new = add(db_session, lesson(first)), add(db_session, lesson(second))
    P.get_package(db_session, old).created_at -= timedelta(days=1)
    for code in (new, old):
        approve(db_session, code, teacher=False)
    P.record_ai_check(db_session, ai_report(ok(old, None), ok(new, None)))
    page = client.get("/api/learning/packages").text
    ticked = {c for c in (old, new) if f'value="{c}" aria-label="Pick {P.short_code(c)}" style="width:auto;" checked' in page}
    assert ticked == {new} and page.count("older version") == 1
    assert "This is an older version" in client.get(f"/api/learning/packages/{old}").text
    assert "This is an older version" not in client.get(f"/api/learning/packages/{new}").text
    r = client.post("/api/learning/releases")
    assert r.status_code == 200 and "Released 1. Left out 1" in r.text
    assert [P.get_package(db_session, c).status for c in (old, new)] == ["approved", "released"]
    r = client.post("/api/learning/releases")
    assert r.status_code == 200 and "Released 0. Left out 1" in r.text
    P.revoke(db_session, new, reason="other")
    assert "older version" not in client.get("/api/learning/packages").text


@pytest.mark.parametrize("content, said", [(check(), False), (check(media=[video(MP4_BYTES)]), True)])
def test_the_review_pack_asks_for_the_video_to_be_watched(client, db_session, content, said):
    P.import_bundle(db_session, bundle(content, media=(SVG, MP4_BYTES)))
    code = P.version_code(content)
    assert ("Some lessons have a video" in client.post("/api/learning/review-packs", data={"codes": [code]}).text) is said


# --- details found missing by deliberate faults ------------------------------------------------------

N = len(MP4_BYTES)


@pytest.mark.parametrize("asked, status, body, where", [
    ("bytes=0-0", 206, MP4_BYTES[:1], "0-0"), (f"bytes={N - 1}-", 206, MP4_BYTES[-1:], f"{N - 1}-{N - 1}"),
    ("bytes=0-" + "9" * 5000, 200, MP4_BYTES, None), ("bytes=-" + "9" * 5000, 200, MP4_BYTES, None)])
def test_the_smallest_part_and_absurd_numbers(client, asked, status, body, where):
    sha = video(MP4_BYTES)["sha256"]
    P.store_media(sha, MP4_BYTES)
    r = client.get(f"/api/learning/media/{sha}", headers={"Range": asked})
    assert (r.status_code, r.content) == (status, body)
    assert r.headers.get("content-range") == (where and f"bytes {where}/{N}")
    assert r.headers["content-type"] == "video/mp4"
    assert r.headers["content-security-policy"] == "default-src 'none'; style-src 'unsafe-inline'; sandbox"


def test_the_ready_page_reads_the_ai_check_and_the_parents_approval(db_session):
    def found():
        return next(c.problems for c in ready.report(db_session) if "checked by someone else" in c.title)
    code = add(db_session)
    P.record_ai_check(db_session, ai_report(ok(code)))
    approve(db_session, code, teacher=False)
    assert ready.released_without_teacher(db_session) == 0
    P.release(db_session, code)
    assert ready.released_without_teacher(db_session) == 1 and found() == []
    db_session.query(LearningApproval).filter_by(package_code=code, role="parent").delete()
    assert found() == [f"M03 {P.short_code(code)} was not."]


def test_a_revoked_item_takes_no_approval_and_no_role_approves_twice(db_session):
    code = add(db_session)
    approve(db_session, code, teacher=False)
    with pytest.raises(P.PackageError, match="already has this approval"):
        P.approve_as_parent(db_session, code, name="A. Parent")
    gone = add(db_session, check("M03-F02"))
    P.revoke(db_session, gone, reason="other")
    for who, message in (({"parent": False}, "revoked"), ({"teacher": False}, "revoked, not a draft")):
        with pytest.raises(P.PackageError, match=message):
            approve(db_session, gone, **who)
    assert not P.approvals(db_session, gone)


def test_the_details_of_a_report(client, db_session):
    a, b, d = add(db_session), add(db_session, check("M03-F02")), add(db_session, check("M03-F03"))
    c = add(db_session, lesson())
    approve(db_session, d, parent=False)
    text = client.post("/api/learning/ai-checks", files={"report": ("r.json", ai_report(
        ok(a, notes="<b>x</b>"), ok(b, answer="o1", notes="Unclear picture."), ok(c, verdict="fix", answer=None),
        ok(d, notes=" " + "n" * 6000), ok("0" * 64), checked_on=yesterday(), checker="AI: Test"))}).text
    assert "AI check of 2 that passed. 1 are not imported here." in text and "Nothing new" not in text
    assert "another answer. Unclear picture." in text and "M03 lesson (" in text and "no reason given" in text
    given = P.approvals(db_session, d)
    assert set(given) == {"educator", "ai_check"} and given["ai_check"].approved_on.isoformat() == yesterday()
    assert given["ai_check"].reply == "n" * 5000 and given["ai_check"].name == "AI: Test"
    page = client.get(f"{URL}/{a}").text
    assert "&lt;b&gt;x" in page and "<b>x</b>" not in page
    assert "asks you to look" not in client.get(f"{URL}/{b}").text


def test_one_bad_line_in_a_report_undoes_the_good_ones(client, db_session):
    code = add(db_session)
    for last in (ok("b", verdict="fine"), ok("c", notes=None)):
        r = client.post("/api/learning/ai-checks", files={"report": ("r.json", ai_report(ok(code), last))})
        assert r.status_code == 422 and not P.approvals(db_session, code)


def test_a_video_tag_has_what_a_tablet_and_a_screen_reader_need(client, db_session):
    content = lesson(scenes=[{"scene_id": "s1", "kind": "teach", "text": "Watch.", "narration": "Watch.",
                              "media": [video(MP4_BYTES, alt="A wheel turning")]}])
    P.import_bundle(db_session, bundle(content, media=(MP4_BYTES,)))
    page = client.get(f"{URL}/{P.version_code(content)}").text
    tag = re.search(r"<video [^>]*>", page)[0]
    assert " controls" in tag and " playsinline" in tag and "Video: A wheel turning · Rights: Test video" in page


def test_an_item_in_use_that_failed_comes_back_from_a_restore_as_a_draft(db_session):
    kept, failed = released(db_session), add(db_session, check("M03-F02"))
    P.record_ai_check(db_session, ai_report(ok(failed), checked_on=yesterday()))
    approve(db_session, failed, teacher=False)
    P.release(db_session, failed)
    P.record_ai_check(db_session, failing(failed))
    backup.lock_after_restore(db_session)
    assert [P.get_package(db_session, c).status for c in (kept, failed)] == ["approved", "draft"]
    assert set(P.approvals(db_session, failed)) == {"ai_failed"}


def test_a_report_that_lost_a_race_is_a_clean_error(client, monkeypatch):
    def lost(*a):
        raise IntegrityError("x", {}, Exception("x"))
    monkeypatch.setattr(P, "record_ai_check", lost)
    r = client.post("/api/learning/ai-checks", files={"report": ("r.json", b"{}")})
    assert r.status_code == 422 and "another tab" in r.text

def test_ai_check_report_round_trips_through_the_reader_that_owns_it(db_session):
    """The envelope had two independent hand-built writers (make_lesson.py and from_cut.py) against
    one reader. A field added to the format would have had to be added in two places, and only one of
    them had a reader test. This pins the writer against `record_ai_check` itself."""
    code = add(db_session, check(prompt="Which one?"))
    row = P.get_package(db_session, code)
    marked = row.content["correct_option_id"]

    data = P.ai_check_report("some/model", [{"code": code, "verdict": "ok", "answer": marked, "notes": ""}])
    # The literal, not P.REPORT_KIND: this is a wire format an operator can also upload a file
    # against, so the writer and the reader agreeing with each other proves nothing on its own.
    assert json.loads(data)["report"] == "ai-check-1"
    result = P.record_ai_check(db_session, data)
    assert result.recorded == 1 and not result.failed
    assert "ai_check" in P.approvals(db_session, code)

def test_ai_check_report_caps_the_checker_name_and_names_an_empty_one(db_session):
    """Both old writers truncated to 100 by hand, with two different "unknown model" fallbacks."""
    code = add(db_session, check(prompt="Another?"))
    data = P.ai_check_report("m" * 500, [{"code": code, "verdict": "ok", "answer": None, "notes": ""}])
    assert len(json.loads(data)["checker"]) == 100      # the literal both old writers used
    assert json.loads(P.ai_check_report("", []))["checker"] == "unknown model"
