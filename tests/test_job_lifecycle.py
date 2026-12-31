"""Tests for worker/tasks/common.py::job_task — the shared Job lifecycle.

Runs dummy tasks against an in-memory SQLite database (StaticPool, so every
session the decorator opens sees the same data). Domain behaviour lives in the
per-task suites; this file owns the claim / stamp / retry / failure / owner
rollback contract once, for every task.
"""
import logging
import threading
import time
import uuid
from datetime import datetime
from unittest.mock import MagicMock, patch

import httpx
import pytest
from celery import Celery
from celery.exceptions import Reject, Retry
from sqlalchemy import create_engine, event
from sqlalchemy import exc as sa_exc
from sqlalchemy.orm import sessionmaker
from sqlalchemy.pool import StaticPool

from api import models
from api.state import JOB_IN_FLIGHT
from worker.tasks.common import Claim, JobLost, _error_text, fail_unenqueued, heartbeat, job_task, lock_job, time_limits

app = Celery("lifecycle_tests", broker="memory://", backend="cache+memory://")
app.conf.update(task_always_eager=True, task_eager_propagates=True)


@pytest.fixture
def factory():
    engine = create_engine("sqlite://", connect_args={"check_same_thread": False}, poolclass=StaticPool)
    models.Base.metadata.create_all(engine)
    session_factory = sessionmaker(bind=engine, autoflush=False)
    with patch("worker.tasks.common.SessionLocal", session_factory):
        yield session_factory


def _make(factory, job_type=models.JobType.generate, *, reel_status=models.ReelStatus.generating,
          cut_status=models.CutStatus.rendering, status=models.JobStatus.pending):
    db = factory()
    reel = models.Reel(context="ctx", status=reel_status)
    db.add(reel)
    db.flush()
    cut = models.Cut(reel_id=reel.id, platform=models.CutPlatform.youtube_shorts, status=cut_status)
    db.add(cut)
    db.flush()
    job = models.Job(type=job_type, reel_id=reel.id, cut_id=cut.id, status=status)
    db.add(job)
    db.commit()
    ids = (job.id, reel.id, cut.id)
    db.close()
    return ids


def _read(factory, job_id, reel_id, cut_id):
    db = factory()
    out = (db.get(models.Job, job_id), db.get(models.Reel, reel_id), db.get(models.Cut, cut_id))
    return out


def _set_job(factory, job_id, **values):
    """Simulate another writer (the reaper, a sibling worker) changing the Job row."""
    db = factory()
    for key, value in values.items():
        setattr(db.get(models.Job, job_id), key, value)
    db.commit()
    db.close()


def _bump_claim_token(factory, job_id) -> int:
    """Simulate an external, fresher claim landing on the same row while a run is still alive —
    a reaper resume (running -> pending) immediately followed by a second worker's own claim
    (pending -> running), whose net observable effect on the row is exactly this: claim_token
    increments and status ends up back at 'running'. Returns the new token value."""
    db = factory()
    db.query(models.Job).filter(models.Job.id == job_id).update(
        {"claim_token": models.Job.claim_token + 1}, synchronize_session=False)
    db.commit()
    new_token = db.get(models.Job, job_id).claim_token
    db.close()
    return new_token


def _claim_for(factory, job_id) -> Claim:
    """The Claim a run holding this row would have: the real ``claim_token`` read from the row, and the
    owner pair of the Job's type from ``JOB_IN_FLIGHT``."""
    db = factory()
    job = db.get(models.Job, job_id)
    claim = Claim(job_id, job.claim_token, *JOB_IN_FLIGHT[job.type.value])
    db.close()
    return claim


def _task(name, body, job_type="generate", max_retries=2, **kwargs):
    # Celery builds a signature header from the function name, so lambdas must be renamed.
    body.__name__ = body.__qualname__ = name.replace(".", "_")
    # A unique name: Celery hands back the already-registered task for a repeated name, whose old
    # body and closures would be reused when this module runs twice in one process.
    kwargs.setdefault("max_runtime_s", 60)
    unique = f"{name}.{uuid.uuid4().hex[:8]}"
    return app.task(bind=True, max_retries=max_retries, name=unique)(job_task(job_type, **kwargs)(body))


def _raises(exc):
    def body(self, db, job, ctx):
        raise exc
    return body


# ── guard and atomic claim ────────────────────────────────────────────────────

def test_missing_job_is_a_no_op(factory):
    ran = []
    task = _task("t.missing", lambda self, db, job, ctx: ran.append(1))
    assert task(999) is None
    assert ran == []


@pytest.mark.parametrize("status", [models.JobStatus.done, models.JobStatus.running, models.JobStatus.failed])
def test_only_a_pending_job_runs(factory, status):
    """done/running are redelivery no-ops; failed is terminal — a late redelivery of a job
    the reaper already failed must not run (for publish that would post the video)."""
    job_id, *_ = _make(factory, status=status)
    ran = []
    task = _task(f"t.guard.{status.value}", lambda self, db, job, ctx: ran.append(1))
    task(job_id)
    assert ran == []


def test_losing_the_claim_race_does_not_run_the_body(factory):
    """Two deliveries both read `pending`; only the one whose UPDATE matches runs."""
    job_id, reel_id, cut_id = _make(factory)
    ran = []
    task = _task("t.race", lambda self, db, job, ctx: ran.append(1))
    with patch("worker.tasks.common._advance", return_value=False):
        task(job_id)
    assert ran == []
    job, *_ = _read(factory, job_id, reel_id, cut_id)
    assert job.status == models.JobStatus.pending, "the loser must not stamp the job"


def test_sessions_do_not_expire_on_commit(factory):
    """expire_on_commit=True would leave a transaction idle across every long external call."""
    job_id, *_ = _make(factory)
    task = _task("t.expire", lambda self, db, job, ctx: None)
    with patch("worker.tasks.common.SessionLocal", wraps=factory) as session_local:
        task(job_id)
    session_local.assert_any_call(expire_on_commit=False)


# ── success path ──────────────────────────────────────────────────────────────

def test_success_stamps_running_then_done_and_commits_body_mutations_atomically(factory):
    job_id, reel_id, cut_id = _make(factory)
    _set_job(factory, job_id, error="stale error from a retried attempt")
    seen = {}

    def body(self, db, job, ctx):
        seen["status"] = job.status
        seen["attempts"] = job.attempts
        seen["started_at"] = job.started_at
        # Left uncommitted on purpose: the done-stamp commit must carry it.
        db.get(models.Reel, reel_id).status = models.ReelStatus.guide_ready

    _task("t.success", body)(job_id)

    assert seen["status"] == models.JobStatus.running
    assert seen["attempts"] == 1
    assert seen["started_at"] is not None
    job, reel, _ = _read(factory, job_id, reel_id, cut_id)
    assert job.status == models.JobStatus.done
    assert job.progress == 100
    assert job.error is None, "a retried-then-successful job must not leave an error in the UI"
    assert job.heartbeat_at is not None
    assert reel.status == models.ReelStatus.guide_ready


def test_start_progress_is_configurable(factory):
    job_id, *_ = _make(factory)
    seen = {}
    _task("t.progress", lambda self, db, job, ctx: seen.update(p=job.progress), start_progress=10)(job_id)
    assert seen["p"] == 10


def test_prepare_result_reaches_the_body_as_ctx(factory):
    job_id, *_ = _make(factory)
    seen = {}
    _task("t.ctx", lambda self, db, job, ctx: seen.update(ctx=ctx),
          prepare=lambda db, job: {"loaded": job.reel_id})(job_id)
    assert seen["ctx"]["loaded"] is not None


def test_done_stamp_is_fenced_when_the_reaper_already_failed_the_job(factory):
    """A live worker the reaper gave up on must not commit its result or resurrect the job."""
    job_id, reel_id, cut_id = _make(factory)
    after = []

    def body(self, db, job, ctx):
        _set_job(factory, job_id, status=models.JobStatus.failed, error="reaped")   # the reaper
        db.get(models.Reel, reel_id).status = models.ReelStatus.guide_ready

    _task("t.fenced", body, after_commit=after.append)(job_id)

    job, reel, _ = _read(factory, job_id, reel_id, cut_id)
    assert job.status == models.JobStatus.failed
    assert job.error == "reaped"
    assert reel.status == models.ReelStatus.generating, "the body's mutations must be rolled back"
    assert after == []


def test_heartbeat_thread_keeps_heartbeat_fresh_during_a_long_body(tmp_path):
    """Bodies block for minutes (LLM call, ffmpeg); the reaper only sees heartbeat_at."""
    engine = create_engine(f"sqlite:///{tmp_path}/hb.db")
    models.Base.metadata.create_all(engine)
    session_factory = sessionmaker(bind=engine, autoflush=False)
    job_id, reel_id, cut_id = _make(session_factory)
    seen = {}

    def body(self, db, job, ctx):
        def heartbeat_at():
            other = session_factory()
            try:
                return other.get(models.Job, job_id).heartbeat_at
            finally:
                other.close()
        seen["before"] = heartbeat_at()
        time.sleep(0.6)
        seen["after"] = heartbeat_at()

    with (
        patch("worker.tasks.common.SessionLocal", session_factory),
        patch("worker.tasks.common.HEARTBEAT_INTERVAL_S", 0.1),
    ):
        _task("t.beat", body)(job_id)

    assert seen["after"] > seen["before"]


# ── prepare failures ──────────────────────────────────────────────────────────

def test_prepare_failure_fails_the_job_without_bumping_attempts_or_starting(factory):
    job_id, reel_id, cut_id = _make(factory)

    def prepare(db, job):
        raise ValueError("Reel 1 no longer exists")

    task = _task("t.prepare", lambda self, db, job, ctx: None, prepare=prepare)
    with patch.object(task, "retry", side_effect=Retry()) as retry:
        with pytest.raises(ValueError, match="no longer exists"):
            task(job_id)

    retry.assert_not_called()
    job, reel, _ = _read(factory, job_id, reel_id, cut_id)
    assert job.status == models.JobStatus.failed
    assert job.attempts == 0
    assert job.started_at is None
    assert "no longer exists" in job.error
    assert reel.status == models.ReelStatus.failed  # generate job owns "generating"


# ── retry / failure ───────────────────────────────────────────────────────────

def test_transient_failure_resets_to_pending_and_retries_without_bumping_attempts(factory):
    job_id, reel_id, cut_id = _make(factory)
    task = _task("t.transient", _raises(httpx.ConnectTimeout("down")))

    with patch.object(task, "retry", side_effect=Retry()) as retry:
        with pytest.raises(Retry):
            task(job_id)

    retry.assert_called_once()
    assert retry.call_args.kwargs["countdown"] == 30
    job, reel, _ = _read(factory, job_id, reel_id, cut_id)
    assert job.status == models.JobStatus.pending
    assert job.attempts == 1, "entry already incremented attempts; the retry branch must not"
    assert job.error.startswith("transient failure, retry 1")
    assert reel.status == models.ReelStatus.generating, "a retry must not roll the owner back"


def test_a_retried_job_can_be_claimed_again(factory):
    """The reset to pending is what lets the redelivered message pass the guard."""
    job_id, reel_id, cut_id = _make(factory)
    calls = []

    def flaky(self, db, job, ctx):
        calls.append(job.attempts)
        if len(calls) == 1:
            raise ConnectionError("blip")

    task = _task("t.flaky", flaky)
    with patch.object(task, "retry", side_effect=Retry()):
        with pytest.raises(Retry):
            task(job_id)
    task(job_id)   # the redelivered message

    job, *_ = _read(factory, job_id, reel_id, cut_id)
    assert calls == [1, 2]
    assert job.status == models.JobStatus.done


def test_retry_backoff_doubles_with_each_retry(factory):
    job_id, *_ = _make(factory)
    task = _task("t.backoff", _raises(ConnectionError("x")))
    task.push_request(retries=1)
    try:
        with patch.object(task, "retry", side_effect=Retry()) as retry:
            with pytest.raises(Retry):
                task(job_id)
    finally:
        task.pop_request()
    assert retry.call_args.kwargs["countdown"] == 60


def test_transient_failure_with_no_retries_left_fails(factory):
    job_id, reel_id, cut_id = _make(factory)
    task = _task("t.exhausted", _raises(ConnectionError("x")))
    task.push_request(retries=2)
    try:
        with patch.object(task, "retry", side_effect=Retry()) as retry:
            with pytest.raises(ConnectionError):
                task(job_id)
    finally:
        task.pop_request()
    retry.assert_not_called()
    job, *_ = _read(factory, job_id, reel_id, cut_id)
    assert job.status == models.JobStatus.failed


def test_max_retries_zero_never_retries(factory):
    job_id, *_ = _make(factory)
    task = _task("t.noretry", _raises(ConnectionError("x")), max_retries=0)
    with patch.object(task, "retry", side_effect=Retry()) as retry:
        with pytest.raises(ConnectionError):
            task(job_id)
    retry.assert_not_called()


def test_deterministic_failure_fails_once_and_truncates_the_error(factory):
    job_id, reel_id, cut_id = _make(factory)
    task = _task("t.deterministic", _raises(ValueError("x" * 5000)))
    with patch.object(task, "retry", side_effect=Retry()) as retry:
        with pytest.raises(ValueError):
            task(job_id)
    retry.assert_not_called()
    job, *_ = _read(factory, job_id, reel_id, cut_id)
    assert job.status == models.JobStatus.failed
    assert len(job.error) == 2000


def test_nul_bytes_are_stripped_from_the_recorded_error(factory):
    """Postgres rejects NUL in text; that would fail the commit that records the failure."""
    job_id, reel_id, cut_id = _make(factory)
    with pytest.raises(ValueError):
        _task("t.nul", _raises(ValueError("bad\x00byte")))(job_id)
    job, *_ = _read(factory, job_id, reel_id, cut_id)
    assert job.error == "badbyte"


def test_a_failure_after_the_reaper_took_the_job_leaves_it_and_its_owner_alone(factory):
    job_id, reel_id, cut_id = _make(factory)

    def body(self, db, job, ctx):
        _set_job(factory, job_id, status=models.JobStatus.failed, error="reaped")
        raise ValueError("boom")

    with pytest.raises(ValueError, match="boom"):
        _task("t.reaped_fail", body)(job_id)
    job, reel, _ = _read(factory, job_id, reel_id, cut_id)
    assert job.error == "reaped"
    assert reel.status == models.ReelStatus.generating


def test_a_bookkeeping_error_never_masks_the_original_exception(factory):
    job_id, *_ = _make(factory)
    task = _task("t.masked", _raises(ValueError("the real error")))
    with patch("worker.tasks.common.rollback_owner", side_effect=RuntimeError("bookkeeping blew up")):
        with pytest.raises(ValueError, match="the real error"):
            task(job_id)


# ── database errors ───────────────────────────────────────────────────────────

def test_db_error_before_the_claim_retries_without_stamping_a_job_that_never_ran(factory):
    job_id, reel_id, cut_id = _make(factory)
    ran = []
    task = _task("t.db_down", lambda self, db, job, ctx: ran.append(1))
    with (
        patch("worker.tasks.common._advance", side_effect=sa_exc.OperationalError("SELECT", {}, Exception("gone"))),
        patch.object(task, "retry", side_effect=Retry()) as retry,
    ):
        with pytest.raises(Retry):
            task(job_id)
    retry.assert_called_once()
    assert ran == []
    job, reel, _ = _read(factory, job_id, reel_id, cut_id)
    assert job.status == models.JobStatus.pending
    assert reel.status == models.ReelStatus.generating


def test_non_transient_error_before_the_claim_does_not_touch_the_job(factory):
    job_id, reel_id, cut_id = _make(factory)
    task = _task("t.preclaim", lambda self, db, job, ctx: None)
    with patch("worker.tasks.common._advance", side_effect=ValueError("weird")):
        with pytest.raises(ValueError, match="weird"):
            task(job_id)
    job, reel, _ = _read(factory, job_id, reel_id, cut_id)
    assert job.status == models.JobStatus.pending
    assert reel.status == models.ReelStatus.generating


# ── worker shutdown ───────────────────────────────────────────────────────────

def test_shutdown_fails_the_job_at_once_and_frees_its_owner(factory):
    """SystemExit under prefork means a SIGTERM (restart) or the hard time limit. Celery has already acked
    or dropped the message, so a job handed back to `pending` would sit there with no message anywhere,
    holding its cut/reel in flight until the reaper's hours-long pending threshold."""
    job_id, reel_id, cut_id = _make(factory)
    task = _task("t.shutdown", _raises(SystemExit(1)))
    with pytest.raises(SystemExit):
        task(job_id)
    job, reel, _ = _read(factory, job_id, reel_id, cut_id)
    assert job.status == models.JobStatus.failed
    assert "shut down" in job.error
    assert reel.status == models.ReelStatus.failed, "the owner must be freed so the operator can retry"


def test_a_redelivered_message_for_a_shut_down_job_is_a_no_op(factory):
    job_id, *_ = _make(factory)
    with pytest.raises(SystemExit):
        _task("t.shutdown_a", _raises(SystemExit(1)))(job_id)
    ran = []
    _task("t.shutdown_b", lambda self, db, job, ctx: ran.append(1))(job_id)
    assert ran == []


def test_a_keyboard_interrupt_is_handled_like_a_shutdown(factory):
    job_id, reel_id, cut_id = _make(factory)
    with pytest.raises(KeyboardInterrupt):
        _task("t.kbd", _raises(KeyboardInterrupt()))(job_id)
    assert _read(factory, job_id, reel_id, cut_id)[0].status == models.JobStatus.failed


# ── owner rollback, per job type ──────────────────────────────────────────────

@pytest.mark.parametrize("job_type, kind, in_flight", [
    ("enrich", "reel", models.ReelStatus.enriching),
    ("generate", "reel", models.ReelStatus.generating),
    ("render", "cut", models.CutStatus.rendering),
    ("publish", "cut", models.CutStatus.publishing),
])
def test_failure_rolls_back_only_the_owner_state_of_its_own_job_type(factory, job_type, kind, in_flight):
    kwargs = {"reel_status": in_flight} if kind == "reel" else {"cut_status": in_flight}
    if kind == "cut":
        kwargs["reel_status"] = models.ReelStatus.guide_ready
    job_id, reel_id, cut_id = _make(factory, models.JobType[job_type], **kwargs)
    task = _task(f"t.owner.{job_type}", _raises(ValueError("boom")), job_type=job_type)
    with pytest.raises(ValueError):
        task(job_id)
    _, reel, cut = _read(factory, job_id, reel_id, cut_id)
    if kind == "reel":
        assert reel.status == models.ReelStatus.failed
    else:
        assert cut.status == models.CutStatus.failed
        assert reel.status == models.ReelStatus.guide_ready, "a cut job must not touch a finished reel"


def test_render_failure_leaves_a_publishing_cut_alone(factory):
    """A stale render job failing must not flip a cut that has since moved on."""
    job_id, reel_id, cut_id = _make(
        factory, models.JobType.render,
        reel_status=models.ReelStatus.guide_ready, cut_status=models.CutStatus.publishing,
    )
    task = _task("t.stale", _raises(ValueError("boom")), job_type="render")
    with pytest.raises(ValueError):
        task(job_id)
    _, _, cut = _read(factory, job_id, reel_id, cut_id)
    assert cut.status == models.CutStatus.publishing


def test_owner_rollback_ignores_a_reel_in_guide_ready(factory):
    job_id, reel_id, cut_id = _make(factory, reel_status=models.ReelStatus.guide_ready)
    task = _task("t.guide_ready", _raises(ValueError("boom")))
    with pytest.raises(ValueError):
        task(job_id)
    _, reel, _ = _read(factory, job_id, reel_id, cut_id)
    assert reel.status == models.ReelStatus.guide_ready


def test_rollback_owner_survives_a_second_call_on_the_same_row(factory):
    """transition() leaves a plain str in .status until the next expire."""
    from worker.tasks.common import rollback_owner
    job_id, reel_id, cut_id = _make(factory, reel_status=models.ReelStatus.enriching)
    db = factory()
    job = db.get(models.Job, job_id)
    rollback_owner(db, job, "reel", {"enriching"})
    rollback_owner(db, job, "reel", {"enriching", "generating"})   # would raise AttributeError on str.value
    assert db.get(models.Reel, reel_id).status == "failed"


# ── after_commit ──────────────────────────────────────────────────────────────

def test_after_commit_runs_after_the_done_commit_with_the_body_result(factory):
    job_id, reel_id, cut_id = _make(factory)
    observed = {}

    def after_commit(result):
        job, _, _ = _read(factory, job_id, reel_id, cut_id)
        observed["status"] = job.status
        observed["result"] = result

    _task("t.after", lambda self, db, job, ctx: 42, after_commit=after_commit)(job_id)
    assert observed == {"status": models.JobStatus.done, "result": 42}


def test_after_commit_does_not_run_when_the_body_fails(factory):
    job_id, *_ = _make(factory)
    calls = []
    task = _task("t.after_skip", _raises(ValueError("boom")), after_commit=calls.append)
    with pytest.raises(ValueError):
        task(job_id)
    assert calls == []


def test_after_commit_failure_fails_the_job_runs_the_cleanup_hook_and_never_retries(factory):
    job_id, reel_id, cut_id = _make(factory, models.JobType.enrich, reel_status=models.ReelStatus.generating)
    cleaned = []

    def after_commit(result):
        raise ConnectionError("broker down")   # transient, but the body already ran

    def after_commit_failed(db, job, result):
        cleaned.append((job.id, result))
        from worker.tasks.common import rollback_owner
        rollback_owner(db, job, "reel", {"generating"})

    task = _task("t.after_fail", lambda self, db, job, ctx: 7, job_type="enrich",
                 after_commit=after_commit, after_commit_failed=after_commit_failed)
    with patch.object(task, "retry", side_effect=Retry()) as retry:
        with pytest.raises(ConnectionError):
            task(job_id)

    retry.assert_not_called()
    assert cleaned == [(job_id, 7)]
    job, reel, _ = _read(factory, job_id, reel_id, cut_id)
    assert job.status == models.JobStatus.failed
    assert reel.status == models.ReelStatus.failed


def test_a_failing_cleanup_hook_does_not_mask_the_after_commit_error(factory):
    job_id, *_ = _make(factory, models.JobType.enrich)

    def hook(db, job, result):
        raise RuntimeError("cleanup blew up")

    task = _task("t.hook_fail", lambda self, db, job, ctx: 1, job_type="enrich",
                 after_commit=MagicMock(side_effect=ConnectionError("broker down")),
                 after_commit_failed=hook)
    with pytest.raises(ConnectionError, match="broker down"):
        task(job_id)


def test_a_failing_cleanup_hook_does_not_discard_the_failure_stamp(factory):
    """_fail_job_keep_owner writes the done -> failed CAS inside the same transaction as the hook
    call; a raise from the hook, if not caught separately from the final db.commit(), would leave
    that write uncommitted and get it rolled back by the outer handler -- so the job comes out of
    this looking `done` forever, with no error recorded, even though after_commit failed."""
    job_id, reel_id, cut_id = _make(factory, models.JobType.enrich)

    def hook(db, job, result):
        raise RuntimeError("cleanup blew up")

    task = _task("t.hook_fail_stamp", lambda self, db, job, ctx: 1, job_type="enrich",
                 after_commit=MagicMock(side_effect=ConnectionError("broker down")),
                 after_commit_failed=hook)
    with pytest.raises(ConnectionError, match="broker down"):
        task(job_id)
    job, _, _ = _read(factory, job_id, reel_id, cut_id)
    assert job.status == models.JobStatus.failed
    assert "broker down" in job.error


def test_a_partially_written_cleanup_hook_rolls_back_atomically(factory):
    """The hook runs inside its own SAVEPOINT: if it performs more than one write and raises
    partway through, ALL of its writes roll back together -- not just the second, leaving the
    first silently committed. This mirrors _abandon_generate's real shape (fail the orphaned
    follow-up Job, then roll the reel back): without the savepoint, a raise between those two
    writes would leave the follow-up Job terminally `failed` -- invisible to the reaper's
    pending-job sweep -- while the reel stayed stuck `generating` with no backstop at all."""
    job_id, reel_id, cut_id = _make(factory, models.JobType.enrich)
    other_job_id, *_ = _make(factory, models.JobType.generate, status=models.JobStatus.pending)

    def hook(db, job, result):
        db.query(models.Job).filter(models.Job.id == other_job_id).update(
            {"status": models.JobStatus.failed})
        db.flush()
        raise RuntimeError("second step blew up")

    task = _task("t.partial_hook", lambda self, db, job, ctx: 1, job_type="enrich",
                 after_commit=MagicMock(side_effect=ConnectionError("broker down")),
                 after_commit_failed=hook)
    with pytest.raises(ConnectionError):
        task(job_id)

    db = factory()
    other_job = db.get(models.Job, other_job_id)
    assert other_job.status == models.JobStatus.pending, "hook's partial write must not survive its own raise"
    job, _, _ = _read(factory, job_id, reel_id, cut_id)
    assert job.status == models.JobStatus.failed


def test_stamp_failed_and_run_cleanup_skips_the_hook_when_the_cas_loses(factory):
    """_fail_job_keep_owner CASes from `done`; if a sibling or the reaper already touched the job
    (it's no longer `done`), the hook must not run -- calling it anyway could double-run
    irreversible cleanup (failing an already-failed orphan Job again, rolling back a reel state a
    sibling has already moved past)."""
    from worker.tasks.common import _stamp_failed_and_run_cleanup

    job_id, *_ = _make(factory, models.JobType.enrich, status=models.JobStatus.failed)
    hook = MagicMock()
    db = factory()
    _stamp_failed_and_run_cleanup(db, job_id, "some failure", hook, None)
    db.commit()
    hook.assert_not_called()


def test_stamp_failed_and_run_cleanup_labels_the_log_line_by_shutdown_or_not(factory, caplog):
    """on_shutdown's only effect is the log-message suffix; nothing else distinguishes the two
    call sites' cleanup-hook-failure handling. Verify the suffix actually appears (or doesn't)."""
    from worker.tasks.common import _stamp_failed_and_run_cleanup

    def failing_hook(db, job, result):
        raise RuntimeError("boom")

    job_id, *_ = _make(factory, models.JobType.enrich, status=models.JobStatus.done)
    db = factory()
    with caplog.at_level(logging.ERROR, logger="worker.tasks.common"):
        _stamp_failed_and_run_cleanup(db, job_id, "orig failure", failing_hook, None, on_shutdown=True)
    db.commit()
    assert any("on shutdown" in r.getMessage() for r in caplog.records)

    other_job_id, *_ = _make(factory, models.JobType.enrich, status=models.JobStatus.done)
    db2 = factory()
    caplog.clear()
    with caplog.at_level(logging.ERROR, logger="worker.tasks.common"):
        _stamp_failed_and_run_cleanup(db2, other_job_id, "orig failure", failing_hook, None, on_shutdown=False)
    db2.commit()
    assert not any("on shutdown" in r.getMessage() for r in caplog.records)


def test_a_shutdown_signal_inside_the_cleanup_hook_still_commits_the_failure_stamp(factory):
    """A SystemExit/KeyboardInterrupt raised BY THE HOOK ITSELF (not by after_commit -- a shutdown
    signal landing exactly while the hook runs) must not escape without committing the fail-stamp
    _fail_job_keep_owner already wrote. It is deliberately NOT swallowed (this file's rule is that a
    shutdown always propagates), but an uncommitted BaseException unwinding straight past job_task's
    except-Exception siblings to its `finally: db.close()` would roll the fail-stamp back right along
    with the hook's already-reverted SAVEPOINT -- silently reverting the job to looking `done` again."""
    job_id, reel_id, cut_id = _make(factory, models.JobType.enrich)

    def hook(db, job, result):
        raise SystemExit("shutdown mid-cleanup")

    task = _task("t.hook_raises_systemexit", lambda self, db, job, ctx: 1, job_type="enrich",
                 after_commit=MagicMock(side_effect=ConnectionError("broker down")),
                 after_commit_failed=hook)
    with pytest.raises(SystemExit):
        task(job_id)
    job, _, _ = _read(factory, job_id, reel_id, cut_id)
    assert job.status == models.JobStatus.failed
    assert "broker down" in job.error


def test_a_clean_shutdown_from_the_hook_gets_its_own_log_line(factory, caplog):
    """Of the three situations this function distinguishes (ordinary hook failure, masked shutdown
    recovered, shutdown with no masking), only the third previously had no dedicated log line --
    an operator grepping worker.tasks.common saw identical (empty) output for "a clean hook-raised
    shutdown occurred" and "nothing happened here"."""
    job_id, *_ = _make(factory, models.JobType.enrich)

    def hook(db, job, result):
        raise SystemExit("shutdown mid-cleanup")

    task = _task("t.clean_shutdown_log", lambda self, db, job, ctx: 1, job_type="enrich",
                 after_commit=MagicMock(side_effect=ConnectionError("broker down")),
                 after_commit_failed=hook)
    with caplog.at_level(logging.WARNING, logger="worker.tasks.common"):
        with pytest.raises(SystemExit):
            task(job_id)
    assert any(f"job {job_id} failing on shutdown" in r.getMessage() for r in caplog.records)


def test_an_ordinary_hook_bug_during_an_ambient_shutdown_is_not_misclassified(factory, caplog):
    """A hook that raises an ordinary bug (not a shutdown signal, no SAVEPOINT rollback failure)
    must be logged and swallowed as a routine hook failure -- even when it runs with
    on_shutdown=True because after_commit ITSELF already raised a real SystemExit/KeyboardInterrupt.
    Python sets exc.__context__ to whatever is ambiently "being handled" anywhere up the call stack,
    which at this exact call site is that outer shutdown -- an earlier implementation that inferred a
    masked shutdown from __context__ would misclassify this ordinary bug as a recovered shutdown
    signal purely by accident of dynamic scope, logging a false 'SAVEPOINT rollback itself failed'
    diagnostic that points an operator at a nonexistent DB problem instead of the real hook bug."""
    job_id, *_ = _make(factory, models.JobType.enrich)

    def after_commit(result):
        raise SystemExit("real shutdown from after_commit")

    def hook(db, job, result):
        raise RuntimeError("genuine unrelated bug in the hook")

    task = _task("t.ordinary_bug_during_shutdown", lambda self, db, job, ctx: 1, job_type="enrich",
                 after_commit=after_commit, after_commit_failed=hook)
    with caplog.at_level(logging.ERROR, logger="worker.tasks.common"):
        with pytest.raises(SystemExit, match="real shutdown from after_commit"):
            task(job_id)
    assert any("hook raised" in r.getMessage() and "on shutdown" in r.getMessage()
               for r in caplog.records)
    assert not any("SAVEPOINT rollback itself failed" in r.getMessage() for r in caplog.records)


# ── _recover_from_hook_failure: the SAVEPOINT-rollback recovery ladder, in isolation ──────────

def test_recover_from_hook_failure_confirms_when_the_savepoint_rollback_just_works(factory):
    """The common case: nested.rollback() succeeds outright, nothing else runs."""
    from worker.tasks.common import _recover_from_hook_failure

    job_id, *_ = _make(factory, models.JobType.enrich, status=models.JobStatus.done)
    db = factory()
    nested = MagicMock()
    assert _recover_from_hook_failure(db, job_id, "orig failure", nested) is True
    nested.rollback.assert_called_once()


def test_recover_from_hook_failure_is_not_confirmed_when_the_full_rollback_also_fails(factory):
    job_id, *_ = _make(factory, models.JobType.enrich, status=models.JobStatus.done)
    db = factory()
    nested = MagicMock()
    nested.rollback.side_effect = sa_exc.OperationalError("ROLLBACK TO SAVEPOINT", {}, Exception("gone"))

    class AlwaysDead:
        def rollback(self):
            raise sa_exc.OperationalError("ROLLBACK", {}, Exception("connection gone"))

    with patch.object(db, "rollback", AlwaysDead().rollback):
        from worker.tasks.common import _recover_from_hook_failure
        assert _recover_from_hook_failure(db, job_id, "orig failure", nested) is False


def test_recover_from_hook_failure_is_not_confirmed_when_the_stamp_redo_fails(factory):
    from worker.tasks.common import _recover_from_hook_failure

    job_id, *_ = _make(factory, models.JobType.enrich, status=models.JobStatus.done)
    db = factory()
    nested = MagicMock()
    nested.rollback.side_effect = sa_exc.OperationalError("ROLLBACK TO SAVEPOINT", {}, Exception("gone"))

    with patch("worker.tasks.common._fail_job_keep_owner", side_effect=RuntimeError("redo failed")):
        assert _recover_from_hook_failure(db, job_id, "orig failure", nested) is False


def test_recover_from_hook_failure_is_not_confirmed_when_the_redo_cas_loses_the_race(factory, caplog):
    """_fail_job_keep_owner returns False (not an exception) when its CAS doesn't match -- e.g. a
    sibling or the reaper moved the job on in the gap between the full rollback and this redo.
    That must not be silently treated the same as a successful redo: nothing was actually
    written, so returning True here would contradict this function's own documented contract
    ("confirmed durable"). Also checks this branch actually logs something -- unlike its sibling
    branches (SAVEPOINT rollback failure, full-rollback failure), a silently deleted log call here
    would leave an operator with only a bare `False` and no record of why."""
    from worker.tasks.common import _recover_from_hook_failure

    job_id, *_ = _make(factory, models.JobType.enrich, status=models.JobStatus.done)
    db = factory()
    nested = MagicMock()
    nested.rollback.side_effect = sa_exc.OperationalError("ROLLBACK TO SAVEPOINT", {}, Exception("gone"))

    with patch("worker.tasks.common._fail_job_keep_owner", return_value=False), \
         caplog.at_level(logging.ERROR, logger="worker.tasks.common"):
        assert _recover_from_hook_failure(db, job_id, "orig failure", nested) is False
    assert any(f"job {job_id}" in r.getMessage() and "no longer" in r.getMessage()
               for r in caplog.records)


def test_recover_from_hook_failure_confirms_after_a_full_rollback_and_successful_redo(factory):
    """The full recovery path: SAVEPOINT rollback fails, full db.rollback() succeeds, and the
    fail-stamp CAS redo on the now-clean transaction succeeds too."""
    from worker.tasks.common import _recover_from_hook_failure

    job_id, *_ = _make(factory, models.JobType.enrich, status=models.JobStatus.done)
    db = factory()
    nested = MagicMock()
    nested.rollback.side_effect = sa_exc.OperationalError("ROLLBACK TO SAVEPOINT", {}, Exception("gone"))
    assert _recover_from_hook_failure(db, job_id, "orig failure", nested) is True
    assert db.get(models.Job, job_id).status == models.JobStatus.failed


def test_a_savepoint_rollback_failure_does_not_mask_a_shutdown_signal_from_the_hook(factory):
    """If the hook does a real write before raising SystemExit/KeyboardInterrupt (like
    _abandon_generate's real shape, not a bare raise), the explicit `nested.rollback()` call tries
    to roll back the SAVEPOINT -- and SQLAlchemy's SessionTransaction.rollback() RE-RAISES a failed
    DBAPI-level rollback rather than swallowing it. Without discarding the poisoned transaction and
    redoing the fail-stamp on a clean one, the hook's own shutdown signal (or its still-pending
    writes) could be lost. This reproduces the exact scenario a background reviewer used to disprove
    this file's own earlier, incomplete investigation (which used a hook with no prior write, so no
    live SAVEPOINT rollback was ever actually attempted, and the failure never triggered)."""
    from worker.tasks.common import _stamp_failed_and_run_cleanup

    job_id, reel_id, cut_id = _make(factory, models.JobType.enrich, status=models.JobStatus.done)
    other_job_id, *_ = _make(factory, models.JobType.generate, status=models.JobStatus.pending)

    def hook(db, job, result):
        db.query(models.Job).filter(models.Job.id == other_job_id).update(
            {"status": models.JobStatus.failed})
        db.flush()
        raise SystemExit("shutdown mid-hook")

    def boom(*a, **k):
        raise OSError("simulated dead connection during ROLLBACK TO SAVEPOINT")

    db = factory()
    with patch("sqlalchemy.dialects.sqlite.pysqlite.SQLiteDialect_pysqlite.do_rollback_to_savepoint", boom):
        with pytest.raises(SystemExit, match="shutdown mid-hook"):
            _stamp_failed_and_run_cleanup(db, job_id, "orig failure", hook, None)
    # close() rolls back anything left uncommitted, exactly like job_task's own `finally: db.close()`
    # -- without it, an uncommitted write can still read back as present via the shared StaticPool
    # connection, masking a missing commit (this is what job_task's real db.close() would expose).
    db.close()
    job, _, _ = _read(factory, job_id, reel_id, cut_id)
    assert job.status == models.JobStatus.failed
    other_job = _read(factory, other_job_id, reel_id, cut_id)[0]
    assert other_job.status == models.JobStatus.pending, (
        "the failed ROLLBACK TO SAVEPOINT never actually discarded the hook's own write -- "
        "committing anyway would durably persist it, breaking the guarantee that only the "
        "hook's OWN writes roll back on a raise")


def test_a_third_failure_redoing_the_stamp_still_does_not_mask_the_shutdown(factory):
    """Triple fault: the SAVEPOINT rollback fails, the recovery db.rollback() succeeds, and then
    redoing the fail-stamp CAS (_fail_job_keep_owner, called again on the now-clean transaction)
    ITSELF fails too. That third failure must not replace the shutdown signal that's been
    surviving two failures already -- it's just as easy to lose it here as at either earlier step,
    and the whole point of this branch is making sure it survives every failure along the way."""
    from worker.tasks.common import _stamp_failed_and_run_cleanup

    job_id, *_ = _make(factory, models.JobType.enrich, status=models.JobStatus.done)
    other_job_id, *_ = _make(factory, models.JobType.generate, status=models.JobStatus.pending)

    def hook(db, job, result):
        db.query(models.Job).filter(models.Job.id == other_job_id).update(
            {"status": models.JobStatus.failed})
        db.flush()
        raise SystemExit("shutdown mid-hook")

    def boom(*a, **k):
        raise OSError("simulated dead connection during ROLLBACK TO SAVEPOINT")

    import worker.tasks.common as common_mod
    real_fail_job_keep_owner = common_mod._fail_job_keep_owner
    calls = {"n": 0}

    def flaky_fail_job_keep_owner(db, job_id, message):
        calls["n"] += 1
        if calls["n"] == 2:
            raise RuntimeError("second CAS attempt also fails")
        return real_fail_job_keep_owner(db, job_id, message)

    db = factory()
    with patch("sqlalchemy.dialects.sqlite.pysqlite.SQLiteDialect_pysqlite.do_rollback_to_savepoint", boom), \
         patch("worker.tasks.common._fail_job_keep_owner", flaky_fail_job_keep_owner):
        with pytest.raises(SystemExit, match="shutdown mid-hook"):
            _stamp_failed_and_run_cleanup(db, job_id, "orig failure", hook, None)
    assert calls["n"] == 2, "the redo must actually have been attempted for this test to mean anything"


def test_a_double_rollback_failure_logs_that_nothing_could_be_confirmed(factory, caplog):
    """When BOTH the SAVEPOINT rollback and the full db.rollback() recovery fail, neither the
    failure stamp nor the hook's own writes are confirmed in any state -- the log line must say
    so plainly, not repeat the routine "failure stamp staged (not yet committed), hook's own
    partial writes rolled back" claim that's only true when at least one of those rollbacks
    actually succeeded."""
    from worker.tasks.common import _stamp_failed_and_run_cleanup

    job_id, *_ = _make(factory, models.JobType.enrich, status=models.JobStatus.done)
    other_job_id, *_ = _make(factory, models.JobType.generate, status=models.JobStatus.pending)

    def hook(db, job, result):
        db.query(models.Job).filter(models.Job.id == other_job_id).update(
            {"status": models.JobStatus.failed})
        db.flush()
        raise RuntimeError("ordinary hook bug")

    def savepoint_boom(*a, **k):
        raise OSError("simulated dead connection during ROLLBACK TO SAVEPOINT")

    db = factory()

    class AlwaysDead:
        def rollback(self):
            raise sa_exc.OperationalError("ROLLBACK", {}, Exception("connection gone"))

    with patch("sqlalchemy.dialects.sqlite.pysqlite.SQLiteDialect_pysqlite.do_rollback_to_savepoint",
               savepoint_boom), \
         patch.object(db, "rollback", AlwaysDead().rollback), \
         caplog.at_level(logging.ERROR, logger="worker.tasks.common"):
        _stamp_failed_and_run_cleanup(db, job_id, "orig failure", hook, None)
    assert any("could NOT confirm" in r.getMessage() for r in caplog.records)
    assert not any("failure stamp staged (not yet committed), hook's own partial writes rolled back"
                  in r.getMessage() for r in caplog.records)


def test_a_fully_recovered_savepoint_failure_does_not_overclaim_the_stamp_is_committed(factory, caplog):
    """The SAVEPOINT rollback fails, but the full db.rollback() + fail-stamp redo both succeed
    (confirmed=True) -- this branch's log line must not claim the failure stamp is durably
    "recorded" either, for the same reason the sibling db.get()-failure branch was fixed: neither
    caller commits `db` until after this function returns, so a caller's own subsequent commit
    failing (plausible on the same connection that just made the SAVEPOINT rollback fail) would
    make that claim false with nothing to correct it."""
    from worker.tasks.common import _stamp_failed_and_run_cleanup

    job_id, *_ = _make(factory, models.JobType.enrich, status=models.JobStatus.done)
    other_job_id, *_ = _make(factory, models.JobType.generate, status=models.JobStatus.pending)

    def hook(db, job, result):
        db.query(models.Job).filter(models.Job.id == other_job_id).update(
            {"status": models.JobStatus.failed})
        db.flush()
        raise RuntimeError("ordinary hook bug")

    def savepoint_boom(*a, **k):
        raise OSError("simulated dead connection during ROLLBACK TO SAVEPOINT")

    db = factory()
    with patch("sqlalchemy.dialects.sqlite.pysqlite.SQLiteDialect_pysqlite.do_rollback_to_savepoint",
               savepoint_boom), \
         caplog.at_level(logging.ERROR, logger="worker.tasks.common"):
        _stamp_failed_and_run_cleanup(db, job_id, "orig failure", hook, None)
    assert any("failure stamp staged (not yet committed), hook's own partial writes rolled back"
               in r.getMessage() for r in caplog.records)
    assert not any("still recorded" in r.getMessage() for r in caplog.records)


def test_a_db_read_failure_loading_the_hook_job_is_not_blamed_on_the_hook(factory, caplog):
    """db.get(models.Job, job_id), which builds the `job` argument passed to the cleanup hook, is
    a read that happens before the hook runs at all -- a failure there must not be logged as
    "after_commit_failed hook raised", which would send an operator looking at the wrong function
    during an incident. The hook itself must never be invoked in this case."""
    from worker.tasks.common import _stamp_failed_and_run_cleanup

    hook = MagicMock()
    job_id, *_ = _make(factory, models.JobType.enrich, status=models.JobStatus.done)
    db = factory()

    real_get = db.get
    calls = {"n": 0}

    def flaky_get(model, pk, *a, **k):
        # _fail_job_keep_owner (called first, to mirror the CAS onto the object) also does a
        # db.get(Job, ...); only the SECOND one -- building the hook's own `job` argument -- must
        # fail, to isolate this from the fail-stamp write succeeding normally.
        if model is models.Job:
            calls["n"] += 1
            if calls["n"] == 2:
                raise sa_exc.OperationalError("SELECT", {}, Exception("connection gone"))
        return real_get(model, pk, *a, **k)

    with patch.object(db, "get", flaky_get), \
         caplog.at_level(logging.ERROR, logger="worker.tasks.common"):
        _stamp_failed_and_run_cleanup(db, job_id, "orig failure", hook, None)
    hook.assert_not_called()
    assert any("could not load job" in r.getMessage() and "staged but not yet committed"
               in r.getMessage() for r in caplog.records), (
        "must not overclaim the fail-stamp write is durably 'recorded' -- neither caller commits "
        "until after this function returns")
    assert not any("hook raised" in r.getMessage() for r in caplog.records)


def test_a_commit_failure_while_recording_a_shutdown_does_not_mask_the_shutdown(factory):
    """If db.commit() itself fails while trying to durably record the fail-stamp after the hook's
    own BaseException, the ORIGINAL SystemExit/KeyboardInterrupt must still propagate -- not the
    commit failure -- matching this file's rule everywhere else that a failure recording a failure
    is logged, never allowed to replace what's actually happening."""
    from worker.tasks.common import _stamp_failed_and_run_cleanup

    def hook(db, job, result):
        raise SystemExit("shutdown mid-cleanup")

    job_id, *_ = _make(factory, models.JobType.enrich, status=models.JobStatus.done)
    db = factory()

    class Dead:
        def commit(self):
            raise sa_exc.OperationalError("COMMIT", {}, Exception("connection gone"))

    with patch.object(db, "commit", Dead().commit):
        with pytest.raises(SystemExit, match="shutdown mid-cleanup"):
            _stamp_failed_and_run_cleanup(db, job_id, "orig failure", hook, None)


def test_a_commit_failure_during_shutdown_is_actually_logged(factory, caplog):
    """The whole point of catching the commit failure is so an operator has a log line tying it
    to this job -- not just that the original exception still propagates. Assert the log line
    itself, not only the control flow around it."""
    from worker.tasks.common import _stamp_failed_and_run_cleanup

    def hook(db, job, result):
        raise SystemExit("shutdown mid-cleanup")

    job_id, *_ = _make(factory, models.JobType.enrich, status=models.JobStatus.done)
    db = factory()

    class Dead:
        def commit(self):
            raise sa_exc.OperationalError("COMMIT", {}, Exception("connection gone"))

    with patch.object(db, "commit", Dead().commit):
        with caplog.at_level(logging.ERROR, logger="worker.tasks.common"):
            with pytest.raises(SystemExit):
                _stamp_failed_and_run_cleanup(db, job_id, "orig failure", hook, None)
    expected = f"could not commit for job {job_id} (recording the failure stamp during shutdown)"
    assert any(r.getMessage() == expected for r in caplog.records), (
        "must log the specific commit-failure message with its context, not just any line "
        f"mentioning the job id; got: {[r.getMessage() for r in caplog.records]}")


def test_a_successful_commit_during_shutdown_logs_nothing(factory, caplog):
    """_commit_or_log's log call is conditional on db.commit() actually failing -- the ordinary,
    common case (hook raises, commit succeeds) must stay silent. A regression that logs
    unconditionally would turn every routine shutdown-during-cleanup into ERROR-level noise."""
    from worker.tasks.common import _stamp_failed_and_run_cleanup

    def hook(db, job, result):
        raise SystemExit("shutdown mid-cleanup")

    job_id, *_ = _make(factory, models.JobType.enrich, status=models.JobStatus.done)
    db = factory()

    with caplog.at_level(logging.ERROR, logger="worker.tasks.common"):
        with pytest.raises(SystemExit):
            _stamp_failed_and_run_cleanup(db, job_id, "orig failure", hook, None)
    assert not any("could not commit" in r.getMessage() for r in caplog.records)


def test_a_second_shutdown_signal_during_the_commit_itself_still_propagates(factory):
    """A second genuine BaseException raised BY db.commit() itself (a second real shutdown signal
    landing mid-commit, not an ordinary DB error) must not be swallowed -- it replaces whatever was
    propagating before it, which is an accepted trade-off since either way the process still exits,
    the actual goal. This locks in _commit_or_log's `except Exception` (not `except BaseException`)
    as deliberate, not an oversight."""
    from worker.tasks.common import _stamp_failed_and_run_cleanup

    def hook(db, job, result):
        raise SystemExit("first shutdown signal")

    job_id, *_ = _make(factory, models.JobType.enrich, status=models.JobStatus.done)
    db = factory()

    class Dead:
        def commit(self):
            raise KeyboardInterrupt("second shutdown signal")

    with patch.object(db, "commit", Dead().commit):
        with pytest.raises(KeyboardInterrupt, match="second shutdown signal"):
            _stamp_failed_and_run_cleanup(db, job_id, "orig failure", hook, None)


def test_a_body_failure_does_not_run_the_cleanup_hook(factory):
    job_id, *_ = _make(factory, models.JobType.enrich)
    hook = MagicMock()
    task = _task("t.body_fail", _raises(ValueError("boom")), job_type="enrich", after_commit_failed=hook)
    with pytest.raises(ValueError):
        task(job_id)
    hook.assert_not_called()


# ── Celery integration ────────────────────────────────────────────────────────

def test_delay_and_apply_async_accept_a_single_job_id(factory):
    """Regression: functools.wraps exposes the body's (db, job, ctx) signature to
    Celery, and .delay(job_id) then raises TypeError. Direct calls hide it."""
    job_id, *_ = _make(factory)
    task = _task("t.delay", lambda self, db, job, ctx: None)
    task.delay(job_id).get()

    job_id2, *_ = _make(factory)
    task.apply_async(args=(job_id2,)).get()

    db = factory()
    assert db.get(models.Job, job_id).status == models.JobStatus.done
    assert db.get(models.Job, job_id2).status == models.JobStatus.done


def test_every_job_task_is_wired_with_the_right_job_type_retry_budget_and_time_limits():
    """A copy-pasted job type silently rolls back the wrong owner (or none) on failure, and a task
    without Celery time limits cannot be freed when its body hangs.

    Looked up by name rather than by scanning celery_app.tasks: in this test PROCESS, a task
    registered via app.task() on any Celery() instance (e.g. this module's own scratch `app`,
    constructed below) also shows up bound to celery_app under the same name — confirmed
    experimentally, not documented Celery behaviour. Scanning the registry would therefore assert
    over test-only tasks too, keyed by whichever app happened to finalize last.
    """
    from worker.celery_app import celery_app
    celery_app.loader.import_default_modules()
    # name: (job_type, max_retries, max_runtime_s)
    expected = {
        "worker.tasks.enrich_context.enrich_context": ("enrich", 0, 30 * 60),
        "worker.tasks.generate.generate_guide": ("generate", 2, 4 * 60 * 60),
        "worker.tasks.render.render_cut": ("render", 2, 60 * 60),
        # publish is not idempotent on the platform side: a retry after a transient error that
        # arrived post-upload would post twice.
        "worker.tasks.publish.publish_cut": ("publish", 0, 60 * 60),
    }
    actual = {}
    for name in expected:  # the tuple itself is only compared at the end, against `actual`
        task = celery_app.tasks[name]
        run = task.run
        actual[name] = (run.job_type, task.max_retries, run.max_runtime_s)
        assert task.soft_time_limit == run.max_runtime_s, f"{name}: soft_time_limit must equal max_runtime_s"
        assert task.time_limit > task.soft_time_limit, f"{name}: needs a hard limit after the soft one"
        assert name in celery_app.conf.task_routes, f"{name}: needs a task_routes entry"
    assert actual == expected


def test_every_beat_task_routes_to_a_queue_a_documented_worker_consumes():
    """reap_stuck_jobs had no route, so beat sent it to the default queue nobody consumes."""
    from worker.celery_app import celery_app
    consumed = {"generation", "learning", "rendering"}
    for entry in celery_app.conf.beat_schedule.values():
        route = celery_app.conf.task_routes.get(entry["task"])
        assert route and route["queue"] in consumed, f"{entry['task']} is not routed to a consumed queue"


def test_the_reaper_beat_message_expires_so_a_starved_queue_does_not_drain_a_backlog_in_a_burst():
    from worker.celery_app import celery_app
    options = celery_app.conf.beat_schedule["reap-stuck-jobs"]["options"]
    assert options["expires"] < 60


# ── state table ───────────────────────────────────────────────────────────────

def test_in_flight_table_covers_every_job_type_and_never_names_a_finished_state():
    assert set(JOB_IN_FLIGHT) == {t.value for t in models.JobType}
    for _, state in JOB_IN_FLIGHT.values():
        assert state not in ("guide_ready", "in_review")


# ── heartbeat fencing, runtime cap ────────────────────────────────────────────

def test_heartbeat_commits_progress_while_the_job_is_running(factory):
    job_id, reel_id, cut_id = _make(factory)
    seen = {}

    def body(self, db, job, ctx):
        heartbeat(db, job, 55)
        seen["progress"] = _read(factory, job_id, reel_id, cut_id)[0].progress

    _task("t.hb_ok", body)(job_id)
    assert seen["progress"] == 55


def test_heartbeat_aborts_a_zombie_body_whose_job_the_reaper_already_failed(factory):
    job_id, reel_id, cut_id = _make(factory)
    reached = []

    def body(self, db, job, ctx):
        _set_job(factory, job_id, status=models.JobStatus.failed, error="reaped")   # the reaper
        db.get(models.Reel, reel_id).status = models.ReelStatus.guide_ready          # uncommitted
        heartbeat(db, job, 60)                                                        # must raise
        reached.append("after-heartbeat")

    with pytest.raises(JobLost):
        _task("t.hb_zombie", body)(job_id)

    assert reached == []
    job, reel, _ = _read(factory, job_id, reel_id, cut_id)
    assert job.status == models.JobStatus.failed
    assert job.error == "reaped", "the zombie must not overwrite the reaper's verdict"
    assert job.progress != 60
    assert reel.status == models.ReelStatus.generating, "its pending mutation must be rolled back"


def test_heartbeat_thread_stops_beating_a_body_wedged_past_max_runtime(tmp_path):
    """The thread proves the process is alive, not that the body progresses; without a cap a hung
    ffmpeg is never reapable and holds the single render slot forever."""
    engine = create_engine(f"sqlite:///{tmp_path}/cap.db")
    models.Base.metadata.create_all(engine)
    session_factory = sessionmaker(bind=engine, autoflush=False)
    job_id, reel_id, cut_id = _make(session_factory)
    seen = {}

    def body(self, db, job, ctx):
        def heartbeat_at():
            other = session_factory()
            try:
                return other.get(models.Job, job_id).heartbeat_at
            finally:
                other.close()
        time.sleep(0.25)
        seen["while_capped_a"] = heartbeat_at()
        time.sleep(0.6)
        seen["while_capped_b"] = heartbeat_at()

    with (
        patch("worker.tasks.common.SessionLocal", session_factory),
        patch("worker.tasks.common.HEARTBEAT_INTERVAL_S", 0.05),
    ):
        _task("t.cap", body, max_runtime_s=0.2)(job_id)

    assert seen["while_capped_a"] == seen["while_capped_b"], "it kept beating past max_runtime_s"


# ── failure-path hardening ────────────────────────────────────────────────────

def test_a_refused_retry_fails_the_job_and_rolls_the_owner_back_instead_of_leaving_it_pending(factory):
    """If the broker is down when self.retry() publishes, Celery raises Reject and the message is dropped."""
    job_id, reel_id, cut_id = _make(factory)
    task = _task("t.reject", _raises(ConnectionError("blip")))
    with patch.object(task, "retry", side_effect=Reject(ConnectionError("broker down"), requeue=False)):
        with pytest.raises(Reject):
            task(job_id)
    job, reel, _ = _read(factory, job_id, reel_id, cut_id)
    assert job.status == models.JobStatus.failed
    assert "could not schedule retry" in job.error
    assert reel.status == models.ReelStatus.failed


def test_a_thread_that_cannot_start_does_not_mask_the_real_error_or_leak_the_session(factory):
    job_id, reel_id, cut_id = _make(factory)
    closed = []

    class Tracking(sessionmaker(bind=factory.kw["bind"]).class_):
        def close(self):
            closed.append(1)
            return super().close()

    tracked = sessionmaker(bind=factory.kw["bind"], class_=Tracking, autoflush=False)
    task = _task("t.nostart", lambda self, db, job, ctx: None)
    with (
        patch("worker.tasks.common.SessionLocal", tracked),
        patch("worker.tasks.common.threading.Thread.start", side_effect=RuntimeError("can't start new thread")),
    ):
        with pytest.raises(RuntimeError, match="can't start new thread"):
            task(job_id)
    assert closed, "the session must always be closed"
    job, *_ = _read(factory, job_id, reel_id, cut_id)
    assert job.status == models.JobStatus.failed


def test_a_failed_retry_reset_commit_does_not_raise_a_retry_the_redelivery_would_reject(factory):
    """If the reset-to-pending commit fails, the job is still `running`; raising self.retry() would
    redeliver a message the claim then rejects. Surface the original error instead."""
    job_id, reel_id, cut_id = _make(factory)
    state = {"fail": False}

    class Flaky(sessionmaker(bind=factory.kw["bind"]).class_):
        def commit(self):
            if state["fail"]:
                raise sa_exc.OperationalError("COMMIT", {}, Exception("connection lost"))
            return super().commit()

    flaky = sessionmaker(bind=factory.kw["bind"], class_=Flaky, autoflush=False)

    def body(self, db, job, ctx):
        state["fail"] = True
        raise ConnectionError("blip")

    task = _task("t.commit_fails", body)
    with patch("worker.tasks.common.SessionLocal", flaky), \
            patch.object(task, "retry", side_effect=Retry()) as retry:
        with pytest.raises(ConnectionError, match="blip"):
            task(job_id)
    retry.assert_not_called()


def test_rollback_owner_trusts_the_database_not_a_cached_copy(factory):
    """With expire_on_commit=False the session's copy of the reel can be stale; another writer may
    have moved it on. The failure handler must re-read it before rolling it back."""
    job_id, reel_id, cut_id = _make(factory)

    def body(self, db, job, ctx):
        assert db.get(models.Reel, reel_id).status == models.ReelStatus.generating   # cache it
        other = factory()
        other.get(models.Reel, reel_id).status = models.ReelStatus.guide_ready       # someone else moves it on
        other.commit()
        raise ValueError("boom")

    with pytest.raises(ValueError):
        _task("t.stale_owner", body)(job_id)
    _, reel, _ = _read(factory, job_id, reel_id, cut_id)
    assert reel.status == models.ReelStatus.guide_ready


def test_error_text_removes_lone_surrogates_nul_bytes_and_bound_parameters():
    assert _error_text(ValueError("llm said \ud83d oops")) == "llm said ? oops"
    assert _error_text(ValueError("a\x00b")) == "ab"
    leaked = ("(psycopg2.errors.StringDataRightTruncation) value too long\n"
              "[SQL: UPDATE credentials SET token_blob=%(token_blob)s WHERE id = %(id)s]\n"
              "[parameters: {'token_blob': 'ya29.SECRET-TOKEN', 'id': 1}]\n"
              "(Background on this error at: https://sqlalche.me/e/20/9h9h)")
    text = _error_text(ValueError(leaked))
    assert "SECRET-TOKEN" not in text
    assert "value too long" in text and "Background on this error" in text


# ── hardening found by mutation testing ───────────────────────────────────────

@pytest.fixture
def file_factory(tmp_path):
    engine = create_engine(f"sqlite:///{tmp_path}/lifecycle.db")
    models.Base.metadata.create_all(engine)
    return sessionmaker(bind=engine, autoflush=False)


def _beat_threads():
    return [t for t in threading.enumerate() if t.name.startswith("heartbeat-job-")]


def test_failure_discards_the_bodys_uncommitted_mutations(factory):
    """The failure stamp must not commit a half-done body's writes along with it."""
    job_id, reel_id, cut_id = _make(factory)

    def body(self, db, job, ctx):
        db.get(models.Cut, cut_id).caption = "half-done"
        raise ValueError("boom")

    with pytest.raises(ValueError):
        _task("t.discard", body)(job_id)
    _, _, cut = _read(factory, job_id, reel_id, cut_id)
    assert cut.caption is None


def test_shutdown_before_the_claim_leaves_a_siblings_running_job_alone(factory):
    """An interrupted worker that never owned the job must not hand a sibling's live job back to pending."""
    job_id, *_ = _make(factory)
    from worker.tasks import common
    real, calls = common._advance, {"n": 0}

    def sibling_wins_then_interrupt(*args, **kwargs):
        calls["n"] += 1
        if calls["n"] == 1:
            _set_job(factory, job_id, status=models.JobStatus.running)
            raise KeyboardInterrupt()
        return real(*args, **kwargs)

    task = _task("t.preclaim_kbd", lambda self, db, job, ctx: None)
    with patch("worker.tasks.common._advance", side_effect=sibling_wins_then_interrupt):
        with pytest.raises(KeyboardInterrupt):
            task(job_id)
    assert factory().get(models.Job, job_id).status == models.JobStatus.running


@pytest.mark.parametrize("fail", [False, True])
def test_no_heartbeat_thread_outlives_the_task(factory, fail):
    job_id, *_ = _make(factory)
    body = _raises(ValueError("x")) if fail else (lambda self, db, job, ctx: None)
    try:
        _task(f"t.thread.{fail}", body)(job_id)
    except ValueError:
        pass
    assert _beat_threads() == []


def test_the_heartbeat_thread_survives_a_transient_db_error(file_factory):
    job_id, *_ = _make(file_factory)
    calls = {"n": 0}

    def flaky(*args, **kwargs):
        if threading.current_thread().name.startswith("heartbeat-job-"):
            calls["n"] += 1
            if calls["n"] == 1:
                raise sa_exc.OperationalError("SELECT", {}, Exception("blip"))
        return file_factory(*args, **kwargs)

    seen = {}

    def body(self, db, job, ctx):
        def read():
            other = file_factory()
            try:
                return other.get(models.Job, job_id).heartbeat_at
            finally:
                other.close()
        seen["before"] = read()
        time.sleep(0.8)
        seen["after"] = read()

    with patch("worker.tasks.common.SessionLocal", flaky), patch("worker.tasks.common.HEARTBEAT_INTERVAL_S", 0.1):
        _task("t.beat_flaky", body)(job_id)
    assert calls["n"] >= 2 and seen["after"] > seen["before"]


def test_the_heartbeat_thread_never_touches_a_job_the_reaper_failed(file_factory):
    job_id, *_ = _make(file_factory)
    seen = {}

    def body(self, db, job, ctx):
        _set_job(file_factory, job_id, status=models.JobStatus.failed, heartbeat_at=datetime(2020, 1, 1))
        time.sleep(0.5)
        other = file_factory()
        seen["hb"] = other.get(models.Job, job_id).heartbeat_at
        other.close()

    with patch("worker.tasks.common.SessionLocal", file_factory), patch("worker.tasks.common.HEARTBEAT_INTERVAL_S", 0.1):
        _task("t.beat_failed", body)(job_id)
    assert seen["hb"].replace(tzinfo=None) == datetime(2020, 1, 1)   # naive on SQLite, aware on Postgres


def test_failure_is_recorded_even_when_the_owner_row_is_gone(factory):
    job_id, reel_id, cut_id = _make(factory, models.JobType.render, cut_status=models.CutStatus.rendering)
    db = factory()
    db.delete(db.get(models.Cut, cut_id))
    db.commit()
    db.close()
    with pytest.raises(ValueError):
        _task("t.gone", _raises(ValueError("boom")), job_type="render")(job_id)
    job, _, _ = _read(factory, job_id, reel_id, cut_id)
    assert job.status == models.JobStatus.failed


def test_every_session_the_lifecycle_opens_is_closed(factory):
    job_id, *_ = _make(factory)
    opened = []

    def spy(*args, **kwargs):
        session = factory(*args, **kwargs)
        session.close = MagicMock(wraps=session.close)
        opened.append(session)
        return session

    with patch("worker.tasks.common.SessionLocal", spy):
        _task("t.close", lambda self, db, job, ctx: None)(job_id)
    assert opened and all(s.close.called for s in opened)


def test_the_retry_message_is_truncated_like_every_other_error(factory):
    job_id, reel_id, cut_id = _make(factory)
    task = _task("t.retrymsg", _raises(httpx.ConnectTimeout("y" * 5000)))
    with patch.object(task, "retry", side_effect=Retry()):
        with pytest.raises(Retry):
            task(job_id)
    job, *_ = _read(factory, job_id, reel_id, cut_id)
    assert len(job.error) <= 2000


def test_a_pre_claim_transient_error_uses_the_real_retry_count_for_backoff(factory):
    job_id, *_ = _make(factory)
    task = _task("t.preclaim_retry", lambda self, db, job, ctx: None)
    task.push_request(retries=1)
    try:
        with (
            patch("worker.tasks.common._advance", side_effect=sa_exc.OperationalError("S", {}, Exception("x"))),
            patch.object(task, "retry", side_effect=Retry()) as retry,
        ):
            with pytest.raises(Retry):
                task(job_id)
    finally:
        task.pop_request()
    assert retry.call_args.kwargs["countdown"] == 60


def test_backoff_keeps_doubling_when_a_task_has_a_bigger_retry_budget(factory):
    """30*2**retries, not 30*(retries+1): identical for retries 0 and 1, different from 2."""
    job_id, *_ = _make(factory)
    task = _task("t.backoff5", _raises(ConnectionError("x")), max_retries=5)
    task.push_request(retries=2)
    try:
        with patch.object(task, "retry", side_effect=Retry()) as retry:
            with pytest.raises(Retry):
                task(job_id)
    finally:
        task.pop_request()
    assert retry.call_args.kwargs["countdown"] == 120


def test_rollback_owner_swallows_an_invalid_transition(factory, monkeypatch):
    """The failure handler must never mask the real error, even if the state machine refuses the move."""
    from api.state import CUT_TRANSITIONS
    from worker.tasks.common import rollback_owner
    job_id, reel_id, cut_id = _make(factory, cut_status=models.CutStatus.rendering)
    monkeypatch.setitem(CUT_TRANSITIONS, "rendering", set())   # rendering -> failed is now illegal
    db = factory()
    rollback_owner(db, db.get(models.Job, job_id), "cut", {"rendering"})   # must not raise
    db.commit()
    assert factory().get(models.Cut, cut_id).status == models.CutStatus.rendering


def test_task_signature_is_what_celery_needs_and_wraps_is_undone():
    import inspect
    from worker.tasks.render import render_cut
    assert list(inspect.signature(render_cut.run).parameters) in (["job_id"], ["self", "job_id"])
    assert not hasattr(render_cut.run, "__wrapped__")


def test_the_engine_pings_connections_before_use():
    """A backend killed server-side (failover, idle timeout) must be replaced, not fail the first query."""
    from api.db import engine
    assert engine.pool._pre_ping is True


# ── round-3 hardening ─────────────────────────────────────────────────────────

def test_error_text_is_linear_on_adversarial_input():
    """The redaction regex must not backtrack: 1 MB of repeated markers took minutes before."""
    started = time.monotonic()
    _error_text(ValueError("[parameters:" * 83_333))
    _error_text(ValueError("[parameters: x] " * 62_500))
    assert time.monotonic() - started < 1.0


def test_error_text_redacts_parameters_mid_line_and_when_unterminated():
    assert "SECRET" not in _error_text(ValueError("boom [parameters: ('SECRET',)] tail"))
    assert "SECRET" not in _error_text(ValueError("boom [parameters: ('SECRET'"))
    assert _error_text(ValueError("plain failure")) == "plain failure"


def test_error_text_survives_an_exception_whose_message_cannot_be_rendered():
    class Unprintable(Exception):
        def __str__(self):
            raise RuntimeError("no")
    assert "Unprintable" in _error_text(Unprintable())


def test_error_text_bounds_its_input_before_redacting():
    text = _error_text(ValueError("x" * 1_000_000))
    assert len(text) == 2000


def test_the_engine_hides_bound_parameters_from_error_text():
    from api.db import engine
    assert engine.hide_parameters is True


def test_a_db_error_at_the_claim_is_retried_even_for_a_task_that_never_retries(factory):
    """Nothing has run yet, so a retry is safe for enrich/publish too; otherwise the job would sit
    pending until the reaper's threshold, acked and forgotten."""
    job_id, reel_id, cut_id = _make(factory)
    task = _task("t.preclaim_zero", lambda self, db, job, ctx: None, max_retries=0)
    with (
        patch("worker.tasks.common._advance", side_effect=sa_exc.OperationalError("S", {}, Exception("x"))),
        patch.object(task, "retry", side_effect=Retry()) as retry,
    ):
        with pytest.raises(Retry):
            task(job_id)
    assert retry.call_args.kwargs["max_retries"] == 3
    assert _read(factory, job_id, reel_id, cut_id)[0].status == models.JobStatus.pending


def test_a_pre_claim_error_stops_retrying_after_the_pre_claim_budget(factory):
    job_id, *_ = _make(factory)
    task = _task("t.preclaim_exhausted", lambda self, db, job, ctx: None, max_retries=0)
    task.push_request(retries=3)
    try:
        with (
            patch("worker.tasks.common._advance", side_effect=sa_exc.OperationalError("S", {}, Exception("x"))),
            patch.object(task, "retry", side_effect=Retry()) as retry,
        ):
            with pytest.raises(sa_exc.OperationalError):
                task(job_id)
    finally:
        task.pop_request()
    retry.assert_not_called()


def test_an_owned_tasks_retry_keeps_the_tasks_own_budget(factory):
    job_id, *_ = _make(factory)
    task = _task("t.owned_budget", _raises(ConnectionError("x")), max_retries=2)
    with patch.object(task, "retry", side_effect=Retry()) as retry:
        with pytest.raises(Retry):
            task(job_id)
    assert retry.call_args.kwargs["max_retries"] == 2


def test_time_limits_give_celery_a_soft_limit_and_a_later_hard_limit():
    limits = time_limits(600)
    assert limits["soft_time_limit"] == 600
    assert limits["time_limit"] > 600


def test_max_runtime_is_required(factory):
    """A default would let a new task inherit a cap nobody chose."""
    with pytest.raises(TypeError):
        job_task("generate")


def test_lock_job_raises_jobloss_when_the_job_is_no_longer_running(factory):
    job_id, reel_id, cut_id = _make(factory, status=models.JobStatus.failed)
    db = factory()
    with pytest.raises(JobLost):
        lock_job(db, db.get(models.Job, job_id))


def test_lock_job_takes_the_row_without_committing(factory):
    job_id, reel_id, cut_id = _make(factory, status=models.JobStatus.running)
    db = factory()
    lock_job(db, db.get(models.Job, job_id))
    assert db.in_transaction(), "lock_job must leave the transaction open: the lock is held until the caller commits"


def test_enrich_locks_the_job_before_touching_the_reel():
    """The reaper locks job then reel; locking reel then job here would deadlock against it."""
    from worker.tasks.enrich_context import enrich_context
    order = []
    job, reel, db = MagicMock(), MagicMock(), MagicMock()
    job.id, job.reel_id, job.status, job.meta, job.attempts = 1, 10, models.JobStatus.pending, {"generation_path": "auto"}, 0
    reel.context, reel.enriched_context, reel.niche = "ctx", None, "x"
    db.get.side_effect = lambda model, _id: job if model is models.Job else reel
    with (
        patch("worker.tasks.common.SessionLocal", return_value=db),
        patch("worker.tasks.enrich_context.evaluate_context", return_value=(80, [])),
        patch("worker.tasks.enrich_context.get_enrichment_provider", return_value=MagicMock()),
        patch("engine.observability.record_stage"),
        patch("worker.tasks.enrich_context.generate_guide"),
        patch("worker.tasks.enrich_context.lock_job", side_effect=lambda *a: order.append("lock_job")),
        patch("worker.tasks.enrich_context.transition", side_effect=lambda *a: order.append("transition")),
    ):
        enrich_context(1)
    assert order == ["lock_job", "transition"]


@pytest.mark.parametrize("job_type, owner_before, owner_after", [
    (models.JobType.render, ("cut", models.CutStatus.rendering), ("cut", models.CutStatus.failed)),
    (models.JobType.publish, ("cut", models.CutStatus.publishing), ("cut", models.CutStatus.failed)),
    (models.JobType.enrich, ("reel", models.ReelStatus.enriching), ("reel", models.ReelStatus.failed)),
])
def test_fail_unenqueued_fails_the_job_and_frees_its_owner(factory, job_type, owner_before, owner_after):
    kwargs = {"cut_status": owner_before[1]} if owner_before[0] == "cut" else {"reel_status": owner_before[1]}
    job_id, reel_id, cut_id = _make(factory, job_type, **kwargs)
    db = factory()
    fail_unenqueued(db, job_id, job_type.value, ConnectionError("broker down"))
    job, reel, cut = _read(factory, job_id, reel_id, cut_id)
    assert job.status == models.JobStatus.failed and "could not enqueue" in job.error
    assert (cut.status if owner_after[0] == "cut" else reel.status) == owner_after[1]


def test_fail_unenqueued_leaves_a_job_a_worker_already_claimed_alone(factory):
    """If .delay() raised but the message did get through and a worker started, that worker owns it."""
    job_id, reel_id, cut_id = _make(factory, models.JobType.render, status=models.JobStatus.running,
                                    cut_status=models.CutStatus.rendering)
    db = factory()
    fail_unenqueued(db, job_id, models.JobType.render.value, ConnectionError("timeout after delivery"))
    job, _, cut = _read(factory, job_id, reel_id, cut_id)
    assert job.status == models.JobStatus.running
    assert cut.status == models.CutStatus.rendering


# ── round-4 hardening ─────────────────────────────────────────────────────────

def test_a_pre_claim_error_that_will_not_be_retried_fails_the_pending_job_and_frees_the_owner(factory):
    """No message comes back for it, so it would otherwise sit pending (owner in flight) for the reaper."""
    job_id, reel_id, cut_id = _make(factory, models.JobType.render, cut_status=models.CutStatus.rendering,
                                    reel_status=models.ReelStatus.guide_ready)
    task = _task("t.preclaim_fail", lambda self, db, job, ctx: None, job_type="render", max_retries=0)
    calls = {"n": 0}
    from worker.tasks import common
    real = common._advance

    def fail_only_the_claim(*args, **kwargs):
        calls["n"] += 1
        if calls["n"] == 1:
            raise ValueError("schema not migrated")        # non-transient, before the claim
        return real(*args, **kwargs)

    with patch("worker.tasks.common._advance", side_effect=fail_only_the_claim), \
            patch.object(task, "retry", side_effect=Retry()) as retry:
        with pytest.raises(ValueError, match="schema not migrated"):
            task(job_id)
    retry.assert_not_called()
    job, _, cut = _read(factory, job_id, reel_id, cut_id)
    assert job.status == models.JobStatus.failed and "could not start" in job.error
    assert cut.status == models.CutStatus.failed


def test_pre_claim_retries_that_are_used_up_fail_the_pending_job(factory):
    job_id, reel_id, cut_id = _make(factory)
    task = _task("t.preclaim_used_up", lambda self, db, job, ctx: None, max_retries=0)
    task.push_request(retries=3)
    from worker.tasks import common
    real, calls = common._advance, {"n": 0}

    def flaky(*args, **kwargs):
        calls["n"] += 1
        if calls["n"] == 1:
            raise sa_exc.OperationalError("S", {}, Exception("still down"))
        return real(*args, **kwargs)

    try:
        with patch("worker.tasks.common._advance", side_effect=flaky):
            with pytest.raises(sa_exc.OperationalError):
                task(job_id)
    finally:
        task.pop_request()
    assert _read(factory, job_id, reel_id, cut_id)[0].status == models.JobStatus.failed


def test_a_pre_claim_failure_leaves_a_job_a_sibling_already_claimed_alone(factory):
    job_id, reel_id, cut_id = _make(factory)
    from worker.tasks import common
    real, calls = common._advance, {"n": 0}

    def sibling_claims_then_error(*args, **kwargs):
        calls["n"] += 1
        if calls["n"] == 1:
            _set_job(factory, job_id, status=models.JobStatus.running)
            raise ValueError("boom")
        return real(*args, **kwargs)

    task = _task("t.preclaim_sibling", lambda self, db, job, ctx: None)
    with patch("worker.tasks.common._advance", side_effect=sibling_claims_then_error):
        with pytest.raises(ValueError):
            task(job_id)
    job, reel, _ = _read(factory, job_id, reel_id, cut_id)
    assert job.status == models.JobStatus.running
    assert reel.status == models.ReelStatus.generating


def test_the_soft_time_limit_is_reported_as_a_timeout_not_as_an_opaque_exception_name(factory):
    from celery.exceptions import SoftTimeLimitExceeded
    job_id, reel_id, cut_id = _make(factory)
    task = _task("t.soft", _raises(SoftTimeLimitExceeded()), max_runtime_s=90)
    with patch.object(task, "retry", side_effect=Retry()) as retry:
        with pytest.raises(SoftTimeLimitExceeded):
            task(job_id)
    retry.assert_not_called()
    job, reel, _ = _read(factory, job_id, reel_id, cut_id)
    assert job.status == models.JobStatus.failed
    assert "90 s runtime limit" in job.error
    assert reel.status == models.ReelStatus.failed


def test_an_exception_with_no_message_still_leaves_an_error_the_ui_will_show():
    """The status templates show the error and the Retry button only when job.error is set;
    httpx.ReadTimeout('') stringifies to ''."""
    assert _error_text(httpx.ReadTimeout("")) == "ReadTimeout (no message)"
    assert _error_text(TimeoutError()) == "TimeoutError (no message)"
    assert _error_text(ValueError("   ")) == "ValueError (no message)"


def test_error_text_redacts_database_row_detail_lines():
    """psycopg2 puts the offending row (which can hold a token) in the exception text; hide_parameters
    does not cover it."""
    leaked = ("null value in column \"token_blob\" of relation \"credentials\" violates not-null constraint\n"
              "DETAIL:  Failing row contains (54, youtube, null, ya29.SECRET-TOKEN, null)\n"
              "CONTEXT:  SQL statement \"INSERT ...\"")
    text = _error_text(ValueError(leaked))
    assert "SECRET-TOKEN" not in text
    assert "violates not-null constraint" in text
    text = _error_text(ValueError("duplicate key\nDETAIL:  Key (email)=(a@b.c) already exists."))
    assert "a@b.c" not in text


def test_fail_unenqueued_starts_from_a_clean_transaction(factory):
    """The router's transaction may have been killed by idle_in_transaction_session_timeout while the enqueue
    was failing slowly; it must not be the first thing fail_unenqueued touches."""
    job_id, reel_id, cut_id = _make(factory, models.JobType.render, cut_status=models.CutStatus.rendering,
                                    reel_status=models.ReelStatus.guide_ready)
    db = factory()
    db.get(models.Cut, cut_id).caption = "unflushed edit from a dead transaction"
    fail_unenqueued(db, job_id, models.JobType.render.value, ConnectionError("broker down"))
    assert _read(factory, job_id, reel_id, cut_id)[2].caption is None
    assert _read(factory, job_id, reel_id, cut_id)[0].status == models.JobStatus.failed


# ── round-5 hardening ──────────────────────────────────────────────────────────

def test_fail_interrupted_recovers_when_its_own_connection_is_dead(factory):
    """A server-side kill can land on the very connection this is trying to use to record the
    failure; db.rollback() itself then raises. It must retry on a fresh session, not silently no-op."""
    from worker.tasks.common import _fail_interrupted

    job_id, reel_id, cut_id = _make(factory, status=models.JobStatus.running)
    db = factory()

    class Dead:
        def rollback(self):
            raise sa_exc.OperationalError("ROLLBACK", {}, Exception("server closed the connection"))

    with patch.object(db, "rollback", Dead().rollback):
        _fail_interrupted(db, job_id, SystemExit(1), "reel", "generating",
                          claim=_claim_for(factory, job_id))
    job2, reel2, _ = _read(factory, job_id, reel_id, cut_id)
    assert job2.status == models.JobStatus.failed
    assert "shut down" in job2.error
    assert reel2.status == models.ReelStatus.failed


def test_fail_rejected_retry_recovers_when_its_own_connection_is_dead(factory):
    from worker.tasks.common import _fail_rejected_retry

    job_id, reel_id, cut_id = _make(factory)
    db = factory()

    class Dead:
        def rollback(self):
            raise sa_exc.OperationalError("ROLLBACK", {}, Exception("gone"))

    with patch.object(db, "rollback", Dead().rollback):
        _fail_rejected_retry(db, job_id, ConnectionError("broker down"), "reel", "generating", claim=None)
    job, reel, _ = _read(factory, job_id, reel_id, cut_id)
    assert job.status == models.JobStatus.failed
    assert reel.status == models.ReelStatus.failed


def test_fail_unenqueued_recovers_when_its_own_connection_is_dead(factory):
    from worker.tasks.common import fail_unenqueued

    job_id, reel_id, cut_id = _make(factory)
    db = factory()

    class Dead:
        def rollback(self):
            raise sa_exc.OperationalError("ROLLBACK", {}, Exception("gone"))

    with patch.object(db, "rollback", Dead().rollback):
        fail_unenqueued(db, job_id, models.JobType.generate.value, ConnectionError("broker down"))
    job2, reel2, _ = _read(factory, job_id, reel_id, cut_id)
    assert job2.status == models.JobStatus.failed
    assert reel2.status == models.ReelStatus.failed


def test_finalize_or_reconnect_also_retries_on_interface_error(factory):
    """The dead-connection retry catches (OperationalError, InterfaceError) as a tuple; every other
    test in this file only exercises OperationalError, so nothing kills a mutation that narrows the
    except clause to OperationalError alone. InterfaceError is psycopg2's own "connection already
    closed" signal and is just as real a dead-connection case."""
    from worker.tasks.common import _fail_interrupted

    job_id, reel_id, cut_id = _make(factory, status=models.JobStatus.running)
    db = factory()

    class Dead:
        def rollback(self):
            raise sa_exc.InterfaceError("ROLLBACK", {}, Exception("connection already closed"))

    with patch.object(db, "rollback", Dead().rollback):
        _fail_interrupted(db, job_id, SystemExit(1), "reel", "generating",
                          claim=_claim_for(factory, job_id))
    job2, reel2, _ = _read(factory, job_id, reel_id, cut_id)
    assert job2.status == models.JobStatus.failed
    assert reel2.status == models.ReelStatus.failed


def test_finalize_or_reconnect_closes_the_fresh_session_it_opens(factory):
    """The fresh session opened for the retry attempt must always be closed, success or failure,
    or a dead-connection recovery leaks a connection every time it fires."""
    from worker.tasks import common as common_module
    from worker.tasks.common import _fail_interrupted

    job_id, reel_id, cut_id = _make(factory, status=models.JobStatus.running)
    db = factory()
    opened = []

    real_session_local = common_module.SessionLocal

    def spying_session_local(*args, **kwargs):
        session = real_session_local(*args, **kwargs)
        session.close = MagicMock(wraps=session.close)
        opened.append(session)
        return session

    class Dead:
        def rollback(self):
            raise sa_exc.OperationalError("ROLLBACK", {}, Exception("gone"))

    with patch.object(db, "rollback", Dead().rollback), \
         patch("worker.tasks.common.SessionLocal", spying_session_local):
        _fail_interrupted(db, job_id, SystemExit(1), "reel", "generating",
                          claim=_claim_for(factory, job_id))

    assert len(opened) == 1, "must open exactly one fresh session for the retry"
    opened[0].close.assert_called_once()
    job2, reel2, _ = _read(factory, job_id, reel_id, cut_id)
    assert job2.status == models.JobStatus.failed
    assert reel2.status == models.ReelStatus.failed


def test_finalize_or_reconnect_closes_the_fresh_session_even_when_its_own_attempt_fails(factory):
    """The success case above can't tell `try: attempt(fresh) finally: fresh.close()` apart from
    unguarded `attempt(fresh); fresh.close()` -- both look identical when the fresh attempt
    succeeds. Make the fresh session's own write fail too, so only the finally block closes it."""
    from worker.tasks import common as common_module
    from worker.tasks.common import _finalize_or_reconnect

    job_id, *_ = _make(factory)
    db = factory()
    opened = []

    real_session_local = common_module.SessionLocal

    def spying_session_local(*args, **kwargs):
        session = real_session_local(*args, **kwargs)
        session.close = MagicMock(wraps=session.close)
        opened.append(session)
        return session

    class Dead:
        def rollback(self):
            raise sa_exc.OperationalError("ROLLBACK", {}, Exception("gone"))

    def write(session, jid):
        raise ValueError("a real bug in write, not a connection error")

    with patch.object(db, "rollback", Dead().rollback), \
         patch("worker.tasks.common.SessionLocal", spying_session_local):
        with pytest.raises(ValueError, match="a real bug"):
            _finalize_or_reconnect(db, job_id, write)

    assert len(opened) == 1
    opened[0].close.assert_called_once()


def test_a_non_connection_error_in_a_failure_recorder_is_not_retried_on_a_fresh_session(factory):
    """Only OperationalError/InterfaceError (a dead connection) triggers the fresh-session retry; a
    real bug in the write itself must not be silently retried and hidden."""
    from worker.tasks.common import _finalize_or_reconnect

    job_id, *_ = _make(factory)
    db = factory()
    calls = []

    def boom(session, jid):
        calls.append(1)
        raise ValueError("real bug")

    with pytest.raises(ValueError, match="real bug"):
        _finalize_or_reconnect(db, job_id, boom)
    assert len(calls) == 1, "must not retry a non-connection error on a fresh session"


def test_after_commit_shutdown_runs_the_cleanup_hook_and_rolls_back_the_owner(factory):
    """A SystemExit during after_commit (e.g. a shutdown mid-.delay()) must not skip cleanup: the
    body already ran (committed=True), so only after_commit_failed can undo what it left half-done."""
    job_id, reel_id, cut_id = _make(factory, models.JobType.enrich, reel_status=models.ReelStatus.generating)
    cleaned = []

    def after_commit(result):
        raise SystemExit(1)

    def after_commit_failed(db, job, result):
        from worker.tasks.common import rollback_owner as _rb
        cleaned.append((job.id, result))
        _rb(db, job, "reel", {"generating"})

    task = _task("t.after_shutdown", lambda self, db, job, ctx: 9, job_type="enrich",
                 after_commit=after_commit, after_commit_failed=after_commit_failed)
    with pytest.raises(SystemExit):
        task(job_id)
    assert cleaned == [(job_id, 9)]
    job, reel, _ = _read(factory, job_id, reel_id, cut_id)
    assert job.status == models.JobStatus.failed
    assert reel.status == models.ReelStatus.failed


def test_a_failing_cleanup_hook_does_not_discard_the_shutdown_failure_stamp(factory):
    """Same hazard as the plain-Exception path, on the SystemExit branch: if the hook's own raise
    is not caught separately from the final db.commit(), the fail-stamp _fail_job_keep_owner just
    wrote is discarded and the job is left looking `done` forever."""
    job_id, reel_id, cut_id = _make(factory, models.JobType.enrich, reel_status=models.ReelStatus.generating)

    def after_commit(result):
        raise SystemExit("shutdown mid-flight")

    def after_commit_failed(db, job, result):
        raise RuntimeError("cleanup blew up")

    task = _task("t.after_shutdown_hook_fail", lambda self, db, job, ctx: 9, job_type="enrich",
                 after_commit=after_commit, after_commit_failed=after_commit_failed)
    with pytest.raises(SystemExit):
        task(job_id)
    job, _, _ = _read(factory, job_id, reel_id, cut_id)
    assert job.status == models.JobStatus.failed
    assert "shutdown mid-flight" in job.error


def test_after_commit_exception_still_uses_the_one_cleanup_path_not_both(factory):
    """A plain Exception from after_commit must run the cleanup exactly once (via the outer except
    Exception branch), not also through the new BaseException handler around the after_commit call."""
    job_id, *_ = _make(factory, models.JobType.enrich, reel_status=models.ReelStatus.generating)
    calls = []

    def after_commit_failed(db, job, result):
        calls.append(1)

    task = _task("t.after_once", lambda self, db, job, ctx: None, job_type="enrich",
                 after_commit=MagicMock(side_effect=ConnectionError("broker down")),
                 after_commit_failed=after_commit_failed)
    with pytest.raises(ConnectionError):
        task(job_id)
    assert calls == [1]


def test_a_refused_retry_fails_an_unclaimed_job_not_just_a_claimed_one(factory):
    """Round 5: the sibling branch in _settle_failure fails an unclaimed, unretriable job at once with
    the same 'no message is coming back' reasoning; a refused retry message deserves the same
    treatment whether or not this run ever claimed the job."""
    job_id, reel_id, cut_id = _make(factory)
    task = _task("t.reject_unclaimed", _raises(ConnectionError("blip")))
    from worker.tasks import common
    real_advance, calls = common._advance, {"n": 0}

    def fail_only_the_claim(*a, **k):
        calls["n"] += 1
        if calls["n"] == 1:
            raise sa_exc.OperationalError("S", {}, Exception("x"))
        return real_advance(*a, **k)

    with (
        patch("worker.tasks.common._advance", side_effect=fail_only_the_claim),
        patch.object(task, "retry", side_effect=Reject(ConnectionError("broker down"), requeue=False)),
    ):
        with pytest.raises(Reject):
            task(job_id)
    job, reel, _ = _read(factory, job_id, reel_id, cut_id)
    assert job.status == models.JobStatus.failed
    assert reel.status == models.ReelStatus.failed


def test_error_text_redacts_a_multi_line_wrapped_database_detail_block():
    """libpq wraps a long 'Failing row contains (...)' DETAIL onto a second physical line; redacting
    only to the end of the first line (a [^\\n]* bound) leaks the wrapped continuation, which can
    itself hold other column values from the same row."""
    leaked = ("null value violates not-null constraint\n"
              "DETAIL:  Failing row contains (1, youtube, ya29.PREFIX_TOKEN\n"
              "ya29.SECRET_CONTINUATION_LINE, null).")
    text = _error_text(ValueError(leaked))
    assert "SECRET_CONTINUATION_LINE" not in text
    assert "PREFIX_TOKEN" not in text
    assert "violates not-null constraint" in text


# ── fencing token (reaper-resume design) ─────────────────────────────────────
# Once the reaper can resume a `running`-stale job (worker/tasks/maintenance.py), `status`
# alone stops proving a run still owns its row: a stale heartbeat can mean a genuinely dead
# process, or a live one whose heartbeat thread hit a transient DB blip while the body kept
# working. Job.claim_token (bumped on every pending->running claim) is the structural fix —
# see CLAUDE.md's Key conventions entry and docs/specs/2026-09-reaper-resume-killed-jobs-
# system-design.md §2 for the full reasoning, including the two round-two gaps below.

def test_a_claim_bumps_claim_token_and_later_calls_in_the_same_run_use_it(factory):
    job_id, reel_id, cut_id = _make(factory)
    initial = factory().get(models.Job, job_id).claim_token
    seen = {}

    def body(self, db, job, ctx):
        seen["token_in_body"] = job.claim_token
        heartbeat(db, job, 50)   # would raise JobLost if it used the wrong token
        lock_job(db, job)        # ditto
        db.commit()

    _task("t.claim_bump", body)(job_id)

    assert seen["token_in_body"] == initial + 1
    job, *_ = _read(factory, job_id, reel_id, cut_id)
    assert job.claim_token == initial + 1


def test_a_resumed_while_still_alive_zombie_is_fenced_at_heartbeat(factory):
    """THE CORE REGRESSION this whole design revision exists for: simulate a reaper resume +
    second claim landing (bumping claim_token) while the original run is still alive. The
    zombie's own heartbeat() must raise JobLost even though `status` alone still reads
    'running' throughout — and its uncommitted mutation up to that point must be discarded.

    Mutation-tested: temporarily removing the `claim_token` predicate from _advance() (or making
    heartbeat() write through a token-less `claim=None`) makes this test fail — confirmed by
    hand during implementation, per this file's own convention.
    """
    job_id, reel_id, cut_id = _make(factory)
    seen = {}

    def zombie_body(self, db, job, ctx):
        seen["token"] = job.claim_token
        seen["resumed_token"] = _bump_claim_token(factory, job_id)   # a fresher claim lands
        db.get(models.Reel, reel_id).status = models.ReelStatus.guide_ready   # uncommitted
        heartbeat(db, job, 77)   # must raise: the token this run captured is now stale

    with pytest.raises(JobLost):
        _task("t.zombie_heartbeat", zombie_body)(job_id)

    job, reel, _ = _read(factory, job_id, reel_id, cut_id)
    assert job.status == models.JobStatus.running, "the resumed run's row, untouched by the zombie"
    assert job.claim_token == seen["resumed_token"]
    assert reel.status == models.ReelStatus.generating, "the zombie's uncommitted mutation is discarded"


def test_a_resumed_while_still_alive_zombie_is_fenced_at_lock_job(factory):
    """Same core regression as above, at the second of the three checkpoints: lock_job()."""
    job_id, reel_id, cut_id = _make(factory)
    seen = {}

    def zombie_body(self, db, job, ctx):
        seen["token"] = job.claim_token
        seen["resumed_token"] = _bump_claim_token(factory, job_id)
        db.get(models.Reel, reel_id).status = models.ReelStatus.guide_ready   # uncommitted
        lock_job(db, job)   # must raise: the token this run captured is now stale

    with pytest.raises(JobLost):
        _task("t.zombie_lock_job", zombie_body)(job_id)

    job, reel, _ = _read(factory, job_id, reel_id, cut_id)
    assert job.status == models.JobStatus.running
    assert job.claim_token == seen["resumed_token"]
    assert reel.status == models.ReelStatus.generating, "the zombie's uncommitted mutation is discarded"


def test_a_resumed_while_still_alive_zombie_is_fenced_at_the_done_stamp(factory):
    """Same core regression, at the third checkpoint: the done-stamp CAS job_task itself runs
    after the body returns normally (no exception raised — the zombie never happened to hit a
    heartbeat()/lock_job() call before finishing) must still fail to match, discarding the
    zombie's uncommitted mutation and leaving the resumed run's row exactly as the fresher
    claim left it — job_task's own pre-existing 'reaped (or superseded) mid-run' log line."""
    job_id, reel_id, cut_id = _make(factory)
    seen = {}

    def zombie_body(self, db, job, ctx):
        seen["token"] = job.claim_token
        seen["resumed_token"] = _bump_claim_token(factory, job_id)
        db.get(models.Reel, reel_id).status = models.ReelStatus.guide_ready   # uncommitted
        # returns normally: no heartbeat()/lock_job() call happens to fire before completion

    _task("t.zombie_done_stamp", zombie_body)(job_id)   # must not raise: the CAS just no-ops

    job, reel, _ = _read(factory, job_id, reel_id, cut_id)
    assert job.status == models.JobStatus.running, "the resumed run's row, untouched by the zombie"
    assert job.claim_token == seen["resumed_token"], "the zombie's done-stamp CAS must not match"
    assert reel.status == models.ReelStatus.generating, "the zombie's 'successful' mutation is discarded"


def test_round_two_gap_1_retry_reset_cas_does_not_clobber_a_resumed_run(factory):
    """Round-two gap #1 (retriable branch): a zombie reaching _settle_failure's retry-reset CAS
    after a fresher claim has landed must not bounce the RESUMED run's row back to `pending` —
    that would let the zombie schedule a THIRD concurrent execution via its own self.retry().
    Mutation-tested by temporarily making this CAS call in _settle_failure token-less
    (`claim=None`) and confirming this test fails."""
    job_id, reel_id, cut_id = _make(factory)
    seen = {}

    def zombie_body(self, db, job, ctx):
        seen["token"] = job.claim_token
        seen["resumed_token"] = _bump_claim_token(factory, job_id)
        raise ConnectionError("blip")   # transient: would normally reset status to pending + retry

    task = _task("t.zombie_retry_reset", zombie_body)
    with patch.object(task, "retry", side_effect=Retry()) as retry:
        with pytest.raises(ConnectionError):
            task(job_id)

    retry.assert_not_called()
    job, *_ = _read(factory, job_id, reel_id, cut_id)
    assert job.status == models.JobStatus.running, (
        "the zombie's retry-reset CAS must not bounce the RESUMED run's row back to pending"
    )
    assert job.claim_token == seen["resumed_token"]


def test_round_two_gap_1_fail_cas_does_not_clobber_a_resumed_run(factory):
    """Round-two gap #1 (non-retriable branch, via _fail_job): a zombie reaching the fail-CAS
    after a fresher claim has landed must not flip the RESUMED run's row to `failed` and roll
    its owner back — worse than the retriable case, since the resumed run may still be
    legitimately working (or have already succeeded) and would have its result silently
    discarded for no reason. Mutation-tested by temporarily passing `claim=None` in
    _fail_job's forwarded _advance() call (or in _settle_failure's call to _fail_job) and
    confirming this test fails."""
    job_id, reel_id, cut_id = _make(factory)
    seen = {}

    def zombie_body(self, db, job, ctx):
        seen["token"] = job.claim_token
        seen["resumed_token"] = _bump_claim_token(factory, job_id)
        raise ValueError("deterministic boom")   # non-transient: would normally fail-CAS to failed

    task = _task("t.zombie_fail_cas", zombie_body)
    with patch.object(task, "retry", side_effect=Retry()) as retry:
        with pytest.raises(ValueError):
            task(job_id)

    retry.assert_not_called()
    job, reel, _ = _read(factory, job_id, reel_id, cut_id)
    assert job.status == models.JobStatus.running, (
        "the zombie's fail-CAS must not flip the RESUMED run's row to failed out from under it"
    )
    assert job.claim_token == seen["resumed_token"]
    assert reel.status == models.ReelStatus.generating, (
        "the resumed run's owner must not be rolled back by the superseded zombie"
    )


def test_round_two_gap_2_heartbeat_loop_does_not_advance_a_superseded_runs_row(file_factory):
    """Round-two gap #2: _heartbeat_loop's own independent, periodic _advance() call (a third,
    separate CAS site from the heartbeat() function above, on its own freshly-opened session)
    must not keep proving a RESUMED run's row alive once its captured claim_token goes stale —
    otherwise a superseded zombie's orphaned thread masks real staleness detection for up to the
    task's full max_runtime_s. Mutation-tested by temporarily making _heartbeat_loop's own write
    token-less (`claim=None` in place of `claim.advance`) and confirming this test fails."""
    job_id, *_ = _make(file_factory)
    seen = {}

    def body(self, db, job, ctx):
        seen["token"] = job.claim_token
        seen["before"] = file_factory().get(models.Job, job_id).heartbeat_at
        _bump_claim_token(file_factory, job_id)   # a fresher claim lands underneath this run
        time.sleep(0.5)   # long enough for >=1 heartbeat_loop tick at the patched interval
        seen["after"] = file_factory().get(models.Job, job_id).heartbeat_at

    with patch("worker.tasks.common.SessionLocal", file_factory), \
            patch("worker.tasks.common.HEARTBEAT_INTERVAL_S", 0.1):
        _task("t.superseded_beat", body)(job_id)

    assert seen["after"] == seen["before"], (
        "a superseded background thread's own _advance() call must not advance heartbeat_at "
        "once its captured claim_token is stale"
    )


def test_a_seventh_gap_shutdown_signal_does_not_clobber_a_resumed_run(factory):
    """A seventh checkpoint, missed by both design-stage reviews and the first implementation
    pass, found only when an independent reviewer read _fail_interrupted (the SystemExit/
    KeyboardInterrupt shutdown path) against the actual merged code: it is reachable by a zombie
    exactly like _settle_failure's retry-reset/fail-CAS calls are (always owned=True — job_task's
    run() only ever invokes it `if owned and not committed`), and its _fail_job call had no token
    at all. A zombie hit by a graceful shutdown signal (SIGTERM before a hard time limit's
    SIGKILL, or a worker restart — a real, catchable-in-Python event this codebase already treats
    as first-class, not the SIGKILL case this whole design is about) after a fresher claim has
    landed would flip the RESUMED run's row to failed and roll its owner back on its way out,
    identical in kind to round-two gap #1's fail-CAS. Mutation-tested by temporarily passing
    `claim=None` instead of `claim=claim` in _fail_interrupted's forwarded _fail_job call and
    confirming this test fails."""
    job_id, reel_id, cut_id = _make(factory)
    seen = {}

    def zombie_body(self, db, job, ctx):
        seen["token"] = job.claim_token
        seen["resumed_token"] = _bump_claim_token(factory, job_id)
        raise SystemExit("shutdown hits the zombie after it was superseded")

    with pytest.raises(SystemExit):
        _task("t.zombie_shutdown", zombie_body)(job_id)

    job, reel, _ = _read(factory, job_id, reel_id, cut_id)
    assert job.status == models.JobStatus.running, (
        "the zombie's shutdown-triggered fail must not flip the RESUMED run's row to failed"
    )
    assert job.claim_token == seen["resumed_token"]
    assert reel.status == models.ReelStatus.generating, (
        "the resumed run's owner must not be rolled back by the superseded zombie's shutdown path"
    )


def test_fail_rejected_retry_cas_does_not_clobber_a_fresher_runs_own_pending_reset(factory):
    """An eighth gap, found by a Concurrency Specialist review pass: _fail_rejected_retry's CAS
    (reached when this run's own retriable failure resets the row to `pending` under its own
    claim_token, and self.retry() then comes back Reject because the broker is down) filtered
    only on status, not token. Status alone cannot tell two different 'pending' rows apart: a
    second worker can claim the now-pending row (bump token, running), hit its own transient
    failure, and reset it back to pending again under ITS OWN token, all before this run's
    self.retry() call returns. Without a token check, this run's stale _fail_rejected_retry CAS
    would still match on status=pending and incorrectly flip that fresher run's row to failed,
    clobbering its error message and rolling its owner back. Mutation-tested by temporarily
    passing `claim=None` in _fail_rejected_retry's forwarded _fail_job call (or passing
    `claim=None` at its call site in job_task's run()) and confirming this test fails."""
    job_id, reel_id, cut_id = _make(factory)
    fresher = {}

    def reject_after_a_fresher_run_also_reset_to_pending(*a, **k):
        db = factory()
        db.query(models.Job).filter(models.Job.id == job_id).update(
            {"claim_token": models.Job.claim_token + 1, "status": models.JobStatus.pending,
             "error": "a fresher run's own transient retry-reset"},
            synchronize_session=False,
        )
        db.commit()
        fresher["token"] = db.get(models.Job, job_id).claim_token
        db.close()
        raise Reject(ConnectionError("broker down"), requeue=False)

    task = _task("t.reject_race", _raises(ConnectionError("blip")))
    with patch.object(task, "retry", side_effect=reject_after_a_fresher_run_also_reset_to_pending):
        with pytest.raises(Reject):
            task(job_id)

    job, reel, _ = _read(factory, job_id, reel_id, cut_id)
    assert job.status == models.JobStatus.pending, (
        "the stale _fail_rejected_retry CAS must not flip the fresher run's pending row to failed"
    )
    assert job.claim_token == fresher["token"]
    assert job.error == "a fresher run's own transient retry-reset", (
        "the fresher run's own error message must survive the stale _fail_rejected_retry CAS"
    )
    assert reel.status == models.ReelStatus.generating, (
        "the fresher run's owner must not be rolled back by the stale _fail_rejected_retry CAS"
    )


def test_heartbeat_uses_the_pinned_run_token_not_the_live_attribute_after_a_rollback(factory):
    """A ninth gap, found by a Concurrency Specialist review pass: heartbeat()/lock_job() read
    job.claim_token -- a mapped ORM column attribute -- not the plain local `claim_token` this
    run captured once at its own claim. That's only safe for the FIRST call in a run: any earlier
    db.rollback() on this session (e.g. record_stage()'s own swallowed-commit-failure rollback,
    which sits between heartbeat() calls in every resumable task body) unconditionally expires
    the whole identity map, so the next read of job.claim_token triggers a fresh SELECT and hands
    back whatever the row holds *now* -- a fresher, superseding claim, if a reaper resume + a
    second worker landed in the meantime. A zombie's own heartbeat() would then "prove" the
    RESUMED run's row alive instead of raising JobLost, defeating fencing entirely. Fixed by
    pinning job._claim (a plain, unmapped instance attribute -- Session.expire()/
    rollback() only expire MAPPED attributes, so it survives every rollback for the rest of this
    run) once in job_task's run(), and reading that instead. Mutation-tested by temporarily
    reverting heartbeat()'s token lookup to plain `job.claim_token` and confirming this test fails
    (no JobLost raised -- the zombie's heartbeat wrongly succeeds)."""
    job_id, reel_id, cut_id = _make(factory)
    seen = {}

    def zombie_body(self, db, job, ctx):
        db.query(models.Job).filter(models.Job.id == job_id).first()   # opens a transaction
        db.rollback()   # simulates record_stage()'s swallowed-commit-failure rollback: expires
                         # the identity map, including job.claim_token, with no exception raised
        seen["resumed_token"] = _bump_claim_token(factory, job_id)   # a fresher claim lands
        heartbeat(db, job, 50)   # must still raise: the PINNED token, not the (now silently
                                 # resynced, if read live) job.claim_token attribute

    with pytest.raises(JobLost):
        _task("t.pinned_token_survives_rollback", zombie_body)(job_id)

    job, *_ = _read(factory, job_id, reel_id, cut_id)
    assert job.claim_token == seen["resumed_token"], (
        "the zombie's fenced heartbeat() must not have advanced the RESUMED run's row"
    )


def test_heartbeat_never_reloads_the_mapped_claim_token_column_when_the_pin_is_present(factory):
    """A review pass on the fix above caught a second, subtler bug in its first version:
    `getattr(job, "_claim", Claim.for_loaded_job(job))` still evaluates `job.claim_token` as the
    default argument every single call -- Python always eagerly evaluates a function call's
    arguments, including a discarded default -- so it silently reopened the exact identity-map
    round trip (and DB-availability dependency) the pin exists to remove. Fixed with a genuine
    `if`/`else` via `hasattr`, which only probes for `_claim` and never touches
    `job.claim_token` when it's present. Verified here by counting SQLAlchemy's `refresh` event,
    which fires exactly when an expired mapped attribute is reloaded from the database: expire
    `claim_token` mid-body, then confirm heartbeat() triggers zero refreshes of it."""
    job_id, reel_id, cut_id = _make(factory)
    refreshed_attrs: list = []

    def on_refresh(target, context, attrs):
        if target.id == job_id:
            refreshed_attrs.append(attrs)

    def body(self, db, job, ctx):
        db.expire(job, ["claim_token"])   # force a fresh SELECT on next access to this column
        event.listen(models.Job, "refresh", on_refresh)
        try:
            heartbeat(db, job, 50)
        finally:
            event.remove(models.Job, "refresh", on_refresh)

    _task("t.no_claim_token_reload", body)(job_id)

    assert refreshed_attrs == [], (
        "heartbeat() must not reload the expired claim_token column -- "
        f"got refresh events: {refreshed_attrs}"
    )
