"""What a child's stored events prove (ticket B5).

Rules are numbered in docs/specs/2026-12-learning-p0-build-spec.md, section 7. Nothing here is
stored: a stage is always the result of replaying the events in order (EV-1). No database, no
clock: callers pass the facts and, where time matters, the time.
"""
from dataclasses import dataclass, field
from datetime import datetime, timedelta

from engine.learning.clock import learning_day

STAGES = ("Not introduced", "Exploring", "Developing", "Independent", "Applied", "Retained")
PREREQUISITES = {"G01": (), "L02": (), "L04": ("L02",), "M01": (), "M03": ("M01",), "M04": ("M03",)}  # EV-6
REQUIRED_PARTS = {"G01": frozenset({"wheel", "axle", "ramp"})}  # EV-9
MIN_ANSWERS = 3
RETENTION_GAP = timedelta(hours=168)  # after Independent
TEACHING_GAP = timedelta(hours=24)    # after the last lesson, hint or explanation


@dataclass(frozen=True)
class Fact:
    """One event together with what the package it belongs to says about it."""
    type: str                 # open | finish | hint | answer | skip
    at: datetime
    skill: str
    kind: str                 # LESSON | CHECK
    role: str | None = None
    covers: frozenset = frozenset()
    correct: bool | None = None
    assisted: bool | None = None
    valid: bool = True        # False once the package is revoked for wrong content (EV-5)


@dataclass
class Skill:
    """The state of one skill after the events applied so far."""
    skill: str
    shown: bool = False
    taught: bool = False
    any_correct: bool = False
    acquire: list = field(default_factory=list)  # (correct, learning day) of each fresh ACQUIRE answer
    parts: set = field(default_factory=set)
    independent_at: datetime | None = None
    applied_at: datetime | None = None
    retained_at: datetime | None = None
    last_teaching_at: datetime | None = None
    wrong_in_a_row: int = 0

    @property
    def stage(self) -> str:
        reached = (True, self.shown, self.any_correct, self.independent_at, self.applied_at, self.retained_at)
        return STAGES[max(i for i, yes in enumerate(reached) if yes)]

    @property
    def needs_practice(self) -> bool:
        """EV-3. Only fresh answers after Independent are in the run."""
        return self.wrong_in_a_row >= 2

    @property
    def missing_parts(self) -> frozenset:
        return REQUIRED_PARTS.get(self.skill, frozenset()) - self.parts

    @property
    def delayed_due_at(self) -> datetime | None:
        """When a DELAYED question may next be served (EV-4), or None if that is not the next step."""
        if self.applied_at is None or self.retained_at is not None:
            return None
        return max(self.independent_at + RETENTION_GAP, self.last_teaching_at + TEACHING_GAP)

    def apply(self, fact: Fact) -> None:
        taught_before = self.last_teaching_at
        self.shown = True
        # An answer or a skip is followed by the explanation, so it teaches too.
        if fact.kind == "LESSON" or fact.type in ("hint", "answer", "skip"):
            self.last_teaching_at = fact.at
        if fact.kind == "LESSON":
            self.taught = self.taught or (fact.type == "finish" and fact.valid)
        elif fact.type == "answer" and fact.valid:
            self.any_correct = self.any_correct or fact.correct
            if not fact.assisted:
                self._fresh_answer(fact, taught_before)

    def _fresh_answer(self, fact: Fact, taught_before: datetime | None) -> None:
        if self.independent_at is not None:  # EV-3, for any role
            self.wrong_in_a_row = 0 if fact.correct else self.wrong_in_a_row + 1
        if fact.role == "ACQUIRE":
            self.acquire.append((fact.correct, learning_day(fact.at)))
            if fact.correct:
                self.parts |= fact.covers
            if self.independent_at is None and self._is_independent():
                self.independent_at = fact.at
        elif fact.role == "TRANSFER":
            if fact.correct and self.independent_at is not None and self.applied_at is None:
                self.applied_at = fact.at
        elif fact.correct and self.applied_at is not None and self.retained_at is None:
            if (fact.at - self.independent_at >= RETENTION_GAP
                    and (taught_before is None or fact.at - taught_before >= TEACHING_GAP)):
                self.retained_at = fact.at

    def _is_independent(self) -> bool:
        if len(self.acquire) < MIN_ANSWERS or self.missing_parts:
            return False
        (first_ok, first_day), (second_ok, second_day) = self.acquire[-2:]
        return first_ok and second_ok and first_day != second_day


def replay(facts, topics=()) -> dict[str, Skill]:
    """`topics` are family topics to include even if nothing of them was shown yet (TOP-1)."""
    skills = {skill: Skill(skill) for skill in (*PREREQUISITES, *topics)}
    for fact in facts:
        skills.setdefault(fact.skill, Skill(fact.skill)).apply(fact)
    return skills


def is_open(skill: str, skills: dict[str, Skill]) -> bool:
    """EV-6. Checked every time, so evidence that is later invalidated closes the skill again."""
    return all(skills[p].independent_at is not None for p in PREREQUISITES.get(skill, ()))
