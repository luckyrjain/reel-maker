"""Single-operator login for every HTTP route, plus signed links for the one route a third
party must fetch.

HTTP Basic is deliberate: one operator, no user table, and the browser sends the login with
page loads, htmx calls, and <video> requests alike, so no template changes. It is only safe
over HTTPS or loopback, which is what docker-compose.yml's 127.0.0.1 binding and a tunnel's
HTTPS address provide.

Fails closed. There is no "allow localhost" shortcut: a tunnel (ngrok) forwards public
traffic from 127.0.0.1, so a loopback client address proves nothing.
"""
import base64
import binascii
import functools
import hashlib
import hmac
import re
import time
from urllib.parse import parse_qs, urlsplit

from starlette.datastructures import Headers, MutableHeaders
from starlette.responses import PlainTextResponse

from api.config import settings

MIN_PASSWORD_LENGTH = 16
SIGNED_VIDEO_TTL_S = 3600

# The provider redirects the browser here, on the public hostname, where the operator's
# login may not have been entered. The one-time `state` (api/oauth.py) guards it instead.
_OAUTH_CALLBACK = re.compile(r"/api/credentials/[a-z]+/callback")
_CUT_VIDEO = re.compile(r"/api/cuts/([0-9]+)/video")
_SAFE_METHODS = {"GET", "HEAD", "OPTIONS"}


def password_configured() -> bool:
    return len(settings.app_password) >= MIN_PASSWORD_LENGTH


@functools.lru_cache(maxsize=4)
def _signing_key(password: str) -> bytes:
    # Stretched: a signed link leaves this machine, so its signature must not be a cheap
    # way to test password guesses offline.
    return hashlib.scrypt(password.encode(), salt=b"reel-maker/video-link/v1", n=2**14, r=8, p=1)


def _video_signature(cut_id: int, expires: int) -> str:
    message = f"{cut_id}:{expires}".encode()
    return hmac.new(_signing_key(settings.app_password), message, hashlib.sha256).hexdigest()


def signed_video_path(cut_id: int, now: float | None = None) -> str:
    """Path to a cut's video that works without the login for SIGNED_VIDEO_TTL_S."""
    if not password_configured():
        raise ValueError(f"Set APP_PASSWORD ({MIN_PASSWORD_LENGTH}+ characters) before publishing to Instagram")
    expires = int(time.time() if now is None else now) + SIGNED_VIDEO_TTL_S
    return f"/api/cuts/{cut_id}/video?expires={expires}&signature={_video_signature(cut_id, expires)}"


def _has_valid_video_signature(path: str, query: str) -> bool:
    match = _CUT_VIDEO.fullmatch(path)
    if not match:
        return False
    params = parse_qs(query)
    expires, signature = params.get("expires", [""])[0], params.get("signature", [""])[0]
    if not re.fullmatch(r"[0-9]{1,12}", expires) or int(expires) < time.time():
        return False
    expected = _video_signature(int(match[1]), int(expires))
    return hmac.compare_digest(expected.encode(), signature.encode("utf-8", "replace"))


def _has_valid_login(header: str) -> bool:
    scheme, _, encoded = header.partition(" ")
    if scheme.lower() != "basic":
        return False
    try:
        _, separator, password = base64.b64decode(encoded, validate=True).partition(b":")
    except (binascii.Error, ValueError):
        return False
    # Any username is accepted: there is one operator, so it would add nothing.
    return bool(separator) and hmac.compare_digest(password, settings.app_password.encode())


def is_cross_site(headers: Headers) -> bool:
    """Browsers attach a saved Basic login to requests other sites trigger, so a state-changing
    request must come from this app's own pages. Clients that send neither header (curl) are
    not browsers and carry no ambient login."""
    if headers.get("sec-fetch-site", "same-origin") not in {"same-origin", "none"}:
        return True
    origin = headers.get("origin")
    return origin is not None and urlsplit(origin).netloc.lower() != headers.get("host", "").lower()


class OperatorAuthMiddleware:
    """Wraps the whole app, so a router or static mount added later is protected by default."""

    def __init__(self, app):
        self.app = app

    async def __call__(self, scope, receive, send):
        if scope["type"] == "lifespan":
            return await self.app(scope, receive, send)
        if scope["type"] != "http":
            return  # no websocket routes exist; never accept one unauthenticated
        async def send_unframed(message):
            """No other page may show this app inside itself and have the operator click in it unseen."""
            if message["type"] == "http.response.start":
                headers = MutableHeaders(scope=message)
                headers.setdefault("X-Frame-Options", "DENY")
                headers.setdefault("Content-Security-Policy", "frame-ancestors 'none'")
                headers.setdefault("X-Content-Type-Options", "nosniff")
            await send(message)

        refusal = self._refusal(scope)
        await (refusal or self.app)(scope, receive, send_unframed)

    @staticmethod
    def _refusal(scope) -> PlainTextResponse | None:
        headers, method, path = Headers(scope=scope), scope["method"], scope["path"]
        if not password_configured():
            return PlainTextResponse(
                f"Locked: set APP_PASSWORD ({MIN_PASSWORD_LENGTH}+ characters) in .env and restart.",
                status_code=503,
            )
        if method in {"GET", "HEAD"}:
            query = scope.get("query_string", b"").decode("latin-1")
            if _OAUTH_CALLBACK.fullmatch(path) or _has_valid_video_signature(path, query):
                return None
        if not _has_valid_login(headers.get("authorization", "")):
            return PlainTextResponse(
                "Login required", status_code=401,
                headers={"WWW-Authenticate": 'Basic realm="Reel Maker", charset="UTF-8"'},
            )
        if method not in _SAFE_METHODS and is_cross_site(headers):
            return PlainTextResponse("Cross-site request refused", status_code=403)
        return None
