import logging
import threading
from contextlib import asynccontextmanager

from fastapi import FastAPI, Request
from fastapi.exceptions import RequestValidationError
from fastapi.responses import HTMLResponse
from fastapi.exception_handlers import http_exception_handler, request_validation_exception_handler
from starlette.exceptions import HTTPException as StarletteHTTPException
from fastapi.staticfiles import StaticFiles

from api.auth import MIN_PASSWORD_LENGTH, OperatorAuthMiddleware, password_configured
from api.routers import reels, jobs, cuts, clips, cut_media, credentials, insights, learning
from engine.generation.llm import missing_models, refresh_missing_models, validate_configured_models
from engine.render.compositor import CURATED_TEXT_COLORS
from engine.render.tts import CURATED_EDGE_VOICES
from api.templating import templates

_log = logging.getLogger(__name__)


MODEL_CHECK_EVERY_S = 60 * 60
MODEL_RECHECK_S = 60  # while something is missing, so that the notice goes soon after it is put right


def _watch_models(stop: threading.Event):
    """A hosted model can be retired while the app runs, and nobody reads the log: what this finds is
    shown on every page. On a thread of its own, so a slow AI service holds up neither startup nor shutdown."""
    try:
        for warning in validate_configured_models():
            _log.warning("Startup model check: %s", warning)
    except Exception:
        _log.exception("Startup model check failed unexpectedly — continuing")
    while not stop.is_set():
        try:
            refresh_missing_models()
        except Exception:
            _log.exception("Model check failed unexpectedly")
        stop.wait(MODEL_RECHECK_S if missing_models() else MODEL_CHECK_EVERY_S)


@asynccontextmanager
async def lifespan(app: FastAPI):
    if not password_configured():
        _log.error("APP_PASSWORD is unset or under %d characters — every request will be refused",
                   MIN_PASSWORD_LENGTH)
    # Never blocks startup on a failure — this is visibility, not a hard gate: a dead LLM endpoint
    # shouldn't take down a server that's otherwise fine for browsing/reviewing existing reels.
    stop = threading.Event()
    watch = threading.Thread(target=_watch_models, args=(stop,), name="model-watch", daemon=True)
    watch.start()
    yield
    stop.set()
    watch.join(timeout=1)


app = FastAPI(title="Reel Maker", lifespan=lifespan)
app.add_middleware(OperatorAuthMiddleware)
app.mount("/static", StaticFiles(directory="ui/static"), name="static")

app.include_router(reels.router, prefix="/api")
app.include_router(jobs.router, prefix="/api")
app.include_router(cuts.router, prefix="/api")
app.include_router(clips.router, prefix="/api")
app.include_router(cut_media.router, prefix="/api")
app.include_router(credentials.router, prefix="/api")
app.include_router(insights.router, prefix="/api")
app.include_router(learning.router, prefix="/api")


_ERROR_HEADINGS = {
    403: "Not allowed",
    404: "Not found",
    409: "That has already moved on",
    422: "That request did not make sense",
    503: "The app could not reach something it needs",
}


# GET /api/jobs/{id} is this app's one JSON endpoint (everything else answers HTML fragments), so its
# errors must stay JSON. htmx also needs the JSON body: htmx-errors.js reads `detail` out of it.
_JSON_PATHS = ("/api/jobs",)


def _wants_json(request: Request) -> bool:
    return (request.headers.get("hx-request") == "true"
            or request.url.path.startswith(_JSON_PATHS))


def _error_page(request: Request, status_code: int, detail: str) -> HTMLResponse:
    return templates.TemplateResponse(
        request, "error.html",
        {"status_code": status_code,
         "heading": _ERROR_HEADINGS.get(status_code, "Something went wrong"),
         "detail": detail},
        status_code=status_code,
    )


@app.exception_handler(StarletteHTTPException)
async def http_error(request: Request, exc: StarletteHTTPException):
    """A plain page navigation that fails used to render raw JSON with no heading and no way back —
    clicking Connect with OAuth unconfigured, opening /api/reels/9999, an expired OAuth state. htmx
    requests keep the JSON body: htmx-errors.js parses `detail` out of it for its alert."""
    if _wants_json(request):
        return await http_exception_handler(request, exc)
    return _error_page(request, exc.status_code, str(exc.detail or ""))


@app.exception_handler(RequestValidationError)
async def validation_error(request: Request, exc: RequestValidationError):
    if _wants_json(request):
        return await request_validation_exception_handler(request, exc)
    return _error_page(request, 422, "A value in that request was missing or the wrong shape.")


@app.get("/", response_class=HTMLResponse)
async def index(request: Request):
    return templates.TemplateResponse(
        request, "index.html",
        {"tts_voices": CURATED_EDGE_VOICES, "text_colors": CURATED_TEXT_COLORS},
    )
