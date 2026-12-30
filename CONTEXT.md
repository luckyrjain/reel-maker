# Context

Project domain glossary — terms that have come up in conversation or design work on this repo and are
worth defining once rather than re-explaining each time. This file grows as sessions surface new terms;
it is not an attempt at a complete domain model in one pass. A term only earns an entry here because it
was actually used, ambiguous, or contested in a real session — not because it sounds important.

See `docs/architecture.md` for the module-by-module system breakdown, `docs/design.md` for engineering
design rationale, and `CLAUDE.md`'s "Key conventions" section for the full implementation-level account
behind anything summarized here.

---

## Job claim & fencing

Surfaced via `/domain-modeling` session on the reaper-resume mechanism (Phase 7f,
`docs/specs/2026-09-reaper-resume-killed-jobs-system-design.md`).

- **Claim** — the immutable value (`@dataclass(frozen=True, slots=True)`, `worker/tasks/common.py::Claim`)
  that is one run's ownership of one `Job` row: `job_id`, `token`, `owner_kind`, `owner_state`, no field
  with a default. Created exactly once per run, by `job_task`'s `run()` right after the **claim write**,
  and pinned onto the `Job` as `job._claim`. Identity only: run phase (`owned`, `committed`, `result`)
  deliberately stays in `job_task`. The fenced write is `_advance(..., claim=<Claim>)`; `Claim.advance(db, from_status, values)` is its shorthand.
  (Phase 8f; before it, the token and these three other facts travelled as loose parameters. Not to be
  confused with the **claim write**, which this word used to name.)
- **Claim write** — the atomic `pending → running` transition a worker performs to take ownership of a
  `Job` row (`UPDATE ... WHERE status = 'pending'`, also bumping `claim_token`); the write that
  *creates* a token, so it cannot be fenced by it (the other unfenced writes are listed under **Fencing**). `worker/tasks/common.py::job_task`'s
  `run()`, `_advance(..., claim=None)`.
- **Claim token** (`Claim.token`, mirrored in the DB column `Job.claim_token`) — a monotonically
  increasing counter bumped via a SQL-side `Job.claim_token + 1` on every claim write; the `Claim` holds
  the value this run read back from the row once, and never re-reads it. Exists because `status` alone stops being a reliable ownership
  signal once a stale job can be *resumed* (put back to `pending` for a second worker) rather than only
  ever failed — two different runs can both have `status='running'` at different points in time, and
  `claim_token` is what tells "the run that currently owns this row" apart from "a run that used to."
- **Fencing** — gating a state-changing write (a compare-and-set) on `claim_token == <this run's
  captured token>`, not just `status`. A write from a superseded run fails the CAS even though `status`
  still superficially matches. `Claim.advance()` is the shorthand for the fenced write; `_advance(db, job_id, from_status,
  values, *, claim)` (`worker/tasks/common.py`) adds the token predicate when `claim` is not `None`, and
  `claim` is a required keyword with no default, so a fence cannot be dropped by omission. Eight writes
  are fenced; the unfenced ones (the claim write, `_fail_job_keep_owner`, `_fail_unclaimed` for a Job
  this process never claimed) are enumerated and pinned by tests (`tests/test_job_claim.py`); the reaper's two CAS
  sites and `enrich_context.py::_abandon_generate` are outside that scope (CLAUDE.md, known gaps).
- **Resume** (reaper resume) — `reap_stuck_jobs()` returning a stale `running` job of a *resumable* type
  (`enrich`, `render`, `generate`) to `pending`, instead of failing it outright. Bounded by a per-type
  **resume budget** (`enrich`/`render`: 2, `generate`: 1, deliberately lower). `publish` is structurally
  excluded — never resumable, since resuming a killed publish risks a double-upload, an irreversible
  external side effect fencing alone can't make safe. `worker/tasks/maintenance.py::_RESUMABLE_TASKS`.
- **Zombie** — a run whose process is still physically executing but whose claim has been superseded by
  a resume (and a second worker's subsequent claim). Fenced off at its *next* heartbeat/lock/CAS
  checkpoint (bounded wasted work), not immediately — this is the central property the fencing-token
  mechanism exists to guarantee.
- **`job._claim`** — a plain, unmapped instance attribute (not an ORM column) pinning the run's `Claim`
  (and with it its captured token) across mid-run `db.rollback()` calls, which otherwise expire the
  mapped `job.claim_token` and silently resync a naive re-read to whatever (possibly fresher,
  superseding) value the row holds now. Read through `_claim_of(job)`. It replaced the earlier
  `job._run_claim_token` (a bare int) in Phase 8f.

See CLAUDE.md's own "Fencing token" Key-conventions entry for the full account of how this shipped and
grew (a first design review and a second round that each caught a genuine, distinct gap in the same
mechanism, then later gaps through Phase 8f's `Claim`, which turned "remember to fence every write" into
a signature, a behavioral ledger and an AST guard) and `docs/design.md` §3 for the summary-level why.

**Related but distinct** — don't conflate with the *publish-time* staleness gates
(`Cut.rendered_pins_fingerprint` / `rendered_guide_fingerprint`, Phase 7e/7m, now owned by
`engine/render/render_output.py` — see "Render output" below): those fence a re-render
against a stale video/guide via fingerprint comparison, a different problem (data staleness after a
guide edit) from job-claim ownership. Both are called "staleness" informally in conversation; they are
unrelated mechanisms solving unrelated problems.

---

## Asset fetching & media policy

Surfaced via the C2 architecture-review grilling session, which split the hardened fetch and the media check out
of `engine/render/asset_sourcer.py` (Phase 8g, `docs/specs/2026-11-safe-fetch-media-policy-module-design.md`).

- **Fetch budget** — the wall-clock limits that bound remote asset I/O, nested from small to large: a
  per-download deadline (`_VIDEO_DEADLINE_S` / `_IMAGE_DEADLINE_S`, shared by that download's redirect hops
  and 429 retry), a per-`search()` budget (`_PEXELS_SEARCH_BUDGET_S` / `_WIKI_SEARCH_BUDGET_S`), and the
  render-wide **asset budget** (`asset_budget()`, `RENDER_ASSET_BUDGET_S`, a `ContextVar` deadline for the
  asset time of one `render_cut`; TTS time is not charged to it). Inner budgets are clipped to the outer
  one. It gates the *start* of downloads and paid HuggingFace calls only; a call already in flight and the
  small API lookups are not interrupted. The mechanism (hop/read deadlines, the watchdog, the asset budget)
  lives in `engine/render/safe_fetch.py`, while the per-download and per-search limits are chosen by the
  adapters in `asset_sourcer.py` and cross the boundary as arguments (`url_ok`, `deadline_at`, the byte limit,
  timeouts); `safe_fetch` supplies the clock `now`, `clip_to_asset_budget` and `asset_budget_spent`.
- **Media policy** — the decision applied to a downloaded (or already-cached) asset before it is trusted:
  admit it, downscale it, or refuse it. Covers the magic-byte sniff, the Pillow decode and pixel cap, the
  downscale windows, and the URL-keyed `.refused` markers for images that cannot be shrunk. A refused asset
  is never cached and, for the paid HuggingFace tiers, never billed. Lives in
  `engine/render/media_policy.py`; the marker's name, stamp and check are there, while the marker *write*
  stays in the Wikipedia adapter. Distinct from **safe_to_publish**, which is a *licence*
  decision enforced at publish time (`engine/publish/gate.py`), not a decision about whether the bytes are
  usable media.
- **Adapter** — one of the four sources that talk to an upstream service and turn its answer into a local
  asset: Pexels (video), Wikipedia (player photos), HuggingFace image, HuggingFace video. `LocalMusicSource` and
  the id/selection helpers stay with them in `asset_sourcer.py`. An adapter chooses its own limits and URL
  allowlist and asks `safe_fetch` and `media_policy` to enforce them; the policy modules know no upstream.
- **Seam** — a moved function or constant that another module calls or that tests patch (22 of them public,
  in `safe_fetch` and `media_policy`; tests also patch private ones such as `safe_fetch._http_stream`). A seam is reached as a module attribute (`safe_fetch.open_download(...)`),
  never imported by name, aliased or held in a default argument, so a test that patches the owning module is
  seen by every caller; `tests/test_module_seams.py` enforces that.

---

## Render output

Surfaced via the C3 architecture-review grilling session, which gathered the persistence and staleness
checking of a render's result into `engine/render/render_output.py` (Phase 8h,
`docs/specs/2026-11-render-output-module-design.md`).

- **RenderOutput** — the frozen value of what one successful render produced: the video path, the list of
  candidate thumbnail frames, the duration, the black-frame beat indices and the optional subtitle path.
  `thumbnail_path` is deliberately not a field: it is `thumbnail_candidates[0]` by definition, and the
  operator's later pick (`api/routers/cuts.py::choose_thumbnail`) is a partial overwrite, the one other
  sanctioned writer of any of the eight columns.
- **Record** — `render_output.record(db, cut, output)`: writes the **eight artifact columns** of a cut in
  one go. Everything is computed into locals first, then assigned in one block, so it is all-or-none in
  memory. It never commits, flushes, refreshes or expires and does not move the cut's status; the caller
  (`render_cut`) calls it after `composite_cut()` returns and after its "posted while it rendered" refresh,
  which is what makes the fingerprints describe *this* render. "Record" a render, not "save" it: nothing is
  persisted until the job's own done-stamp commit.
- **The eight artifact columns** — `video_path`, `duration_s`, `thumbnail_path`, `thumbnail_candidates`,
  `black_frame_beat_indices`, `subtitle_path`, `rendered_pins_fingerprint`, `rendered_guide_fingerprint`
  (`RENDER_ARTIFACT_COLUMNS`). They share one lifecycle: written together by a successful render, replaced
  wholesale by the next, never partially updated by a render (the operator's later thumbnail pick overwrites `thumbnail_path` alone). Every other `Cut` column is classified as *not* a render
  artifact in a test (`NOT_RENDER_OUTPUT`), so a new column has to be classified by its author.
- **Rendered fingerprint** — a snapshot, taken by `record()`, of what built the stored video: the pins
  fingerprint (hash of the bound `CutAsset` rows, or the `EMPTY_PINS_FINGERPRINT` sentinel when a render
  bound none) and the guide fingerprint (hash of `cut.guide`). `None` means no completed render has ever
  written it (never rendered, or rendered before the column existed).
- **Staleness check** — `assert_pins_not_stale` / `assert_guide_not_stale`: recompute the fingerprint now and
  compare it with the stored one, raising `ValueError` on a difference. A stored `None` skips the check
  *without computing anything* (rollout safety: the check ships without blocking every already-rendered cut).
  `engine/publish/gate.py::assert_video_matches_pins/guide` are one-line delegates, called by `publish_cut`
  on the upload branch only. Not to be confused with the Job-claim fencing above.
- **Stray writer** — any code outside `record()` (and the one sanctioned `choose_thumbnail`) that assigns one of
  the eight names on a `Cut` (a `Beat`/`BeatStub` `duration_s` store in `beat_enrichment.py` and `generate.py` is allowlisted, they are not `Cut` stores). `tests/test_render_output.py` (guide G-C) walks `api/`, `engine/` and `worker/` for them;
  it is a tripwire for the listed direct forms, not a proof (see CLAUDE.md, known gaps).

---

## Platform HTTP

Surfaced via the C4 architecture-review grilling session (Phase 8i,
`docs/specs/2026-11-platform-http-module-design.md`).

- **Platform call** — one outbound HTTP request to a publish-target platform (Google OAuth/YouTube, Meta Graph): the
  14 call sites of `api/oauth.py` and `engine/publish/{youtube,instagram,metrics}.py`. All of them go through
  `api/platform_http.py` (`get`/`post`/`put`), always as `platform_http.<fn>(...)` (a module-attribute call). Not a
  platform call: the LLM calls (`engine/generation/llm.py`, a different policy) and the asset sourcers (behind
  `safe_fetch`).
- **Secret query guard** — the rule `platform_http` enforces that a secret never goes in a URL: before any request a
  secret-named query key (`SECRET_QUERY_NAMES`, matched on normalised keys), URL userinfo, or an unparseable URL/params
  raises `ValueError`. The reason is `httpx.HTTPStatusError.__str__`, which includes the URL and reaches `job.error`
  and the credentials router's 502 body. Name-based and query-only: a secret in the path or under an innocent key is a
  known gap.
- **Bearer** — `bearer=` on a platform call: builds `Authorization: Bearer <token>` (printable ASCII, https only, never
  with a server-supplied URL). An explicit null or malformed token is a `ValueError` before the request.
- **Upload timeout** — `UPLOAD_TIMEOUT_S` (300 s), used only by the YouTube video PUT; every other platform call uses
  `DEFAULT_TIMEOUT_S` (30 s).
- **Server-supplied URL** — a URL the platform chose for us rather than one we built: the YouTube resumable upload session
  URL from the init response's `Location` header. `put(..., server_supplied_url=True)` skips only the URL-query scan and
  allows only `Content-Type` and `Content-Length` headers, no `params`, no `bearer`, no `data`/`json` (the body goes in `content`). No host allowlist is applied to it
  (a known gap).

See CLAUDE.md's "Platform calls go through `api/platform_http.py`" Key-conventions entry for the guards (PH-G1..PH-G5),
the deliberate deltas and the known gaps.

---

## Reel performance

Surfaced via the C5 architecture-review grilling session
(`docs/specs/2026-12-reel-performance-module-design.md`).

- **Reel performance** — the two figures the operator compares across reels
  (`engine/analytics/reel_performance.py::ReelPerformance`): a reel's **quality score** and its **views**.
- **Quality score** (of a reel) — the last non-null `meta["quality_score"]` among the reel's jobs in
  `created_at` order. Only `generate` jobs record one.
- **Views** (of a reel) — the maximum over its cuts' `views`, not the sum: a reel published to two
  platforms reports its best cut's figure. `None` when no cut has a figure; zero is a figure.

---

## Niche

Surfaced via the C6 architecture-review grilling session
(`docs/specs/2026-12-structured-path-niche-design.md`).

- **Football niche** — a niche containing football, soccer or futbol
  (`engine/generation/niche.py::is_football_niche()`). Selects football vocabulary and wording. Blank is
  not a football niche.
- **Structured-path niche** — the niche a structured-script reel is generated under
  (`structured_path_niche()`): the reel's own, or football when it gave none. The standard path reads a
  blank niche as general.

---

## UI vocabulary — the stored name versus the word on screen

Surfaced by the copy/IA persona of the five-persona UI review (`docs/roadmap.md`, "UI review — every
page, five personas"). The reviewer built a glossary of every term actually rendered and found the
same concept named differently across pages. The code's names were NOT renamed — a `Cut` is still a
`Cut` in the model, the router, the tests and every doc — but several screens now show a different
word, so the mapping has to be written down once rather than guessed at each time.

| Stored name | Shown as | Why they differ |
|---|---|---|
| `Cut` | **version** (reel list column "Versions"; "Approve this version?") | "Cut" is film-editing jargon the UI never defined. The model keeps it |
| `guide` | **script** | What the operator thinks they are editing |
| `beat` | **scene** (the beat-edit table's `aria-label`s, the confirm text, the pipeline badge's "N scenes") | "Beat" is a screenwriting term; the child's app already called its own segments "screens" |
| `StageEvent.stage` | **step** (the pipeline table's header) | Collides with the learning subsystem's own `stage` ("Early evidence", "Remembered later"), which is a different concept entirely |
| `LearningPackage` | **item** | Every learning template already said "item"; only the Python and the error strings said "package" |
| `educator` role | **teacher** | The approvals list on one page rendered "Educator" while every button and column elsewhere said "Teacher" |
| `CutStatus` / `ReelStatus` / `JobStatus` values | the `status_label` map in `api/templating.py` | A database enum value is an identifier, not language — `in_review` was the operator's status word on every page |
| `CutPlatform` values | `platform_label` (`YouTube Shorts`, not `youtube_shorts`) | Same reason |
| `play.SKILL_NAMES` | `play.CHILD_SKILL_NAMES` on the child's screens | "Add within 100, without carrying" is the curriculum's phrasing, for the parent and the teacher's review pack. A six-year-old cannot read it |

Terms deliberately left alone: **reel**, **child**, **skill**, **device** — each was already used
consistently, on screen and in code.

Still inconsistent, and known: the word **code** names four unrelated identifiers (a pairing code, an
item code, a version code, a review-pack code). The templates qualify it where they can; nothing
enforces that.

## Metered stage

Surfaced via the D1 architecture-review grilling session (`docs/specs/2026-12-metered-llm-design.md`).

- **Metered stage** — one LLM stage of the pipeline (judge, enrich, enrich_conflict, visuals,
  caption_hashtags, generate, hook_variants, context_enrich) run through
  `engine/generation/metered_llm.py::metered_call()`. It writes exactly one `StageEvent`, however many
  calls the stage makes, with the billing label ("ollama" only when the provider's label is exactly
  that, otherwise "nvidia"), the model, the summed token usage, cost,
  and `detail["calls"]` / `detail["failed_calls"]`.
- **Billing label** — what calls through a provider are billed as: "nvidia" (metered) or "ollama"
  (free). Set by the provider factories from the branch that picks the endpoint; the paid-call cap
  counts StageEvents labelled "nvidia". Fail closed: a provider whose label is anything but exactly
  "ollama" (missing, empty, unknown) is recorded and billed as "nvidia".
- **Paid-call budget** — `Settings.max_paid_llm_calls_per_reel`, counted in metered stages billed as
  NVIDIA, not in calls. `enforce_budget()` is the hard gate; a best-effort stage is skipped instead.
