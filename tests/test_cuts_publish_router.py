"""Tests for POST /api/cuts/{id}/publish and GET /api/cuts/{id}/publish-status."""
from datetime import datetime, timedelta, timezone
from unittest.mock import patch

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker
from sqlalchemy.pool import StaticPool

from api import models
from api.db import get_db
from api.main import app
from api.routers.cuts import active_job_for_cut, latest_failed_job_for_cut


# htmx sends this on every request it makes; the app answers JSON rather than an HTML error page.
_HX = {"HX-Request": "true"}


@pytest.fixture()
def client():
    engine = create_engine(
        "sqlite:///:memory:",
        connect_args={"check_same_thread": False},
        poolclass=StaticPool,
    )
    models.Base.metadata.create_all(engine)
    TestingSessionLocal = sessionmaker(autocommit=False, autoflush=False, bind=engine)

    def _override_get_db():
        db = TestingSessionLocal()
        try:
            yield db
        finally:
            db.close()

    app.dependency_overrides[get_db] = _override_get_db
    with TestClient(app) as c:
        c._session_factory = TestingSessionLocal
        yield c
    app.dependency_overrides.clear()


#: The statuses a cut can only be in because someone pressed Approve. The fixture stamps
#: `approved_at` for them so it builds states the system can actually reach — `failed` is left to
#: each test, because whether that cut was ever approved is the entire question.
_APPROVED_STATES = {
    models.CutStatus.approved, models.CutStatus.scheduled,
    models.CutStatus.publishing, models.CutStatus.published,
}


def _make_cut(session_factory, status, video_path="/data/videos/1/youtube_shorts.mp4",
              approved=None):
    db = session_factory()
    try:
        reel = models.Reel(context="x", status=models.ReelStatus.guide_ready)
        db.add(reel)
        db.flush()
        was_approved = status in _APPROVED_STATES if approved is None else approved
        cut = models.Cut(
            reel_id=reel.id, platform=models.CutPlatform.youtube_shorts,
            status=status, video_path=video_path,
            approved_at=datetime(2026, 1, 1, tzinfo=timezone.utc) if was_approved else None,
        )
        db.add(cut)
        db.commit()
        return cut.id
    finally:
        db.close()


def test_the_card_route_returns_the_whole_editable_card(client):
    """render_status.html swaps itself into `#render-section-{id}`, so a finished render left the card
    around it as the pre-render DOM — no caption field, no hashtag field, no hook variants, no
    thumbnail picker. It pulls the whole card down through this route instead.

    The cut needs a guide: `editable` requires one, since there is nothing to edit without it."""
    cut_id = _make_cut(client._session_factory, models.CutStatus.in_review)
    db = client._session_factory()
    try:
        db.get(models.Cut, cut_id).guide = {
            "platform": "youtube_shorts",
            "beats": [{"index": 0, "type": "hook", "vo_script": "one", "visual_direction": "a shot",
                       "on_screen_text": ["one"], "duration_s": 3.0}],
        }
        db.commit()
    finally:
        db.close()
    resp = client.get(f"/api/cuts/{cut_id}/card")
    assert resp.status_code == 200
    assert f'id="cut-card-{cut_id}"' in resp.text
    assert "Save changes" in resp.text          # the edit form really is in there
    assert client.get("/api/cuts/999999/card").status_code == 404


def test_the_finished_render_fragment_asks_for_the_card(client):
    cut_id = _make_cut(client._session_factory, models.CutStatus.in_review)
    job_id = _make_job(client._session_factory, cut_id, status=models.JobStatus.done, progress=100)
    html = client.get(f"/api/cuts/{cut_id}/render-status", params={"job_id": job_id}).text
    assert f'hx-get="/api/cuts/{cut_id}/card"' in html


def _reel_of(client, cut_id):
    db = client._session_factory()
    try:
        return db.get(models.Cut, cut_id).reel_id
    finally:
        db.close()


def test_a_cut_that_was_never_approved_cannot_be_published(client):
    """THE invariant: nothing reaches a platform without a person approving it.

    The hole this closes: a cut renders, sits in `in_review`, is re-rendered, and the RE-RENDER
    fails. It lands in `failed` still holding the first render's video_path, with fingerprints that
    still match it — and `trigger_publish` used to promote any `failed` cut straight to `approved`,
    so "Retry publish" shipped a video nobody had ever approved."""
    cut_id = _make_cut(client._session_factory, models.CutStatus.failed, approved=False)

    resp = client.post(f"/api/cuts/{cut_id}/publish", headers=_HX)
    assert resp.status_code == 409
    assert "not been approved" in resp.json()["detail"]

    db = client._session_factory()
    try:
        assert db.get(models.Cut, cut_id).status == models.CutStatus.failed, "it must not advance"
    finally:
        db.close()

    # And the card does not offer the button in the first place.
    html = client.get(f"/api/reels/{_reel_of(client, cut_id)}").text
    assert f'hx-post="/api/cuts/{cut_id}/publish"' not in html
    assert "has not been approved" in html, "and it says why, rather than just hiding the button"


def test_approving_stamps_the_approval_and_a_re_render_withdraws_it(client):
    """`status` cannot carry this on its own: `failed` is reached both by a failed publish (approved)
    and by a failed re-render (maybe never approved)."""
    cut_id = _guide_cut(client, models.CutStatus.in_review)

    assert client.post(f"/api/cuts/{cut_id}/approve").status_code == 200
    db = client._session_factory()
    try:
        assert db.get(models.Cut, cut_id).approved_at is not None
    finally:
        db.close()

    # Back to review withdraws it...
    assert client.post(f"/api/cuts/{cut_id}/unapprove").status_code == 200
    db = client._session_factory()
    try:
        assert db.get(models.Cut, cut_id).approved_at is None
    finally:
        db.close()

    # ...and so does a re-render, because it replaces the video the approval was given for.
    assert client.post(f"/api/cuts/{cut_id}/approve").status_code == 200
    db = client._session_factory()
    try:
        db.get(models.Cut, cut_id).status = models.CutStatus.in_review
        db.commit()
    finally:
        db.close()
    with patch("api.routers.cuts.render_cut"):
        assert client.post(f"/api/cuts/{cut_id}/render").status_code == 200
    db = client._session_factory()
    try:
        assert db.get(models.Cut, cut_id).approved_at is None
    finally:
        db.close()


def test_publish_requires_a_rendered_video(client):
    cut_id = _make_cut(client._session_factory, models.CutStatus.approved, video_path=None)
    resp = client.post(f"/api/cuts/{cut_id}/publish")
    assert resp.status_code == 422


def test_publish_rejects_wrong_status(client):
    cut_id = _make_cut(client._session_factory, models.CutStatus.in_review)
    resp = client.post(f"/api/cuts/{cut_id}/publish")
    assert resp.status_code == 409


def test_publish_rejects_already_publishing(client):
    cut_id = _make_cut(client._session_factory, models.CutStatus.publishing)
    resp = client.post(f"/api/cuts/{cut_id}/publish")
    assert resp.status_code == 409


def _two_cut_reel(factory, *, second_status=models.CutStatus.in_review):
    db = factory()
    try:
        reel = models.Reel(context="x", status=models.ReelStatus.guide_ready)
        db.add(reel)
        db.flush()
        first = models.Cut(reel_id=reel.id, platform=models.CutPlatform.youtube_shorts,
                           status=models.CutStatus.in_review, guide=dict(_MULTILINE_GUIDE),
                           caption="The good caption", hashtags=["keep"])
        second = models.Cut(reel_id=reel.id, platform=models.CutPlatform.instagram_reels,
                            status=second_status, guide={"platform": "instagram_reels", "beats": []},
                            caption="stale", hashtags=["old"])
        db.add_all([first, second])
        db.commit()
        return first.id, second.id
    finally:
        db.close()


def test_copy_guide_overwrites_the_reels_other_editable_cuts(client):
    """Each platform has its own copy, so one typo was two or three identical edits by hand — and an
    operator who fixed only the first shipped platforms that disagree."""
    first_id, second_id = _two_cut_reel(client._session_factory)

    assert client.post(f"/api/cuts/{first_id}/copy-guide").status_code == 200

    db = client._session_factory()
    try:
        src, dst = db.get(models.Cut, first_id), db.get(models.Cut, second_id)
        assert dst.caption == "The good caption" and dst.hashtags == ["keep"]
        assert dst.guide["beats"] == src.guide["beats"]
        # The one field that really is per-platform must not be copied over.
        assert dst.guide["platform"] == "instagram_reels"
        assert src.guide["platform"] == _MULTILINE_GUIDE.get("platform", src.guide["platform"])
    finally:
        db.close()


def test_copy_guide_leaves_an_already_approved_cut_alone(client):
    """Rewriting a cut the operator has already signed off, underneath them, would be worse than the
    duplication this fixes."""
    first_id, second_id = _two_cut_reel(client._session_factory,
                                       second_status=models.CutStatus.published)
    assert client.post(f"/api/cuts/{first_id}/copy-guide").status_code == 200
    db = client._session_factory()
    try:
        assert db.get(models.Cut, second_id).caption == "stale"
    finally:
        db.close()


def test_copy_guide_is_refused_outside_review_and_without_a_script(client):
    cut_id = _make_cut(client._session_factory, models.CutStatus.approved)
    assert client.post(f"/api/cuts/{cut_id}/copy-guide", headers=_HX).status_code == 409
    bare = _make_cut(client._session_factory, models.CutStatus.in_review)   # no guide
    resp = client.post(f"/api/cuts/{bare}/copy-guide", headers=_HX)
    assert resp.status_code == 409 and "no script" in resp.json()["detail"]
    assert client.post("/api/cuts/999999/copy-guide", headers=_HX).status_code == 404


def test_an_approved_cut_can_go_back_to_review(client):
    """Approving was a one-way door: no edge back, no endpoint, so a typo noticed one click too late
    meant publishing a cut you knew was wrong or abandoning it."""
    cut_id = _make_cut(client._session_factory, models.CutStatus.approved)

    html = client.get(f"/api/reels/{_reel_of(client, cut_id)}").text
    assert f'hx-post="/api/cuts/{cut_id}/unapprove"' in html

    assert client.post(f"/api/cuts/{cut_id}/unapprove").status_code == 200
    db = client._session_factory()
    try:
        assert db.get(models.Cut, cut_id).status == models.CutStatus.in_review
    finally:
        db.close()


def test_a_posted_cut_cannot_go_back_to_review(client):
    """Past a live post, editing does not correct it — it produces a different video from it."""
    cut_id = _make_cut(client._session_factory, models.CutStatus.approved)
    db = client._session_factory()
    try:
        db.get(models.Cut, cut_id).platform_post_id = "yt-live"
        db.commit()
    finally:
        db.close()

    resp = client.post(f"/api/cuts/{cut_id}/unapprove", headers=_HX)
    assert resp.status_code == 409 and "already posted" in resp.json()["detail"]
    db = client._session_factory()
    try:
        assert db.get(models.Cut, cut_id).status == models.CutStatus.approved
    finally:
        db.close()


def test_unapprove_is_refused_from_any_other_status(client):
    for status in (models.CutStatus.in_review, models.CutStatus.published, models.CutStatus.failed):
        cut_id = _make_cut(client._session_factory, status)
        assert client.post(f"/api/cuts/{cut_id}/unapprove", headers=_HX).status_code == 409, status
    assert client.post("/api/cuts/999999/unapprove", headers=_HX).status_code == 404


def test_publish_from_approved_enqueues_job(client):
    cut_id = _make_cut(client._session_factory, models.CutStatus.approved)
    with patch("api.routers.cuts.publish_cut") as mock_task:
        resp = client.post(f"/api/cuts/{cut_id}/publish")
    assert resp.status_code == 200
    mock_task.delay.assert_called_once()

    db = client._session_factory()
    cut = db.get(models.Cut, cut_id)
    assert cut.status.value == "publishing"
    db.close()


def test_publish_retries_from_failed_via_approved(client):
    """A publish failure retries straight from 'approved', no re-render needed."""
    cut_id = _make_cut(client._session_factory, models.CutStatus.failed, approved=True)
    with patch("api.routers.cuts.publish_cut") as mock_task:
        resp = client.post(f"/api/cuts/{cut_id}/publish")
    assert resp.status_code == 200
    mock_task.delay.assert_called_once()

    db = client._session_factory()
    cut = db.get(models.Cut, cut_id)
    assert cut.status.value == "publishing"
    db.close()


def test_publish_status_fragment_404_for_missing_job(client):
    cut_id = _make_cut(client._session_factory, models.CutStatus.publishing)
    resp = client.get(f"/api/cuts/{cut_id}/publish-status", params={"job_id": 999999})
    assert resp.status_code == 404


def _make_job(session_factory, cut_id, *, status, error=None, progress=0):
    db = session_factory()
    try:
        cut = db.get(models.Cut, cut_id)
        job = models.Job(
            type=models.JobType.publish, reel_id=cut.reel_id, cut_id=cut_id,
            status=status, error=error, progress=progress,
        )
        db.add(job)
        db.commit()
        return job.id
    finally:
        db.close()


def test_publish_status_mid_retry_backoff_has_no_broken_retry_button(client):
    """A transient failure resets job.status to "pending" (not "failed") while it
    retries automatically. The fragment must not offer a "Retry publish" button in
    that window — cut.status is still "publishing", so clicking it would 409 and,
    since htmx doesn't swap on a non-2xx response, silently do nothing.
    """
    cut_id = _make_cut(client._session_factory, models.CutStatus.publishing)
    job_id = _make_job(
        client._session_factory, cut_id,
        status=models.JobStatus.pending,
        error="transient failure, retry 1: network down",
    )
    resp = client.get(f"/api/cuts/{cut_id}/publish-status", params={"job_id": job_id})
    assert resp.status_code == 200
    assert "Retry publish" not in resp.text
    assert "retrying automatically" in resp.text.lower()


def test_publish_status_terminal_failure_shows_retry_button(client):
    cut_id = _make_cut(client._session_factory, models.CutStatus.publishing)
    job_id = _make_job(
        client._session_factory, cut_id,
        status=models.JobStatus.failed,
        error="No connected youtube account",
    )
    resp = client.get(f"/api/cuts/{cut_id}/publish-status", params={"job_id": job_id})
    assert resp.status_code == 200
    assert "Retry publish" in resp.text
    assert "No connected youtube account" in resp.text


# ── re-rendering a cut that is already posted ────────────────────────────────

def _post_it(session_factory, cut_id, post_id="yt-live"):
    db = session_factory()
    try:
        cut = db.get(models.Cut, cut_id)
        cut.platform_post_id = post_id
        cut.guide = {"beats": []}          # truthy: trigger_render checks for a guide first
        db.commit()
        return cut.reel_id
    finally:
        db.close()


def test_render_refuses_a_cut_that_is_already_posted(client):
    """The video is live. A re-render would leave the cut pointing at that post while a later publish
    'finalizes' against it without uploading the new render."""
    cut_id = _make_cut(client._session_factory, models.CutStatus.failed)
    _post_it(client._session_factory, cut_id)
    with patch("api.routers.cuts.render_cut") as mock_task:
        resp = client.post(f"/api/cuts/{cut_id}/render", headers=_HX)
    assert resp.status_code == 409
    assert "posted" in resp.json()["detail"].lower()
    mock_task.delay.assert_not_called()
    db = client._session_factory()
    assert db.get(models.Cut, cut_id).status == models.CutStatus.failed, "the refusal must not move the cut"


def test_render_still_works_for_a_failed_cut_that_was_never_posted(client):
    cut_id = _make_cut(client._session_factory, models.CutStatus.failed)
    db = client._session_factory()
    db.get(models.Cut, cut_id).guide = {"beats": []}
    db.commit()
    with patch("api.routers.cuts.render_cut") as mock_task:
        resp = client.post(f"/api/cuts/{cut_id}/render")
    assert resp.status_code == 200
    mock_task.delay.assert_called_once()


def test_failed_posted_cut_offers_publish_but_not_render(client):
    cut_id = _make_cut(client._session_factory, models.CutStatus.failed)
    reel_id = _post_it(client._session_factory, cut_id)
    html = client.get(f"/api/reels/{reel_id}").text
    assert "Retry publish" in html
    assert "Retry render" not in html
    assert "will not upload again" in html


def test_failed_unposted_cut_still_offers_both_retries(client):
    cut_id = _make_cut(client._session_factory, models.CutStatus.failed, approved=True)
    db = client._session_factory()
    reel_id = db.get(models.Cut, cut_id).reel_id
    db.close()
    html = client.get(f"/api/reels/{reel_id}").text
    assert "Retry render" in html and "Retry publish" in html


# ── enqueue failures and double clicks ───────────────────────────────────────

def _guide_cut(client, status):
    cut_id = _make_cut(client._session_factory, status)
    db = client._session_factory()
    db.get(models.Cut, cut_id).guide = {"beats": []}
    db.commit()
    db.close()
    return cut_id


def test_render_that_cannot_be_enqueued_fails_fast_and_frees_the_cut(client):
    """Otherwise the cut sits in `rendering`, answering every retry with 409, until the reaper decides
    the message was lost (hours)."""
    cut_id = _guide_cut(client, models.CutStatus.draft)
    with patch("api.routers.cuts.render_cut") as mock_task:
        mock_task.delay.side_effect = ConnectionError("broker down")
        resp = client.post(f"/api/cuts/{cut_id}/render", headers=_HX)
    assert resp.status_code == 503
    assert resp.json()["detail"] == "Could not queue the render — try again"
    db = client._session_factory()
    assert db.get(models.Cut, cut_id).status == models.CutStatus.failed
    job = db.query(models.Job).filter(models.Job.cut_id == cut_id).one()
    assert job.status == models.JobStatus.failed and "could not enqueue" in job.error
    with patch("api.routers.cuts.render_cut"):
        assert client.post(f"/api/cuts/{cut_id}/render").status_code == 200   # and it can be retried


def test_publish_that_cannot_be_enqueued_fails_fast_and_frees_the_cut(client):
    cut_id = _make_cut(client._session_factory, models.CutStatus.approved)
    with patch("api.routers.cuts.publish_cut") as mock_task:
        mock_task.delay.side_effect = ConnectionError("broker down")
        resp = client.post(f"/api/cuts/{cut_id}/publish", headers=_HX)
    assert resp.status_code == 503
    assert resp.json()["detail"] == "Could not queue the publish — try again"
    db = client._session_factory()
    assert db.get(models.Cut, cut_id).status == models.CutStatus.failed
    assert db.query(models.Job).filter(models.Job.cut_id == cut_id).one().status == models.JobStatus.failed


def test_the_trigger_routes_lock_the_cut_row_so_a_double_click_serialises(client):
    """Retry render + Retry publish (or a double click) must not both pass the status guards."""
    from sqlalchemy.orm import Session
    cut_id = _guide_cut(client, models.CutStatus.draft)
    seen = []
    real_get = Session.get

    def spy(self, entity, ident, **kwargs):
        if entity is models.Cut:
            seen.append(kwargs.get("with_for_update"))
        return real_get(self, entity, ident, **kwargs)

    with patch.object(Session, "get", spy), patch("api.routers.cuts.render_cut"):
        client.post(f"/api/cuts/{cut_id}/render")
    assert seen and seen[0] is True

    publish_id = _make_cut(client._session_factory, models.CutStatus.approved)
    seen.clear()
    with patch.object(Session, "get", spy), patch("api.routers.cuts.publish_cut"):
        client.post(f"/api/cuts/{publish_id}/publish")
    assert seen and seen[0] is True


def test_failed_unposted_cut_warns_to_check_the_platform_before_retrying(client):
    """max_retries=0 only turns an automatic double post into a manual one unless the operator knows."""
    cut_id = _make_cut(client._session_factory, models.CutStatus.failed, approved=True)
    db = client._session_factory()
    reel_id = db.get(models.Cut, cut_id).reel_id
    db.close()
    html = client.get(f"/api/reels/{reel_id}").text
    assert "open the platform and check" in html
    assert "retrying would post it a second time" in html


def _assert_committed_before_enqueue(client, trigger, patch_target):
    """Shared shape for the "no transaction open across .delay()" regression test: the job row must
    already be visible to a worker and the router's own session must hold no transaction at the moment
    .delay() runs (a slow broker failure would otherwise outlive an idle-in-transaction timeout).

    A mocked .delay() can't observe transaction state through a second connection: the commit already
    made the row visible regardless of what runs after it. The regression this guards (db.refresh()
    called BEFORE .delay(), which opens a read transaction that then sits open across the broker call)
    only shows up by inspecting the router's own session at the moment .delay() runs.
    """
    from api.db import get_db
    from api.main import app

    sessions = []
    real_override = app.dependency_overrides[get_db]

    def tracking_override():
        gen = real_override()
        db = next(gen)
        sessions.append(db)
        try:
            yield db
        finally:
            try:
                next(gen)
            except StopIteration:
                pass

    seen = {}

    def delay(job_id):
        assert isinstance(job_id, int)
        seen["in_transaction_during_delay"] = sessions[-1].in_transaction()
        other = client._session_factory()
        job = other.get(models.Job, job_id)
        seen["visible"] = job is not None and job.status == models.JobStatus.pending
        other.close()

    app.dependency_overrides[get_db] = tracking_override
    try:
        with patch(patch_target) as mock_task:
            mock_task.delay.side_effect = delay
            resp = trigger()
    finally:
        app.dependency_overrides[get_db] = real_override
    assert resp.status_code == 200, resp.text
    assert seen["visible"] is True
    assert seen["in_transaction_during_delay"] is False


def test_render_status_fragment_offers_a_retry_button_on_failure(client):
    """render_status.html's polling fragment showed only the badge and error text on failure, with no
    way to retry short of a full page reload -- unlike publish_status.html, which already had one."""
    cut_id = _make_cut(client._session_factory, models.CutStatus.failed, video_path=None)
    db = client._session_factory()
    job = models.Job(type=models.JobType.render, reel_id=db.get(models.Cut, cut_id).reel_id,
                     cut_id=cut_id, status=models.JobStatus.failed, error="ffmpeg exit 1")
    db.add(job)
    db.commit()
    job_id = job.id
    db.close()

    resp = client.get(f"/api/cuts/{cut_id}/render-status", params={"job_id": job_id})
    assert resp.status_code == 200
    assert "ffmpeg exit 1" in resp.text
    assert f'hx-post="/api/cuts/{cut_id}/render"' in resp.text
    assert "Retry render" in resp.text


def test_the_render_job_is_committed_before_it_is_enqueued(client):
    cut_id = _guide_cut(client, models.CutStatus.draft)
    _assert_committed_before_enqueue(
        client, lambda: client.post(f"/api/cuts/{cut_id}/render"), "api.routers.cuts.render_cut")


def test_the_publish_job_is_committed_before_it_is_enqueued(client):
    cut_id = _make_cut(client._session_factory, models.CutStatus.approved)
    _assert_committed_before_enqueue(
        client, lambda: client.post(f"/api/cuts/{cut_id}/publish"), "api.routers.cuts.publish_cut")


def test_approve_and_edit_lock_the_cut_row_like_the_trigger_routes(client):
    """An approve racing a render otherwise lets the render do its paid work and then fail its final transition."""
    from sqlalchemy.orm import Session
    cut_id = _make_cut(client._session_factory, models.CutStatus.in_review)
    seen = []
    real_get = Session.get

    def spy(self, entity, ident, **kwargs):
        if entity is models.Cut:
            seen.append(kwargs.get("with_for_update"))
        return real_get(self, entity, ident, **kwargs)

    with patch.object(Session, "get", spy):
        client.post(f"/api/cuts/{cut_id}/approve")
    assert seen and seen[0] is True

    seen.clear()
    editable = _make_cut(client._session_factory, models.CutStatus.in_review)
    with patch.object(Session, "get", spy):
        client.patch(f"/api/cuts/{editable}", data={"caption": "new"})
    assert seen and seen[0] is True


def test_update_cut_reads_the_body_before_taking_the_row_lock(client):
    """The lock must be taken AFTER the body is read: a slow or stalled client would otherwise hold the
    row lock (and a pool connection) for as long as its body trickles in, starving every other request
    waiting on that lock -- not just requests for this cut."""
    from sqlalchemy.orm import Session
    from starlette.requests import Request

    cut_id = _make_cut(client._session_factory, models.CutStatus.in_review)
    order = []
    real_get = Session.get
    real_form = Request.form

    def get_spy(self, entity, ident, **kwargs):
        if entity is models.Cut and kwargs.get("with_for_update"):
            order.append("lock")
        return real_get(self, entity, ident, **kwargs)

    async def form_spy(self, *a, **k):
        order.append("form")
        return await real_form(self, *a, **k)

    with patch.object(Session, "get", get_spy), patch.object(Request, "form", form_spy):
        resp = client.patch(f"/api/cuts/{cut_id}", data={"caption": "new"})
    assert resp.status_code == 200
    assert order == ["form", "lock"]


def _make_cut_with_guide(session_factory, guide):
    db = session_factory()
    try:
        reel = models.Reel(context="x", status=models.ReelStatus.guide_ready)
        db.add(reel)
        db.flush()
        cut = models.Cut(
            reel_id=reel.id, platform=models.CutPlatform.youtube_shorts,
            status=models.CutStatus.in_review, video_path="/data/videos/1/youtube_shorts.mp4",
            guide=guide,
        )
        db.add(cut)
        db.commit()
        return cut.id
    finally:
        db.close()


_MULTILINE_GUIDE = {
    "platform": "youtube_shorts", "target_length_s": 30.0,
    "beats": [
        {"index": 0, "type": "hook", "duration_s": 3.0, "visual_direction": "crowd",
         "on_screen_text": ["He stopped three.", "Then another one."],
         "vo_script": "He stopped three.\nThen another one. Nobody expected it."},
    ],
    "caption": "A caption", "hashtags": ["a", "b", "c", "d", "e"],
}


def test_update_cut_untouched_beat_fields_do_not_change_the_guide_or_its_fingerprint(client):
    """Regression test for a real false-positive found by review: cut_card.html's edit
    form resubmits EVERY beat field on every "Save changes" click, whether or not the
    operator actually touched it, and a browser always re-encodes a <textarea>'s newlines
    as CRLF on submit. Before this fix, a caption-only edit (or any edit that leaves a
    multi-line vo_script textarea untouched) still rewrote cut.guide's vo_script with LF
    replaced by CRLF, changing render_output.compute_guide_fingerprint()'s output for a render that
    never actually went stale -- see docs/specs/2026-09-stale-video-on-failed-rerender-
    system-design.md."""
    from engine.render.render_output import compute_guide_fingerprint

    cut_id = _make_cut_with_guide(client._session_factory, _MULTILINE_GUIDE)
    fingerprint_before = compute_guide_fingerprint(_MULTILINE_GUIDE)

    resp = client.patch(f"/api/cuts/{cut_id}", data={
        "caption": "An updated caption",
        # The full beat-editing form, resubmitted verbatim (untouched) -- note the CRLF,
        # matching what a real browser sends for a <textarea> regardless of whether its
        # content was edited.
        "beat_0_duration_s": "3.0",
        "beat_0_visual_direction": "crowd",
        "beat_0_vo_script": "He stopped three.\r\nThen another one. Nobody expected it.",
        "beat_0_on_screen_text": "He stopped three.\r\nThen another one.",
    })
    assert resp.status_code == 200

    db = client._session_factory()
    try:
        cut = db.get(models.Cut, cut_id)
        assert cut.caption == "An updated caption"  # the actual edit did apply
        assert cut.guide == _MULTILINE_GUIDE  # but the untouched guide is byte-for-byte unchanged
        assert compute_guide_fingerprint(cut.guide) == fingerprint_before
    finally:
        db.close()


def test_update_cut_clears_a_caption_hashtags_and_a_visual_direction_the_operator_emptied(client):
    """Emptying a field used to be read as "not submitted": `if form.get("caption", "").strip()`.
    The operator deleted a bad caption, got a 200 and a re-rendered card with the OLD caption back,
    which looks exactly like the app discarding the edit. visual_direction mattered most -- it drives
    the footage search and there was no way to blank a wrong one. vo_script and on_screen_text always
    tested membership, so two identical-looking fields behaved differently."""
    cut_id = _make_cut_with_guide(client._session_factory, _MULTILINE_GUIDE)
    db = client._session_factory()
    try:
        cut = db.get(models.Cut, cut_id)
        cut.caption = "A caption to delete"
        cut.hashtags = ["keep", "me"]
        db.commit()
    finally:
        db.close()

    resp = client.patch(f"/api/cuts/{cut_id}", data={
        "caption": "",
        "hashtags_raw": "",
        "beat_0_duration_s": "3.0",
        "beat_0_visual_direction": "",
        "beat_0_vo_script": "He stopped three.\r\nThen another one. Nobody expected it.",
        "beat_0_on_screen_text": "He stopped three.\r\nThen another one.",
    })
    assert resp.status_code == 200

    db = client._session_factory()
    try:
        cut = db.get(models.Cut, cut_id)
        assert cut.caption == ""
        assert cut.hashtags == []
        assert cut.guide["beats"][0]["visual_direction"] == ""
        # The untouched vo_script is still not treated as an edit.
        assert cut.guide["beats"][0]["vo_script"] == _MULTILINE_GUIDE["beats"][0]["vo_script"]
    finally:
        db.close()


def test_update_cut_still_writes_through_a_genuine_vo_script_edit(client):
    """The other half of the regression guard above: a REAL content change must still be
    written and must still change the fingerprint -- the fix must not make update_cut
    silently drop real edits while chasing the false-positive above."""
    from engine.render.render_output import compute_guide_fingerprint

    cut_id = _make_cut_with_guide(client._session_factory, _MULTILINE_GUIDE)
    fingerprint_before = compute_guide_fingerprint(_MULTILINE_GUIDE)

    resp = client.patch(f"/api/cuts/{cut_id}", data={
        "beat_0_duration_s": "3.0",
        "beat_0_visual_direction": "crowd",
        "beat_0_vo_script": "He stopped three.\r\nThen a FOURTH. Nobody expected it.",
        "beat_0_on_screen_text": "He stopped three.\r\nThen a FOURTH.",
    })
    assert resp.status_code == 200

    db = client._session_factory()
    try:
        cut = db.get(models.Cut, cut_id)
        assert "FOURTH" in cut.guide["beats"][0]["vo_script"]
        assert compute_guide_fingerprint(cut.guide) != fingerprint_before
    finally:
        db.close()


def test_update_cut_a_stored_value_with_pre_existing_whitespace_is_not_changed_by_an_untouched_save(client):
    """Second review round found the first fix (normalizing only the SUBMITTED value
    before comparing) was incomplete: `worker/tasks/generate.py` stores an LLM's
    `visual_direction` raw, with no `.strip()` -- so a beat whose stored value already
    carried incidental trailing whitespace (a realistic, unremarkable LLM output
    quirk, not an edited value) still "changed" on every untouched save, since the
    submitted form value always comes back through `.strip()` while the stored
    comparison target didn't. Fails closed (only over-blocks publish, never bypasses
    the gate) but is still a real, fixable false positive -- normalizing BOTH sides
    before comparing closes it fully."""
    from engine.render.render_output import compute_guide_fingerprint

    guide_with_untrimmed_visual_direction = {
        **_MULTILINE_GUIDE,
        "beats": [{**_MULTILINE_GUIDE["beats"][0], "visual_direction": "crowd "}],
    }
    cut_id = _make_cut_with_guide(client._session_factory, guide_with_untrimmed_visual_direction)
    fingerprint_before = compute_guide_fingerprint(guide_with_untrimmed_visual_direction)

    # The rendered edit form always shows the .strip()-free stored value, so a browser
    # resubmitting it untouched sends exactly "crowd " back -- but browsers themselves
    # don't add trailing whitespace, so what actually comes back is the value AS
    # DISPLAYED, unchanged by the round-trip. Simulate that faithfully here.
    resp = client.patch(f"/api/cuts/{cut_id}", data={
        "caption": "An updated caption",
        "beat_0_duration_s": "3.0",
        "beat_0_visual_direction": "crowd ",
        "beat_0_vo_script": "He stopped three.\r\nThen another one. Nobody expected it.",
        "beat_0_on_screen_text": "He stopped three.\r\nThen another one.",
    })
    assert resp.status_code == 200

    db = client._session_factory()
    try:
        cut = db.get(models.Cut, cut_id)
        assert cut.guide == guide_with_untrimmed_visual_direction  # byte-for-byte unchanged
        assert compute_guide_fingerprint(cut.guide) == fingerprint_before
    finally:
        db.close()


def test_a_failed_request_is_reported_to_the_operator_not_swallowed_by_htmx(client):
    """htmx does not swap 4xx/5xx responses, so without a handler the 503 for an unqueueable job
    looks like nothing happened."""
    assert client.get("/static/htmx-errors.js").status_code == 200
    assert "htmx:responseError" in client.get("/static/htmx-errors.js").text
    assert "/static/htmx-errors.js" in client.get("/").text
    cut_id = _make_cut(client._session_factory, models.CutStatus.failed)
    reel_id = client._session_factory().get(models.Cut, cut_id).reel_id
    assert "/static/htmx-errors.js" in client.get(f"/api/reels/{reel_id}").text


# ── active_job_for_cut() — the lookup behind the render/publish live-status fix ──

@pytest.fixture()
def db_session():
    engine = create_engine(
        "sqlite:///:memory:",
        connect_args={"check_same_thread": False},
        poolclass=StaticPool,
    )
    models.Base.metadata.create_all(engine)
    db = sessionmaker(bind=engine)()
    yield db
    db.close()


def _cut(db, status):
    reel = models.Reel(context="x", status=models.ReelStatus.guide_ready)
    db.add(reel)
    db.flush()
    cut = models.Cut(reel_id=reel.id, platform=models.CutPlatform.youtube_shorts, status=status)
    db.add(cut)
    db.flush()
    return cut


def test_active_job_for_cut_is_none_for_a_status_that_has_no_in_flight_job(db_session):
    cut = _cut(db_session, models.CutStatus.in_review)
    db_session.commit()
    assert active_job_for_cut(db_session, cut) is None


def test_active_job_for_cut_finds_the_pending_render_job(db_session):
    cut = _cut(db_session, models.CutStatus.rendering)
    job = models.Job(
        type=models.JobType.render, reel_id=cut.reel_id, cut_id=cut.id,
        status=models.JobStatus.pending, progress=0,
    )
    db_session.add(job)
    db_session.commit()

    found = active_job_for_cut(db_session, cut)
    assert found is not None
    assert found.id == job.id


def test_active_job_for_cut_ignores_a_done_job_and_falls_back_to_none(db_session):
    """A completed/stale Job row for this cut must not be mistaken for a live one --
    only pending/running rows count, matching the docstring's "not expected in normal
    operation" fallback."""
    cut = _cut(db_session, models.CutStatus.rendering)
    old_job = models.Job(
        type=models.JobType.render, reel_id=cut.reel_id, cut_id=cut.id,
        status=models.JobStatus.done, progress=100,
    )
    db_session.add(old_job)
    db_session.commit()

    assert active_job_for_cut(db_session, cut) is None


def test_active_job_for_cut_matches_job_type_to_cut_status(db_session):
    """A publishing cut must be matched against a publish Job, not a render Job, even
    when a NON-terminal render Job row also exists for the same cut. Deliberately gives
    the render Job a live (pending) status, not done/failed -- a done render Job would
    already be excluded by the status filter alone, making the assertion pass without
    the Job.type filter actually doing anything (caught in review: the first draft of
    this test used a done render Job, which the status filter alone excludes).

    The render Job's created_at is also pinned STRICTLY LATER than the publish Job's,
    so order_by(created_at.desc()).first() alone -- with the type filter removed --
    would pick the render Job, not coincidentally pick the right one by insertion-order
    timestamp ties (caught in review round 2: an earlier version of this fix let both
    rows get the same default created_at instant, which happened to still return the
    right row even with the type filter mutated out, silently passing for the wrong
    reason)."""
    cut = _cut(db_session, models.CutStatus.publishing)
    now = datetime.now(timezone.utc)
    publish_job = models.Job(
        type=models.JobType.publish, reel_id=cut.reel_id, cut_id=cut.id,
        status=models.JobStatus.running, progress=40, created_at=now,
    )
    live_render_job = models.Job(
        type=models.JobType.render, reel_id=cut.reel_id, cut_id=cut.id,
        status=models.JobStatus.pending, progress=0, created_at=now + timedelta(seconds=5),
    )
    db_session.add_all([publish_job, live_render_job])
    db_session.commit()

    found = active_job_for_cut(db_session, cut)
    assert found is not None
    assert found.id == publish_job.id


# ── latest_failed_job_for_cut() — surfaces job.error on a "failed" cut card ──

def test_latest_failed_job_for_cut_is_none_for_a_status_that_is_not_failed(db_session):
    cut = _cut(db_session, models.CutStatus.rendering)
    db_session.commit()
    assert latest_failed_job_for_cut(db_session, cut) is None


def test_latest_failed_job_for_cut_falls_back_to_none_without_a_matching_row(db_session):
    """Defensive branch, not expected in normal operation -- same caveat as
    active_job_for_cut()'s own fallback."""
    cut = _cut(db_session, models.CutStatus.failed)
    db_session.commit()
    assert latest_failed_job_for_cut(db_session, cut) is None


def test_latest_failed_job_for_cut_finds_the_failed_render_job(db_session):
    cut = _cut(db_session, models.CutStatus.failed)
    job = models.Job(
        type=models.JobType.render, reel_id=cut.reel_id, cut_id=cut.id,
        status=models.JobStatus.failed, error="ffmpeg exited with code 234",
    )
    db_session.add(job)
    db_session.commit()

    found = latest_failed_job_for_cut(db_session, cut)
    assert found is not None
    assert found.id == job.id
    assert found.error == "ffmpeg exited with code 234"


def test_latest_failed_job_for_cut_is_type_agnostic_and_picks_the_most_recent(db_session):
    """Unlike active_job_for_cut(), this does NOT filter by Job.type -- a "failed" cut
    can be reached from either a failed render OR a failed publish (CUT_TRANSITIONS
    allows both retry paths), so the right row is whichever failed MOST RECENTLY,
    regardless of type. A cut that failed rendering, was retried, then failed
    publishing must surface the publish failure, not the earlier render one."""
    cut = _cut(db_session, models.CutStatus.failed)
    now = datetime.now(timezone.utc)
    older_render_failure = models.Job(
        type=models.JobType.render, reel_id=cut.reel_id, cut_id=cut.id,
        status=models.JobStatus.failed, error="ffmpeg exited with code 234",
        created_at=now,
    )
    newer_publish_failure = models.Job(
        type=models.JobType.publish, reel_id=cut.reel_id, cut_id=cut.id,
        status=models.JobStatus.failed, error="YouTube upload timed out",
        created_at=now + timedelta(seconds=5),
    )
    db_session.add_all([older_render_failure, newer_publish_failure])
    db_session.commit()

    found = latest_failed_job_for_cut(db_session, cut)
    assert found is not None
    assert found.id == newer_publish_failure.id
    assert found.error == "YouTube upload timed out"


def test_latest_failed_job_for_cut_ignores_a_non_terminal_job(db_session):
    """A pending/running Job for a "failed" cut would be unusual (the cut only enters
    "failed" via a Job's own failure path), but the query must still only ever match
    status==failed rows -- not accidentally surface an unrelated in-flight job's
    (empty) error as if it were the failure reason."""
    cut = _cut(db_session, models.CutStatus.failed)
    live_job = models.Job(
        type=models.JobType.render, reel_id=cut.reel_id, cut_id=cut.id,
        status=models.JobStatus.running, progress=10,
    )
    db_session.add(live_job)
    db_session.commit()

    assert latest_failed_job_for_cut(db_session, cut) is None


def _save_beat(client, before, **form):
    cut_id = _make_cut_with_guide(client._session_factory, {"platform": "youtube_shorts", "beats": [before]})
    data = {"beat_0_vo_script": before["vo_script"], "beat_0_on_screen_text": "\r\n".join(before["on_screen_text"])}
    assert client.patch(f"/api/cuts/{cut_id}", data=data | form).status_code == 200
    db = client._session_factory()
    try:
        return db.get(models.Cut, cut_id).guide["beats"][0]
    finally:
        db.close()


_OLD_BEAT = {"index": 0, "type": "body", "duration_s": 5, "visual_direction": "reef",
             "vo_script": "An octopus has two hearts.", "on_screen_text": ["An octopus has two hearts"]}


def test_changing_only_the_voice_text_does_not_keep_the_old_on_screen_text(client):
    """The form sends every field back, so the old on-screen lines arrive with the new voice text.
    They used to win: the video then showed the old words while the new ones were spoken."""
    beat = _save_beat(client, _OLD_BEAT, beat_0_vo_script="An octopus has three hearts.")
    assert beat["on_screen_text"] == ["An octopus has three hearts"]


def test_new_on_screen_lines_win_when_both_fields_were_changed(client):
    beat = _save_beat(client, _OLD_BEAT, beat_0_vo_script="An octopus has three hearts.",
                      beat_0_on_screen_text="3 HEARTS!")
    assert (beat["vo_script"], beat["on_screen_text"]) == ("An octopus has three hearts.", ["3 HEARTS!"])


def test_changing_only_the_on_screen_lines_keeps_the_voice_text(client):
    beat = _save_beat(client, _OLD_BEAT, beat_0_on_screen_text="2 HEARTS?")
    assert (beat["vo_script"], beat["on_screen_text"]) == (_OLD_BEAT["vo_script"], ["2 HEARTS?"])


def test_publish_status_done_pulls_the_whole_card_down(client):
    """A finished publish changes the status badge and reveals the engagement block, both of which
    live in cut_card.html OUTSIDE this fragment's own div. render_status.html has pulled the card
    down since the UI pass; this one did not, so a publish that completed left the card looking
    pre-publish until the operator reloaded the page."""
    cut_id = _make_cut(client._session_factory, models.CutStatus.published)
    job_id = _make_job(client._session_factory, cut_id, status=models.JobStatus.done, progress=100)
    resp = client.get(f"/api/cuts/{cut_id}/publish-status", params={"job_id": job_id})
    assert resp.status_code == 200
    assert f'hx-get="/api/cuts/{cut_id}/card"' in resp.text
    assert f'hx-target="#cut-card-{cut_id}"' in resp.text


def test_publish_status_while_running_does_not_pull_the_card_down(client):
    """Only the done branch. Pulling the card mid-upload would replace the polling fragment's own
    parent and stop the poll."""
    cut_id = _make_cut(client._session_factory, models.CutStatus.publishing)
    job_id = _make_job(client._session_factory, cut_id, status=models.JobStatus.running, progress=40)
    resp = client.get(f"/api/cuts/{cut_id}/publish-status", params={"job_id": job_id})
    assert resp.status_code == 200
    assert "/card" not in resp.text


def test_copy_guide_reaches_an_editable_sibling(client):
    """The object-identity half of this (each sibling getting its own `beats` list) is deliberately
    NOT asserted: a fresh session re-deserializes the JSON, so the sharing a shallow copy produced
    was never observable through the route. A test that appeared to pin it passed against the
    shallow copy too — see the comment at the copy site."""
    db = client._session_factory()
    try:
        reel = models.Reel(context="c", status=models.ReelStatus.guide_ready)
        db.add(reel)
        db.flush()
        beat = {"index": 0, "type": "hook", "vo_script": "one", "visual_direction": "a shot",
                "on_screen_text": ["one"], "duration_s": 3.0}
        guide = {"platform": "youtube_shorts", "beats": [beat]}
        source = models.Cut(reel_id=reel.id, platform=models.CutPlatform.youtube_shorts,
                            target_length_s=30, status=models.CutStatus.in_review,
                            guide=guide, caption="cap", hashtags=[])
        sibling = models.Cut(reel_id=reel.id, platform=models.CutPlatform.instagram_reels,
                             target_length_s=30, status=models.CutStatus.in_review,
                             guide={"platform": "instagram_reels", "beats": []})
        db.add_all([source, sibling])
        db.commit()
        source_id, sibling_id = source.id, sibling.id
    finally:
        db.close()

    assert client.post(f"/api/cuts/{source_id}/copy-guide").status_code == 200

    db = client._session_factory()
    try:
        a, b = db.get(models.Cut, source_id), db.get(models.Cut, sibling_id)
        assert b.guide["beats"][0]["vo_script"] == "one"
        assert b.guide["platform"] == "instagram_reels", "each sibling keeps its own platform"
        assert b.caption == a.caption and b.hashtags == []
    finally:
        db.close()


def test_editing_a_failed_cut_withdraws_its_approval(client):
    """The hole this closes: a publish that fails AFTER approval leaves `approved_at` set and the cut
    in `failed`, where editing is allowed. `caption` and `hashtags` are their own columns, so
    `rendered_guide_fingerprint` does not cover them and `assert_video_matches_guide` never fires —
    so editing a caption and clicking Retry publish posted text nobody had approved."""
    cut_id = _make_cut(client._session_factory, models.CutStatus.failed, approved=True)

    resp = client.patch(f"/api/cuts/{cut_id}", data={"caption": "a caption nobody approved"})
    assert resp.status_code == 200

    db = client._session_factory()
    try:
        cut = db.get(models.Cut, cut_id)
        assert cut.caption == "a caption nobody approved"
        assert cut.approved_at is None, "an edit must withdraw the approval it invalidates"
    finally:
        db.close()

    # And the gate really refuses, rather than the column merely being cleared.
    refused = client.post(f"/api/cuts/{cut_id}/publish", headers=_HX)
    assert refused.status_code == 409
    assert "has not been approved" in refused.json()["detail"]
