"""One way to send a learning picture, recording or video, used by the child's app and the parent's screens."""
import re

from fastapi import Request
from fastapi.responses import Response

from engine.learning import packages

# The file can never act as a page of the app, whatever is inside it.
_HEADERS = {"X-Content-Type-Options": "nosniff", "Accept-Ranges": "bytes",
            "Content-Security-Policy": "default-src 'none'; style-src 'unsafe-inline'; sandbox"}


def media_response(request: Request, data: bytes) -> Response:
    """The whole file, or the part that was asked for: iPhones and iPads play a video only from a
    server that can send parts of it."""
    kind, size = packages.media_type(data), len(data)
    asked = re.fullmatch(r"bytes=([0-9]{0,15})-([0-9]{0,15})", request.headers.get("range", "").strip())
    # Several parts at once, or a condition we cannot check: the whole file is always a correct answer.
    if not asked or not any(asked.groups()) or "if-range" in request.headers:
        return Response(data, media_type=kind, headers=_HEADERS)
    first, last = asked.groups()
    if first:
        start, end = int(first), min(int(last) if last else size - 1, size - 1)
        if last and int(last) < start:
            return Response(data, media_type=kind, headers=_HEADERS)
    else:  # "bytes=-500": the last 500 bytes
        start, end = max(size - int(last), 0), size - 1
    if start > end:
        return Response(status_code=416, headers=_HEADERS | {"Content-Range": f"bytes */{size}"})
    return Response(data[start:end + 1], status_code=206, media_type=kind,
                    headers=_HEADERS | {"Content-Range": f"bytes {start}-{end}/{size}"})
