"""What still stands between this installation and a child using it (ticket B9, spec section 18).

Only what the app can see for itself. The rest, such as a real tablet and a practice restore, is a
list for the parent in docs/learning-trial.md.
"""
from collections import Counter
from typing import NamedTuple

from sqlalchemy.orm import Session

from api.config import settings
from api.models import LearningChild, LearningPackage
from engine.learning import backup, children, clock, evidence, packages, play

CHECKS_NEEDED = {"ACQUIRE": 5, "TRANSFER": 3, "DELAYED": 3}  # for each built-in skill (section 14)


class Check(NamedTuple):
    title: str
    problems: list[str]


def _content(released: list[LearningPackage]) -> list[str]:
    """Only subjects that are in use: with lessons made by the app nobody needs the six built-in ones."""
    if not released:
        return ["Nothing is released yet. Approve a lesson on the Lessons page first."]
    problems, in_use = [], {p.skill: play.name_of(p) for p in released}
    for skill, name in in_use.items():
        mine = [p for p in released if p.skill == skill]
        needed = packages.NEEDED if packages.is_own_topic(skill) else CHECKS_NEEDED
        have = Counter(p.role for p in mine if p.type == "CHECK")
        missing = [f"{n - have[role]} {play.ROLE_NAMES[role]} question{'s' * (n - have[role] > 1)}" for role, n in needed.items() if have[role] < n]
        if not any(p.type == "LESSON" and p.theme == "neutral" for p in mine):
            missing.insert(0, "the lesson")
        if missing:
            problems.append(f"{name} still needs {', '.join(missing)}.")
        for first in evidence.PREREQUISITES.get(skill, ()):
            if first not in in_use:  # EV-6: it would never be offered
                problems.append(f"{name} waits for \"{play.SKILL_NAMES[first]}\", which is not released.")
    return problems


def _files(released: list[LearningPackage]) -> list[str]:
    problems = []
    for p in released:
        code = packages.short_code(p.code)
        if not packages.every_part_has_audio(p.content):
            problems.append(f"{p.skill} {code} has no recording.")
        try:
            for item in packages.media_items(p.content):
                packages.read_media(item["sha256"])
        except packages.PackageError as e:
            problems.append(f"{p.skill} {code}: {e}")
    return problems


def _backups(db: Session) -> list[str]:
    problems = ["There is no backup from today or yesterday."] if backup.is_late() else []
    return problems + [f"The spare key of {c.alias} is not stored yet."
                       for c in db.query(LearningChild).filter(LearningChild.key_saved_at.is_(None)).order_by(LearningChild.id)]


def _child(db: Session) -> list[str]:
    active = db.query(LearningChild).filter(LearningChild.status == "active", LearningChild.age_band == children.AGE_BAND)
    if not active.first():
        return ["No child aged 7 to 9 is active."]
    return [f"No device is connected for {c.alias}." for c in active.order_by(LearningChild.id)
            if not any(clock.aware(d.expires_at) > clock.now() for d in children.devices(db, c.id))]


def released_without_teacher(db: Session) -> int:
    return sum("educator" not in packages.approvals(db, code) for (code,) in
               db.query(LearningPackage.code).filter(LearningPackage.status == "released"))


def report(db: Session) -> list[Check]:
    released = sorted(db.query(LearningPackage).filter(LearningPackage.status == "released").order_by(LearningPackage.family),
                      key=lambda p: packages.skill_order(p.skill))
    return [
        Check("Every subject in use is complete", _content(released)),
        # P0-41. release() already insists on this: here it is read back from what is stored.
        Check("Every released item was checked by someone else and approved by a parent", [
            f"{p.skill} {packages.short_code(p.code)} was not." for p in released
            if not packages.may_be_released(p.skill, packages.approvals(db, p.code))] if released else ["Nothing is released yet."]),
        Check("Every released item can be heard and its files are intact",
              _files(released) if released else ["Nothing is released yet."]),
        Check("Backups work and the spare keys are stored", _backups(db)),
        # The operator reads this in a browser, so it names what to do, not the variable to set.
        Check("The tablet can reach this computer", [] if settings.learning_child_host.lower() != "localhost" else [
            "This computer is still set to 'localhost', which a tablet cannot reach. Whoever set this up "
            "needs to give it a name on your home network."]),
        Check("A child and a device are connected", _child(db)),
    ]
