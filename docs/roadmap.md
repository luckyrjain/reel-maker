# Roadmap

Status as of 2026-12-31. What is known and not fixed is in [`backlog.md`](backlog.md).

**Product-level gap analysis and forward roadmap (Phase 4a onward):**
[`docs/product-gap-analysis-and-roadmap-2026-08.md`](product-gap-analysis-and-roadmap-2026-08.md).
This file below is the build log (what shipped, phase by phase); that one is the
"what's missing and what to build next" strategic view.

---

## Phase status

| Phase | Status | Description |
|---|---|---|
| 0 | ✅ Done | Foundations |
| 1 | ✅ Done | Generation pipeline |
| 2 | ✅ Done | Render pipeline |
| 3 | ✅ Done | Review / edit loop |
| 3.5 | ✅ Done | Hardening (reliability, observability, security) |
| 3.6 | ✅ Done | Pre-generation context evaluation & enrichment |
| 3.7 | ✅ Done | Generation quality fixes (context drift, audio gaps, prompt fences) |
| 3.8 | ✅ Done | Repo hygiene, render-path fixes, retry semantics, task-module split |
| 3.9 | ✅ Done | Job lifecycle consolidation (`job_task`) and reliability hardening |
| 4a | ✅ Done | Operator visibility (cost, latency, quality, budget cap) |
| 4b | ✅ Done | Publishing (OAuth, safe_to_publish gate, YouTube + Instagram uploaders, TikTok platform) |
| 5 | ✅ Done | Analytics and polish |
| 6 | 🔲 Partial | Creative range — several short shots for one beat (`engine/render/shots.py`), hook/thumbnail variant generation, per-reel TTS voice, non-football fairness fixes, configurable text color done; logo/watermark + per-channel presets not started |
| 7 | 🔲 Partial | Production hardening — asset_sourcer black-frame visibility, a real Dockerfile/deploy path, startup LLM-model validation, a golden-reel CI test and a login (`APP_PASSWORD`, `api/auth.py`) done; request limits deliberately not (backlog O-5) |
| 8 | 🔲 Partial | Kids learning app — built and tested on GitHub; the real AI model, the real voice in lessons and a real iPad have not been tried (backlog K-1) |

---

## Completed

### Phase 0 — Foundations
- Async job pipeline: `POST /api/reels` → Celery task → HTMX polling
- DB schema: reels, cuts, jobs, assets, cut_assets, credentials
- State machine: `REEL_TRANSITIONS`, `CUT_TRANSITIONS`, `transition()` guard
- No-op task for smoke testing the pipeline end-to-end

### Phase 1 — Generation pipeline
- Two-path guide generation: structured-script parser (≥3 ALL-CAPS headers) + standard LLM path
- Structured path: `script_parser.py` extracts beats, `_enrich_with_insight()` adds tactical depth, `_make_conflict_stub()` injects tension
- Standard path: full `MasterGuide` JSON from `build_messages()` + up to 3 retries
- Two-tier quality evaluation: 9-axis rule scorer + LLM semantic judge (5 dimensions)
- Closed-loop eval retry: failure issues fed forward as a second user message; best-of-3 accepted below threshold
- Explicit generation path selection: form dropdown (auto/structured/standard) stored in `job.meta`
- Caption/hashtag/title derived from niche (not hardcoded)

### Phase 2 — Render pipeline
- Pexels stock footage download + DB caching
- Wikipedia player headshots with license metadata (`license_url`, `attribution`, `safe_to_publish`)
- Edge TTS with `fit_to_length()` — one speaking rate for the whole reel, at most ±25% from normal, to come near the planned length
- MoviePy 2.x compositor: Ken Burns zoom on photos, multi-image beats, font auto-scaling
- FFmpeg drawtext text overlays: Whisper word-level timestamps (with proportional fallback)
- TTS-driven beat duration: `ffprobe` measures actual audio; clips extend to `audio + 0.1 s`
- Atomic final write: FFmpeg → `.tmp.mp4` → `os.replace()` → final path

### Phase 3 — Review / edit loop
- Editable cut card: `visual_direction`, `vo_script`, `on_screen_text` per beat
- Editable caption and hashtags
- `PATCH /api/cuts/{id}` — saves edits, returns fresh card fragment in-place
- Approve button: `POST /api/cuts/{id}/approve` → `approved` status
- Re-render from `in_review`: only changed beats re-resolve assets (deterministic re-render)

### Phase 3.5 — Hardening
**Reliability**
- `task_acks_late=True`, `task_reject_on_worker_lost=True`, `visibility_timeout=7200 s`
- Idempotency guards in both tasks (`done|running` → return)
- Heartbeat at every milestone; `reap_stuck_jobs` Celery beat (60 s) fails stale jobs (shared `heartbeat()` since Phase 3.8)

**Asset pinning**
- `resolve_or_reuse()`: fingerprints `visual_direction` per beat; reuses pinned `CutAsset` rows without API call when unchanged; unique constraint `(cut_id, beat_index, order_in_beat)` enforces one binding per slot
- `CutAsset.start_s`/`end_s` updated after TTS measurement for accurate timecodes

**Observability**
- `StageEvent` table: one row per pipeline stage (`enrich`, `generate`, `judge`, `composite`)
- `record_stage()` context manager: latency, ok/fail, detail JSON, provider, model

**Security**
- `api/crypto.py`: Fernet `Encrypted` TypeDecorator on `Credential.token_blob`
- Graceful no-op when `CREDENTIALS_KEY` unset (dev environments)

**Quality fixes** (caught by automated code review)
- Removed `were` → `we're` regex (corrupted past-tense VO)
- Fixed `if actual:` falsy-zero bug in TTS duration measurement
- Fixed hardcoded Argentina caption/hashtags/title
- `on_screen_text` cap raised to 5 in both `clean_guide()` and PATCH endpoint
- Stale `CutAsset` rows cleared before re-render; timecodes now use TTS-accurate durations
- notxt.mp4 temp file cleaned in `finally`; FFmpeg stderr surfaced in error message
- Atomic MP4 write via `os.replace()`
- `_FONT_CANDIDATES` aligned with `_get_font` (Linux TTF path)

**Tests** — 91 tests across 7 files:
- `test_evaluator.py` (16), `test_script_parser.py` (12), `test_state.py` (11), `test_enrichment.py` (9), `test_audio_text_sync.py` (~18), `test_context_enricher.py` (13), `test_enrich_context_task.py` (6)

**Evaluator upgraded to 17 axes** — added Conversational Tone, Hook-CTA Throughline, Per-Beat Specificity, Repetition; fixed Insight Density to per-beat distribution; CTA quality now weighted (prediction/opinion > passive follow); hook quality checks real VO signals instead of beat type

### Phase 3.6 — Pre-generation context evaluation & enrichment

**Context evaluator** — `engine/generation/context_enricher.py`:
- `evaluate_context(context)` — 5-axis rule scorer (length, specificity, stakes/tension, narrative arc, hook potential); 0–100; fast, no LLM call
- `llm_enrich(context, niche, llm)` — single LLM call to add specificity, stakes, and a hook angle; returns enriched string or None on failure (Celery's soft time limit is re-raised and fails the enrich job)
- Threshold: score < 60 triggers enrichment; original always preserved in `reel.context`

**`enrich_context` Celery task** — runs before `generate_guide`:
- Evaluates context quality; stores `context_score` + `context_issues` in `job.meta`
- If score < 60: enriches via LLM; stores result in `reel.enriched_context`
- Creates and enqueues a new `generate_guide` job; transitions reel `enriching → generating`
- Non-fatal: LLM enrichment failure is logged and skipped; `generate_guide` always runs (except on a soft time limit, which fails the enrich job)

**State machine changes**: `draft → enriching → generating`

**UI changes**: reel-level polling via `GET /api/reels/{id}/active-job-fragment` tracks enrich → generate transition seamlessly; `pipeline_status.html` shows "context prep" badge → "standard LLM" badge as jobs chain

**`generate_guide` change**: `effective_context = reel.enriched_context or reel.context` — all generation, scoring, and evaluation use the enriched context when available

**Evaluator Axis 9 (Audio Delivery) hardened**:
- `MAX_WPS_HOOK = 3.0` — separate tighter WPS cap for hook beats (vs 4.0 for body/CTA)
- Hook pacing violations cost 4 pts each; body violations cost 2 pts each
- Axis 9 max deduction raised from 5 to 10 pts — a rushed hook now fails the quality gate

**Beat duration editor** — `duration_s` field in the cut editor UI (number input, step 0.5, range 1–30); `PATCH /api/cuts/{id}` parses `beat_{i}_duration_s` and saves it to the guide

### Phase 3.7 — Generation quality fixes

**Structured script enrichment guard** (`worker/tasks/enrich_context.py`):
- Structured-script detection skips `llm_enrich()` even when score < 60 (since Phase 3.8 this is `script_parser.is_structured()`, shared with the parser)
- Fixes: enricher was transforming squad-review scripts into World Cup Final narratives by "adding stakes"
- `job.meta["enrich_skipped"]` records reason (`"structured_script"` or `"score_above_threshold"`)

**Topic fence on insight + conflict prompts** (`worker/tasks/generate.py`):
- `_enrich_batch()` and `_make_conflict_stub()` now include: "Do not introduce matches, tournaments, scorelines, or players not mentioned in the beat/context"
- Fixes: enrichment LLM was inserting off-topic events into structured-script beats

**Audio crossfade** (`engine/render/compositor.py`):
- 120ms audio fade in/out (`AudioFadeIn`/`AudioFadeOut` via `.with_effects()`) applied per beat clip before `with_start(t)`
- Fixes: hard-cut audio gaps at beat boundaries made narration feel disconnected
- Also fixed pre-existing bug: `with_start(t)` was called twice on the long-clip branch

**Visual direction anchoring** (`engine/generation/prompt.py`):
- `build_visuals_messages()` system message now anchors the LLM to per-beat VO content only: "Do not use the global context or topic to infer additional visual content beyond what the VO explicitly mentions"
- Fixes: visual directions drifting to match enriched/global context instead of the actual beat

**Tests**: 97 total across 7 files (+6 new tests: 3 enrichment guard, 2 topic fence, 1 visual anchoring)

---

### Phase 3.8 — Repo hygiene, render fixes, retry semantics

Spec: `docs/superpowers/specs/2026-08-02-retry-and-task-cleanup-design.md`

**Repo hygiene**
- Added `.gitignore`; tracked the ~58 source files that had never been committed
- `.env`, `.venv/` (355 MB) and `data/` (1.2 GB) were untracked but unignored — one `git add -A` from committing secrets

**Render path**
- `TTS_PROVIDER` default `chatterbox` → `edge`. The old default matched no implementation, fell through to `SilentProvider`, and — because `render_cut` overwrites each beat's duration with the measured audio length — collapsed every reel to ~1 s per beat, silent, while still reporting `done`
- Wikipedia and both HuggingFace sourcers now write atomically; a killed download used to poison the cache permanently
- Whisper model cached per process (was reloaded once per beat); caption timing falls back to proportional when a transcript has fewer words than the beat has text lines

**Reliability**
- `max_retries=2` made real via `worker/tasks/common.py::should_retry()` — transient failures only, 30 s/60 s backoff. The retry branch resets `job.status` to `pending` first, or redelivery would hit the task's own idempotency guard and no-op
- Reaper now also fails `pending` jobs never picked up (keyed on `updated_at`, so retry backoff survives), and rolls back reels stuck in `enriching`
- Missing reel/cut rows raise a named error instead of `AttributeError`

**Cleanup**
- `generate.py` 652 → 452 lines: `visual_fallback.py` and `beat_enrichment.py` extracted; `heartbeat()` shared instead of three copies
- Deleted dead code: `noop` task, `GET /api/jobs/{id}/fragment`, `job_status.html`, `resolve_beat_asset()`, unused schemas
- Tests 97 → 144 across 14 files

**Live end-to-end run performed 2026-08-02** (Postgres, Redis, both workers, real
Ollama-cloud generation, real Pexels/Wikipedia footage, real Edge TTS audio, real ffmpeg
render) — found and fixed one severe bug the mocked suite could not catch:

- **Every rendered video had zero audio, silently, since the fade-in/out feature shipped.**
  `composite_cut()` called `AudioFileClip.audio_fadein()`/`.audio_fadeout()` — methods that
  do not exist in MoviePy 2.x (fades are effects: `.with_effects([AudioFadeIn(d), AudioFadeOut(d)])`).
  TTS synthesis succeeded, the files were real, but loading them into the composite raised
  `AttributeError`, caught by a bare `except Exception: pass`, so every beat rendered silent
  while the job still reported `done`. Fixed; the handler now logs via `_log.exception()`;
  added `tests/test_compositor.py` — the first real (non-mocked) MoviePy/ffmpeg integration
  test in the suite, which fails against the old code and passes against the fix.

This is the exact class of gap the mocked test suite cannot see. Everything else — enrich,
structured/standard generation path selection, the transient-retry mechanism (fired for
real against a genuine Ollama timeout and recovered correctly), Wikipedia photo sourcing,
Edge TTS synthesis, and the final MP4/thumbnail — worked as designed.

---

### Phase 3.9 — Job lifecycle consolidation and reliability hardening

The guard / stamp / retry / failure stanza had been copied into four task modules (and drifted:
`heartbeat()` before, then the retry fix landing in three separate commits). It now lives in
`worker/tasks/common.py::job_task`, with the owner-state table `api/state.py::JOB_IN_FLIGHT` shared
by the tasks and the reaper. The concurrency-sensitive parts (the atomic claim, the fenced done-stamp,
lock ordering against the reaper, idle-in-transaction across long calls) were verified against real
PostgreSQL 16, not just SQLite. Behaviour changes an operator should know about:

- **Only `pending` jobs run.** The claim is an atomic `UPDATE … WHERE status='pending'`; `failed` is
  terminal (an operator retry creates a new Job). The done-stamp and `heartbeat()` are fenced the same
  way, so a worker the reaper gave up on cannot commit or keep writing.
- **The reaper now actually runs.** `reap_stuck_jobs` had no `task_routes` entry, so beat sent it to the
  default queue that no documented worker consumes. It is now routed to `generation`, does a
  per-job compare-and-set, and rolls back only the owner state the job's type owns. The first run after
  deploy will fail any historic stale rows.
- **A heartbeat thread** keeps `heartbeat_at` fresh through long LLM / ffmpeg / upload calls, and each
  task has a `max_runtime_s` enforced as a Celery soft/hard time limit.
- **Publishing never retries automatically** (`max_retries=0`, no release on shutdown). The post id is
  committed the moment the upload succeeds, and a re-run with an id set finalizes without uploading.
  A cut that already has a post id cannot be re-rendered. A timeout *inside* the upload can still lead
  to a manual double post: the failed-cut card tells the operator to check the platform first.
- **Routers fail fast** when `.delay()` raises (503, job failed, cut/reel rolled back) instead of
  leaving the owner in flight until the reaper's 4 h pending threshold.
- `OperationalError`/`InterfaceError` are transient; `pool_pre_ping` and `hide_parameters` are on;
  `job.error` is sanitised (never empty, database row detail and bound parameters redacted, a soft
  time-limit failure says so in plain language); task sessions use `expire_on_commit=False`.
- **A worker shutdown (or a hard time limit) fails the job at once**, freeing its owner immediately,
  rather than handing it back to `pending` — Celery has already acked or dropped the message by then,
  so a `pending` job would otherwise wait for the reaper's threshold with no message coming back for it.
- **`approve_cut` and `update_cut` also lock the cut row**, matching the trigger routes, so an approve
  cannot race a render past its own status guard. `update_cut` reads the request body before taking
  that lock — a slow client otherwise holds a pool connection for as long as the body trickles in.
- **Terminal failure recorders survive a dead connection.** `_fail_interrupted`, `_fail_rejected_retry`,
  and `fail_unenqueued` retry once on a brand-new session (`_finalize_or_reconnect`) if their own
  `db.rollback()`/write/commit raises `OperationalError`/`InterfaceError` — plausible exactly when one
  of these is running, since a server-side kill or the idle-in-transaction timeout can be the reason.
- **A refused retry (`Reject`) fails the job whether or not this run ever claimed it** — an unclaimed
  job whose retry message the broker refused was previously left `pending` until the reaper's threshold.
- **`after_commit` raising `SystemExit`/`KeyboardInterrupt`** (not just `Exception`) still runs the
  `after_commit_failed` cleanup hook; if the hook itself raises, the failure stamp it already wrote is
  still committed rather than silently rolled back with the job left looking `done` forever. The hook
  runs inside its own `db.begin_nested()` SAVEPOINT (managed explicitly — `.rollback()`/`.commit()`
  called directly, not `with db.begin_nested():`), so a raise partway through a multi-write hook
  (`_abandon_generate`'s real shape: fail the orphaned follow-up Job, then roll the reel back) undoes
  only the hook's own writes — not the failure stamp, and not a half-done cleanup either. A
  SystemExit/KeyboardInterrupt raised BY THE HOOK ITSELF (not by `after_commit`) is deliberately not
  swallowed, but does commit the fail-stamp before re-raising via `_commit_stamp_and_reraise` —
  without that, the exception unwinding straight to `job_task`'s `finally: db.close()` would roll it
  back too. That commit is itself guarded: if it fails, the failure is logged and the original
  BaseException still propagates rather than being replaced by the commit error. If the SAVEPOINT
  rollback itself fails, `_recover_from_hook_failure` (`worker/tasks/common.py`) falls back to a full
  `db.rollback()` (discards the hook's still-pending writes, which the failed SAVEPOINT rollback never
  actually did) and redoes the fail-stamp CAS on the now-clean transaction — and that redo is itself
  guarded too, so a third failure in the same sequence can't replace the shutdown signal that survived
  the first two. No log line in this whole path claims the fail-stamp is durably "recorded": neither
  caller commits `db` until after this function returns, so every log line says "staged (not yet
  committed)" or, when even that can't be confirmed, says so plainly and points at the database.
  - **One narrow gap remains, not worth a code change today**: if the hook raises BaseException *and*
    the guarded recovery commit *also* fails (at any of the several points that guard applies), the Job
    row is left at `status=done` with no error recorded, and the reaper's sweep only scans
    `running`/`pending` rows — that Job is never revisited. This isn't really an independent unlucky
    coincidence: the same dying connection that fails the SAVEPOINT rollback plausibly fails the very
    next commit too, so it's one failure mode with several consecutive symptoms, not a rare one.
    `enrich_context`'s hook (`_abandon_generate`) happens to self-heal the reel anyway, because its own
    orphaned follow-up Job stays `pending` and gets reaped after `PENDING_STALE_MINUTES`; that's
    incidental to `_abandon_generate`'s specific shape, not a guarantee `_stamp_failed_and_run_cleanup`
    makes for every hook. A future hook with no such side effect would leave its owner stuck in its
    in-flight status with no automatic recovery in this specific double-fault. **Mitigated**:
    `reap_stuck_jobs` (`worker/tasks/maintenance.py::_done_orphan_candidates`) also sweeps `done` jobs,
    `error IS NULL`, whose owner is still sitting in the state `JOB_IN_FLIGHT` maps to that job type,
    past `DONE_ORPHAN_STALE_MINUTES` (15) — one query per job type, joined to the owner table so a
    genuinely successful `done` job (indistinguishable from a stuck one by the Job row's own columns
    alone) never matches. Covered by `tests/test_maintenance.py`.
  - **Detecting it**: the only trace is a handful of log lines from logger `worker.tasks.common`
    (`SAVEPOINT rollback itself failed`, `could not roll back the poisoned transaction`, `could not
    redo the failure stamp`, `could NOT confirm`, `could not load job ... for the cleanup hook`, `could
    not record failure of job`) — there is no alerting on any of them (this repo has none configured
    for anything), so this is moot until some alerting exists. A Job whose `status` is `done`, `error`
    is `None`, and whose owner (reel/cut) is still in the in-flight state `JOB_IN_FLIGHT` maps to that
    job type is the on-disk signature; `reap_stuck_jobs` now queries for that combination every 60 s.

  <details>
  <summary>Investigation history (rounds 10-14) — why this code looks the way it does</summary>

  - **Round 10**: introduced the SAVEPOINT so a multi-write hook rolls back atomically on its own raise.
  - **Round 11**: found that a failed SAVEPOINT rollback could mask the hook's own shutdown signal
    (`SessionTransaction.rollback()` re-raises a failed DBAPI-level rollback rather than swallowing it,
    replacing the propagating `SystemExit`/`KeyboardInterrupt` with an ordinary `Exception`). First fix
    inferred this shape from `exc.__context__` after the fact.
  - **Round 12**: found the `__context__` inference had a false-positive of its own — `__context__`
    reflects whatever exception is ambiently "being handled" anywhere up the call stack (e.g. when this
    function runs with `on_shutdown=True`, already inside `job_task`'s own outer shutdown handling), not
    necessarily anything to do with the hook's own SAVEPOINT, so an ordinary unrelated hook bug could
    misclassify as a recovered masked shutdown. Also found the round-11 fix's recovery path could commit
    the hook's still-pending writes (never actually discarded by the failed SAVEPOINT rollback) alongside
    the fail-stamp, breaking the "only the hook's own writes roll back" guarantee. Fixed both by managing
    the SAVEPOINT explicitly instead of inferring from `__context__`, and by doing a full `db.rollback()`
    + fail-stamp CAS redo when the SAVEPOINT-scoped rollback fails. Independently re-verified against
    real PostgreSQL 16 for both fixes.
  - **Round 13**: found the redo CAS itself could fail (a third failure in the same sequence), still
    capable of masking the shutdown signal if left unguarded; fixed. Found the SAVEPOINT-rollback-failure
    branch's log line claimed more than was confirmed when the recovery *also* failed; fixed (tracked
    explicitly via a `confirmed` flag). Found `db.get(models.Job, job_id)` failures were misattributed to
    "the hook raised" when the hook never actually ran; moved the read out of the hook's own try/except.
    After four consecutive rounds each finding a real bug in the same ~20-line recovery ladder, extracted
    it into `_recover_from_hook_failure(db, job_id, message, nested) -> bool`, following the same idiom
    already used twice in this file (`_commit_or_log`, `_commit_stamp_and_reraise`) — same behavior, but
    the four recovery outcomes are now independently unit-tested instead of only reachable by also
    driving the outer hook-invocation and shutdown-classification logic.
  - **Round 14**: found the wording fix from round 13 (the SAVEPOINT-rollback-failure branch saying
    "failure stamp staged, not yet committed" instead of overclaiming "still recorded") had only been
    applied to that one rare branch — the much more common "recovery succeeded" branch still overclaimed
    "still recorded" for the exact same reason (neither caller commits until after this function
    returns). Reworded both branches consistently. Separately, `_recover_from_hook_failure`'s redo step
    caught exceptions from `_fail_job_keep_owner` but ignored its boolean return — `False` means the CAS
    (`WHERE status='done'`) didn't match (a sibling or the reaper moved the job on in the gap since the
    full rollback), not an exception, so a lost CAS silently fell through to `return True`, contradicting
    the function's own documented contract ("confirmed durable"). Fixed to check the return value too.
    Independently verified against real PostgreSQL 16 (`pg_terminate_backend`, a real server-side trigger
    to force the redo's `UPDATE` to fail, a second connection to check MVCC visibility of the staged
    write) — confirmed all four original recovery outcomes hold, confirmed the "staged" wording is
    accurate (Postgres has no working `READ UNCOMMITTED`; the write is genuinely invisible to any other
    session until commit, and genuinely can vanish if that commit then fails), and surfaced one adjacent,
    narrower, pre-existing gap not introduced by this ladder: `_fail_job_keep_owner`'s own internal
    `db.get()` (a read-only ORM identity-map refresh, not the CAS itself, and not `_recover_from_hook_failure`'s call
    to it) is unguarded — a connection death exactly there propagates raw into `job_task`'s generic
    catch-all with none of this section's specific diagnostics, even though it's the identical
    underlying race one statement earlier. Not fixed here (out of scope for this ladder, and
    `_fail_job_keep_owner` is used by every job-failure path in this file, not just this one); noted for
    a future pass.

  </details>
- `_generate_caption_hashtags`'s fallback path no longer swallows `SoftTimeLimitExceeded` — a timeout
  there now fails the task visibly instead of completing with a template caption.

## Phase 4a — Operator visibility (done)

Shipped ahead of the original Phase 5a plan below, once the product-gap-analysis
review (2026-08-02) flagged "operator can't see or find their own work" as the
single most-felt daily gap and the prerequisite for everything downstream of it.

- Reel list page (`GET /api/reels`, paginated) and a per-reel pipeline panel
  (`GET /api/reels/{id}`) — cost, latency, quality score, per-stage breakdown,
  sourced from `StageEvent`
- `StageEvent.cost_usd`/`tokens_in`/`tokens_out` implemented for every LLM call
  site (`engine/generation/pricing.py::llm_cost_usd()`, NVIDIA-only — rates are
  operator-configured via `NVIDIA_PRICE_PER_1M_*`, default 0 rather than a
  guessed number). Several previously-uninstrumented call sites (conflict-stub
  generation, caption/hashtag generation, structured-path visuals) got their
  own `record_stage()` wrap as part of this, not just the ones that already had one.
- Pre-generation cost/time estimate on the create-reel form
  (`engine/generation/estimate.py`), sourced from this operator's own
  historical `StageEvent` averages per generation path — not a guessed
  per-token figure. Excludes reels where the structured path fell through to
  standard from the "standard" bucket, since those pay for both attempts and
  would otherwise inflate the estimate.
- `Settings.max_paid_llm_calls_per_reel` — a hard ceiling on NVIDIA-provider
  `StageEvent` count per reel, checked at `generate_guide` task entry and
  before every standard-path attempt (the first included), so a stuck Celery retry loop can't
  run up an unbounded bill.

Not done: HuggingFace/asset-generation cost tracking (only LLM calls are
instrumented); per-stage latency breakdown exists but nothing calls out which
stage dominates beyond the raw table.

---

## Phase 4b — Publishing (done)

Built on top of Phase 4a's cost/observability plumbing. Deviates from the
original plan below in a few ways, noted inline.

**OAuth + credentials** (`api/oauth.py`, `api/routers/credentials.py`,
`ui/templates/credentials.html`)
- Generic OAuth2 authorization-code flow — connect/disconnect UI at
  `/api/credentials`, `GET /{provider}/authorize` → `GET /{provider}/callback`.
  Endpoint paths differ from the original `/auth/youtube` sketch.
- Instagram publishing rides on a Facebook Page's access token, not the
  user's own token — the callback does an extra long-lived-token exchange,
  then discovers the linked Instagram Business Account via the user's
  Facebook Pages (`InstagramOAuth.discover_account()`). Not anticipated in
  the original plan.
- Migration 0004 adds `Credential.provider_account_id` (the discovered IG
  Business Account ID) and `refresh_token_blob`.

**Publish task** (`worker/tasks/publish.py`, `api/routers/cuts.py::trigger_publish`)
- `publish_cut(job_id)` follows the same idempotency-guard/heartbeat/transient-retry
  lifecycle (`job_task`) as `generate_guide`/`render_cut`, but with `max_retries=0` and no
  release-on-shutdown (an accepted upload must never be repeated). Gates on `assert_safe_to_publish()`
  (`engine/publish/gate.py`) before ever calling a platform API — the first
  place `Asset.safe_to_publish` is actually enforced, not just computed.
- State transitions: `approved|scheduled → publishing → published` or `failed`,
  matching the original plan. `CUT_TRANSITIONS["failed"]` was extended to also
  allow `→ approved` (not just `→ draft`) since a failed *publish* shouldn't
  force a full re-render — the operator's retry action (`/render` vs
  `/publish`) decides which path is taken.
- `reap_stuck_jobs` now also rolls back cuts stuck in `"publishing"`, not just
  `"rendering"` — a killed publish worker would otherwise leave a cut stuck forever.

**Uploaders** (`engine/publish/`)
- `youtube.py` — resumable-upload flow (init POST + one PUT, reels are small
  enough that true multi-chunk resuming isn't needed); refreshes an expired
  access token via the stored refresh token first.
- `instagram.py` — container-create → poll-until-FINISHED → publish flow via
  the Graph API. Requires `PUBLIC_BASE_URL` to be a real public HTTPS
  address — Instagram fetches the video itself from
  `GET /api/cuts/{id}/video` rather than accepting an upload body. This is a
  real external constraint, not a bug: publishing to Instagram will not work
  behind localhost/NAT alone.
- `tiktok.py` — deliberately raises `NotImplementedError`. TikTok's Content
  Posting API requires a separate audited app review beyond self-serve OAuth;
  shipping a guessed integration nobody could verify against a real audited
  app seemed worse than an honest gap. TikTok is still selectable as a
  render/review platform (`CutPlatform.tiktok`) — only publishing is gated.

**Not done (at the time):** the attribution-block-in-caption step from the
original 4c plan; a "schedule for later" UI (the `scheduled` cut status and
the publish task both support it, but nothing currently transitions a cut
*into* `scheduled`). The attribution item shipped in Phase 5 — see below.

---

## Phase 5 — Analytics and polish (done)

Deviates from the original plan below in a few ways, noted inline.

### 5a. Cost tracking

Superseded by Phase 4a for LLM costs. HuggingFace asset-generation cost
tracking (the remaining open item there) shipped in this phase:
`engine/render/pricing.py::hf_image_cost_usd()`/`hf_video_cost_usd()` are
config-driven (`HUGGINGFACE_PRICE_PER_IMAGE`/`HUGGINGFACE_PRICE_PER_VIDEO_SECOND`,
both `0.0` until the operator sets a real rate) and feed `"asset_hf_image"`/
`"asset_hf_video"` `StageEvent`s in `asset_sourcer.py`. Cost is charged only
when a call actually generates an asset — a cache hit (`last_call_was_generated
== False`) records the stage with `cost_usd=0` so re-renders don't double-bill.

### 5b. Post-publish metrics — done, schema differs from the original plan

Instead of a separate `metrics` table keyed by `(cut_id, fetched_at)` (which
would let us keep a full time series), metrics live as four columns directly
on `cuts`: `views`, `likes`, `comments`, `metrics_updated_at` (migration
0005) — the latest pull overwrites the previous one. This matches the
"sortable table, not a dashboard" philosophy: the reel list and cut card show
current standing, not a trend line, and a real time-series table can be added
later without disturbing this shape.

- `engine/publish/metrics.py` — `YouTubeMetricsFetcher` (`videos.list?part=statistics`,
  stable/documented) and `InstagramMetricsFetcher` (Graph API
  `/insights?metric=plays,likes,comments` — flagged lower-confidence since
  Meta has renamed Reels Insights metrics before). No TikTok fetcher (no
  publisher either).
- `worker/tasks/metrics.py::pull_publish_metrics()` — Celery beat task, every
  6 h (not the originally sketched "24h+ only" gate — every published cut is
  re-pulled each run). Missing fetcher/credential or a fetch exception skips
  that cut and moves on; never fails the whole run.
- Surfaced on `cut_card.html` (views/likes/comments + "as of" timestamp once
  pulled, a "checked every 6h" hint before the first pull) and on
  `reels_list.html` as a Quality/Views column pair per reel (latest job's
  `quality_score`, max `views` across the reel's cuts). A computed
  quality-vs-engagement correlation (not just the two eyeballed columns)
  shipped later — see Phase 5g below.

### 5c. Music mixing — done, source differs from the original plan

`music_cue` is now mixed into every render that has a match. Sourcing is a
**local library**, not the Pixabay music API sketched originally — Pixabay's
public REST API has never documented a Music search endpoint (only
Images/Video), so integrating against it would have meant guessing at an
API that may not exist. `LocalMusicSource` (`engine/render/asset_sourcer.py`)
keyword-matches a beat's `music_cue` against filenames in
`Settings.music_library_dir`; no `Asset` row (no external fetch to cache).

- `engine/render/compositor.py::_build_ffmpeg_args()` — sidechain-ducked mix
  (`sidechaincompress`) when the beat has VO audio, plain-volume mix
  (`amix ... normalize=0`) when it doesn't; the looped music input
  (`-stream_loop -1`) is always `atrim`'d to the render's total duration and
  `-shortest` is kept as a safety net — an untrimmed infinite loop previously
  produced a "no space left on device" ffmpeg error.
- Structured-path beats now default `music_cue="upbeat energetic"` on the
  hook beat (`worker/tasks/generate.py::_stubs_to_platform_guide()`) — they
  previously never got a `music_cue` at all, so nothing was ever mixed in
  for that path.

### 5d. Word-level caption export — done (SRT only, see design's VTT scope call)

`transcribe_audio()` (`engine/render/captions.py`) was refactored to return a
`TranscriptResult` dataclass instead of a bare word list: `.words` is the exact
pre-existing output (byte-identical values, same beat-relative semantics) that
already fed the burned-in on-screen text; `.segments` is new — one `CaptionSegment`
per Whisper segment (full sentence text, not a single word) from the *same*
`model.transcribe()` call, so a render still pays for transcription once per beat,
not twice. `composite_cut()` builds SRT cues from `.segments` (falling back to the
same proportional vo_script-sentence-split technique `_build_text_filter()` already
used for its own no-Whisper fallback, when a beat's `.segments` came back empty),
shifts them from beat-relative to the reel's absolute timeline via an explicit
running sum over `beat_durations`, and writes them with the new
`engine/render/srt.py::write_srt()` — a pure `list[CaptionSegment] -> .srt` formatter
with no ffmpeg/network dependency of its own. `render_cut` stores the resulting path
(or `None`, when there was nothing to caption at all) on the new `Cut.subtitle_path`
column (migration `0011`), replaced wholesale on every re-render, same policy as
`thumbnail_candidates`/`video_path`/`black_frame_beat_indices`.

`GET /api/cuts/{id}/subtitles` serves the file with the same path-traversal guard as
`stream_video`/`stream_thumbnail`; `cut_card.html` gets a "Download captions (.srt)"
link next to the MP4 download, visible whenever `subtitle_path` is set. After a
successful YouTube upload, `YouTubePublisher.publish()` makes one best-effort POST to
YouTube's `captions.insert` API when `cut.subtitle_path` is set — wrapped in
`record_stage(..., "captions_upload", ...)` with the try/except placed *inside* the
`with` block (`record_stage()` re-raises on an uncaught exception, so a naive wrap
would fail the whole `publish_cut` job for a captions-only failure; an equally naive
catch-outside-the-block would leave the `StageEvent`'s `ok` at its default `True` and
silently lose the one operator-visible signal that the upload actually failed — see
CLAUDE.md's Key conventions entry on this composition rule, mutation-tested both ways
during implementation).

The one genuine offset-handling hazard here (`.words`/`.segments` must both stay
beat-relative at the source, never pre-shifted by a caller-supplied
`beat_offset_s`, since `_whisper_timestamps()` already adds each beat's cumulative
start when consuming `.words`) was caught during this feature's own design review
before any code was written — see the system design doc's "Revision note" and
CLAUDE.md's Key conventions entry — and is guarded by two dedicated regression tests
(`tests/test_audio_text_sync.py`), both independently mutation-verified against the
exact bug the review caught.

**Not done (deliberate scope, see the design doc's non-goals):** VTT export (SRT is
the only format YouTube's Captions API requires; `srt.py`'s cue data model is
already format-agnostic if a future consumer needs VTT); Instagram/TikTok caption
upload (no equivalent API surface in either publisher integration — the `.srt` file
is still downloadable for every platform's cut, just not auto-attached); editing
captions in the review UI (this ships the file, not an editor). See
`docs/specs/2026-09-srt-caption-export-system-design.md` for the full design and its
explicitly-carried-forward open questions (YouTube Captions API live-verification,
the narrow finalize-path/mid-publish-crash caption-duplication window).

**Two real bugs found and fixed by independent dual-lens review before merge, both
in `_upload_captions()`, neither surfaced by the design's own already-flagged
"not live-verified" caveat (that one is about content acceptance; both of these are
about the request being malformed regardless):**
- **OAuth scope.** `YouTubeOAuth.scope` (`api/oauth.py`) was `youtube.upload` only
  — documented as insufficient for `captions.insert`, which needs `youtube.force-ssl`
  (or `youtubepartner`). Every caption upload would have 403'd forever, silently
  absorbed as a best-effort `StageEvent(ok=False)`, with the headline feature
  effectively non-functional. Fixed by widening the scope
  (`youtube.upload youtube.force-ssl`, space-separated) — an already-connected
  account needs to reconnect at `/api/credentials` to pick up the wider grant.
- **Multipart wire format.** The original `httpx.post(..., files={...})` call built a
  `multipart/form-data` body (each part gets a `Content-Disposition: form-data;
  name="..."` header). Google's `uploadType=multipart` protocol expects
  `multipart/related` (RFC 2387) instead — parts distinguished by `Content-Type`
  alone, no `Content-Disposition`. Fixed with a small `_build_multipart_related()`
  helper building the body directly (`content=` + an explicit `Content-Type:
  multipart/related; boundary=...` header), instead of `httpx`'s `files=` parameter.
  Both fixes are mutation-tested in `tests/test_youtube_publisher.py`.

### 5e. ~~Insight enrichment for standard LLM path~~ ✅ Done (Phase 3.6)

`_enrich_standard_path_guide()` runs after `clean_guide()` in the standard path — converts beats to `BeatStub`-like objects, runs `_enrich_with_insight()`, writes enriched VO + recalculated duration + re-derived on_screen_text back.

### 5f. Attribution block in captions — done

`engine/publish/attribution.py::build_attribution_block()` joins `Asset` +
`CutAsset` for the cut, filters to `source == "wikipedia"` assets with
non-empty `attribution`, dedupes, and formats
`"Image credit: {attribution} ({license}); ..."`.
`build_published_caption()` appends it to `cut.caption` (or stands alone if
the caption is empty) without mutating the DB-stored caption — the publish
task passes the composed string through `Publisher.publish(..., caption=)`,
a new required parameter every publisher now takes instead of reading
`cut.caption` directly.

### 5g. Quality↔engagement correlation + performance-informed feedback — done

Closes the last two Phase 5 items from
`docs/product-gap-analysis-and-roadmap-2026-08.md`. Full design:
`docs/specs/2026-09-phase5-quality-engagement-feedback.md`.

**Correlation** (`engine/analytics/correlation.py`, new `GET /api/insights`
page via `api/routers/insights.py`):
- `quality_engagement_correlation(db)` — Pearson *r* between each reel's
  latest `quality_score` and its max-per-cut `views`, refusing to compute
  below `MIN_SAMPLE=5` reels or when either series has zero variance
  (`np.corrcoef` returns NaN on zero variance — guarded explicitly rather
  than let `"nan"` leak into the UI). Reuses a newly-extracted
  `engine/observability.py::latest_quality_scores(jobs)` helper, also now
  used by `api/routers/reels.py::_reel_list_metrics()` — one definition of
  "this reel's quality score," not three near-identical copies. (Since replaced by
  `engine/analytics/reel_performance.py`, which also covers the detail page and owns the views
  definition.)
- The page always shows `r` together with `sample_size` (never `r` alone),
  and a permanent, non-dismissable caveat: quality scores cluster near the
  acceptance threshold by construction (generation retries specifically to
  clear it), which mechanically attenuates any correlation this number can
  detect — a low/near-zero *r* does not mean quality doesn't matter, it
  means this sample can't measure it well. Sampling below-threshold guides
  on purpose to fix that would mean deliberately publishing worse content —
  a product decision, not something this release does.
- `top_bottom_performers(db, k=3)` — top/bottom-3 by views (one combined
  list when `n < 6`, so the two tables never show the same reel), each row
  including the hook beat's `vo_script` from whichever cut drew the most
  views. Read-only: exists purely so an operator has evidence before
  writing a note, never auto-injected into generation.

**Performance-informed feedback** (`PerformanceNote` — `api/models.py`,
migration `0007_performance_notes.py`): operator-written, plain-English
notes ("Hooks phrased as a direct question outperform statement hooks"),
toggleable active/inactive, CRUD via `POST/DELETE /api/insights/notes*`
(hard-delete — cheap, operator-owned text, no undo needed). Every *active*
note is seeded into `worker/tasks/generate.py`'s standard-path
`prior_feedback` from attempt 1, reusing the existing
`build_messages(prior_feedback=)` injection point rather than adding a new
one. **Deliberately not** the literal ask read automatically ("feed high/low
performers back into `prior_feedback`" as auto-injected few-shot examples)
— the spec's §3.1 rejects that specifically: this codebase's enrichment/
conflict prompts already carry an explicit topic-fence principle ("do not
introduce matches, tournaments, scorelines, or players not mentioned in the
beat/context") because unconstrained prior context has previously leaked
into unrelated generations, and a single-operator/single-niche tool would be
overfitting to a handful of reels if it auto-selected "the best one." Human
curation stays the boundary; only the mechanical plumbing is automated.

Two correctness traps were found and fixed before this shipped, both with
dedicated regression tests written against the buggy version first (see
CLAUDE.md's Key conventions for the full detail): the active-notes query
must run unconditionally at the top of `generate_guide` (not inside the
standard-path-only branch, or every structured-path success NameErrors on
the shared `job.meta` write), and the per-attempt `feedback` reassignment
must be additive (`active_notes + [...]`), not a plain replace, once
`feedback` starts non-empty.

**Evaluator axis weight multipliers** (`Settings.evaluator_axis_weight_multipliers`,
default `{}` — a no-op until configured, and the first dict-typed `Settings`
field in this codebase): `score_guide()` gains an optional `axis_multipliers`
parameter and one small correction block immediately before its final
`return`, reusing the `deductions` dict the function already built for its
issue-string breakdown — none of the 23 existing `score -=` sites changed.
A manual lever informed by the correlation data above, not an auto-tuned
weight (see "Explicitly out of scope" in the spec for why automatic fitting
stays out).

---

## Phase 6 — Creative range (partial)

Sourced from `docs/product-gap-analysis-and-roadmap-2026-08.md`'s Phase 6.
Only the first item is built; the rest are untouched.

### 6a. Hook/thumbnail variant generation — done

Two independent, cheap additions — neither regenerates the guide:

- **Thumbnails**: `engine/render/compositor.py::composite_cut()` now returns
  `(duration, thumbnail_candidates)`. `_write_thumbnail_candidates()` samples
  4 frames per render — the original ~0.5s-in frame first (at
  `thumbnail_path` itself, so a caller that only reads `candidates[0]` sees
  the exact pre-existing behavior), plus 3 more at 25%/60%/85% of the reel's
  duration, written as `{stem}_1/_2/_3{suffix}` siblings. No LLM cost.
  `render_cut` stores the full list on `Cut.thumbnail_candidates` and
  defaults `Cut.thumbnail_path` to `candidates[0]`.
- **Hooks**: `engine/generation/hook_variants.py::generate_hook_variants()` —
  one best-effort LLM call (via `get_enrichment_provider()`) after
  `generate_guide` already accepts a guide, asking for 3 alternate lines for
  the hook beat's `vo_script`. Runs once per reel (not once per cut — platform
  guides normally share identical beats), gated behind the same paid-call
  budget check as the rest of generation, and never raises (except Celery's
  soft time limit, which ends the task): any other failure (bad JSON, provider
  error, budget exhausted) just means `Cut.hook_variants` stays `None`. Cost is tracked via the same `StageEvent`/`llm_cost_usd()`
  path as every other LLM call site (`stage="hook_variants"`).
- Both are operator-picked from the `in_review` cut card
  (`POST /cuts/{id}/thumbnail`, `POST /cuts/{id}/hook-variant` in
  `api/routers/cuts.py`), gated to `in_review` the same way the beat-edit
  PATCH endpoint is. A re-render replaces `thumbnail_candidates` wholesale —
  same as `video_path` — so an operator's thumbnail pick from a previous
  render doesn't survive a re-render.

### 6b. Configurable TTS voice per reel — done

`Reel.tts_voice` (migration `0008`, nullable — `None` means the provider
default, `EdgeTTSProvider.DEFAULT_VOICE`) is set from a new "Voice" selector
on the create-reel form. The selector offers
`engine/render/tts.py::CURATED_EDGE_VOICES`, a curated ~8-voice subset of
edge-tts's ~400 — deliberately not a free-text field: a typo'd voice name
would otherwise fail deep inside `edge_tts.Communicate()` at render time,
minutes into a Celery task, instead of at submission.
`api/routers/reels.py::create_reel` validates the submitted value against
the curated set and drops anything else to `None` (same "unrecognized
values are dropped rather than raising 422" policy the `platforms`
checkboxes already use); `get_tts_provider(cache_dir, voice=...)`
independently re-validates as defense in depth, so a value that somehow
reached the DB some other way still can't reach `edge_tts` unvalidated.

Only applies to `TTS_PROVIDER=edge`. Kokoro's voice IDs (e.g. `af_heart`)
are a different namespace than edge-tts's (e.g. `en-US-JennyNeural`) — an
edge voice name is never forwarded to `KokoroProvider`, which always uses
its own default. A per-reel Kokoro voice choice is a separate, smaller
follow-up if that provider sees real use; not built now since `TTS_PROVIDER`
defaults to `edge`.

### 6c. Non-football niche evaluator fixtures — done

Wrote realistic personal-finance and fitness fixtures and measured them
against `score_guide()`. Found two real, confirmed fairness bugs, both
fixed in `engine/generation/evaluator.py`:

1. **Script→Visual Alignment (20 pts) collapsed to a flat max deduction**
   whenever a niche's VO never triggered `_person_names()` /
   `_VO_ACTIONS_UNIVERSAL` / `_SPECIFIC_CONTEXT_UNIVERSAL` anywhere — the
   normal case for personal finance, tech reviews, cooking, anything
   without named individuals or competition-style action verbs. A
   perfectly well-aligned finance guide scored `alignment:-20` (the max)
   purely because there was nothing to check, not because anything was
   misaligned. Fixed by redistributing the 20 points across only the
   sub-signals that actually apply, with zero applicable sub-signals
   treated as full credit — the same "not applicable ≠ maximally bad"
   principle Insight Density already used for its tactical-vocabulary
   baseline.
2. **Visual Variety (5 pts) was not niche-gated at all.** Its 6 categories
   (highlight/tactical/celebration/crowd/training/action) are entirely
   football vocabulary, and `_visual_category()` falls back to `"other"`
   for anything that doesn't match. Every beat in a non-football reel
   mapped to `"other"`, collapsing `unique_cats` to 1 and triggering a
   flat -5 "no visual variety" deduction on every single non-football
   reel, regardless of actual visual variety. Fixed by treating "every
   beat is 'other'" as the categorization scheme not applying, not as a
   genuine repetition finding.

Both bugs were severe enough to matter in production: a realistic finance
guide scored 47/100 before the fix (below `_JUDGE_RULE_MIN=55`, meaning it
would never even reach the LLM judge for partial credit — `generate_guide`
would burn all 3 retries and accept a garbage best-of-3), 72/100 after.
Fitness: 43 → 64. Mutation-verified (temporarily reverted both fixes,
confirmed the new regression tests fail, restored) — see
`tests/test_evaluator.py`'s "non-football niche fairness" section.

**Independent review caught a real gap in the tests themselves**, not just
the fix: the first version of the alignment tests asserted the absence of
the axis's issue *message* ("Script → visual misalignment: ..."), but that
message is gated behind a separate, narrower condition (`parts`, built only
from sub-signals that individually apply) — it stays empty whenever every
sub-signal is inapplicable, *regardless of the deduction's actual value*.
Reverting the fix and re-running the original tests confirmed they still
passed — a vacuous check. Fixed by reading the deduction directly off the
unconditional "Score breakdown" issue line (`_axis_deduction()` helper);
re-verified the same revert now correctly fails 4 tests.

**Known, documented residual gap** (not fixed, deliberately): Visual
Variety's fix only covers "every beat is `'other'`." If just one beat's
wording incidentally trips a football-vocabulary regex (e.g. "training
session drill" in an otherwise generic reel) while the rest stay
uncategorizable, `unique_cats` becomes 2 and the untouched `-2` "Limited
visual variety" branch still fires — the same class of bug, one level less
contained, for a niche where the scheme still doesn't meaningfully apply.
Fixing it properly means changing how football content itself is scored
too (should an "other" beat still count as a free variety token, the way
it implicitly does today?), which needs its own dedicated verification
pass, not a rushed scope-expansion here. Pinned by
`test_visual_variety_still_penalizes_a_mostly_other_reel_that_incidentally_matches_one_real_category`
so a future fix is a deliberate, visible test change.

Clip Availability (10 pts) has a related, smaller bias — a genuinely
sourceable but generic visual (e.g. "calculator and growing stack of coins
animation") scores lower than a named-person visual regardless of niche —
left as a documented, lower-severity limitation rather than fixed here;
the person-name-driven heuristic doesn't have a good non-name proxy for
"this is sourceable" without risking new false positives for genuinely
vague visuals.

### 6d. Brand customization — partial

**Configurable on-screen text color — done.** `Reel.text_color` (migration
`0009`, nullable — `None` means `compositor.py::DEFAULT_TEXT_COLOR`,
`"white"`, the pre-existing hardcoded value) is set from a "Text color"
selector on the create-reel form, offering
`engine/render/compositor.py::CURATED_TEXT_COLORS` — a small curated set
of ffmpeg-recognized named colors (white, yellow, cyan, red, orange,
black), not a free-text or hex field. This isn't just a UX simplification
the way the TTS voice list is: `fontcolor={text_color}` is interpolated
directly into the ffmpeg `drawtext` filter string with **no escaping**
(unlike the on-screen text content itself, which `_escape_drawtext()`
sanitizes) — an unvalidated color value is a filter-graph injection point,
not just a rendering-quality one. `api/routers/reels.py::create_reel`
validates against the curated set and drops anything else to `None` (same
policy as `platforms`/`tts_voice`); `_build_text_filter()` independently
re-validates as defense in depth, and has a dedicated test
(`test_text_filter_rejects_a_filter_graph_injection_attempt`) asserting an
attempted `fontcolor=white:enable=0,drawbox=1`-style payload is rejected,
not just an accidentally-safe string.

**Logo/watermark overlay and per-channel presets — not done.** Both are
materially bigger than the text-color lever: a watermark needs image
upload/storage and a real MoviePy compositing pass (not a one-line
`drawtext` parameter), and "per-channel presets" implies saving and naming
multiple reusable configurations, which doesn't fit cleanly into the
current single-`Reel`-row settings model without its own small schema
(closer in shape to `PerformanceNote` than to `tts_voice`). Left for a
follow-up with its own scoping pass rather than folded into this one.

---

## Phase 7 — Production hardening (partial)

### 7a. `asset_sourcer` black-frame visibility — done

The fallback chain itself (Wikipedia → Pexels → HF Video → HF Image → black
frame) is unchanged and still swallows every sourcer's own exceptions
internally — that's a separate, larger fix (retry semantics, alerting) not
attempted here. What's fixed is the *visibility* gap: a beat where the
whole chain came up empty rendered a black frame for its full duration
with no trace anywhere an operator would look. `worker/tasks/render.py`
now tracks, per beat, whether `resolve_or_reuse()` returned real media at
all (`resolve_beat_assets()`'s sentinel for "nothing found anywhere" is
`[(None, None)]`); the 0-indexed list of affected beats is written to the
new `Cut.black_frame_beat_indices` column (migration `0010`, nullable — a
re-render replaces it wholesale, same as `thumbnail_candidates`). The
`in_review`+ cut card shows a warning banner naming the affected beats
when the list is non-empty. See the Open Issues table below for what's
still not addressed (the sourcers themselves still degrade silently at
the source — this only stops the *result* from being silent).

### 7b. Dockerfile for the API + workers — done

One `Dockerfile` (python:3.12-slim + ffmpeg via apt, matching
`.github/workflows/ci.yml`'s own ffmpeg install so what passes CI is what
this image runs), one image, run five ways: `docker-compose.yml` now
defines `api`, `worker-generation`, `worker-learning`, `worker-rendering`, and `beat`
services alongside the existing `postgres`/`redis`, each overriding
`command:` for its role rather than each getting its own Dockerfile (they
share the exact same dependency set — a second image would just double
the build and the chance for the two to drift). Runs as a non-root user.
`edge-tts` is installed as a separate `pip install` step matching this
repo's own documented local setup (`CLAUDE.md`'s Commands section) exactly,
since `TTS_PROVIDER` defaults to `"edge"` but `edge-tts` isn't in
`pyproject.toml`'s dependency list.

Migrations are deliberately **not** run automatically by any service's
startup — with up to 4 worker replicas potentially starting at once, that
would mean N containers racing the same `alembic upgrade head`. It's a
documented one-off: `docker compose run --rm api alembic upgrade head`
before first `up` (see the README's Docker section and the comment in
`docker-compose.yml` itself).

Verified end-to-end, not just `docker build`: brought up the full stack
(`postgres`, `redis`, `api`, `worker-generation`, `worker-learning`, `worker-rendering`,
`beat`) via `docker compose`, ran the real migration chain through the
`api` container, confirmed `GET /` returns 200 from inside the running
`api` container, and confirmed both workers registered all 6 tasks and
mingled with each other over Redis. CI gets a new `docker-build` job
(build only, no registry push) so a broken Dockerfile is caught on every
push/PR, not just at deploy time.

### 7c. Startup LLM-model validation — done

**Since January 2027** a model that its service no longer offers is also shown at the top of every page
with the navigation, checked again every hour (`refresh_missing_models()`), because nobody reads the log.
The checks run on a thread of their own. What follows describes the first version.

`engine/generation/llm.py::validate_configured_models()` — called from
`api/main.py`'s `lifespan` hook — pings both the main generation and
enrichment/judge model endpoints' `{base_url}/models` (the
OpenAI-compatible models-list endpoint both Ollama and NVIDIA NIM serve)
and warns, per misconfigured model, if it isn't in the response. This is
exactly the check that would have caught the NVIDIA model-catalog-drift
incident documented in `docs/product-gap-analysis-and-roadmap-2026-08.md`
(`qwen/qwen3-next-80b-a3b-instruct` returning `410 Gone`) proactively at
startup, instead of only after the fact once every generation job had
already failed individually.

Deduped so pointing both roles at the same local Ollama model checks it
once, not twice. **Never blocks startup on a failure** — this is
visibility, matching the graceful-degradation precedent already set by
`asset_sourcer`'s fallback chain and `SilentProvider`; a dead LLM endpoint
shouldn't take down a server that's otherwise fine for browsing existing
reels. The warning wording deliberately treats a local-Ollama miss and an
NVIDIA-NIM miss differently: this repo's own documented dev setup starts
the API (terminal 1) *before* `ollama serve` (terminal 5, README's
"Running the app"), so a local-model miss at startup is routinely a false
positive, not a real problem — the message says so. NVIDIA NIM being
unreachable is a much stronger signal and is worded accordingly.

Verified against a real local Ollama instance during development (not
just mocked tests): correctly detected the configured default model
(`qwen3:14b`) wasn't among the models actually installed, and listed
what was, with no crash.

### 7d. Golden-reel smoke test in CI — done

`tests/test_golden_reel.py` — one test, marked `@pytest.mark.golden`, that
runs the pipeline's actual TTS → compositor → ffmpeg chain with **no
mocks**: real `EdgeTTSProvider.synthesize()` and `fit_to_length()` calls (free, no API
key — edge-tts's public endpoint) against two real beats, real local test
images as media, through the real `composite_cut()`, asserting the output
MP4 has both a video stream at the correct `TARGET_W`×`TARGET_H` and a
real (>1s, non-silent) audio stream.

This closes a real gap `tests/test_compositor.py`'s existing real-ffmpeg
tests didn't: those prove the compositor correctly mixes in a *given*
audio file (that's what caught the original zero-audio bug, documented in
Phase 3.9's history), but every one of them hands the compositor a
synthetic WAV it already knows is good — none of them call
`EdgeTTSProvider.synthesize()` itself. A regression in
`_normalize_for_tts()`, in how `synthesize()` writes its output file, or
in the edge-tts library/service, would still produce a silent or broken
render that every existing test would miss.

Mutation-verified against the real historical bug, not a synthetic one:
temporarily reintroduced the exact original mistake
(`.audio_fadein()`/`.audio_fadeout()`, methods that don't exist on
`AudioFileClip` in MoviePy 2.x, in place of `.with_effects([AudioFadeIn,
AudioFadeOut])`) and confirmed this test fails with the same error the
live incident produced, then restored the fix and confirmed it passes
again.

**Excluded from the default `pytest` run** — a real network TTS call adds
~20s, and every other environment-dependent test in this suite (the
`test_compositor.py` real-ffmpeg tests) only needs a binary on PATH and
runs in well under a second, not a network round-trip. `pyproject.toml`
registers the `golden` marker and sets `addopts = "-m 'not golden'"`;
`.github/workflows/ci.yml` gets a new `golden-reel` job that runs
`pytest -m golden -v` explicitly, alongside the existing `test` and
`docker-build` jobs — so it still runs on every push/PR, just not as part
of every developer's routine local test run.

### 7e. Publish-time video/pins staleness gate — done

Closes the Medium-severity Open Issues row below ("`safe_to_publish` gate
checks the current pins, not the video that will ship"). `CutAsset` pins
commit incrementally per beat inside `render_cut`'s beat loop
(`resolve_or_reuse()`), while `Cut.video_path` is only set once at the end
of a successful render — so a render that re-pins a beat and then fails
before finishing left the pins reflecting the new resolution while
`video_path` still pointed at the old (possibly unsafe) file, and the
`assert_safe_to_publish()` gate had no way to know the two had diverged.

Fixed with a fingerprint comparison, not eager `video_path` clearing —
eager-clearing would destroy a perfectly good, already-approved video on
every re-render, including one that fails for a reason unrelated to asset
safety (a transient TTS hiccup, an unrelated ffmpeg crash), which is a
real UX regression this fix doesn't need to cause. `Cut.rendered_pins_fingerprint`
(migration `0012`, nullable `String(64)`) snapshots
`engine/render/asset_sourcer.py::compute_pins_fingerprint()`'s hash of the
pins that built the currently-stored `video_path`, written by `render_cut`
at the exact point `video_path`/`thumbnail_path`/`duration_s` are already
assigned. `engine/publish/gate.py::assert_video_matches_pins()` recomputes
the current fingerprint at publish time and raises an actionable
`ValueError` on mismatch — wired into `publish_cut` in the same branch,
same timing, as the existing `assert_safe_to_publish()` call, never on the
finalize-without-reupload path.

Rollout-safety decision: `rendered_pins_fingerprint is None` (every
pre-migration row, or a cut not yet rendered) is treated as "unknown,
don't block," not as a mismatch — otherwise this fix would immediately
block publishing on every existing rendered-but-unpublished cut in the
database the moment it shipped, regardless of whether that cut was ever
actually affected by the bug. This is explicitly not a backfill: a
legacy cut self-heals the moment it's next re-rendered, and the gap this
leaves is accepted deliberately (see `docs/specs/2026-09-video-pins-
staleness-gate-system-design.md` §7) rather than papered over with a
backfill that couldn't distinguish an unaffected cut from one the bug had
already hit.

The end-to-end regression test in `tests/test_publish_gate.py`
(`test_staleness_bug_sequence_...`) reproduces the exact bug sequence with
real `resolve_or_reuse()` calls — not just each new function's isolated
unit tests — and is mutation-verified against a reverted fix (confirmed to
fail when `assert_video_matches_pins()` is a no-op, pass when restored).
Does not address the separate, already-tracked, Low-severity "guide edited
without a `visual_direction` change" staleness gap below — see the design's
own explicit scope boundary (§1).

**One real bug found and fixed by independent dual-lens review before
merge**, distinct from the rollout gap already accepted above: the first
version conflated two different meanings of `rendered_pins_fingerprint is
None` — "no completed render has ever touched this cut" (the true, bounded
legacy/rollout case) and "the most recent successful render bound zero real
assets" (every beat black-framed — a real, documented, recurring outcome,
not hypothetical; see `Cut.black_frame_beat_indices`). `compute_pins_fingerprint()`
returns `None` for both, and the original write site (`render_cut`) wrote
that raw `None` straight onto `Cut.rendered_pins_fingerprint` — so a
genuinely successful black-frame render was indistinguishable from a
never-rendered row, and the gate's legacy-skip branch would exempt it
**indefinitely**, not just until a rollout window closed: any later render
that pinned a real asset and then failed before finishing left live pins
non-empty while the column stayed `None`, silently unprotected for as long
as that niche/topic's asset sourcing kept failing. Fixed with a dedicated
sentinel — `EMPTY_PINS_FINGERPRINT` (a fixed, non-hash-shaped string) — and
a `compute_pins_fingerprint_for_render()` wrapper that both the write site
(`render_cut`) and read site (`assert_video_matches_pins()`) now use instead
of the raw function, so a completed render (empty pins or not) always
writes something comparable and `None` is reserved for the true legacy
case. Regression-guarded by
`tests/test_publish_gate.py::test_black_frame_render_still_catches_a_later_partial_repin`,
mutation-tested against a version that reverted both call sites back to the
raw `compute_pins_fingerprint()`.

## UI review — every page, five personas (done)

The first review pass aimed at the interface rather than the code. Five reviewers
read all 28 templates (20 operator, 8 child) and both stylesheets in parallel — usability, WCAG 2.2 AA
(with measured contrast ratios and target sizes), visual craft, the child's
experience judged as a seven-year-old on a tablet, and copy/IA. Every structural
claim was verified against the code before being acted on; several did not
survive (one reported two CSS classes as undefined when a page's own `<style>`
block defined them, and two reviewers wanted contradictory heading orders on the
child's answered page).

What it found, in rough order of how much it mattered:

- **The child could not tell a right answer from a wrong one.** Both rendered in
  the identical white card — same border, same radius, same black text — so a
  child who reads slowly learned the result only after decoding a sentence. The
  outcome now carries its own colour and mark, and a wrong answer is blue, never
  red.
- **A finished render never showed the review form.** `render_status.html` swaps
  into `#render-section-{id}`, so when a render completed the card around it was
  still the pre-render DOM — read-only beats, no caption field, no hashtags, no
  hook variants, no thumbnail picker. The review-and-edit stage, the whole point
  of that phase, was reachable only by guessing to reload. The done branch now
  pulls the card down through `GET /api/cuts/{id}/card`.
- **"I don't know" was the only irreversible action in the child's app and sat
  14px from "Give me a hint."** Renamed "Show me the answer" and moved clear of
  it; "Stop" likewise left the lesson's button row, where it was one mis-tap from
  "Back".
- **`update_cut` read an emptied field as "not submitted".** Deleting a caption
  returned a 200 and a card showing the old caption, and a wrong
  `visual_direction` — which drives the footage search — could not be blanked at
  all. Mutation-tested.
- **Publish, Approve, Revoke, Disconnect and Delete-child had no confirmation
  between them**, while deleting a performance note did.
- **A reel being generated showed a frozen page** telling every cut to "Generate
  a guide first", about the guide being written at that moment
  (`active_job_for_reel()`).
- **Failures rendered raw JSON** with no heading and no way back; htmx reported
  nothing at all when a request never reached the server.
- **Database enum values were the status language of every page** (`in_review`,
  `guide_ready`, `music_only`, `youtube_shorts`, `cta`).
- **Accessibility**: `onclick` `<tr>`s with no keyboard path made the reel list
  unreachable without a mouse; ~25 beat-edit fields per card had no accessible
  name; no polled fragment announced anything; nine colour pairs failed contrast
  (measured 2.43–4.47:1); no button or link had any focus style; the progress
  shimmer ignored `prefers-reduced-motion`; no table had `scope`; the SRT the
  render already produces was downloadable but never wired as a `<track>`.
- **Four classes were referenced in markup and defined in no stylesheet**
  (`.badge-ok`, `.item`, `.btn-delete`, `.chosen`), so three learning pages
  rendered as unstyled text and the two badges shown during generation had no
  fill. Nine inline alert recipes, five page-level `<style>` blocks and eleven
  `h2` overrides collapsed into `main.css`, which gained a token block.
- Each router built its own Jinja environment, so `safe_text` existed on exactly
  one page. htmx came from `unpkg.com` with no SRI hash — on a local-first tool
  an offline machine killed every interaction silently.

See `docs/specs/2026-12-30-ui-five-persona-review-design.md` for the full account — what each
persona read, every finding and its fix, what was rejected and why — plus `docs/design.md` §8
for the conventions this settled, `docs/architecture.md`'s `ui/` section for the file-by-file
breakdown, and CLAUDE.md's Key conventions for the rules a future template has to keep.

### Not started

- Auth / rate-limiting scope decision — still the silent absence the gap
  analysis flagged, not yet an explicit "we chose not to, because X"
- **"Scheduled" remains a state nothing can produce.** No date picker, no scheduler; the cut card now
  says so plainly instead of implying one exists. Closing it means a real scheduling trigger, not a
  template change.
- **No way to delete or archive a reel.** The list can now be filtered by status, which was the
  pressing half; actually removing a reel still has no route, and a deleted reel would also have to
  leave `load_reel_stats()` consistent.
- **Operator UI conventions are kept by convention.** There is no guard for a class referenced in
  markup and defined in no stylesheet, for a control without an accessible name, or for a polled
  fragment without a live region — each of which this review found in production. An AST or
  template-lint guard in the style of `tests/test_module_seams.py` would make them structural rather
  than remembered.

### Closed by the follow-up pass

Everything the UI review surfaced and the first pass did not fix, fixed:

- **A failed reel is no longer a dead end.** `POST /api/reels/{id}/regenerate` re-runs enrichment and
  generation with the `generation_path` the original run asked for, so a transient 429 costs a click
  rather than re-pasting a 40-line script and paying for the pipeline again.
- **Approve is no longer a one-way door.** `CUT_TRANSITIONS` gained `approved → in_review` and
  `POST /api/cuts/{id}/unapprove` uses it — refused once `platform_post_id` is set, because past a
  live post an edit does not correct it, it produces a different video from the one that is published.
- **The reel list can be filtered by status**, so a failed reel is findable without reading 50 rows.
- **One edit can be copied to a reel's other versions.** `POST /api/cuts/{id}/copy-guide` writes the
  guide, caption and hashtags onto siblings still in `draft`/`in_review`, keeping each cut's own
  `platform`, and skips anything already approved or published rather than rewriting it underneath
  the operator. The card now also says the versions hold separate copies, which was the actual trap.
- **A lesson video has captions.** `package.schema.json` gained a `captions` media kind (WebVTT,
  with its own signature in `_SIGNATURES`; it deliberately does *not* satisfy
  `every_part_has_audio()` — captions are a second way to receive the narration, not narration), and
  `from_cut()` converts the source Cut's `.srt` and carries it into the bundle. The child's player
  renders it as a `<track>` inside the `<video>`.
- **`GET /media/{sha256}` answers byte ranges**, which a multi-MB lesson video needs in order to play
  or seek at all in Safari.
- **The operator's own `<track>` was pointing at an SRT** — shipped in the first pass, and wrong: a
  browser renders WebVTT and nothing else, silently. `GET /api/cuts/{id}/captions.vtt` converts, via
  a new `engine/render/srt.py::srt_to_vtt()`; the `.srt` stays the download.



---

### 7f. Login — done

Every path of the operator app needs `APP_PASSWORD` (`api/auth.py`), except the OAuth callback and a signed, expiring video
link. Ports are open to this computer only. There is no limit on requests: one person uses it (backlog O-5).

---

## Phase 8 — Kids learning app (partial)

A private learning app for ages 7 to 9. The rules, with their numbers, are in
[the build spec](specs/2026-12-learning-p0-build-spec.md).

| Step | What | Pull request |
|---|---|---|
| 8a | Packages, approvals, children and devices, the player, progress, backups, Docker with HTTPS | up to #75 |
| 8b | Videos in lessons, a check by AI for the owner's own child, family topics | #76, #78 |
| 8c | A lesson from a typed topic, with one approval page | #79 |
| 8d | Suggestions, courses with chapters and levels, lessons that are made by themselves | #80 |
| 8e | New questions when a child has used them up, stopping and correcting a lesson, watching again; a full review of both apps | #81 |

A larger rework of the player and the pages is open as #77.

## Known limitations

`docs/known-limitations.md` records what the system does not guarantee, including each finding from
the 2026-12-30 external design review checked against the code — three were already implemented and
the reviewer was reading a documentation gap, one was fixed before the review landed, and the rest
are real and listed there with what closing them would actually take.

---

## Open issues

This table keeps the history of what was fixed. New and unfixed items belong in [`backlog.md`](backlog.md).

| Issue | Severity | Notes |
|---|---|---|
| `safe_to_publish` gate checks the current pins, not the video that will ship | ✅ Fixed | `resolve_or_reuse()` re-pins and commits per beat as the operator edits and re-renders; a failed render never clears `cut.video_path`. If render N used a non-free asset (blocked) and a later render N+1 re-pins to a safe one but then itself fails, "Retry publish" gated against the safe N+1 pins while `video_path` still pointed at render N's (unsafe) video — the gate passed and the wrong video shipped, with attribution built from the wrong pins too. Fixed via a fingerprint comparison, not eager `video_path` clearing (eager-clearing would destroy a perfectly good, already-approved video on every re-render, even one that fails for a reason unrelated to asset safety): `Cut.rendered_pins_fingerprint` (migration `0012`) snapshots the hash of the pins that built the currently-stored `video_path`, written by `render_cut` at the same point `video_path` itself is set; `engine/publish/gate.py::assert_video_matches_pins()` compares it against a freshly computed fingerprint of the current pins immediately before any upload in `publish_cut`, alongside the existing `assert_safe_to_publish()` call, and raises an actionable `ValueError` on mismatch. `rendered_pins_fingerprint is None` (a pre-migration legacy row, or not yet rendered) is treated as "unknown, don't block" rather than a mismatch — a deliberate rollout-safety decision, not a gap: it lets the check ship without retroactively blocking every already-rendered cut in the database, and self-heals the moment a legacy cut is re-rendered. See `docs/specs/2026-09-video-pins-staleness-gate-system-design.md` and CLAUDE.md's Key conventions entry. Did **not** address the separate "Retry publish on a failed cut can ship a stale pre-edit video" row below at the time — that was the broader "any guide edit, not just an asset re-pin" staleness gap, explicitly out of scope for this fix — since fixed by the same fingerprint-comparison mechanism applied to guide content, see that row. |
| No multi-image collage in one frame | ✅ Fixed | The realistic multi-item case is a beat naming two people, one Wikipedia photo each (`engine/render/asset_sourcer.py::resolve_beat_assets()`'s branches are mutually exclusive — its Wikipedia branch, when it fires, returns only real assets, never a `None` slot or a video mixed in; every other branch returns exactly one item — confirmed by reading the code before designing). `_build_beat_clip()` used to split the beat's duration evenly across every media item and cycle them sequentially, so a 2-name beat flashed photo A then photo B instead of showing both people the VO explicitly paired. Fixed by routing exactly-2-item beats to a new `_build_collage_clip()`: each item is built via the existing `_build_media_sub_clip()` completely unmodified, at the beat's FULL duration instead of a divided fraction, then cropped to a centered half-width strip (`_center_crop_half()`, a pure lazy `.cropped()` transform opening no new reader — the same technique `_crop_to_9_16()` already uses) and composited side by side via `CompositeVideoClip(..., bg_color=(0, 0, 0))`. 1-item and 3+-item beats are unchanged by design — a 3+ grid is an explicit, bounded non-goal (see `docs/specs/2026-09-multi-image-collage-system-design.md` §3), not an oversight. An adversarial design review before any code existed caught two real issues in the first draft: omitting `bg_color` would have silently put `CompositeVideoClip` through MoviePy's transparent/alpha-mask compositing path (real per-frame work the draft's own Capacity section had wrongly called free), and the new 2-item branch had to sit strictly after `_build_beat_clip()`'s existing `duration_s` floor, not before it, or a short real beat would reach the collage builder unfloored — both fixed before implementation began, the ordering one with a dedicated mutation-tested regression test. See CLAUDE.md's Key conventions entry and the design doc for the full account, including the reader-leak-discipline reasoning and the frame-color-sampling test that actually proves both items render simultaneously (not just "doesn't crash"). |
| MoviePy video readers leak until worker recycle | ✅ Fixed | `_build_media_sub_clip` opened `VideoFileClip`s that only `worker_max_tasks_per_child=10` reclaimed. Confirmed by direct inspection of MoviePy 2.1.2's own source: neither `concatenate_videoclips()`'s default `"chain"` method (only retains a sub-clip-list reference when a clip has a mask) nor `CompositeVideoClip.close()` (closes only its own synthetic `bg`/`audio`, never iterates its stored `.clips`) ever reach the readers nested inside per-beat media clips — each one an open ffmpeg subprocess plus file descriptors, leaked until a worker restart. Fixed by threading the real `VideoFileClip` instances back out of `_build_media_sub_clip()`/`_build_beat_clip()` as an explicit `readers` list, aggregated and closed in `composite_cut()`'s existing `finally` block — the same shape `vo_tracks` already used for `AudioFileClip`. An adversarial design review before any code existed caught a real gap: `_write_thumbnail_candidates()` used to run *before* the `try:` block even started, so a failure there skipped the whole cleanup path (video readers included) — moved inside `try` as part of this fix. A second review round, on the built code, caught the identical class of gap one step earlier: the per-beat build loop itself (and `final = concatenate_videoclips(...)`) also ran before the `try:` block, so a later beat's `_build_beat_clip()` failure (corrupt media) leaked every earlier beat's already-opened reader in that same call — fixed by moving the whole loop inside `try` too. A third review round found the identical problem one level deeper: `composite_cut()`'s own cleanup can only close readers `_build_beat_clip()` actually returns to it — an earlier media item's reader in a single multi-item beat was never returned anywhere if a later item in that same beat failed inside `_build_media_sub_clip()`, unreachable to any outer `try`/`finally` regardless of how it's structured (the identical problem exists one level deeper still, inside `_build_media_sub_clip()`'s own loop-replica construction). Fixed by making both functions close their own partial state (whatever's already in their local `readers` list) before re-raising, instead of relying on a caller that structurally cannot see it. A fourth review round found the sibling problem on the `vo_tracks`/`AudioFileClip` path: a later `.subclipped()`/`.with_effects()`/`.with_start()` raising after the `AudioFileClip` itself opened successfully was never closed, since the surrounding `except Exception: log and continue` never re-raises and never appends to `vo_tracks` either — fixed by capturing the pre-transform `AudioFileClip` and closing that specifically, matching the video-side pattern (the first attempt closed whatever the chained `track` variable currently held, which released the real resource correctly but broke the identity-based regression test, since `.subclipped()` doesn't reconstruct via `__init__`). `tests/test_compositor.py`'s new `_ReaderTracker` (patches `<clip_cls>.__init__`/`.close()`, now parametrized over `VideoFileClip` or `AudioFileClip`, to diff opened-vs-closed instance sets, not just count close() calls) covers the loop-replica branch (a beat's video shorter than its duration — the most instances leaked at once), the thumbnail-failure branch, the later-beat-fails-to-build branch, the later-item-within-one-beat-fails branch (calling `_build_beat_clip()` directly to isolate that layer), and the VO-track partial-build branch; each mutation-tested against a reverted version of its respective fix. `worker_max_tasks_per_child=10` stays in place as a defense-in-depth backstop for any future leak this fix doesn't anticipate. |
| `asset_sourcer` degrades silently to black frames | ✅ Fixed (Phase 7a) | Every sourcer still swallows its own exceptions and returns `None` internally (unchanged — a real fix there needs its own design pass), but the *visibility* half is done: `Cut.black_frame_beat_indices` (migration `0010`) records which beats got nothing from the whole Wikipedia → Pexels → HF Video → HF Image chain, written by `render_cut`, surfaced as a warning banner on the `in_review`+ cut card. A Pexels/Wikipedia outage still produces a black-frame reel and still reports `done` — but the operator now sees it on the card instead of discovering it by watching the video. See the Phase 7 section above for what's still open (the sourcers still don't retry or alert). |
| `resolve_or_reuse()` commits the caller's session | Low | Deliberate (no transaction may sit idle across its network calls or the TTS that follows); noted in its docstring. A partial Wikipedia result (one of several names failing) is pinned and reused until `visual_direction` changes |
| `record_stage()` commits the caller's session | Low | Benign today (all call sites sit on a commit boundary) and documented in `observability.py`, but it will bite whoever wraps a half-applied mutation |
| `_escape_drawtext` escapes only `\ : % '` | ✅ Fixed | Not the "not observed in practice" cosmetic edge case this row originally described: confirmed against real ffmpeg that `_escape_drawtext()`'s `\%` escape for a literal percent sign was never a working escape at all — a bare `%`, the `\%` escape, and `%%` all failed identically with a "Stray % near ..." parse error, because ffmpeg's own generic option-value parser strips a single backslash before drawtext's `%`-expansion engine ever sees the value, so `\%` arrived indistinguishable from a bare `%`. Any beat whose `on_screen_text` contained a percent sign — plausible and likely in this app's sports/stats niche default ("50% pass completion") — crashed the entire render with `RuntimeError: FFmpeg text/audio pass failed (exit 234)`. Fixed by adding `:expansion=none` to the `drawtext` filter clause in `_build_text_filter()` — a documented ffmpeg option that disables drawtext's `%`-expansion engine wholesale — and removing the now-pointless `%` handling from `_escape_drawtext()` (with expansion off, a bare `%` is already literal; verified by real-ffmpeg frame-hash comparison that `\%` and `%` render byte-identical either way, so re-adding the escape would be redundant, not protective). This also closes a real, if previously mischaracterized, unintended-expansion surface as a side effect: `%{eif:6*7:d}` (drawtext's expression-evaluation syntax) rendered as `42` under the old code for any `%{...}`-shaped substring that didn't already trip the crash — `expansion=none` renders it as inert literal text instead. An independent dual-lens review of the built fix caught that its own first-draft design doc had the root-cause explanation wrong (it claimed keeping `\%` after adding `expansion=none` "would print a stray visible backslash" — disproven by real-ffmpeg frame-byte comparison: `\%` and `%` render identically either way, the old escape was pointless, not harmful) and that the first test suite only proved the render stopped erroring, never that expansion was genuinely disabled (a kept, pointless `\%` escape would have passed that same test) — closed with a real-ffmpeg frame-hash comparison of `%{pts}` rendered at two different timestamps, proving byte-for-byte that expansion is actually off. The broader roadmap framing ("a newline or exotic character... could break the chain") was also checked directly: comma, semicolon, brackets, and an embedded literal newline were all tested unescaped and rendered successfully — only `%` was actually broken, so this closes the item in full. See `docs/specs/2026-09-drawtext-percent-expansion-fix-system-design.md` and `CLAUDE.md`'s Key conventions entry. |
| Wikipedia licence lookup uses a percent-encoded filename | ✅ Fixed | `_fetch_license()` passed the raw URL segment extracted from `originalimage.source`, so accented/spaced/parenthesized filenames matched no MediaWiki page, returned "unknown", and defaulted to `safe_to_publish=False`. `assert_safe_to_publish()` (Phase 4b) blocked these cuts from publishing, so this under-detection meant some legitimately-safe Wikipedia assets got blocked rather than the reverse (a licensing false-negative, not a false-positive) — worth fixing despite Low severity because the failure direction is fail-safe but the affected population (non-English names Wikipedia URL-encodes) is exactly the population most likely to need Wikipedia as a source in the first place. Fixed with `urllib.parse.unquote(image_filename)` before the `titles=File:...` MediaWiki request — `unquote()`, not `unquote_plus()`, since this is a URL path segment, not a query string, and a literal `+` in a real filename must not become a space. An adversarial design review before any code existed caught a factual error in the first draft: it claimed no existing `Asset` row could self-heal without a manual backfill migration, but `_cache_asset()`'s existing-row update branch (`if result.license_url and not existing.license_url: ...`) already retroactively refreshes a cached row's license fields whenever a fresh `search()` call finds richer data than what's stored — every row broken by this bug has `license_url=None`, so the fix self-heals them automatically the next time anything re-triggers a lookup for that same Wikipedia page (a guide edit, or a different cut/reel referencing the same person), with no migration needed. No test file covered `WikipediaImageSource`/`_fetch_license()` at all before this fix; `tests/test_wikipedia_image_source.py` (6 tests) is new, mutation-tested coverage. |
| Reaper does not resume killed jobs | ✅ Fixed | Under prefork, `pkill`/SIGKILL kills the child without unwinding: the job stayed `running`, the redelivered message no-op'd, and the reaper failed it after 5 minutes — an enrich/generate job lost its (paid) work and a `failed` reel had no retry endpoint. `reap_stuck_jobs()` now resumes a `running`-stale job of a resumable type in place (`worker/tasks/maintenance.py::_RESUMABLE_TASKS` maps `enrich`/`render` to a budget of 2 resumes, `generate` to a DELIBERATELY lower budget of 1 — a crash-then-resume cycle on the standard LLM path's best-of-3 loop can otherwise spend close to 3× a single run's paid-call cost; `publish` is structurally excluded, both by the dict's own omission and a module-level `assert`, since it is an irreversible external side effect). This design went through **two rounds of adversarial review before any code existed** — a rare thing in this pipeline, where every other feature needed only one review round. Round one found that the original draft's safety argument proved the wrong thing (that a truly dead job's mutations are never durable) and never addressed the real hazard: a stale heartbeat can also mean a *live* process whose heartbeat thread hit a transient DB blip while the body kept working, and resuming that job would silently reopen `job_task`'s existing `JobLost` fencing to concurrent double-execution. Fixed with `Job.claim_token` (migration `0013`), a monotonically increasing fencing counter bumped on every `pending→running` claim; each run captures its own claim's token and every CAS it makes also requires `claim_token` to still match, so a superseded run is fenced off (`JobLost`, or the done-stamp's existing "reaped mid-run" discard) even though `status` alone still reads `running` throughout. Round two, on the fencing-token fix itself, found the first cut gated only 3 of the checkpoints that actually needed it — `_settle_failure`'s retry-reset CAS and its fail-CAS (both reachable by a zombie that raises *before* ever calling `heartbeat()`/`lock_job()`), and `_heartbeat_loop`'s own independent background-thread write — left ungated, either of which could have reopened concurrent double-execution through a different door (a zombie's own `self.retry()` scheduling a third execution, or an orphaned thread masking a resumed run's real staleness for up to its full `max_runtime_s`). Both closed before the build even started. A **third** gap surfaced only after the code was written and pushed: an independent dual-lens review of the merged diff (this pipeline's normal build→review step, not a design-stage pass) found `_fail_interrupted` — the `SystemExit`/`KeyboardInterrupt` shutdown path — still had no token at all, missed by both design reviews and the implementation. It is reachable by a zombie exactly like the already-fixed `_settle_failure` calls, and a graceful shutdown signal landing on a superseded zombie would have flipped the *resumed* run's row to `failed` and rolled its owner back on the way out. Fixed the same way as the other checkpoints, with its own mutation-tested regression test. Three independent review passes, each catching a real gap in the same mechanism, is itself the strongest evidence in this whole pipeline for why this class of change needs adversarial review at every stage, not just once; see CLAUDE.md's Key conventions entry for the full mechanism and `docs/specs/2026-09-reaper-resume-killed-jobs-system-design.md` for both design-stage revision rounds in full. Also fixed alongside: a `job.meta` staleness leak in `generate_guide` (a killed/retried attempt's `structured_fallback`/`structured_score` could survive into a later clean run's final `job.meta`, corrupting `estimate_generation()`'s cost-history bucketing) — resume turned this from a rare edge case into an operationally common one. A **fourth** review round, dispatched with four additional specialist personas (Concurrency/Distributed-Systems, Red-Team/Adversarial, SRE/Operability, Test-Quality Auditor) against the merged diff, found and fixed: a critical test-suite bug where `tests/test_r4_gaps.py`'s own race-simulation mock was missing a positional parameter `reap_stuck_jobs()` now always passes, silently swallowing a `TypeError` inside a broad `except Exception` and making its regression test pass vacuously (the job was never actually touched); a second vacuous test (`test_the_structural_publish_safeguard_actually_fires`) that exercised a locally-constructed dict literal instead of the real module-level safeguard — fixed by extracting the safeguard into a directly-callable `_check_publish_excluded()` helper the test now calls for real; `_fail_rejected_retry`'s CAS left ungated by `claim_token` (low severity — the status filter alone closes most of the same window, but leaving one CAS site as the unexplained exception in an otherwise-uniform fencing scheme was itself a latent risk) — fixed and mutation-tested; a narrow, practically-unreachable exception window between capturing `claim_token` and setting `owned = True` in `job_task`'s `run()` — closed by reordering the two statements; a missing boundary test for the budget-2 (`enrich`/`render`) resume-exhaustion case, previously only covered for `generate`'s budget-1; and three operability gaps — the resume log line and the exhausted-budget failure message not surfacing the resume count/budget (both promised in the design's own §7), and no documented deploy/rollback ordering note despite the atomic claim unconditionally referencing `claim_token` (migration-before-code for deploy, code-revert-before-downgrade for rollback, and a rolling-deploy caveat that fencing protection is only as strong as the newest worker present). |
| Failure reason is not shown after a page refresh | ✅ Fixed | `job.error` used to be rendered only inside `render_status.html`/`publish_status.html`, the polling fragment of the tab that happened to be open when the job failed — the cut card showed one hard-coded generic message regardless of what actually went wrong, and the reel page's status badge showed no reason at all. Fixed with `api/routers/cuts.py::latest_failed_job_for_cut(db, cut) -> Job | None` and its reel-level sibling `api/routers/reels.py::latest_failed_job_for_reel(db, reel) -> Job | None`, the most recently failed render/publish (or enrich/generate, at the reel level) Job for a `"failed"` cut/reel — deliberately not type-filtered, since `"failed"` is reachable from either type at both levels and the row that explains the *current* failure is whichever failed most recently, not a fixed type. Wired into `reel_detail()` (`GET /api/reels/{id}`, the fix's real target) and, for the cut-level function, the shared `_cut_card()` helper behind 4 POST endpoints as defensive consistency for a narrow race, mirroring the immediately-preceding "Cut page does not poll while rendering" fix's own `active_job_for_cut()`/`active_jobs` pattern. An independent dual-lens review of the built code found one real gap before merge: the first draft addressed only the cut level, even though this row's own original wording named "the cut card **and reel page**" — closed in the same review round with the reel-level sibling function, its `reel_detail()` wiring, and a one-line addition to `reel.html` next to the status badge. See CLAUDE.md's Key conventions and `docs/specs/2026-09-failure-reason-after-refresh-system-design.md`. |
| Cut page does not poll while rendering | ✅ Fixed | `cut_card.html`'s `"rendering"`/`"publishing"` branches showed a static "refresh to update" message whenever the card was rendered without having just triggered the job in that same request — a fresh `GET /api/reels/{id}`, a bookmark, a second browser tab, or a plain page refresh — since the self-polling `render_status.html`/`publish_status.html` fragments were only ever returned directly by `POST /render`/`POST /publish` themselves. Fixed with `api/routers/cuts.py::active_job_for_cut(db, cut) -> Job | None`, a lookup that was always possible (`Job.cut_id` already existed, and the trigger endpoints already create the Job row in the same transaction that sets `cut.status`) but nothing on the read path had ever performed: `api/routers/reels.py::reel_detail()` now precomputes one lookup per cut and `reel.html` threads the result into `cut_card.html`, which embeds the real, unmodified live-status fragment — same `hx-trigger="load delay:3s"` polling — instead of the static message, with the static message surviving only as a defensive fallback for the (not-expected-in-normal-operation) case of no matching Job row. The REEL's own enrich/generate job stayed unpolled until the UI review added `active_job_for_reel()` — that page was static for the longest operation in the product, and every cut on it read "Generate a guide first" about the guide being written right then. An independent dual-lens review of the built code found and fixed three issues before merge, none blocking: the design doc overstated the fix's effect on the 4 POST-endpoint call sites sharing the same `_cut_card()` helper (each only runs while a cut is `"in_review"`, so the wiring there is a narrow-race defensive measure, not the fix's real target — `reel_detail()` is); a new unit test for the Job `type` filter was vacuous twice over, caught by two separate rounds of mutation-testing during review; and a new multi-cut isolation test's first draft used a status combination that structurally could not have caught the cross-cut leak it was meant to guard against. See CLAUDE.md's Key conventions and `docs/specs/2026-09-cut-page-live-status-polling-system-design.md` for the full account. |
| LLM judge 60% weight can swing combined score | Low | Log per-attempt rule/judge split from `StageEvent`; tune once data accumulates |
| Whisper `base` model is slow on CPU | Low | Switch to `faster-whisper` with `base` model for 3-4× speedup on same hardware |
| Instagram Page token has no refresh path | Low | `InstagramPublisher` doesn't refresh the stored Page token — matches real Facebook Graph API behavior (a Page token derived from a long-lived ~60-day user token is effectively non-expiring under normal use), but if it ever does expire the operator has to reconnect manually rather than being auto-recovered. YouTube's token *is* refreshed automatically (`engine/publish/youtube.py::get_valid_access_token()`, shared by `YouTubePublisher.publish()` and `YouTubeMetricsFetcher.fetch()`) since Google's short-lived access tokens need it every ~1h. |
| "Retry publish" on a `failed` cut can ship a stale pre-edit video | ✅ Fixed | `CUT_TRANSITIONS["failed"]` intentionally allows both `→ draft` and `→ approved` (see Key conventions in CLAUDE.md) so a failed *publish* doesn't force a full re-render. The same ambiguity also covered a failed *re-render*: if the operator edited the guide then re-rendered and that render failed, `cut.video_path` still pointed at the last successfully rendered (pre-edit) file, and "Retry publish" on the `failed` card would ship it. Fixed with `Cut.rendered_guide_fingerprint` (migration `0014`) — the guide-content sibling of the already-fixed `rendered_pins_fingerprint` gate above, built the identical way: `engine/generation/guide_schema.py::compute_guide_fingerprint()` (sha256 of the serialized guide dict) is snapshotted by `render_cut` at the same point `rendered_pins_fingerprint` is written, and `engine/publish/gate.py::assert_video_matches_guide()` recomputes it at publish time, raising an actionable `ValueError` on mismatch — same rollout-safety `None`-means-skip handling as the pins gate. Two review rounds ran on this fix before merge. Round 1 (dual-lens) found and fixed a real false-positive: `cut_card.html`'s edit form resubmits every beat field on every save regardless of whether the operator touched it, and an HTML `<textarea>` always re-encodes multi-line content with `\r\n` line endings on submission while the guide's own `vo_script` is stored with plain `\n` — so `update_cut()`'s previously-unconditional rewrite of `cut.guide` would have made a pure caption-only save spuriously trip the new gate on the very next publish attempt, actively worse than the bug being fixed. Fixed by writing a beat field only when its normalized value genuinely differs from what's stored. Round 2 (a deep 4-persona review — Security/Red-Team, Correctness/Edge-Case, Test-Quality Auditor, Documentation-Consistency, now this pipeline's default review depth) found Round 1's fix was itself incomplete: it normalized only the submitted value, not the stored one, so a beat whose `visual_direction` already carried incidental whitespace from LLM generation still "changed" on every untouched save — fails closed (confirmed by the Security/Red-Team persona: only over-blocks, never bypasses the gate) but still a real false positive; fixed by normalizing both sides identically. The same round also added a missing regression test proving the fingerprint is written only after a successful render (not eagerly, which would silently defeat the whole gate for a cut whose render simply crashes) and a missing beat-order-specific test (the original list-order test used two same-length lists for both cases, so it couldn't actually distinguish genuine order-sensitivity from a coincidental difference). See `docs/specs/2026-09-stale-video-on-failed-rerender-system-design.md` and CLAUDE.md's Key conventions entry. |
| Standard LLM path caption/hashtags not content-aware | ✅ Fixed | The standard path's single-shot `MasterGuide` JSON generation wrote `caption`/`hashtags` from niche/context alone in the same call as everything else, with no explicit instruction to ground them in the beats it was writing — unlike the structured path, which already made a dedicated `_generate_caption_hashtags()` call from real `vo_script` content. Fixed by generalizing `_generate_caption_hashtags()` to take plain VO strings (not `BeatStub`) so both paths can call it, and adding one best-effort extra call to the standard path — after a guide is accepted, gated by the same paid-call budget check `generate_hook_variants()` uses (since Phase 8l both run through `metered_llm.metered_call(..., best_effort=True)`, skipped once `budget_exhausted()`) — that regenerates `caption`/`hashtags` from the accepted guide's real `vo_script` content and overwrites every platform guide's values on success. On failure (budget exhausted, or the call degrading to its own documented `("", [])` contract) the guide's original model-generated caption/hashtags are left untouched — deliberately not the structured path's hardcoded-template fallback, since the standard path always already has real, niche-appropriate values before this step runs; falling back to a football-specific template here would make a failed regeneration actively worse than doing nothing. An adversarial review of the built code found no defects, confirming: the `_generate_caption_hashtags()` generalization is behavior-preserving for its existing structured-path call site; the new standard-path call correctly runs on both the threshold-clearing success and best-of-3 fallback-accept paths and never on outright generation failure; and two existing standard-path-success tests needed `_generate_caption_hashtags` mocked to stay fully deterministic (an unmocked call would otherwise attempt a real network request). See `docs/specs/2026-09-standard-path-caption-hashtags-system-design.md` and CLAUDE.md's Key conventions entry. |
| `PIXABAY_API_KEY` config field is unused | Low | Pixabay's public REST API has never documented a Music endpoint (only Images/Video) — Phase 5c deliberately built `LocalMusicSource` instead of guessing at an API that may not exist. Field stays unwired by design, not for lack of time. |
| `paid_call_count()` is a lifetime-per-reel counter | Low | No per-job scoping or reset path — not exploitable today since nothing re-triggers a `generate` Job for a reel that already has one, but a future "regenerate guide" flow would need an explicit reset, not just raising `MAX_PAID_LLM_CALLS_PER_REEL` |
| `pull_publish_metrics()` overwrites rather than accumulates a time series | ✅ Fixed | `cuts.views`/`likes`/`comments`/`metrics_updated_at` still hold only the latest pull — every existing reader (reel list, insights page, correlation, the cut card) keeps using them unchanged. Fixed by adding a new append-only `cut_metric_snapshots` table (migration `0015`): `worker/tasks/metrics.py::_pull_one()` now inserts one history row alongside the existing column update, in the same branch, whenever a real fetch happens — never on a path that already skipped the existing columns (no credential, no platform fetcher, a fetch exception, `result is None`). The snapshot records the fetch's RAW, possibly-partial `EngagementMetrics` values — each field individually `None` when that specific pull didn't return it — never the forward-filled `Cut` columns; recording a carried-forward value under a fresh timestamp would fabricate a history point that was never actually measured (the Instagram metric-name-drift scenario `engine/publish/metrics.py::InstagramMetricsFetcher` already detects makes this a real, reachable case, not hypothetical). One `now()` is captured once per pull and reused for both `Cut.metrics_updated_at` and the snapshot's `recorded_at`, so the two are byte-identical rather than merely close in time. An adversarial design review before any code existed caught a real gap: the first draft's model column declared a `server_default` only in the migration sketch, not mirrored on the model itself — since this repo's test suite builds its schema via `Base.metadata.create_all()`, not alembic, the model's own definition is what actually governs every test's schema, matching the paired `default`/`server_default` pattern `Job.reaper_resumes`/`Job.claim_token` already established. Deliberately narrow scope: no chart, trend UI, or new endpoint reads this table yet — accumulating the data is the whole fix; see `docs/roadmap.md`'s "not yet wired in" section for the separate, larger trend-visualization gap this doesn't close. See `docs/specs/2026-09-metrics-history-system-design.md` and CLAUDE.md's Key conventions entry. |
| Instagram Insights metric names may drift | ✅ Fixed | `InstagramMetricsFetcher` requests `plays,likes,comments` — Meta has renamed Reels Insights metrics before (e.g. `plays` → `video_views` at points), and until this fix a rename produced one of two silent failures: (1) a 200 OK response that just omits the renamed field from `data` — `by_name.get("plays")` returned `None` forever for that metric, while `cut.metrics_updated_at` still advanced on every pull, so the cut card's own staleness hint read as healthy even though a field had permanently stopped updating; (2) an entirely invalid/retired metric name 400s the *whole* request — logged (`_log.exception`) but with no persisted, operator-visible trail, repeating silently every 6h forever. Fixed by wrapping `fetch()`'s HTTP call + parse in `record_stage(db, cut.reel_id, "instagram_metrics", cut_id=cut.id)` (this codebase's standard external-call instrumentation) and diffing the requested metric names against the response's raw `data` list before returning: any name genuinely absent gets recorded as `StageEvent(ok=False, detail={"missing_metrics": [...]})`, while the (possibly partial) result is still returned normally — never raised — for `_pull_one()`'s existing per-field merge to apply, exactly like its pre-existing "no data yet" handling. A whole-request failure (mode 2) propagates through `record_stage`'s own exception path unchanged, so `_pull_one()`'s per-cut `except Exception` still isolates it, now with a real `ok=False`/`detail["error"]` row behind it. An adversarial design review before any code existed caught two real gaps in the first draft: (a) the allowlist diff must compare against the *raw* `data` list's `name` keys, not `by_name.keys()` — `by_name` silently drops any entry whose `values` list is present-but-empty, so a check against it would misclassify a "returned by name, empty value" metric as "missing," reproducing the exact silent-drop bug this fix exists to close (mutation-tested: reverting to `by_name.keys()` makes `tests/test_metrics_fetcher.py::test_instagram_fetch_does_not_flag_a_present_but_valueless_metric_as_missing` fail as expected); (b) because `instagram_metrics` fires every 6h for as long as a cut stays `published` — unlike every other stage, which fires a bounded number of times per reel — folding it into `api/routers/reels.py::_pipeline_summary()`'s two headline `total_cost`/`total_latency_ms` sums (labelled "total pipeline time" in `reel.html`) would have silently and permanently inflated that stat on any reel with a long-lived published Instagram cut. Fixed with a small, explicit `_EXCLUDED_FROM_TOTALS` set applied only to those two sums; the per-stage breakdown table (`stage_summary`) stays completely unfiltered, so `instagram_metrics` still gets its own row with its own count/latency/cost/failures (mutation-tested: removing the exclusion filter makes `tests/test_reels_router.py::test_pipeline_summary_excludes_instagram_metrics_from_headline_totals_but_not_the_stage_table` fail as expected). No schema migration, no new endpoint, no template change — see `docs/specs/2026-09-instagram-metrics-drift-system-design.md` and CLAUDE.md's Key conventions entry. |

---

## Dependency notes

| Dep | Status | Notes |
|---|---|---|
| `edge-tts` | Required | Not in pyproject.toml extras; `pip install edge-tts` separately |
| `openai-whisper` | Optional | `pip install -e ".[captions]"`, then `pip install --no-deps -r overrides.txt`; without it, proportional text timing is used |
| `faster-whisper` | Not installed | Drop-in replacement for `openai-whisper`; same `transcribe_audio()` interface |
| `kokoro-onnx` | Optional | `pip install -e ".[tts]"` plus ~350 MB of model files, see the README. Replaced the `kokoro` package, which caps itself at Python < 3.13 through `misaki` |
| `cryptography` | Required for publish | Fernet; no-op import check in `api/crypto.py` if not installed |
