"""Children, pairing codes and paired devices (ticket B2).

Rules are numbered in docs/specs/2026-12-learning-p0-build-spec.md (PAIR-*, DATA-3).
Codes and tokens are stored only as SHA-256; the plain values are returned once.
"""
import hashlib
import re
import secrets
import threading
import unicodedata
from collections import deque
from datetime import datetime, timedelta

from sqlalchemy.orm import Session

from api.models import LearningChild, LearningDevice, LearningPairingCode
from api.state import CHILD_TRANSITIONS, transition
from engine.learning import clock

AGE_BAND = "7-9"
OTHER_BAND = "other"
CONFIRM_BAND_EVERY = timedelta(days=182)  # DASH-E
CODE_ALPHABET = "ABCDEFGHJKLMNPQRSTUVWXYZ23456789"  # no I, O, 0 or 1
CODE_LENGTH = 8
CODE_TTL = timedelta(minutes=10)
TOKEN_TTL = timedelta(days=90)
MAX_WRONG_CODES = 5
LOCK_TIME = timedelta(minutes=10)


class ChildError(ValueError):
    """A refusal whose message is safe to show."""


def _hash(value: str) -> str:
    return hashlib.sha256(value.encode()).hexdigest()


# --- children ----------------------------------------------------------------------------

def get_child(db: Session, child_id: int, *, lock: bool = False) -> LearningChild:
    query = db.query(LearningChild).filter(LearningChild.id == child_id)
    # key_share: pairing a device inserts a row that refers to the child, and must not deadlock with this.
    child = (query.with_for_update(key_share=True).populate_existing() if lock else query).one_or_none()
    if child is None:
        raise LookupError("child not found")
    return child


def add_child(db: Session, alias: str, *, confirmed_age_band: bool) -> LearningChild:
    alias = alias.strip()
    # One short word: there is no room for a full name (DATA-3).
    # Vowel signs of Indian scripts (category M) are part of a letter there, but not a "word character" for a pattern.
    if not 1 <= len(alias) <= 20 or not alias[0].isalnum() or not all(c.isalnum() or unicodedata.category(c)[0] == "M" for c in alias):
        raise ChildError("Use a one-word nickname of up to 20 letters or numbers.")
    if not confirmed_age_band:
        raise ChildError("Confirm that the child is 7, 8 or 9 years old.")
    if any(alias.casefold() == other.casefold() for (other,) in db.query(LearningChild.alias)):
        raise ChildError("Another child already has this nickname.")
    child = LearningChild(alias=alias, age_band=AGE_BAND, theme="neutral", status="active",
                          band_confirmed_on=clock.today())
    db.add(child)
    db.commit()
    return child


def set_status(db: Session, child_id: int, status: str) -> None:
    child = get_child(db, child_id, lock=True)
    if child.status != status:
        if status not in CHILD_TRANSITIONS:
            raise ChildError("Unknown status.")
        transition(child, status, CHILD_TRANSITIONS)
    db.commit()


def confirm_age_band(db: Session, child_id: int, *, in_band: bool) -> None:
    """DASH-E. Outside the band nothing more is served (SES-9); the history stays."""
    child = get_child(db, child_id, lock=True)
    child.age_band = AGE_BAND if in_band else OTHER_BAND
    child.band_confirmed_on = clock.today()
    db.commit()


def band_needs_confirming(child: LearningChild) -> bool:
    return child.age_band == AGE_BAND and clock.today() - child.band_confirmed_on >= CONFIRM_BAND_EVERY


# --- pairing -------------------------------------------------------------------------------

class PairingLock:
    """PAIR-2. Held in memory: the child app is one process, and a restart gives a guesser five
    more tries at a 40-bit code that lasts ten minutes."""

    def __init__(self):
        self.mutex = threading.Lock()
        self._wrong: deque[datetime] = deque()
        self._until: datetime | None = None

    def is_locked(self) -> bool:
        return self._until is not None and clock.now() < self._until

    def record_wrong(self) -> None:
        at = clock.now()
        self._wrong.append(at)
        while self._wrong[0] <= at - LOCK_TIME:
            self._wrong.popleft()
        if len(self._wrong) >= MAX_WRONG_CODES:
            self._until = at + LOCK_TIME
            self._wrong.clear()


pairing_lock = PairingLock()


def create_pairing_code(db: Session, child_id: int) -> str:
    """A new code replaces any earlier unused one for the child."""
    child = get_child(db, child_id, lock=True)
    if child.status != "active" or child.age_band != AGE_BAND:
        raise ChildError("This child is paused or outside the 7 to 9 age band.")
    db.query(LearningPairingCode).filter(
        LearningPairingCode.child_id == child_id, LearningPairingCode.used_at.is_(None)).delete()
    code = "".join(secrets.choice(CODE_ALPHABET) for _ in range(CODE_LENGTH))
    db.add(LearningPairingCode(child_id=child_id, code_hash=_hash(code), expires_at=clock.now() + CODE_TTL))
    db.commit()
    return f"{code[:4]}-{code[4:]}"


def pair(db: Session, code: str) -> str:
    """Exchange a code for a device token. Every failure reads the same to the caller."""
    normalised = re.sub(r"[\s-]", "", code).upper()
    with pairing_lock.mutex:
        if pairing_lock.is_locked():
            raise ChildError("Too many tries. Wait 10 minutes, then ask for a new code.")
        row = db.query(LearningPairingCode).filter(
            LearningPairingCode.code_hash == _hash(normalised)).with_for_update().one_or_none()
        if row is None or row.used_at is not None or clock.aware(row.expires_at) <= clock.now():
            db.rollback()
            pairing_lock.record_wrong()
            raise ChildError("That code did not work. Ask for a new one.")
        row.used_at = clock.now()
        token = secrets.token_urlsafe(32)
        db.add(LearningDevice(child_id=row.child_id, token_hash=_hash(token), expires_at=clock.now() + TOKEN_TTL))
        db.commit()
    return token


class OnABreak(Exception):
    """The device is connected, but its child is paused or outside the age band (SES-9)."""


def child_for_token(db: Session, token: str) -> LearningChild:
    """PAIR-4 and SES-9: the only way child-facing code learns which child is asking."""
    child = None
    if token:
        child = db.query(LearningChild).join(LearningDevice, LearningDevice.child_id == LearningChild.id).filter(
            LearningDevice.token_hash == _hash(token), LearningDevice.revoked_at.is_(None),
            LearningDevice.expires_at > clock.now()).one_or_none()
    if child is None:
        raise LookupError("no such device")
    if child.status != "active" or child.age_band != AGE_BAND:
        raise OnABreak
    return child


def devices(db: Session, child_id: int) -> list[LearningDevice]:
    return db.query(LearningDevice).filter(
        LearningDevice.child_id == child_id, LearningDevice.revoked_at.is_(None),
        LearningDevice.expires_at > clock.now()).order_by(LearningDevice.id).all()


def revoke_device(db: Session, device_id: int) -> None:
    device = db.query(LearningDevice).filter(LearningDevice.id == device_id).with_for_update().one_or_none()
    if device is None:
        raise LookupError("device not found")
    device.revoked_at = device.revoked_at or clock.now()
    db.commit()
