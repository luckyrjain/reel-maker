"""What a child is shown and how answers are recorded (ticket B4).

Rules are numbered in docs/specs/2026-12-learning-p0-build-spec.md (SES-*, PKG-7, DATA-2).
Every write locks the child's row first, so one child's requests run one at a time; the unique
keys on kls_shown and kls_event back that up.

Until the evidence stages exist (B5) this serves only what needs none: skills without
prerequisites, their lesson, then ACQUIRE questions.
"""
import re
import secrets
from datetime import date, timedelta

from sqlalchemy import func
from sqlalchemy.orm import Session

from api.models import LearningChild, LearningEvent, LearningPackage, LearningShown
from engine.learning import clock, packages
from engine.learning.children import get_child
from engine.learning.clock import aware, learning_day

SKILL_NAMES = {
    "G01": "Wheels, axles and ramps", "L02": "Match words and pictures", "L04": "Put a story in order",
    "M01": "Count to 20", "M03": "Add within 100, without carrying",
    "M04": "Subtract within 100, without borrowing",
}
OPEN_SKILLS = ("G01", "L02", "M01")  # the ones with no prerequisites (EV-6)
SITTING_GAP = timedelta(minutes=30)
MAX_LESSONS, MAX_CHECKS = 1, 3       # per sitting (SES-2)
MAX_ACQUIRE_PER_DAY = 2              # per skill and learning day (SES-3)
OUTCOMES = ("answer", "skip")


class Conflict(Exception):
    """This question already has its one answer or skip."""


# --- reading ---------------------------------------------------------------------------------

def _events(db: Session, child_id: int) -> list[LearningEvent]:
    return db.query(LearningEvent).filter(LearningEvent.child_id == child_id).order_by(LearningEvent.seq).all()


def sitting(events: list[LearningEvent]) -> set[int]:
    """The activities used since the last break of SITTING_GAP or more."""
    ids, later = set(), clock.now()
    for event in reversed(events):
        if later - aware(event.at) >= SITTING_GAP:
            break
        ids.add(event.shown_id)
        later = aware(event.at)
    return ids


def next_activity(db: Session, child: LearningChild) -> LearningPackage | None:
    events = _events(db, child.id)
    current = sitting(events)
    ended = {e.shown_id for e in events if e.type in (*OUTCOMES, "finish")}
    shown = {row.package_code: row for row in
             db.query(LearningShown).filter(LearningShown.child_id == child.id)}
    sent = {p.code: p for p in db.query(LearningPackage).filter(LearningPackage.code.in_(shown))}
    in_sitting = [sent[code].type for code, row in shown.items() if row.id in current]
    released = db.query(LearningPackage).filter(
        LearningPackage.status == "released", LearningPackage.skill.in_(OPEN_SKILLS)).order_by(
        LearningPackage.skill, LearningPackage.family, LearningPackage.code).all()

    def fits(package: LearningPackage) -> bool:
        row = shown.get(package.code)
        limit = MAX_LESSONS if package.type == "LESSON" else MAX_CHECKS
        return (row is not None and row.id in current) or in_sitting.count(package.type) < limit

    # A question already sent comes back until it is answered or skipped.
    for package in released:
        row = shown.get(package.code)
        if package.type == "CHECK" and row and row.id not in ended and fits(package):
            return package

    # So does a lesson left half way, even if the child has since chosen other pictures.
    for package in released:
        row = shown.get(package.code)
        if package.type == "LESSON" and row and row.id in current and row.id not in ended:
            return package

    seen_families = {row.family for row in shown.values() if row.family}
    today = clock.today()
    for skill in OPEN_SKILLS:
        mine = [p for p in released if p.skill == skill]
        taught = any(sent[code].skill == skill and sent[code].type == "LESSON" and row.id in ended
                     for code, row in shown.items())
        if not taught:
            lessons = {p.theme: p for p in mine if p.type == "LESSON"}
            lesson = lessons.get(child.theme) or lessons.get("neutral")
            if lesson and fits(lesson):
                return lesson
            continue
        served_today = sum(1 for code, row in shown.items() if sent[code].skill == skill
                           and sent[code].role == "ACQUIRE" and learning_day(row.shown_at) == today)
        if served_today >= MAX_ACQUIRE_PER_DAY:
            continue
        for package in mine:
            if package.role == "ACQUIRE" and package.family not in seen_families and fits(package):
                return package
    return None


def _shown(db: Session, child: LearningChild, code: str) -> tuple[LearningPackage, LearningShown]:
    package = packages.servable_package(db, code)
    row = db.query(LearningShown).filter(
        LearningShown.child_id == child.id, LearningShown.package_code == code).one_or_none()
    if row is None:
        raise LookupError("activity not found")
    return package, row


def view(db: Session, child: LearningChild, code: str) -> dict:
    """Everything the page may contain, and nothing that is not due yet (SES-6)."""
    package, row = _shown(db, child, code)
    events = _events(db, child.id)
    if row.id not in sitting(events):
        raise LookupError("activity is not open")  # looking again later goes through open()
    content = package.content
    if package.type == "LESSON":
        return {"code": code, "type": "LESSON", "skill": package.skill,
                "scenes": [{k: s[k] for k in ("text", "media")} for s in content["scenes"]]}
    mine = {e.type: e for e in events if e.shown_id == row.id}
    by_id = {o["option_id"]: o for o in content["options"]}
    page = {"code": code, "type": "CHECK", "skill": package.skill, "prompt": content["prompt"],
            "media": content["media"],
            "options": [{k: by_id[i][k] for k in ("text", "media")} for i in row.option_order]}
    outcome = mine.get("answer") or mine.get("skip")
    if "hint" in mine:
        page["hint"] = content["hint"]
    if outcome:
        page |= {"outcome": outcome.type, "correct": outcome.correct, "explanation": content["explanation"],
                 "answer": by_id[content["correct_option_id"]]["text"]}
    return page


def media(db: Session, child: LearningChild, sha256: str) -> bytes:
    """Only media of a released activity this child has been sent."""
    for (code,) in db.query(LearningShown.package_code).filter(LearningShown.child_id == child.id):
        try:
            return packages.servable_media(db, code, sha256)
        except LookupError:
            continue
    raise LookupError("media not found")


def themes(db: Session) -> list[str]:
    rows = db.query(LearningPackage.theme).filter(
        LearningPackage.type == "LESSON", LearningPackage.status == "released").distinct()
    return sorted({"neutral"} | {theme for (theme,) in rows})


def journal(db: Session, child: LearningChild) -> list[tuple[date, list[str]]]:
    """DASH-D: what was practised on which day. Never how it went."""
    skills = dict(db.query(LearningPackage.code, LearningPackage.skill).join(
        LearningShown, LearningShown.package_code == LearningPackage.code).filter(LearningShown.child_id == child.id))
    days: dict[date, list[str]] = {}
    for event in reversed(_events(db, child.id)):
        names = days.setdefault(learning_day(event.at), [])
        name = SKILL_NAMES[skills[event.package_code]]
        if name not in names:
            names.append(name)
    return list(days.items())


# --- writing ---------------------------------------------------------------------------------

def _record(db: Session, row: LearningShown, kind: str, **fields) -> None:
    last = db.query(func.max(LearningEvent.seq)).filter(LearningEvent.child_id == row.child_id).scalar() or 0
    db.add(LearningEvent(child_id=row.child_id, seq=last + 1, type=kind, shown_id=row.id,
                         package_code=row.package_code, at=clock.now(), **fields))
    db.flush()


def _mine(db: Session, row: LearningShown) -> dict[str, LearningEvent]:
    return {e.type: e for e in db.query(LearningEvent).filter(LearningEvent.shown_id == row.id)}


def set_theme(db: Session, child: LearningChild, theme: str) -> None:
    if theme not in themes(db):
        raise LookupError("theme not found")
    get_child(db, child.id, lock=True).theme = theme
    db.commit()


def open_activity(db: Session, child: LearningChild, code: str) -> None:
    """Send the activity to the child. From here its family counts as seen (SES-4)."""
    child = get_child(db, child.id, lock=True)
    packages.servable_package(db, code)
    row = db.query(LearningShown).filter(
        LearningShown.child_id == child.id, LearningShown.package_code == code).one_or_none()
    if row is not None and row.id in sitting(_events(db, child.id)):
        db.commit()
        return
    offered = next_activity(db, child)
    if offered is None or offered.code != code:
        raise LookupError("activity is not offered")
    if row is None:
        order = None
        if offered.type == "CHECK":
            order = [o["option_id"] for o in offered.content["options"]]
            secrets.SystemRandom().shuffle(order)
        row = LearningShown(child_id=child.id, package_code=code, family=offered.family,
                            option_order=order, shown_at=clock.now())
        db.add(row)
        db.flush()
    _record(db, row, "open")
    db.commit()


def _act_on(db: Session, child: LearningChild, code: str, kind: str) -> tuple[LearningPackage, LearningShown]:
    get_child(db, child.id, lock=True)
    package, row = _shown(db, child, code)
    if package.type != kind:
        raise LookupError("activity not found")
    return package, row


def finish_lesson(db: Session, child: LearningChild, code: str) -> None:
    _, row = _act_on(db, child, code, "LESSON")
    if "finish" not in _mine(db, row):
        _record(db, row, "finish")
    db.commit()


def hint(db: Session, child: LearningChild, code: str) -> None:
    _, row = _act_on(db, child, code, "CHECK")
    if not {"hint", *OUTCOMES} & _mine(db, row).keys():
        _record(db, row, "hint")
    db.commit()


def skip(db: Session, child: LearningChild, code: str) -> None:
    _, row = _act_on(db, child, code, "CHECK")
    mine = _mine(db, row)
    if "answer" in mine:
        raise Conflict
    if "skip" not in mine:
        _record(db, row, "skip")
    db.commit()


def answer(db: Session, child: LearningChild, code: str, *, choice: int, key: str) -> None:
    """SES-5. `choice` is the position on this child's screen; the option id is what is stored."""
    if not re.fullmatch(r"[\w-]{16,64}", key, re.ASCII) or choice not in (1, 2, 3):
        raise ValueError("bad answer")
    package, row = _act_on(db, child, code, "CHECK")
    repeat = db.query(LearningEvent).filter(
        LearningEvent.child_id == child.id, LearningEvent.idempotency_key == key).one_or_none()
    if repeat is not None and repeat.shown_id == row.id:
        db.commit()
        return
    mine = _mine(db, row)
    if repeat is not None or set(OUTCOMES) & mine.keys():
        raise Conflict
    option_id = row.option_order[choice - 1]
    _record(db, row, "answer", option_id=option_id, assisted="hint" in mine,
            correct=option_id == package.content["correct_option_id"], idempotency_key=key)
    db.commit()
