"""Keeps lessons coming by itself (COURSE-1 to COURSE-7): plans the chapters of a course, makes them one after the other
until enough wait for the parent, and goes on to the next level when a child has understood one.

One step at a time, from a beat task (worker/tasks/learning_lesson.py). It never approves or releases anything. Like
make_lesson.py it sends nothing about a child, and the child's app must never load it.
"""
import logging
from dataclasses import dataclass
from datetime import timedelta

import httpx
from sqlalchemy import func, or_
from sqlalchemy.exc import InterfaceError, OperationalError
from sqlalchemy.orm import Session

from api.models import LearningChapter, LearningChild, LearningCourse, LearningLesson, LearningPackage, LearningStudio
from engine.generation.llm import get_enrichment_provider
from engine.learning import clock, courses, make_lesson, packages, play, suggestions
from engine.learning.packages import PackageError

log = logging.getLogger(__name__)

STOCKS = (5, 10, 20, 50)
MAX_CHAPTERS = 6                      # of one course at one level
MAX_TRIES = 3                         # of one chapter, a day apart. Only drafts that cannot be used count, never an outage
RETRY_AFTER = timedelta(hours=24)
FAILURES = 3                          # in a row: then the trouble is not in one lesson
PAUSE = timedelta(hours=6)
BUSY = make_lesson.STALE + timedelta(minutes=5)  # longer than one step can take

_PLANNER = """You plan a short course for one child aged {ages} in India who learns English at school. Each chapter becomes one video of
about a minute and 8 questions, and its slides can show only words, single emoji, short lists and counted things.
Rules:
- 1 to 6 chapters. Use only as many as the subject really needs: some need one.
- Each chapter teaches one idea. Start with what the later ones need. No chapter that only repeats or only introduces.
- Stay with the subject. Do not take over what belongs to the other courses that are named.
- Only facts that any schoolbook would agree with. Nothing frightening, violent or commercial. No real living people.
- A title says what the chapter is about when it is read alone, in up to 50 characters, without a number.
  English letters only, and no hyphen next to a number.
- "teaches" is for the writer of the lesson: the facts, words and one example to use, and what to leave out, in 1 to 4 sentences.
Answer with one JSON object: {{"chapters": [{{"title": "...", "teaches": "..."}}, ...]}}"""

_DEEPER = """
The earlier chapters that are named come before these. This level goes deeper into the same subject: reasons, how things
work, links with other things, and the proper words for them. Do not teach the earlier chapters again."""


# --- the parent's switch -------------------------------------------------------------------------

def settings_row(db: Session) -> LearningStudio | None:
    return db.get(LearningStudio, 1)


def start(db: Session, stock: int) -> None:
    if stock not in STOCKS:
        raise PackageError("choose how many lessons should wait for you")
    # Locked and read again: a worker may be writing down a failure at this moment.
    row = db.get(LearningStudio, 1, with_for_update=True, populate_existing=True)
    if row is None:
        row = LearningStudio(id=1, stock=stock)
        db.add(row)
    row.on, row.stock, row.failures, row.wait_until, row.error = True, stock, 0, None, None
    db.query(LearningCourse).update({"next_try": None})  # pressing the button means: try now
    db.query(LearningChapter).filter(LearningChapter.tries < MAX_TRIES).update({"next_try": None})
    add_suggestions(db)
    db.commit()


def stop(db: Session) -> None:
    """What is being made right now is still finished."""
    if row := settings_row(db):
        row.on = False
        db.commit()


def add_suggestions(db: Session) -> None:
    """COURSE-1. Every suggested topic is a course. One that already has a lesson starts with it."""
    there = {c.name.casefold() for c in db.query(LearningCourse)}
    lessons = {name.casefold(): skill for skill, name in _names(db).items() if skill.startswith("S")}
    taken = set(courses.places(db))
    for area in suggestions.AREAS:
        for topic, brief in area.topics:
            if topic.casefold() not in there:
                _add_course(db, topic, brief, area.name, lessons.get(topic.casefold()), taken)


def add_course(db: Session, name: str, brief: str) -> LearningCourse:
    """A course of the parent's own. It comes before the suggested ones."""
    name = " ".join(make_lesson._line(name, "The subject", 60).split())
    if not make_lesson._READABLE.fullmatch(name):
        raise PackageError("write the subject in English letters, so that the voice can read it")
    brief = make_lesson._line(brief, "What it should teach", 2000, required=False)
    if name.casefold() in {c.name.casefold() for c in db.query(LearningCourse)}:
        raise PackageError(f"there is already a course called \"{name}\"")
    lesson = next((s for s, n in _names(db).items() if s.startswith("S") and n.casefold() == name.casefold()), None)
    course = _add_course(db, name, brief, None, lesson, set(courses.places(db)))
    db.commit()
    return course


def _add_course(db: Session, name: str, brief: str, area: str | None, lesson: str | None, taken: set[str]) -> LearningCourse:
    course = LearningCourse(name=name, brief=brief, area=area, planned_level=0)
    db.add(course)
    db.flush()
    if lesson and lesson not in taken:
        db.add(LearningChapter(course_id=course.id, level=1, position=1, title=name, brief=brief, skill=lesson))
        taken.add(lesson)
    return course


def skip(db: Session, skill: str) -> None:
    """COURSE-6. The parent does not want this lesson. It is not made again, and the course goes on without it."""
    chapter = db.query(LearningChapter).filter(LearningChapter.skill == skill).with_for_update().populate_existing().one_or_none()
    lesson = make_lesson._newest_locked(db, skill)
    rows = db.query(LearningPackage).filter(LearningPackage.skill == skill, LearningPackage.status != "revoked").order_by(
        LearningPackage.code).with_for_update().all()
    if in_use := any(p.status == "released" for p in rows):
        rows = [p for p in rows if p.status != "released"]  # only the new questions are not wanted
        if not rows:
            raise PackageError("this lesson is in use: stop using it first")
    if lesson and lesson.status in ("queued", "working") and not make_lesson.is_stuck(lesson):
        raise PackageError("this lesson is being made right now")
    for p in rows:
        packages.revoke(db, p.code, reason="other", commit=False)
    if lesson:  # a message that is still on its way finds nothing to do
        lesson.status, lesson.step, lesson.error, lesson.run = "ready", "Removed", None, lesson.run + 1
    if chapter and not in_use:
        chapter.skipped = True
    db.commit()


# --- where everything stands ------------------------------------------------------------------------

def _names(db: Session) -> dict[str, str]:
    """Subjects with content that is not revoked, or being made."""
    names = {r.skill: r.topic for r in db.query(LearningLesson) if r.status in ("queued", "working")}
    return names | packages.topic_names(db, live=True)


@dataclass
class State:
    """What has become of the chapters that have a lesson."""
    in_use: set[str]
    waiting: set[str]                   # made, and not approved yet
    lessons: dict[str, LearningLesson]  # the last attempt at each

    def of(self, chapter: LearningChapter) -> str:
        skill, lesson = chapter.skill, self.lessons.get(chapter.skill)
        if skill in self.in_use:
            return "in use"
        if chapter.skipped:
            return "skipped"
        if skill is None:
            return "planned" if chapter.tries < MAX_TRIES else "given up"
        if lesson is not None and lesson.status in ("queued", "working") and not make_lesson.is_stuck(lesson):
            return "being made"
        if skill in self.waiting:
            return "waiting"
        if lesson is not None and not lesson.more and (lesson.status == "failed" or make_lesson.is_stuck(lesson)):
            return "failed" if chapter.tries < MAX_TRIES else "given up"
        return "removed"  # the parent revoked it


def state(db: Session) -> State:
    rows = db.query(LearningPackage.skill, LearningPackage.status).filter(LearningPackage.status != "revoked").distinct().all()
    in_use = {skill for skill, status in rows if status == "released"}
    more = {skill for skill, status in rows if status != "released" and skill in in_use
            and packages.can_wait_for_parent(db, packages.of_skill(db, skill))}  # new questions for a lesson in use
    return State(in_use=in_use, waiting=({skill for skill, _ in rows} - in_use) | more,
                 lessons={r.skill: r for r in db.query(LearningLesson).order_by(LearningLesson.id)})


def waiting(db: Session) -> list[str]:
    """What waits for the parent, in the order in which a child needs them."""
    now, where = state(db), courses.places(db)
    busy = {s for s, r in now.lessons.items() if r.status in ("queued", "working") and not make_lesson.is_stuck(r)}
    # Questions for a lesson in use come first: a child has none left, and may get no new lesson meanwhile (SES-10).
    return sorted(now.waiting - busy, key=lambda s: (s not in now.in_use, where.get(s, (0, 0, 0))[1:], packages.skill_order(s)))


def _understood(db: Session) -> list[set[str]]:
    """For each child the chapters that it can use alone. The next level is made then, so that it is there once they are
    remembered too. Used-up questions do not count, because new ones are made (MAKE-9), unless none will ever come."""
    out = []
    for child in db.query(LearningChild).filter(LearningChild.status == "active"):
        plan = play.plan(db, child)
        out.append({skill for skill, s in plan.skills.items() if s.independent_at is not None} | {
            skill for skill, gap in plan.gaps.items() if gap.startswith("Needs new questions") and not _more_will_come(db, skill)})
    return out


def _more_will_come(db: Session, skill: str) -> bool:
    last = make_lesson.latest(db, skill)
    if last is None or _refused(last) or not _lesson_in_use(db, skill):
        return False
    return (last.more and last.status != "ready") or make_lesson.can_have_more(db, skill) or packages.can_wait_for_parent(
        db, packages.of_skill(db, skill))


def _lesson_in_use(db: Session, skill: str) -> bool:
    """The parent can stop the lesson alone, and leave its questions in use."""
    return any(p.type == "LESSON" and p.status == "released" for p in packages.of_skill(db, skill))


def _refused(last: LearningLesson) -> bool:
    """The parent did not want the last new questions: more of them are only made when the parent asks."""
    return last.more and last.step == "Removed"


def _needs_questions(db: Session) -> str | None:
    """MAKE-9. A lesson made here for which a child has no question left for its next step. A set that failed is
    tried again after 1, 2, 4, 8 and then every 16 days: an outage must not end it, and a lesson that never works must not cost much."""
    gaps = set()
    for child in db.query(LearningChild).filter(LearningChild.status == "active"):
        plan = play.plan(db, child)
        gaps |= {skill for skill, gap in plan.gaps.items() if gap.startswith("Needs new questions")} - {o.package.skill for o in plan.offers}
    for skill in sorted(gaps, key=packages.skill_order):
        if skill[0] != "S":  # someone who knows a family topic has to see them: only when the parent asks
            continue
        if not _lesson_in_use(db, skill):
            continue  # only the questions are still in use: the parent has to decide about them
        last = make_lesson.latest(db, skill)
        if last is not None and last.more and (last.status == "failed" or make_lesson.is_stuck(last)):
            if clock.aware(last.updated_at) + RETRY_AFTER * 2 ** min(max(last.run, 1) - 1, 4) <= clock.now():
                return skill
        elif last is not None and not _refused(last) and make_lesson.can_have_more(db, skill):
            return skill
    return None


def next_step(db: Session) -> tuple[str, LearningCourse, LearningChapter | None] | None:
    """COURSE-2: ("make", course, chapter) or ("plan", course, None). The area with the fewest lessons comes first, and in an
    area the first course that is not finished. The parent's own courses come before all of them, and first of all what the
    parent asked for with "Make this next"."""
    now, by_course, understood = state(db), {}, None
    for chapter in courses.chapters(db):
        by_course.setdefault(chapter.course_id, []).append(chapter)
    rows = db.query(LearningCourse).filter(LearningCourse.active).order_by(LearningCourse.id).all()
    made = {}
    for course in rows:
        made[course.area] = made.get(course.area, 0) + sum(
            now.of(c) in ("in use", "waiting") for c in by_course.get(course.id, ()))
    now_at = clock.now()
    for course in sorted(rows, key=lambda c: (c.wanted_at is None, c.wanted_at and -clock.aware(c.wanted_at).timestamp(), c.area is not None, made[c.area], c.id)):
        mine = [(c, now.of(c)) for c in by_course.get(course.id, ())]
        todo = next(((c, s) for c, s in mine if s in ("planned", "failed", "being made")), None)
        if todo:
            chapter, status = todo
            if status != "being made" and _rested(chapter, now_at):
                return "make", course, chapter
            continue  # the chapters after it wait for it
        if not _rested(course, now_at):
            continue
        if course.planned_level == 0:
            return "plan", course, None
        if course.planned_level < max(courses.LEVELS):
            last = [c.skill for c, s in mine if c.level == course.planned_level and s == "in use"]
            if last and not any(s == "waiting" for _, s in mine):
                understood = _understood(db) if understood is None else understood
                if any(set(last) <= one for one in understood):
                    return "plan", course, None
    return None


def _rested(row: LearningChapter | LearningCourse, now) -> bool:
    return row.next_try is None or clock.aware(row.next_try) <= now


# --- one step ----------------------------------------------------------------------------------------------

def work(db: Session) -> str | None:
    """Does the next step, if there is one. Two workers never do one at the same time. Returns what was done."""
    now = clock.now()
    _notice_a_dead_worker(db, now)
    mine = db.query(LearningStudio).filter(
        LearningStudio.on, or_(LearningStudio.busy_until.is_(None), LearningStudio.busy_until < now),
        or_(LearningStudio.wait_until.is_(None), LearningStudio.wait_until <= now)).update(
        {"busy_until": (claim := now + BUSY)}, synchronize_session=False)
    db.commit()
    if not mine:
        return None
    done = error = None
    try:
        done, error = _step(db)
    except BaseException as e:
        db.rollback()
        done, error = "failed", make_lesson.explain(e)
        if not isinstance(e, Exception):
            raise
        log.exception("the lesson studio could not finish a step")
    finally:
        row = db.query(LearningStudio).with_for_update().populate_existing().one()
        if row.busy_until is None or clock.aware(row.busy_until) != claim:
            db.rollback()  # this computer slept so long that another worker took over: the row is its business now
        else:
            row.busy_until = None
            if error:
                _failed(row, error)
            elif done == "made":  # a plan alone does not show that the model can write lessons
                row.failures, row.error, row.wait_until = 0, None, None
            db.commit()
    return done


def _failed(row: LearningStudio, error: str) -> None:
    row.failures, row.error = row.failures + 1, packages.printable(error)
    row.wait_until = clock.now() + PAUSE if row.failures >= FAILURES else None


def _notice_a_dead_worker(db: Session, now) -> None:
    """A worker that was killed could not say so. Its claim has run out."""
    row = db.query(LearningStudio).filter(LearningStudio.busy_until < now).with_for_update().populate_existing().one_or_none()
    if row:
        row.busy_until = None
        _failed(row, "The last lesson was interrupted: the computer slept, was switched off or had no memory left, or the worker was stopped.")
    db.commit()


def _step(db: Session) -> tuple[str | None, str | None]:
    """What was done, and what went wrong with it."""
    if skill := _needs_questions(db):  # before anything new: a child cannot go on without them
        last = make_lesson.latest(db, skill)
        again = last.more and last.status != "ready"
        try:
            lesson = make_lesson.retry(db, skill) if again else make_lesson.request_more(db, skill)
            return ("made" if make_lesson.run(db, lesson.id) else "replaced"), None
        except Exception as e:
            log.exception("%s: new questions did not work", skill)
            db.rollback()
            return "failed", make_lesson.explain(e)
    ahead = set(courses.places(db)) & set(waiting(db))
    if len(ahead) >= settings_row(db).stock:
        return None, None
    step = next_step(db)
    if step is None:
        return None, None
    what, course, chapter = step
    row, name = (chapter, chapter.title) if chapter else (course, course.name)
    kind, row_id, done = type(row), row.id, "planned"
    # Written first: a worker that is killed (no memory left, power cut) writes nothing, and the next one would choose the same again.
    row.next_try = clock.now() + RETRY_AFTER
    if chapter and chapter.skill and (cut_off := make_lesson.latest(db, chapter.skill)) and make_lesson.is_stuck(cut_off):
        chapter.tries += 1  # nobody could count this one
        if chapter.tries >= MAX_TRIES:  # it was the last one
            db.commit()
            return "given up", None
    db.commit()
    try:
        if what == "plan":
            plan(db, get_enrichment_provider(), course)
        elif lesson := _lesson_for(db, course, chapter):
            if not make_lesson.run(db, lesson.id, usable=_can_be_approved):
                return "replaced", None  # the parent started it again meanwhile
            done = "made"
        db.query(kind).filter(kind.id == row_id).update({"next_try": None})
        db.commit()
        return done, None
    except Exception as e:
        log.exception("%s: %s did not work", name, what)
        db.rollback()
        row = db.get(kind, row_id, populate_existing=True)  # it rests, and everything else goes on
        row.next_try = clock.now() + RETRY_AFTER
        # A model that is too slow for this chapter only would otherwise hold up its course for good.
        if chapter and (not _is_outage(e) or (isinstance(e, httpx.ReadTimeout) and _others_were_made(db, row.skill))):
            row.tries += 1
        db.commit()
        return "failed", make_lesson.explain(e)


def _others_were_made(db: Session, skill: str) -> bool:
    """Whether another lesson was finished since this one was first asked for."""
    first = db.query(func.min(LearningLesson.created_at)).filter(LearningLesson.skill == skill).scalar()
    return db.query(LearningLesson.id).filter(LearningLesson.skill != skill, LearningLesson.status == "ready", LearningLesson.step != "Removed",
                                              LearningLesson.updated_at > first).first() is not None


def _is_outage(e: Exception) -> bool:
    """Trouble that says nothing about this chapter: a service, the database or something on this computer is missing."""
    if isinstance(e, httpx.HTTPStatusError) and e.response.status_code in (400, 413, 422):
        return False  # the service is there and refuses this text
    return (isinstance(e, OSError | OperationalError | InterfaceError | make_lesson.lesson_video.FontMissing)
            or type(e).__module__.partition(".")[0] in ("httpx", "aiohttp", "edge_tts"))


def _can_be_approved(db: Session, skill: str) -> None:
    """COURSE-5: the parent is not asked to read what could not be approved. Runs before the lesson is saved."""
    rows = [p for p in packages.of_skill(db, skill) if p.status == "draft"]
    passed = [p for p in rows if packages.may_be_released(skill, {*packages.approvals(db, p.code), "parent"})]
    if not any(p.type == "LESSON" for p in passed) or packages.missing_questions([p.role for p in passed]):
        notes = [a.reply for p in rows if (a := packages.approvals(db, p.code).get("ai_failed")) and a.reply]
        raise PackageError(f"The check found mistakes in every draft. The last ones: {' '.join(notes)[:300]}")


def _lesson_for(db: Session, course: LearningCourse, chapter: LearningChapter) -> LearningLesson | None:
    db.query(LearningChapter).filter(LearningChapter.id == chapter.id).with_for_update().populate_existing().one()
    if chapter.skipped:  # the parent was faster
        db.rollback()
        return None
    if chapter.skill is not None:
        return make_lesson.retry(db, chapter.skill)
    same = next((s for s, name in _names(db).items() if name.casefold() == chapter.title.casefold()), None)
    if same:  # the parent made a lesson with this name since the course was planned
        if same.startswith("S") and same not in courses.places(db):
            chapter.skill = same
        else:
            chapter.skipped = True
        db.commit()
        return None
    before = [c.title for c in courses.chapters(db, course.id)
              if (c.level, c.position) < (chapter.level, chapter.position) and not c.skipped]
    brief = chapter.brief[:1200] + f"\nThis is a chapter of the course \"{course.name}\"." + (
        f" These chapters come before it, so build on them and do not teach them again: {'; '.join(before)[-600:]}." if before else "") + (
        # Written by a person, and the planner may have left out a warning.
        f"\nThe whole course follows this text. Keep to every rule and warning in it that concerns this chapter: {course.brief}" if course.brief else "")
    return make_lesson.request(db, topic=chapter.title, kind="S", brief=brief, level=chapter.level, chapter=chapter)


def plan(db: Session, llm, course: LearningCourse) -> None:
    """COURSE-1. The chapters of the next level of a course, in order."""
    level, there = course.planned_level + 1, courses.chapters(db, course.id)
    mine = next((s for s, name in _names(db).items() if name.casefold() == course.name.casefold()), None)
    if not there and mine and mine.startswith("S") and mine not in courses.places(db):  # made since the course was added
        db.add(LearningChapter(course_id=course.id, level=1, position=1, title=course.name, brief=course.brief or "", skill=mine))
        db.flush()
        there = courses.chapters(db, course.id)
    others = [c.name for c in db.query(LearningCourse).filter(LearningCourse.id != course.id, LearningCourse.area == course.area)] if course.area else []
    task = "\n".join([f"The subject: {course.name}", f"What it should cover: {course.brief or 'nothing more'}"] + [
        f"Earlier chapters: {'; '.join(c.title for c in there)}"] * bool(there) + [f"Other courses: {'; '.join(others)}"] * bool(others))
    system, feedback = _PLANNER.format(ages=courses.LEVELS[level]) + (_DEEPER if level > 1 else ""), ""
    taken = {name.casefold() for name in packages.topic_names(db).values()} | {
        t.casefold() for (t,) in db.query(LearningChapter.title)} | {t.casefold() for (t,) in db.query(LearningLesson.topic)}
    db.commit()  # nothing stays open while the model thinks
    for attempt in range(make_lesson.ATTEMPTS):
        try:
            new = _read_plan(make_lesson._ask(llm, system, task, *([feedback] if feedback else [])), taken, level == 1 and bool(there))
            break
        except make_lesson.Rejected as e:
            feedback = f"Your last plan could not be used. {e} Make the whole plan again and avoid this."
    else:  # one bad plan must not hold up everything else: the subject itself is the chapter
        titles = ([course.name, f"All about {course.name}"] if level == 1 else []) + [f"More about {course.name}", f"Even more about {course.name}"]
        new = [] if level == 1 and there else [
            (t, course.brief or "") for t in (t[:60].rstrip() for t in titles) if t.casefold() not in taken][:1]
    position = max((c.position for c in there if c.level == level), default=0)
    for n, (title, brief) in enumerate(new, position + 1):
        db.add(LearningChapter(course_id=course.id, level=level, position=n, title=title, brief=brief))
    course.planned_level = level
    db.commit()


def _read_plan(data: dict, taken: set[str], may_be_empty: bool) -> list[tuple[str, str]]:
    raw = data.get("chapters")
    if not isinstance(raw, list) or not (0 if may_be_empty else 1) <= len(raw) <= MAX_CHAPTERS or not all(isinstance(c, dict) for c in raw):
        raise make_lesson.Rejected(f"Give 1 to {MAX_CHAPTERS} chapters.")
    out, seen = [], set(taken)
    for n, chapter in enumerate(raw, 1):
        title = make_lesson._string(chapter.get("title"), f"The title of chapter {n}", 60, True)
        teaches = chapter.get("teaches")
        if not isinstance(teaches, str) or not teaches.strip() or len(teaches) > 1000:
            raise make_lesson.Rejected(f"Chapter {n}: \"teaches\" needs 1 to 4 sentences.")
        if title.casefold() in seen:
            raise make_lesson.Rejected(f"There is already a lesson called \"{title}\": use another title, or leave the chapter out.")
        seen.add(title.casefold())
        out.append((title, " ".join(teaches.split())))
    return out

