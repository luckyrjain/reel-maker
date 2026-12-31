# ruff: noqa: F811 -- pytest fixtures are imported by name
"""Export, delete, backup and restore: P0-35 to P0-38 of docs/specs/2026-12-learning-p0-build-spec.md.
Content is invented (see test_learning_packages.py)."""
import json
import os
import re
import shutil
import subprocess
import sys
import zipfile
from datetime import date, timedelta
from pathlib import Path

import pytest
from cryptography.fernet import Fernet
from fastapi.testclient import TestClient
from sqlalchemy import create_engine, event, select
from sqlalchemy.orm import sessionmaker

from api.db import get_db
from api.main import app as operator_app
from api.models import Base, LearningApproval, LearningChild, LearningDevice, LearningEvent, LearningLesson, \
    LearningPackage, LearningPairingCode, LearningShown
from engine.learning import backup as B
from engine.learning import children as C
from engine.learning import clock as K
from engine.learning import packages as P
from engine.learning import play
from test_child_app import KEY, clock, content, device, learn, start  # noqa: F401
from test_learning_packages import SVG, _media_dir, add, check, image, released  # noqa: F401
from worker.celery_app import celery_app
from worker.tasks import learning_backup

CHILD_TABLES = [t for t in Base.metadata.sorted_tables if "child_id" in t.c]


@pytest.fixture()
def dirs(tmp_path):
    return tmp_path / "backup", tmp_path / "keys"


@pytest.fixture()
def parent(db_session):
    operator_app.dependency_overrides[get_db] = lambda: db_session
    yield TestClient(operator_app, follow_redirects=False)
    operator_app.dependency_overrides.clear()


def play_a_little(client, *, choice=3, key=KEY):
    learn(client)
    code = start(client)
    client.post(f"/activities/{code}/hint")
    client.post(f"/activities/{code}/answer", data={"choice": choice, "key": key})
    return code


@pytest.fixture()
def family(db_session, device):
    """Two children who have both used the app, each with a device and an unused code."""
    content(db_session)
    clients = {}
    for name, choice in (("Asha", 3), ("Ravi", 1)):
        clients[name] = device(name)
        play_a_little(clients[name], choice=choice, key=name.ljust(22, "k"))
        C.create_pairing_code(db_session, child(db_session, name).id)
    return clients


def child(db, alias):
    return db.query(LearningChild).filter(LearningChild.alias == alias).one()


def dump(db):
    db.rollback()  # only what was committed counts
    return {t.name: [dict(r) for r in db.execute(select(t).order_by(*t.primary_key)).mappings()]
            for t in Base.metadata.sorted_tables if t.name.startswith("kls_")}


@pytest.fixture()
def empty():
    """Another machine's database: migrated and empty."""
    engine = create_engine("sqlite://")
    event.listen(engine, "connect", lambda c, _: c.execute("pragma foreign_keys=on"))  # as PostgreSQL does
    Base.metadata.create_all(engine)
    with sessionmaker(bind=engine, autoflush=False)() as db:
        yield db
    engine.dispose()


def lose_media(tmp_path):
    shutil.rmtree(tmp_path / "media", ignore_errors=True)


# --- P0-35: export -------------------------------------------------------------------------

def test_the_export_holds_everything_about_one_child_and_nothing_about_another(parent, family, db_session):
    asha, ravi = child(db_session, "Asha"), child(db_session, "Ravi")
    r = parent.get(f"/api/learning/children/{asha.id}/export")
    assert r.status_code == 200 and "attachment" in r.headers["content-disposition"]
    assert r.headers["cache-control"] == "no-store"
    data = r.json()
    assert data["child"]["alias"] == "Asha" and len(data["devices"]) == 1
    lesson, question = data["activities"]
    assert [e["type"] for e in lesson["events"]] == ["open", "finish"]
    assert question["question"] == "G01 question 1?" and len(question["options_in_order"]) == 3
    assert [e["type"] for e in question["events"]] == ["open", "hint", "answer"]
    given = question["events"][-1]
    assert given["correct"] is True and given["with_hint"] is True
    assert given["chose"] == question["options_in_order"][2]
    theirs = parent.get(f"/api/learning/children/{ravi.id}/export").json()
    assert theirs["activities"][1]["events"][-1]["correct"] is False
    assert "Ravi" not in r.text and str(asha.key_code) not in r.text
    for row in db_session.query(LearningDevice).all() + db_session.query(LearningPairingCode).all():
        assert (row.token_hash if isinstance(row, LearningDevice) else row.code_hash) not in r.text


def test_the_export_includes_every_column_a_child_row_has(db_session, family):
    """A new column must be added to the export or listed here on purpose."""
    left_out = {"id", "key_code", "key_saved_at"}
    exported = B.export_child(db_session, child(db_session, "Asha").id)["child"].keys()
    assert {c.name for c in LearningChild.__table__.c} == exported | left_out


def test_an_unknown_child_is_404_everywhere(parent):
    for method, path in [("GET", "export"), ("GET", "delete"), ("POST", "delete"), ("POST", "backup-key"),
                         ("POST", "backup-key/saved")]:
        assert parent.request(method, f"/api/learning/children/99/{path}").status_code == 404


# --- P0-36, P0-37: delete --------------------------------------------------------------------

def test_deleting_needs_the_nickname_and_the_confirmation_about_the_spare_key(parent, family, db_session):
    asha = child(db_session, "Asha")
    url, before = f"/api/learning/children/{asha.id}/delete", dump(db_session)
    page = parent.get(url).text
    # The three promises, each in its own strength — they used to read as one.
    assert "Deleted for good" in page and "Made unreadable, not erased" in page
    assert "Yours to delete" in page and "Remove every spare copy" in page
    for form in ({}, {"alias": "Asha"}, {"spare_removed": "true"}, {"alias": "Ravi", "spare_removed": "true"}):
        assert parent.post(url, data=form).status_code == 409
    assert dump(db_session) == before


def test_after_a_delete_no_table_or_file_holds_the_child_and_the_other_is_untouched(parent, family, db_session, dirs):
    asha, ravi = child(db_session, "Asha"), child(db_session, "Ravi")
    folder = B.back_up(db_session)
    B.back_up_if_due(db_session)
    asha_id, name, key = asha.id, B.key_name(asha), (dirs[1] / B.key_name(asha)).read_bytes()
    ravi_id, theirs = ravi.id, B.key_name(ravi)
    old_file = (folder / f"{Path(name).stem}.enc").read_bytes()
    before = dump(db_session)
    r = parent.post(f"/api/learning/children/{asha_id}/delete", data={"alias": " asha ", "spare_removed": "true"})
    assert r.status_code == 303
    after = dump(db_session)
    for t in CHILD_TABLES:
        assert any(row["child_id"] == asha_id for row in before[t.name]), f"{t.name} was not covered"
        assert after[t.name] == [row for row in before[t.name] if row["child_id"] == ravi_id]
    assert [c["alias"] for c in after["kls_child"]] == ["Ravi"]
    files = [p for p in dirs[0].parent.rglob("*") if p.is_file()]
    assert not [p for p in files if Path(name).stem in p.name or p.read_bytes().strip() == key.strip()]
    assert (dirs[1] / theirs).is_file() and (folder / f"{Path(theirs).stem}.enc").is_file()
    assert family["Asha"].get("/home").status_code == 401 and family["Ravi"].get("/home").status_code == 200
    # P0-37: a copy of the old file taken before the delete cannot be opened with anything that is left.
    for path in dirs[1].iterdir():
        with pytest.raises(Exception):
            Fernet(path.read_bytes().strip()).decrypt(old_file)
    assert b"Asha" not in old_file


def test_an_old_backup_does_not_bring_a_deleted_child_back(family, db_session, empty, tmp_path):
    folder = B.back_up(db_session)
    copy = tmp_path / "usb" / folder.name
    shutil.copytree(folder, copy)
    asha = child(db_session, "Asha")
    lost = f"child-{asha.id}-{asha.key_code}.enc"
    B.delete_child(db_session, asha.id, alias="Asha", spare_removed=True)
    assert B.restore(empty, copy) == (1, [lost])
    assert [c.alias for c in empty.query(LearningChild)] == ["Ravi"]


def test_if_the_key_cannot_be_removed_the_child_stays(parent, family, db_session, monkeypatch):
    B.back_up(db_session)
    before, asha = dump(db_session), child(db_session, "Asha")
    monkeypatch.setattr(Path, "unlink", lambda *a, **k: (_ for _ in ()).throw(PermissionError("no")))
    r = parent.post(f"/api/learning/children/{asha.id}/delete", data={"alias": "Asha", "spare_removed": "true"})
    assert r.status_code == 409 and "was not deleted" in r.text
    assert dump(db_session) == before


def test_a_child_who_never_had_a_key_can_be_deleted(db_session, dirs):
    c = C.add_child(db_session, "Asha", confirmed_age_band=True)
    B.delete_child(db_session, c.id, alias="Asha", spare_removed=True)
    assert db_session.query(LearningChild).count() == 0


# --- backup and keys ---------------------------------------------------------------------------

def test_a_backup_has_one_readable_shared_file_and_one_locked_file_per_child(family, db_session, dirs):
    folder = B.back_up(db_session)
    names = {p.name for p in folder.iterdir()}
    kids = db_session.query(LearningChild).all()
    assert names == {"shared.zip"} | {f"child-{c.id}-{c.key_code}.enc" for c in kids}
    shared = zipfile.ZipFile(folder / "shared.zip").read("shared.json").decode()
    assert "G01 question 1?" in shared and "kls_child" not in shared
    assert not any(c.alias in shared for c in kids)
    asha, ravi = kids
    data = (folder / f"child-{asha.id}-{asha.key_code}.enc").read_bytes()
    tables = json.loads(Fernet((dirs[1] / B.key_name(asha)).read_bytes()).decrypt(data))["tables"]
    assert "kls_device" not in tables and "kls_pairing_code" not in tables
    assert {row["child_id"] for name in ("kls_shown", "kls_event") for row in tables[name]} == {asha.id}
    with pytest.raises(Exception):
        Fernet((dirs[1] / B.key_name(ravi)).read_bytes()).decrypt(data)
    for path in (dirs[1], dirs[1] / B.key_name(asha), folder):
        assert path.stat().st_mode & 0o077 == 0, path
    assert not [p for p in dirs[0].iterdir() if p.name.startswith(".")]


def test_a_failed_backup_leaves_nothing_that_looks_finished(family, db_session, dirs, monkeypatch):
    monkeypatch.setattr(B, "_write_shared", lambda *a: (_ for _ in ()).throw(OSError("disk full")))
    with pytest.raises(OSError):
        B.back_up(db_session)
    assert list(dirs[0].iterdir()) == [] and B.last_day() is None


def test_a_lost_picture_does_not_stop_the_backup(db_session, tmp_path, caplog):
    from test_learning_packages import bundle
    c = check(media=[image()])
    P.import_bundle(db_session, bundle(c, media=[SVG]))
    lose_media(tmp_path)
    folder = B.back_up(db_session)
    assert zipfile.ZipFile(folder / "shared.zip").namelist() == ["shared.json"]
    assert "missing or damaged" in caplog.text


def test_one_backup_per_household_day_whenever_the_computer_is_on(family, db_session, clock):
    assert B.back_up_if_due(db_session) and B.back_up_if_due(db_session) is None
    clock.tick(hours=11, minutes=59)  # 23:59 in India
    assert B.back_up_if_due(db_session) is None
    clock.tick(minutes=1)
    assert B.back_up_if_due(db_session) and len(B.finished()) == 2
    assert B.last_day() == K.today() == clock.at.date() + timedelta(days=1)  # it is still yesterday in UTC


def test_nothing_is_written_when_the_learning_module_is_not_used(db_session, dirs):
    assert B.back_up_if_due(db_session) is None and not dirs[0].exists() and not dirs[1].exists()


def test_backups_older_than_30_days_go_and_other_files_stay(family, db_session, dirs, clock):
    first = B.back_up(db_session)
    (dirs[0] / "2020-01-01 my notes").mkdir()
    old_work, new_work = dirs[0] / ".unfinished-a", dirs[0] / ".unfinished-b"
    old_work.mkdir(), new_work.mkdir()
    clock.tick(days=30)
    os.utime(old_work, (clock.at.timestamp() - 90000,) * 2)
    os.utime(new_work, (clock.at.timestamp() - 60,) * 2)
    B.back_up(db_session)
    assert first.is_dir() and not old_work.exists() and new_work.is_dir()
    for _ in range(3):
        clock.tick(days=1)
        assert first.is_dir()  # one of the newest four
        B.back_up(db_session)
    assert not first.exists() and (dirs[0] / "2020-01-01 my notes").is_dir() and len(B.finished()) == 4


def test_the_key_stays_the_same_until_it_is_lost_and_then_the_parent_is_asked_again(
        parent, family, db_session, dirs, clock):
    asha = child(db_session, "Asha")
    r = parent.post(f"/api/learning/children/{asha.id}/backup-key")
    name = re.search(r'filename="(.+)"', r.headers["content-disposition"])[1]
    assert name == B.key_name(asha) and r.headers["cache-control"] == "no-store"
    assert (dirs[1] / name).read_bytes() == r.content
    code, saved = asha.key_code, f"/api/learning/children/{asha.id}/backup-key/saved"
    assert parent.post(saved, data={"code": code}).status_code == 303
    B.back_up(db_session)
    assert asha.key_code == code and asha.key_saved_at is not None
    (dirs[1] / name).write_bytes(Fernet.generate_key())  # damaged: not the key its name says
    clock.tick(seconds=1)
    B.back_up(db_session)
    assert asha.key_code != code and asha.key_saved_at is None
    assert parent.post(saved, data={"code": code}).status_code == 409  # a page opened before that
    assert parent.post(saved).status_code == 409 and asha.key_saved_at is None


def test_keys_and_backups_must_be_apart(family, parent, db_session, tmp_path, monkeypatch):
    asha = child(db_session, "Asha")
    for keys, backups in [("x", "x"), ("x/keys", "x"), ("x", "x/backups")]:
        monkeypatch.setattr("api.config.settings.learning_keys_dir", str(tmp_path / keys))
        monkeypatch.setattr("api.config.settings.learning_backup_dir", str(tmp_path / backups))
        assert "separate folders" in parent.post("/api/learning/backups").text
        assert parent.post(f"/api/learning/children/{asha.id}/backup-key").status_code == 409
        assert not [p for p in (tmp_path / "x").rglob("*") if p.is_file()]


def test_the_screens_say_what_needs_attention(parent, db_session, clock):
    pages = "/api/learning/children", "/api/learning/backups"
    assert "a backup or a spare key is missing" not in parent.get(pages[0]).text  # nothing to lose yet
    parent.post(pages[0], data={"alias": "Asha", "confirmed": "true"})
    asha = child(db_session, "Asha")
    assert asha.key_code  # there from the start, so that the page can offer it
    assert "a backup or a spare key is missing" in parent.get(pages[0]).text and "There is no backup yet" in parent.get(pages[1]).text
    assert parent.post(pages[1]).status_code == 303
    assert "a backup or a spare key is missing" in parent.get(pages[0]).text and "No spare copy" in parent.get(pages[1]).text
    parent.post(f"{pages[0]}/{asha.id}/backup-key/saved", data={"code": asha.key_code})
    clock.tick(days=1)
    assert "a backup or a spare key is missing" not in parent.get(pages[0]).text and "No spare copy" not in parent.get(pages[1]).text
    clock.tick(days=1)
    assert "a backup or a spare key is missing" in parent.get(pages[0]).text and "The last backup is from" in parent.get(pages[1]).text


def test_the_scheduler_runs_it_on_a_queue_a_worker_reads(db_session, family, monkeypatch):
    entry = celery_app.conf.beat_schedule["back-up-learning"]
    assert entry["task"] == learning_backup.back_up_learning.name and entry["schedule"] == 3600
    assert celery_app.conf.task_routes[entry["task"]] == {"queue": "generation"}
    monkeypatch.setattr(learning_backup, "SessionLocal", lambda: db_session)
    assert learning_backup.back_up_learning() == B.finished()[0].name
    assert learning_backup.back_up_learning() is None


# --- P0-38: restore ------------------------------------------------------------------------------

def test_a_restore_brings_everything_back_locked(family, db_session, empty, tmp_path, device):
    from test_learning_packages import bundle
    pictured = check("G01-F50", covers=["wheel"], media=[image()])
    P.import_bundle(db_session, bundle(pictured, media=[SVG]))
    released(db_session, check("G01-F51", covers=["wheel"]))
    P.revoke(db_session, P.version_code(check("G01-F51", covers=["wheel"])), reason="content_error")
    C.set_status(db_session, child(db_session, "Ravi").id, "paused")
    before = dump(db_session)
    stages = {c.alias: play.plan(db_session, c).skills["G01"].stage for c in db_session.query(LearningChild)}
    folder = B.back_up(db_session)
    lose_media(tmp_path)
    before["kls_child"] = dump(db_session)["kls_child"]

    assert B.restore(empty, folder) == (2, [])
    after = dump(empty)
    for table in ("kls_approval", "kls_shown", "kls_event"):
        assert after[table] == before[table] and after[table]
    assert after["kls_child"] == [row | {"status": "paused"} for row in before["kls_child"]]
    assert {p["code"]: p["status"] for p in after["kls_package"]} == {
        p["code"]: "approved" if p["status"] == "released" else p["status"] for p in before["kls_package"]}
    assert {p["status"] for p in after["kls_package"]} == {"approved", "draft", "revoked"}
    assert [p | {"status": 0} for p in after["kls_package"]] == [p | {"status": 0} for p in before["kls_package"]]
    assert after["kls_device"] == after["kls_pairing_code"] == []
    assert P.read_media(image()["sha256"]) == SVG

    # No device works and nothing is served, until the parent has done both steps again.
    for c in empty.query(LearningChild):
        assert play.plan(empty, c).offers == []
        with pytest.raises(C.ChildError):
            C.create_pairing_code(empty, c.id)
    asha = child(empty, "Asha")
    C.set_status(empty, asha.id, "active")
    assert C.create_pairing_code(empty, asha.id)
    for p in empty.query(LearningPackage).filter(LearningPackage.status == "approved").all():
        P.release(empty, p.code)
    assert play.plan(empty, asha).offers
    assert {c.alias: play.plan(empty, c).skills["G01"].stage for c in empty.query(LearningChild)} == stages


def test_a_sql_null_stays_null(family, db_session, empty):
    B.restore(empty, B.back_up(db_session))
    assert empty.query(LearningShown).filter(LearningShown.family.is_(None)).count() == 2
    assert empty.connection().exec_driver_sql("select count(*) from kls_shown where option_order is null").scalar() == 2


def test_a_request_for_a_lesson_does_not_stop_a_restore(family, db_session, empty):
    empty.add(LearningLesson(skill="S01", topic="Kites", version=0, status="failed", updated_at=K.now()))
    empty.commit()
    assert B.restore(empty, B.back_up(db_session))[0] == 2
    assert empty.query(LearningLesson).count() == 0  # its number may mean something else in the backup


def test_restore_refuses_a_database_that_is_in_use(family, db_session):
    folder, before = B.back_up(db_session), dump(db_session)
    with pytest.raises(B.BackupError, match="already holds"):
        B.restore(db_session, folder)
    assert dump(db_session) == before


def rewrite_shared(folder, change):
    with zipfile.ZipFile(folder / "shared.zip") as z:
        data = json.loads(z.read("shared.json"))
    change(data)
    with zipfile.ZipFile(folder / "shared.zip", "w") as z:
        z.writestr("shared.json", json.dumps(data))


def put_invalid_content(row):
    row["content"]["script"] = "x"
    row["code"] = P.version_code(row["content"])


@pytest.mark.parametrize("damage,reason", [
    (lambda f: rewrite_shared(f, lambda d: d.update(format=2)), "format 2"),
    (lambda f: rewrite_shared(f, lambda d: put_invalid_content(d["tables"]["kls_package"][0])), "unexpected"),
    (lambda f: rewrite_shared(f, lambda d: d["tables"]["kls_package"][0].update(code="0" * 64)), "changed after"),
    (lambda f: rewrite_shared(f, lambda d: d["tables"]["kls_approval"][0].update(new_column=1)), "newer version"),
    (lambda f: rewrite_shared(f, lambda d: d["tables"]["kls_package"].clear()), "damaged"),
    (lambda f: (f / "shared.zip").write_bytes(b"not a zip"), "damaged"),
    (lambda f: next(f.glob("child-*")).write_bytes(b"gAAAA"), "damaged"),
    (lambda f: (f / "shared.zip").unlink(), "not a finished"),
])
def test_a_damaged_backup_changes_nothing(family, db_session, empty, damage, reason):
    folder = B.back_up(db_session)
    damage(folder)
    with pytest.raises(ValueError, match=reason):
        B.restore(empty, folder)
    assert not any(dump(empty).values())


def test_a_picture_that_does_not_match_its_id_is_refused(db_session, _media_dir):
    with pytest.raises(P.PackageError):
        P.store_media("0" * 64, SVG)
    assert not _media_dir.exists()


def test_an_unfinished_folder_is_not_a_backup(family, db_session, empty):
    folder = B.back_up(db_session)
    unfinished = folder.rename(folder.with_name(".unfinished-x"))
    with pytest.raises(B.BackupError):
        B.restore(empty, unfinished)
    assert B.finished() == []


def test_the_lock_command_covers_a_database_restored_some_other_way(family, db_session, monkeypatch, clock):
    monkeypatch.setattr("api.db.SessionLocal", lambda: db_session)
    revoked = db_session.query(LearningDevice).first()
    C.revoke_device(db_session, revoked.id)
    at = revoked.revoked_at
    clock.tick(minutes=1)
    monkeypatch.setattr(db_session, "close", lambda: None)
    assert B.main(["lock"]) == 0
    assert db_session.query(LearningDevice).filter(LearningDevice.revoked_at.is_(None)).count() == 0
    assert revoked.revoked_at == at and db_session.query(LearningPairingCode).count() == 0
    assert {c.status for c in db_session.query(LearningChild)} == {"paused"}
    assert {p.status for p in db_session.query(LearningPackage)} == {"approved"}
    assert db_session.query(LearningEvent).count() and db_session.query(LearningApproval).count()
    assert all(c.get("/home").status_code == 401 for c in family.values())


def test_the_restore_command_reports_what_it_did(family, db_session, empty, monkeypatch, capsys, dirs):
    folder = B.back_up(db_session)
    asha = child(db_session, "Asha")
    (dirs[1] / B.key_name(asha)).unlink()
    monkeypatch.setattr("api.db.SessionLocal", lambda: empty)
    assert B.main(["restore", str(folder)]) == 1
    out = capsys.readouterr().out
    assert "Nothing was changed" in out and B.key_name(asha).removesuffix(".key") in out and not empty.query(LearningChild).count()
    assert B.main(["restore", str(folder), "--without-missing-children"]) == 0
    out = capsys.readouterr().out
    assert "Children restored: 1" in out and B.key_name(asha).removesuffix(".key") in out
    assert B.main(["restore", str(folder)]) == 1
    assert "already holds" in capsys.readouterr().out


def test_no_log_line_names_a_child(family, db_session, empty, caplog):
    caplog.set_level("DEBUG")
    asha = child(db_session, "Asha")
    B.restore(empty, B.back_up(db_session))
    B.delete_child(db_session, asha.id, alias="Asha", spare_removed=True)
    assert "Asha" not in caplog.text and "Ravi" not in caplog.text


def test_the_child_app_cannot_reach_keys_or_backups():
    code = "import sys, api.child_app; print('engine.learning.backup' in sys.modules)"
    assert subprocess.run([sys.executable, "-c", code], capture_output=True, text=True, check=True).stdout.strip() == "False"
    compose = Path("docker-compose.yml").read_text()
    service = compose[compose.index("\n  child:"):compose.index("\n  proxy:")]
    assert re.findall(r"- (\./\S+)", service) == ["./data/learning:/app/data/learning:ro"]


def test_new_child_tables_are_backed_up_and_deleted_without_a_change():
    assert timedelta(days=B.KEEP_DAYS) == timedelta(days=30)
    assert {t.name for t in B._CHILD_TABLES} == {t.name for t in CHILD_TABLES}


# ── deletion is verifiable, and says which promise is which ──────────────────

def test_deleting_a_child_reports_exactly_what_went(family, db_session, dirs):
    """A deletion nobody can check is a promise, not a guarantee."""
    asha = child(db_session, "Asha")
    B.back_up(db_session)
    before = dump(db_session)
    counts = {t.name: len([r for r in before[t.name] if r["child_id"] == asha.id]) for t in CHILD_TABLES}
    assert counts["kls_event"] > 0 and counts["kls_device"] > 0, "the fixture must produce rows to count"

    receipt = B.delete_child(db_session, asha.id, alias="Asha", spare_removed=True)

    for name, n in counts.items():
        assert receipt[name] == n, f"{name}: receipt says {receipt[name]}, {n} rows actually went"
    assert receipt["backup_files"] >= 1
    assert receipt["key_code"] not in ("", None)


def test_the_receipt_reaches_the_parent_without_putting_the_name_in_the_url(parent, family, db_session, dirs):
    asha = child(db_session, "Asha")
    B.back_up(db_session)      # so there is a key to destroy and a file to delete

    r = parent.post(f"/api/learning/children/{asha.id}/delete",
                    data={"alias": "Asha", "spare_removed": "true"})
    assert r.status_code == 303
    location = r.headers["location"]
    assert "Asha" not in location and "asha" not in location, "the child's name must not enter history"
    assert "deleted=" in location

    page = parent.get(location).text
    assert "Deleted." in page
    assert "answers and lessons recorded" in page
    # The three promises are genuinely different strengths and must read as three.
    assert "destroyed" in page and "can no longer be opened" in page
    assert "yours to delete" in page


def test_an_unknown_table_in_the_receipt_is_shown_not_dropped():
    """A receipt that quietly omits a row is worse than an ugly one — a new kls_ table must appear
    even before anyone gives it a friendly name."""
    from api.routers.learning import _deletion_receipt

    lines = _deletion_receipt("kls_future_thing=4", "")
    assert lines == ["4 kls_future_thing"]
    assert _deletion_receipt("", "") is None

def test_after_a_week_one_backup_of_each_week_is_kept(tmp_path, monkeypatch):
    monkeypatch.setattr(K, "today", lambda: date(2027, 1, 31))
    days = [date(2027, 1, 31) - timedelta(days=n) for n in range(40)]
    for day in days:
        (tmp_path / f"{day}_120000").mkdir()
    B._prune(tmp_path)
    kept = sorted(p.name[:10] for p in tmp_path.iterdir())
    assert kept == [str(d) for d in (date(2027, 1, 3), date(2027, 1, 10), date(2027, 1, 17))] + sorted(map(str, days[:8]))


# --- months of use, and a restore that is not complete ----------------------------------------------------------

def names(dirs):
    return sorted(p.name for p in dirs[0].iterdir() if not p.name.startswith("."))


def test_a_clock_that_was_wrong_for_an_hour_does_not_stop_or_multiply_backups(family, db_session, dirs, clock):
    B.back_up_if_due(db_session)
    now = clock.at
    clock.at = now + timedelta(days=365)
    B.back_up_if_due(db_session)
    clock.at = now + timedelta(hours=2)
    for _ in range(5):
        B.back_up_if_due(db_session)
        clock.tick(hours=1)
    assert len(names(dirs)) == 2  # the one of today, and the one from the future
    clock.at = now + timedelta(days=3)
    assert B.is_late() and B.back_up_if_due(db_session) and not B.is_late()


def test_only_one_backup_of_each_past_day_stays(family, db_session, dirs, clock):
    for _ in range(12):
        for _ in range(3):
            B.back_up(db_session)
            clock.tick(minutes=1)
        clock.tick(hours=24)
    B.back_up(db_session)
    days = [n[:10] for n in names(dirs)]
    assert len(days) <= len(set(days)) + B.KEEP_ALWAYS - 1


def test_after_a_long_time_off_the_last_backups_stay(family, db_session, dirs, clock):
    for _ in range(5):
        B.back_up(db_session)
        clock.tick(hours=24)
    clock.tick(hours=24 * 60)
    B.back_up(db_session)
    assert len(names(dirs)) == B.KEEP_ALWAYS


def test_backups_from_the_future_do_not_push_out_the_newest_real_ones(family, db_session, dirs, clock):
    now = clock.at
    clock.at = now + timedelta(days=700)
    for _ in range(B.KEEP_ALWAYS):
        B.back_up(db_session)
        clock.tick(hours=24)
    for days in (0, 7, 14):
        clock.at = now + timedelta(days=days)
        B.back_up(db_session)
    clock.at = now + timedelta(days=54)
    B.back_up(db_session)
    assert len([n for n in names(dirs) if n[:4] < "2028"]) == 4


def test_a_restore_says_what_is_missing_and_changes_nothing(family, db_session, empty, dirs):
    folder = B.back_up(db_session)
    asha = child(db_session, "Asha")
    key, file = dirs[1] / B.key_name(asha), folder / f"{Path(B.key_name(asha)).stem}.enc"
    kept = file.read_bytes()
    file.unlink()
    with pytest.raises(B.BackupError, match=file.name):
        B.restore(empty, folder, all_children=True)
    file.write_bytes(kept[:-20])
    with pytest.raises(B.BackupError, match=f"{file.name} is damaged"):
        B.restore(empty, folder, all_children=True)
    file.write_bytes(kept)
    key.rename(key.with_name("saved by a browser (1).key"))
    assert empty.query(LearningChild).count() == 0
    assert B.restore(empty, folder, all_children=True) == (2, [])


def test_the_words_of_a_lesson_come_back_with_it(family, db_session, empty):
    from api.models import LearningLesson
    from engine.learning import clock as K
    for skill, status, draft in (("S01", "ready", {"scenes": []}), ("S02", "failed", {"scenes": []}), ("S03", "ready", None)):
        db_session.add(LearningLesson(skill=skill, topic="Kites", version=0, status=status, draft=draft, updated_at=K.now()))
    db_session.commit()
    B.restore(empty, B.back_up(db_session))
    assert [row.skill for row in empty.query(LearningLesson)] == ["S01"]
