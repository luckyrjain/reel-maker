"""Pure SRT (SubRip) caption file formatting.

Mirrors compositor.py's existing separation between "build a filter/data structure"
(pure, unit-testable) and "run ffmpeg" (subprocess, integration-tested): this module
does no I/O beyond the final write, no ffmpeg, no network, and its input is already
in the reel's absolute timeline — offset shifting is the caller's job
(`engine/render/compositor.py::composite_cut()`), not this module's. See
docs/specs/2026-09-srt-caption-export-system-design.md §3.2.
"""
from pathlib import Path

from engine.render.captions import CaptionSegment


def _format_timestamp(seconds: float) -> str:
    """Format seconds as SRT's `HH:MM:SS,mmm` timestamp."""
    total_ms = round(max(seconds, 0.0) * 1000)
    hours, rem_ms = divmod(total_ms, 3_600_000)
    minutes, rem_ms = divmod(rem_ms, 60_000)
    secs, millis = divmod(rem_ms, 1_000)
    return f"{hours:02d}:{minutes:02d}:{secs:02d},{millis:03d}"


def write_srt(cues: list[CaptionSegment], path: Path) -> Path | None:
    """Write `cues` to `path` in standard SRT format.

    Sequential numbering starting at 1, `HH:MM:SS,mmm --> HH:MM:SS,mmm` timestamp
    lines, a blank line between cues. Returns `path` on success, or `None` (writing
    nothing) when `cues` is empty — not an error, matches this module's existing
    "no Whisper installed" degrade-gracefully behavior elsewhere in this codebase.
    """
    if not cues:
        return None

    path.parent.mkdir(parents=True, exist_ok=True)

    blocks = []
    for i, cue in enumerate(cues, start=1):
        blocks.append(
            f"{i}\n"
            f"{_format_timestamp(cue.start_s)} --> {_format_timestamp(cue.end_s)}\n"
            f"{cue.text}\n"
        )

    path.write_text("\n".join(blocks), encoding="utf-8")
    return path


def srt_to_vtt(srt_text: str) -> str:
    """Convert SubRip text to WebVTT.

    A `<track>` element renders WebVTT and nothing else — a browser handed SubRip shows no captions
    at all, silently. The render writes `.srt` (which is what every editor and both publish targets
    want, and what the operator downloads), so the two in-browser consumers convert.

    The two formats differ in exactly three ways that matter here: the `WEBVTT` header, `,` rather
    than `.` as the decimal separator in a timestamp, and cue numbers being optional. Anything this
    does not recognise is passed through untouched rather than dropped, so a malformed input
    degrades to captions that are wrong rather than to no captions and no explanation.
    """
    lines = ["WEBVTT", ""]
    for raw in srt_text.replace("\r\n", "\n").replace("\r", "\n").split("\n"):
        line = raw.rstrip()
        if "-->" in line:
            # 00:00:01,250 --> 00:00:03,000   ->   00:00:01.250 --> 00:00:03.000
            left, _, right = line.partition("-->")
            line = f"{left.strip().replace(',', '.')} --> {right.strip().replace(',', '.')}"
        lines.append(line)
    return "\n".join(lines).rstrip("\n") + "\n"
