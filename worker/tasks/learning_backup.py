"""Celery beat task: the daily backup of the learning module (BAK-1)."""
from api.db import SessionLocal
from engine.learning import backup
from worker.celery_app import celery_app


@celery_app.task
def back_up_learning():
    """Runs every hour and does nothing once the household's day has its backup. A failure is in the
    worker's log and is tried again an hour later; the parent's screen shows the last good backup."""
    db = SessionLocal()
    try:
        made = backup.back_up_if_due(db)
        return made and made.name
    finally:
        db.close()
