"""Makes one lesson for the parent to approve (engine/learning/make_lesson.py). Its state is the kls_lesson row, not a Job:
a Job belongs to a reel. A message that is delivered twice does the work once, and a run that was cut off can be started
again by the parent after make_lesson.STALE."""
from api.db import SessionLocal
from engine.learning import make_lesson as lessons
from engine.learning import studio
from worker.celery_app import celery_app


@celery_app.task(soft_time_limit=lessons.MAX_RUNTIME_S, time_limit=lessons.MAX_RUNTIME_S + 120)
def make_lesson(lesson_id: int):
    db = SessionLocal()
    try:
        lessons.run(db, lesson_id)
    finally:
        db.close()


@celery_app.task(soft_time_limit=lessons.MAX_RUNTIME_S, time_limit=lessons.MAX_RUNTIME_S + 120)
def keep_lessons_coming():
    """Beat task: the next step of the courses, if the parent switched them on (COURSE-2)."""
    db = SessionLocal()
    try:
        return studio.work(db)
    finally:
        db.close()
