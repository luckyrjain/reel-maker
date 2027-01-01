"""Parent screens for learning: content packages, children and their paired devices.

Thin HTTP glue over engine/learning/packages.py, children.py, play.py and backup.py. Nothing here serves a child: the child app is a
separate process (docs/specs/2026-12-learning-p0-build-spec.md, section 2).
"""
from urllib.parse import quote
import base64
import re
from datetime import date, timedelta

import httpx
from fastapi import APIRouter, Depends, File, Form, HTTPException, Request, UploadFile
from fastapi.responses import HTMLResponse, JSONResponse, RedirectResponse, Response
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from api.config import settings
from api.db import get_db
from api.learning_media import media_response
from api.models import Cut, CutStatus, LearningApproval, LearningChild, LearningCourse, LearningLesson, LearningPackage
from engine.learning import backup, children, clock, evidence, packages, play, ready
from engine.learning import from_cut as from_cut_module
from engine.learning import courses, make_lesson, studio, suggestions
from worker.tasks.learning_lesson import make_lesson as make_lesson_task

from api.templating import templates

router = APIRouter(prefix="/learning")
templates.env.filters["short_code"] = packages.short_code

_LIST = "/api/learning/packages"
_LESSONS = "/api/learning/lessons"


def _list_page(request: Request, db: Session, *, message: str = "", error: str = "", status_code: int = 200):
    rows = [(p, packages.approvals(db, p.code)) for p in packages.in_order(db)]
    cuts = db.query(Cut).filter(Cut.status.in_((CutStatus.approved, CutStatus.published))).order_by(Cut.id).all()
    return templates.TemplateResponse(request, "learning_packages.html", {
        "packages": rows, "older": packages.older_versions([p for p, _ in rows]), "approved": sum(p.status == "approved" for p, _ in rows),
        "to_check": next(iter(packages.waiting_for_parent(db)), None),
        "cuts": cuts, "message": message, "error": error, "today": clock.today().isoformat(),
    }, status_code=status_code)


def _package_page(request: Request, db: Session, code: str, *, error: str = "", status_code: int = 200):
    return templates.TemplateResponse(request, "learning_package.html", {
        "package": _get(db, code), "approvals": packages.approvals(db, code),
        "reasons": packages.REVOKE_REASONS, "error": error,
        "waiting": packages.waiting_for_parent(db, after=code), "parent_name": _last_parent_name(db),
        "ask_who_checked": packages.needs_someone_who_knows(db, _get(db, code)),
        "older": code in packages.older_versions(packages.in_order(db)),
        "has_audio": packages.every_part_has_audio(_get(db, code).content),
    }, status_code=status_code)


def _last_parent_name(db: Session) -> str:
    last = db.query(LearningApproval).filter(LearningApproval.role == "parent").order_by(LearningApproval.id.desc()).first()
    return last.name if last else ""


def _get(db: Session, code: str) -> LearningPackage:
    try:
        return packages.get_package(db, code)
    except LookupError:
        raise HTTPException(status_code=404, detail="Package not found")


def _change(request: Request, db: Session, code: str, action, *, go_on: bool = False):
    _get(db, code)
    try:
        action()
    except (packages.PackageError, IntegrityError) as e:
        db.rollback()
        message = str(e) if isinstance(e, packages.PackageError) else "this changed in another tab: check and retry"
        packages.record_preview(db, code)  # the answer shows the whole item, with what was added since
        return _package_page(request, db, code, error=message, status_code=409)
    if go_on:  # 72 items are a lot of clicks: straight on to the next one to check
        waiting = packages.waiting_for_parent(db, after=code)
        return RedirectResponse(f"{_LIST}/{waiting[0]}" if waiting else _LIST, status_code=303)
    return RedirectResponse(f"{_LIST}/{code}", status_code=303)


@router.get("/packages", response_class=HTMLResponse)
def list_packages(request: Request, db: Session = Depends(get_db)):
    return _list_page(request, db)


@router.post("/packages", response_class=HTMLResponse)
def import_packages(request: Request, bundle: UploadFile = File(...), db: Session = Depends(get_db)):
    try:
        added, present = packages.import_bundle(db, bundle.file.read(packages.MAX_BUNDLE_BYTES + 1))
    except (packages.PackageError, IntegrityError) as e:
        db.rollback()
        message = str(e) if isinstance(e, packages.PackageError) else "another import ran at the same time: retry"
        return _list_page(request, db, error=f"Nothing was imported. {message}", status_code=422)
    return _list_page(request, db, message=f"Imported {added}. Already present: {present}.")


@router.post("/packages/from-cut/{cut_id}", response_class=HTMLResponse)
def make_lesson_from_cut(cut_id: int, request: Request, db: Session = Depends(get_db)):
    try:
        data, report = from_cut_module.from_cut(db, cut_id)
        # One transaction: the packages and the verdict on their answer keys land together, so no
        # window exists where the questions are importable but unchecked.
        added, present = packages.import_bundle(db, data, commit=False)
        checked = packages.record_ai_check(db, report, commit=False)
        db.commit()
    except (packages.PackageError, IntegrityError) as e:
        db.rollback()
        message = str(e) if isinstance(e, packages.PackageError) else "another import ran at the same time: retry"
        return _list_page(request, db, error=f"Nothing was imported. {message}", status_code=422)
    except httpx.HTTPError as e:  # the AI service: down, refused, or without the model
        db.rollback()
        return _list_page(request, db, error=f"Nothing was imported. {make_lesson.explain(e)}", status_code=502)
    # A question whose key did not survive the check is worth saying straight away: it can still be
    # released, but only by a person who reads it, never on the AI check alone.
    return _list_page(request, db, message=f"Imported {added}. Already present: {present}.",
                      error=f"Not passed: {' '.join(checked.failed)}" if checked.failed else "")


@router.get("/packages/{code}", response_class=HTMLResponse)
def preview_package(code: str, request: Request, db: Session = Depends(get_db)):
    """Opening this page is the preview APP-3 asks for, so it is recorded."""
    _get(db, code)
    packages.record_preview(db, code)
    return _package_page(request, db, code)


@router.post("/packages/{code}/approvals", response_class=HTMLResponse)
def approve_as_parent(code: str, request: Request, name: str = Form(""), checked_by: str = Form(""), db: Session = Depends(get_db)):
    return _change(request, db, code, lambda: packages.approve_as_parent(db, code, name=name, checked_by=checked_by), go_on=True)


@router.post("/packages/{code}/release", response_class=HTMLResponse)
def release_package(code: str, request: Request, db: Session = Depends(get_db)):
    return _change(request, db, code, lambda: packages.release(db, code))


@router.post("/packages/{code}/revoke", response_class=HTMLResponse)
def revoke_package(code: str, request: Request, reason: str = Form(""), db: Session = Depends(get_db)):
    return _change(request, db, code, lambda: packages.revoke(db, code, reason=reason))


@router.post("/releases", response_class=HTMLResponse)
def release_everything_approved(request: Request, db: Session = Depends(get_db)):
    """Each release still checks the approvals and every file. One that fails does not stop the others. Of two
    approved versions only the later one is tried."""
    done, problems = 0, []
    approved = [p for p in packages.in_order(db) if p.status == "approved"]
    older = packages.older_versions([p for p in packages.in_order(db) if p.status in ("approved", "released")]) & {
        p.code for p in approved}
    for code in [p.code for p in approved if p.code not in older]:
        try:
            packages.release(db, code)
            done += 1
        except packages.PackageError as e:
            db.rollback()
            problems.append(f"{packages.short_code(code)}: {e}.")
    return _list_page(request, db, message=f"Released {done}." + (f" Left out {len(older)}: there is a later version." if older else ""),
                      error=f"Not released: {' '.join(problems)}" if problems else "", status_code=409 if problems else 200)


# --- making lessons, and one page to approve each --------------------------------------------------

def _skill(skill: str) -> str:
    if not re.fullmatch(r"[A-Z][0-9]{2,4}", skill):
        raise HTTPException(status_code=404, detail="Lesson not found")
    return skill


def _lessons_page(request: Request, db: Session, *, message: str = "", error: str = "", form: dict | None = None, status_code: int = 200):
    rows, names = packages.in_order(db), play.skill_names(db)
    older = packages.older_versions(rows)
    live = [p for p in rows if p.status == "released" or (p.status != "revoked" and p.code not in older)]  # as packages.of_skill
    made = {row.skill: row for row in db.query(LearningLesson).order_by(LearningLesson.id)}  # the last one of each
    subjects = [{"skill": s, "name": names.get(s) or made[s].topic, "lesson": made.get(s),
                 "stuck": s in made and make_lesson.is_stuck(made[s]),
                 "stopped": any(p.skill == s for p in live) and not any(p.skill == s and p.type == "LESSON" for p in live),
                 "waiting": sum(p.skill == s and p.status != "released" for p in live),
                 "in_use": sum(p.skill == s and p.status == "released" for p in live)}
                for s in sorted({p.skill for p in live} | {s for s, row in made.items() if row.status != "ready"}, key=packages.skill_order)]
    course_rows, by_course, now = db.query(LearningCourse).order_by(LearningCourse.id).all(), {}, studio.state(db)
    for chapter in courses.chapters(db):
        by_course.setdefault(chapter.course_id, []).append((chapter, now.of(chapter)))
    areas = {}
    for course in course_rows:
        areas.setdefault(course.area or "Your own", []).append((course, by_course.get(course.id, [])))
    queue = studio.waiting(db)
    subjects.sort(key=lambda s: -(made[s["skill"]].id if s["skill"] in made else 0))  # the newest work first
    return templates.TemplateResponse(request, "learning_lessons.html", {
        "studio": studio.settings_row(db), "stocks": studio.STOCKS, "queue": queue, "areas": areas, "together": {a.name: a.away for a in suggestions.AREAS}, "ages": courses.LEVELS,
        "idle": bool(run := studio.settings_row(db)) and run.on and (
            run.busy_until is None or clock.aware(run.busy_until) < clock.now()) and studio.next_step(db) is None,
        "ahead": len(set(courses.places(db)) & set(queue)), "paused": (row := studio.settings_row(db)) and row.wait_until and clock.aware(row.wait_until) > clock.now(),
        "subjects": subjects, "suggested": suggestions.suggest(
            {s["skill"]: s["name"] for s in subjects}, {s["skill"] for s in subjects if s["waiting"] or s["in_use"]}), "kinds": make_lesson.KINDS, "form": form or {}, "message": message, "error": error,
    }, status_code=status_code)


def _lesson_page(request: Request, db: Session, skill: str, *, error: str = "", status_code: int = 200, message: str = "", note: str = ""):
    rows, lesson = packages.of_skill(db, skill), make_lesson.latest(db, skill)
    if not rows and lesson is None:
        raise HTTPException(status_code=404, detail="Lesson not found")
    busy = lesson is not None and lesson.status in ("queued", "working") and not make_lesson.is_stuck(lesson)
    if not busy:
        for p in rows:
            packages.record_preview(db, p.code)  # APP-3: the page shows each of them in full
    items = [(p, packages.approvals(db, p.code)) for p in rows]
    waiting = [p for p in rows if p.status != "released"]
    return templates.TemplateResponse(request, "learning_lesson.html", {
        "skill": skill, "name": play.name_of(rows[0]) if rows else lesson.topic, "items": items, "lesson": lesson, "busy": busy,
        "stuck": lesson is not None and make_lesson.is_stuck(lesson), "waiting": len(waiting),
        "shown": packages.pack_code([p.code for p in rows]), "parent_name": _last_parent_name(db),
        "ask_who_checked": any(packages.needs_someone_who_knows(db, p) for p in waiting),
        "in_use": len(waiting) < len(rows), "note": note, "waits_long": busy and lesson.status == "queued" and (
            clock.now() - clock.aware(lesson.updated_at) > timedelta(minutes=2)),
        "can_change": lesson is not None and not busy and not make_lesson.is_stuck(lesson) and len(waiting) == len(rows)
        and make_lesson.has_text(db, skill) and lesson.version < make_lesson.MAX_VERSIONS,
        "can_more": make_lesson.can_have_more(db, skill), "lesson_stopped": bool(rows) and all(p.type != "LESSON" for p in rows), "reasons": packages.REVOKE_REASONS,
        "place": courses.of_skill(db, skill), "ages": courses.LEVELS, "removed": not rows and lesson.status == "ready", "can_skip": (bool(waiting) or (not rows and lesson.status != "ready")) and not busy,
        "next": next((s for s in studio.waiting(db) if s != skill), None), "left": sum(s != skill for s in studio.waiting(db)),
        "message": message, "error": error}, status_code=status_code)


def _start(db: Session, lesson: LearningLesson) -> None:
    lesson_id = lesson.id  # read before anything can go wrong with the session
    try:
        make_lesson_task.delay(lesson_id)
    except Exception:
        lesson.status, lesson.step = "failed", "Stopped"
        lesson.error = "The background worker could not be reached. Check that all containers run: docker compose up -d"
        db.commit()


@router.get("/lessons", response_class=HTMLResponse)
def list_lessons(request: Request, db: Session = Depends(get_db)):
    return _lessons_page(request, db)


@router.post("/lessons", response_class=HTMLResponse)
def request_lesson(request: Request, topic: str = Form(""), kind: str = Form(""), brief: str = Form(""), db: Session = Depends(get_db)):
    try:
        lesson = make_lesson.request(db, topic=topic, kind=kind, brief=brief)
    except packages.PackageError as e:
        db.rollback()
        return _lessons_page(request, db, error=f"Not started: {e}.", form={"topic": topic, "kind": kind, "brief": brief}, status_code=422)
    _start(db, lesson)
    return RedirectResponse(f"{_LESSONS}/{lesson.skill}", status_code=303)


@router.post("/studio", response_class=HTMLResponse)
def switch_studio(request: Request, on: bool = Form(False), stock: int = Form(10), db: Session = Depends(get_db)):
    """COURSE-2. The beat task does the rest."""
    try:
        studio.start(db, stock) if on else studio.stop(db)
    except (packages.PackageError, IntegrityError) as e:
        db.rollback()
        return _lessons_page(request, db, error=f"Not started: {e if isinstance(e, packages.PackageError) else 'this changed in another tab'}.", status_code=422)
    return RedirectResponse(_LESSONS, status_code=303)


@router.post("/courses", response_class=HTMLResponse)
def add_course(request: Request, topic: str = Form(""), kind: str = Form(""), brief: str = Form(""), db: Session = Depends(get_db)):
    try:
        if kind != "S":  # COURSE-1: who knows a family topic has to see each lesson (TOP-3)
            raise packages.PackageError("a course is for school topics: make the lessons of a family topic one by one")
        course = studio.add_course(db, topic, brief)
    except (packages.PackageError, IntegrityError) as e:
        db.rollback()
        return _lessons_page(request, db, error=f"Not added: {e if isinstance(e, packages.PackageError) else 'this changed in another tab'}.",
                             form={"topic": topic, "kind": kind, "brief": brief}, status_code=422)
    row = studio.settings_row(db)
    return _lessons_page(request, db, message=f"Added the course \"{course.name}\". " + (
        "Its chapters are planned next." if row and row.on else "Press Start above, and its chapters are planned and made."))


@router.post("/courses/{course_id}/active", response_class=HTMLResponse)
def switch_course(course_id: int, on: bool = Form(False), db: Session = Depends(get_db)):
    course = db.get(LearningCourse, course_id)
    if course is None:
        raise HTTPException(status_code=404, detail="Course not found")
    course.active = on
    db.commit()
    return RedirectResponse(_LESSONS, status_code=303)


@router.post("/courses/{course_id}/next", response_class=HTMLResponse)
def make_course_next(course_id: int, request: Request, db: Session = Depends(get_db)):
    course = db.get(LearningCourse, course_id)
    if course is None:
        raise HTTPException(status_code=404, detail="Course not found")
    course.wanted_at, course.active, course.next_try = clock.now(), True, None
    db.commit()
    run = studio.settings_row(db)
    return _lessons_page(request, db, message=f"\"{course.name}\" comes next." + ("" if run and run.on else " Press Start above, and its chapters are planned and made."))


@router.get("/lessons/{skill}", response_class=HTMLResponse)
def show_lesson(request: Request, skill: str = Depends(_skill), db: Session = Depends(get_db)):
    return _lesson_page(request, db, skill)


def _on_lesson(request: Request, db: Session, skill: str, action, note: str = ""):
    """Runs `action`; a refusal is shown on the lesson's page. Returns its result, or the page."""
    try:
        return action(), None
    except LookupError:
        raise HTTPException(status_code=404, detail="Lesson not found")
    except (packages.PackageError, IntegrityError) as e:
        db.rollback()
        text = str(e) if isinstance(e, packages.PackageError) else "this changed in another tab"
        return None, _lesson_page(request, db, skill, error=f"{text[0].upper()}{text[1:].rstrip('.')}.", status_code=409, note=note)


@router.post("/lessons/{skill}/change", response_class=HTMLResponse)
def change_lesson(request: Request, skill: str = Depends(_skill), note: str = Form(""), db: Session = Depends(get_db)):
    lesson, page = _on_lesson(request, db, skill, lambda: make_lesson.change(db, skill, note), note)
    if page:
        return page
    _start(db, lesson)
    return RedirectResponse(f"{_LESSONS}/{skill}", status_code=303)


@router.post("/lessons/{skill}/retry", response_class=HTMLResponse)
def retry_lesson(request: Request, skill: str = Depends(_skill), db: Session = Depends(get_db)):
    lesson, page = _on_lesson(request, db, skill, lambda: make_lesson.retry(db, skill))
    if page:
        return page
    _start(db, lesson)
    return RedirectResponse(f"{_LESSONS}/{skill}", status_code=303)


@router.post("/lessons/{skill}/more", response_class=HTMLResponse)
def more_questions(request: Request, skill: str = Depends(_skill), db: Session = Depends(get_db)):
    """MAKE-9"""
    lesson, page = _on_lesson(request, db, skill, lambda: make_lesson.request_more(db, skill))
    if page:
        return page
    _start(db, lesson)
    return RedirectResponse(f"{_LESSONS}/{skill}", status_code=303)


@router.post("/lessons/{skill}/stop", response_class=HTMLResponse)
def stop_lesson(request: Request, skill: str = Depends(_skill), reason: str = Form(""), db: Session = Depends(get_db)):
    """MAKE-10"""
    _, page = _on_lesson(request, db, skill, lambda: packages.stop_lesson(db, skill, reason))
    return page or RedirectResponse(f"{_LESSONS}/{skill}", status_code=303)


@router.post("/lessons/{skill}/skip", response_class=HTMLResponse)
def skip_lesson(request: Request, skill: str = Depends(_skill), db: Session = Depends(get_db)):
    _, page = _on_lesson(request, db, skill, lambda: studio.skip(db, skill))
    if page:
        return page
    following = next(iter(studio.waiting(db)), None)
    return RedirectResponse(f"{_LESSONS}/{following}" if following else _LESSONS, status_code=303)


@router.post("/lessons/{skill}/approve", response_class=HTMLResponse)
def approve_lesson(request: Request, skill: str = Depends(_skill), shown: str = Form(""), name: str = Form(""), checked_by: str = Form(""),
                   first: bool = Form(False), db: Session = Depends(get_db)):
    lesson = make_lesson.latest(db, skill)
    if lesson is not None and lesson.status in ("queued", "working") and not make_lesson.is_stuck(lesson):
        return _lesson_page(request, db, skill, error="A new version is being made: wait for it, then approve that one.", status_code=409)
    left_out, page = _on_lesson(request, db, skill, lambda: packages.approve_and_release(
        db, skill, shown=shown, name=name, checked_by=checked_by))
    if page:
        return page
    told = []
    for child in db.query(LearningChild).filter(LearningChild.status == "active").order_by(LearningChild.id).all() if first else []:
        try:
            offers = [o.package.code for o in play.plan(db, child).offers if o.package.skill == skill]
            play.pick_next(db, child.id, offers[0])
            told.append(child.alias)
        except (LookupError, IndexError):
            db.rollback()  # finished it already, or nothing of it can come next
    return _lesson_page(request, db, skill, message="In use now." + (
        f" It comes first for {' and '.join(told)}." if told else
        " It comes after the chapters before it." if first and courses.of_skill(db, skill) else "") + (
        f" Left out, because it has not passed a check: {', '.join(left_out)}." if left_out else ""))


@router.get("/ready", response_class=HTMLResponse)
def ready_for_the_trial(request: Request, db: Session = Depends(get_db)):
    return templates.TemplateResponse(request, "learning_ready.html", {
        "checks": ready.report(db), "without_teacher": ready.released_without_teacher(db)})


@router.post("/educator-approvals", response_class=HTMLResponse)
def record_educator_approval(
    request: Request, codes: list[str] = Form(default=[]), name: str = Form(""), qualification: str = Form(""),
    approved_on: str = Form(""), reply: str = Form(""), db: Session = Depends(get_db),
):
    try:
        try:
            on = date.fromisoformat(approved_on)
        except ValueError:
            raise packages.PackageError("enter the date of the reply")
        done = packages.approve_as_educator(db, codes, name=name, qualification=qualification, approved_on=on, reply=reply)
    except (packages.PackageError, LookupError, IntegrityError) as e:
        db.rollback()
        message = str(e) if not isinstance(e, IntegrityError) else "this changed in another tab: check and retry"
        return _list_page(request, db, error=f"Nothing was recorded. {message}", status_code=409)
    return _list_page(request, db, message=f"Recorded the teacher's approval of {done}."
                      + (f" Left out {left}: revoked, or already approved by a teacher." if (left := len(set(codes)) - done) else ""))


@router.post("/ai-checks", response_class=HTMLResponse)
def record_ai_check(request: Request, report: UploadFile = File(...), db: Session = Depends(get_db)):
    try:
        result = packages.record_ai_check(db, report.file.read(packages.MAX_REPORT_BYTES + 1))
    except (packages.PackageError, IntegrityError) as e:
        db.rollback()
        message = str(e) if isinstance(e, packages.PackageError) else "this changed in another tab: check and retry"
        return _list_page(request, db, error=f"Nothing was recorded. {message}", status_code=422)
    message = " ".join([f"Recorded the AI check of {result.recorded} that passed."]
                       + [f"Nothing new about {result.repeated}."] * bool(result.repeated)
                       + [f"{result.unknown} are not imported here."] * bool(result.unknown)
                       + [f"{result.noted_in_use} in use came with a new note: open the ones marked \"with a note\"."] * bool(result.noted_in_use)
                       + [f"{result.reopened} that you had approved came back with a note: please look at them again."] * bool(result.reopened))
    return _list_page(request, db, message=message, error=f"Not passed: {' '.join(result.failed)}" if result.failed else "")


@router.post("/review-packs")
def export_review_pack(request: Request, codes: list[str] = Form(default=[]), db: Session = Depends(get_db)):
    """One self-contained page for the teacher. A printout or PDF of it has no sound and no video."""
    if not codes:
        return _list_page(request, db, error="Select at least one package.", status_code=422)
    chosen = [_get(db, code) for code in dict.fromkeys(codes)]

    def data_uri(sha256: str) -> str:
        data = packages.read_media(sha256)
        return f"data:{packages.media_type(data)};base64,{base64.b64encode(data).decode()}"

    try:
        page = templates.get_template("learning_review_pack.html").render(
            packages=chosen, pack_code=packages.pack_code([p.code for p in chosen]),
            data_uri=data_uri, has_video=any(m["kind"] == "video" for p in chosen for m in packages.media_items(p.content)),
            today=clock.today().isoformat())
    except packages.PackageError as e:
        return _list_page(request, db, error=str(e), status_code=409)
    return Response(page, media_type="text/html", headers={
        "Content-Disposition": f'attachment; filename="review-pack-{clock.today().isoformat()}.html"'})


@router.get("/media/{sha256}")
def preview_media(sha256: str, request: Request):
    try:
        data = packages.read_media(sha256)
    except packages.PackageError:
        raise HTTPException(status_code=404, detail="Media not found")
    return media_response(request, data)


# --- children and devices ----------------------------------------------------------------

def _children_page(request: Request, db: Session, *, error: str = "", code_for: int | None = None, code: str = "",
                   status_code: int = 200, deleted: str = "", key: str = ""):
    rows = db.query(LearningChild).order_by(LearningChild.id).all()
    return templates.TemplateResponse(request, "learning_children.html", {
        "children": [(c, children.devices(db, c.id), children.band_needs_confirming(c)) for c in rows],
        "error": error, "code_for": code_for, "code": code,
        "deleted": _deletion_receipt(deleted, key),
        "backup_late": bool(rows) and (backup.is_late() or any(c.key_saved_at is None for c in rows)),
    }, status_code=status_code, headers={"Cache-Control": "no-store"})  # the page can hold a pairing code


#: Table name -> what a parent would call the thing, for the deletion receipt.
_RECEIPT_NAMES = {
    "kls_event": "answers and lessons recorded",
    "kls_shown": "activities offered",
    "kls_device": "connected devices",
    "kls_pairing_code": "pairing codes",
    "kls_approval": "approvals",
}


def _deletion_receipt(summary: str, key: str) -> list[str] | None:
    """Turn the query-string receipt back into lines a parent can check. Anything unrecognised is
    shown as-is rather than dropped: a receipt that quietly omits a row is worse than an ugly one."""
    if not summary:
        return None
    lines = []
    for part in summary.split(","):
        name, _, count = part.partition("=")
        if name == "backup_files":
            lines.append(f"{count} backup file(s) in this app's own backup folder, deleted")
        else:
            lines.append(f"{count} {_RECEIPT_NAMES.get(name, name)}")
    if key and key != "none":
        lines.append(f"the backup key {key}, destroyed — any copy of a backup you saved elsewhere "
                     f"can no longer be opened by anyone, including you")
    return lines


def _change_children(request: Request, db: Session, action):
    try:
        action()
    except LookupError:
        raise HTTPException(status_code=404, detail="Not found")
    except (children.ChildError, backup.BackupError, IntegrityError) as e:
        db.rollback()
        message = "This changed in another tab: check and retry." if isinstance(e, IntegrityError) else str(e)
        return _children_page(request, db, error=message, status_code=409)
    return RedirectResponse("/api/learning/children", status_code=303)


@router.get("/children", response_class=HTMLResponse)
def list_children(request: Request, deleted: str = "", key: str = "", db: Session = Depends(get_db)):
    return _children_page(request, db, deleted=deleted, key=key)


@router.post("/children", response_class=HTMLResponse)
def add_child(request: Request, alias: str = Form(""), confirmed: bool = Form(False), db: Session = Depends(get_db)):
    def add():
        child = children.add_child(db, alias, confirmed_age_band=confirmed)
        backup.spare_key(db, child.id)  # so that the parent can save it from the start

    return _change_children(request, db, add)


@router.post("/children/{child_id}/status", response_class=HTMLResponse)
def set_child_status(child_id: int, request: Request, status: str = Form(""), db: Session = Depends(get_db)):
    return _change_children(request, db, lambda: children.set_status(db, child_id, status))


@router.post("/children/{child_id}/pairing-code", response_class=HTMLResponse)
def create_pairing_code(child_id: int, request: Request, db: Session = Depends(get_db)):
    """The code is on this response only: it is stored as a hash."""
    codes = []
    refused = _change_children(request, db, lambda: codes.append(children.create_pairing_code(db, child_id)))
    return _children_page(request, db, code_for=child_id, code=codes[0]) if codes else refused


@router.post("/devices/{device_id}/revoke", response_class=HTMLResponse)
def revoke_device(device_id: int, request: Request, db: Session = Depends(get_db)):
    return _change_children(request, db, lambda: children.revoke_device(db, device_id))


@router.post("/children/{child_id}/age-band", response_class=HTMLResponse)
def confirm_age_band(child_id: int, request: Request, in_band: bool = Form(...), db: Session = Depends(get_db)):
    return _change_children(request, db, lambda: children.confirm_age_band(db, child_id, in_band=in_band))


# --- progress ----------------------------------------------------------------------------------

# EV-7: the parent never sees "Independent", which three lucky guesses can reach.
_STAGE_LABELS = {"Independent": "Early evidence", "Applied": "Used in a new way", "Retained": "Remembered later"}


@router.get("/children/{child_id}/progress", response_class=HTMLResponse)
def progress(child_id: int, request: Request, db: Session = Depends(get_db)):
    try:
        child = children.get_child(db, child_id)
    except LookupError:
        raise HTTPException(status_code=404, detail="Not found")
    plan, answers, names = play.plan(db, child), play.answers(db, child), play.skill_names(db)
    skills = []
    for name in sorted(plan.released | answers.keys(), key=packages.skill_order):
        state, rows = plan.skills[name], answers.get(name, [])
        skills.append({
            "id": name, "name": names[name], "stage": _STAGE_LABELS.get(state.stage, state.stage),
            "counts": play.counts(rows), "answers": rows, "needs_practice": state.needs_practice,
            "gap": plan.gaps.get(name), "missing_parts": sorted(state.missing_parts) if state.shown else [],
            "waiting_for": [names[p] for p in evidence.PREREQUISITES.get(name, ())
                            if plan.skills[p].independent_at is None],
            "due": state.delayed_due_at if state.delayed_due_at and state.delayed_due_at > clock.now() else None,
        })
    coming = play.next_activity(db, child, ignore_sitting=True)
    return templates.TemplateResponse(request, "learning_progress.html", {
        "child": child, "skills": skills, "offers": plan.offers, "next_code": coming and coming.code,
        "names": names, "released": len(plan.released),
        "reached": sum(1 for s in plan.released if plan.skills[s].independent_at is not None),
        "confirm_band": children.band_needs_confirming(child), "day": clock.learning_day,
    })


@router.post("/children/{child_id}/next")
def pick_next(child_id: int, code: str = Form(""), db: Session = Depends(get_db)):
    try:
        play.pick_next(db, child_id, code)
    except LookupError:
        raise HTTPException(status_code=404, detail="That activity is no longer available. Go back and reload.")
    return RedirectResponse(f"/api/learning/children/{child_id}/progress", status_code=303)


# --- export, delete and backups ------------------------------------------------------------------

_PRIVATE = {"Cache-Control": "no-store", "X-Content-Type-Options": "nosniff"}


def _child_or_404(db: Session, child_id: int) -> LearningChild:
    try:
        return children.get_child(db, child_id)
    except LookupError:
        raise HTTPException(status_code=404, detail="Not found")


@router.get("/children/{child_id}/export")
def export_child(child_id: int, db: Session = Depends(get_db)):
    _child_or_404(db, child_id)
    return JSONResponse(backup.export_child(db, child_id), headers={
        **_PRIVATE, "Content-Disposition": f'attachment; filename="learning-data-{child_id}-{clock.today().isoformat()}.json"'})


def _delete_page(request: Request, db: Session, child_id: int, *, error: str = "", status_code: int = 200):
    return templates.TemplateResponse(request, "learning_child_delete.html", {
        "child": _child_or_404(db, child_id), "key_name": backup.key_name, "error": error}, status_code=status_code)


@router.get("/children/{child_id}/delete", response_class=HTMLResponse)
def confirm_delete_child(child_id: int, request: Request, db: Session = Depends(get_db)):
    return _delete_page(request, db, child_id)


@router.post("/children/{child_id}/delete", response_class=HTMLResponse)
def delete_child(child_id: int, request: Request, alias: str = Form(""), spare_removed: bool = Form(False),
                 db: Session = Depends(get_db)):
    try:
        receipt = backup.delete_child(db, child_id, alias=alias, spare_removed=spare_removed)
    except LookupError:
        raise HTTPException(status_code=404, detail="Not found")
    except (children.ChildError, backup.BackupError, IntegrityError) as e:
        db.rollback()
        message = "This changed at the same moment: try again." if isinstance(e, IntegrityError) else str(e)
        return _delete_page(request, db, child_id, error=message, status_code=409)
    # The receipt goes in the query string, NOT the child's nickname: this is the one page whose URL
    # must not put their name into browser history. Row counts and the destroyed key code are not
    # identifying on their own.
    summary = ",".join(f"{k}={v}" for k, v in sorted(receipt.items()) if k != "key_code")
    return RedirectResponse(
        f"/api/learning/children?deleted={quote(summary)}&key={quote(str(receipt['key_code']))}",
        status_code=303,
    )


def _backups_page(request: Request, db: Session, *, error: str = "", status_code: int = 200):
    return templates.TemplateResponse(request, "learning_backups.html", {
        "children": db.query(LearningChild).order_by(LearningChild.id).all(), "backups": [p.name for p in backup.finished()],
        "last": backup.last_day(), "late": backup.is_late(), "folder": settings.learning_backup_dir,
        "keep_days": backup.KEEP_DAYS, "key_name": backup.key_name, "day": clock.learning_day,
        "error": error}, status_code=status_code)


@router.get("/backups", response_class=HTMLResponse)
def list_backups(request: Request, db: Session = Depends(get_db)):
    return _backups_page(request, db)


@router.post("/backups", response_class=HTMLResponse)
def back_up_now(request: Request, db: Session = Depends(get_db)):
    try:
        backup.back_up(db)
    except (backup.BackupError, OSError) as e:
        message = str(e) if isinstance(e, backup.BackupError) else "The folder could not be written."
        return _backups_page(request, db, error=f"No backup was made. {message}", status_code=409)
    return RedirectResponse("/api/learning/backups", status_code=303)


@router.post("/children/{child_id}/backup-key")
def download_backup_key(child_id: int, request: Request, db: Session = Depends(get_db)):
    """BAK-2. A POST, because it makes the key if there is none yet."""
    try:
        name, key = backup.spare_key(db, child_id)
    except LookupError:
        raise HTTPException(status_code=404, detail="Not found")
    except backup.BackupError as e:
        db.rollback()
        return _backups_page(request, db, error=str(e), status_code=409)
    return Response(key, media_type="application/octet-stream", headers={
        **_PRIVATE, "Content-Disposition": f'attachment; filename="{name}"'})


@router.post("/children/{child_id}/backup-key/saved", response_class=HTMLResponse)
def confirm_key_saved(child_id: int, request: Request, code: str = Form(""), db: Session = Depends(get_db)):
    try:
        backup.confirm_key_saved(db, child_id, code)
    except LookupError:
        raise HTTPException(status_code=404, detail="Not found")
    except children.ChildError as e:
        db.rollback()
        return _backups_page(request, db, error=str(e), status_code=409)
    return RedirectResponse("/api/learning/backups", status_code=303)
