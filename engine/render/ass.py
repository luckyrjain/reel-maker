"""Lines in Hindi for the video, as a subtitle file that ffmpeg draws with libass.

The letters of Hindi join, and a vowel sign may stand before its letter. ffmpeg's `drawtext`, which draws
the English lines, does that in version 6.1 only: in 7.1 and 8.0 "कि" comes out as loose signs on top of each
other. libass is made for it, also in a line with both languages.
"""
from pathlib import Path

from PIL import ImageColor, ImageFont


def _time(seconds: float) -> str:
    hundredths = max(0, round(seconds * 100))
    return f"{hundredths // 360000}:{hundredths // 6000 % 60:02}:{hundredths // 100 % 60:02}.{hundredths % 100:02}"


def _text(line: str) -> str:
    """Nothing in a line may act as a command ({\\pos…}, \\N). A backslash is one only right before a letter."""
    return " ".join(line.replace("\\", "\\\u2060").replace("{", "\\{").split())


def write_ass(lines: list[tuple[str, float, float, int]], path: Path, *, font: str, color: str,
              width: int, height: int, top: int, stroke: int) -> None:
    """`lines` are (text, start, end, letter size). The font has one weight, which is thin next to the bold
    English one: a stroke in the color of the text makes up for it."""
    red, green, blue = ImageColor.getrgb(color)[:3]
    ink = f"&H00{blue:02X}{green:02X}{red:02X}"
    family = ImageFont.truetype(font, 20).getname()[0]
    events = []
    for text, start, end, size in lines:
        # a size here is the height of the whole line, not of the letter's square as elsewhere
        tall = sum(ImageFont.truetype(font, size).getmetrics())
        events.append(f"Dialogue: 0,{_time(start)},{_time(end)},line,,0,0,0,,"
                      f"{{\\pos({width // 2},{top})\\fs{tall}}}{_text(text)}")
    path.write_text("\n".join([
        "[Script Info]", "ScriptType: v4.00+", f"PlayResX: {width}", f"PlayResY: {height}", "WrapStyle: 2",
        "ScaledBorderAndShadow: yes", "", "[V4+ Styles]",
        "Format: Name, Fontname, Fontsize, PrimaryColour, SecondaryColour, OutlineColour, BackColour, Bold, Italic, Underline, "
        "StrikeOut, ScaleX, ScaleY, Spacing, Angle, BorderStyle, Outline, Shadow, Alignment, MarginL, MarginR, MarginV, Encoding",
        f"Style: line,{family},60,{ink},{ink},{ink},&H26000000,0,0,0,0,100,100,0,0,1,{stroke},2,8,0,0,0,1", "", "[Events]",
        "Format: Layer, Start, End, Style, Name, MarginL, MarginR, MarginV, Effect, Text", *events, "",
    ]), encoding="utf-8")


def ass_filter(path: Path, font: str) -> str:
    def quoted(value: str) -> str:
        return "'" + value.replace("\\", "\\\\").replace(":", "\\:").replace("'", "'\\\\\\''") + "'"
    # A Mac finds its own fonts by name; reading that whole folder would take long.
    folder = "" if font.startswith("/System/") else f":fontsdir={quoted(str(Path(font).parent))}"
    return f"ass=filename={quoted(str(path))}{folder}"
