"""What "a reel's quality score" and "a reel's views" mean, in one place.

The reel list and the insights analysis use both figures, the reel detail page uses the
quality score; each definition lives here and nowhere else.
"""
from dataclasses import dataclass

from api import models


@dataclass(frozen=True)
class ReelPerformance:
    quality_score: int | None  # None when no job recorded a score
    views: int | None          # max across the reel's cuts; None when no cut has a figure


def quality_from(jobs: list) -> int | None:
    """One reel's quality score: the last non-null `meta["quality_score"]` among its jobs.

    The caller passes that reel's jobs in ascending created_at order. Only `generate` jobs
    ever record a score, so passing every job type is harmless.
    """
    score = None
    for job in jobs:
        if job.meta and job.meta.get("quality_score") is not None:
            score = job.meta["quality_score"]
    return score


def _views(reel: models.Reel) -> int | None:
    return max((c.views for c in reel.cuts if c.views is not None), default=None)


def performance_for(db, reels: list[models.Reel]) -> dict[int, ReelPerformance]:
    """Performance of each reel, keyed by reel id. Reads all their jobs in one query (none for
    an empty list); reads `reel.cuts`, so a caller with many reels should load those eagerly."""
    if not reels:
        return {}
    jobs_by_reel: dict[int, list] = {r.id: [] for r in reels}
    for job in (
        db.query(models.Job)
        .filter(models.Job.reel_id.in_(list(jobs_by_reel)))
        .order_by(models.Job.created_at)
        .all()
    ):
        jobs_by_reel[job.reel_id].append(job)
    return {
        r.id: ReelPerformance(quality_score=quality_from(jobs_by_reel[r.id]), views=_views(r))
        for r in reels
    }
