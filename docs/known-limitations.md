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
| ARCH-01 | Best-of-three accepts a guide that cleared no quality threshold | **Was real; the dangerous half is fixed.** It still accepts the best of three below `QUALITY_THRESHOLD` — a deliberate trade, since a merely-unpolished guide is the operator's call. What it can no longer do is accept a guide that failed a FLOOR: `factual_accuracy` and `hallucination_risk` are now gates rather than weights (`llm_judge.FLOORS`, 12/20), checked per attempt, and a floor-failing candidate is not eligible for best-of-N at all — three such attempts produce no guide and a failure naming the dimension. Fails open when the judge itself did not run. Still not fact-checking: it refuses claims not traceable to the source, not a source that was wrong to begin with. See `docs/product.md` |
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

**Nothing publishes or reaches a child without a person approving it.** This is a decided product
invariant, not an emergent property, and it is now enforced rather than assumed — see the invariant
section below. Approval is the quality gate, the safety gate and the educational-accuracy gate. There
is no unattended path, and the system is not designed to be safe if one is added: see ARCH-01.

**Educational content is not fact-checked.** Generation is prompt-fenced against topic drift, and
`factual_accuracy`/`hallucination_risk` are now floors rather than weights — a guide whose claims are
not traceable to its source is refused. Nothing verifies a claim against an external reference,
detects a hallucinated citation, or validates a question's answer independently of the model that
wrote it, so a source that was wrong to begin with still passes.

**A completed render is not a validated video.** FFmpeg exiting zero means a file was produced.
`black_frame_beat_indices` records beats that found no media, and nothing else is checked: not
duration against target, not audio presence or level, not caption overflow, not whether the visuals
contradict the narration. An all-black-frame render is a *successful* render by the current
definition.

**Asset rights are a licence string and a boolean.** `Asset.license`/`license_url`/`attribution`/
`safe_to_publish` come from Wikimedia's own metadata, mapped conservatively (CC BY-SA counts as not
safe). There is no provenance record of acquisition date, no checksum-pinned "this exact asset", and
generated assets are marked publishable by fiat.

**A child's learning record is kept until the parent deletes it**, deliberately: the volume is ~1,500
rows over two years, and EV-1 makes a stage the replay of ALL events, so pruning old ones would
regress the child's stages rather than trim their record. Deletion is the mechanism, it is verifiable
(a receipt of what went), and its three promises are stated separately on the screen. See
`docs/product.md`.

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

## Enforced invariants

One entry so far. Each is a product decision that has been turned into a mechanism and a
mutation-tested guard, rather than a property the code happens to have.

### Nothing reaches a platform unapproved

**Decided 2026-12-30.** It had a hole. `status` cannot carry approval on its own: a cut reaches
`failed` both from a failed *publish* (it was approved) and from a failed *re-render* (it may never
have been), and in the second case it still points at the previous render's `video_path` with
fingerprints that still match it. `trigger_publish` promoted any `failed` cut straight to `approved`,
so "Retry publish" on that cut shipped a video nobody had ever approved.

The mechanism is `Cut.approved_at` (migration `0020`):

- Written by exactly one place, `approve_cut`.
- Cleared by anything that sends the cut back toward editing: `unapprove_cut`, and `trigger_render`,
  because a re-render replaces the very video the approval was given for.
- Required by `trigger_publish` (twice: once gating the `failed → approved` shortcut, once as a
  belt-and-braces check for any state reached another way) and again by `publish_cut` before any
  credential lookup or upload, which is the copy that sits on the path that actually uploads.
- Surfaced in the UI: the card offers "Retry publish" only when there is a real approval to return
  to, and says why when there is not, rather than silently hiding the button.

Backfilled from status, because `approved`/`scheduled`/`publishing`/`published` are reachable only
through Approve. A cut sitting in `failed` is deliberately **not** backfilled: telling a failed
publish from a failed re-render is the whole reason the column exists, and guessing would hand the
unprovable case the benefit of the doubt. Those need one more click through Approve, which is the
correct outcome for a video nobody can prove was approved.

Guards: `test_a_cut_that_was_never_approved_cannot_be_published` (the exact scenario above),
`test_approving_stamps_the_approval_and_a_re_render_withdraws_it`, and
`test_an_unapproved_cut_blocks_publish_before_any_upload` for the worker-side copy. All three
mutation-tested; the router's two checks are deliberately redundant, so removing either alone leaves
the invariant held and removing both fails the test.

What this does **not** cover: a *double* post of something already approved (ARCH-03 — approval says
nothing about how many times it ships), and the quality of what gets approved (ARCH-01 — a person
clicking Approve is the only thing standing between a low-scoring guide and a platform).

## Open questions

`docs/product.md` now exists and carries the answers; the two that are settled are recorded there as
decisions. These are the four still open, listed here because the answers decide which items above
are defects and which are accepted trade-offs:

1. What level of educational-accuracy verification is mandatory before a child sees a lesson?
   (Today: two human approvals, neither of which checks a fact. The floors now refuse a guide whose
   claims are not traceable to its source; they cannot catch a source that was wrong to begin with.)

**Answered:** *Will anything ever publish or reach a child without a person approving it?* — **No**,
and it is now enforced rather than assumed (see the invariant above). This is why ARCH-01 and ARCH-03
stay accepted trade-offs: a person stands between the system and the outcome in both. *What are the retention and deletion guarantees for a child's
learning record?* — **Kept while in use; deletion is the mechanism, and it is verifiable.** The
24-month prune I recommended was dropped after reading `evidence.py`: it solves no storage problem
(~1,500 rows) and conflicts with EV-1. *Which safety and quality failures are non-waivable?* — **Factual accuracy and groundedness**, as per-dimension floors rather
than weights (see ARCH-01 below). *Is the product a reel generator, a children's learning platform, or
both?* — **Both**, with the learning platform
using the reel generator's components to make the videos a child watches, and the dependency
direction enforced by `tests/test_product_boundary.py` so a split stays possible.
