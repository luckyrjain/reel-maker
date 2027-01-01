"""A reel's quality score and views figure: the list page, the detail page and the insights
analysis must agree on the score, the list page and the insights analysis also on the views."""
import re
from datetime import datetime, timedelta, timezone

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import create_engine, event
from sqlalchemy.orm import sessionmaker
from sqlalchemy.pool import StaticPool

from api import models
from api.db import get_db
from api.main import app
from engine.analytics.correlation import load_reel_stats
from engine.analytics.reel_performance import ReelPerformance, performance_for, quality_from

T0 = datetime(2026, 1, 1, tzinfo=timezone.utc)
PLATFORMS = list(models.CutPlatform)


@pytest.fixture()
def client():
    engine = create_engine(
        "sqlite:///:memory:", connect_args={"check_same_thread": False}, poolclass=StaticPool,
    )
    models.Base.metadata.create_all(engine)
    factory = sessionmaker(autocommit=False, autoflush=False, bind=engine)

    def override():
        db = factory()
        try:
            yield db
        finally:
            db.close()

    app.dependency_overrides[get_db] = override
    with TestClient(app) as c:
        c._session_factory = factory
        c._engine = engine
        yield c
    app.dependency_overrides.clear()


def _add_reel(factory, *, jobs, views):
    """`jobs`: (type, minutes after T0, meta) in INSERTION order. `views`: one per cut."""
    db = factory()
    try:
        reel = models.Reel(context="A reel", niche="football", status=models.ReelStatus.guide_ready)
        db.add(reel)
        db.flush()
        for platform, v in zip(PLATFORMS, views):
            db.add(models.Cut(
                reel_id=reel.id, platform=platform, status=models.CutStatus.published, views=v,
            ))
        for job_type, minutes, meta in jobs:
            db.add(models.Job(
                type=job_type, reel_id=reel.id, status=models.JobStatus.done, meta=meta,
                created_at=T0 + timedelta(minutes=minutes),
            ))
        db.add(models.StageEvent(reel_id=reel.id, stage="generate"))  # the detail panel needs one
        db.commit()
        return reel.id
    finally:
        db.close()


G, E, R = models.JobType.generate, models.JobType.enrich, models.JobType.render

# name -> (jobs, cut views, expected quality, expected views)
SCENARIOS = {
    # the latest score wins by created_at, not by insertion order; a later job without a score
    # does not erase it; views is the max over the cuts, ignoring a cut with none
    "latest_wins": ([(G, 20, {"quality_score": 70}), (G, 10, {"quality_score": 40}), (R, 30, {})],
                    [5, 1900, None], 70, 1900),
    # zero is a value, not "missing"
    "zeros": ([(G, 1, {"quality_score": 0})], [0, 0], 0, 0),
    "nothing": ([(E, 1, None)], [None], None, None),
    "quality_only": ([(G, 1, {"quality_score": 81})], [None, None], 81, None),
    "views_only": ([(G, 1, {"other": 1})], [12], None, 12),
    "null_score_later": ([(G, 1, {"quality_score": 55}), (G, 2, {"quality_score": None})],
                         [7, 3], 55, 7),
    "no_cuts_no_jobs": ([], [], None, None),
}


def _seed(factory):
    return {
        name: _add_reel(factory, jobs=jobs, views=views)
        for name, (jobs, views, _q, _v) in SCENARIOS.items()
    }


def _cell(value, *, thousands=False):
    if value is None:
        return "—"
    return f"{value:,}" if thousands else str(value)


def _list_cells(html, reel_id):
    # The row's first cell is a real link now (it used to be a clickable <tr>, unreachable by
    # keyboard), so find the row by the link it contains.
    row = re.search(rf'<tr class="reel-row">(?:(?!</tr>).)*?href="/api/reels/{reel_id}".*?</tr>', html, re.S)
    assert row, f"no list row for reel {reel_id}"
    quality, views = re.findall(r'<td class="mono">(.*?)</td>', row.group(0), re.S)
    return quality.strip(), views.strip()


def _detail_quality(html):
    found = re.search(
        r'<span class="stat-value">([^<]*)</span>\s*<span class="stat-label">quality score</span>', html,
    )
    assert found, "no quality stat on the detail page"
    # The page shows the scale now ("66/100"); these tests are about the figures agreeing.
    return found.group(1).strip().removesuffix("/100")


@pytest.mark.parametrize("name", SCENARIOS)
def test_list_page_figures_and_detail_page_quality_agree(client, name):
    ids = _seed(client._session_factory)
    _jobs, _views, quality, views = SCENARIOS[name]

    listed = _list_cells(client.get("/api/reels").text, ids[name])
    assert listed == (_cell(quality), _cell(views, thousands=True))
    assert _detail_quality(client.get(f"/api/reels/{ids[name]}").text) == _cell(quality)


def test_insights_analysis_uses_the_same_figures(client):
    ids = _seed(client._session_factory)
    db = client._session_factory()
    try:
        got = {s.reel.id: (s.quality, s.views) for s in load_reel_stats(db)}
    finally:
        db.close()
    assert got == {
        ids[name]: (quality, views)
        for name, (_jobs, _views, quality, views) in SCENARIOS.items()
        if quality is not None and views is not None
    }


def _selects(client, path, pattern):
    """Number of SELECT statements matching `pattern` that a GET of `path` issues."""
    seen: list[str] = []

    def record(conn, cursor, statement, params, context, executemany):
        seen.append(statement)

    event.listen(client._engine, "before_cursor_execute", record)
    try:
        assert client.get(path).status_code == 200
    finally:
        event.remove(client._engine, "before_cursor_execute", record)
    return sum(
        1 for q in seen
        if q.lstrip().upper().startswith("SELECT") and re.search(pattern, q, re.I)
    )


def _job_selects(client, path):
    return _selects(client, path, r"\b(FROM|JOIN) jobs\b")


def test_list_page_reads_jobs_once_for_all_reels(client):
    _seed(client._session_factory)
    assert _job_selects(client, "/api/reels") == 1
    # the total count and the page itself, with the cuts joined in: no per-reel or second load
    assert _selects(client, "/api/reels", r"\bFROM reels\b") == 2
    assert _selects(client, "/api/reels", r"\bFROM cuts\b") == 0


def test_detail_page_reads_jobs_once(client):
    ids = _seed(client._session_factory)
    assert _job_selects(client, f"/api/reels/{ids['latest_wins']}") == 1


def test_empty_list_page_does_not_read_jobs(client):
    assert _job_selects(client, "/api/reels") == 0


# ── the module itself ────────────────────────────────────────────────────────

def _job(meta):
    return models.Job(type=G, meta=meta)


def test_quality_from_takes_the_last_scored_job_in_the_order_given():
    assert quality_from([_job({"quality_score": 40}), _job({"quality_score": 70})]) == 70
    assert quality_from([_job({"quality_score": 70}), _job({"quality_score": 40})]) == 40
    assert quality_from([_job({"quality_score": 55}), _job(None), _job({}),
                         _job({"quality_score": None})]) == 55
    assert quality_from([]) is None


def test_performance_for_no_reels_does_not_touch_the_database():
    assert performance_for(None, []) == {}


def test_performance_for_covers_only_the_reels_asked_for(client):
    ids = _seed(client._session_factory)
    db = client._session_factory()
    loaded: list[int] = []

    def on_load(job, context):
        loaded.append(job.reel_id)

    event.listen(models.Job, "load", on_load)
    try:
        asked = [db.get(models.Reel, ids[n]) for n in ("quality_only", "latest_wins")]
        assert performance_for(db, asked) == {
            ids["quality_only"]: ReelPerformance(quality_score=81, views=None),
            ids["latest_wins"]: ReelPerformance(quality_score=70, views=1900),
        }
    finally:
        event.remove(models.Job, "load", on_load)
        db.close()
    assert set(loaded) == {ids["quality_only"], ids["latest_wins"]}  # no other reel's jobs read


def test_a_recorded_score_counts_whatever_the_jobs_status(client):
    reel_id = _add_reel(client._session_factory, jobs=[(G, 1, {"quality_score": 40})], views=[1])
    db = client._session_factory()
    try:
        db.add(models.Job(
            type=G, reel_id=reel_id, status=models.JobStatus.failed, meta={"quality_score": 66},
            created_at=T0 + timedelta(minutes=2),
        ))
        db.commit()
        assert performance_for(db, [db.get(models.Reel, reel_id)])[reel_id].quality_score == 66
    finally:
        db.close()
    assert _detail_quality(client.get(f"/api/reels/{reel_id}").text) == "66"


def test_empty_insights_page_does_not_read_jobs(client):
    assert _job_selects(client, "/api/insights") == 0
