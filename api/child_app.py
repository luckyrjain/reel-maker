"""The child's app: a separate process that serves only released learning content.

Run it on its own port: `uvicorn api.child_app:app --port 8100 --no-access-log`. Rules are in
docs/specs/2026-12-learning-p0-build-spec.md, sections 2, 3, 6 and 12. It must never import an
operator, reel, credential or publishing router (NET-2; tests/test_child_app.py checks).

Plain HTML forms and no JavaScript, so nothing here can call out to another service.
"""
import secrets
from datetime import timedelta

from fastapi import Depends, FastAPI, Form, HTTPException, Request
from fastapi.exceptions import RequestValidationError
from fastapi.responses import HTMLResponse, RedirectResponse, Response
from fastapi.staticfiles import StaticFiles
from fastapi.templating import Jinja2Templates
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session
from starlette.datastructures import Headers, MutableHeaders
from starlette.exceptions import HTTPException as StarletteHTTPException
from starlette.responses import PlainTextResponse

from api.auth import is_cross_site
from api.config import settings
from api.db import get_db
from api.models import LearningChild
from engine.learning import children, clock, packages, play

COOKIE = "kls_device"
SECURITY_HEADERS = {
    "Content-Security-Policy": "default-src 'none'; img-src 'self'; media-src 'self'; style-src 'self'; "
                               "form-action 'self'; base-uri 'none'; frame-ancestors 'none'",
    "X-Content-Type-Options": "nosniff",
    "Referrer-Policy": "same-origin",  # "no-referrer" would send Origin: null and fail the cross-site check
    "Cache-Control": "private, no-store",
}


class ChildGuard:
    """NET-3, cross-site refusal and security headers for every response."""

    def __init__(self, app):
        self.app = app

    async def __call__(self, scope, receive, send):
        if scope["type"] == "lifespan":
            return await self.app(scope, receive, send)
        if scope["type"] != "http":
            return

        async def send_secured(message):
            if message["type"] == "http.response.start":
                headers = MutableHeaders(scope=message)
                for name, value in SECURITY_HEADERS.items():
                    headers.setdefault(name, value)
            await send(message)

        headers, app = Headers(scope=scope), self.app
        host = headers.get("host", "").lower().partition(":")[0]
        if host != settings.learning_child_host.lower():
            app = PlainTextResponse("Unknown address", status_code=400)
        elif scope["method"] not in {"GET", "HEAD"} and is_cross_site(headers):
            app = PlainTextResponse("Cross-site request refused", status_code=403)
        await app(scope, receive, send_secured)


app = FastAPI(title="Learning Studio", docs_url=None, redoc_url=None, openapi_url=None)
app.add_middleware(ChildGuard)
templates = Jinja2Templates(directory="ui/child/templates")
# The child's own words for a skill, never the curriculum's — see play.CHILD_SKILL_NAMES.
templates.env.filters["skill_name"] = play.CHILD_SKILL_NAMES.__getitem__
app.mount("/static", StaticFiles(directory="ui/child/static"), name="static")


def _page(request: Request, name: str, status_code: int = 200, **context) -> HTMLResponse:
    return templates.TemplateResponse(request, name, context, status_code=status_code)


def _go(path: str) -> RedirectResponse:
    return RedirectResponse(path, status_code=303)


def current_child(request: Request, db: Session = Depends(get_db)) -> LearningChild:
    """PAIR-4: the child comes from the device's token and from nowhere else."""
    try:
        return children.child_for_token(db, request.cookies.get(COOKIE, ""))
    except LookupError:
        raise HTTPException(status_code=401)


@app.exception_handler(StarletteHTTPException)
def http_error(request: Request, exc: StarletteHTTPException):
    if exc.status_code == 401:
        return _page(request, "pair.html", 401)
    return _page(request, "gone.html", exc.status_code)


@app.exception_handler(LookupError)
@app.exception_handler(packages.PackageError)
def not_found(request: Request, exc: Exception):
    """Unknown, revoked, not offered and another child's all look the same."""
    return _page(request, "gone.html", 404)


@app.exception_handler(RequestValidationError)
def malformed(request: Request, exc: RequestValidationError):
    return _page(request, "gone.html", 422)


@app.get("/")
def index():
    return _go("/home")


@app.post("/pair", response_class=HTMLResponse)
def pair(request: Request, code: str = Form(""), db: Session = Depends(get_db)):
    try:
        token = children.pair(db, code)
    except children.ChildError as e:
        return _page(request, "pair.html", 403, error=str(e))
    response = _go("/home")
    response.set_cookie(COOKIE, token, max_age=int(children.TOKEN_TTL.total_seconds()),
                        secure=True, httponly=True, samesite="strict")
    return response


@app.get("/home", response_class=HTMLResponse)
def home(request: Request, child: LearningChild = Depends(current_child), db: Session = Depends(get_db)):
    activity = play.next_activity(db, child)
    # With nothing to offer, the page must say WHICH nothing it is: a child who has finished today's
    # sitting and a child whose parent has released nothing read the same sentence very differently.
    return _page(request, "home.html", child=child, activity=activity, themes=play.themes(db),
                 practised_today=activity is None and play.practised_today(db, child))


@app.post("/theme")
def set_theme(theme: str = Form(""), child: LearningChild = Depends(current_child), db: Session = Depends(get_db)):
    play.set_theme(db, child, theme)
    return _go("/home")


@app.get("/journal", response_class=HTMLResponse)
def journal(request: Request, child: LearningChild = Depends(current_child), db: Session = Depends(get_db)):
    today = clock.today()
    return _page(request, "journal.html", days=play.journal(db, child),
                 activity=play.next_activity(db, child),
                 today=today, yesterday=today - timedelta(days=1))


@app.get("/media/{sha256}")
def media(sha256: str, request: Request, child: LearningChild = Depends(current_child),
          db: Session = Depends(get_db)):
    """One media part. Answers a byte range, because a lesson IS a video.

    Safari will not play — or will not let a child seek within — a multi-MB video served without
    range support; it asks for one range up front and gives up on a 200 carrying the whole file.
    The bytes are already in memory (they come from the package row), so this is a slice, not a
    streaming rewrite: the point is the 206 and the headers, not saving the read.
    """
    data = play.media(db, child, sha256)
    headers = {
        "Content-Security-Policy": "default-src 'none'; style-src 'unsafe-inline'; sandbox",
        "Accept-Ranges": "bytes",
    }
    media_type = packages.media_type(data)
    span = _byte_range(request.headers.get("range"), len(data))
    if span is None:
        return Response(data, media_type=media_type, headers=headers)
    start, end = span                      # inclusive, as HTTP counts them
    headers["Content-Range"] = f"bytes {start}-{end}/{len(data)}"
    return Response(data[start:end + 1], status_code=206, media_type=media_type, headers=headers)


def _byte_range(header: str | None, size: int) -> tuple[int, int] | None:
    """Parse one `Range: bytes=...` header into inclusive (start, end), or None to send it whole.

    Deliberately narrow: a single range only, which is all any browser asks a media element for.
    Anything else — several ranges, a unit that is not bytes, a start past the end, nonsense — is
    answered with the whole file rather than a 416, because a child losing their lesson to a header
    they did not send is worse than a slightly over-generous response.
    """
    if not header or size == 0:
        return None
    unit, _, spec = header.partition("=")
    if unit.strip().lower() != "bytes" or "," in spec:
        return None
    first, _, last = spec.strip().partition("-")
    try:
        if not first:                       # bytes=-500 — the last 500 bytes
            length = int(last)
            return (max(size - length, 0), size - 1) if length > 0 else None
        start = int(first)
        end = int(last) if last else size - 1
    except ValueError:
        return None
    end = min(end, size - 1)
    if start > end or start >= size:
        return None
    return start, end


def _activity_page(request: Request, db: Session, child: LearningChild, code: str, *, screen: int = 1,
                   notice: str = "", status_code: int = 200) -> HTMLResponse:
    page = play.view(db, child, code)
    if page["type"] == "LESSON":
        if not 1 <= screen <= len(page["scenes"]):
            raise LookupError("no such screen")
        return _page(request, "lesson.html", activity=page, screen=screen, scene=page["scenes"][screen - 1])
    return _page(request, "check.html", status_code, activity=page, notice=notice, key=secrets.token_urlsafe(16))


@app.get("/activities/{code}", response_class=HTMLResponse)
def show(code: str, request: Request, screen: int = 1, child: LearningChild = Depends(current_child),
         db: Session = Depends(get_db)):
    """Shows an activity already opened in this sitting, so reloading changes nothing."""
    return _activity_page(request, db, child, code, screen=screen)


@app.post("/activities/{code}/open")
def open_activity(code: str, child: LearningChild = Depends(current_child), db: Session = Depends(get_db)):
    play.open_activity(db, child, code)
    return _go(f"/activities/{code}")


@app.post("/activities/{code}/finish")
def finish(code: str, child: LearningChild = Depends(current_child), db: Session = Depends(get_db)):
    play.finish_lesson(db, child, code)
    return _go("/home")


@app.post("/activities/{code}/hint")
def hint(code: str, child: LearningChild = Depends(current_child), db: Session = Depends(get_db)):
    play.hint(db, child, code)
    return _go(f"/activities/{code}")


def _respond(request: Request, db: Session, child: LearningChild, code: str, action):
    child_id = child.id
    try:
        action()
    except (play.Conflict, IntegrityError):
        db.rollback()
        return _activity_page(request, db, children.get_child(db, child_id), code, status_code=409,
                              notice="You already answered this one.")
    return _go(f"/activities/{code}")


@app.post("/activities/{code}/answer")
def answer(code: str, request: Request, choice: int = Form(0), key: str = Form(""),
           child: LearningChild = Depends(current_child), db: Session = Depends(get_db)):
    try:
        return _respond(request, db, child, code, lambda: play.answer(db, child, code, choice=choice, key=key))
    except ValueError:
        return _activity_page(request, db, child, code, status_code=422, notice="Pick one answer first.")


@app.post("/activities/{code}/skip")
def skip(code: str, request: Request, child: LearningChild = Depends(current_child), db: Session = Depends(get_db)):
    return _respond(request, db, child, code, lambda: play.skip(db, child, code))
