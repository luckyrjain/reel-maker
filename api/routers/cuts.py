import copy
import math
from datetime import datetime, timezone

from fastapi import APIRouter, Depends, HTTPException, Request
from fastapi.responses import HTMLResponse
from sqlalchemy.orm import Session

from api import models
from api.db import get_db
from api.enqueue import enqueue_job
from api.state import CUT_TRANSITIONS, transition
from engine.generation.guide_edit import replace_beat_vo, set_beat_field
from engine.publish.gate import unsafe_assets
from api.templating import templates
from worker.tasks.publish import publish_cut
from worker.tasks.render import render_cut

router = APIRouter()


def active_job_for_cut(db: Session, cut: models.Cut) -> models.Job | None:
    """The in-flight render/publish Job backing a `"rendering"`/`"publishing"` cut, if
    any — lets a fresh page load (no live htmx poll chain yet) embed the same
    self-polling render_status.html/publish_status.html fragment the triggering POST
    itself returns, instead of a static "refresh to update" message. Closes the "Cut
    page does not poll while rendering" Open Issues item.

    Returns `None` for any other status, or defensively if no matching row is found —
    not expected in normal operation: `trigger_render()`/`trigger_publish()` create the
    Job in the same transaction that sets `cut.status`, and the 409 guard on
    `cut.status` ensures only one such job is ever in flight per cut at a time.
    cut_card.html falls back to the static message when this comes back `None`."""
    job_type = {"rendering": models.JobType.render, "publishing": models.JobType.publish}.get(
        cut.status.value
    )
    if job_type is None:
        return None
    return (
        db.query(models.Job)
        .filter(
            models.Job.cut_id == cut.id,
            models.Job.type == job_type,
            models.Job.status.in_([models.JobStatus.pending, models.JobStatus.running]),
        )
        .order_by(models.Job.created_at.desc())
        .first()
    )


def latest_failed_job_for_cut(db: Session, cut: models.Cut) -> models.Job | None:
    """The most recent terminal-`failed` render/publish Job for a `"failed"` cut, if
    any — lets the cut card show the ACTUAL failure reason (`job.error`) instead of
    the generic hard-coded "Failed. Retry render..." message. Closes the "Failure
    reason is not shown after a page refresh" Open Issues item: `job.error` used to be
    rendered only inside render_status.html/publish_status.html, the polling fragment
    of the tab that happened to be open when the job failed — any other view of the
    cut (a fresh page load, a different tab) showed nothing more specific.

    `CUT_TRANSITIONS["failed"]` is reachable from either a failed render OR a failed
    publish (see CLAUDE.md's Key conventions on why "failed" is deliberately
    ambiguous), so — unlike active_job_for_cut()'s status->type mapping — this does
    not filter by Job.type: it takes the most recently failed row of EITHER type,
    which is exactly the one that caused THIS cut to be sitting in "failed" right now
    (job_task's own failure path sets cut.status in the same transaction it fails the
    Job — see worker/tasks/common.py's per-job-type owner rollback).

    Returns `None` for any other status, or defensively if no matching row is found —
    not expected in normal operation, same caveat as active_job_for_cut().

    `order_by()` breaks a `created_at` tie on `Job.id` (also monotonic, assigned by the
    DB rather than this process's wall clock) — belt-and-suspenders found in review:
    unlike `active_job_for_cut()`, where the 409 status guard on `cut.status` structurally
    limits the match to at most one live row, a `"failed"` cut can accumulate several
    `failed` rows over repeated manual retries, so ordering has to be right, not just
    usually right."""
    if cut.status.value != "failed":
        return None
    return (
        db.query(models.Job)
        .filter(
            models.Job.cut_id == cut.id,
            models.Job.type.in_([models.JobType.render, models.JobType.publish]),
            models.Job.status == models.JobStatus.failed,
        )
        .order_by(models.Job.created_at.desc(), models.Job.id.desc())
        .first()
    )


def _sibling_count(db: Session, cut: models.Cut) -> int:
    """How many OTHER cuts this reel has, so the card can say the script is per-platform."""
    return (
        db.query(models.Cut)
        .filter(models.Cut.reel_id == cut.reel_id, models.Cut.id != cut.id)
        .count()
    )


def _cut_card(request: Request, cut: models.Cut, db: Session) -> HTMLResponse:
    return templates.TemplateResponse(
        request, "fragments/cut_card.html",
        {
            "cut": cut,
            "active_job": active_job_for_cut(db, cut),
            "failed_job": latest_failed_job_for_cut(db, cut),
            "sibling_count": _sibling_count(db, cut),
            "unsafe": unsafe_assets(db, cut.id),
        },
    )


@router.get("/cuts/{cut_id}/card", response_class=HTMLResponse)
def cut_card(cut_id: int, request: Request, db: Session = Depends(get_db)):
    """The whole card, for a fragment that has outgrown the hole it was swapped into.

    render_status.html swaps itself into `#render-section-{id}`, so when a render finishes the card
    AROUND it is still the pre-render DOM: the badge says draft, the beats are read-only, and the
    caption field, hashtag field, hook-variant buttons and thumbnail picker — the entire point of the
    review stage — never appear until someone thinks to reload the page by hand.
    """
    cut = db.get(models.Cut, cut_id)
    if not cut:
        raise HTTPException(status_code=404, detail="Cut not found")
    return _cut_card(request, cut, db)


@router.post("/cuts/{cut_id}/render", response_class=HTMLResponse)
def trigger_render(cut_id: int, request: Request, db: Session = Depends(get_db)):
    # FOR UPDATE: a double-click (or Retry render + Retry publish) serialises on the cut row, so the
    # second request sees the first one's status change instead of both passing the guards below.
    cut = db.get(models.Cut, cut_id, with_for_update=True)
    if not cut:
        raise HTTPException(status_code=404, detail="Cut not found")

    if not cut.guide:
        raise HTTPException(status_code=422, detail="No guide yet — run guide generation first")

    if cut.platform_post_id:
        # The video is already live. Re-rendering would leave the cut pointing at that post while
        # a later publish "finalizes" against it without ever uploading the new render.
        raise HTTPException(status_code=409, detail="Already posted — it cannot be re-rendered")

    current = cut.status.value
    if current == "rendering":
        raise HTTPException(status_code=409, detail="Render already in progress")
    if current == "failed":
        transition(cut, "draft", CUT_TRANSITIONS)
        current = "draft"
    if current not in ("draft", "in_review"):
        raise HTTPException(status_code=409, detail=f"Cannot render from status '{current}'")

    # A re-render replaces the very video the approval was given for.
    cut.approved_at = None
    transition(cut, "rendering", CUT_TRANSITIONS)

    job = models.Job(
        type=models.JobType.render,
        reel_id=cut.reel_id,
        cut_id=cut_id,
        status=models.JobStatus.pending,
        progress=0,
    )
    enqueue_job(db, job, render_cut, what="render")

    return templates.TemplateResponse(
        request, "fragments/render_status.html",
        {"job": job, "cut": cut},
    )


@router.get("/cuts/{cut_id}/render-status", response_class=HTMLResponse)
def render_status_fragment(
    cut_id: int, job_id: int, request: Request, db: Session = Depends(get_db)
):
    job = db.get(models.Job, job_id)
    cut = db.get(models.Cut, cut_id)
    if not job or not cut:
        raise HTTPException(status_code=404)
    return templates.TemplateResponse(
        request, "fragments/render_status.html",
        {"job": job, "cut": cut},
    )


@router.patch("/cuts/{cut_id}", response_class=HTMLResponse)
async def update_cut(cut_id: int, request: Request, db: Session = Depends(get_db)):
    # Read the body BEFORE taking any lock: a slow or stalled client (flaky connection, proxy hiccup —
    # no malice needed) would otherwise hold the row lock, and a pool connection, for as long as the
    # body trickles in. That starves every other request waiting on the same lock, not just this cut's.
    form = await request.form()

    cut = db.get(models.Cut, cut_id, with_for_update=True)   # see trigger_render
    if not cut:
        raise HTTPException(status_code=404, detail="Cut not found")
    # Also before the first render and after a failed one: a beat that cannot be rendered must be repairable.
    if cut.status.value not in ("draft", "in_review", "failed") or cut.platform_post_id:
        raise HTTPException(status_code=409, detail="Can only edit cuts with status 'draft', 'in_review' or 'failed'")

    # An edit is a new version, so the approval was for the old one. `failed` is the status that
    # makes this load-bearing: a publish that failed AFTER approval leaves `approved_at` set, and
    # editing is allowed there — but `caption` and `hashtags` are their own columns, so
    # `rendered_guide_fingerprint` does not cover them and `assert_video_matches_guide` never fires.
    # Without this line, editing a caption on such a cut and clicking Retry publish posts text
    # nobody approved. Harmless in `draft`/`in_review`, where it is already None.
    cut.approved_at = None

    # Membership, not truthiness: `if form.get("caption", "").strip()` treated an emptied textarea as
    # "not submitted", so deleting a bad caption returned a 200 and a card showing the old caption
    # back — indistinguishable from the app overwriting the edit. vo_script and on_screen_text below
    # have always tested membership, so two identical-looking fields behaved differently.
    if "caption" in form:
        cut.caption = form["caption"].strip()

    if "hashtags_raw" in form:
        cut.hashtags = [
            t.strip().lstrip("#")
            for t in form["hashtags_raw"].split(",")
            if t.strip()
        ]

    if cut.guide:
        guide = dict(cut.guide)
        beats = [dict(b) for b in guide.get("beats", [])]
        guide_changed = False
        for i in range(len(beats)):
            if form.get(f"beat_{i}_duration_s", "").strip():
                try:
                    new_duration = float(form[f"beat_{i}_duration_s"])
                except ValueError:
                    pass
                else:
                    if math.isfinite(new_duration):   # a length outside Beat's limits would fail every render
                        new_duration = min(max(new_duration, 1.0), 30.0)
                        guide_changed |= set_beat_field(beats, i, "duration_s", new_duration)
            # Membership, not truthiness: visual_direction drives the footage search, and a wrong one
            # could not be blanked at all. (duration_s keeps its numeric guard above — an empty number
            # input is not a meaningful duration, and set_beat_field would have nothing to write.)
            if f"beat_{i}_visual_direction" in form:
                guide_changed |= set_beat_field(
                    beats, i, "visual_direction", form[f"beat_{i}_visual_direction"]
                )
            # The form sends every field back. On-screen lines count as edited only if they differ
            # from what the form was showing, so they go first: a real change to the voice text then
            # replaces untouched lines, and does not leave old words on screen under a new voice.
            lines_edited = f"beat_{i}_on_screen_text" in form and set_beat_field(
                beats, i, "on_screen_text", form[f"beat_{i}_on_screen_text"].splitlines()
            )
            new_lines = beats[i].get("on_screen_text")
            if f"beat_{i}_vo_script" in form:
                guide_changed |= set_beat_field(beats, i, "vo_script", form[f"beat_{i}_vo_script"])
            if lines_edited:
                beats[i]["on_screen_text"] = new_lines
                guide_changed = True
        if guide_changed:
            # Only reassign cut.guide when a beat field's NORMALIZED value actually
            # differs from what's stored — a pure "Save changes" click that touched only
            # the caption/hashtags (both separate Cut columns, not part of `guide` at
            # all) must leave `guide` byte-for-byte untouched, or it would spuriously
            # change Cut.rendered_guide_fingerprint's comparison target for a render that
            # never actually went stale. See engine/generation/guide_edit.py::set_beat_field()
            # and docs/specs/2026-09-stale-video-on-failed-rerender-system-design.md.
            guide["beats"] = beats
            cut.guide = guide

    db.commit()
    return _cut_card(request, cut, db)


@router.post("/cuts/{cut_id}/approve", response_class=HTMLResponse)
def approve_cut(cut_id: int, request: Request, db: Session = Depends(get_db)):
    cut = db.get(models.Cut, cut_id, with_for_update=True)   # see trigger_render
    if not cut:
        raise HTTPException(status_code=404, detail="Cut not found")
    if cut.status.value != "in_review":
        raise HTTPException(
            status_code=409, detail=f"Cannot approve from status '{cut.status.value}'"
        )
    transition(cut, "approved", CUT_TRANSITIONS)
    cut.approved_at = datetime.now(timezone.utc)   # the only writer — see Cut.approved_at
    db.commit()
    return _cut_card(request, cut, db)


@router.post("/cuts/{cut_id}/copy-guide", response_class=HTMLResponse)
def copy_guide_to_siblings(cut_id: int, request: Request, db: Session = Depends(get_db)):
    """Copy this cut's guide, caption and hashtags onto the reel's other cuts.

    A default reel has one cut per platform and their guides start byte-identical, so fixing one
    voiceover typo meant making the same edit two or three times by hand — and an operator who fixed
    only the first shipped platforms that disagree with each other.

    Only overwrites a sibling that is still editable (`draft` or `in_review`); an approved, publishing
    or published cut is left alone rather than being silently rewritten underneath the operator. The
    copy is a plain value copy, so each sibling's own `rendered_guide_fingerprint` still decides
    whether its video went stale — see `engine/publish/gate.py`.
    """
    cut = db.get(models.Cut, cut_id)
    if not cut:
        raise HTTPException(status_code=404, detail="Cut not found")
    if cut.status.value != "in_review":
        raise HTTPException(
            status_code=409, detail=f"Can only copy from a cut in review, not '{cut.status.value}'"
        )
    if not cut.guide:
        raise HTTPException(status_code=409, detail="This cut has no script to copy")

    siblings = (
        db.query(models.Cut)
        .filter(models.Cut.reel_id == cut.reel_id, models.Cut.id != cut.id)
        # Sorted, like packages.record_ai_check's codes: this is the only site here that locks more
        # than one row, so three concurrent copy-guide requests on one reel could otherwise form a
        # lock cycle and Postgres would abort one with an unhandled 500.
        .order_by(models.Cut.id)
        .with_for_update()
        .all()
    )
    for other in siblings:
        if other.status.value not in ("draft", "in_review"):
            continue
        # Hygiene, not a fix for a live bug: `dict()` is shallow, so every sibling shared the source
        # cut's own `beats` list for the rest of the session. Nothing mutates a sibling's guide after
        # this point in the request and the next request re-reads the JSON from the database, so the
        # sharing was never observable — which is also why no test can pin this. It costs one word
        # and removes the trap for whoever adds a post-copy mutation.
        guide = copy.deepcopy(cut.guide)
        guide["platform"] = other.platform.value   # the one field that is genuinely per-platform
        other.guide = guide
        other.caption = cut.caption
        # Same reasoning: an empty list was assigned by reference to every sibling. `is not None`
        # also says what was meant — copy a list, pass None through — in the same characters.
        other.hashtags = list(cut.hashtags) if cut.hashtags is not None else None
    db.commit()
    return _cut_card(request, cut, db)


@router.post("/cuts/{cut_id}/unapprove", response_class=HTMLResponse)
def unapprove_cut(cut_id: int, request: Request, db: Session = Depends(get_db)):
    """Back to `in_review`, so an approved cut can be edited again.

    Approving used to be a one-way door — `CUT_TRANSITIONS` had no edge back and nothing tried — so a
    caption typo noticed one click too late left the operator publishing a cut they knew was wrong or
    abandoning it. Refused once `platform_post_id` is set: past that, editing does not correct the
    post that is live, it produces a different video from it.
    """
    cut = db.get(models.Cut, cut_id, with_for_update=True)   # see trigger_render
    if not cut:
        raise HTTPException(status_code=404, detail="Cut not found")
    if cut.status.value != "approved":
        raise HTTPException(
            status_code=409, detail=f"Cannot go back to review from status '{cut.status.value}'"
        )
    if cut.platform_post_id:
        raise HTTPException(
            status_code=409,
            detail="This is already posted — editing it here would not change the live post",
        )
    transition(cut, "in_review", CUT_TRANSITIONS)
    cut.approved_at = None
    db.commit()
    return _cut_card(request, cut, db)


@router.post("/cuts/{cut_id}/publish", response_class=HTMLResponse)
def trigger_publish(cut_id: int, request: Request, db: Session = Depends(get_db)):
    cut = db.get(models.Cut, cut_id, with_for_update=True)   # see trigger_render
    if not cut:
        raise HTTPException(status_code=404, detail="Cut not found")

    if not cut.video_path:
        raise HTTPException(status_code=422, detail="No rendered video yet — render and approve first")

    current = cut.status.value
    if current == "publishing":
        raise HTTPException(status_code=409, detail="Publish already in progress")
    # publish_cut refuses this too. Here it costs nothing: the cut does not go to "failed" first.
    # An already posted cut only gets recorded, nothing goes out.
    if not cut.platform_post_id and unsafe_assets(db, cut_id):
        raise HTTPException(
            status_code=409,
            detail="This video shows a picture that may not be posted. The note on this version says which one",
        )
    if current == "failed":
        # A publish failure (bad credentials, network error) doesn't need a re-render — retry
        # straight from "approved". A RENDER failure reaches the same state, and that cut still
        # points at the previous render's video_path and may never have been approved at all, so
        # the shortcut is gated on there being a real approval to go back to.
        if not cut.approved_at:
            raise HTTPException(
                status_code=409,
                detail="This version has not been approved — review and approve it before publishing",
            )
        transition(cut, "approved", CUT_TRANSITIONS)
        current = "approved"
    if current not in ("approved", "scheduled"):
        raise HTTPException(status_code=409, detail=f"Cannot publish from status '{current}'")
    # Belt and braces for a state reached some other way: nothing is published unapproved.
    if not cut.approved_at:
        raise HTTPException(
            status_code=409,
            detail="This version has not been approved — review and approve it before publishing",
        )

    transition(cut, "publishing", CUT_TRANSITIONS)

    job = models.Job(
        type=models.JobType.publish,
        reel_id=cut.reel_id,
        cut_id=cut_id,
        status=models.JobStatus.pending,
        progress=0,
    )
    enqueue_job(db, job, publish_cut, what="publish")

    return templates.TemplateResponse(
        request, "fragments/publish_status.html",
        {"job": job, "cut": cut},
    )


@router.get("/cuts/{cut_id}/publish-status", response_class=HTMLResponse)
def publish_status_fragment(
    cut_id: int, job_id: int, request: Request, db: Session = Depends(get_db)
):
    job = db.get(models.Job, job_id)
    cut = db.get(models.Cut, cut_id)
    if not job or not cut:
        raise HTTPException(status_code=404)
    return templates.TemplateResponse(
        request, "fragments/publish_status.html",
        {"job": job, "cut": cut},
    )


@router.post("/cuts/{cut_id}/thumbnail", response_class=HTMLResponse)
async def choose_thumbnail(cut_id: int, request: Request, db: Session = Depends(get_db)):
    form = await request.form()   # see update_cut — read before the lock
    cut = db.get(models.Cut, cut_id, with_for_update=True)
    if not cut:
        raise HTTPException(status_code=404, detail="Cut not found")
    if cut.status.value != "in_review":
        raise HTTPException(status_code=409, detail="Can only choose a thumbnail for cuts with status 'in_review'")
    try:
        index = int(form.get("index", ""))
    except ValueError:
        raise HTTPException(status_code=422, detail="index must be an integer")
    if not cut.thumbnail_candidates or not (0 <= index < len(cut.thumbnail_candidates)):
        raise HTTPException(status_code=422, detail="No such thumbnail candidate")
    cut.thumbnail_path = cut.thumbnail_candidates[index]
    db.commit()
    return _cut_card(request, cut, db)


@router.post("/cuts/{cut_id}/hook-variant", response_class=HTMLResponse)
async def choose_hook_variant(cut_id: int, request: Request, db: Session = Depends(get_db)):
    form = await request.form()   # see update_cut — read before the lock
    cut = db.get(models.Cut, cut_id, with_for_update=True)
    if not cut:
        raise HTTPException(status_code=404, detail="Cut not found")
    if cut.status.value != "in_review":
        raise HTTPException(status_code=409, detail="Can only swap the hook for cuts with status 'in_review'")
    try:
        index = int(form.get("index", ""))
    except ValueError:
        raise HTTPException(status_code=422, detail="index must be an integer")
    if not cut.hook_variants or not (0 <= index < len(cut.hook_variants)) or not cut.guide:
        raise HTTPException(status_code=422, detail="No such hook variant")

    beats = cut.guide.get("beats", [])
    if not beats or beats[0].get("type") != "hook":
        raise HTTPException(status_code=422, detail="This cut's guide has no hook beat")
    cut.guide = replace_beat_vo(cut.guide, 0, cut.hook_variants[index])
    db.commit()
    return _cut_card(request, cut, db)
