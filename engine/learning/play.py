"""What a child is shown and how answers are recorded (tickets B4 and B5).

Rules are numbered in docs/specs/2026-12-learning-p0-build-spec.md (SES-*, PKG-7, DATA-2).
Every write locks the child's row first, so one child's requests run one at a time; the unique
keys on kls_shown and kls_event back that up.

What comes next follows section 8; the stages it depends on come from evidence.py.
"""
import re
import secrets
from collections import Counter
from dataclasses import dataclass
from datetime import date, timedelta

from sqlalchemy import func
from sqlalchemy.orm import Session

from api.models import LearningChild, LearningEvent, LearningLesson, LearningPackage, LearningShown, LearningStudio
from engine.learning import clock, courses, evidence, packages
from engine.learning.children import get_child
from engine.learning.clock import aware, learning_day

SKILL_NAMES = {
    "G01": "Wheels, axles and ramps", "L02": "Match words and pictures", "L04": "Put a story in order",
    "M01": "Count to 20", "M03": "Add within 100, without carrying",
    "M04": "Subtract within 100, without borrowing",
}
# What the CHILD is shown. SKILL_NAMES above says what was tested, for the parent's screens and the
# teacher's review pack; those words ("within 100, without carrying") are the curriculum's, and a
# six-year-old cannot read them. Same keys, always.
CHILD_SKILL_NAMES = {
    "G01": "Wheels and ramps", "L02": "Words and pictures", "L04": "Putting a story in order",
    "M01": "Counting to 20", "M03": "Adding big numbers", "M04": "Taking away big numbers",
}
# "Same keys, always" was a comment and nothing else. `name_of` indexes these with [], so a seventh
# skill added above and forgotten here raises KeyError while rendering the CHILD's home page -- the
# one app with no operator watching it and no JavaScript to fall back on. One line, checked at import.
if CHILD_SKILL_NAMES.keys() != SKILL_NAMES.keys():   # a raise, not an assert: python -O strips those
    raise RuntimeError(f"every skill needs a word a child can read, missing: "
                       f"{sorted(SKILL_NAMES.keys() ^ CHILD_SKILL_NAMES.keys())}")
ROLE_NAMES = {"ACQUIRE": "practice", "TRANSFER": "using it in a new way", "DELAYED": "remembering it later"}
SITTING_GAP = timedelta(minutes=30)
MAX_LESSONS, MAX_CHECKS = 1, 3       # per sitting (SES-2)
MAX_ACQUIRE_PER_DAY = 2              # per skill and learning day (SES-3)
MAX_IN_PROGRESS = 3                  # no new lesson while this many still have practice questions (SES-10)
OUTCOMES = ("answer", "skip")


def name_of(package: LearningPackage, names: dict[str, str] = SKILL_NAMES) -> str:
    """What the subject is called. A family topic brings its own name (TOP-1).

    `names` is which wording to fall back on for a fixed skill: SKILL_NAMES says what was TESTED, for
    the parent's screens and the export, and CHILD_SKILL_NAMES is what a child is shown, because
    "Add within 100, without carrying" is the curriculum's phrasing. A family topic names itself
    either way.
    """
    return package.content.get("topic") or names[package.skill]


def child_name_of(package: LearningPackage) -> str:
    """`name_of` in the child's own words — what the child app registers as its filter."""
    return name_of(package, CHILD_SKILL_NAMES)


def skill_names(db: Session) -> dict[str, str]:
    return SKILL_NAMES | packages.topic_names(db)  # one code, one name (TOP-2)


class Conflict(Exception):
    """This question already has its one answer or skip."""


# --- reading ---------------------------------------------------------------------------------

def _events(db: Session, child_id: int) -> list[LearningEvent]:
    return db.query(LearningEvent).filter(LearningEvent.child_id == child_id).order_by(LearningEvent.seq).all()


def _this_sitting(events: list[LearningEvent]) -> int:
    """Where the events since the last break of SITTING_GAP or more begin."""
    start, later = len(events), clock.now()
    while start and later - aware(events[start - 1].at) < SITTING_GAP:
        start -= 1
        later = aware(events[start].at)
    return start


def sitting(events: list[LearningEvent]) -> set[int]:
    """The activities used since the last break of SITTING_GAP or more."""
    return {event.shown_id for event in events[_this_sitting(events):]}


@dataclass
class Offer:
    package: LearningPackage
    reason: str
    later: bool = False              # only if the parent picks it (SES-10)


@dataclass
class Plan:
    """Where a child is and what could come next, before the limits of one sitting."""
    skills: dict[str, evidence.Skill]
    offers: list[Offer]              # in the order of section 8
    gaps: dict[str, str]             # skill -> what is missing, for the parent
    sitting: set[int]
    shown: dict[str, LearningShown]  # by package code
    released: set[str]               # skills with released content
    in_sitting: Counter              # package types used in this sitting


def facts(events: list[LearningEvent], sent: dict[str, LearningPackage]) -> list[evidence.Fact]:
    out = []
    for e in events:
        p = sent[e.package_code]
        out.append(evidence.Fact(
            type=e.type, at=aware(e.at), skill=p.skill, kind=p.type, role=p.role,
            covers=frozenset(p.content.get("covers", ())), correct=e.correct, assisted=e.assisted,
            valid=p.revoked_reason != "content_error"))
    return out


def plan(db: Session, child: LearningChild) -> Plan:
    events = _events(db, child.id)
    shown = {row.package_code: row for row in db.query(LearningShown).filter(LearningShown.child_id == child.id)}
    sent = {p.code: p for p in db.query(LearningPackage).filter(LearningPackage.code.in_(shown))}
    released = sorted(db.query(LearningPackage).filter(LearningPackage.status == "released").order_by(
        LearningPackage.family, LearningPackage.code), key=lambda p: packages.skill_order(p.skill))
    skills = evidence.replay(facts(events, sent), {p.skill for p in released if p.skill not in SKILL_NAMES})
    current = sitting(events)
    ended = {e.shown_id for e in events if e.type in (*OUTCOMES, "finish")}
    seen_families = {row.family for row in shown.values() if row.family}
    watched = {e.shown_id for e in events[:_this_sitting(events)] if e.type == "finish"}  # watching a lesson again is free
    today = clock.today()
    result = Plan(skills=skills, offers=[], gaps={}, sitting=current, shown=shown,
                  released={p.skill for p in released},
                  in_sitting=Counter(sent[code].type for code, row in shown.items() if row.id in current - watched))

    def offer(package: LearningPackage, reason: str, later: bool = False) -> None:
        if all(o.package.skill != package.skill for o in result.offers):  # one step at a time per skill
            result.offers.append(Offer(package, reason, later))

    def unseen(skill: str, role: str) -> list[LearningPackage]:
        return [p for p in released if p.skill == skill and p.role == role and p.family not in seen_families]

    def left(skill: str, role: str | None) -> list[LearningPackage]:
        mine = [p for p in released if p.skill == skill]
        if role is None:
            return [p for p in mine if p.type == "LESSON" and p.theme in (child.theme, "neutral")]
        return unseen(skill, role) + [p for p in mine if p.role == role and p.code in shown and shown[p.code].id not in ended]

    waits = courses.closed(courses.places(db), result.released, skills, left)
    names = [s for s in sorted(result.released, key=packages.skill_order) if evidence.is_open(s, skills) and s not in waits]

    def offer_check(skill: str, role: str, reason: str) -> None:
        choices = unseen(skill, role)
        if role == "ACQUIRE":
            missing = skills[skill].missing_parts
            choices.sort(key=lambda p: not missing & set(p.content.get("covers", ())))  # EV-9; stable
            served = sum(1 for code, row in shown.items() if sent[code].skill == skill
                         and sent[code].role == "ACQUIRE" and learning_day(row.shown_at) == today)
            if served >= MAX_ACQUIRE_PER_DAY:
                return
        if choices:
            offer(choices[0], reason)

    def offer_learning(skill: str, reason: str, later: bool = False) -> None:
        if skills[skill].taught:
            return offer_check(skill, "ACQUIRE", reason)
        lessons = {p.theme: p for p in released if p.skill == skill and p.type == "LESSON"}
        lesson = lessons.get(child.theme) or lessons.get("neutral")
        if lesson:
            offer(lesson, reason, later)

    # What is already open comes back first: a question until it is answered or skipped, and a lesson
    # left half way in this sitting, even if the child has since chosen other pictures.
    for package in released:
        row = shown.get(package.code)
        if row is None or row.id in ended or package.skill not in names:
            continue
        state = skills[package.skill]
        allowed = {"TRANSFER": state.independent_at, "DELAYED": state.applied_at}.get(package.role, True)
        if allowed and (package.type == "CHECK" or row.id in current):
            offer(package, "Not finished yet")

    for skill in names:
        if skills[skill].independent_at is not None and not skills[skill].taught:
            offer_learning(skill, "The lesson was corrected")
    for skill in names:
        if skills[skill].needs_practice:
            offer_check(skill, "ACQUIRE", "Needs practice")
    for skill in names:
        due = skills[skill].delayed_due_at
        if due is not None and clock.now() >= due:
            offer_check(skill, "DELAYED", "Time to see if it is remembered")
    for skill in names:
        if skills[skill].independent_at is not None and skills[skill].applied_at is None:
            offer_check(skill, "TRANSFER", "Ready to use it in a new way")
    for skill in names:
        if skills[skill].shown and skills[skill].independent_at is None:
            offer_learning(skill, "In progress")
    # Lessons can come faster than their questions. Without this a child would be asked weeks after watching.
    unfinished = sum(skills[s].taught and skills[s].independent_at is None and (
        bool(left(s, "ACQUIRE")) or _more_are_coming(db, s, seen_families)) for s in names)
    for skill in names:
        if not skills[skill].shown:
            offer_learning(skill, "New", later=unfinished >= MAX_IN_PROGRESS)

    for skill in names:
        gap = _gap(skills[skill], left(skill, None), unseen)
        if gap:
            result.gaps[skill] = gap
    return result


def _more_are_coming(db: Session, skill: str, seen_families: set[str]) -> bool:
    """SES-10: a child has used up the questions, but new ones wait for the parent, are being made, or will be made by
    themselves (MAKE-9). A set that failed or that the parent removed does not count: it could be long, or never."""
    rows = packages.of_skill(db, skill)
    if not any(p.type == "LESSON" and p.status == "released" for p in rows):
        return False  # a lesson that was stopped: its questions can neither be approved nor made
    if packages.can_wait_for_parent(db, [p for p in rows if p.role == "ACQUIRE" and p.family not in seen_families]):
        return True
    last = db.query(LearningLesson).filter(LearningLesson.skill == skill).order_by(LearningLesson.id.desc()).first()
    if last is None or last.draft is None:
        return False
    if last.status in ("queued", "working"):
        return clock.now() - aware(last.updated_at) <= courses.STALE
    studio = db.get(LearningStudio, 1)
    return (skill[0] == "S" and studio is not None and studio.on and last.status == "ready" and last.step != "Removed"
            and last.version < courses.MAX_VERSIONS - courses.KEPT_FOR_CHANGES)


def _gap(state: evidence.Skill, lessons: list[LearningPackage], unseen) -> str | None:
    """Section 8: what the child's next step needs and does not have."""
    if state.retained_at is not None and not state.needs_practice:
        return None
    if state.independent_at is None and not state.taught:
        return None if lessons else "Needs a lesson"
    if state.independent_at is None or state.needs_practice:
        role = "ACQUIRE"
    else:
        role = "TRANSFER" if state.applied_at is None else "DELAYED"
    choices = unseen(state.skill, role)
    if not choices:
        return f"Needs new questions ({ROLE_NAMES[role]})"
    if role == "ACQUIRE" and state.independent_at is None:
        missing = state.missing_parts - {part for p in choices for part in p.content.get("covers", ())}
        if missing:
            return f"Needs new questions about: {', '.join(sorted(missing))}"
    return None


def next_activity(db: Session, child: LearningChild, *, ignore_sitting: bool = False) -> LearningPackage | None:
    """The first offer that fits this sitting, or the parent's pick if that is one of them."""
    current = plan(db, child)
    fitting = [o for o in current.offers if ignore_sitting or _fits(current, o.package)]
    picked = [o for o in fitting if o.package.code == child.next_code]
    return next((o.package for o in picked or fitting if picked or not o.later), None)


def finished_lessons(db: Session, child: LearningChild) -> list[LearningPackage]:
    """SES-11: lessons the child has finished and may watch again, the newest first."""
    return db.query(LearningPackage).join(LearningShown, LearningShown.package_code == LearningPackage.code).join(
        LearningEvent, LearningEvent.shown_id == LearningShown.id).filter(
        LearningShown.child_id == child.id, LearningPackage.type == "LESSON", LearningPackage.status == "released",
        LearningEvent.type == "finish").order_by(LearningShown.id.desc()).all()


def _fits(current: Plan, package: LearningPackage) -> bool:
    row = current.shown.get(package.code)
    limit = MAX_LESSONS if package.type == "LESSON" else MAX_CHECKS
    return (row is not None and row.id in current.sitting) or current.in_sitting[package.type] < limit


def pick_next(db: Session, child_id: int, code: str) -> None:
    """The parent moves one of the current offers to the front, until it is opened."""
    child = get_child(db, child_id, lock=True)
    if code not in {o.package.code for o in plan(db, child).offers}:
        raise LookupError("activity is not offered")
    child.next_code = code
    db.commit()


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
    ended = any(e.shown_id == row.id and e.type == "finish" for e in events)
    if row.id not in sitting(events) and (package.type != "LESSON" or ended):  # a lesson may stay on screen for long
        raise LookupError("activity is not open")  # looking again later goes through open()
    content = package.content
    if package.type == "LESSON":
        return {"code": code, "type": "LESSON", "name": child_name_of(package),
                "scenes": [{k: s[k] for k in ("text", "media")} for s in content["scenes"]]}
    mine = {e.type: e for e in events if e.shown_id == row.id}
    by_id = {o["option_id"]: o for o in content["options"]}
    page = {"code": code, "type": "CHECK", "name": child_name_of(package), "prompt": content["prompt"],
            "media": content["media"],
            "options": [{k: by_id[i][k] for k in ("text", "media")} for i in row.option_order]}
    outcome = mine.get("answer") or mine.get("skip")
    if "hint" in mine:
        page |= {"hint": content["hint"], "hint_media": content.get("hint_media", [])}
    if outcome:
        page |= {"outcome": outcome.type, "correct": outcome.correct, "explanation": content["explanation"],
                 "explanation_media": content.get("explanation_media", []),
                 "answer": by_id[content["correct_option_id"]]["text"]}
    return page


def media(db: Session, child: LearningChild, sha256: str) -> bytes:
    """Only media of a released activity this child has been sent, and of its hint and explanation only when due (SES-6)."""
    for package, row in db.query(LearningPackage, LearningShown).join(
            LearningShown, LearningShown.package_code == LearningPackage.code).filter(
            LearningShown.child_id == child.id, LearningPackage.status == "released").order_by(LearningShown.id.desc()):
        if sha256 not in {item["sha256"] for item in packages.media_items(package.content)}:
            continue
        mine = _mine(db, row).keys()
        if sha256 in {item["sha256"] for item in packages.media_items(
                package.content, hint="hint" in mine, explanation=bool(mine & set(OUTCOMES)))}:
            return packages.servable_media(db, package.code, sha256)
    raise LookupError("media not found")


def themes(db: Session) -> list[str]:
    rows = db.query(LearningPackage.theme).filter(
        LearningPackage.type == "LESSON", LearningPackage.status == "released").distinct()
    return sorted({"neutral"} | {theme for (theme,) in rows})


def journal(db: Session, child: LearningChild) -> list[tuple[date, list[str]]]:
    """DASH-D: what was practised on which day. Never how it went."""
    called = {p.code: child_name_of(p) for p in db.query(LearningPackage).join(
        LearningShown, LearningShown.package_code == LearningPackage.code).filter(LearningShown.child_id == child.id)}
    days: dict[date, list[str]] = {}
    for event in reversed(_events(db, child.id)):
        names = days.setdefault(learning_day(event.at), [])
        name = called[event.package_code]
        if name not in names:
            names.append(name)
    return list(days.items())


def practised_today(db: Session, child: LearningChild) -> bool:
    """Whether this child has already done something today, so "nothing to offer" can say which it is:
    finished for today, or nothing released yet. Reads the same events the journal does."""
    return any(day == clock.today() for day, _ in journal(db, child))


def answers(db: Session, child: LearningChild) -> dict[str, list[dict]]:
    """DASH-C: every answer and skip behind the stages, newest first, for the parent only."""
    out: dict[str, list[dict]] = {}
    rows = db.query(LearningEvent, LearningPackage).join(
        LearningPackage, LearningPackage.code == LearningEvent.package_code).filter(
        LearningEvent.child_id == child.id, LearningEvent.type.in_(OUTCOMES)).order_by(LearningEvent.seq.desc())
    for event, package in rows:
        text = {o["option_id"]: o["text"] for o in package.content["options"]}
        out.setdefault(package.skill, []).append({
            "day": learning_day(event.at), "role": ROLE_NAMES[package.role], "prompt": package.content["prompt"],
            "chose": text.get(event.option_id), "correct": event.correct, "assisted": event.assisted,
            "skipped": event.type == "skip", "valid": package.revoked_reason != "content_error"})
    return out


def counts(rows: list[dict]) -> dict[str, tuple[int, int]]:
    """EV-7: correct and total first tries without a hint, by role. No percentages and no total score."""
    out: dict[str, tuple[int, int]] = {}
    for row in rows:
        if row["valid"] and not row["skipped"] and not row["assisted"]:
            right, total = out.get(row["role"], (0, 0))
            out[row["role"]] = (right + bool(row["correct"]), total + 1)
    return {role: out[role] for role in ROLE_NAMES.values() if role in out}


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
    if (offered is None or offered.code != code) and all(p.code != code for p in finished_lessons(db, child)):
        raise LookupError("activity is not offered")
    if row is None:
        order = None
        if offered.type == "CHECK":
            order = [o["option_id"] for o in offered.content["options"]]
            if not any(m["kind"] == "audio" for m in offered.content["media"]):  # else the voice reads them in this order (PKG-7)
                secrets.SystemRandom().shuffle(order)
        row = LearningShown(child_id=child.id, package_code=code, family=offered.family,
                            option_order=order, shown_at=clock.now())
        db.add(row)
        db.flush()
    _record(db, row, "open")
    if child.next_code == code:
        child.next_code = None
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
