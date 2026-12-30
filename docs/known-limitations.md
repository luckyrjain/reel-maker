# Known limitations

What this system does *not* guarantee, and what it refuses to do, written down so a reader does not
have to infer it from an absence. Companion to `docs/roadmap.md`'s "Not started" list: the roadmap
tracks work, this tracks the honest shape of the product today.

Started from an external design review (2026-12-30) by a reviewer who read `docs/design.md` and
deliberately not the code, and who asked for exactly this: each of their findings checked against the
implementation, so a missing *guarantee in a document* is told apart from a missing *mechanism*. The
verdict column below is the result of that check, not the review's own severity.

---

## Verified against the code

| ID | Finding | Verdict |
|---|---|---|
| ARCH-01 | Best-of-three accepts a guide that cleared no quality threshold | **Real.** `_run_standard_path_attempts` returns the best of three even when all three scored below `QUALITY_THRESHOLD`, and `score_guide`/`judge_guide` are one weighted number, so an engaging-but-wrong guide can outscore a dull-but-correct one. There is no non-waivable gate: factual accuracy and hallucination risk are two of five *weighted* judge dimensions. The operator reviewing every cut before approval is the only real gate, which is adequate for a single-operator tool and is **not** adequate for unattended publishing or for anything that reaches a child unreviewed |
| ARCH-02 | A missing render fingerprint is treated as publishable | **Real, and deliberate.** `assert_pins_not_stale`/`assert_guide_not_stale` return early when the stored fingerprint is `None`. Chosen so the gate could ship without retroactively blocking every already-rendered cut; `EMPTY_PINS_FINGERPRINT` closed the one case where `None` was ambiguous. It is still fail-open for a row rendered before migration `0012`/`0014`. Closing it properly means a backfill or a forced re-render, and a backfill computed from *current* pins would bless exactly the state the gate exists to catch |
| ARCH-03 | A publish whose outcome is unknown can be retried blindly | **Real.** `publish_cut` is `max_retries=0` and commits `platform_post_id` the moment the post is live, so an *automatic* double-post cannot happen. A manual "Retry publish" after an upload that timed out *after* the platform accepted it can. Today the only defence is the warning text on the failed card telling the operator to check the platform first. There is no reconciliation against the platform and no `outcome_unknown` state |
| ARCH-04 | Fencing protects database writes, not filesystem writes | **Was real; the concrete half is fixed.** The reaper can resume a `render` job while the original process is alive, and both intermediates were named per *cut* (`.notxt.mp4`, `.tmp.mp4`) — the same shared-temp-name bug `asset_sourcer._tmp_path_for` already existed to prevent. Both are now scoped to the attempt. Residual: `os.replace` onto `video_path` is still last-writer-wins. The loser's database writes roll back at the fenced done-stamp, so the row stays consistent, and both runs render from identical pinned inputs — but the bytes on disk are whichever finished last |
| ARCH-05 | Render failure and publish failure share one `failed` state | **Real, and deliberate** (`CUT_TRANSITIONS` allows `failed → draft` and `failed → approved`). The card now shows the real `job.error` and `latest_failed_job_for_cut()` is type-agnostic for this reason. The reviewer's four-dimension model (content / render / review / publication, per platform) is the better model and is a migration, not an edit |
| ARCH-06 | No transactional guarantee between job creation and dispatch | **Already handled** — `api/enqueue.py::enqueue_job` commits the Job and the owner-state change together, then calls `.delay()` with no transaction open; a broker failure calls `fail_unenqueued` and returns 503. A message lost *after* a successful enqueue is caught by the reaper's pending sweep. Not an outbox, but not unguarded either. Documented in CLAUDE.md and `docs/api.md`, not in `design.md` — a documentation gap, which is what the review was reading |
| ARCH-07 | Approval is irreversible | **Fixed before this review landed.** `CUT_TRANSITIONS` carries `approved → in_review` and `POST /api/cuts/{id}/unapprove` uses it, refused once `platform_post_id` is set |
| ARCH-08 | Asset fingerprints consider only `visual_direction` | **Real.** `_fp()` hashes `visual_direction` alone, so a change to the niche, the sourcing chain, an API key, or the bytes behind an unchanged URL does not invalidate a pin. In practice pins are per-beat and re-resolve whenever the direction changes, which covers the operator-driven case and not the upstream-drift case |
| ARCH-09 | State-transition validation does not establish concurrency safety | **Partly handled.** `transition()` only validates legality; the row-mutating cut routes take `SELECT … FOR UPDATE` first (8 call sites), which is what actually serialises a double-click. `regenerate_reel` does the same for a reel. It is a lock, not an optimistic revision check, and nothing enforces that a *new* route takes it |
| ARCH-10 | Heartbeat recovery has no maximum attempt budget | **Already handled** — `_RESUMABLE_TASKS` carries a per-type resume budget (`enrich`/`render` 2, `generate` 1, `publish` excluded by construction), checked as `reaper_resumes < max_resumes` in the resume CAS, and every task declares `max_runtime_s` as Celery's `soft_time_limit`. Documentation gap again |
| ARCH-11 | Nothing stops an edit between publish validation and upload | **Handled for the case that matters.** The guide-edit routes are gated to `in_review`, `publish_cut` runs both fingerprint gates immediately before any upload, and the cut row is locked. An edit cannot reach a cut that is `publishing` |
| ARCH-12 | A pending job can go undetected for four hours | **Real, and deliberate.** `PENDING_STALE_MINUTES = 240` because a job legitimately queues — render runs at concurrency 1 and a render can take an hour — and a reaped job is terminal. The reviewer's point stands that queue backlog, dispatch failure and worker-down are three different conditions sharing one threshold |

## Documentation defects the review found, now fixed

- `design.md` §1 pointed at §7 for `StageEvent` (observability is §6) and §4 pointed at §8 for the
  scorer decomposition (refactoring is §7). Both predate the UI section.
- §1 said the browser never receives JSON except the jobs endpoint, while §8 said a failed htmx
  request keeps its JSON body. Both are true; the sentence now says so.

## Standing limitations

**Product scope.** This is a single-operator tool with a kids'-learning subsystem attached, not a
multi-tenant platform. There is one shared `APP_PASSWORD`, no per-object ownership model, and no
audit trail of who did what — because "who" is one person. Every guarantee below is written against
that assumption, and most of them break under a second operator.

**Nothing publishes or reaches a child without a person approving it.** Approval is the quality gate,
the safety gate and the educational-accuracy gate. There is no unattended path, and the system is not
designed to be safe if one is added: see ARCH-01.

**Educational content is not fact-checked.** Generation is prompt-fenced against topic drift and the
judge scores "factual accuracy" as one weighted dimension of five. Nothing verifies a claim against a
reference, detects a hallucinated citation, or validates a question's answer independently of the
model that wrote it.

**A completed render is not a validated video.** FFmpeg exiting zero means a file was produced.
`black_frame_beat_indices` records beats that found no media, and nothing else is checked: not
duration against target, not audio presence or level, not caption overflow, not whether the visuals
contradict the narration. An all-black-frame render is a *successful* render by the current
definition.

**Asset rights are a licence string and a boolean.** `Asset.license`/`license_url`/`attribution`/
`safe_to_publish` come from Wikimedia's own metadata, mapped conservatively (CC BY-SA counts as not
safe). There is no provenance record of acquisition date, no checksum-pinned "this exact asset", and
generated assets are marked publishable by fiat.

**No cost ceiling per reel beyond the paid-call count.** `max_paid_llm_calls_per_reel` bounds metered
LLM *stages*, not spend, and nothing bounds render time or asset-generation cost.

**The child's app trades capability for a small attack surface, on purpose.** No JavaScript means no
autosave, no optimistic UI, no client-side double-submit guard, and no recovery from an expired form
beyond a page that says so. The answer flow is two taps (select, then confirm) specifically because a
single mis-tap must not be destructive.

**Operator UI conventions are kept by convention.** Nothing guards against a future template
referencing an undefined CSS class, shipping a control with no accessible name, or polling without a
live region — each of which the UI review found in production. An AST or template-lint guard in the
style of `tests/test_module_seams.py` would make them structural.

**Test coverage is deep per module and thin across the system.** 5,238 tests, heavy mutation testing,
and essentially no end-to-end browser test, no fault-injection test (worker death mid-render, disk
full, a partial upload), and no concurrency test that crosses module boundaries — two simultaneous
approvals, an edit during a publish, a child submitting from two devices.

**Deployment is documented as commands, not as a topology.** No stated recovery objectives, no
migration-rollback procedure beyond "revert the code first", no load testing, and no runbook.

## Open questions

Answers belong in `docs/product.md`, which does not exist yet. Listed here so the absence is explicit:

1. Is the product a reel generator, a children's learning platform, or both? Most of the tensions
   above resolve differently depending on the answer.
2. Will anything ever publish or reach a child without a person approving it? If yes, ARCH-01 and
   ARCH-03 become blocking rather than accepted.
3. Which safety and quality failures are non-waivable?
4. What may be sent to an external AI provider about a child?
5. What are the retention and deletion guarantees for a child's learning record?
6. What level of educational-accuracy verification is mandatory before a child sees a lesson?
