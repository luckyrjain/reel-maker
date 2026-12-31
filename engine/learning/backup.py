"""Export, delete, backup and restore (ticket B6).

Rules are numbered in docs/specs/2026-12-learning-p0-build-spec.md (BAK-*, DATA-4).

A backup is a folder named after its time, holding shared.zip (packages, approvals, pictures and
sound) and one file per child, encrypted with that child's own key. The keys live in another folder,
so deleting a key makes every copy of that child's backups unreadable, wherever the copies are.

Restoring, on a machine whose database is migrated and holds no learning data:
    python -m engine.learning.backup restore <backup folder>
"""
import argparse
import hashlib
import json
import logging
import os
import re
import shutil
import tempfile
import zipfile
from datetime import date, datetime, timedelta
from pathlib import Path
from zoneinfo import ZoneInfo

from cryptography.fernet import Fernet, InvalidToken
from sqlalchemy import Date, DateTime, delete, func, insert, select, text
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.orm import Session

from api.config import settings
from api.models import Base, LearningChapter, LearningCourse, LearningStudio, LearningApproval, LearningChild, LearningDevice, LearningEvent, LearningLesson, LearningPackage, \
    LearningPairingCode, LearningShown
from api.state import CHILD_TRANSITIONS, PACKAGE_TRANSITIONS, transition
from engine.learning import clock, courses, packages, play
from engine.learning.children import ChildError, get_child

_log = logging.getLogger(__name__)

FORMAT = 1
KEEP_DAYS, KEEP_EACH_DAY, KEEP_ALWAYS = 30, 7, 4  # BAK-7
SHARED = "shared.zip"
_NAME = re.compile(r"(\d{4}-\d{2}-\d{2})_\d{6}")

# Derived from the models, so a child-linked table added later is deleted and backed up without a change here.
_TABLES = [t for t in Base.metadata.sorted_tables if t.name.startswith("kls_")]
_CHILD_TABLES = [t for t in _TABLES if "child_id" in t.c]
# BAK-5 revokes these on every restore, so a backup has no use for them.
_NOT_BACKED_UP = {LearningDevice.__tablename__, LearningPairingCode.__tablename__}


class BackupError(ValueError):
    """A refusal whose message is safe to show."""


# --- folders and keys --------------------------------------------------------------------

def _folders() -> tuple[Path, Path]:
    return Path(settings.learning_backup_dir).resolve(), Path(settings.learning_keys_dir).resolve()


def _write_private(path: Path, data: bytes) -> None:
    """Whole or not at all, and readable only by this user."""
    path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    fd, tmp = tempfile.mkstemp(dir=path.parent)  # created with mode 0600
    try:
        with os.fdopen(fd, "wb") as f:
            f.write(data)
            f.flush()
            os.fsync(f.fileno())
        os.replace(tmp, path)
    except BaseException:
        Path(tmp).unlink(missing_ok=True)
        raise


def _key_code(key: bytes) -> str:
    return hashlib.sha256(key).hexdigest()[:12]


def _stem(child: LearningChild) -> str:
    return f"child-{child.id}-{child.key_code}"


def key_name(child: LearningChild) -> str:
    return f"{_stem(child)}.key"


def _read_key(path: Path) -> bytes | None:
    """The key, if the file is there and is the key its name says."""
    key = path.read_bytes().strip() if path.is_file() else b""
    return key if key and path.stem.endswith(f"-{_key_code(key)}") else None


def _find_key(folder: Path, stem: str) -> bytes | None:
    """For a restore: also a spare copy that a browser saved under another name, such as "child-1-abc (1).key"."""
    for path in [folder / f"{stem}.key", *sorted(folder.glob("*.key"))]:
        key = path.read_bytes().strip() if path.is_file() else b""
        if key and stem.endswith(f"-{_key_code(key)}"):
            return key
    return None


def _ensure_key(child: LearningChild) -> bytes:
    """The child's key. A missing one is replaced, and the parent is asked to save the new one.
    Call it with the child's row locked, so that it cannot bring back a key that a delete has removed."""
    backups, folder = _folders()
    if backups.is_relative_to(folder) or folder.is_relative_to(backups):  # BAK-2
        raise BackupError("LEARNING_KEYS_DIR and LEARNING_BACKUP_DIR must be separate folders.")
    key = _read_key(folder / key_name(child)) if child.key_code else None
    if key is None:
        key = Fernet.generate_key()
        child.key_code, child.key_saved_at = _key_code(key), None
        _write_private(folder / key_name(child), key)
    return key


def spare_key(db: Session, child_id: int) -> tuple[str, bytes]:
    """The file name and content of the copy the parent keeps (BAK-2)."""
    child = get_child(db, child_id, lock=True)
    key = _ensure_key(child)
    db.commit()
    return key_name(child), key


def confirm_key_saved(db: Session, child_id: int, code: str) -> None:
    child = get_child(db, child_id, lock=True)
    if code != child.key_code:
        raise ChildError("This key has been replaced. Save the new one.")
    child.key_saved_at = clock.now()
    db.commit()


# --- backup --------------------------------------------------------------------------------

def _plain(row) -> dict:
    return {name: (clock.aware(v) if isinstance(v, datetime) else v).isoformat() if isinstance(v, date) else v
            for name, v in row.items()}


def _rows(db: Session, table, *where) -> list[dict]:
    return [_plain(row) for row in db.execute(select(table).where(*where).order_by(*table.primary_key)).mappings()]


def _child_file(db: Session, child: LearningChild) -> bytes:
    key = _ensure_key(child)
    db.flush()
    tables = {LearningChild.__tablename__: _rows(db, LearningChild.__table__, LearningChild.id == child.id)}
    for table in _CHILD_TABLES:
        if table.name not in _NOT_BACKED_UP:
            tables[table.name] = _rows(db, table, table.c.child_id == child.id)
    return Fernet(key).encrypt(json.dumps({"format": FORMAT, "tables": tables}).encode())


def _write_shared(db: Session, path: Path, children: list[str]) -> None:
    # One statement, so that an approval and the status it led to cannot be saved apart.
    pairs = db.query(LearningPackage, LearningApproval).outerjoin(
        LearningApproval, LearningApproval.package_code == LearningPackage.code).order_by(LearningPackage.code).all()

    def plain(rows: dict) -> list[dict]:
        return [_plain({c.name: getattr(row, c.name) for c in row.__table__.c}) for row in rows.values()]

    found = {p.code: p for p, _ in pairs}
    tables = {LearningPackage.__tablename__: plain(found),
              LearningApproval.__tablename__: plain({a.id: a for _, a in pairs if a is not None})}
    # Chapters before courses: one that is added in between must not arrive without its course.
    tables |= {t.name: _rows(db, t) for t in (LearningChapter.__table__, LearningCourse.__table__, LearningStudio.__table__)}
    # The words of a lesson, without which it cannot be changed or get new questions.
    tables[LearningLesson.__tablename__] = _rows(db, LearningLesson.__table__, LearningLesson.status == "ready", LearningLesson.draft.isnot(None))
    with zipfile.ZipFile(path, "w", zipfile.ZIP_DEFLATED) as out:
        out.writestr("shared.json", json.dumps({"format": FORMAT, "tables": tables, "children": children}, ensure_ascii=False))
        for sha256 in sorted({m["sha256"] for p in found.values() for m in packages.media_items(p.content)}):
            try:
                out.writestr(f"media/{sha256}", packages.read_media(sha256))
            except packages.PackageError:
                # One lost picture must not stop the children's backups. It cannot be released again either.
                _log.warning("learning backup: media %s is missing or damaged and was left out", sha256[:12])


def back_up(db: Session) -> Path:
    """BAK-1. The folder gets its final name only when every file in it is complete."""
    root, _ = _folders()
    root.mkdir(mode=0o700, parents=True, exist_ok=True)
    name = clock.now().astimezone(ZoneInfo(settings.household_timezone)).strftime("%Y-%m-%d_%H%M%S")
    work, saved = Path(tempfile.mkdtemp(prefix=".unfinished-", dir=root)), []
    try:
        for (child_id,) in db.query(LearningChild.id).order_by(LearningChild.id).all():
            try:
                child = get_child(db, child_id, lock=True)  # every writer locks it, so the rows agree
            except LookupError:
                db.rollback()  # deleted since the list was read
                continue
            data = _child_file(db, child)  # may give the child a key, which the file name needs
            _write_private(work / f"{_stem(child)}.enc", data)
            saved.append(f"{_stem(child)}.enc")
            db.commit()
        # Last, so that every package a child's rows mention is in it: packages are never deleted.
        _write_shared(db, work / SHARED, saved)
        db.rollback()
        work.rename(root / name)
    except BaseException:
        db.rollback()
        shutil.rmtree(work, ignore_errors=True)
        raise
    _prune(root)
    return root / name


def _prune(root: Path) -> None:
    weeks, days, newest = set(), set(), set([p.name for p in finished() if date.fromisoformat(p.name[:10]) <= clock.today()][:KEEP_ALWAYS])
    for path in sorted(root.iterdir(), reverse=True):  # the newest first
        match = _NAME.fullmatch(path.name)
        day = match and date.fromisoformat(match[1])
        age = clock.today() - day if match else None
        # Each holds all the videos, so after some days one a week has to do.
        extra = match and (age > timedelta(days=KEEP_EACH_DAY) and day.isocalendar()[:2] in weeks or age > timedelta(0) and day in days)
        if match:
            weeks.add(day.isocalendar()[:2])
            days.add(day)
        # After a long time off, the newest ones are all there is: whatever their age, they stay until newer ones are there.
        if match and path.name not in newest and (extra or age > timedelta(days=KEEP_DAYS)):
            shutil.rmtree(path)
        elif path.name.startswith(".unfinished-") and clock.now().timestamp() - path.stat().st_mtime > 86400:
            shutil.rmtree(path)  # left by a computer that was switched off half way


def finished() -> list[Path]:
    """Newest first."""
    root, _ = _folders()
    return sorted((p for p in root.iterdir() if _NAME.fullmatch(p.name)), reverse=True) if root.is_dir() else []


def last_day() -> date | None:
    """Of the last backup. One from "tomorrow", made while the clock was wrong, does not count: it would hide missing ones."""
    days = (date.fromisoformat(path.name[:10]) for path in finished())
    return next((day for day in days if day <= clock.today()), None)


def is_late() -> bool:
    last = last_day()
    return last is None or clock.today() - last > timedelta(days=1)


def back_up_if_due(db: Session) -> Path | None:
    """Once per household day, whenever the computer is on: a home computer is often off at night."""
    if last_day() == clock.today():
        return None
    if not db.query(LearningChild.id).first() and not db.query(LearningPackage.code).first():
        return None  # this installation only makes videos
    return back_up(db)


# --- delete and export ---------------------------------------------------------------------

def delete_child(db: Session, child_id: int, *, alias: str, spare_removed: bool) -> dict[str, int | str]:
    """BAK-3. The rows and the key go together: if the key cannot be removed, the rows stay.

    Returns a RECEIPT of what went: a row count per table, the number of backup files removed, and
    the code of the key that was destroyed. A deletion nobody can check is a promise rather than a
    guarantee, and this is the one operation where the parent should be able to see that the thing
    they asked for actually happened.
    """
    child = get_child(db, child_id, lock=True)
    if alias.strip().casefold() != child.alias.casefold():
        raise ChildError("Type the child's nickname to confirm.")
    if not spare_removed:
        raise ChildError("First remove the spare copies of the key, then tick the box.")
    receipt: dict[str, int | str] = {"key_code": child.key_code or "none"}
    # Counted before the delete, in the same transaction and under the same row lock, so the number
    # reported is the number that went rather than a second guess at it.
    for table in _CHILD_TABLES:
        receipt[table.name] = db.scalar(
            select(func.count()).select_from(table).where(table.c.child_id == child_id)
        ) or 0
    # Pairing codes first: a device being paired right now holds its code, and must be waited for
    # before the devices are deleted.
    for table in sorted(reversed(_CHILD_TABLES), key=lambda t: t.name != LearningPairingCode.__tablename__):
        db.execute(delete(table).where(table.c.child_id == child_id))
    stem, (backups, keys) = _stem(child), _folders()
    db.execute(delete(LearningChild).where(LearningChild.id == child_id))
    removed = 0
    try:
        for path in backups.glob(f"*/{stem}.enc"):  # unreadable without the key, but no reason to keep them
            path.unlink()
            removed += 1
        (keys / f"{stem}.key").unlink(missing_ok=True)
    except OSError as e:
        raise ChildError("The key or a backup file could not be removed, so the child was not deleted.") from e
    db.commit()
    receipt["backup_files"] = removed
    return receipt


def export_child(db: Session, child_id: int) -> dict:
    """Everything stored about one child, in words a parent can read. No code or token hashes."""
    child = get_child(db, child_id)
    events: dict[int, list[dict]] = {}
    shown = db.query(LearningShown, LearningPackage).join(
        LearningPackage, LearningPackage.code == LearningShown.package_code).filter(
        LearningShown.child_id == child_id).order_by(LearningShown.id).all()
    options = {row.id: {o["option_id"]: o["text"] for o in p.content.get("options", ())} for row, p in shown}
    for e in db.query(LearningEvent).filter(LearningEvent.child_id == child_id).order_by(LearningEvent.seq):
        entry = {"type": e.type, "at": clock.aware(e.at).isoformat()}
        if e.type == "answer":
            entry |= {"chose": options[e.shown_id].get(e.option_id), "correct": e.correct, "with_hint": e.assisted}
        events.setdefault(e.shown_id, []).append(entry)
    devices = db.query(LearningDevice).filter(LearningDevice.child_id == child_id).order_by(LearningDevice.id)
    fields = ("alias", "age_band", "band_confirmed_on", "theme", "status", "created_at", "next_code")
    return {
        "exported_at": clock.now().isoformat(),
        "child": _plain({name: getattr(child, name) for name in fields}),
        "devices": [_plain({n: getattr(d, n) for n in ("created_at", "expires_at", "revoked_at")}) for d in devices],
        "activities": [{
            "skill": p.skill, "name": play.name_of(p), "type": p.type, "version": p.code, "shown_at": clock.aware(row.shown_at).isoformat(),
            **({"question": p.content["prompt"], "options_in_order": [options[row.id][i] for i in row.option_order]}
               if p.type == "CHECK" else {}),
            "events": events.get(row.id, [])} for row, p in shown],
    }


# --- restore -------------------------------------------------------------------------------

def lock_after_restore(db: Session) -> None:
    """BAK-5. Nothing is served until the parent resumes each child and releases each package again."""
    db.execute(delete(LearningPairingCode))
    for studio in db.query(LearningStudio):
        studio.on, studio.busy_until = False, None
    courses.forget_lost_lessons(db, {skill for (skill,) in db.query(LearningLesson.skill)})
    for device in db.query(LearningDevice).filter(LearningDevice.revoked_at.is_(None)):
        device.revoked_at = clock.now()
    for child in db.query(LearningChild).filter(LearningChild.status == "active"):
        transition(child, "paused", CHILD_TRANSITIONS)
    for package in db.query(LearningPackage).filter(LearningPackage.status == "released"):
        transition(package, "approved", PACKAGE_TRANSITIONS)
        given = packages.approvals(db, package.code)
        # In use means after the parent's approval: one given later was given by someone who had read the failure.
        failed = "ai_failed" in given and "ai_check" not in given and (
            "parent" not in given or given["parent"].id < given["ai_failed"].id)
        if failed or not packages.may_be_released(package.skill, given):  # it failed an AI check while in use: the parent has to read that first
            package.previewed_at = None
            if "parent" in given:
                db.delete(given["parent"])
            transition(package, "draft", PACKAGE_TRANSITIONS)
    db.flush()


def _payload(data: bytes) -> dict:
    payload = json.loads(data)
    if payload["format"] != FORMAT:
        raise BackupError(f"This backup has format {payload['format']}, and this version reads {FORMAT}.")
    return payload["tables"]


def _insert(db: Session, tables: dict) -> None:
    for table in _TABLES:  # in foreign-key order
        for row in tables.get(table.name, ()):
            values = {}
            for name, value in row.items():
                if value is None:
                    continue  # left out, so that a JSON column gets NULL and not the JSON value null
                kind = table.c[name].type
                if isinstance(kind, DateTime):
                    value = datetime.fromisoformat(value)
                elif isinstance(kind, Date):
                    value = date.fromisoformat(value)
                values[name] = value
            db.execute(insert(table).values(values))


def _continue_ids(db: Session) -> None:
    """PostgreSQL's id counters know nothing about rows inserted with their ids."""
    if db.get_bind().dialect.name != "postgresql":
        return
    for table in _TABLES:
        top = db.execute(select(func.max(table.c.id))).scalar() if "id" in table.c else None
        if top:
            db.execute(text("SELECT setval(pg_get_serial_sequence(:t, 'id'), :top)"), {"t": table.name, "top": top})


def restore(db: Session, folder: Path, *, all_children: bool = False) -> tuple[int, list[str]]:
    """Returns the number of children restored and the files that had no key or were not there. All or nothing. With
    `all_children` such a file is a reason to change nothing."""
    _, keys = _folders()
    if not _NAME.fullmatch(folder.name) or not (folder / SHARED).is_file():
        raise BackupError("This is not a finished backup folder.")
    if any(db.execute(select(table).limit(1)).first() for table in _TABLES if table.name != LearningLesson.__tablename__):
        raise BackupError("This database already holds learning data. Restore only into an empty one.")
    unread, restored = [], 0
    try:
        db.execute(delete(LearningLesson))  # requests made here have nothing to do with what comes back
        with zipfile.ZipFile(folder / SHARED) as shared:
            tables = _payload(shared.read("shared.json"))
            unread += sorted(n for n in json.loads(shared.read("shared.json")).get("children", []) if not (folder / n).is_file())
            for row in tables[LearningPackage.__tablename__]:
                packages.validate_content(row["content"])
                if packages.version_code(row["content"]) != row["code"]:
                    raise BackupError("A package in this backup was changed after it was saved.")
            _insert(db, tables)
            for name in shared.namelist():
                if name.startswith("media/"):
                    packages.store_media(name.removeprefix("media/"), shared.read(name))
        for path in sorted(folder.glob("child-*.enc")):
            key = _find_key(keys, path.stem)
            if key is None:
                unread.append(path.name)
                continue
            try:
                _insert(db, _payload(Fernet(key).decrypt(path.read_bytes())))
            except InvalidToken as e:
                raise BackupError(f"The file {path.name} is damaged.") from e
            restored += 1
        if unread and all_children:
            raise BackupError(f"There is no key for these files, or they are missing from the folder: {', '.join(unread)}. Put each child's .key file "
                              "into the keys folder and try again. If these children were deleted, or cannot be brought back, "
                              "add --without-missing-children.")
        _continue_ids(db)
        lock_after_restore(db)
        db.commit()
    except (BackupError, packages.PackageError):
        db.rollback()
        raise
    except (InvalidToken, zipfile.BadZipFile, KeyError, TypeError, ValueError, SQLAlchemyError) as e:
        db.rollback()
        raise BackupError(f"This backup is damaged or from a newer version ({type(e).__name__}).") from e
    return restored, unread


def main(argv: list[str] | None = None) -> int:
    from api.db import SessionLocal

    parser = argparse.ArgumentParser(prog="python -m engine.learning.backup")
    commands = parser.add_subparsers(dest="command", required=True)
    commands.add_parser("now", help="make a backup now")
    again = commands.add_parser("restore", help="restore into an empty database")
    again.add_argument("folder", type=Path)
    again.add_argument("--without-missing-children", action="store_true", help="go on although a child's file or key is missing")
    commands.add_parser("lock", help="after restoring the database some other way: disconnect every device, "
                                     "pause every child and take back every release")
    args = parser.parse_args(argv)
    db = SessionLocal()
    try:
        if args.command == "now":
            print(f"Saved {back_up(db)}")
        elif args.command == "lock":
            lock_after_restore(db)
            db.commit()
            print("Locked. Resume each child and release each package again.")
        else:
            restored, unread = restore(db, args.folder.resolve(), all_children=not args.without_missing_children)
            print(f"Children restored: {restored}. Everything is locked: open Children and devices to resume "
                  "each child, connect the devices again, and release each package again.")
            for name in unread:
                print(f"Not restored, its key or its file is missing: {name}")
        return 0
    except (BackupError, packages.PackageError) as e:
        print(f"Nothing was changed. {e}")
        return 1
    finally:
        db.close()


if __name__ == "__main__":
    raise SystemExit(main())
