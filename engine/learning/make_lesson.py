"""Makes a lesson from a topic the parent types: one video, a recap, a paper activity and questions (MAKE-1 to MAKE-6).

An LLM writes a draft, code checks its shape and its sums, and the LLM answers the questions without the key and reads
the whole for mistakes. A draft with problems is written again. What comes out goes through packages.import_bundle() and
packages.record_ai_check(), like anything made elsewhere, and waits for the parent.

Runs in the worker. Nothing about a child is ever sent: only the topic and the parent's notes. Never import this from
packages.py, play.py or children.py: the child's app must not be able to load it (tests/test_child_app.py).
"""
import hashlib
import io
import json
import logging
import re
import zipfile
from dataclasses import dataclass, field
from fractions import Fraction
from pathlib import Path

import httpx
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from api.config import settings
from api.models import LearningChapter, LearningLesson, LearningPackage
from engine.generation.llm import get_enrichment_provider
from engine.hidden_text import strip_tag_chars
from engine.learning import clock, courses, lesson_video, packages
from engine.learning.packages import PackageError

log = logging.getLogger(__name__)

VOICE, RATE = "en-IN-NeerjaNeural", "-10%"
KINDS = {"S": "A school topic", "T": "A family topic: someone who knows it has to check it"}
WANTED = {"ACQUIRE": 6, "TRANSFER": 2, "DELAYED": 2}   # asked for: two wrong answers must not use up the practice
PER_VERSION = 12                 # question numbers kept for each version of a lesson
MAX_VERSIONS, KEPT_FOR_CHANGES = courses.MAX_VERSIONS, courses.KEPT_FOR_CHANGES
ATTEMPTS = 3
LONGEST_WORD = 20
SPOKEN = 400                     # the schema's limit for what is read aloud on one screen
MAX_RUNTIME_S, STALE = courses.MAX_RUNTIME_S, courses.STALE
SCENES = (4, 7)
# What the voice and the slides can show. A model sometimes slips in other scripts or symbols.
_READABLE = re.compile(r"[A-Za-z0-9À-ňŊ-ž .,;:!?'\"“”‘’()&%/+=×÷−–—…°½¼¾₹$<>-]+")
_NOTE = ", or its remainder is not written as \"remainder 1\""
_CHAIN = r"\d{1,9}(?:\s*[+\-−–×÷]\s*\d{1,9})"
# Sides of whole numbers joined by =: not a part of a longer sum or of 2.5.
_SUM = re.compile(rf"(?<![\d.,/])(?<![+\-−–×÷=])(?<![+\-−–×÷=]\s){_CHAIN}*(?:\s*=\s*{_CHAIN}*)+(?!\d|[.,/]\d|\s*[+\-−–×÷=]\s*\d)")
# What may follow 7 ÷ 2 = 3: "remainder 1", "with 1 left over", "and 1 sweet is left". The writer is told to use the first.
_REMAINDER = re.compile(r"[\s,(]*(?:and\s+|with\s+)?(?:a\s+)?(?:remainder\s*(?:of\s+|is\s+)?(\d+)|leaving\s+(\d+)"
                        r"|(\d+)(?:\s+\w+){0,2}\s+left(?:over)?\b)(?![\d.,/]*[\d½¼¾]|\s*=)", re.I)
# The voice cannot know whether a hyphen between numbers means "minus" or "to".
_HYPHEN_SUM = re.compile(r"(?<![\d.,:])\d[\d,.]*(?:\s*[-–—−+×÷]\s*\d[\d,.]*)+(?=\s*=)")
_UNCLEAR = re.compile(r"[\d½¼¾)](?:\s?[A-Za-z%°]{1,3})?\s*[-–—]\s*[$₹(]*[\d½¼¾?]|^(?=.*[\d½¼¾]).*\s[-–—]\s")
_ASKED_SUM = re.compile(rf"(?:what is|how much is)?\s*({_CHAIN}+)\s*(?:=\s*)?\??", re.I)


# For a family topic only these drawings are used (hexadecimal, ends included): weather, plants, food, animals, buildings, things.
_NO_PEOPLE = [tuple(int(x, 16) for x in span.split("-")) for span in (
    "2600-2604 2614-2615 2618-2618 2693-2693 26A1-26A1 26C4-26C4 26C5-26C5 26EA-26EA 26F0-26F2 26F5-26F5 2705-2705 2728-2728 2744-2744 2764-2764 "
    "2B50-2B50 1F300-1F319 1F31F-1F37F 1F380-1F384 1F386-1F38D 1F38F-1F393 1F3A8-1F3A8 1F3B5-1F3B7 1F3E0-1F3F0 1F3FA-1F3FA 1F400-1F43F "
    "1F451-1F451 1F48E-1F48E 1F499-1F49C 1F4A7-1F4A7 1F4D0-1F4DA 1F4FF-1F4FF 1F514-1F514 1F525-1F525 1F54A-1F54D 1F56F-1F570 1F5FA-1F5FC "
    "1F6A9-1F6A9 1F6D5-1F6D5 1F950-1F96F 1F980-1F9AE 1F9E1-1F9E1 1F9ED-1F9ED 1FA94-1FA94 1FAB0-1FABD 1FAD0-1FADB").split()]


# Never drawn in any lesson: weapons, drink, tobacco, rude signs.
_NEVER = frozenset(map(chr, (0x1F595, 0x1F52B, 0x1F5E1, 0x2694, 0x1F4A3, 0x1F6AC, 0x1F51E, 0x2620, 0x1F376, 0x1F377, 0x1F378, 0x1F379, 0x1F37A,
                             0x1F37B, 0x1F37E, 0x1F942, 0x1F943)))
# Words that point to a place in the list of options.
_PLACE = re.compile(r"\b(?:[Oo]ption|[Cc]hoice)s? ?(?:[1-3]|[A-Ca-c])\b|\b[Aa]nswer [A-C]\b"
                    r"|\b(?:[Ff]irst|[Ss]econd|[Tt]hird|[Ll]ast|[Mm]iddle) (?:option|answer|choice)\b")
_ABOUT_OTHERS = re.compile(r"(?:all|none|both|any|neither) of (?:the|these|them|those)\b.*|both (?:\d|[a-c]) and (?:\d|[a-c])", re.I)
# What a polite checker writes when it has found nothing.
_NOTHING = re.compile(r"(?:none|n/?a|null|nil|nothing|empty|[-–—]+|no(?: \w+){0,3} (?:problem|issue|mistake|error|concern)s?(?: (?:found|here|at all|detected))*"
                      r"|(?:(?:it|this|all|everything|(?:the|this) (?:question|lesson))(?:'s| is| are| looks)? )?(?:fine|ok|okay|good|correct|clear|well))[.! ]*", re.I)


class Rejected(ValueError):
    """The draft cannot be used. The message goes back to the writer."""


class Replaced(Exception):
    """A later run does this work now."""


# --- asking for a lesson ----------------------------------------------------------------------

def _line(value: str, name: str, limit: int, *, required: bool = True) -> str:
    value = packages.printable(strip_tag_chars(value)).strip()
    if (required and not value) or len(value) > limit:
        raise PackageError(f"{name} is required (up to {limit} characters)" if required else f"{name} may have up to {limit} characters")
    return value


def request(db: Session, *, topic: str, kind: str, brief: str = "", level: int = 1, chapter: LearningChapter | None = None) -> LearningLesson:
    """MAKE-1. Gives the topic a number of its own, which it keeps (TOP-2)."""
    topic = " ".join(_line(topic, "The topic", 60).split())
    if kind not in KINDS:
        raise PackageError("choose what kind of topic this is")
    if not _READABLE.fullmatch(topic):
        raise PackageError("write the topic in English letters, so that the voice can read it")
    brief = _line(brief, "What it should teach", 5000 if chapter else 2000, required=False)  # a chapter's has the course's in it
    for _ in range(5):
        try:
            return _add(db, topic, kind, brief, level, chapter)
        except IntegrityError:
            db.rollback()  # another request took this number at the same moment
    raise PackageError("too much is happening at once: try again")


def _add(db: Session, topic: str, kind: str, brief: str, level: int, chapter: LearningChapter | None) -> LearningLesson:
    names = packages.topic_names(db)
    rows = db.query(LearningLesson).all()
    names |= {row.skill: row.topic for row in rows}
    live = set(packages.topic_names(db, live=True)) | {
        r.skill for r in rows if r.status in ("queued", "working")}
    same = next((skill for skill, name in names.items() if name.casefold() == topic.casefold() and skill in live), None)
    if same:
        raise PackageError(f"there is already a lesson called \"{names[same]}\" ({same}): open it below, or choose another name")
    number = next((n for n in range(1, 10000) if f"{kind}{n:02}" not in names), None)
    if number is None:
        raise PackageError("all 9999 numbers for this kind of topic are used")
    row = LearningLesson(skill=f"{kind}{number:02}", topic=topic, brief=brief, level=level, version=0, status="queued",
                         step="Waiting to start", updated_at=(now := clock.now()), created_at=now)
    db.add(row)
    if chapter is not None:
        chapter.skill = row.skill
    db.commit()
    return row


def latest(db: Session, skill: str) -> LearningLesson | None:
    return db.query(LearningLesson).filter(LearningLesson.skill == skill).order_by(LearningLesson.id.desc()).first()


def _newest_locked(db: Session, skill: str) -> LearningLesson | None:
    """So that of two decisions about a lesson the second one sees the first."""
    while (row := latest(db, skill)) is not None:
        db.query(LearningLesson).filter(LearningLesson.id == row.id).with_for_update().populate_existing().one_or_none()
        if latest(db, skill) is row:
            break
    return row


def _not_in_use(db: Session, skill: str) -> None:
    if db.query(LearningPackage).filter(LearningPackage.skill == skill, LearningPackage.status == "released").first():
        raise PackageError("this lesson is in use: make a new one with another name instead")


def change(db: Session, skill: str, note: str) -> LearningLesson:
    """MAKE-5. A new version of a lesson that is not in use yet. The old one stays until the new one is there."""
    note = _line(note, "What to change", 2000)
    last = _written(db, skill)
    newest = _newest_locked(db, skill)
    if last is None:
        raise PackageError("only a lesson that was made here can be changed here")
    if newest.status in ("queued", "working"):
        raise PackageError("this lesson is being made right now")
    _not_in_use(db, skill)
    if newest.version >= MAX_VERSIONS:
        raise PackageError("this lesson was changed many times already: make a new one with another name")
    row = LearningLesson(skill=skill, topic=last.topic, brief=last.brief, level=last.level, note=note, version=newest.version + 1, draft=last.draft,
                         status="queued", step="Waiting to start", updated_at=(now := clock.now()), created_at=now)
    db.add(row)
    db.commit()
    return row


def _written(db: Session, skill: str) -> LearningLesson | None:
    """The last attempt that has the text of the lesson."""
    return db.query(LearningLesson).filter(
        LearningLesson.skill == skill, LearningLesson.draft.isnot(None)).order_by(LearningLesson.id.desc()).first()


def has_text(db: Session, skill: str) -> bool:
    """Whether it can be written again with a change."""
    return _written(db, skill) is not None


def can_have_more(db: Session, skill: str) -> bool:
    """MAKE-9. Whether new questions can be made for this lesson now."""
    newest, rows = latest(db, skill), packages.of_skill(db, skill)
    return (newest is not None and newest.version < MAX_VERSIONS - KEPT_FOR_CHANGES and _written(db, skill) is not None
            and (newest.status not in ("queued", "working")) and any(p.type == "LESSON" and p.status == "released" for p in rows)
            and not packages.can_wait_for_parent(db, rows))


def request_more(db: Session, skill: str) -> LearningLesson:
    """MAKE-9. New questions for a lesson in use, which itself stays as it is."""
    newest = _newest_locked(db, skill)
    if not can_have_more(db, skill):
        raise PackageError("new questions cannot be made now: the lesson has to be made here and in use, and nothing of it may be waiting for you")
    last = _written(db, skill)
    row = LearningLesson(skill=skill, topic=last.topic, brief=last.brief, level=last.level, version=newest.version + 1, draft=last.draft, more=True,
                         status="queued", step="Waiting to start", updated_at=(now := clock.now()), created_at=now)
    db.add(row)
    db.commit()
    return row


def is_stuck(row: LearningLesson) -> bool:
    """The computer or the worker was switched off half way."""
    return row.status in ("queued", "working") and clock.now() - clock.aware(row.updated_at) > STALE


def retry(db: Session, skill: str) -> LearningLesson:
    row = _newest_locked(db, skill)
    if row is None:
        raise LookupError("lesson not found")
    if not (row.status == "failed" or is_stuck(row)):
        raise PackageError("this lesson cannot be started again")
    if not row.more:
        _not_in_use(db, skill)
    elif not any(p.type == "LESSON" and p.status == "released" for p in packages.of_skill(db, skill)):
        raise PackageError("the lesson was stopped: new questions for it cannot be made any more")
    row.status, row.step, row.error, row.updated_at = "queued", "Waiting to start", None, clock.now()
    db.commit()
    return row


# --- the draft --------------------------------------------------------------------------------------

_WRITER = """You write short lessons for one child aged 7 to 9 in India who learns English at school.
Rules:
- Short sentences, common words, a warm and calm voice. Explain any new word. British spelling.
- Only facts that you are sure of and that any schoolbook would agree with. If you are not sure, leave it out.
- Nothing frightening, violent or commercial. No real living people. Do not talk about the child's own family or data.
- Do not use the word "born": the voice says it badly. Write sums with + − × ÷ = and digits, and a range as "7 to 9", never with a hyphen,
  and a remainder as "7 ÷ 2 = 3 remainder 1". English letters only.
Answer with one JSON object:
{"scenes": [{"say": "what the voice says, 2 to 4 sentences, up to 300 characters", "show": SHOW}, ...],
 "remember": "the main idea in one or two sentences",
 "activity": "something to do on paper or at home, no screen, up to 200 characters",
 "questions": [{"role": "ACQUIRE", "prompt": "...", "options": ["...", "...", "..."], "correct": 1, "hint": "...", "explanation": "..."}, ...]}
SHOW is what the slide shows while the voice speaks. One of:
 {"kind": "big", "text": "up to 40 characters", "emoji": "🦋"}
 {"kind": "points", "items": [{"emoji": "🥚", "text": "Egg"}, ...]}   2 to 4 things, text up to 24 characters
 {"kind": "steps", "items": [...]}   the same, for things that happen in this order
 {"kind": "count", "emoji": "🍎", "groups": [3, 4]}   1 to 3 groups of 1 to 10, shown with + between them
 {"kind": "tens", "numbers": [23, 14], "sign": "+"}   1 or 2 numbers up to 99 as rods of ten and single blocks; sign + or −
Use one single, common emoji each time. Name the things in "say" in the order in which they are shown.
Make 4 to 7 scenes: why it matters, the idea step by step, one or two worked examples, and a short summary.
Make 10 questions: 6 with role "ACQUIRE" (directly about the lesson), 2 with "TRANSFER" (the same idea in a new, everyday
situation) and 2 with "DELAYED" (the whole idea, asked in another way for a week later). Each has exactly 3 different
options up to 60 characters, and exactly one is right. "correct" is its place: 1, 2 or 3. Vary the place. The lesson must teach what the
questions ask. The wrong options are mistakes a child could make, not jokes. The hint helps without giving the answer.
The explanation says why the right answer is right. The options are shown in any order: never write "option 2", "the first answer",
"all of the above" or "both 1 and 3". Make the three options about equally long. For a gap in a question write … . No question may need a picture, and none may repeat an example from the lesson."""

_MORE = """This time the lesson is there already and stays as it is. A child has used up its questions and needs new ones.
Write only the questions, by the same rules: {"questions": [...]}. They ask about the same lesson, in other words and with other examples
and numbers than the questions that were asked already."""

_FAMILY = """This topic belongs to the family, for example its traditions. Be respectful and use only what is widely agreed within it.
Leave out what differs between groups. Never show people, faces or holy persons: only things, animals, plants and places."""

# What changes with the level. The first one is what the texts above and below say.
_LEVELS = {2: """This lesson is for a child who already knows the basics. Go deeper: say why and how, not only what. Use the proper words
and explain each once. Make 6 or 7 scenes. The TRANSFER and DELAYED questions need two steps of thinking.""",
           3: """This lesson is for a child who knows this subject well. Explain causes, how things depend on each other, and one limit or
exception that schoolbooks name. Use the proper words and explain each once. Make 6 or 7 scenes. Most questions need two or three steps
of thinking."""}

_SOLVER = """A child aged 7 to 9 is asked these questions after the lesson below. Work out each answer yourself, step by step.
Answer with one JSON object: {"answers": [{"question": 1, "answer": 2, "problem": ""}, ...]}
"answer" is the number of the one right option, or null if none or more than one is right. "problem" says in one sentence
what is wrong with the question, such as two right options or something the lesson does not teach. Leave it empty if it is fine."""

_REVIEWER = """You check a lesson for a child aged 7 to 9 before the parent sees it. Look for: wrong facts, wrong sums, an answer key that is
wrong, a hint that gives the answer away, an explanation that does not fit, words that are too hard and not explained, anything unsuitable or
disrespectful, a slide that does not fit what is said, and a rule or warning from the topic text that is missing or changed. Be strict
with advice on health and safety: it must be complete, and safe for a child who follows it. The options are shown in any order.
A "count" slide shows its groups with + between them, "tens" shows numbers with the sign, "steps" shows things one after the other.
Report real mistakes only, not matters of taste.
Answer with one JSON object: {"problems": [{"question": 3, "problem": "one sentence"}, {"question": null, "problem": "..."}]}
Use null for the lesson itself. If all is well: {"problems": []}"""


def _for(level: int, text: str) -> str:
    return text.replace("aged 7 to 9", f"aged {courses.LEVELS[level]}")


def _ask(llm, *messages: str) -> dict:
    """The first text is the instruction. Tags of the user's making cannot end it: everything else is user content."""
    reply = llm.complete([{"role": "system", "content": messages[0]}] + [{"role": "user", "content": m} for m in messages[1:]], json_mode=True)
    try:
        # Some models think aloud or add a code fence, even when asked for JSON.
        reply = re.sub(r"<think>.*?</think>", "", reply, flags=re.S)
        data = json.loads(reply[reply.index("{"):reply.rindex("}") + 1])
    except (ValueError, TypeError) as e:
        raise Rejected("The answer was not one JSON object.") from e
    if not isinstance(data, dict):
        raise Rejected("The answer was not one JSON object.")
    return _tidy(data)


def _tidy(value):
    if isinstance(value, str):
        return packages.printable(value)
    if isinstance(value, list):
        return [_tidy(v) for v in value]
    return {_tidy(k): _tidy(v) for k, v in value.items()} if isinstance(value, dict) else value


def _string(value, where: str, limit: int, on_slide: bool = False) -> str:
    if not isinstance(value, str) or not value.strip():
        raise Rejected(f"{where} is missing.")
    value = re.sub(r"_+", "…", " ".join(value.split()))  # a gap to fill in
    if len(value) > limit:
        raise Rejected(f"{where} is too long: {len(value)} characters, the limit is {limit}.")
    value = _HYPHEN_SUM.sub(lambda m: re.sub(r"\s*[-–—]\s*", " − ", m[0]), value)
    if _UNCLEAR.search(value):
        raise Rejected(f"{where}: write − for minus, and the word \"to\" for a range such as 7 to 9. For a pause write a comma.")
    if on_slide and max(map(len, value.split())) > LONGEST_WORD:
        raise Rejected(f"{where} has a word that is too long for the slides.")
    odd = _READABLE.sub("", value)
    if odd:
        raise Rejected(f"{where} has characters that cannot be read aloud: {odd[:10]}")
    return value


def _emoji(value, family: bool) -> str | None:
    """A drawing that is missing from the font or not allowed is left out, never a reason to refuse the draft."""
    emoji = lesson_video.one_emoji(value)
    return None if emoji is None or emoji in _NEVER or (family and not any(a <= ord(emoji) <= b for a, b in _NO_PEOPLE)) else emoji


def _number(value):
    """Models write 2 and "2"."""
    return int(value) if isinstance(value, str) and re.fullmatch("[0-9]{1,3}", value.strip()) else value


def _whole(values, where: str, most: int, low: int, high: int) -> list[int]:
    if (not isinstance(values, list) or not 1 <= len(values) <= most
            or any(type(v) is not int or not low <= v <= high for v in values)):
        raise Rejected(f"{where}: give 1 to {most} whole numbers from {low} to {high}.")
    return values


def _show(show, where: str, family: bool) -> dict:
    kind = show.get("kind") if isinstance(show, dict) else None
    if kind not in lesson_video.SHOWS:
        raise Rejected(f"{where}: \"show\" needs one of the kinds {', '.join(lesson_video.SHOWS)}.")
    if kind == "big":
        return {"kind": kind, "text": _string(show.get("text"), where, 60, True), "emoji": _emoji(show.get("emoji"), family)}
    if kind == "tens":
        sign = "−" if show.get("sign") in ("-", "−", "–") else "+"
        return {"kind": kind, "numbers": _whole(show.get("numbers"), where, 2, 1, 99), "sign": sign}
    if kind == "count":
        emoji = _emoji(show.get("emoji"), family)
        if emoji is None:
            raise Rejected(f"{where}: this picture cannot be drawn. Use one common emoji of a thing.")
        return {"kind": kind, "emoji": emoji, "groups": _whole(show.get("groups"), where, 3, 1, 10)}
    items = show.get("items")
    if not isinstance(items, list) or not 2 <= len(items) <= 4 or not all(isinstance(i, dict) for i in items):
        raise Rejected(f"{where}: give 2 to 4 items.")
    return {"kind": kind, "items": [{"text": _string(i.get("text"), where, 40, True), "emoji": _emoji(i.get("emoji"), family)} for i in items]}


class _Problems(list):
    """Collects every reason instead of stopping at the first."""
    def keep(self, read, *args):
        try:
            return read(*args)
        except Rejected as e:
            self.append(str(e))


def _with_new_questions(draft: dict, data: dict) -> dict:
    problems = _Problems()
    questions = _questions(data, problems)
    if problems:
        raise Rejected(" ".join(problems))
    return draft | {"questions": questions}


def clean(data: dict, *, family: bool) -> dict:
    """MAKE-2. The draft with only what we asked for in it, or Rejected with every reason found."""
    problems = _Problems()
    keep, scenes = problems.keep, []
    raw = data.get("scenes")
    if not isinstance(raw, list) or not SCENES[0] <= len(raw) <= SCENES[1] or not all(isinstance(s, dict) for s in raw):
        problems.append(f"Give {SCENES[0]} to {SCENES[1]} scenes.")
        raw = []
    for n, scene in enumerate(raw, 1):
        scenes.append({"say": keep(_string, scene.get("say"), f"Scene {n}", 400), "show": keep(_show, scene.get("show"), f"Scene {n}", family)})
        say, show = scenes[-1].values()
        if say and show and len(show.get("groups", ())) > 1 and re.search(r"\d\s*−\s*\d|\bminus\b|\btake away\b", say):
            problems.append(f"Scene {n}: a \"count\" slide shows + between its groups. For minus use one group, or \"tens\" with the sign −.")
    questions = _questions(data, problems)
    draft = {"scenes": scenes, "questions": questions, "remember": keep(_string, data.get("remember"), "remember", 300),
             "activity": keep(_string, data.get("activity"), "activity", 300)}
    problems += [f"{k} is too long." for k in ("remember", "activity") if draft[k] and len(lesson_video.spoken(draft[k])) > SPOKEN]
    if problems:
        raise Rejected(" ".join(problems))
    return draft


def _questions(data: dict, problems: _Problems) -> list[dict]:
    keep, questions, raw = problems.keep, [], data.get("questions")
    if not isinstance(raw, list) or not all(isinstance(q, dict) for q in raw):
        problems.append("Give a list of questions.")
        raw = []
    for n, q in enumerate(raw[:PER_VERSION - 1], 1):
        where, options = f"Question {n}", q.get("options")
        role, correct = str(q.get("role")).upper(), _number(q.get("correct"))
        if role not in WANTED:
            problems.append(f"{where}: role must be ACQUIRE, TRANSFER or DELAYED.")
        if not isinstance(options, list) or len(options) != 3:
            problems.append(f"{where}: give exactly 3 options.")
            options = []
        if type(correct) is not int or correct not in (1, 2, 3):
            problems.append(f"{where}: \"correct\" must be 1, 2 or 3.")
        options = [keep(_string, o if not isinstance(o, (int, float)) or isinstance(o, bool) else str(o), f"{where}, an option", 100)
                   for o in options]
        if len({(o or "").casefold() for o in options}) != len(options):
            problems.append(f"{where}: two options are the same.")
        new = {"role": role, "options": options, "correct": correct} | {
            k: keep(_string, q.get(k), f"{where}, {k}", 300) for k in ("prompt", "hint", "explanation")}
        if any(_ABOUT_OTHERS.fullmatch(o or "") for o in options) or any(_PLACE.search(t or "") for t in (new["prompt"], new["hint"], new["explanation"], *options)):
            problems.append(f"{where}: the options are shown in any order. Do not point to their place or to \"all of the above\".")
        if new["prompt"] and len(options) == 3 and all(options) and len(_narration(new)) > SPOKEN:
            problems.append(f"{where}: the question and its options are too long together.")
        questions.append(new)
    if len({(q["prompt"] or "").casefold() for q in questions}) != len(questions):
        problems.append("Two questions are the same.")
    if missing := packages.missing_questions([q["role"] for q in questions]):
        problems.append(f"There are not enough questions: {missing}.")
    return questions


def _narration(q: dict) -> str:
    a, b, c = q["options"]
    prompt = re.sub(r"(?<!\S)…", "blank", q["prompt"])
    end = "" if prompt[-1] in ".?!" else "."
    return lesson_video.spoken(f"{prompt}{end} {a}. Or: {b}. Or: {c}.")


def _told(q: dict) -> str:
    """What the voice says once the question is answered or skipped. It names the answer, as the page does."""
    answer = q["options"][q["correct"] - 1]
    return lesson_video.spoken(f"The answer is: {answer}{'' if answer[-1] in '.?!' else '.'} {q['explanation']}")


# --- checking ------------------------------------------------------------------------------------------

def _value(expression: str) -> Fraction | None:
    """The value of a chain such as 3 + 4 − 2. × and ÷ go first. None for a division by zero."""
    total, sign, term = Fraction(0), 1, None
    for op, number in re.findall(r"([+\-−–×÷]?)\s*(\d+)", expression):
        n = Fraction(number)
        if term is None:
            term = n
        elif op == "×":
            term *= n
        elif op == "÷":
            if not n:
                return None
            term /= n
        else:
            total, term = total + sign * term, n
            sign = 1 if op == "+" else -1
    return total + sign * (term or 0)


# 5 cm + 3 cm = 8 cm, or 1 apple + 2 apples = 3 apples: the same word after each number.
_WITH_UNITS = re.compile(r"\d+ ?([A-Za-z]+?)s?(?: ?[+\-−–] ?\d+ ?\1s?)+ ?= ?\d+ ?\1s?\b", re.I)


def _bare(text: str) -> str:
    """Sums without money signs, commas in large numbers (1,000 and 1,00,000) and units."""
    text = re.sub(r"(?:₹|\$|\bRs\.?) ?(?=\d)", "", lesson_video.operators(text))
    text = re.sub(r"(?<=\d),(?=(?:\d\d,)*\d{3}(?!\d))", "", text)
    text = _WITH_UNITS.sub(lambda m: re.sub(r" ?[A-Za-z]+", "", m[0]), text)
    return re.sub(r"(?<=\d) (?:equals|makes) (?=\d)", " = ", text)


def wrong_sums(text: str) -> list[str]:
    wrong, text = [], _bare(text)
    for m in _SUM.finditer(text):
        sides = m[0].split("=")
        values = [_value(side) for side in sides]
        division = re.fullmatch(r"\s*(\d+)\s*÷\s*(\d+)\s*", sides[0])
        if division and len(sides) == 2 and values[0] is not None:
            whole, rest = divmod(int(division[1]), int(division[2]))
            said = _REMAINDER.match(text, m.end())
            if said and (rest or said[1]):  # "10 ÷ 2 = 5, and 5 sweets are left" is no remainder
                if values[1] != whole or int(next(filter(None, said.groups()))) != rest:
                    wrong.append(m[0] + said[0])
                continue
        if any(re.search(r"\d\s*[+\-−–×÷]", side) for side in sides) and (None in values or len(set(values)) > 1):
            wrong.append(m[0])
    return wrong


@dataclass
class Findings:
    lesson: list[str] = field(default_factory=list)
    questions: dict[int, list[str]] = field(default_factory=dict)   # by place, from 1
    answers: dict[int, int | None] = field(default_factory=dict)    # what the checker chose

    def add(self, question: int | None, problem: str) -> None:
        (self.lesson if question is None else self.questions.setdefault(question, [])).append(problem)

    def words(self) -> list[str]:
        return [f"The lesson: {p}" for p in self.lesson] + [
            f"Question {n}: {p}" for n, found in sorted(self.questions.items()) for p in found]


def _is_problem(text) -> bool:
    return isinstance(text, str) and bool(text.strip()) and not _NOTHING.fullmatch(text.strip())


def _lesson_text(draft: dict) -> str:
    return "\n".join([s["say"] for s in draft["scenes"]] + [draft["remember"], draft["activity"]])


def _slide_text(show: dict) -> str:
    return " ".join([show.get("text", "")] + [i["text"] for i in show.get("items", [])])


def _gives_away(q: dict) -> bool:
    """The hint says the right option, and no other one."""
    def said(option: str) -> bool:
        return re.search(rf"(?<!\w){re.escape(option.casefold().strip(' .!'))}(?!\w)", q["hint"].casefold()) is not None
    right = q["options"][q["correct"] - 1]
    return said(right) and right.casefold() not in q["prompt"].casefold() and not any(said(o) for o in q["options"] if o != right)


def check(llm, draft: dict, level: int = 1, about: str = "") -> Findings:
    """MAKE-3. The sums by code; the answers by an LLM that does not get the key; then the whole, with the key."""
    found, questions = Findings(), draft["questions"]
    for text in [_lesson_text(draft)] + [_slide_text(s["show"]) for s in draft["scenes"]]:
        for bad in wrong_sums(text):
            found.add(None, f"this sum is wrong{_NOTE if '÷' in bad else ''}: {bad}.")
    for n, q in enumerate(questions, 1):
        right = q["options"][q["correct"] - 1]
        for bad in wrong_sums(f"{q['explanation']} \n {q['hint']}"):
            found.add(n, f"this sum is wrong{_NOTE if '÷' in bad else ''}: {bad}.")
        if _gives_away(q):
            found.add(n, "the hint gives the answer away.")
        asked = _ASKED_SUM.fullmatch(lesson_video.operators(q["prompt"]).strip())
        if asked and re.fullmatch("[0-9]+", right) and _value(asked[1]) != int(right):
            found.add(n, f"the key says {right}, which is not the answer to {asked[1]}.")

    blind = [{"question": n, "prompt": q["prompt"], "options": dict(enumerate(q["options"], 1))} for n, q in enumerate(questions, 1)]
    reply = _ask(llm, _for(level, _SOLVER), f"The lesson:\n{_lesson_text(draft)}", json.dumps(blind, ensure_ascii=False))
    for row in reply.get("answers") if isinstance(reply.get("answers"), list) else []:
        n = _number(row.get("question")) if isinstance(row, dict) else None
        if type(n) is int and 1 <= n <= len(questions) and n not in found.answers:
            answer = _number(row.get("answer"))
            found.answers[n] = answer if type(answer) is int and answer in (1, 2, 3) else None
            if _is_problem(row.get("problem")):
                found.add(n, row["problem"].strip()[:300])
    for n, q in enumerate(questions, 1):
        if found.answers.get(n) != q["correct"]:
            chosen = found.answers.get(n)
            found.add(n, "the checker found no single right answer." if chosen is None else
                      f"the checker chose \"{q['options'][chosen - 1]}\", the key says \"{q['options'][q['correct'] - 1]}\".")

    reply = _ask(llm, _for(level, _REVIEWER), *([f"What the lesson was asked to teach:\n{about}"] if about else []), json.dumps(draft, ensure_ascii=False))
    if not isinstance(reply.get("problems"), list):
        raise Rejected("The check gave no list of problems.")
    for row in reply["problems"]:
        text = row.get("problem") if isinstance(row, dict) else None
        if _is_problem(text):
            n = _number(row.get("question"))
            found.add(n if type(n) is int and 1 <= n <= len(questions) else None, text.strip()[:300])
    return found


def _mixed(draft: dict, found: Findings) -> tuple[dict, Findings]:
    """The options in an order that does not show where a model likes to put the right one. A child sees them in the order in which
    the voice reads them (PKG-7)."""
    for n, q in enumerate(draft["questions"], 1):
        order = sorted((1, 2, 3), key=lambda i: hashlib.sha256(f"{q['prompt']}|{q['options'][i - 1]}".encode()).digest())
        q["options"], q["correct"] = [q["options"][i - 1] for i in order], order.index(q["correct"]) + 1
        if found.answers.get(n):
            found.answers[n] = order.index(found.answers[n]) + 1
    return draft, found


def write(llm, row: LearningLesson, tell=lambda step: None, used: frozenset[str] = frozenset(), asked: tuple[str, ...] = ()) -> tuple[dict, Findings]:
    """MAKE-4. Up to three drafts. Of those that can be used, the first without problems in the lesson or in too many questions,
    or else the one with the fewest. Questions with a problem are left out while enough others remain."""
    family = packages.is_family_topic(row.skill)
    task = about = f"The topic: {row.topic}\nWhat the parent wrote about it: {row.brief or 'nothing more'}"
    if row.note:
        task += (f"\n\nThis is the lesson as it is now:\n{json.dumps(row.draft, ensure_ascii=False)}\n\nThe parent asks for this change: {row.note}\n"
                 "Write the whole lesson again with this change. Keep everything else as it is.")
    level = row.level or 1
    if row.more:
        task += (f"\n\nThe lesson:\n{json.dumps({k: row.draft[k] for k in ('scenes', 'remember', 'activity')}, ensure_ascii=False)}"
                 "\n\nAsked already:\n- " + "\n- ".join(asked))
    system = "\n".join([_for(level, _WRITER)] + [_LEVELS.get(level)] * (level > 1) + [_FAMILY] * family + [_MORE] * bool(row.more))
    feedback, best, last = "", None, None
    whole = "all the questions" if row.more else "the whole lesson"
    for attempt in range(1, ATTEMPTS + 1):
        again = f" again ({attempt} of {ATTEMPTS})" if attempt > 1 else ""
        try:
            tell(f"Writing the lesson{again}")
            draft = _ask(llm, system, task, *([feedback] if feedback else []))
            draft = _with_new_questions(row.draft, draft) if row.more else clean(draft, family=family)
            tell(f"Checking the answers and facts{again}")
            found = check(llm, draft, level, about)
            for n, q in enumerate(draft["questions"], 1):
                if q["prompt"].casefold() in used:
                    found.add(n, "this question was asked already.")
            if row.more:
                found.lesson = []  # the lesson was approved: only its questions are new
        except Rejected as e:
            last = e
            feedback = f"Your last draft could not be used. {e} Write {whole} again and avoid this."
            continue
        good = [n for n in range(1, len(draft["questions"]) + 1) if not found.questions.get(n)]
        enough = not packages.missing_questions([draft["questions"][n - 1]["role"] for n in good])
        written = json.dumps(draft, ensure_ascii=False)  # with the numbers that the problems name
        if enough:
            draft["questions"] = [draft["questions"][n - 1] for n in good]
            found.answers = {i: found.answers[n] for i, n in enumerate(good, 1)}
        problems = found.words()
        if enough:
            found.questions = {}
        score = (not enough, len(found.lesson))
        if best is None or score < best[0]:
            best = score, draft, found
        if score == (False, 0):
            break
        feedback = ("A check of your last draft found these problems:\n- " + "\n- ".join(problems)
                    + f"\nThis was the draft:\n{written}\nWrite {whole} again with the problems solved.")
    if best is None:
        raise PackageError(f"The AI model did not write a usable lesson in {ATTEMPTS} tries. Try again, or say more about what it should teach. "
                           f"The last problem: {str(last)[:300]}")
    return _mixed(best[1], best[2])


# --- recording, filming, importing -----------------------------------------------------------------------------

def _voice(text: str) -> Path:
    from engine.render.tts import EdgeTTSProvider
    return EdgeTTSProvider(Path(settings.asset_store_dir) / "tts", voice=VOICE).synthesize(text, rate=RATE)


def bundle(row: LearningLesson, draft: dict, work: Path) -> tuple[bytes, list[str]]:
    """The import file, and the version codes in it: the lesson, then the questions in the order of the draft."""
    media: dict[str, bytes] = {}
    made = f"made by this app, version {row.version + 1}"  # so that no two versions share a code

    def item(kind: str, data: bytes, alt: str, rights: str) -> dict:
        sha256 = hashlib.sha256(data).hexdigest()
        media[sha256] = data
        return {"kind": kind, "sha256": sha256, "alt": alt, "rights": rights}

    def read_aloud(text: str, what: str = "The words on this screen") -> dict:
        return item("audio", _voice(text).read_bytes(), f"{what}, read aloud", f"Computer voice {VOICE}, {made}")

    base = {"schema_version": 1, "skill": row.skill, "topic": row.topic}
    contents = []
    for n, q in enumerate(draft["questions"], 1):
        say = _narration(q)
        contents.append({"type": "CHECK", **base, "role": q["role"], "family": f"{row.skill}-F{row.version * PER_VERSION + n:02}",
                         "prompt": q["prompt"], "narration": say, "media": [read_aloud(say)],
                         "options": [{"option_id": f"o{i}", "text": text, "media": []} for i, text in enumerate(q["options"], 1)],
                         "correct_option_id": f"o{q['correct']}", "hint": q["hint"], "explanation": q["explanation"],
                         "hint_media": [read_aloud(lesson_video.spoken(q["hint"]), "The hint")],
                         "explanation_media": [read_aloud(_told(q), "The answer")]})
    if row.more:
        return _zipped(contents, media)
    film = lesson_video.make(draft["scenes"], row.topic, _voice, work / f"{row.skill}-{row.id}.mp4")
    try:
        video = item("video", film.read_bytes(), f"Video lesson: {row.topic}, with a spoken voice",
                     f"Slides {made}. Drawings: Noto Color Emoji (SIL OFL). Computer voice {VOICE}")
    finally:
        film.unlink(missing_ok=True)
    scenes = [{"scene_id": "s1", "kind": "teach", "text": "Watch the video.", "narration": "Watch the video.", "media": [video]}]
    for n, (kind, text) in enumerate((("recap", draft["remember"]), ("paper_activity", draft["activity"])), 2):
        say = lesson_video.spoken(text)
        scenes.append({"scene_id": f"s{n}", "kind": kind, "text": text, "narration": say, "media": [read_aloud(say)]})
    contents.insert(0, {"type": "LESSON", **base, "theme": "neutral", "scenes": scenes})
    return _zipped(contents, media)


def _zipped(contents: list[dict], media: dict[str, bytes]) -> tuple[bytes, list[str]]:
    out = io.BytesIO()
    with zipfile.ZipFile(out, "w") as z:
        for i, content in enumerate(contents):
            z.writestr(f"packages/{i:02}.json", json.dumps(content, ensure_ascii=False))
        for sha256, data in media.items():
            z.writestr(f"media/{sha256}", data)
    return out.getvalue(), [packages.version_code(c) for c in contents]


def _report(codes: list[str], draft: dict, found: Findings, model: str) -> bytes:
    items, checks = [], codes[len(codes) - len(draft["questions"]):]
    if len(codes) > len(checks):  # the lesson comes first, unless only questions were made
        items.append({"code": codes[0], "verdict": "fix" if found.lesson else "ok", "answer": None, "notes": " ".join(found.lesson)})
    for n, code in enumerate(checks, 1):
        answer, notes = found.answers.get(n), " ".join(found.questions.get(n, []))
        items.append({"code": code, "verdict": "fix" if notes else "ok", "answer": f"o{answer}" if answer else None, "notes": notes})
    return packages.ai_check_report(model, items)


def run(db: Session, lesson_id: int, usable=lambda db, skill: None) -> bool:
    """The whole job. Of two deliveries of the same message only one does the work, and a run that the parent replaced
    after STALE can no longer write anything. `usable` may refuse the finished lesson; then nothing of it is kept.
    Returns whether this run made the lesson."""
    claimed = db.query(LearningLesson).filter(LearningLesson.id == lesson_id, LearningLesson.status == "queued").update(
        {"status": "working", "step": "Starting", "run": LearningLesson.run + 1, "updated_at": clock.now()}, synchronize_session=False)
    db.commit()
    if not claimed:
        return False
    row = db.query(LearningLesson).populate_existing().filter(LearningLesson.id == lesson_id).one()
    mine = row.run

    def put(**values) -> None:
        if not db.query(LearningLesson).filter(
                LearningLesson.id == lesson_id, LearningLesson.run == mine, LearningLesson.status == "working").update(
                values | {"updated_at": clock.now()}, synchronize_session=False):
            raise Replaced

    def tell(step: str) -> None:
        put(step=step)
        db.commit()

    try:
        llm = get_enrichment_provider()
        used = frozenset(c["prompt"].casefold() for (c,) in db.query(LearningPackage.content).filter(
            LearningPackage.type == "CHECK", LearningPackage.status != "revoked", LearningPackage.skill != row.skill))
        asked = tuple(c["prompt"] for (c,) in db.query(LearningPackage.content).filter(
            LearningPackage.type == "CHECK", LearningPackage.skill == row.skill)) if row.more else ()
        draft, found = write(llm, row, tell, used | {a.casefold() for a in asked}, asked)
        if row.more and found.questions:
            raise PackageError(f"The check found mistakes in every set of new questions. The last ones: {' '.join(found.words())[:300]}")
        tell("Recording the voice and making the video")
        work = Path(settings.asset_store_dir) / "lessons"
        work.mkdir(parents=True, exist_ok=True)
        data, codes = bundle(row, draft, work)
        # Everything or nothing from here: the new version with its check, and the end of the one before (MAKE-5).
        put(draft=draft, status="ready", step="Ready for you", error=None)
        old = db.query(LearningPackage).filter(LearningPackage.skill == row.skill, LearningPackage.status != "revoked").order_by(
            LearningPackage.code).with_for_update().populate_existing().all()
        if row.more:  # they join the questions that are there
            if not any(p.type == "LESSON" and p.status == "released" for p in old):
                raise PackageError("The lesson was stopped while new questions were made for it.")
            old = []
        elif any(p.status == "released" for p in old):
            raise PackageError("The version before is in use now. Stop using it first, or make a new lesson with another name.")
        packages.import_bundle(db, data, commit=False)
        packages.record_ai_check(db, _report(codes, draft, found, llm.model or "unknown model"), commit=False)
        for code in [p.code for p in old if p.code not in codes]:
            packages.revoke(db, code, reason="other", commit=False)
        usable(db, row.skill)
        db.commit()
        return True
    except Replaced:
        db.rollback()
        return False
    except BaseException as e:
        db.rollback()
        try:
            put(status="failed", step="Stopped", error=packages.printable(explain(e)))
            db.commit()
        except Replaced:
            db.rollback()
            if isinstance(e, Exception):  # nobody waits for this run any more
                log.exception("a lesson run that was replaced ended with an error")
                return False
        raise


def explain(e: BaseException) -> str:
    """What the parent reads. Details of an unexpected error are in the worker's log."""
    from celery.exceptions import SoftTimeLimitExceeded
    if isinstance(e, PackageError | lesson_video.FontMissing):
        return str(e)
    if isinstance(e, SoftTimeLimitExceeded):
        return "This took too long and was stopped. The AI model may be too slow for this computer."
    if isinstance(e, httpx.HTTPStatusError):
        if e.response.status_code in (401, 403):
            return "The AI service refused the key. Check NVIDIA_API_KEY in .env."
        if e.response.status_code in (404, 410):
            return "The AI service does not have this model. Check the model names in .env, and that the address there ends in /v1."
        return f"The AI service had a problem (error {e.response.status_code}). Try again in a few minutes."
    if isinstance(e, httpx.TimeoutException):
        return "The AI model took too long to answer. Try again. If it happens often, this computer may be too slow for the model set in .env."
    if isinstance(e, httpx.HTTPError):
        return "The AI model could not be reached. Set NVIDIA_API_KEY in .env, or start Ollama, and try again."
    return "Something unexpected went wrong. Try again. If it happens twice, look at: docker compose logs worker-learning"
