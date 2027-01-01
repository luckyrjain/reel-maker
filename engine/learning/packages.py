"""Learning content packages: import, approval, release and revocation (ticket B3).

Rules are numbered in docs/specs/2026-12-learning-p0-build-spec.md (PKG-*, APP-*, SES-9).
A package is one lesson or one question. Its version code is a hash of everything a child
would see or hear, so an approval can never carry over to changed content.
"""
import hashlib
import io
import json
import re
import zipfile
from dataclasses import dataclass, field
from datetime import date
from functools import lru_cache
from pathlib import Path

from jsonschema import Draft202012Validator
from sqlalchemy.orm import Session

from api.config import settings
from api.models import LearningApproval, LearningChapter, LearningLesson, LearningPackage
from api.state import PACKAGE_TRANSITIONS, transition
from engine.learning import clock

MAX_BUNDLE_BYTES = 50 * 1024 * 1024
MAX_UNPACKED_BYTES = 100 * 1024 * 1024
MAX_BUNDLE_FILES = 500
SHORT_CODE_LENGTH = 12

# Who can vouch for the content besides the parent (APP-1, APP-4). An AI check is recorded as an AI
# check and never as a teacher, so what was released on it alone can always be told apart. A check that
# did not pass is kept as "ai_failed", which allows nothing.
REVIEWERS = ("educator", "ai_check")
FAMILY_REVIEWERS = ("educator", "elder")  # TOP-3: "elder" is anyone the parent names who knows the topic
MAX_REPORT_BYTES = 2 * 1024 * 1024
REPORT_KIND = "ai-check-1"      # the one value _read_ai_report accepts, and ai_check_report writes
CHECKER_NAME_MAX = 100          # both writers truncated to this by hand
# Only "content_error" invalidates evidence (EV-5); B5 reads the stored reason.
REVOKE_REASONS = {"content_error": "The content or answer is wrong", "rights": "Rights or licence problem",
                  "other": "Another reason"}


class PackageError(ValueError):
    """A refusal whose message is safe and useful to show the parent."""


# --- content ---------------------------------------------------------------------------

@lru_cache(maxsize=2)
def _validator(kind: str) -> Draft202012Validator:
    # One definition, not the file's top-level oneOf, whose errors only say "not valid under any".
    schema = json.loads(Path(__file__).with_name("package.schema.json").read_text(encoding="utf-8"))
    return Draft202012Validator({"$defs": schema["$defs"], "$ref": f"#/$defs/{kind.lower()}"})


def version_code(content: dict) -> str:
    """PKG-2. Media is covered because the content lists each file's own SHA-256."""
    canonical = json.dumps(content, sort_keys=True, ensure_ascii=False, separators=(",", ":"))
    return hashlib.sha256(canonical.encode("utf-8")).hexdigest()


def short_code(code: str) -> str:
    return code[:SHORT_CODE_LENGTH]


# Without these a child cannot get through a subject (section 7).
NEEDED = {"ACQUIRE": 3, "TRANSFER": 1, "DELAYED": 1}


def is_own_topic(skill: str) -> bool:
    """TOP-1: a subject added by the parent. Its name comes with the content; the app knows none of them."""
    return skill[0] in "ST"


def is_family_topic(skill: str) -> bool:
    """TOP-3: an own topic that only someone who knows it can vouch for."""
    return skill.startswith("T")


def skill_order(skill: str) -> tuple[str, int]:
    """S11 before S100."""
    return skill[0], int(skill[1:])


def topic_names(db: Session, *, live: bool = False) -> dict[str, str]:
    """The names that came with own topics, also of revoked ones unless `live`: a number keeps its name (TOP-2)."""
    rows = db.query(LearningPackage.skill, LearningPackage.content["topic"].as_string()).distinct()
    if live:
        rows = rows.filter(LearningPackage.status != "revoked")
    return {skill: name for skill, name in rows if name is not None}


def pack_code(codes: list[str]) -> str:
    """One short code that stands for exactly this set of packages."""
    return short_code(hashlib.sha256("\n".join(sorted(codes)).encode()).hexdigest())


def media_items(content: dict, *, hint: bool = True, explanation: bool = True) -> list[dict]:
    """Every file of a package. The recordings of a question's hint and explanation can be left out: a
    child gets them only when they are due (SES-6)."""
    holders = content["scenes"] if content["type"] == "LESSON" else [content, *content["options"]]
    return [item for holder in holders for item in holder["media"]] + (
        content.get("hint_media", []) if hint else []) + (content.get("explanation_media", []) if explanation else [])


def every_part_has_audio(content: dict) -> bool:
    parts = content["scenes"] if content["type"] == "LESSON" else [content]
    # Captions deliberately do not satisfy this: they are a second way to receive the narration,
    # not narration itself.
    return all(
        any(m["kind"] in ("audio", "video") for m in part["media"])
        for part in parts
    )


def families(content: dict) -> set[str]:
    if content["type"] == "CHECK":
        return {content["family"]}
    return {scene["family"] for scene in content["scenes"] if "family" in scene}


def _is_printable(value) -> bool:
    if isinstance(value, str):
        return printable(value) == value
    return all(map(_is_printable, [*value, *value.values()] if isinstance(value, dict) else value if isinstance(value, list) else ()))


def validate_content(content) -> None:
    """PKG-1 and PKG-6: the schema, then the rules a schema cannot express."""
    kind = content.get("type") if isinstance(content, dict) else None
    if kind not in ("LESSON", "CHECK"):
        raise PackageError("type must be LESSON or CHECK")
    error = next(_validator(kind).iter_errors(content), None)
    if error:
        where = "/".join(str(p) for p in error.absolute_path) or "package"
        raise PackageError(f"{where}: {error.message[:200]}")
    if not _is_printable(content):  # PostgreSQL could store a NUL in JSON, but never read it again
        raise PackageError("a text has control characters or halves of characters in it")
    seen = content.get("topic", "x").replace("\u200c", "").replace("\u200d", "")  # joiners that some scripts need
    if not seen.strip() or not seen.isprintable():
        raise PackageError("topic may use only letters, signs and ordinary spaces")
    if any(not f.startswith(f"{content['skill']}-") for f in families(content)):
        raise PackageError("family does not belong to the skill")
    if kind == "LESSON":
        if len({s["scene_id"] for s in content["scenes"]}) != len(content["scenes"]):
            raise PackageError("two scenes have the same scene_id")
        return
    options = content["options"]
    if len({o["option_id"] for o in options}) != 3:
        raise PackageError("two options have the same option_id")
    if len({o["text"].strip().casefold() for o in options}) != 3:
        raise PackageError("two options have the same text")


# --- media files -----------------------------------------------------------------------

_SIGNATURES = {
    "image/png": lambda b: b.startswith(b"\x89PNG\r\n\x1a\n"),
    "image/jpeg": lambda b: b.startswith(b"\xff\xd8\xff"),
    "audio/mpeg": lambda b: b.startswith(b"ID3") or (len(b) > 1 and b[0] == 0xFF and b[1] & 0xE0 == 0xE0),
    "image/svg+xml": lambda b: b.lstrip().startswith((b"<svg", b"<?xml")),
    "video/mp4": lambda b: len(b) >= 8 and b[4:8] == b"ftyp",
    # A <track> renders WebVTT and nothing else. A lesson's narration is baked into its video, so
    # without captions a deaf or hard-of-hearing child gets no lesson content at all.
    "text/vtt": lambda b: b.lstrip().startswith(b"WEBVTT"),
}

# A media item's `kind` is normally the MIME type's own prefix ("image/png" for kind "image").
# Captions are the one kind whose wire type does not start with its name.
_KIND_TYPES = {"captions": "text/vtt"}
_SVG_ACTIVE = re.compile(rb"<\s*(?:script|foreignObject|image|use|a|iframe|style)\b|\bon\w+\s*=|href|<!DOCTYPE|<!ENTITY|url\(", re.I)


def media_type(data: bytes) -> str:
    kind = next((name for name, matches in _SIGNATURES.items() if matches(data)), None)
    if kind is None:
        raise PackageError("unsupported media file: use SVG, PNG, JPEG, MP3 or MP4")
    if kind == "image/svg+xml" and _SVG_ACTIVE.search(data):
        raise PackageError("an SVG may contain only plain shapes and text")
    return kind


def media_path(sha256: str) -> Path:
    if not re.fullmatch(r"[0-9a-f]{64}", sha256):
        raise PackageError("not a media id")
    return Path(settings.learning_media_dir) / sha256


def read_media(sha256: str) -> bytes:
    """The stored bytes, re-hashed, so a file changed on disk is never shown as approved."""
    path = media_path(sha256)
    data = path.read_bytes() if path.is_file() else b""
    if hashlib.sha256(data).hexdigest() != sha256:
        raise PackageError("media file is missing or damaged")
    return data


def store_media(sha256: str, data: bytes) -> None:
    path = media_path(sha256)
    if hashlib.sha256(data).hexdigest() != sha256:
        raise PackageError("media file does not match its id")
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(f"{sha256}.tmp")
    tmp.write_bytes(data)
    tmp.replace(path)


# --- import ----------------------------------------------------------------------------

def _read_bundle(data: bytes) -> tuple[list[tuple[str, dict]], dict[str, bytes]]:
    if len(data) > MAX_BUNDLE_BYTES:
        raise PackageError("the file is too large")
    contents, media, budget = [], {}, MAX_UNPACKED_BYTES
    try:
        with zipfile.ZipFile(io.BytesIO(data)) as bundle:
            entries = [i for i in bundle.infolist() if not i.is_dir()]
            if len(entries) > MAX_BUNDLE_FILES:
                raise PackageError("the bundle has too many files")
            for entry in entries:
                # Entry names are never used as paths; sizes are counted as read, not as declared.
                with bundle.open(entry) as f:
                    body = f.read(budget + 1)
                budget -= len(body)
                if budget < 0:
                    raise PackageError("the bundle is too large when unpacked")
                if entry.filename.startswith("packages/") and entry.filename.endswith(".json"):
                    contents.append((entry.filename, json.loads(body.decode("utf-8"))))
                elif entry.filename.startswith("media/"):
                    media[hashlib.sha256(body).hexdigest()] = body
                else:
                    raise PackageError(f"unexpected file {entry.filename[:80]}")
    except PackageError:
        raise
    except (zipfile.BadZipFile, ValueError, NotImplementedError,  # ValueError: no UTF-8, no JSON, a number with thousands of digits
            RuntimeError, RecursionError, EOFError, OSError, zipfile.zlib.error) as e:
        raise PackageError("this is not a readable content bundle") from e
    if not contents:
        raise PackageError("the bundle contains no packages")
    return contents, media


def _save(db: Session, commit: bool) -> None:
    """With commit=False the caller does several steps and saves them together."""
    db.commit() if commit else db.flush()


def _names_being_made(db: Session, topics: dict, wanted: dict) -> None:
    """A lesson that is being made keeps its number too (TOP-2). One that never came to anything gives it up."""
    for row in db.query(LearningLesson).order_by(LearningLesson.id):
        if row.skill in wanted and row.skill not in topics:
            if row.status != "failed":
                topics[row.skill] = row.topic
            else:
                db.query(LearningChapter).filter(LearningChapter.skill == row.skill).update({"skill": None})  # made again under a new number
                db.delete(row)  # also under the same name: trying it again would replace what is imported here


def import_bundle(db: Session, data: bytes, *, commit: bool = True) -> tuple[int, int]:
    """Import every package in the bundle, or none. Returns (added, already present)."""
    contents, media = _read_bundle(data)
    used_in = {"LESSON": set(), "CHECK": set()}
    known, topics = set(), {}
    for row in db.query(LearningPackage).all():
        known.add(row.code)
        topics[row.skill] = row.content.get("topic")
        used_in[row.type] |= families(row.content)
    _names_being_made(db, topics, {c["skill"]: c.get("topic") for _, c in contents if isinstance(c, dict) and isinstance(c.get("skill"), str)})

    new: dict[str, dict] = {}
    for name, content in contents:
        try:
            validate_content(content)
            for item in media_items(content):
                body = media.get(item["sha256"])
                if body is None:
                    body = read_media(item["sha256"])
                found = media_type(body)
                expected = _KIND_TYPES.get(item["kind"])
                ok = found == expected if expected else found.startswith(f"{item['kind']}/")
                if not ok:
                    raise PackageError(f"a media file is not {item['kind']}")
            name_in_use = topics.setdefault(content["skill"], content.get("topic"))
            if name_in_use != content.get("topic"):  # TOP-2
                raise PackageError(f"{content['skill']} is already called \"{name_in_use}\": give this topic another number")
        except PackageError as e:
            raise PackageError(f"{name[:80]}: {e}") from e
        used_in[content["type"]] |= families(content)
        code = version_code(content)
        if code not in known:
            new[code] = content
    shared = used_in["LESSON"] & used_in["CHECK"]  # PKG-4
    if shared:
        raise PackageError(f"used in both a lesson and a check: {', '.join(sorted(shared))}")

    wanted = {item["sha256"] for content in new.values() for item in media_items(content)}
    for sha256 in wanted & media.keys():
        store_media(sha256, media[sha256])
    for code, content in new.items():
        db.add(LearningPackage(
            code=code, type=content["type"], skill=content["skill"], role=content.get("role"),
            family=content.get("family"), theme=content.get("theme"), content=content, status="draft",
        ))
    _save(db, commit)
    return len(new), len({version_code(c) for _, c in contents}) - len(new)


# --- approval and release --------------------------------------------------------------

def get_package(db: Session, code: str, *, lock: bool = False) -> LearningPackage:
    query = db.query(LearningPackage).filter(LearningPackage.code == code)
    package = (query.with_for_update().populate_existing() if lock else query).one_or_none()
    if package is None:
        raise LookupError("package not found")
    return package


def approvals(db: Session, code: str) -> dict[str, LearningApproval]:
    return {a.role: a for a in db.query(LearningApproval).filter(LearningApproval.package_code == code)}


def record_preview(db: Session, code: str) -> None:
    package = get_package(db, code, lock=True)
    if package.previewed_at is None:
        package.previewed_at = clock.now()
    db.commit()


def printable(text: str) -> str:
    """Without control characters and halves of characters: PostgreSQL refuses them and no screen shows them."""
    return re.sub(r"[\x00-\x08\x0b-\x1f\x7f-\x9f\ud800-\udfff]", "", text)


def _clean(value: str, name: str, limit: int) -> str:
    value = printable(value).strip()
    if not value or len(value) > limit:
        raise PackageError(f"{name} is required (up to {limit} characters)")
    return value


def _person(name: str) -> str:
    return " ".join(name.split()).casefold().removeprefix("ai:").strip()


def _is_ai(name: str) -> bool:
    """Catches a slip. A person can be called Ai, so only capitals count without the colon."""
    return bool(re.match(r"AI\b", name)) or name.casefold() == "ai" or name.casefold().startswith("ai:")


def may_be_released(skill: str, roles) -> bool:
    """APP-1: the parent, and a teacher or an AI check. For a family topic an AI check is not enough: it takes
    someone who knows the topic, or a teacher (TOP-3)."""
    return "parent" in roles and any(r in roles for r in (FAMILY_REVIEWERS if is_family_topic(skill) else REVIEWERS))


def _approve(db: Session, package: LearningPackage, **fields) -> None:
    # A teacher may still look at something that is already in use on an AI check.
    late = fields["role"] == "educator" and package.status in ("approved", "released")
    if package.status != "draft" and not late:
        raise PackageError(f"{short_code(package.code)} is {package.status}, not a draft")
    existing = approvals(db, package.code)
    if fields["role"] in existing:
        raise PackageError(f"{short_code(package.code)} already has this approval")
    for other in existing.values():
        if {other.role, fields["role"]} == {"educator", "elder"}:
            continue  # a teacher may also be the one who knows the topic
        if _person(other.name) == _person(fields["name"]):  # APP-2
            raise PackageError("the parent, the AI checker and whoever else checked it must have different names")
    db.add(LearningApproval(package_code=package.code, **fields))
    if package.status == "draft" and may_be_released(package.skill, {*existing, fields["role"]}):
        transition(package, "approved", PACKAGE_TRANSITIONS)


def approve_as_educator(db: Session, codes: list[str], *, name: str, qualification: str,
                        approved_on: date, reply: str) -> int:
    """Record a teacher's offline reply. It must quote the codes, or the code of exactly this set,
    so an approval of an earlier version cannot be attached to a later one. Items that were revoked or
    approved since the pack was made are left out. Returns how many were recorded."""
    name = _clean(name, "Teacher's name", 200)
    if _is_ai(name):
        raise PackageError("an AI check is not a teacher's approval")  # APP-4
    qualification = _clean(qualification, "Qualification", 300)
    reply = _clean(reply, "The teacher's reply", 5000)
    codes = sorted(set(codes))
    if not codes:
        raise PackageError("select at least one package")
    if approved_on > clock.today():
        raise PackageError("the approval date is in the future")
    quoted = set(re.findall(r"[0-9a-f]{12,64}", reply.lower()))
    if pack_code(codes) not in quoted:
        missing = [short_code(c) for c in codes if not {short_code(c), c} & quoted]
        if missing:
            raise PackageError(f"the reply does not quote {', '.join(missing[:5])}"
                               + (f" and {len(missing) - 5} more" if len(missing) > 5 else ""))
    done = 0
    for code in codes:
        package = get_package(db, code, lock=True)
        if package.status == "revoked" or "educator" in approvals(db, code):
            continue
        _approve(db, package, role="educator", name=name, qualification=qualification,
                 approved_on=approved_on, reply=reply)
        done += 1
    if not done:
        raise PackageError("every picked item is revoked or already has a teacher's approval")
    db.commit()
    return done


@dataclass
class AiCheckResult:
    recorded: int = 0
    failed: list[str] = field(default_factory=list)  # one sentence each, for the parent
    repeated: int = 0  # says nothing new, or is about a revoked item
    unknown: int = 0   # not imported here
    reopened: int = 0  # the parent had approved it, and has to read this first
    noted_in_use: int = 0  # passed with a new note, and children use it already


def ai_check_report(checker: str, items: list[dict]) -> bytes:
    """The `ai-check-1` envelope `record_ai_check()` reads, built in the one place that owns it.

    Two callers produce one: `make_lesson.py` for a typed topic and `from_cut.py` for a lesson built
    from an approved Cut. They each decide their own `items` -- what they checked is genuinely
    different -- but the envelope, the checker-name cap and the date are this module's business,
    since this module is what parses them back.

    Each item is {"code", "verdict" ("ok"/"fix"), "answer" ("oN" or None), "notes"}.
    """
    return json.dumps({"report": REPORT_KIND, "checker": (checker or "unknown model")[:CHECKER_NAME_MAX],
                       "checked_on": clock.today().isoformat(), "items": items}).encode()


def _read_ai_report(data: bytes) -> tuple[str, date, dict[str, tuple]]:
    try:
        if len(data) > MAX_REPORT_BYTES:
            raise ValueError
        report = json.loads(data.decode("utf-8-sig"))
        json.dumps(report, ensure_ascii=False).encode("utf-8")  # half a character cannot be stored, and neither
        if b"\\u0000" in data:                                  # can this one: refuse them here
            raise ValueError
        checker, on, items = report["checker"], date.fromisoformat(report["checked_on"]), report["items"]
        if report["report"] != REPORT_KIND or not isinstance(checker, str) or not isinstance(items, list):
            raise ValueError
        rows = {}
        for item in items:
            code, verdict, chosen, notes = item["code"], item["verdict"], item.get("answer"), item.get("notes", "")
            if verdict not in ("ok", "fix") or code in rows or not isinstance(notes, str):
                raise ValueError
            rows[code] = verdict, chosen, re.sub(r"\n\s*\n", "\n", notes.strip())[:5000]  # an empty line separates reports, see _said
    except (ValueError, KeyError, TypeError, AttributeError, RecursionError) as e:
        raise PackageError("this is not a readable AI check report") from e
    if on > clock.today():
        raise PackageError("the date of the check is in the future")
    return _clean(checker.strip().removeprefix("AI:"), "The checker's name", 150), on, rows


def record_ai_check(db: Session, data: bytes, *, commit: bool = True) -> AiCheckResult:
    """Record an AI checker's report (APP-4): `ai_check` for what passed, `ai_failed` for what did not.

    The app compares the checker's answers with the key itself, so a question it answered differently
    cannot pass, whatever its verdict. A failure takes an earlier pass away, also from an item in use."""
    checker, on, rows = _read_ai_report(data)
    result = AiCheckResult()
    known = sorted(p.code for p in in_order(db) if p.code in rows)
    result.unknown = len(rows) - len(known)
    for code in known:  # sorted, as in approve_as_educator, so that the two cannot deadlock
        verdict, chosen, notes = rows[code]
        package = get_package(db, code, lock=True)
        given = approvals(db, code)
        if any(_person(a.name) == _person(checker) for r, a in given.items() if r in ("educator", "elder", "parent")):
            raise PackageError("the checker has the same name as a person who approved an item")
        problem = "" if verdict == "ok" else notes or "no reason given"
        if package.type == "CHECK" and chosen != package.content["correct_option_id"]:
            problem = f"the checker {'gave no' if chosen is None else 'chose another'} answer. {notes}".strip()
        passed, failed = given.get("ai_check"), given.get("ai_failed")
        note = (problem or notes)[:5000]
        older = any(a and on < a.approved_on for a in (passed, failed))  # never undoes a newer report
        if package.status == "revoked" or older:
            new = False
        elif problem:
            new = not (failed and failed.approved_on == on and note in _said(failed))
        else:  # of a pass and a failure on the same day, the failure counts
            new = not (failed and failed.approved_on == on) and not (passed and (not note or note in _said(passed)))
        if new:
            before = failed if problem else passed
            if before and before.reply and before.approved_on == on:
                note = f"{before.reply}\n\n{note}"
            for old in (passed, failed if problem else None):
                if old is not None:
                    db.delete(old)
            db.flush()
            db.add(LearningApproval(package_code=code, role="ai_failed" if problem else "ai_check",
                                    name=f"AI: {checker}", approved_on=on, reply=note or None))
            db.flush()
            if package.status == "released":
                result.noted_in_use += bool(note and not problem)
            elif note:
                result.reopened += _parent_must_look_again(db, package, given.get("parent"))
            if package.status == "draft" and may_be_released(package.skill, approvals(db, code)):
                transition(package, "approved", PACKAGE_TRANSITIONS)
            result.recorded += not problem
        else:
            result.repeated += 1
            if passed and not problem and not older:
                passed.approved_on = on  # nothing new, but as good as today's: an older failure does not undo it
        on_record = not new and failed is not None and passed is not None and note in _said(failed)
        if problem and package.status != "revoked" and not on_record:
            in_use = " It is in use now: open it, and revoke it if this is right." if package.status == "released" else ""
            than = f" This is from {on}, before the check on record." if older else ""
            result.failed.append(f"{package.skill} {package.family or 'lesson'} ({short_code(code)}): {problem}{than}{in_use}")
    _save(db, commit)
    result.failed.sort()
    return result


def _said(check: LearningApproval) -> list[str]:
    """What the reports of one day said about an item, one text for each."""
    return (check.reply or "").split("\n\n")


def _parent_must_look_again(db: Session, package: LearningPackage, given: LearningApproval | None) -> bool:
    """The checker said something that the parent has not read, so an earlier approval or an open tab does not count."""
    package.previewed_at = None
    if given is not None:
        db.delete(given)
        db.flush()
        if package.status == "approved":
            transition(package, "draft", PACKAGE_TRANSITIONS)
    return given is not None


def approve_as_parent(db: Session, code: str, *, name: str, checked_by: str = "", commit: bool = True) -> None:
    package = get_package(db, code, lock=True)
    if package.previewed_at is None:
        raise PackageError("check this preview before approving: it is new to you, or an AI check has added something to it")  # APP-3
    if needs_someone_who_knows(db, package):
        checked_by = _clean(checked_by, "The name of the person who knows this topic and checked it", 200)
        if _is_ai(checked_by):
            raise PackageError("an AI is not a person who knows this topic")  # TOP-3
        _approve(db, package, role="elder", name=checked_by, approved_on=clock.today())
        db.flush()
    _approve(db, package, role="parent", name=_clean(name, "Your name", 200), approved_on=clock.today())
    _save(db, commit)


def of_skill(db: Session, skill: str) -> list[LearningPackage]:
    """What the page of one subject shows: everything not revoked, without versions that a later one
    replaced. What children use now is never hidden."""
    rows = in_order(db, skill=skill, live=True)
    older = older_versions(rows)
    return [p for p in rows if p.status == "released" or p.code not in older]


def missing_questions(roles: list[str]) -> str:
    """What is still needed for a child to get through a subject (section 7), in words. Empty if nothing is."""
    return ", ".join(f"{n - roles.count(role)} more {role}" for role, n in NEEDED.items() if roles.count(role) < n)


def can_wait_for_parent(db: Session, rows: list[LearningPackage]) -> bool:
    """Whether the parent could release something of these now. What a check did not pass does not count."""
    mine = {"parent", "elder"}  # who an elder is, the parent writes on the same page
    return any(p.status in ("draft", "approved") and may_be_released(p.skill, {*approvals(db, p.code), *(
        mine if is_family_topic(p.skill) else {"parent"})}) for p in rows)


def stop_lesson(db: Session, skill: str, reason: str) -> None:
    """Everything of one lesson at once: a wrong video makes its questions useless too. New questions that are being made for it,
    or that failed, end with it."""
    newest = db.query(LearningLesson).filter(LearningLesson.skill == skill).order_by(LearningLesson.id.desc())
    row = newest.first()
    while row is not None:  # locked before the items are listed: a worker that is saving new ones finishes first
        db.query(LearningLesson).filter(LearningLesson.id == row.id).with_for_update().populate_existing().one_or_none()
        if (last := newest.first()) is row:
            break
        row = last
    rows = in_order(db, skill=skill, live=True)
    if not any(p.status == "released" for p in rows):
        raise PackageError("this lesson is not in use")
    if row is not None and row.more and row.status != "ready":
        row.status, row.step, row.error, row.run = "ready", "Removed", None, row.run + 1  # its worker can write nothing any more
    for code in sorted(p.code for p in rows):
        revoke(db, code, reason=reason, commit=False)
    db.commit()


def approve_and_release(db: Session, skill: str, *, shown: str, name: str, checked_by: str = "") -> list[str]:
    """MAKE-6. One decision about one page, all or nothing: `shown` is the pack code of exactly what was on it. Items that
    may not be released are left out if a child can do without them; otherwise nothing changes. Returns what was left out."""
    for code in sorted(p.code for p in of_skill(db, skill)):
        get_package(db, code, lock=True)
    rows = of_skill(db, skill)
    if shown != pack_code([p.code for p in rows]) or any(p.status != "released" and p.previewed_at is None for p in rows):
        raise PackageError("this lesson has changed since you opened the page: please look at it again")
    if not any(p.type == "LESSON" for p in rows) and db.query(LearningLesson.id).filter(LearningLesson.skill == skill).first():
        raise PackageError("the lesson itself was stopped, so its questions are of no use: stop or remove the rest too")
    out, left = [], []
    for p in rows:
        mine = {"parent", "elder"} if is_family_topic(skill) else {"parent"}
        (out if p.status == "released" or may_be_released(skill, {*approvals(db, p.code), *mine}) else left).append(p)
    named = [f"\"{p.content['prompt']}\"" if p.type == "CHECK" else "the lesson itself" for p in left]
    needed = not missing_questions([p.role for p in rows]) and missing_questions([p.role for p in out])
    if not out or needed or any(p.type == "LESSON" for p in left):
        raise PackageError("nothing is in use yet, because this has not passed a check: " + ", ".join(named))
    for p in out:
        if p.status == "draft" and "parent" not in approvals(db, p.code):
            approve_as_parent(db, p.code, name=name, checked_by=checked_by, commit=False)
        if p.status != "released":
            release(db, p.code, commit=False)
    db.commit()
    return named


def needs_someone_who_knows(db: Session, package: LearningPackage) -> bool:
    return is_family_topic(package.skill) and not set(FAMILY_REVIEWERS) & approvals(db, package.code).keys()


def in_order(db: Session, *, skill: str | None = None, live: bool = False) -> list[LearningPackage]:
    """Skill by skill, the lesson first."""
    rows = db.query(LearningPackage).order_by(LearningPackage.type.desc(), LearningPackage.family, LearningPackage.created_at)
    if skill:
        rows = rows.filter(LearningPackage.skill == skill)
    if live:
        rows = rows.filter(LearningPackage.status != "revoked")
    return sorted(rows, key=lambda p: skill_order(p.skill))


def older_versions(rows: list[LearningPackage]) -> set[str]:
    """Codes for which `rows` holds a later import of the same thing. Only one of them can be released."""
    latest = {}
    for p in sorted((p for p in rows if p.status != "revoked"), key=lambda p: (p.created_at, p.code)):
        latest[p.type, p.skill, p.family, p.theme] = p.code
    return {p.code for p in rows if p.status != "revoked"} - set(latest.values())


def waiting_for_parent(db: Session, *, after: str = "") -> list[str]:
    """Codes of the drafts without a parent's approval, starting with the one that follows `after`."""
    rows = in_order(db)
    start = next((i + 1 for i, p in enumerate(rows) if p.code == after), 0)
    return [p.code for p in rows[start:] + rows[:start] if p.status == "draft" and "parent" not in approvals(db, p.code)]


def release(db: Session, code: str, *, commit: bool = True) -> None:
    package = get_package(db, code, lock=True)
    if not may_be_released(package.skill, approvals(db, code)):  # APP-1, checked again and not inferred from the status
        who = "someone who knows the topic" if is_family_topic(package.skill) else "a teacher or an AI check"
        raise PackageError(f"release needs the approval of {who}, and the parent's approval, of this version")
    if package.status != "approved":
        raise PackageError(f"this package is {package.status}")
    for item in media_items(package.content):
        read_media(item["sha256"])
    same = db.query(LearningPackage).filter(
        LearningPackage.status == "released", LearningPackage.type == package.type,
        LearningPackage.skill == package.skill, LearningPackage.family == package.family,
        LearningPackage.theme == package.theme)
    if same.first():
        raise PackageError("another version is already released: revoke it first")
    transition(package, "released", PACKAGE_TRANSITIONS)
    _save(db, commit)


def revoke(db: Session, code: str, *, reason: str, commit: bool = True) -> None:
    if reason not in REVOKE_REASONS:
        raise PackageError("choose a reason")
    package = get_package(db, code, lock=True)
    if package.status == "revoked":
        raise PackageError("this package is already revoked")
    transition(package, "revoked", PACKAGE_TRANSITIONS)
    package.revoked_reason, package.revoked_at = reason, clock.now()
    _save(db, commit)


def servable_package(db: Session, code: str) -> LearningPackage:
    """SES-9: the only lookup child-facing code may use. Anything not released does not exist."""
    package = db.query(LearningPackage).populate_existing().filter(
        LearningPackage.code == code, LearningPackage.status == "released").one_or_none()
    if package is None:
        raise LookupError("package not found")
    return package


def servable_media(db: Session, code: str, sha256: str) -> bytes:
    if sha256 not in {item["sha256"] for item in media_items(servable_package(db, code).content)}:
        raise LookupError("media not found")
    return read_media(sha256)
