"""Courses: chapters in order, at three levels (COURSE-1 to COURSE-4). A chapter is one lesson with a number of its own.

Only the database, no AI model: the child's app loads this through play.py. Planning and making are in studio.py.
"""
from datetime import timedelta

from sqlalchemy.orm import Session

from api.models import LearningChapter, LearningCourse, LearningPackage
from engine.learning import evidence

# Of make_lesson.py, which the child's app must not load. Needed by play.py to know whether more questions will come.
MAX_RUNTIME_S = 60 * 60          # three attempts of three calls of up to six minutes, and the video
STALE = timedelta(seconds=MAX_RUNTIME_S + 300)
MAX_VERSIONS = 40
KEPT_FOR_CHANGES = 10            # of these: sets of new questions must not use up the versions that a correction needs
LEVELS = {1: "7 to 9", 2: "9 to 11", 3: "11 to 13"}  # the ages a level is written for, never the child's own age


def chapters(db: Session, course_id: int | None = None) -> list[LearningChapter]:
    query = db.query(LearningChapter)
    if course_id is not None:
        query = query.filter(LearningChapter.course_id == course_id)
    return query.order_by(LearningChapter.course_id, LearningChapter.level, LearningChapter.position).all()


def places(db: Session) -> dict[str, tuple[int, int, int]]:
    """Of each chapter that has a lesson: its course, level and position."""
    return {c.skill: (c.course_id, c.level, c.position) for c in chapters(db) if c.skill}


def of_skill(db: Session, skill: str) -> tuple[LearningCourse, LearningChapter] | None:
    return db.query(LearningCourse, LearningChapter).join(LearningChapter, LearningChapter.course_id == LearningCourse.id).filter(
        LearningChapter.skill == skill).one_or_none()


def is_behind(state: evidence.Skill, goal: str, questions_left) -> bool:
    """The child still has to reach `goal`, and there is something left to reach it with. Without the second part, a chapter
    whose questions are used up, or whose lesson the parent stopped, would close the rest of the course for good.
    `questions_left` gives what is left of a skill for a role, and its lessons for None."""
    if getattr(state, goal) is not None:
        return False
    if not state.taught and state.independent_at is None:  # a corrected lesson does not take back what the child can do
        return bool(questions_left(state.skill, None))  # is there a lesson for this child at all?
    role = "ACQUIRE" if state.independent_at is None else "TRANSFER" if state.applied_at is None else "DELAYED"
    return bool(questions_left(state.skill, role))


def closed(where: dict[str, tuple[int, int, int]], released: set[str], skills: dict[str, evidence.Skill], questions_left) -> set[str]:
    """COURSE-3: chapters that wait for one before them. Within a level the earlier ones have to be understood, and the
    level before has to be remembered later. What the child has started stays open."""
    in_use = [(skill, where[skill]) for skill in released if skill in where]
    out = set()
    for skill, (course, level, position) in in_use:
        if skills[skill].shown:
            continue
        for other, (its_course, its_level, its_position) in in_use:
            if its_course == course and (its_level, its_position) < (level, position) and is_behind(
                    skills[other], "independent_at" if its_level == level else "retained_at", questions_left):
                out.add(skill)
                break
    return out


def forget_lost_lessons(db: Session, lessons: set[str]) -> None:
    """After a restore: a chapter whose lesson was still being made is made again, under a new number."""
    there = {skill for (skill,) in db.query(LearningPackage.skill).distinct()} | lessons
    for chapter in chapters(db):
        if chapter.skill and chapter.skill not in there:
            chapter.skill = None
