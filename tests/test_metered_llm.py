"""engine/generation/metered_llm.py, tested directly on SQLite with a scripted fake provider.

docs/specs/2026-12-metered-llm-design.md section 3. Each invariant has its own test; the end-to-end
picture through the real tasks is tests/test_llm_stage_events.py.
"""
from unittest.mock import MagicMock, patch

import pytest
from celery.exceptions import SoftTimeLimitExceeded

from api import models
from api.config import settings
from engine.generation import metered_llm
from engine.generation.metered_llm import Meter, budget_exhausted, enforce_budget, metered_call
from engine.generation.pricing import llm_cost_usd


class FakeLLM:
    """Replies from a script: a string is returned, an exception raised. Each successful reply reports
    `usage` (a dict, or None for no usage at all)."""

    def __init__(self, script, usage=(100, 20), billing_label="nvidia", model="m-1"):
        self.script = list(script)
        self.usage = usage
        self.billing_label = billing_label
        self.model = model
        self.last_usage = {}
        self.seen = []

    def complete(self, messages, json_mode=True):
        self.seen.append((messages, json_mode))
        self.last_usage = {}
        item = self.script.pop(0)
        if isinstance(item, BaseException):
            raise item
        if self.usage is not None:
            self.last_usage = {"prompt_tokens": self.usage[0], "completion_tokens": self.usage[1]}
        return item


@pytest.fixture
def reel(db_session):
    reel = models.Reel(context="c", status=models.ReelStatus.generating)
    db_session.add(reel)
    db_session.commit()
    return reel


@pytest.fixture
def prices(monkeypatch):
    monkeypatch.setattr(settings, "nvidia_price_per_1m_input_tokens", 1.0)
    monkeypatch.setattr(settings, "nvidia_price_per_1m_output_tokens", 2.0)


def _events(db, reel_id):
    return db.query(models.StageEvent).filter_by(reel_id=reel_id).order_by(models.StageEvent.id).all()


# ── one row per stage, filled from the provider and the calls ───────────────────────────────────

def test_one_call_writes_one_row_with_label_model_tokens_cost_and_counts(db_session, reel, prices):
    llm = FakeLLM(["out"])
    result = metered_call(db_session, reel.id, "judge", llm, lambda m: m.complete([{"x": 1}]) + "!", attempt=2)
    assert result == "out!"
    (ev,) = _events(db_session, reel.id)
    assert (ev.stage, ev.provider, ev.model_name, ev.attempt, ev.ok) == ("judge", "nvidia", "m-1", 2, True)
    assert (ev.tokens_in, ev.tokens_out) == (100, 20)
    assert ev.cost_usd == pytest.approx(100 / 1e6 + 2 * 20 / 1e6)
    assert ev.detail == {"calls": 1, "failed_calls": 0}
    assert ev.latency_ms is not None


def test_several_calls_are_one_row_with_summed_tokens(db_session, reel, prices):
    llm = FakeLLM(["a", "b", "c"])

    def three(m):
        return [m.complete([]) for _ in range(3)]

    assert metered_call(db_session, reel.id, "enrich", llm, three) == ["a", "b", "c"]
    (ev,) = _events(db_session, reel.id)
    assert (ev.tokens_in, ev.tokens_out, ev.detail["calls"]) == (300, 60, 3)


def test_a_call_a_helper_caught_counts_as_failed_and_adds_no_tokens_when_it_reported_no_usage(db_session, reel):
    llm = FakeLLM([RuntimeError("boom"), "ok"])

    def degrading(m):
        try:
            m.complete([])
        except RuntimeError:
            pass
        return m.complete([])

    assert metered_call(db_session, reel.id, "visuals", llm, degrading) == "ok"
    (ev,) = _events(db_session, reel.id)
    assert ev.ok is True
    assert (ev.detail["calls"], ev.detail["failed_calls"]) == (2, 1)
    assert (ev.tokens_in, ev.tokens_out) == (100, 20)


def test_no_call_that_reported_usage_means_no_token_figures_and_no_cost(db_session, reel, prices):
    llm = FakeLLM([RuntimeError("down")])

    def swallow(m):
        try:
            m.complete([])
        except RuntimeError:
            return None

    metered_call(db_session, reel.id, "judge", llm, swallow)
    (ev,) = _events(db_session, reel.id)
    assert (ev.tokens_in, ev.tokens_out, ev.cost_usd) == (None, None, 0.0)


def test_a_stage_that_makes_no_call_records_zero_calls_and_no_tokens(db_session, reel):
    # An NVIDIA-labelled stage with no call (e.g. enrich with no shallow beat) costs 0.0, not None,
    # as on main (review round 19).
    metered_call(db_session, reel.id, "enrich", FakeLLM([]), lambda m: None)
    (ev,) = _events(db_session, reel.id)
    assert (ev.tokens_in, ev.tokens_out, ev.detail) == (None, None, {"calls": 0, "failed_calls": 0})
    assert (ev.provider, ev.cost_usd) == ("nvidia", 0.0)


def test_a_reply_without_usage_records_no_token_figures(db_session, reel):
    metered_call(db_session, reel.id, "judge", FakeLLM(["x"], usage=None), lambda m: m.complete([]))
    (ev,) = _events(db_session, reel.id)
    assert (ev.tokens_in, ev.tokens_out) == (None, None)


@pytest.mark.parametrize("bad", [None, True, "12", float("nan"), float("inf")])
def test_a_usage_figure_that_is_not_a_finite_number_is_ignored(db_session, reel, bad):
    llm = FakeLLM(["x"])
    llm.complete = lambda messages, json_mode=True: (setattr(llm, "last_usage", {
        "prompt_tokens": bad, "completion_tokens": 7}), "x")[1]
    metered_call(db_session, reel.id, "judge", llm, lambda m: m.complete([]))
    (ev,) = _events(db_session, reel.id)
    assert (ev.tokens_in, ev.tokens_out) == (None, 7)


@pytest.mark.parametrize("bad", [float("nan"), float("inf"), float("-inf")])
def test_a_non_finite_figure_is_skipped_before_it_reaches_the_row(bad):
    """SQLite reads a NaN back as NULL, so the row test above cannot tell NaN from skipped; on Postgres a
    NaN in the Integer column would fail the row's commit and lose a paid row."""
    assert metered_llm._add(None, bad) is None
    assert metered_llm._add(5, bad) == 5


def test_a_float_usage_figure_counts_and_is_priced(db_session, reel, prices):
    """As before the move: the single-call stages stored a float figure and priced it."""
    llm = FakeLLM(["x", "y"])
    llm.complete = lambda messages, json_mode=True: (setattr(llm, "last_usage", {
        "prompt_tokens": 1.5, "completion_tokens": 2}), "x")[1]
    metered_call(db_session, reel.id, "judge", llm, lambda m: [m.complete([]), m.complete([])])
    (ev,) = _events(db_session, reel.id)
    assert (ev.tokens_in, ev.tokens_out) == (3.0, 4)
    assert ev.cost_usd == pytest.approx(3.0 / 1e6 + 2 * 4 / 1e6)


class _ListUsage(FakeLLM):
    def complete(self, messages, json_mode=True):
        self.last_usage = [1, 2]
        return "x"


def test_a_usage_that_is_not_a_mapping_records_no_tokens_and_does_not_fail_the_stage(db_session, reel):
    metered_call(db_session, reel.id, "judge", _ListUsage([]), lambda m: m.complete([]))
    (ev,) = _events(db_session, reel.id)
    assert (ev.tokens_in, ev.tokens_out, ev.ok) == (None, None, True)


def test_an_ollama_label_costs_nothing(db_session, reel, prices):
    metered_call(db_session, reel.id, "judge", FakeLLM(["x"], billing_label="ollama"), lambda m: m.complete([]))
    (ev,) = _events(db_session, reel.id)
    assert (ev.provider, ev.cost_usd, ev.tokens_in) == ("ollama", 0.0, 100)


def test_a_provider_without_a_string_label_is_billed_as_nvidia_and_without_a_model_records_none(
        db_session, reel, monkeypatch):
    """Fail closed (review round 2): a provider that does not say what it is billed as counts against
    the budget instead of escaping it."""
    llm = MagicMock()
    llm.complete.return_value = "x"
    metered_call(db_session, reel.id, "judge", llm, lambda m: m.complete([]))
    (ev,) = _events(db_session, reel.id)
    assert (ev.provider, ev.model_name, ev.tokens_in) == ("nvidia", None, None)
    monkeypatch.setattr(settings, "max_paid_llm_calls_per_reel", 1)
    assert budget_exhausted(db_session, reel.id)


@pytest.mark.parametrize("label", ["", "NVIDIA", "Ollama", " ollama", "ollama\n", "openai", 1])
def test_any_label_other_than_exactly_ollama_is_billed_as_nvidia(db_session, reel, monkeypatch, prices, label):
    metered_call(db_session, reel.id, "judge", FakeLLM(["x"], billing_label=label), lambda m: m.complete([]))
    (ev,) = _events(db_session, reel.id)
    assert ev.provider == "nvidia"
    assert ev.cost_usd == pytest.approx(100 / 1e6 + 2 * 20 / 1e6)   # priced as NVIDIA too
    monkeypatch.setattr(settings, "max_paid_llm_calls_per_reel", 1)
    assert budget_exhausted(db_session, reel.id)


class _NoLabel:
    model = "m-1"
    last_usage = {}

    def complete(self, messages, json_mode=True):
        return "x"


def test_a_provider_without_any_label_attribute_is_billed_as_nvidia(db_session, reel):
    metered_call(db_session, reel.id, "judge", _NoLabel(), lambda m: m.complete([]))
    (ev,) = _events(db_session, reel.id)
    assert (ev.provider, ev.model_name) == ("nvidia", "m-1")


def test_the_meter_forwards_messages_and_json_mode_and_exposes_label_and_model(db_session, reel):
    llm = FakeLLM(["x", "y"])
    seen = {}

    def call(m):
        seen["label"], seen["model"] = m.billing_label, m.model
        m.complete([{"role": "user", "content": "a"}])
        m.complete([{"role": "user", "content": "b"}], json_mode=False)

    metered_call(db_session, reel.id, "context_enrich", llm, call)
    assert llm.seen == [([{"role": "user", "content": "a"}], True), ([{"role": "user", "content": "b"}], False)]
    assert seen == {"label": "nvidia", "model": "m-1"}


def test_stage_detail_keys_and_score_are_recorded_and_calls_wins_over_a_stage_key(db_session, reel):
    def call(m):
        m.detail["reasons"] = ["r"]
        m.detail["calls"] = 99
        m.score = 87
        return m.complete([])

    metered_call(db_session, reel.id, "judge", FakeLLM(["x"]), call)
    (ev,) = _events(db_session, reel.id)
    assert ev.score == 87
    assert ev.detail == {"reasons": ["r"], "calls": 1, "failed_calls": 0}


def test_no_score_set_leaves_the_column_empty(db_session, reel):
    metered_call(db_session, reel.id, "judge", FakeLLM(["x"]), lambda m: m.complete([]))
    (ev,) = _events(db_session, reel.id)
    assert ev.score is None


# ── failures ──────────────────────────────────────────────────────────────────────────────────

def test_an_exception_leaving_the_stage_propagates_and_is_recorded(db_session, reel):
    llm = FakeLLM(["first", RuntimeError("down")])

    def call(m):
        m.complete([])
        m.detail["attempts"] = 2
        m.complete([])

    with pytest.raises(RuntimeError, match="down"):
        metered_call(db_session, reel.id, "generate", llm, call)
    (ev,) = _events(db_session, reel.id)
    assert ev.ok is False
    assert ev.detail["error"] == "RuntimeError('down')"
    assert (ev.detail["attempts"], ev.detail["calls"], ev.detail["failed_calls"]) == (2, 2, 1)
    assert (ev.tokens_in, ev.tokens_out) == (100, 20)


def test_a_soft_time_limit_a_helper_swallowed_is_raised_again(db_session, reel):
    """The second line of the soft-limit rule: a helper that catches one raised by a call with a broad
    except still cannot hide it (a limit landing elsewhere in the Meter may not be stored; the
    helpers re-raising it is the guarantee, pinned per clause: see the metered_llm docstring)."""
    def swallowing_helper(m):
        try:
            m.complete([])
        except Exception:
            return "fallback"

    with pytest.raises(SoftTimeLimitExceeded):
        metered_call(db_session, reel.id, "judge", FakeLLM([SoftTimeLimitExceeded()]), swallowing_helper)
    (ev,) = _events(db_session, reel.id)
    assert ev.ok is False and ev.detail["failed_calls"] == 1


def test_a_soft_time_limit_that_propagates_is_recorded_and_raised(db_session, reel):
    with pytest.raises(SoftTimeLimitExceeded):
        metered_call(db_session, reel.id, "judge", FakeLLM([SoftTimeLimitExceeded()]), lambda m: m.complete([]))
    (ev,) = _events(db_session, reel.id)
    assert ev.ok is False


# ── budget ───────────────────────────────────────────────────────────────────────────────────

def _spend(db, reel_id, n, provider="nvidia"):
    for _ in range(n):
        db.add(models.StageEvent(reel_id=reel_id, stage="x", provider=provider, ok=True))
    db.commit()


def test_best_effort_skips_without_calling_or_recording_once_the_budget_is_spent(db_session, reel, monkeypatch):
    monkeypatch.setattr(settings, "max_paid_llm_calls_per_reel", 2)
    _spend(db_session, reel.id, 2)
    llm = FakeLLM(["x"])
    assert metered_call(db_session, reel.id, "hook_variants", llm, lambda m: m.complete([]),
                        best_effort=True) is None
    assert llm.seen == []
    assert len(_events(db_session, reel.id)) == 2


def test_best_effort_runs_below_the_budget(db_session, reel, monkeypatch):
    monkeypatch.setattr(settings, "max_paid_llm_calls_per_reel", 2)
    _spend(db_session, reel.id, 1)
    assert metered_call(db_session, reel.id, "hook_variants", FakeLLM(["x"]), lambda m: m.complete([]),
                        best_effort=True) == "x"


def test_without_best_effort_the_budget_is_not_checked(db_session, reel, monkeypatch):
    monkeypatch.setattr(settings, "max_paid_llm_calls_per_reel", 1)
    _spend(db_session, reel.id, 5)
    assert metered_call(db_session, reel.id, "judge", FakeLLM(["x"]), lambda m: m.complete([])) == "x"


def test_budget_counts_only_nvidia_rows_of_this_reel(db_session, reel, monkeypatch):
    monkeypatch.setattr(settings, "max_paid_llm_calls_per_reel", 2)
    other = models.Reel(context="o", status=models.ReelStatus.generating)
    db_session.add(other)
    db_session.commit()
    _spend(db_session, reel.id, 1)
    _spend(db_session, reel.id, 5, provider="ollama")
    _spend(db_session, other.id, 5)
    assert budget_exhausted(db_session, reel.id) is False
    _spend(db_session, reel.id, 1)
    assert budget_exhausted(db_session, reel.id) is True


def test_enforce_budget_raises_the_actionable_message_at_the_cap(db_session, reel, monkeypatch):
    monkeypatch.setattr(settings, "max_paid_llm_calls_per_reel", 2)
    _spend(db_session, reel.id, 1)
    enforce_budget(db_session, reel.id)
    _spend(db_session, reel.id, 1)
    with pytest.raises(ValueError, match=r"Paid LLM call budget exceeded for this reel \(2/2 metered stages\)"):
        enforce_budget(db_session, reel.id)
    _spend(db_session, reel.id, 1)   # the message shows the count, not the cap
    with pytest.raises(ValueError, match=r"\(3/2 metered stages\)"):
        enforce_budget(db_session, reel.id)
    with pytest.raises(ValueError, match=r"raise MAX_PAID_LLM_CALLS_PER_REEL in \.env\.$"):
        enforce_budget(db_session, reel.id)


def test_a_metered_nvidia_stage_counts_against_the_budget(db_session, reel, monkeypatch):
    monkeypatch.setattr(settings, "max_paid_llm_calls_per_reel", 1)
    metered_call(db_session, reel.id, "judge", FakeLLM(["x"]), lambda m: m.complete([]))
    assert budget_exhausted(db_session, reel.id) is True


def test_record_stage_and_paid_call_count_are_read_from_observability_at_call_time(db_session, reel):
    """One patch point each: a patch of engine.observability is seen by the module."""
    with patch("engine.observability.paid_call_count", return_value=10**6) as count:
        assert metered_call(db_session, reel.id, "x", FakeLLM(["y"]), lambda m: m.complete([]),
                            best_effort=True) is None
    count.assert_called_once_with(db_session, reel.id)
    stage = MagicMock()
    stage.return_value.__enter__.return_value = MagicMock(detail={})
    with patch("engine.observability.record_stage", stage):
        metered_call(db_session, reel.id, "x", FakeLLM(["y"]), lambda m: m.complete([]), attempt=3)
    stage.assert_called_once_with(db_session, reel.id, "x", provider="nvidia", model="m-1", attempt=3)
    assert _events(db_session, reel.id) == []


def test_the_meter_is_an_llm_provider():
    from engine.generation.llm import LLMProvider
    assert isinstance(Meter(FakeLLM([]), {}), LLMProvider)


def test_the_module_reads_settings_at_call_time(db_session, reel, monkeypatch):
    _spend(db_session, reel.id, 3)
    monkeypatch.setattr(settings, "max_paid_llm_calls_per_reel", 4)
    assert metered_llm.budget_exhausted(db_session, reel.id) is False
    monkeypatch.setattr(settings, "max_paid_llm_calls_per_reel", 3)
    assert metered_llm.budget_exhausted(db_session, reel.id) is True


# ── review round 1 ───────────────────────────────────────────────────────────────────────────

class _BilledThenBroken(FakeLLM):
    """Reports usage and then raises, as OllamaProvider does for a 200 reply with no choices."""

    def complete(self, messages, json_mode=True):
        self.last_usage = {"prompt_tokens": 900, "completion_tokens": 300}
        raise KeyError("choices")


def test_a_call_billed_before_it_failed_still_counts_its_tokens_and_cost(db_session, reel, prices):
    def degrading(m):
        try:
            m.complete([])
        except KeyError:
            return None

    metered_call(db_session, reel.id, "judge", _BilledThenBroken([]), degrading)
    (ev,) = _events(db_session, reel.id)
    assert (ev.tokens_in, ev.tokens_out, ev.detail["failed_calls"]) == (900, 300, 1)
    assert ev.cost_usd == pytest.approx(900 / 1e6 + 2 * 300 / 1e6)


def test_a_soft_limit_a_helper_swallowed_wins_over_a_later_error(db_session, reel):
    def swallow_then_fail(m):
        try:
            m.complete([])
        except Exception:
            pass
        raise ValueError("parse failed")

    with pytest.raises(SoftTimeLimitExceeded) as raised:
        metered_call(db_session, reel.id, "judge", FakeLLM([SoftTimeLimitExceeded()]), swallow_then_fail)
    assert isinstance(raised.value.__cause__, ValueError)
    (ev,) = _events(db_session, reel.id)
    assert ev.ok is False and ev.detail["error"].startswith("SoftTimeLimitExceeded")


def test_a_soft_limit_that_propagates_is_not_chained_to_itself(db_session, reel):
    with pytest.raises(SoftTimeLimitExceeded) as raised:
        metered_call(db_session, reel.id, "judge", FakeLLM([SoftTimeLimitExceeded()]), lambda m: m.complete([]))
    assert raised.value.__cause__ is None


def test_an_interrupt_during_a_call_counts_as_a_failed_call(db_session, reel):
    with pytest.raises(KeyboardInterrupt):
        metered_call(db_session, reel.id, "judge", FakeLLM([KeyboardInterrupt()]), lambda m: m.complete([]))
    (ev,) = _events(db_session, reel.id)
    # ok stays True: record_stage marks only Exception subclasses as failed (unchanged by this module)
    assert (ev.detail["calls"], ev.detail["failed_calls"]) == (1, 1)


# ── review round 2 ───────────────────────────────────────────────────────────────────────────

def test_a_model_id_longer_than_the_column_is_cut_to_255_characters(db_session, reel):
    metered_call(db_session, reel.id, "judge", FakeLLM(["x"], model="m" * 300), lambda m: m.complete([]))
    (ev,) = _events(db_session, reel.id)
    assert ev.model_name == "m" * 255


def test_a_score_of_zero_is_recorded(db_session, reel):
    def zero(m):
        m.complete([])
        m.score = 0

    metered_call(db_session, reel.id, "judge", FakeLLM(["x"]), zero)
    (ev,) = _events(db_session, reel.id)
    assert ev.score == 0


class _BilledThenSoftLimit(FakeLLM):
    """Reports usage and then hits the soft time limit (it can land after the reply arrived)."""

    def complete(self, messages, json_mode=True):
        self.last_usage = {"prompt_tokens": 900, "completion_tokens": 300}
        raise SoftTimeLimitExceeded()


def test_a_call_billed_before_the_soft_limit_landed_still_counts_its_tokens(db_session, reel, prices):
    with pytest.raises(SoftTimeLimitExceeded):
        metered_call(db_session, reel.id, "judge", _BilledThenSoftLimit([]), lambda m: m.complete([]))
    (ev,) = _events(db_session, reel.id)
    assert (ev.tokens_in, ev.tokens_out, ev.ok) == (900, 300, False)
    assert ev.cost_usd == pytest.approx(900 / 1e6 + 2 * 300 / 1e6)


@pytest.mark.parametrize("shutdown", [SystemExit(1), KeyboardInterrupt()])
def test_a_shutdown_after_a_swallowed_soft_limit_is_not_replaced(db_session, reel, shutdown):
    """A worker shutdown must reach job_task's shutdown path, not turn into an ordinary failure."""
    def swallow_then_shutdown(m):
        try:
            m.complete([])
        except Exception:
            pass
        raise shutdown

    with pytest.raises(type(shutdown)):
        metered_call(db_session, reel.id, "judge", FakeLLM([SoftTimeLimitExceeded()]), swallow_then_shutdown)


# ── review round 5 ───────────────────────────────────────────────────────────────────────────

@pytest.mark.parametrize("value", [-1, -0.5, -1e-9, 2**31, 10**400, 1e300])
def test_a_figure_outside_the_column_range_is_skipped(value):
    assert metered_llm._add(None, value) is None
    assert metered_llm._add(7, value) == 7


def test_the_running_total_never_passes_the_column_range():
    assert metered_llm._add(None, 2**31 - 1) == 2**31 - 1
    assert metered_llm._add(2**31 - 2, 5) == 2**31 - 2


class _HugeThenInterrupted(FakeLLM):
    """First call reports a token count no column (or float) can hold; the second is interrupted."""

    def __init__(self, interrupt):
        super().__init__([])
        self.interrupt = interrupt
        self.n = 0

    def complete(self, messages, json_mode=True):
        self.n += 1
        if self.n == 1:
            self.last_usage = {"prompt_tokens": 10**400, "completion_tokens": 3}
            return "x"
        self.last_usage = {}
        raise self.interrupt


@pytest.mark.parametrize("interrupt", [SoftTimeLimitExceeded(), SystemExit(1), KeyboardInterrupt()])
def test_a_huge_usage_figure_never_replaces_an_interrupt_and_the_row_is_kept(db_session, reel, prices, interrupt):
    with pytest.raises(type(interrupt)):
        metered_call(db_session, reel.id, "visuals", _HugeThenInterrupted(interrupt),
                     lambda m: [m.complete([]), m.complete([])])
    (ev,) = _events(db_session, reel.id)
    assert (ev.provider, ev.tokens_in, ev.tokens_out, ev.detail["calls"]) == ("nvidia", None, 3, 2)


def test_a_swallowed_soft_limit_is_still_raised_after_a_huge_usage_figure(db_session, reel, prices):
    def swallow(m):
        m.complete([])
        try:
            m.complete([])
        except Exception:
            return None

    with pytest.raises(SoftTimeLimitExceeded):
        metered_call(db_session, reel.id, "visuals", _HugeThenInterrupted(SoftTimeLimitExceeded()), swallow)


@pytest.mark.parametrize("interrupt", [SoftTimeLimitExceeded(), SystemExit(1)])
def test_a_pricing_failure_never_replaces_an_exception_in_flight(db_session, reel, interrupt):
    with patch("engine.generation.metered_llm.llm_cost_usd", side_effect=OverflowError("boom")), \
            pytest.raises(type(interrupt)):
        metered_call(db_session, reel.id, "judge", FakeLLM([interrupt]), lambda m: m.complete([]))
    (ev,) = _events(db_session, reel.id)
    assert ev.cost_usd is None


def test_a_pricing_failure_on_a_successful_stage_records_no_cost_and_keeps_the_result(db_session, reel):
    with patch("engine.generation.metered_llm.llm_cost_usd", side_effect=OverflowError("boom")):
        assert metered_call(db_session, reel.id, "judge", FakeLLM(["x"]), lambda m: m.complete([])) == "x"
    (ev,) = _events(db_session, reel.id)
    assert (ev.cost_usd, ev.ok, ev.tokens_in) == (None, True, 100)


def test_the_meter_hands_the_soft_limit_straight_back_to_the_stage(db_session, reel):
    """The Meter must not swallow the soft limit itself: a stage looping over calls stops at once
    instead of making further (possibly billed) calls until metered_call raises at the end."""
    llm = FakeLLM([SoftTimeLimitExceeded(), "b", "c"])

    def loop(m):
        for _ in range(3):
            m.complete([])

    with pytest.raises(SoftTimeLimitExceeded):
        metered_call(db_session, reel.id, "visuals", llm, loop)
    assert len(llm.seen) == 1


# ── review round 6 ───────────────────────────────────────────────────────────────────────────

def test_a_huge_figure_after_a_float_total_is_skipped_without_raising():
    assert metered_llm._add(12.5, 10**400) == 12.5
    assert metered_llm._add(12.5, 2**31) == 12.5


class _FloatThenHugeThenInterrupted(FakeLLM):
    """A float figure, then a call that reports a huge figure and is interrupted (round 6)."""

    def __init__(self, interrupt):
        super().__init__([])
        self.interrupt = interrupt
        self.n = 0

    def complete(self, messages, json_mode=True):
        self.n += 1
        if self.n == 1:
            self.last_usage = {"prompt_tokens": 12.5, "completion_tokens": 3}
            return "x"
        self.last_usage = {"prompt_tokens": 10**400, "completion_tokens": 4}
        raise self.interrupt


@pytest.mark.parametrize("interrupt", [SystemExit(0), KeyboardInterrupt(), SoftTimeLimitExceeded()])
def test_a_huge_figure_after_a_float_never_replaces_an_interrupt_even_in_a_degrading_helper(
        db_session, reel, interrupt):
    """The helpers catch Exception and degrade: an OverflowError raised in place of the interrupt
    would be swallowed there and the shutdown lost."""
    def degrading(m):
        m.complete([])
        try:
            m.complete([])
        except Exception:
            return None

    with pytest.raises(type(interrupt)):
        metered_call(db_session, reel.id, "enrich", _FloatThenHugeThenInterrupted(interrupt), degrading)
    (ev,) = _events(db_session, reel.id)
    assert (ev.tokens_in, ev.tokens_out, ev.detail["failed_calls"]) == (12.5, 7, 1)


@pytest.mark.parametrize("interrupt", [SystemExit(0), SoftTimeLimitExceeded(), ValueError("bad reply")])
def test_usage_accounting_that_raises_never_replaces_the_failed_calls_exception(db_session, reel, interrupt):
    with patch.object(Meter, "_add_usage", side_effect=OverflowError("boom")), pytest.raises(type(interrupt)):
        metered_call(db_session, reel.id, "judge", FakeLLM([interrupt]), lambda m: m.complete([]))


def test_a_zero_figure_counts_as_zero():
    assert metered_llm._add(None, 0) == 0
    assert metered_llm._add(5, 0) == 5


def test_a_skipped_figure_is_logged_shortened(caplog):
    with caplog.at_level("WARNING", logger="engine.generation.metered_llm"):
        metered_llm._add(None, 10**400)
    (record,) = caplog.records
    assert "skipped: outside 0..2147483647" in record.getMessage()
    assert "(401 chars)" in record.getMessage() and len(record.getMessage()) < 120


@pytest.mark.parametrize("raised", [SystemExit(1), KeyboardInterrupt()])
def test_a_shutdown_during_pricing_is_not_swallowed(db_session, reel, raised):
    def scored(m):
        m.score = 9
        return m.complete([])

    with patch("engine.generation.metered_llm.llm_cost_usd", side_effect=raised), pytest.raises(type(raised)):
        metered_call(db_session, reel.id, "judge", FakeLLM(["x"]), scored)
    (ev,) = _events(db_session, reel.id)   # the rest of the row is written before pricing (round 8)
    assert (ev.score, ev.cost_usd, ev.tokens_in, ev.detail["calls"], ev.detail["failed_calls"]) == (9, None, 100, 1, 0)


def test_a_soft_limit_landing_during_pricing_still_ends_the_stage(db_session, reel):
    with patch("engine.generation.metered_llm.llm_cost_usd", side_effect=SoftTimeLimitExceeded()), \
            pytest.raises(SoftTimeLimitExceeded):
        metered_call(db_session, reel.id, "judge", FakeLLM(["x"]), lambda m: m.complete([]))


def test_the_meter_reports_only_string_label_and_model(db_session, reel):
    seen = {}

    def look(m):
        seen["label"], seen["model"] = m.billing_label, m.model

    metered_call(db_session, reel.id, "judge", MagicMock(), look)
    assert seen == {"label": None, "model": None}


# ── review round 7 ───────────────────────────────────────────────────────────────────────────

def _degrading(m):
    try:
        return m.complete([])
    except Exception:
        return "fallback"


def test_a_soft_limit_landing_during_a_failed_calls_usage_accounting_still_ends_the_stage(db_session, reel):
    """The call fails with an ordinary error and the soft limit lands while its usage is read: the
    helper degrades on the ordinary error, so metered_call must raise the limit itself."""
    with patch.object(Meter, "_add_usage", side_effect=SoftTimeLimitExceeded()), \
            pytest.raises(SoftTimeLimitExceeded):
        metered_call(db_session, reel.id, "judge", FakeLLM([ValueError("http")]), _degrading)
    (ev,) = _events(db_session, reel.id)
    assert (ev.ok, ev.detail["calls"], ev.detail["failed_calls"]) == (False, 1, 1)


@pytest.mark.parametrize("shutdown", [SystemExit(1), KeyboardInterrupt()])
def test_a_soft_limit_during_a_shutdowns_usage_accounting_does_not_replace_it(db_session, reel, shutdown):
    with patch.object(Meter, "_add_usage", side_effect=SoftTimeLimitExceeded()), \
            pytest.raises(type(shutdown)):
        metered_call(db_session, reel.id, "judge", FakeLLM([shutdown]), _degrading)


@pytest.mark.parametrize("shutdown", [SystemExit(1), KeyboardInterrupt()])
def test_a_soft_limit_during_pricing_never_replaces_a_shutdown(db_session, reel, shutdown):
    with patch("engine.generation.metered_llm.llm_cost_usd", side_effect=SoftTimeLimitExceeded()), \
            pytest.raises(type(shutdown)):
        metered_call(db_session, reel.id, "judge", FakeLLM([shutdown]), lambda m: m.complete([]))
    (ev,) = _events(db_session, reel.id)
    assert (ev.cost_usd, ev.detail["calls"], ev.detail["failed_calls"]) == (None, 1, 1)


def test_a_soft_limit_during_pricing_leaves_the_soft_limit_in_flight_alone(db_session, reel):
    first = SoftTimeLimitExceeded("first")
    with patch("engine.generation.metered_llm.llm_cost_usd", side_effect=SoftTimeLimitExceeded("pricing")), \
            pytest.raises(SoftTimeLimitExceeded) as info:
        metered_call(db_session, reel.id, "judge", FakeLLM([first]), lambda m: m.complete([]))
    assert info.value is first


def test_a_soft_limit_during_pricing_wins_over_an_ordinary_error(db_session, reel):
    def fail(m):
        m.complete([])
        raise ValueError("bad reply")

    with patch("engine.generation.metered_llm.llm_cost_usd", side_effect=SoftTimeLimitExceeded()), \
            pytest.raises(SoftTimeLimitExceeded):
        metered_call(db_session, reel.id, "judge", FakeLLM(["x"]), fail)


def test_a_soft_limit_during_pricing_is_raised_after_the_rest_of_the_row_is_written(db_session, reel):
    def scored(m):
        m.detail["k"] = 1
        m.score = 7
        return m.complete([])

    with patch("engine.generation.metered_llm.llm_cost_usd", side_effect=SoftTimeLimitExceeded()), \
            pytest.raises(SoftTimeLimitExceeded):
        metered_call(db_session, reel.id, "judge", FakeLLM(["x"], usage=(5, 6)), scored)
    (ev,) = _events(db_session, reel.id)
    assert (ev.ok, ev.score, ev.cost_usd, ev.tokens_in, ev.tokens_out) == (False, 7, None, 5, 6)
    assert {k: ev.detail[k] for k in ("k", "calls", "failed_calls")} == {"k": 1, "calls": 1, "failed_calls": 0}


def test_a_soft_limit_during_pricing_leaves_a_swallowed_soft_limit_raised_over_a_later_error_alone(
        db_session, reel):
    first = SoftTimeLimitExceeded("first")

    def swallow_then_fail(m):
        try:
            m.complete([])
        except Exception:
            pass
        raise ValueError("later")

    with patch("engine.generation.metered_llm.llm_cost_usd", side_effect=SoftTimeLimitExceeded("pricing")), \
            pytest.raises(SoftTimeLimitExceeded) as info:
        metered_call(db_session, reel.id, "judge", FakeLLM([first]), swallow_then_fail)
    assert info.value is first


def test_a_soft_limit_call_whose_usage_accounting_raises_hands_the_soft_limit_to_the_stage(db_session, reel):
    """The stage itself must see the soft limit, not the bookkeeping's error: a degrading helper
    would otherwise carry on and make further (possibly billed) calls."""
    llm = FakeLLM([SoftTimeLimitExceeded(), "b"])
    caught = []

    def degrading_loop(m):
        for _ in range(2):
            try:
                m.complete([])
            except Exception as exc:
                caught.append(exc)
                return None

    with patch.object(Meter, "_add_usage", side_effect=OverflowError("boom")), \
            pytest.raises(SoftTimeLimitExceeded):
        metered_call(db_session, reel.id, "judge", llm, degrading_loop)
    assert [type(e) for e in caught] == [SoftTimeLimitExceeded]
    assert len(llm.seen) == 1


@pytest.mark.parametrize("error", [OverflowError("boom"), ValueError("boom"), TypeError("boom")])
def test_a_pricing_failure_is_logged(db_session, reel, caplog, error):
    with patch("engine.generation.metered_llm.llm_cost_usd", side_effect=error), \
            caplog.at_level("ERROR", logger="engine.generation.metered_llm"):
        metered_call(db_session, reel.id, "judge", FakeLLM(["x"]), lambda m: m.complete([]))
    (record,) = caplog.records
    assert record.getMessage() == "could not price stage judge" and record.exc_info is not None


def test_a_usage_figure_repr_of_exactly_40_characters_is_logged_whole():
    assert metered_llm._short(10**39) == repr(10**39)          # 40 characters
    assert metered_llm._short(10**40) == repr(10**40)[:20] + "...(41 chars)"



# ── review round 8 ───────────────────────────────────────────────────────────────────────────

class _CountsAccounting:
    """Patched over Meter._add_usage: raises the soft limit on the first (successful call's) read."""

    def __init__(self):
        self.n = 0

    def __call__(self, *args):
        self.n += 1
        if self.n == 1:
            raise SoftTimeLimitExceeded()


def test_a_soft_limit_landing_in_a_successful_calls_accounting_reaches_the_stage_and_ends_it(db_session, reel):
    llm = FakeLLM(["a", "b"], usage=(5, 6))
    caught = []

    def degrading_loop(m):
        for _ in range(2):
            try:
                m.complete([])
            except Exception as exc:
                caught.append(exc)
                return "fallback"

    with patch.object(Meter, "_add_usage", _CountsAccounting()), pytest.raises(SoftTimeLimitExceeded):
        metered_call(db_session, reel.id, "judge", llm, degrading_loop)
    assert [type(e) for e in caught] == [SoftTimeLimitExceeded]
    assert len(llm.seen) == 1
    (ev,) = _events(db_session, reel.id)
    assert (ev.ok, ev.detail["calls"], ev.detail["failed_calls"]) == (False, 1, 1)


def test_a_soft_limit_in_a_successful_calls_accounting_does_not_replace_a_later_shutdown(db_session, reel):
    def swallow_then_shutdown(m):
        try:
            m.complete([])
        except Exception:
            pass
        raise SystemExit(1)

    with patch.object(Meter, "_add_usage", _CountsAccounting()), pytest.raises(SystemExit):
        metered_call(db_session, reel.id, "judge", FakeLLM(["a"]), swallow_then_shutdown)



@pytest.mark.parametrize("shutdown", [SystemExit(1), KeyboardInterrupt()])
def test_a_shutdown_during_a_failed_calls_usage_accounting_is_not_swallowed(db_session, reel, shutdown):
    with patch.object(Meter, "_add_usage", side_effect=shutdown), pytest.raises(type(shutdown)):
        metered_call(db_session, reel.id, "judge", FakeLLM([ValueError("http")]), _degrading)


@pytest.mark.parametrize("error", [OverflowError("boom"), ValueError("boom"), TypeError("boom")])
def test_a_failed_calls_accounting_error_is_logged(db_session, reel, caplog, error):
    with patch.object(Meter, "_add_usage", side_effect=error), \
            caplog.at_level("ERROR", logger="engine.generation.metered_llm"):
        assert metered_call(db_session, reel.id, "judge", FakeLLM([ValueError("http")]), _degrading) == "fallback"
    (record,) = caplog.records
    assert record.getMessage() == "could not record the usage of a failed LLM call" and record.exc_info is not None



# ── review round 9 ───────────────────────────────────────────────────────────────────────────

@pytest.mark.parametrize("shutdown", [SystemExit(1), KeyboardInterrupt()])
def test_a_shutdown_in_a_successful_calls_accounting_counts_the_call_as_failed(db_session, reel, shutdown):
    with patch.object(Meter, "_add_usage", side_effect=shutdown), pytest.raises(type(shutdown)):
        metered_call(db_session, reel.id, "judge", FakeLLM(["x"]), _degrading)
    (ev,) = _events(db_session, reel.id)
    assert (ev.detail["calls"], ev.detail["failed_calls"]) == (1, 1)


@pytest.mark.parametrize("error", [OverflowError("boom"), ValueError("boom"), TypeError("boom"),
                                   KeyError("boom")])
def test_an_error_in_a_successful_calls_accounting_is_logged_and_the_reply_kept(db_session, reel, caplog, error):
    with patch.object(Meter, "_add_usage", side_effect=error), \
            caplog.at_level("ERROR", logger="engine.generation.metered_llm"):
        assert metered_call(db_session, reel.id, "judge", FakeLLM(["x"]), _degrading) == "x"
    (ev,) = _events(db_session, reel.id)
    assert (ev.ok, ev.detail["calls"], ev.detail["failed_calls"]) == (True, 1, 0)
    (record,) = caplog.records
    assert record.getMessage() == "could not record the usage of an LLM call" and record.exc_info is not None



@pytest.mark.parametrize("value, bits", [(10**4300, 14285), (10**5000, 16610)], ids=["4301-digits", "5001-digits"])
def test_a_figure_too_long_to_print_is_still_skipped(caplog, value, bits):
    """repr() refuses an int of more than 4300 digits (10**4300 has 4301); the figure is skipped and
    logged all the same."""
    with caplog.at_level("WARNING", logger="engine.generation.metered_llm"):
        assert metered_llm._add(7, value) == 7
    (record,) = caplog.records
    assert f"<int of {bits} bits>" in record.getMessage()



# ── review round 12 ──────────────────────────────────────────────────────────────────────────

def test_a_real_provider_reply_billed_without_content_still_counts_its_tokens(db_session, reel, prices):
    """OllamaProvider records the reply's usage before it reads the content, so a billed reply with
    no choices is still counted (design sections 5 and 8)."""
    from engine.generation.llm import OllamaProvider

    class _Resp:
        def raise_for_status(self):
            pass

        def json(self):
            return {"usage": {"prompt_tokens": 900, "completion_tokens": 300}, "choices": []}

    llm = OllamaProvider("https://integrate.api.nvidia.com/v1", "m", api_key="k", billing_label="nvidia")
    with patch("httpx.post", return_value=_Resp()):
        assert metered_call(db_session, reel.id, "judge", llm, _degrading) == "fallback"
    (ev,) = _events(db_session, reel.id)
    assert (ev.tokens_in, ev.tokens_out, ev.detail["calls"], ev.detail["failed_calls"]) == (900, 300, 1, 1)
    assert ev.cost_usd == pytest.approx(900 / 1e6 + 2 * 300 / 1e6)



# ── review round 13 ──────────────────────────────────────────────────────────────────────────

def test_a_real_provider_call_that_fails_before_a_reply_adds_no_earlier_tokens(db_session, reel):
    """A connect error must not re-add the previous call's usage. Two things guarantee it: the Meter
    adds nothing for a failed call whose provider never replaced its usage record (round 15), and
    OllamaProvider clears last_usage before the request (pinned by the `last_usage == {}` assert)."""
    import httpx
    from engine.generation.llm import OllamaProvider

    class _Resp:
        def raise_for_status(self):
            pass

        def json(self):
            return {"usage": {"prompt_tokens": 900, "completion_tokens": 300},
                    "choices": [{"message": {"content": "ok"}}]}

    llm = OllamaProvider("https://integrate.api.nvidia.com/v1", "m", api_key="k", billing_label="nvidia")

    def two_calls(m):
        m.complete([])
        try:
            m.complete([])
        except Exception:
            return "fallback"

    with patch("httpx.post", side_effect=[_Resp(), httpx.ConnectError("down")]):
        assert metered_call(db_session, reel.id, "judge", llm, two_calls) == "fallback"
    assert llm.last_usage == {}
    (ev,) = _events(db_session, reel.id)
    assert (ev.tokens_in, ev.tokens_out, ev.detail["calls"], ev.detail["failed_calls"]) == (900, 300, 2, 1)


def test_the_model_id_keeps_its_first_255_characters(db_session, reel):
    model = "a" * 255 + "b" * 45
    metered_call(db_session, reel.id, "judge", FakeLLM(["x"], model=model), lambda m: m.complete([]))
    (ev,) = _events(db_session, reel.id)
    assert ev.model_name == "a" * 255


def test_an_empty_model_id_is_recorded_as_given(db_session, reel):
    metered_call(db_session, reel.id, "judge", FakeLLM(["x"], model=""), lambda m: m.complete([]))
    (ev,) = _events(db_session, reel.id)
    assert ev.model_name == ""


def test_a_cap_of_zero_allows_no_paid_stage(db_session, reel, monkeypatch):
    monkeypatch.setattr(settings, "max_paid_llm_calls_per_reel", 0)
    assert budget_exhausted(db_session, reel.id)
    with pytest.raises(ValueError, match=r"\(0/0 metered stages\)"):
        enforce_budget(db_session, reel.id)


# ── review round 15 ──────────────────────────────────────────────────────────────────────────

class _FailsBeforeClearing(FakeLLM):
    """A provider whose second call fails before it replaces last_usage (a soft limit or shutdown
    landing at the very start of OllamaProvider.complete)."""

    def complete(self, messages, json_mode=True):
        if self.seen:
            self.seen.append((messages, json_mode))
            raise self.script.pop(0)
        return super().complete(messages, json_mode)


@pytest.mark.parametrize("error", [SoftTimeLimitExceeded(), SystemExit(1)], ids=["soft-limit", "shutdown"])
def test_a_call_failing_before_the_provider_replaces_its_usage_does_not_count_the_previous_call_again(
        db_session, reel, error):
    llm = _FailsBeforeClearing(["first", error], usage=(1000, 200))

    def two_calls(m):
        m.complete([])
        m.complete([])

    with pytest.raises(type(error)):
        metered_call(db_session, reel.id, "visuals", llm, two_calls)
    (ev,) = _events(db_session, reel.id)
    assert (ev.tokens_in, ev.tokens_out, ev.detail["calls"], ev.detail["failed_calls"]) == (1000, 200, 2, 1)


def test_no_further_call_is_made_once_a_helper_swallowed_a_soft_limit(db_session, reel):
    first = SoftTimeLimitExceeded()
    llm = FakeLLM([first, "never sent"])
    went_on = []

    def swallows_then_retries(m):
        try:
            m.complete([])
        except Exception:
            pass
        m.complete([])
        went_on.append(True)   # the second call must raise, not return a reply

    with pytest.raises(SoftTimeLimitExceeded) as raised:
        metered_call(db_session, reel.id, "judge", llm, swallows_then_retries)
    # the very limit the first call raised, not a fresh one chained to it (review round 16)
    assert (raised.value is first, raised.value.__cause__, went_on) == (True, None, [])
    assert len(llm.seen) == 1
    (ev,) = _events(db_session, reel.id)
    assert (ev.detail["calls"], ev.detail["failed_calls"]) == (1, 1)


@pytest.mark.parametrize("usage", [None, {"prompt_tokens": None, "completion_tokens": None}],
                         ids=["null-usage", "null-figures"])
def test_a_real_provider_reply_with_null_usage_records_no_tokens(db_session, reel, usage):
    """OllamaProvider reads `data.get("usage") or {}` and `usage.get(...) or 0`, so a null usage or
    null figures never fail the call (design section 5)."""
    from engine.generation.llm import OllamaProvider

    class _Resp:
        def raise_for_status(self):
            pass

        def json(self):
            return {"usage": usage, "choices": [{"message": {"content": "ok"}}]}

    llm = OllamaProvider("https://integrate.api.nvidia.com/v1", "m", api_key="k", billing_label="nvidia")
    with patch("httpx.post", return_value=_Resp()):
        assert metered_call(db_session, reel.id, "judge", llm, lambda m: m.complete([])) == "ok"
    assert llm.total_usage == {"prompt_tokens": 0, "completion_tokens": 0}
    (ev,) = _events(db_session, reel.id)
    assert (ev.tokens_in, ev.tokens_out, ev.detail["calls"], ev.detail["failed_calls"]) == (None, None, 1, 0)


def test_a_soft_limit_landing_before_a_call_counts_no_call(db_session, reel):
    """Review round 16: the Meter reads the provider's usage record before it counts the call, so a
    soft limit landing on that read counts nothing (it used to count a call that never happened)."""

    class _LimitOnFirstRead(FakeLLM):
        @property
        def last_usage(self):
            raise SoftTimeLimitExceeded()

        @last_usage.setter
        def last_usage(self, value):
            pass

    llm = _LimitOnFirstRead(["never sent"])
    with pytest.raises(SoftTimeLimitExceeded):
        metered_call(db_session, reel.id, "judge", llm, lambda m: m.complete([]))
    assert llm.seen == []
    (ev,) = _events(db_session, reel.id)
    assert (ev.detail["calls"], ev.detail["failed_calls"]) == (0, 0)


@pytest.mark.parametrize("usage,expected", [
    ({"prompt_tokens": 7}, (7, None)),
    ({"completion_tokens": 3}, (None, 3)),
], ids=["input-only", "output-only"])
def test_a_field_no_call_reported_stays_none_when_the_other_is_reported(db_session, reel, usage, expected):
    """Review round 17: tokens are None per field, never a made-up 0 for the field not reported."""
    class _Partial(FakeLLM):
        def complete(self, messages, json_mode=True):
            self.seen.append(messages)
            self.last_usage = dict(usage)
            return "x"

    metered_call(db_session, reel.id, "judge", _Partial([]), lambda m: m.complete([]))
    (ev,) = _events(db_session, reel.id)
    assert (ev.tokens_in, ev.tokens_out) == expected
    assert ev.cost_usd == llm_cost_usd("nvidia", *expected)



def test_a_call_reporting_zero_tokens_records_zero_not_none(db_session, reel):
    """Review round 22: "None when no call reported one" is per field, so a reported 0 is a 0."""
    metered_call(db_session, reel.id, "judge", FakeLLM(["x"], usage=(0, 0)), lambda m: m.complete([]))
    (ev,) = _events(db_session, reel.id)
    assert (ev.tokens_in, ev.tokens_out, ev.provider, ev.cost_usd) == (0, 0, "nvidia", 0.0)
