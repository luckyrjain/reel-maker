"""The moving pictures of one beat: several short shots instead of one long clip.

A beat can last 20 seconds and more, and one picture for so long is dull, or repeats when the clip is
shorter than the beat. shot_count() says how many shots a beat gets, plan() which part of which clip each
one shows, and build() joins them into ONE file with ffmpeg. One file, because MoviePy keeps an ffmpeg
process open for every clip until the whole reel is written: forty of them would use up the memory.
"""
import logging
import math
import subprocess
from pathlib import Path
from typing import NamedTuple

_log = logging.getLogger(__name__)

MAX_SHOT_S = 4.0
MAX_CLIPS = 6          # different clips looked for, for one beat; a longer beat comes back to them
_ZOOM = 1.25           # when a clip follows itself: closer, so that the cut is seen as one
_TIMEOUT_S = 600


class Shot(NamedTuple):
    clip: int          # index into the clips
    start_s: float     # where in that clip
    length_s: float
    zoom: float


def shot_count(duration_s: float) -> int:
    """How many shots of 2 to 4 seconds; one for a beat of 4 seconds or less."""
    return max(1, math.ceil(duration_s / MAX_SHOT_S - 1e-6))


def clips_wanted(duration_s: float) -> int:
    return min(shot_count(duration_s), MAX_CLIPS)


def clip_length_needed(duration_s: float) -> float:
    """How long a clip has to be: a whole beat if it is alone, one shot otherwise."""
    return duration_s if clips_wanted(duration_s) == 1 else MAX_SHOT_S


def plan(clip_lengths: list[float], duration_s: float) -> list[Shot]:
    """The clips take turns. A clip that comes again goes on where it stopped, or starts again at its end."""
    count = shot_count(duration_s)
    length = duration_s / count
    position = [0.0] * len(clip_lengths)
    shots: list[Shot] = []
    for i in range(count):
        clip = i % len(clip_lengths)
        start = position[clip]
        if start + length > clip_lengths[clip] + 1e-6:
            start = 0.0
        position[clip] = start + length
        follows_itself = bool(shots) and shots[-1].clip == clip
        zoom = _ZOOM if follows_itself and shots[-1].zoom == 1.0 else 1.0
        shots.append(Shot(clip, start, length, zoom))
    return shots


def video_length(path: Path) -> float | None:
    """Seconds, or None when ffprobe finds no picture that can be played."""
    try:
        result = subprocess.run(
            ["ffprobe", "-v", "error", "-select_streams", "v:0",
             "-show_entries", "stream=codec_type,duration:format=duration", "-of", "default=nk=1:nw=1", str(path)],
            capture_output=True, text=True, timeout=30,
        )
        if "video" not in result.stdout.split():
            return None
        for line in result.stdout.split():
            try:
                seconds = float(line)
            except ValueError:          # "video", "N/A"
                continue
            if math.isfinite(seconds) and seconds > 0:
                return seconds
    except (OSError, subprocess.SubprocessError):
        _log.warning("ffprobe could not read %s", path.name, exc_info=True)
    return None


def build(clips: list[Path], duration_s: float, output: Path, *, width: int, height: int, fps: int) -> None:
    """Write `output`: `duration_s` of shots (and a little more, so that no reader runs out at the end),
    without sound, exactly width x height."""
    lengths = [(clip, video_length(clip)) for clip in clips]
    for clip, seconds in lengths:
        if seconds is None:
            _log.warning("Leaving out %s: it cannot be played", clip.name)
    good = [(clip, seconds) for clip, seconds in lengths if seconds is not None]
    if not good:
        raise ValueError(f"None of the clips can be played: {', '.join(c.name for c in clips)}")

    shots = plan([seconds for _, seconds in good], duration_s)
    args = ["ffmpeg", "-y", "-v", "error"]
    chains = []
    # The little more is part of the last shot. Padding the joined picture instead does nothing in ffmpeg 7.1,
    # the version in the app's own container, and a scene that is a hundredth too short fails the render.
    shots[-1] = shots[-1]._replace(length_s=shots[-1].length_s + 0.5)
    for i, shot in enumerate(shots):
        # -stream_loop: a clip shorter than its shot starts again instead of ending early
        args += ["-stream_loop", "-1", "-ss", f"{shot.start_s:.3f}", "-t", f"{shot.length_s + 0.5:.3f}",
                 "-i", str(good[shot.clip][0])]
        w, h = (2 * round(side * shot.zoom / 2) for side in (width, height))
        chains.append(
            f"[{i}:v:0]setpts=PTS-STARTPTS,fps={fps},"
            f"scale={w}:{h}:force_original_aspect_ratio=increase:"
            # one way to write colours for all: clips come with different ones, and the joined file names one
            f"out_color_matrix=bt709:out_range=tv,setparams=colorspace=bt709:range=tv,crop={width}:{height},setsar=1,format=yuv420p,"
            f"tpad=stop_mode=clone:stop_duration={shot.length_s:.3f},trim=duration={shot.length_s:.4f},"
            f"setpts=PTS-STARTPTS[s{i}]"
        )
    joined = "".join(f"[s{i}]" for i in range(len(shots)))
    chains.append(f"{joined}concat=n={len(shots)}:v=1:a=0[out]")
    args += ["-filter_complex", ";".join(chains), "-map", "[out]", "-an",
             "-c:v", "libx264", "-preset", "veryfast", "-crf", "17", "-r", str(fps), str(output)]
    result = subprocess.run(args, capture_output=True, text=True, timeout=_TIMEOUT_S)
    if result.returncode != 0:
        raise RuntimeError(f"Joining the shots failed (exit {result.returncode}): {result.stderr[-500:]}")
