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
from datetime import date
from functools import lru_cache
from pathlib import Path

from jsonschema import Draft202012Validator
from sqlalchemy.orm import Session

from api.config import settings
from api.models import LearningApproval, LearningPackage
from api.state import PACKAGE_TRANSITIONS, transition
from engine.learning import clock

MAX_BUNDLE_BYTES = 50 * 1024 * 1024
MAX_UNPACKED_BYTES = 100 * 1024 * 1024
MAX_BUNDLE_FILES = 500
SHORT_CODE_LENGTH = 12

ROLES = ("educator", "parent")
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


def pack_code(codes: list[str]) -> str:
    """One short code that stands for exactly this set of packages."""
    return short_code(hashlib.sha256("\n".join(sorted(codes)).encode()).hexdigest())


def media_items(content: dict) -> list[dict]:
    holders = content["scenes"] if content["type"] == "LESSON" else [content, *content["options"]]
    return [item for holder in holders for item in holder["media"]]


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


def validate_content(content) -> None:
    """PKG-1 and PKG-6: the schema, then the rules a schema cannot express."""
    kind = content.get("type") if isinstance(content, dict) else None
    if kind not in ("LESSON", "CHECK"):
        raise PackageError("type must be LESSON or CHECK")
    error = next(_validator(kind).iter_errors(content), None)
    if error:
        where = "/".join(str(p) for p in error.absolute_path) or "package"
        raise PackageError(f"{where}: {error.message[:200]}")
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
    except (zipfile.BadZipFile, UnicodeDecodeError, json.JSONDecodeError, NotImplementedError,
            RuntimeError, RecursionError, EOFError, OSError, zipfile.zlib.error) as e:
        raise PackageError("this is not a readable content bundle") from e
    if not contents:
        raise PackageError("the bundle contains no packages")
    return contents, media


def import_bundle(db: Session, data: bytes) -> tuple[int, int]:
    """Import every package in the bundle, or none. Returns (added, already present)."""
    contents, media = _read_bundle(data)
    used_in = {"LESSON": set(), "CHECK": set()}
    known = set()
    for row in db.query(LearningPackage).all():
        known.add(row.code)
        used_in[row.type] |= families(row.content)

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
    db.commit()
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


def _clean(value: str, name: str, limit: int) -> str:
    value = value.strip()
    if not value or len(value) > limit:
        raise PackageError(f"{name} is required (up to {limit} characters)")
    return value


def _approve(db: Session, package: LearningPackage, **fields) -> None:
    if package.status != "draft":
        raise PackageError(f"{short_code(package.code)} is {package.status}, not a draft")
    existing = approvals(db, package.code)
    if fields["role"] in existing:
        raise PackageError(f"{short_code(package.code)} already has this approval")
    for other in existing.values():
        if " ".join(other.name.split()).casefold() == " ".join(fields["name"].split()).casefold():
            raise PackageError("the educator and the parent must be different people")  # APP-2
    db.add(LearningApproval(package_code=package.code, **fields))
    if set(existing) | {fields["role"]} == set(ROLES):
        transition(package, "approved", PACKAGE_TRANSITIONS)


def approve_as_educator(db: Session, codes: list[str], *, name: str, qualification: str,
                        approved_on: date, reply: str) -> None:
    """Record a teacher's offline reply. It must quote the codes, or the code of exactly this set,
    so an approval of an earlier version cannot be attached to a later one."""
    name = _clean(name, "Teacher's name", 200)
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
    for code in codes:
        _approve(db, get_package(db, code, lock=True), role="educator", name=name,
                 qualification=qualification, approved_on=approved_on, reply=reply)
    db.commit()


def approve_as_parent(db: Session, code: str, *, name: str) -> None:
    package = get_package(db, code, lock=True)
    if package.previewed_at is None:
        raise PackageError("open the preview before approving")  # APP-3
    _approve(db, package, role="parent", name=_clean(name, "Your name", 200), approved_on=clock.today())
    db.commit()


def in_order(db: Session) -> list[LearningPackage]:
    """Skill by skill, the lesson first."""
    return db.query(LearningPackage).order_by(LearningPackage.skill, LearningPackage.type.desc(),
                                              LearningPackage.family, LearningPackage.created_at).all()


def waiting_for_parent(db: Session, *, after: str = "") -> list[str]:
    """Codes of the drafts without a parent's approval, starting with the one that follows `after`."""
    rows = in_order(db)
    start = next((i + 1 for i, p in enumerate(rows) if p.code == after), 0)
    return [p.code for p in rows[start:] + rows[:start] if p.status == "draft" and "parent" not in approvals(db, p.code)]


def release(db: Session, code: str) -> None:
    package = get_package(db, code, lock=True)
    if set(approvals(db, code)) != set(ROLES):  # APP-1, checked again and not inferred from the status
        raise PackageError("release needs both the educator's and the parent's approval of this version")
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
    db.commit()


def revoke(db: Session, code: str, *, reason: str) -> None:
    if reason not in REVOKE_REASONS:
        raise PackageError("choose a reason")
    package = get_package(db, code, lock=True)
    if package.status == "revoked":
        raise PackageError("this package is already revoked")
    transition(package, "revoked", PACKAGE_TRANSITIONS)
    package.revoked_reason, package.revoked_at = reason, clock.now()
    db.commit()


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
