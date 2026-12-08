"""Metered LLM stages: one StageEvent per LLM stage, however many calls the stage makes.

A stage hands its work to `metered_call()` as a `call(meter)` function. The `Meter` it receives is
the stage's LLM (it satisfies LLMProvider, so DB-free helpers such as `judge_guide` or
`_enrich_with_insight` take it unchanged) and also holds the stage's own `detail` keys and `score`.
Everything else that used to be written out at each stage happens here, once:

- the StageEvent's `provider` and `model_name`, read off the provider (the factory sets its
  `billing_label` from the branch that picks the endpoint; any label other than exactly "ollama"
  is recorded and billed as "nvidia", so an unlabelled or mislabelled provider can never escape the
  budget, and the model id is cut to the column's 255 characters);
- tokens: the sum, per field, of the usage figures each call reported, a failed call's included
  (None when no call reported one; a call that fails before the provider replaced its usage record
  adds nothing, so the previous call's usage is never counted twice); a usage that is not an object, a figure that is not a finite
  number, a negative one, or one that would take the total past the Integer column's 2^31-1 is
  skipped;
- `cost_usd` from those tokens and the label, priced last (None if pricing raises; an ordinary
  pricing error is logged and never replaces an exception already in flight, a soft time limit
  landing during pricing is raised unless a soft limit or a shutdown is already in flight, and a
  shutdown landing there propagates; the rest of the row is written first either way);
- `detail["calls"]` / `detail["failed_calls"]`: how many `complete()` calls the stage made and how many
  raised, including ones a helper caught and degraded;
- the paid-call budget: `best_effort=True` skips the stage (no call, no row) once it is spent, and
  `enforce_budget()` is the hard gate at task entry and before each standard attempt;
- Celery's soft time limit: a `SoftTimeLimitExceeded` raised by a call, or landing in the Meter's
  own usage accounting of a call, is raised again, inside `record_stage` (so the row records
  ok=False), when the stage's helper caught it (or the call's own error) and returned, or caught it
  and then raised another Exception, so such a breach is never reported as "no result" or as a
  different error (a SystemExit/KeyboardInterrupt is never replaced, so a worker
  shutdown keeps its own path); once a helper has caught one, the Meter makes no further call in
  that stage and raises it again instead. This is a second line of defence, not a guarantee: the
  signal can land at any instruction, and one landing elsewhere in the Meter (a function's entry,
  its first lines, a logging call) is not stored, so a helper that swallowed it could hide it. The
  guarantee is that every helper re-raises the soft limit (pinned per clause in
  tests/test_llm_helpers_soft_limit.py, test_generate_task.py for the caption helper and
  test_metered_call_sites.py for the visuals reply parsing).

An exception that leaves `call` propagates, and `record_stage` records `ok=False` with the error, as it
did at each stage before (for an Exception; a SystemExit/KeyboardInterrupt leaves ok=True, as
record_stage only catches Exception). `metered_call` commits (through `record_stage`): call it on a commit
boundary only. `record_stage` and `paid_call_count` are read from `engine.observability` when called,
so each has one patch point.

docs/specs/2026-12-metered-llm-design.md.
"""
import logging
import math
from collections.abc import Callable, Mapping
from typing import TypeVar

from celery.exceptions import SoftTimeLimitExceeded

from api.config import settings
from engine import observability
from engine.generation.llm import NVIDIA, OLLAMA
from engine.generation.pricing import llm_cost_usd

T = TypeVar("T")

_log = logging.getLogger(__name__)
_TOKENS_MAX = 2**31 - 1   # StageEvent.tokens_in / tokens_out are Integer columns

_MODEL_NAME_MAX = 255


def _str_or_none(value):
    return value if isinstance(value, str) else None


class Meter:
    """The LLM a metered stage calls, plus the stage's own StageEvent keys.

    `detail` is the StageEvent's detail dict: the stage adds its keys there (`calls` and
    `failed_calls` are written by `metered_call` when the stage ends, whether it returns or raises). `score` becomes the
    StageEvent's score when set.
    """

    def __init__(self, llm, detail):
        self._llm = llm
        self.detail = detail
        self.score: int | None = None
        self.calls = 0
        self.failed_calls = 0
        self._tokens_in: int | None = None
        self._tokens_out: int | None = None
        self._soft_limit: SoftTimeLimitExceeded | None = None

    @property
    def model(self) -> str | None:
        return _str_or_none(getattr(self._llm, "model", None))

    @property
    def billing_label(self) -> str | None:
        return _str_or_none(getattr(self._llm, "billing_label", None))

    def complete(self, messages: list[dict], json_mode: bool = True) -> str:
        if self._soft_limit is not None:
            # The stage's helper swallowed a soft limit: make no further (billed) call in this stage.
            raise self._soft_limit
        # The usage record held before the call (read before the call is counted, so nothing is
        # counted if a soft limit lands here): a call that fails before the provider replaces it (a
        # soft limit or shutdown landing before OllamaProvider clears it) must not count the previous
        # call's usage again.
        before = getattr(self._llm, "last_usage", None)
        self.calls += 1
        try:
            raw = self._llm.complete(messages, json_mode=json_mode)
        except SoftTimeLimitExceeded as exc:
            self.failed_calls += 1
            self._soft_limit = exc
            self._add_usage_while_failing(before)
            raise
        except BaseException:
            self.failed_calls += 1
            # A call can fail after the provider was billed (OllamaProvider records usage before it
            # reads the reply's content), so its usage counts too. OllamaProvider clears last_usage
            # at the start of every call, so a failure before the reply arrived adds nothing.
            self._add_usage_while_failing(before)
            raise
        try:
            self._add_usage()
        except SoftTimeLimitExceeded as exc:
            # The limit landed in this call's own bookkeeping: hand it to the stage, and keep it for
            # metered_call in case the stage's helper swallows it.
            self.failed_calls += 1
            if self._soft_limit is None:   # always, given the check at the top; kept as a guard
                self._soft_limit = exc
            raise
        except Exception:
            # The call itself succeeded: bookkeeping must not turn it into a failure (as on the
            # failure path, the error is logged).
            _log.exception("could not record the usage of an LLM call")
        except BaseException:
            # A shutdown landed here: the stage is cut short, so the call counts as failed.
            self.failed_calls += 1
            raise
        return raw

    def _add_usage_while_failing(self, before) -> None:
        # Runs while the call's own exception (possibly a soft limit or a shutdown) is propagating:
        # an ordinary error or a soft limit raised by the bookkeeping below never replaces it (a
        # shutdown does, as a shutdown always takes its own path; a signal landing outside the try,
        # e.g. on entry or in the logging, is not caught here: see the module docstring).
        try:
            if getattr(self._llm, "last_usage", None) is before:
                return   # the provider never replaced its record: nothing of this call to add
            self._add_usage()
        except SoftTimeLimitExceeded as exc:
            # The limit landed during the bookkeeping itself: keep it for metered_call to raise (a
            # degrading helper would otherwise turn the call's own error into "no result"), but do
            # not raise it here over the exception already propagating.
            if self._soft_limit is None:
                self._soft_limit = exc
        except Exception:
            _log.exception("could not record the usage of a failed LLM call")

    def _add_usage(self) -> None:
        usage = getattr(self._llm, "last_usage", None)
        if isinstance(usage, Mapping):
            self._tokens_in = _add(self._tokens_in, usage.get("prompt_tokens"))
            self._tokens_out = _add(self._tokens_out, usage.get("completion_tokens"))


def _add(total, value):
    # Any finite number counts, as the old per-stage code stored or summed it (a float figure keeps
    # its cost); a bool, a string, None, NaN or infinity is not a token count and is skipped. So is a
    # figure (or a running total) outside the StageEvent column's range: it would fail the row's
    # commit, which record_stage swallows, losing a paid row; and a huge int cannot be priced.
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return total
    if isinstance(value, float) and not math.isfinite(value):
        return total
    # Check the figure before adding it: a float total plus a huge int would raise OverflowError.
    if value < 0 or value > _TOKENS_MAX or (total or 0) + value > _TOKENS_MAX:
        _log.warning("LLM usage figure %s skipped: outside 0..%d", _short(value), _TOKENS_MAX)
        return total
    return (total or 0) + value


def _short(value) -> str:
    try:
        text = repr(value)
    except ValueError:
        # repr() refuses an int longer than sys.get_int_max_str_digits() (4300 by default): describe it.
        return f"<int of {value.bit_length()} bits>"
    return text if len(text) <= 40 else text[:20] + f"...({len(text)} chars)"


def budget_exhausted(db, reel_id: int) -> bool:
    """True once the reel has used its paid-call budget (Settings.max_paid_llm_calls_per_reel), counted
    as StageEvents billed as NVIDIA (observability.paid_call_count)."""
    return observability.paid_call_count(db, reel_id) >= settings.max_paid_llm_calls_per_reel


def enforce_budget(db, reel_id: int) -> None:
    """Raise a deterministic (non-retried) ValueError once the reel has used its paid-call budget.

    The hard gate at generate_guide's entry (catches a stuck Celery retry re-running the whole task)
    and before each standard-path attempt (catches one run's own generate/enrich/judge loop). Local
    Ollama calls are free and never count.
    """
    count = observability.paid_call_count(db, reel_id)
    if count >= settings.max_paid_llm_calls_per_reel:
        raise ValueError(
            f"Paid LLM call budget exceeded for this reel ({count}/"
            f"{settings.max_paid_llm_calls_per_reel} metered stages) — see the reel's pipeline "
            "panel for cost history, or raise MAX_PAID_LLM_CALLS_PER_REEL in .env."
        )


def metered_call(
    db, reel_id: int, stage: str, llm, call: Callable[[Meter], T], *,
    best_effort: bool = False, attempt: int | None = None,
) -> T | None:
    """Run one LLM stage as `call(meter)` and record it as one StageEvent; return what `call` returns.

    `best_effort=True`: return None without calling `llm` or writing a row once the paid-call budget
    is spent. Otherwise the budget is not checked here (see `enforce_budget`).
    """
    if best_effort and budget_exhausted(db, reel_id):
        return None
    # Fail closed: only a provider labelled exactly "ollama" is free; any other label (missing, not a
    # string, empty, or one this module does not know) is recorded and billed as "nvidia".
    label = OLLAMA if getattr(llm, "billing_label", None) == OLLAMA else NVIDIA
    model = _str_or_none(getattr(llm, "model", None))
    if model is not None:
        model = model[:_MODEL_NAME_MAX]   # StageEvent.model_name is String(255)
    with observability.record_stage(db, reel_id, stage, provider=label, model=model, attempt=attempt) as ev:
        meter = Meter(llm, ev.detail)
        in_flight: BaseException | None = None
        pricing_limit: SoftTimeLimitExceeded | None = None
        try:
            result = call(meter)
        except BaseException as exc:
            in_flight = exc
            if (meter._soft_limit is not None and exc is not meter._soft_limit
                    and isinstance(exc, Exception)):
                # A helper caught the soft time limit and then failed some other way: the runtime
                # limit, not the later error, is what ends the task. A SystemExit/KeyboardInterrupt
                # is left alone, so a worker shutdown still takes job_task's shutdown path.
                in_flight = meter._soft_limit
                raise meter._soft_limit from exc
            raise
        finally:
            ev.tokens_in = meter._tokens_in
            ev.tokens_out = meter._tokens_out
            # Score and call counts before pricing, so that whatever pricing raises (a shutdown
            # included) leaves the rest of the row written.
            if meter.score is not None:
                ev.score = meter.score
            ev.detail["calls"] = meter.calls
            ev.detail["failed_calls"] = meter.failed_calls
            try:
                ev.cost_usd = llm_cost_usd(label, meter._tokens_in, meter._tokens_out)
            except SoftTimeLimitExceeded as exc:
                # The limit itself landed during pricing: it still ends the task, but only once the
                # rest of the row is written, and never over a soft limit or shutdown in flight.
                ev.cost_usd = None
                pricing_limit = exc
            except Exception:
                # This runs while another exception may be propagating (a soft limit, a shutdown):
                # bookkeeping must never replace it.
                _log.exception("could not price stage %s", stage)
                ev.cost_usd = None
            if pricing_limit is not None and (
                in_flight is None
                or (isinstance(in_flight, Exception) and not isinstance(in_flight, SoftTimeLimitExceeded))
            ):
                # Nothing in flight, or an ordinary error: the runtime limit wins, as above.
                raise pricing_limit
        if meter._soft_limit is not None:
            # A helper caught the soft time limit and degraded: the runtime limit still ends the task.
            raise meter._soft_limit
    return result
