"""Turns the scenes of a lesson into a video: clean slides with ready-made drawings, a voice and captions.

A scene is {"say": the spoken words, "show": what the slide holds}. SHOWS lists the kinds of slide; make_lesson.py
validates them. Things appear when the voice names them. The drawings are the Noto Color Emoji font, so any
picture the writer asks for is there without a download. Never imported by the child's app.
"""
import re
import subprocess
from functools import lru_cache
from pathlib import Path

from PIL import Image, ImageDraw, ImageFont

from engine.render.spoken_captions import load_words
from engine.render.tts import audio_duration

W, H, FPS = 1280, 720, 24
CAPTION = 125  # characters at a time
LEAD, TAIL, POP = 0.4, 0.9, 0.3   # seconds: before the voice, after it, and for a thing to appear
PAPER, INK, MUTED, CARD = "#fdfaf3", "#22313f", "#6b7280", "#ffffff"
ACCENTS = ("#7fb2d9", "#f2c879", "#f0a58f", "#9ccfa8")
SHOWS = ("points", "steps", "big", "count", "tens")
_FONTS = Path("/usr/share/fonts/truetype")
_EMOJI = _FONTS / "noto/NotoColorEmoji.ttf"
_EMOJI_PX = 109  # the one size this font has
_SPOKEN = ((r"\s*−\s*(?=\d)|\s−\s", " minus "), (r"\s*\+\s*", " plus "), (r"\s*×\s*", " times "), (r"\s*÷\s*", " divided by "),
           (r"\s*=\s*", " equals "))


class FontMissing(RuntimeError):
    pass


def operators(text: str) -> str:
    """3 x 4, 3 * 4 and 10 / 2 with the proper signs. 1/2 stays a fraction."""
    return re.sub(r"(?<=\d)\s+/\s+(?=\d)", " ÷ ", re.sub(r"(?<=\d)\s*[xX*]\s*(?=\d)", " × ", text))


_NUMBER = r"\d+(?:,\d{3})*(?:\.\d+)?"
_CALCULATION = re.compile(rf"(\b(?:what|how much) is\s+)?(?<!\d)(?<!\d[.,:])({_NUMBER}(?:\s*[-–−+×÷]\s*{_NUMBER})+)(?=(\s*=)?)", re.I)


def _hyphens(m: re.Match) -> str:
    """12-5 and 3+4-5 are sums; 7-9, 1939-1945 and 2024-25 are ranges: they go up, and nothing says that it is a sum."""
    chain = m[2]
    numbers = [float(n.replace(",", "")) for n in re.findall(_NUMBER, chain)]
    if re.fullmatch(r"\d{4}-\d\d-\d\d", chain):
        return m[0]  # a date
    a_sum = (m[1] or m[3] or re.search(r"[−+×÷]|\s-\s", chain) or len(numbers) > 2
             or (numbers[0] >= numbers[1] and not re.fullmatch(r"[12]\d{3}\s*[-–]\s*\d\d", chain)))
    return (m[1] or "") + re.sub(r"\s*[-–]\s*", " − " if a_sum else " to ", chain)


def spoken(text: str) -> str:
    """The words the voice should say for sums."""
    text = re.sub(r"(?<=\d:\d\d)\s*[-–]\s*(?=\d{1,2}:\d\d)", " to ", operators(text))
    text = _CALCULATION.sub(_hyphens, text)
    for pattern, word in _SPOKEN:
        text = re.sub(pattern, word, text)
    return text.strip()


@lru_cache(maxsize=64)
def _font(size: int, bold: bool = True) -> ImageFont.FreeTypeFont:
    for name in (f"andika/Andika-{'Bold' if bold else 'Regular'}.ttf", f"dejavu/DejaVuSans{'-Bold' if bold else ''}.ttf"):
        if (_FONTS / name).is_file():
            return ImageFont.truetype(str(_FONTS / name), size)
    raise FontMissing("The lesson fonts are not installed. Rebuild the app: docker compose build")


@lru_cache(maxsize=1)
def _emoji_font() -> ImageFont.FreeTypeFont:
    if not _EMOJI.is_file():
        raise FontMissing("The drawings are not installed. Rebuild the app: docker compose build")
    return ImageFont.truetype(str(_EMOJI), _EMOJI_PX, layout_engine=ImageFont.Layout.BASIC)


@lru_cache(maxsize=256)
def _drawing(emoji: str) -> Image.Image | None:
    if len(emoji) != 1 or ord(emoji) < 0x203C:
        return None
    canvas = Image.new("RGBA", (180, 180))
    ImageDraw.Draw(canvas).text((10, 10), emoji, font=_emoji_font(), embedded_color=True)
    box = canvas.getbbox()
    return canvas.crop(box) if box else None


def one_emoji(value) -> str | None:
    """The emoji as this font can draw it, or None. Only single ones: a joined one would come out as several."""
    if not isinstance(value, str):
        return None
    emoji = value.strip().replace("\ufe0f", "")
    return emoji if _drawing(emoji) is not None else None


# --- drawing ---------------------------------------------------------------------------------

def _paste(slide: Image.Image, emoji: str, x: float, y: float, size: float) -> None:
    art = _drawing(emoji)
    if art is None or size < 2:
        return
    k = size / max(art.size)
    art = art.resize((max(1, round(art.width * k)), max(1, round(art.height * k))), Image.LANCZOS)
    slide.paste(art, (round(x - art.width / 2), round(y - art.height / 2)), art)


def _wrap(text: str, font, width: float) -> list[str]:
    lines = [""]
    for word in text.split():
        longer = f"{lines[-1]} {word}".strip()
        if lines[-1] and font.getlength(longer) > width:
            lines.append(word)
        else:
            lines[-1] = longer
    return lines


def _fit(text: str, size: int, width: float, max_lines: int, bold: bool = True):
    while True:
        font = _font(size, bold)
        lines = _wrap(text, font, width)
        if size <= 18 or (len(lines) <= max_lines and all(font.getlength(line) <= width for line in lines)):
            return font, lines
        size -= 2


def _text(d: ImageDraw.ImageDraw, text: str, x: float, y: float, size: int, width: float, *, lines: int = 2,
          bold: bool = True, fill: str = INK) -> None:
    font, rows = _fit(text, size, width, lines, bold)
    step = font.size * 1.25
    for i, row in enumerate(rows):
        d.text((x, y + (i - (len(rows) - 1) / 2) * step), row, font=font, fill=fill, anchor="mm")


def _card(d, x, y, w, h, colour, k):
    w, h = w * k, h * k
    d.rounded_rectangle((x - w / 2, y - h / 2, x + w / 2, y + h / 2), radius=22, fill=CARD, outline=colour, width=6)


def parts(show: dict) -> int:
    """How many things on this slide appear one after another."""
    return {"points": lambda: len(show["items"]), "steps": lambda: len(show["items"]), "big": lambda: 1,
            "count": lambda: len(show["groups"]), "tens": lambda: len(show["numbers"])}[show["kind"]]()


def draw(show: dict, seen: tuple[float, ...], caption: str = "", title: str = "") -> Image.Image:
    """One frame. `seen` says how far each part has appeared, from 0 to 1."""
    slide = Image.new("RGB", (W, H), PAPER)
    d = ImageDraw.Draw(slide)
    if title:
        _text(d, title, W / 2, 46, 28, W - 120, lines=1, bold=False, fill=MUTED)
    kind, middle = show["kind"], 330
    if kind in ("points", "steps"):
        n = len(show["items"])
        gap = 56 if kind == "steps" else 28
        w = min(300, (W - 100 - gap * (n - 1)) / n)
        left = W / 2 - (n * w + (n - 1) * gap) / 2
        for i, (item, k) in enumerate(zip(show["items"], seen)):
            if k <= 0:
                continue
            x = left + w / 2 + i * (w + gap)
            if kind == "steps" and i:
                ax = x - w / 2 - gap / 2
                d.line((ax - 18, middle, ax + 10, middle), fill=INK, width=6)
                d.polygon([(ax + 20, middle), (ax + 6, middle - 12), (ax + 6, middle + 12)], fill=INK)
            _card(d, x, middle, w, 360, ACCENTS[i % 4], k)
            if k >= 1:
                _paste(slide, item["emoji"], x, middle - 60, min(150, w - 60)) if item.get("emoji") else None
                _text(d, item["text"], x, middle + (90 if item.get("emoji") else 0), 32, w - 32, lines=3)
    elif kind == "big":
        if show.get("emoji"):
            _paste(slide, show["emoji"], W / 2, 190, 170 * seen[0])
        if seen[0] >= 1:
            _text(d, show["text"], W / 2, middle + (80 if show.get("emoji") else 0), 92, W - 160, lines=2)
    elif kind == "count":
        groups = show["groups"]
        w = min(380, (W - 100 - 60 * (len(groups) - 1)) / len(groups))
        left = W / 2 - (len(groups) * w + 60 * (len(groups) - 1)) / 2
        for i, (n, k) in enumerate(zip(groups, seen)):
            if k <= 0:
                continue
            x = left + w / 2 + i * (w + 60)
            if i:
                _text(d, "+", x - w / 2 - 30, middle, 60, 60, lines=1)
            _card(d, x, middle, w, 330, ACCENTS[i % 4], k)
            if k >= 1:
                across = min(5, n)
                size = min(64, (w - 40) / across - 6)
                rows = (n - 1) // 5 + 1
                for j in range(n):
                    in_row = min(5, n - j // 5 * 5)
                    _paste(slide, show["emoji"], x + (j % 5 - (in_row - 1) / 2) * (size + 6),
                           middle - 30 + (j // 5 - (rows - 1) / 2) * (size + 12), size)
                _text(d, str(n), x, middle + 125, 46, w, lines=1)
    elif kind == "tens":
        _tens(d, show["numbers"], show.get("sign", "+"), seen, middle)
    if caption:
        _text(d, caption, W / 2, 632, 34, W - 140, lines=2, bold=False)
    return slide


def _tens(d, numbers, sign, seen, middle):
    """Rods of ten and single blocks."""
    cell = 24
    widths = [(n // 10) * (cell + 10) + (30 if n // 10 and n % 10 else 0) + ((n % 10 + 4) // 5) * (cell + 6) for n in numbers]
    x = W / 2 - (sum(widths) + 90 * (len(numbers) - 1)) / 2
    top = middle - 5 * cell
    for i, (n, w, k) in enumerate(zip(numbers, widths, seen)):
        if k > 0:
            if i:
                _text(d, sign, x - 45, middle, 60, 60, lines=1)
            for t in range(round(n // 10 * k)):
                for j in range(10):
                    d.rectangle((x + t * (cell + 10), top + j * cell, x + t * (cell + 10) + cell, top + (j + 1) * cell),
                                fill=ACCENTS[0], outline=INK, width=2)
            ox = x + (n // 10) * (cell + 10) + (20 if n // 10 else 0)
            for j in range(n % 10 if k >= 1 else 0):
                cx, cy = ox + j // 5 * (cell + 6), top + 10 * cell - (j % 5 + 1) * (cell + 6)
                d.rectangle((cx, cy, cx + cell, cy + cell), fill=ACCENTS[1], outline=INK, width=2)
            _text(d, str(n), x + w / 2, top + 10 * cell + 40, 42, 160, lines=1)
        x += w + 90


# --- timing ------------------------------------------------------------------------------------

def _plain(word: str) -> str:
    return re.sub(r"\W", "", word).casefold()


def _labels(show: dict) -> list[str]:
    kind = show["kind"]
    if kind in ("points", "steps"):
        return [item["text"] for item in show["items"]]
    return [str(n) for n in show["groups" if kind == "count" else "numbers"]] if kind != "big" else []


def appear_at(show: dict, words: list[tuple[str, float]], length: float) -> list[float]:
    """When each part appears: as the voice says its first word, or evenly spread. The first is there at once."""
    n = parts(show)
    times, position = [0.0], 0
    for i, label in enumerate(_labels(show)[:n]):
        wanted = next((w for w in map(_plain, spoken(label).split()) if len(w) > 2 or w.isdigit()), "")
        hit = next((j for j in range(position, len(words)) if wanted and _plain(words[j][0]) == wanted), None)
        if hit is not None:
            position = hit + 1
        if i:
            even = length * i / n
            times.append(max(times[-1] + POP, min(words[hit][1] if hit is not None else even, length - POP)))
    return times


def captions(say: str, words: list[tuple[str, float]], length: float) -> list[tuple[float, str]]:
    """(start, sentence). By the word times when they line up with the text, else by length."""
    sentences = [""]
    for word in operators(say).split():  # a long sentence comes in parts, so that the letters stay large
        ends = re.search(r"[.!?]$", sentences[-1]) and not re.search(r"\b(?:Dr|Mr|Mrs|Ms|St)\.$", sentences[-1])
        if sentences[-1] and (ends or len(sentences[-1]) + len(word) >= CAPTION):
            sentences.append(word)
        else:
            sentences[-1] = f"{sentences[-1]} {word}".strip()
    counts = [len(spoken(s).split()) for s in sentences]
    out, before = [], 0
    for sentence, count in zip(sentences, counts):
        exact = len(words) == sum(counts)
        out.append((words[before][1] if exact else length * before / max(1, sum(counts)), sentence))
        before += count
    return out


# --- the film -------------------------------------------------------------------------------------

def make(scenes: list[dict], title: str, voice, out: Path) -> Path:
    """`voice(text) -> Path` gives the recording of a text. Written whole or not at all."""
    tmp = out.with_name(f"{out.stem}.part.mp4")
    clips, starts, total = [], [], 0.0
    for scene in scenes:
        clip = voice(spoken(scene["say"]))
        length = audio_duration(clip)
        if not length:
            raise RuntimeError("a recording could not be read")
        clips.append((clip, length))
        starts.append(total)
        total += round((LEAD + clips[-1][1] + TAIL) * FPS) / FPS
    inputs = [arg for clip, _ in clips for arg in ("-i", str(clip))]
    sound = "".join(f"[{i + 1}:a]aresample=48000,adelay={round((s + LEAD) * 1000)}:all=1[a{i}];" for i, s in enumerate(starts))
    sound += "".join(f"[a{i}]" for i in range(len(clips)))
    sound += f"amix=inputs={len(clips)}:normalize=0,apad,atrim=0:{total:.3f},loudnorm=I=-18:TP=-2[a]"
    ff = subprocess.Popen(
        ["ffmpeg", "-y", "-loglevel", "error", "-f", "rawvideo", "-pix_fmt", "rgb24", "-s", f"{W}x{H}", "-r", str(FPS), "-i", "-",
         *inputs, "-filter_complex", sound, "-map", "0:v", "-map", "[a]", "-c:v", "libx264", "-preset", "veryfast", "-crf", "23",
         "-pix_fmt", "yuv420p", "-c:a", "aac", "-ar", "48000", "-b:a", "96k", "-movflags", "+faststart", str(tmp)],
        stdin=subprocess.PIPE, stderr=subprocess.PIPE)
    try:
        for scene, (clip, length) in zip(scenes, clips):
            words = load_words(clip)
            at, said = appear_at(scene["show"], words, length), captions(scene["say"], words, length)
            state = frame = None
            for n in range(round((LEAD + length + TAIL) * FPS)):
                t = n / FPS - LEAD
                now = (tuple(round(min(1.0, max(0.0, (t - a + POP) / POP)), 2) for a in at),
                       next((text for start, text in reversed(said) if t >= start - 0.1), said[0][1] if said else ""))
                if now != state:  # most frames repeat the one before
                    state, frame = now, draw(scene["show"], *now, title=title).tobytes()
                ff.stdin.write(frame)
        _, error = ff.communicate(timeout=300)
        if ff.returncode:
            raise RuntimeError(f"ffmpeg could not make the lesson video: {error.decode(errors='replace')[-300:]}")
        tmp.replace(out)
    except BrokenPipeError as e:
        raise RuntimeError(f"ffmpeg stopped: {ff.stderr.read().decode(errors='replace')[-300:]}") from e
    finally:
        if ff.poll() is None:
            ff.kill()
            ff.wait()
        tmp.unlink(missing_ok=True)
    return out
