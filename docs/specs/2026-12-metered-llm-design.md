# Metered LLM stages

Candidate D1 of the 2026-12-07 full-codebase architecture review ("Metered LLM call", rated
"Strong", found independently by two explorers). Status: implemented.

## 1. Problem

Nine LLM stages each repeat the same bookkeeping by hand:

| Stage | Where | Calls per stage |
|---|---|---|
| `judge` | `worker/tasks/generate.py::_combined_score` | 1 |
| `enrich` (structured) | `_generate_from_structured_script` | 0 to ceil(n/3) |
| `enrich_conflict` | `_generate_from_structured_script` | 1 |
| `visuals` | `_generate_from_structured_script` | 1 to 3 |
| `caption_hashtags` (structured) | `_generate_from_structured_script` | 1 |
| `generate` | `_run_standard_path_attempts` | 1 |
| `enrich` (standard) | `_run_standard_path_attempts` | 0 to ceil(n/3) per platform |
| `caption_hashtags` (standard), `hook_variants` | `_best_effort_llm_call` | 1 |
| `context_enrich` | `worker/tasks/enrich_context.py` | 1 |

Each one does the following:
- picks a provider;
- works out its billing label again from settings: `"nvidia" if settings.nvidia_api_key else "ollama"` (7 times) or `is_nvidia_generation()` (2 times);
- opens `record_stage`;
- reads token usage, either as `last_usage` (6 sites) or as a `total_usage` before/after difference (3 sites);
- calls `llm_cost_usd`.

The cost cap (`paid_call_count`) counts the StageEvents whose label is "nvidia", so the cap depends on every site working out the label the same way the factory does. `StageEvent.model_name` is never set for an LLM stage; it is the field the NVIDIA model-drift incident needed. The "JSON object that wraps a list" unwrap is written three times.

Five helpers catch `except Exception` around their LLM call and swallow Celery's
`SoftTimeLimitExceeded` (an `Exception` subclass): `beat_enrichment._enrich_batch`,
`beat_enrichment._make_conflict_stub`, `llm_judge.judge_guide`,
`hook_variants.generate_hook_variants` and `context_enricher.llm_enrich`. Only
`generate._generate_caption_hashtags` re-raises it. A soft limit that lands in one of those five
calls is reported as "no result" and the task runs on past its limit. C2 fixed the same defect at 10
sourcer call sites.

## 2. Decisions (grilling, 2026-12-07)

1. All nine stages move to the new module.
2. The provider object carries its own `billing_label` ("nvidia"/"ollama") and `model`. The factory
   sets both from the same branch that picks the endpoint. Every LLM StageEvent gets `model_name`.
3. The budget still counts StageEvents (one per stage). The number of `complete()` calls is
   recorded as `detail["calls"]`, and calls that raised as `detail["failed_calls"]`. `ok` keeps its
   meaning (false only when an exception leaves the stage).
4. The soft-limit fix in the five helpers is its own first commit, with one test per clause.
5. Transient-error behaviour stays as it is per stage (see section 4: this ended up needing no
   parameter).
6. Tokens are the sum of each successful call's usage over the stage; `None` when no call
   succeeded.
7. Characterization first. The existing tests pass after the move; the only edits allowed are
   mechanical retargets of patch strings whose name moved, and they are proved mechanically.
8. The judge's neutral-50 outage behaviour (candidate D3) is out of scope.
9. `is_nvidia_generation()` becomes `get_llm_provider().billing_label == "nvidia"`.
10. The JSON unwrap is one DB-free function, with a flag for `_enrich_batch`'s single-object case.

## 3. Design

`engine/generation/metered_llm.py`:

```python
class Meter:                  # handed to the stage's `call`; satisfies LLMProvider
    model: str | None         # the wrapped provider's
    billing_label: str | None
    detail: dict              # the StageEvent's detail; the stage writes its own keys
    score: int | None
    def complete(self, messages, json_mode=True) -> str   # counted, delegates

def metered_call(db, reel_id, stage, llm, call: Callable[[Meter], T], *,
                 best_effort=False, attempt=None) -> T | None
def budget_exhausted(db, reel_id) -> bool
def enforce_budget(db, reel_id) -> None   # ValueError; today's _enforce_paid_call_budget message,
                                          # "calls" now "metered stages" (section 5)
```

The JSON unwrap went to `engine/generation/llm.py::unwrap_json_list(raw, *, lone_object_as_item=False)`
instead (section 4).

Invariants:
- One `metered_call` writes exactly one StageEvent, through `observability.record_stage`, however
  many `complete()` calls `call` makes:
  - `provider` = `"ollama"` when `llm.billing_label` is exactly `"ollama"`, otherwise `"nvidia"`
    (fail closed: a missing, non-string, empty or unknown label counts as paid); `model_name` = `llm.model` when it is a `str` (cut to 255 characters), else
    `None`;
  - `tokens_in`/`tokens_out` = the sum, per field, of the figures in `llm.last_usage` read after
    each call, a failed one included (`None` when no call reported one), except that a failed call
    whose provider never replaced its `last_usage` object adds nothing (section 22); a figure that is not a
    finite number, is negative, or would take the total past the Integer column's 2^31-1 is skipped
    (section 5);
  - `detail["calls"]` and `detail["failed_calls"]` are written after the stage, over anything the
    stage set, and `ev.score` = `meter.score` when the stage set one;
  - `cost_usd` = `llm_cost_usd(label, tokens_in, tokens_out)`, priced last, or `None` if pricing
    raises (a soft time limit landing during pricing is raised unless a soft limit or a shutdown is
    already in flight, and a shutdown landing there propagates; the rest of the row is already
    written: sections 14-15);
  - all of these are written in a `finally`, so a stage that raises still records its tokens, cost and
    call counts.
- The provider is an argument, so the call site builds it (no network call) before `metered_call`
  checks the budget, even for a best-effort stage that is then skipped (the removed
  `_best_effort_llm_call` built it only after the check). `llm.billing_label` and `llm.model` are read
  only when the stage runs. Any label other than exactly `"ollama"` is recorded and billed as
  `"nvidia"` (fail closed: an unlabelled or mislabelled provider cannot escape the budget); a model id is cut to the column's 255
  characters.
- `best_effort=True` and `budget_exhausted`: returns `None`, writes no row and makes no call.
- An exception that leaves `call` propagates, and `record_stage` records `ok=False` and
  `detail["error"]` exactly as today for an `Exception`; a `SystemExit`/`KeyboardInterrupt` leaves
  `ok=True` with no `error` key (unchanged: `record_stage` only catches `Exception`), now with
  `failed_calls` counting the interrupted call.
- `SoftTimeLimitExceeded` raised by a delegated `complete()` is remembered. If `call` swallows it
  and returns normally, or swallows it and then raises another `Exception`, `metered_call` raises
  the soft limit (chained to the other exception) inside `record_stage`, so the row records
  `ok=False`. The same holds for a soft limit that lands while a call's usage is being read, after a
  failed call (section 14) or a successful one (section 15). A `SystemExit`/`KeyboardInterrupt` is never replaced, so a worker shutdown still takes
  `job_task`'s shutdown path. Once `call` has swallowed one, the Meter makes no further call: its
  next `complete()` raises that same soft limit (section 22).
  This is a second line of defence for a limit raised by a call or by the Meter's usage accounting
  code, not a guarantee: the signal can land at any instruction, and one landing elsewhere in the
  Meter (a function's entry, its first lines, a logging call) is not stored, so a helper that
  swallowed it could still hide it (rounds 18 and 20). The guarantee is that every helper re-raises
  the soft limit, pinned per clause by `tests/test_llm_helpers_soft_limit.py` (the five degrading
  helpers), `tests/test_generate_task.py` (`_generate_caption_hashtags`) and
  `tests/test_metered_call_sites.py` (the visuals reply parsing).
- `metered_call` commits (through `record_stage`), so it is called only on a commit boundary, as
  every current site already is.
- `record_stage` and `paid_call_count` are read as `observability.<name>` when called, so there is one
  patch point for each.

Call sites keep their prompts, their helpers and how they use the result. The helpers stay DB-free
and receive the `Meter` as their `llm`. `_best_effort_llm_call` and `_enforce_paid_call_budget` are
removed; their callers use `metered_call(..., best_effort=True)` and `enforce_budget`.

## 4. Deviation from the grilling

The design round asked for a required `on_failure` (raise, or a fallback value) at each site. On
re-reading the call sites, an exception that leaves the helper propagates today at all nine stages,
including `_best_effort_llm_call` (`record_stage` re-raises). The degrading happens inside the
helpers (judge returns 50, enrich returns `{}`, and so on), and that stays there. A required
`on_failure` would therefore always be "raise" to keep behaviour, a seam with one value, so it is
left out. Decision 5 is met without it.

The JSON unwrap was planned inside `metered_llm.py` as `json_items`, raising when no list is found. It
is `llm.py::unwrap_json_list` instead: `beat_enrichment` and `hook_variants` would otherwise import a
module that writes StageEvents, and they are DB-free. It returns any non-object JSON value as parsed
(it does not raise), because that is what each of the three readers did with it (a JSON string reply
to the hook-variant call was iterated character by character; pinned in
`tests/test_llm_json_unwrap.py`, not endorsed).

Tokens: decision 6 said "the sum of each successful call's usage". Review round 1 found that a call
can be billed and still fail (`OllamaProvider` records `last_usage` before it reads the reply's
content, so an empty or malformed reply raises after the tokens were spent), and that the old
difference-based sites counted those tokens. So the rule is the sum of the usage figures every call
reported, a failed one included, `None` when none reported one (a provider reply without `usage` used
to give `None` at the single-call stages, and still does). A call that fails before a reply adds
nothing: `OllamaProvider` clears `last_usage` at the start of each call, and the Meter also adds
nothing when the provider never replaced its `last_usage` object, which covers a failure landing
before that clear (section 22).

Enrichment label: `get_enrichment_provider()`'s fallback (no NVIDIA key) used to be labelled
`"ollama"` at every call site even when `LLM_BASE_URL` pointed at NVIDIA (a manual NVIDIA setup). The
label now follows the endpoint the provider calls, as `get_llm_provider()`'s already did, so those
calls count toward the budget. `OllamaProvider` built by hand without a label is labelled by its
`base_url` the same way.

## 5. Behaviour changes (deliberate)

- `StageEvent.model_name` is set for every LLM stage.
- `detail["calls"]` and `detail["failed_calls"]` are added to every LLM stage.
- Tokens on a stage where no call reported usage are `None` (the three difference-based sites
  stored 0). Cost stays 0.0. A stage that raises still records the tokens and cost of the calls it
  made (the old sites, the multi-call visuals stage included, recorded none when a call raised out of
  the stage).
- An enrichment provider pointed at an NVIDIA URL without `NVIDIA_API_KEY` is labelled `"nvidia"`
  (was `"ollama"`), so its stages count toward the paid-call budget.
- A stage that raises after no call reported usage now stores `cost_usd = 0.0` (main stored `None`
  there, as the cost was never assigned). Every reader (`_pipeline_summary`, `estimate.py`) uses
  `or 0.0`, so nothing shown changes (review round 16).
- The startup model check's hint ("harmless if you haven't started `ollama serve` yet" or "check
  NVIDIA_API_KEY") follows the provider's billing label instead of its own URL test, so it also names
  NVIDIA_API_KEY for the NIM branch behind a gateway URL without "nvidia" in it (review round 14).
  The "nvidia" URL rule itself is unchanged from main: a case-sensitive substring test (review round
  13 made it ignore case; round 15 reverted that; changed afterwards, see sections 7 and 30).
- A stage whose provider's `billing_label` is anything but exactly `"ollama"` (missing, a MagicMock,
  empty, or an unknown string) records and is billed as `"nvidia"` (review rounds 2-3: fail closed).
  Production providers always have `"nvidia"` or `"ollama"`.
- Tokens are summed per field: a field no call reported stays `None` even when the other was
  reported (the difference-based sites stored 0); cost is unchanged by this. Any finite number counts
  (a float figure is stored and priced, as before); any figure that is not a number (a bool, string,
  object or list), NaN or infinity is skipped, and so is a negative figure or one that would take the
  stage's total past the Integer column's 2^31-1 (logged at WARNING). Before, each single-call site
  stored whatever the provider reported, so what such a figure did depended on the site, the label
  and the database: a negative figure was stored and priced as it was; a value the Integer column
  rejects (on Postgres a bool, an object, a list, an empty or non-numeric string, or a figure past the range;
  a numeric string such as "5" was converted and stored) failed the
  row's commit, which `record_stage` swallowed, losing a paid row; and under an NVIDIA label a truthy
  non-number or a figure too large to price made `llm_cost_usd` raise, failing the stage and the job
  (or sending the structured path to the standard path). The difference-based sites summed through
  `OllamaProvider.total_usage` instead, which turned a bool into 0 or 1 and raised on a truthy
  non-number (review round 11).
- If pricing the stage raises, `cost_usd` is `None` and the error is logged; it never replaces an
  exception already leaving the stage (review round 5). The one exception is a soft time limit
  landing during pricing: it is raised once the rest of the row is written, over an ordinary error but
  never over a soft limit or a shutdown already in flight (review rounds 6-7). A shutdown landing
  during pricing propagates; the score and call counts are written before pricing, so the row is
  complete apart from its cost (review round 8).
- A `usage` that is not an object (e.g. a list) records no tokens, and a figure that is a string is
  skipped while the other field is still recorded. Neither fails a degrading helper's stage any more.
  What happened before depends on the value, because `OllamaProvider.complete` reads
  `data.get("usage") or {}` and `usage.get(...) or 0`, so a falsy value never raises there:
  - a truthy non-object usage (a non-empty list or string, a non-zero number, `true`) and a non-empty string figure make
    `OllamaProvider.complete` itself raise, so the generate and visuals stages still fail on them,
    as before; at the degrading helpers' stages, the stage's own `usage.get(...)` raised
    `AttributeError` (non-object usage), or `llm_cost_usd` raised `TypeError` under an NVIDIA label
    (string figure), after the helper had degraded, which failed the StageEvent and then the job
    (judge, caption, hooks, context_enrich), or on the structured path (judge, enrich_conflict,
    caption) sent the reel to the standard path instead; the difference-based enrich site stored 0
    for each field from the string one onwards (a string `prompt_tokens` gave 0/0, a string
    `completion_tokens` gave the real input figure and 0);
  - a falsy non-object usage (`[]`, `""`, `0`, `false`) became `{}` inside the provider, so nothing
    failed;
  - an empty-string figure was stored as is by the single-call sites (a value Postgres rejects for an
    Integer column, so the row's commit failed and `record_stage` swallowed it) and counted as 0 by
    the difference-based site and by `llm_cost_usd`.
- `model_name` longer than 255 characters is cut to 255 (the column's size) rather than failing the
  row's commit.
- The `enforce_budget` message says "metered stages" instead of "calls" (the cap counts stages).
- The visuals stage re-raises a soft limit that lands while a reply is parsed (it used to start
  another attempt).
- The five helpers re-raise `SoftTimeLimitExceeded`. A soft limit in those calls now fails the task
  as intended, instead of being reported as "no result".

## 6. Commits

The implementation commits, after this design itself (7302270):

1. Soft-limit re-raise in the five helpers, with one test per clause (each fails without its clause).
2. Characterization tests on SQLite of the StageEvent fields every stage writes today (label,
   tokens, cost, detail keys). These are written against the old code.
3. `billing_label` and `model` on `OllamaProvider`, set by both factories, plus `is_nvidia_generation`.
4. `metered_llm.py` with direct tests (SQLite and a fake provider).
5. The nine stages moved onto it. Patch strings are retargeted mechanically and the change is
   proved by a normalized-AST diff. The commit-2 tests pass, changed only by the section 5 deltas.
6. The JSON unwrap: characterization tests first (own commit), then the change (own commit).
7. Docs: CLAUDE.md, CONTEXT.md, README.md and docs/architecture.md (and this document, marked
   implemented with the deviations of section 4 known then; review round 1 added the token rule
   and the enrichment label there).
8. Review round 1 fixes (section 8).
9. Review round 2 fixes (section 9).
10. Review round 3 fixes (section 10).
11. Review round 4 fixes (section 11).
12. Review round 5 fixes (section 12).
13. Review round 6 fixes (section 13).
14. Review round 7 fixes (section 14).
15. Review round 8 fixes (section 15).
16. Review round 9 fixes (section 16).
17. Review round 10 fixes (section 17).
18. Review round 11 fixes (section 18).
19. Review round 12 fixes (section 19).
20. Review round 13 fixes (section 20).
21. Review round 14 fixes (section 21).
22. Review round 15 fixes (section 22).
23. Review round 16 fixes (section 23).
24. Review round 17 fixes (section 24).
25. Review round 18 fixes (section 25).
26. Review round 19 fixes (section 26).
27. Review round 20 fixes (section 27).
28. Review round 21 fixes (section 28).
29. Review round 22 fixes (section 29).

`OllamaProvider.model` already existed before commit 3; commit 3 added only `billing_label`.

Done in that order. The commit-2 tests changed in commit 5 only by the section-5 deltas; the full
suite was 4724 passed and 3 skipped after commit 5, and 4762 tests are selected after commit 6.

## 7. Known limits

- The cap still counts stages, not calls (decision 3). A stage with up to 3 visuals calls or n/3
  enrich batches counts as 1; the real number is now visible in `detail["calls"]`.
- The structured path's stages are still not gated by the budget (unchanged).
- `record_stage` and the budget are still not fenced by the job's claim (unchanged, see the
  reaper-resume note in `generate.py`).
- A hand-set `LLM_BASE_URL` follows two separate rules (changed after this design's branch; before,
  one case-sensitive substring test on the whole URL decided both, so a local `http://nvidia-dgx.lan`
  was sent `NVIDIA_API_KEY` over plain http):
  - label (broad, fail closed): `nvidia` when the URL contains "nvidia" anywhere, in any case. An
    upper-case NVIDIA URL is no longer labelled `ollama`.
  - key (narrow, generation only): sent only over `https` to `nvidia.com` or a subdomain of it, parsed
    by `httpx.URL` (the library that opens the connection); the host must be `[a-z0-9.-]` labels, and a
    trailing dot or an unparseable URL gets no key.
  The enrichment fallback still sends no key. The NIM branches are unchanged: `NVIDIA_BASE_URL` is an
  explicit statement of where the key goes, so it is sent there whatever its host or scheme.
  Consequences: a gateway or plain-http URL that was set in `LLM_BASE_URL` and relied on the client's
  key now gets none (the startup model check warns; that warning does not echo the URL); use
  `NVIDIA_BASE_URL` with `USE_NVIDIA_FOR_GENERATION=true`: generation then takes its model from
  `NVIDIA_GENERATION_MODEL`, and enrichment/judge calls go to that URL too. A local box whose URL names NVIDIA is still billed as `nvidia` (counts
  toward the cap, 80 quality threshold), now in any case.
- A paid endpoint whose hand-set URL does not contain "nvidia" at all (a gateway that adds its own
  key) cannot be told from a free one by its URL and is labelled `ollama`, as on main.

## 8. Review round 1

Four personas (security, correctness, test quality, docs). No security finding. Fixed:

- Correctness: a failed but billed call's usage is counted; a stage that raises records its tokens and
  cost (`finally`); a soft limit a helper swallowed before raising something else wins over that
  error; the enrichment fallback and a hand-built provider are labelled by their endpoint (section 5).
- Test quality: a mutation run found 24 surviving mutants, 19 at the call sites (a stage handed the
  wrong provider or bypassing the meter, `best_effort` dropped or added, stage detail keys, the
  threshold, the unwrap flag) and 5 in the module and the providers (`except BaseException` narrowed,
  the soft limit over a later error, a failed call's usage, the two URL-based labels). The characterization now uses a distinct model per endpoint and
  role and a mixed NVIDIA/Ollama scenario, compares whole detail dicts and checks which endpoint each
  stage reached; `tests/test_metered_call_sites.py` covers the budget skips, the judge under a spent
  budget and the threshold. Re-run after the fixes:

| Mutant | Result |
|---|---|
| judge, conflict, visuals, caption, standard enrich, caption regeneration, hooks, context_enrich handed the other provider (G4, G6, G7, G8, G10, G11, G12, E1) | killed |
| `best_effort=True` dropped from caption regeneration / hooks (G13, G14), added to the judge (G37) | killed |
| standard enrich bypasses the meter (G30) | killed |
| `raw_len`, `variant_count`, `score_before`, `issues` detail keys zeroed (G20, G22, E2, E3) | killed |
| threshold always the NVIDIA one (G34) | killed |
| hook variants unwrap a lone object as an item (H1) | killed |
| `Meter.complete` catches `Exception` instead of `BaseException` (M16) | killed |
| a swallowed soft limit not raised over a later error (C1); a failed call's usage not counted (C2) | killed |
| hand-built provider / enrichment fallback always labelled `"ollama"` (C3, C4) | killed |
| `replaced` computed from the caption alone (G21) | equivalent: `_generate_caption_hashtags` returns both values or neither |

After the fixes the full suite is 4785 passed and 3 skipped (4788 selected, 89 files).

- Docs: stale names and counts in CLAUDE.md, docs/architecture.md, docs/data-model.md and the helper
  docstrings corrected.

## 9. Review round 2

Four personas. No blocker or major finding. Fixed:

- Security: an unlabelled provider was billed as free (now `"nvidia"`); a soft limit landing in the
  visuals stage's reply parsing was swallowed (now re-raised, test added); a shutdown after a
  swallowed soft limit was replaced by the soft limit (now only an `Exception` is); `model_name` over
  255 characters would fail the row's commit on Postgres (now cut).
- Correctness: a judge score of 0 was not pinned; partial-usage and non-int figures were undocumented
  deltas (section 5); stale `total_usage` comments.
- Test quality: the `generate`/`enrich` attempt numbers after attempt 1, `best_effort` added to the
  standard or structured stages under a spent budget, usage on a billed call that then hit the soft
  limit, `variant_count` other than 3, and two weak fixtures (`_Judge` totalled the neutral 50,
  `_MustNotBeCalled` raised into a swallowing helper). All covered now; the mutants are killed.
- Docs: stage counts (ten call sites, eight stage names), the Phase 8l delta list, this section 3
  invariant, `hook_variants` missing from the stage lists, and the proof script's exit status now
  includes its negative control.

After the fixes: 4807 tests selected; 4803 passed, 3 skipped and 1 failed: a timing-based sourcer
socket test (`test_sourcer_api_streaming.py`, untouched by this branch) that failed under machine load
and passes on its own.

## 10. Review round 3

Security: clean. Correctness: a float token figure was dropped (cost under-reported; now counted as
before) and a non-object `usage` no longer failing the stage was undocumented (now in section 5).
Test quality: 109 mutants, 105 killed, three equivalent, one not (an empty-string label was not
tested); the reviewer also found, by reading, that an unknown string label (e.g. `"NVIDIA"`) was
billed as free. Now only exactly `"ollama"` is free,
with a test over empty, case-variant, unknown and non-string labels.
Docs: section 3 still said an unlabelled provider records `None` (it is billed as `"nvidia"`), the
`enforce_budget` message was called unchanged, the commit list stopped at round 1, the round-2 test
figures did not add up, and a few names and docstrings lagged; all corrected. Pre-existing issues the reviewers found and this branch leaves unchanged, recorded for
follow-up: the best-effort budget check's SELECT leaves a transaction open across the LLM call (same
as the removed `_best_effort_llm_call`); `OllamaProvider` does not validate its API key, so a key with
a trailing newline makes h11 echo it into an error (and so into `job.error`); a usage figure beyond the
Integer column fails the row's commit, which is swallowed (fixed in review round 5: such figures
are now skipped).

After the fixes: 4815 tests selected; 4811 passed, 3 skipped and 1 failed: a timing-based watchdog
socket test (`test_sourcer_watchdog.py`, untouched by this branch) that failed at a load average near
40 and passes on its own.

## 11. Review round 4

Security: clean. Correctness: the reviewer's run ended on a network error before it reported; round 5
repeats it. Test quality: 93 mutants, 89 killed, three equivalent, one not: the NaN token case could not fail
on SQLite (it stores a NaN as NULL), so `_add` is now tested directly. Docs: CONTEXT.md and
docs/data-model.md stated the billing label without the fail-closed rule, CLAUDE.md credited
`test_llm_helpers_soft_limit.py` with six helpers (it has five), the README called the cap a count of
calls, and a few figures and examples lagged; all corrected.

After the fixes: 4818 tests selected; 4815 passed and 3 skipped.

## 12. Review round 5

Security: a token figure too large for a float (a 315-digit int from a broken endpoint) made the
pricing in `metered_call`'s `finally` raise `OverflowError`, which replaced a soft time limit or a
worker shutdown already in flight, and the row was lost (the value could not be stored). On the
structured path the `OverflowError` was caught and the task ran on past its soft limit. Fixed twice
over: figures outside 0..2^31-1 (per figure and as a running total) are skipped, and the pricing call
in the `finally` can no longer raise. Tests: the range, a huge figure followed by a soft limit, a
`SystemExit` or a `KeyboardInterrupt` (the original propagates and the row is kept), a swallowed soft
limit after a huge figure, and a pricing failure with and without an exception in flight; five
mutants on the new guards are killed.

Correctness (797-scenario differential against main, plus SQL/commit traces and a 200,000-value
unwrap fuzz): no code finding; four section-3/5 wording nits (string token figures and the
structured-path fallback missing from the "no longer fails" delta, the visuals stage left out of the
"recorded none" note, and `ok=False` claimed for a shutdown), all corrected.

Docs: the commit list stopped at round 3, CLAUDE.md counted three review-round commits and still said
`is_nvidia_generation()` selects the provider, and the data model said tokens are recorded only for
NVIDIA calls; all corrected.

Test quality: 101 mutants, 93 killed, four equivalent, four not: the Meter swallowing the soft limit
itself (a looping stage would keep calling), the entry budget gate (killed only by accident; it is the
structured path's only gate), the NIM branches' explicit label (the URL fallback hid it, and a test
pinned the URL heuristic), and an object value ahead of the list in the unwrap; plus `" ollama"` as a
label, a fifth mutant from outside the 101. Tests added for each and the URL-heuristic test replaced;
all five mutants are now killed.

After the fixes: 4853 tests selected; 4850 passed and 3 skipped.

## 13. Review round 6

Security: round 5's range check ran after the addition, so a float running total plus a 310-digit int
raised `OverflowError` before the check. In `Meter.complete`'s failure branch that replaced a
`SystemExit`/`KeyboardInterrupt` already propagating, and the degrading helpers then swallowed it, so
a worker shutdown was lost. Fixed: each figure is range-checked before it is added, and an ordinary
error in usage accounting on a failing call is logged instead of raised (a soft limit or a shutdown
landing there is handled separately: sections 14-15). Tests: the float-then-huge sum, an
interrupt after a float and a huge figure inside a degrading helper, and accounting that raises while
a call fails; three mutants on the new guards are killed. Pre-existing and unchanged:
`OllamaProvider.total_usage += ...` (llm.py) overflows on the same figures inside the provider (an
ordinary `OverflowError` from `complete`); nothing reads `total_usage` in production since this
branch.

Correctness (4,389-scenario differential, SQL traces, 100,000-value unwrap fuzz): no code finding;
four wording nits in sections 3 and 5 (the skip rules missing from the section 3 invariant, figures
that are objects or lists, the per-field effect of a string figure, and the old pricing failure on a
figure too large to price), corrected. Docs: the round-5 range claim was false at that commit (fixed
by this round's code change), helper docstrings and four docs still said the hook-variant and judge
helpers never raise, the summaries lacked the range and pricing rules, the `LLMProvider` protocol
declared `str` where the Meter has `str | None`, and a dead `total_usage` fixture attribute; all
corrected.

Test quality: 116 mutants, 104 killed, four equivalent, eight not: the overflow above (fixed) and
seven test gaps; the reviewer also found that a soft limit landing during pricing was swallowed by the
pricing guard (now re-raised). The seven gaps were closed: the per-attempt budget gate past attempt 1 (its old test covered only the first), the manual
NVIDIA branch sending the key, a zero figure, the skipped-figure warning, a shutdown during pricing,
the Meter's label/model sanitization and an explicit label kept as given. Nine mutants re-run on the
fixes: all killed.

After the fixes: 4871 tests selected; 4868 passed and 3 skipped.

## 14. Review round 7

Security and correctness (a 4,755-scenario differential with SQL traces and a 100,010-reply unwrap
fuzz, no other difference from main than section 5 lists): a soft time limit landing while a failed
call's usage was read was caught by the accounting guard's `except Exception`, logged and dropped,
so a degrading helper turned the call's ordinary error into "no result" and the task ran on past its
limit. Fixed: the guard keeps the soft limit for `metered_call` to raise without raising it over the
exception already propagating. Correctness also found that round 6's re-raise of a soft limit during
pricing replaced a `SystemExit` in flight and skipped the score and call counts. Fixed: the pricing
soft limit is held, the rest of the row is written, and it is raised only when nothing or an ordinary
error is in flight (never over a soft limit or a shutdown). Section 12's "the pricing call in the
`finally` can no longer raise" was not true of a `BaseException` (a soft limit or a shutdown during
pricing). Three wording nits in section 5 (the string-figure effect per field, the stages that still
fail on a malformed usage, and what a negative or bool figure did before) are corrected.

Docs: the retarget proof compared its base with the working tree, and round 6's edit to
`tests/test_generate_task.py` made it fail at HEAD; it now compares commit 5's parent with commit 5
itself (both through `git show`) and passes. Three statements that hook variants never fail the job
lacked the soft-limit exception, the pricing rule and the running-total rule were incomplete in
CLAUDE.md, `cost_usd` in data-model.md still said NVIDIA calls only, and a test docstring and a
section range were out of date; all corrected.

Test quality (137 mutants on HEAD before these fixes, 124 killed, five equivalent, eight not: the three
soft-limit windows above, already fixed, and the five gaps that follow): the enrichment NIM branch's API key was never asserted (a
mutant dropping it, which would 401 every enrichment, judge, caption and hook call while each helper
degraded quietly, survived), a non-"ollama" label was not checked to be priced as NVIDIA, the
soft-limit branch's guarded accounting was only observed at `metered_call` level, the pricing
failure's log line and the 40-character `_short` boundary were unpinned. All closed. The mutant that
sends the key from the enrichment fallback is equivalent: that branch runs only when there is no key.

Tests: twelve added to `tests/test_metered_llm.py` (the soft limit during a failed call's accounting,
with an ordinary error and with a shutdown in flight; the soft limit during pricing with a shutdown,
a soft limit, an ordinary error and a helper's swallowed soft limit in flight, and on a scored
successful stage; the stage seeing the soft limit when its accounting raises; the pricing log; the
`_short` boundary), the label test now checks the cost, and the enrichment truth table checks the
headers. Thirteen mutants on the fixes and the new tests: twelve killed, one equivalent.

After the fixes: 4883 tests selected; 4880 passed and 3 skipped.

## 15. Review round 8

Security: clean. Correctness (a 3,144-scenario differential with SQL traces): two narrow windows in
`metered_call`'s own bookkeeping. A `SystemExit`/`KeyboardInterrupt` landing during pricing left the
`finally` before the score and the call counts were written (section 3 says a raising stage still
records them); fixed by writing them before pricing, which is now the last step. A soft limit landing
in a successful call's usage accounting was not remembered, so a helper that swallowed it would have
hidden it (no production helper does: all re-raise it); fixed: the Meter keeps it, counts the call
as failed and hands it to the stage, as on the failure path.

Docs: the build-status paragraph overstated two deltas (a non-object usage (a truthy one: see section 17) still fails the generate
and visuals stages; a negative figure used to be stored, not to fail the row), the cap was
still described as a count of calls in `api/config.py`, `.env.example` and the PRD, the README's
pipeline-panel paragraph called its rows one per LLM call (they are one per stage), the roadmap's Phase 3.6 lines lacked the soft-limit exception for
`llm_enrich`, and a module summary, a section range and a test docstring were incomplete; all
corrected.

Test quality (126 mutants on HEAD before these fixes, 112 killed, 11 equivalent, three not: the
successful-call accounting window above, already fixed, and two variants of the untested shutdown
below; the reviewer also flagged an unpinned log line and a missing unwrap row): a shutdown landing during a failed call's usage
accounting was untested (a guard widened to catch it would lose the shutdown), the accounting
guard's log line was unpinned, and `unwrap_json_list` had no row for an empty object. All closed.

Tests: five added to `tests/test_metered_llm.py` (the soft limit in a successful call's accounting
reaching the stage and ending it, and not replacing a later shutdown; a shutdown during a failed
call's accounting, with `SystemExit` and `KeyboardInterrupt`; the accounting log line), the
shutdown-during-pricing test now checks the row, and one row added to `tests/test_llm_json_unwrap.py`.
Ten mutants on the fixes and the new tests: all killed.

After the fixes: 4889 tests selected; 4886 passed and 3 skipped.

## 16. Review round 9

Security: clean. Correctness (a 2,285-scenario differential with SQL traces; every other difference
is a section 5 item): after a successful call, only a soft limit landing in the usage accounting was
handled; a `SystemExit`/`KeyboardInterrupt` there left `failed_calls` at 0 (section 3 says a shutdown
leaves `failed_calls` counting the interrupted call), and an ordinary error there turned the
successful call into a failure the stage saw, where the failure path only logs it. Fixed: a shutdown
there counts the call as failed and propagates; an ordinary error is logged and the call's reply is
kept (not reachable with `OllamaProvider`, whose `last_usage` after a successful call is always a
dict).

Docs: section 15 counted seven tests where five were added (the collected parametrized cases), its
pipeline-panel item described the wrong README sentence, section 13 still said failing-call
accounting could no longer raise, sections 12, 14 and 15 counted survivors inconsistently,
architecture.md still said `cost_usd` is populated for NVIDIA calls only and drew the generation flow
with `record_stage(...)` where the stages now call `metered_call(...)`, and `tests/test_llm_judge.py`'s
docstring lacked the soft-limit exception; all corrected.

Test quality (148 mutants on HEAD before these fixes, 134 killed, 12 equivalent, two not: both on the
same successful-call shutdown window, fixed above). Two nits: the budget gate before standard attempt
1 was pinned only by call-order `side_effect` sequences, so a real-row test now has the structured
path spend the budget and fall back; and `_short` called `repr()` on an int of more than 4300 digits,
which raises (unreachable through `OllamaProvider`, whose JSON parser refuses such an int), so such a
figure is now described by its bit length.

Tests: four added to `tests/test_metered_llm.py` (a shutdown in a successful call's accounting, with
`SystemExit` and `KeyboardInterrupt`, counts the call as failed; an ordinary error there is logged and
the reply kept; a figure too long to print is still skipped) and one to
`tests/test_metered_call_sites.py` (the attempt-1 gate after a structured fallback, on real rows).
Eight mutants on the fixes and the new tests: all killed.

After the fixes: 4894 tests selected; 4891 passed and 3 skipped.

## 17. Review round 10

Security: clean. Correctness (a 4,448-scenario differential with SQL traces, a 192-cell matrix on
`metered_call` and a 30,000-reply unwrap fuzz): no code finding; section 5's description of what a
malformed usage did before was wrong for falsy values (an empty string, an empty list), which
`OllamaProvider` turned into 0 or `{}`; the bullet now separates the cases.

Test quality (132 mutants, 116 killed, 13 equivalent, three not): `_short`'s big-int threshold was
not pinned where `repr()` starts refusing (10**4300), so `_short` now catches `repr()`'s `ValueError`
instead of guessing a threshold; moving the entry budget gate out of `_prepare_generate` (so its
failure would bump `attempts`) went unnoticed; and the gate before standard attempts 2 and 3 was
pinned only by a call-order `side_effect`. Tests: the 10**4300 case, `attempts`/`started_at`
asserted on the over-budget test, and a real-row test where attempt 1's own rows refuse attempt 2.
Four mutants on the fixes: all killed.

Docs: CLAUDE.md and the PRD said the
budget is enforced "before each retry", where it runs before every standard attempt, the first
included; sections 10, 11 and 13 did not state how many surviving mutants were not equivalent, and
section 10's two items included one found by reading, not a mutant; the provider-routing block in
architecture.md did not show that an `LLM_BASE_URL` containing "nvidia" is labelled `nvidia` (and, for
generation, sends the key); two CLAUDE.md test entries cited the wrong section range or mixed a test
into a battery note; section 16 said `last_usage` is always a dict where that holds only after a
successful call; the `paid_call_count` and `llm_cost_usd` docstrings still spoke of NVIDIA endpoints
and single calls. All corrected.

After the fixes: 4896 tests selected; 4893 passed and 3 skipped.

## 18. Review round 11

Security: clean. Correctness (an 8,992-scenario differential with SQL traces and an independent
check of every HEAD row against the documented rules): no code finding; section 5 described what a
bool and an object or list token figure did before as if every site and database behaved alike (a
single-call site stored the raw value, which Postgres rejects for an Integer column); the bullet now
says what depended on the site, the label and the database. Docs: the CLAUDE.md build-status
summary and section 15 said a non-object usage fails the generate and visuals stages (only a truthy
one does), the roadmap still said the budget is checked "before each retry", the README's
pipeline-panel sentence left out the render's composite stage, and section 6's commit list did not
name the design commit; all corrected.

Test quality (144 mutants, 132 killed, 9 equivalent, three not): the "nvidia" substring rule in both
factories was tested only with the canonical NIM URL (narrowing it to that URL survived, which would
bill a proxy-style NVIDIA URL as free), and the explicit-label test used only lower-case labels.
Tests: a proxy-style URL containing "nvidia" added to the factory truth tables (16 more parametrized
cases) and "Ollama"/"NVIDIA" to the explicit-label test (2 more). Three mutants on the new tests: all killed.

After the fixes: 4914 tests selected; 4911 passed and 3 skipped.

## 19. Review round 12

Security: clean. Correctness (a 4,872-scenario differential, a 980-cell precedence matrix on
`metered_call` and a 20,007-reply unwrap fuzz): no code finding; section 5 counted every string
figure among the values Postgres rejects, where a numeric string such as "5" is converted and
stored; corrected. Docs: CLAUDE.md's module entry said an exception leaving the stage records
`ok=False`, which holds only for an `Exception` (a shutdown keeps `ok=True`); corrected.

Test quality (121 mutants, 110 killed, 6 equivalent, one left out as not a gap, four not): nothing
pinned that `OllamaProvider.complete` records `last_usage` before it reads the reply's content (only
fakes covered "a billed-then-failed call's usage counts"), a negative fractional figure was not
tested (two mutants: a bound of -1 and of -0.5), and the budget message's count was pinned only where it equals the cap. Tests: a real
`OllamaProvider` reply with usage and no choices through `metered_call` (900/300 tokens and their
cost recorded), -0.5 and -1e-9 added to the range test, and a count of 3 against a cap of 2 in the
message test. Four mutants on the new tests: all killed.

After the fixes: 4917 tests selected; 4914 passed and 3 skipped.

## 20. Review round 13

Security: clean. Correctness: no code finding; section 5's list of truthy non-object usages that
make `OllamaProvider.complete` raise named only a non-empty list or string; corrected. Docs:
section 19 did not say which two mutants the negative-fraction test kills; corrected.

Test quality (no bug, unpinned properties):
- the "nvidia" URL rule was case-sensitive, so an upper-case NVIDIA URL was billed as free; now
  matched ignoring case at all three sites (a deliberate delta at the time; reverted in round 15,
  section 22) and pinned;
- nothing pinned that a real `OllamaProvider` call failing before a reply (a connect error) adds no
  tokens from the call before it (`last_usage` cleared first);
- the soft-limit clauses were tested only for `complete()` raising, not for the reply's parsing (four
  helpers);
- the judge's reasons reaching the retry feedback, a judge score of 0, all three hook variants
  returned and all 15 regenerated hashtags kept were not pinned;
- the model-id cut was tested only against 255 characters of one letter; an empty model id; a cap of
  0; the budget message's "raise MAX_PAID_LLM_CALLS_PER_REEL in .env" hint; one unwrap row (an object
  whose first list is empty); the pricing and failed-call accounting guards tested only with
  `OverflowError`.

Tests for each (33 more). Mutants on the fixes and the new tests: the `.lower()` removed at each of
the three sites, the model cut to 254 characters or taken from the end, the cap-0 gate weakened, two
hook variants, ten hashtags, the judge's reasons dropped, `last_usage` no longer cleared, an empty
model id stored as `None`, and the parse in each of the four helpers wrapped in its own
`except Exception`: all 15 killed.

After the fixes: 4950 tests selected; 4947 passed and 3 skipped.

## 21. Review round 14

Security: clean. Correctness: no behaviour bug; section 5's round-13 bullet left out that the case
rule also moves an upper-case NVIDIA URL to the 80 quality threshold, and the startup model check's
hint still tested the URL case-sensitively (it now follows the provider's billing label). Docs:
CLAUDE.md's Phase 8l deltas and its `test_llm_billing_label.py` entry, two test-file docstrings and
the `_generate_caption_hashtags` bullet (which still named the old `paid_call_count` gate) were
stale; corrected.

Test quality (51 mutants, 43 killed, 6 equivalent, two not): every judge test had at most one reason,
so truncating or deduplicating `detail["reasons"]` survived, and `variant_count` was never tested at
0, the row's only sign that a hook-variant call ran and degraded. Tests: three reasons with a repeat,
asserted in order on the retry feedback and the row; a hook-variant reply of `{}` and one that
raises, each recording `variant_count == 0` and one call; the hint for an upper-case NVIDIA URL, a
gateway URL labelled `nvidia` and a local URL. Five mutants on the fixes (the hint back to the URL
test, the reasons cut to one or deduplicated, `variant_count` left `None` or dropped when there are
no variants): all killed.

After the fixes: 4955 tests selected; 4952 passed and 3 skipped.

## 22. Review round 15

Security (minor): round 13's case-insensitive "nvidia" match also sent `NVIDIA_API_KEY` to any host
whose URL names NVIDIA in any case, including a local box over plain http (`http://Nvidia-DGX.lan`)
or a query string (`?gpu=NVIDIA`), where main sent none; it also billed those calls and raised their
quality threshold. Reverted to main's case-sensitive rule at all three sites, recorded in section 7
with the real fix (decide from the parsed host, require https). The startup check's hint keeps
following the billing label (round 14). Security (nit): once a helper had swallowed a soft limit, the
Meter still forwarded further calls to the provider; `Meter.complete` now raises the stored soft
limit before making another call.

Correctness (nit): a soft limit or shutdown landing after the Meter counted a call but before
`OllamaProvider.complete` cleared `last_usage` made the failed call count the previous call's usage
again (twice the tokens and cost in a multi-call stage). The Meter now remembers the usage record
held before each call and, on failure, adds nothing if the provider never replaced it.

Docs (nits): `docs/evaluation.md` stated the quality-threshold rule as only
`USE_NVIDIA_FOR_GENERATION`; `docs/roadmap.md` still named the `paid_call_count` gate for the
caption regeneration; the module docstring of `tests/test_metered_call_sites.py` did not list the
round 13-14 tests. Corrected.

Test quality (68 mutants, 63 killed, 3 equivalent, two not): nothing pinned that `OllamaProvider`
tolerates a null `usage` (only a missing key was tested) or null token figures, both claimed in
section 5. Tests: a null usage and null figures through the provider and through `metered_call`
(no tokens, no failed call), a call failing before the provider replaces its usage (soft limit and
shutdown: the first call's tokens only), and no further call after a swallowed soft limit. The
upper-case URL cases in the billing-label tests now pin main's behaviour; round 14's upper-case case
in the hint test was dropped. Seven mutants
(each fix removed, `or {}` and `or 0` dropped, `.lower()` put back at each of the three sites): all
killed.

After the fixes: 4961 tests selected; 4958 passed and 3 skipped.

## 23. Review round 16

Security: clean. Correctness (nits): the round-15 read of the provider's usage record ran after the
call was counted, so a soft limit landing on that line counted a call that never happened; it now
runs first. Section 5 did not say a stage that raises with no reported usage stores a cost of 0.0
(main: `None`); added. Docs: section 3's invariants and section 4 did not state the two round-15
rules (no further call after a swallowed soft limit; no usage added for a failed call whose provider
never replaced its record); section 7 said a local "nvidia" URL is sent the key by both factories
(only generation is); CLAUDE.md's "Not done" list left out the section 7 URL gap. Corrected.

Test quality (41 mutants, 33 killed, 6 equivalent, two not): the "no further call" test returned the
second call's result, so a guard returning `""` instead of raising survived, and so did one raising
a fresh `SoftTimeLimitExceeded` (a soft limit chained to a soft limit). The test now fails if the
helper gets past the second call and asserts the raised limit is the first one, unchained; a new
test makes the provider's usage record raise the soft limit when read and checks no call is
counted. Its
reviewer also noted the success path's `if self._soft_limit is None` is now always true; kept as a
guard and commented. Mutants on the fixes (the read moved back after the count, the guard returning
`""`, the guard raising a fresh limit): all killed.

After the fixes: 4962 tests selected; 4959 passed and 3 skipped.

## 24. Review round 17

Security and correctness: clean. Docs (nit): CLAUDE.md's Phase 8l list of deliberate deltas left out
the round-16 one (a raising stage with no reported usage stores a cost of 0.0, main `None`); added.

Test quality (100 mutants, 90 killed, 8 equivalent, two not): no test had a call report only one of
the two token figures, so storing 0 for the other survived (the contract is `None` per field); and
the standard path's `shallow_beats` count (body beats under 25 words, moved verbatim from main) was
never tested at exactly 25 words. The too-few-hashtags test's name suggested it pinned the `and
hashtags` half of `replaced`, which `_generate_caption_hashtags` never reaches (it returns `("", [])`);
its docstring now says so. Tests: input-only and output-only usage (the other field stays `None`,
priced as such) and a guide with 24- and 25-word body beats (one shallow). Mutants on the new tests
(a made-up 0 for the missing field, `<= 25`, `< 24`): all killed.

After the fixes: 4965 tests selected; 4962 passed and 3 skipped.

## 25. Review round 18

Security, docs and test quality: clean (test quality ran 114 new mutants, 106 killed; the 8 survivors
are equivalent, nearly equivalent or in lines moved verbatim from main). Correctness (nit): section
3 and the module docstring said a helper that swallows a soft limit "cannot hide it"; a limit landing
on `Meter.complete`'s first lines, before the call, is not stored, so that holds only for a limit
raised by a call or landing in the usage accounting. Both now say so. No code change.

After the fixes: 4965 tests selected; 4962 passed and 3 skipped.

## 26. Review round 19

Security: clean. Correctness (nit): the comment in `_add_usage_while_failing` said its bookkeeping
never replaces the call's own exception; a shutdown landing there does (intended: a shutdown always
takes its own path). Reworded. Docs (nits): two summary sentences (CLAUDE.md's "LLM helpers re-raise
Celery's soft time limit" bullet and architecture.md's `metered_llm.py` row) still had round 18's
unscoped claim; section 6 item 7 left out this document; the module docstring of
`tests/test_llm_helpers_soft_limit.py` did not mention the round-13 parse-time tests. Corrected.

Test quality (91 mutants, 79 killed, 9 equivalent, 2 in lines moved verbatim from main, one not):
nothing pinned the cost of a stage that makes no call (0.0, as on main; storing `None` survived).
The no-call test now asserts an NVIDIA-labelled stage costs 0.0. That mutant (`... if meter.calls
else None`) is killed.

After the fixes: 4965 tests selected; 4962 passed and 3 skipped.

## 27. Review round 20

Security and test quality: clean (86 new mutants, 79 killed, 7 equivalent). Correctness and docs
(nits, same root): a soft limit landing as `_add_usage_while_failing` is entered, or inside a
`_log.exception` handler, is not stored by the Meter (CPython checks for a pending signal at a
function's entry, outside its try, and logging runs outside the guards), so a swallowing helper could
hide it; the docs and a test docstring still read as if the Meter caught every limit "landing in its
accounting". Several rounds have each found one more signal-timing window in the Meter (sections 14-16,
22-23, 25 and 27): the signal can land at any instruction,
so closing them one by one does not converge. Instead the docs now state the real scope everywhere
(module docstring, section 3, the bookkeeping comment, the test docstring, CLAUDE.md's module entry
and helper bullet, architecture.md's row): the Meter's re-raise is a best-effort second line of
defence; the guarantee is that every helper re-raises the soft limit, pinned per clause. No code
change.

After the fixes: 4965 tests selected; 4962 passed and 3 skipped.

## 28. Review round 21

Security, correctness and test quality: clean (test quality: 116 new mutants, 99 killed, 9
equivalent; its 8 survivors were all lines moved verbatim from main). Docs (one minor, two nits):
section 27 said rounds 15-20 each found a window (not so; round 22 replaced the list with the sections
that record them); the module
docstring, section 3 and a test docstring credited the helpers' soft-limit re-raise to one test
file only (the caption helper and the visuals parse are pinned in two others); section 6 item 7
said "the two deviations of section 4" (round 1 added two more). Corrected.

Test quality also noted, as optional, that no test pinned `json_mode=True` at any of the seven JSON
call sites (verbatim from main; a dropped `response_format` would make a strict model answer in
prose and the stage fall back silently). Taken: the characterization's fake endpoint now records
whether each request asked for JSON, every structured- and standard-path request must, and the
context_enrich request must not. Setting `json_mode=False` at each of the seven sites: all killed.

After the fixes: 4971 tests selected; 4968 passed and 3 skipped.

## 29. Review round 22

Security and correctness: clean. Correctness (optional nit): `unwrap_json_list`'s docstring named only
the ValueError on invalid JSON; a reply whose content is null raises TypeError (every reader catches
both, as on main). Added. Docs (one minor, one nit): sections 27 and 28 still named the wrong rounds
for the signal-timing windows (round 21's correction was itself wrong: windows were found in rounds 7,
8, 9, 15, 16, 18 and 20); both now point at the sections that record them instead of listing rounds.
The module docstring of `tests/test_llm_stage_events.py` stopped at round 1; brought up to date.

Test quality (78 mutants, 70 killed, 6 equivalent, two not): the success-path bookkeeping guard
(`except Exception`) could be narrowed to `except ArithmeticError` because its test raised only
`OverflowError`; and no `metered_call` test had a call report 0/0, so storing `0 or None` survived.
It also noted that the round-21 JSON test asserted only that every recorded request asked for JSON,
not which stages were seen. Tests: the success-path test parametrized over OverflowError, ValueError,
TypeError and KeyError; a 0/0 reply recording 0/0 tokens (cost 0.0); the JSON test asserts the set of
stages seen on each path. Mutants (the guard narrowed to `ArithmeticError`, `or None` on each token
field, the hook-variant stage returning before its call, run against the JSON test alone): all
killed.

After the fixes: 4975 tests selected; 4972 passed and 3 skipped.

## 30. Follow-up: key by parsed host, label by name

The section 7 URL gap, closed on its own branch with the tests written first
(`tests/test_llm_billing_label.py`: 37 failed on the old code). Fourteen mutants on the two predicates
and the startup warning (no scheme check, http allowed, plain suffix match, subdomain required or
refused, `search` for `fullmatch`, the parse error uncaught, a case-sensitive or host-only label, the
key decided by the label, each condition of the warning dropped): all killed.

After the change: 5011 tests selected; 5008 passed and 3 skipped.

Review round 1 (four personas). Security: clean for the change. Correctness: a non-UTF-8 byte in
`LLM_BASE_URL` raised `UnicodeEncodeError` out of `get_llm_provider()` (now caught, no key); the warning
did not name `NVIDIA_GENERATION_MODEL` and overstated what is withheld. Test quality: a hyphen or
digit in a subdomain, the literal dot in "nvidia.com" and the model checks after the new warning were
unpinned. Docs: a stale test count, an incomplete gateway workaround, a stale docstring.

Not changed, both older than this branch: the model-availability warning prints `LLM_BASE_URL` with
any password in it, and an `NVIDIA_API_KEY` with a trailing newline is echoed in that warning's
"Illegal header value" text.

The fourteen mutants plus six for these fixes: all 20 killed.

After the fixes: 5032 tests selected; 5029 passed and 3 skipped.

Review round 2. Security and correctness: clean (400,000 generated URLs each). Test quality: a
`validate_configured_models` test failed on any machine with `NVIDIA_API_KEY` set (the new warning
joined the one it unpacked); `tests/test_llm_provider.py` now clears the key for every test. Docs:
"out of both factories" above was wrong, and the startup hint called every NVIDIA-labelled URL "a
hosted endpoint", which a hand-set local URL is not; it now says the URL is billed as NVIDIA.

After the fixes: 5033 tests selected; 5030 passed and 3 skipped.
