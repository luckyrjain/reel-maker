# Video lessons from a Cut's own rendered video (design)

## Problem

The learning package system (tickets B2-B9) was built deliberately without
video: `package.schema.json`'s media kind enum is `["image", "audio"]` only,
and every lesson/check authored so far happens to be text-plus-picture (not
a structural guarantee — nothing in the schema or `validate_content()`
requires an image; `every_part_has_audio()` is the only media-composition
rule actually enforced). The actual goal of this whole app is videos for
the kids, with questions about what they watched — not reading walls of
text. Nothing in the learning subsystem can show a video today.

Separately: these videos already exist. The reel-maker pipeline renders,
reviews and (for the household's own use) approves `Cut` rows with a real
`video_path` mp4 on disk. Re-authoring that content by hand as a second,
unrelated video for a kid's lesson would be pure duplication.

## Decision

A new operator-triggered builder turns one already-approved `Cut` into a
learning package bundle: the Cut's video becomes a `LESSON` package's only
scene, and an LLM drafts a handful of `CHECK` packages (prompt, 3 options,
hint, explanation, and the skill code) from the Cut's own `vo_script` text.
The bundle is fed through the **existing, unmodified** `import_bundle()` —
same schema validator, same size caps, same approval (parent, and educator or AI check)
gate before anything releases to a child.

This was chosen over two alternatives:

- **Direct DB bridge** (packages reference a `Cut` row live, no copy): rejected.
  Breaks two existing invariants — a package's primary key is a hash of
  everything a child would see (PKG-2), which a live-changing Cut can't
  satisfy, and `child_app.py`'s hard rule that it never imports a reel,
  operator, credential, publishing, or (per this feature) metered-LLM
  module (enforced by a test that checks the loaded module list — see
  Testing).
- **New parallel ingestion path** that writes `LearningPackage` rows directly,
  skipping the zip format: rejected. Duplicates schema validation and media
  storage that `import_bundle()`/`store_media()` already do correctly.

## Scope

- One video per lesson package (the Cut's full rendered mp4, already
  H.264/MP4 with baked-in TTS narration and burned captions — no transcode).
- A Cut qualifies as a source only when `cut.status` is `"approved"` or
  `"published"` — never `draft`/`rendering`/`in_review`/`failed`. The
  household has already watched and signed off on the video by then.
- The LLM drafts both the question content and the skill code, but only
  from **`M01`/`M03`/`M04`/`L02`/`L04`** — `G01` is excluded from the choices
  offered to the LLM. `G01` checks conditionally require a `covers` field
  (`wheel`/`axle`/`ramp` — a specific physics-apparatus tag) that doesn't
  generally map onto arbitrary video content, and forcing the LLM to invent
  one would be worse than not offering it. Within the 5 offered skills, the
  model can still tag the wrong one — mitigated by the existing release
  gate: every imported package still needs an educator approval or an AI check, and the parent's
  approval, before a child ever sees it, same as a hand-authored one. No new
  gate is added for this reason specifically; the existing one already
  covers it.
- Default 3 check questions per video (matches the schema's fixed
  3-option-per-check shape already used everywhere else). All 3 share one
  skill code: deterministically the skill named by the *first* drafted
  check (not a majority vote, not reconciled across the 3 — simplest
  deterministic rule, stated explicitly so there's no ambiguity to resolve
  at implementation time).
- **Known limitation, accepted rather than worked around**: a `LESSON`
  package's schema has no `family` field at all (only a `worked_example`
  *scene* does, which this builder never produces — its one scene is
  `kind="context"`); `import_bundle()` stores a LESSON's `family` column as
  `None`. `release()`'s duplicate-release guard matches on
  `(type, skill, family, theme)`, and SQLAlchemy's `== None` compiles to
  `IS NULL`, so every `from_cut()` lesson's row collides with every other
  one that shares its skill (`theme` is always the fixed `"neutral"`
  literal — see Components §3 step 9). With only 5 offered skills, **at
  most one `from_cut()`-built lesson can be released per skill at a
  time** — releasing a second one tagged with the same skill fails with
  the existing "another version is already released: revoke it first"
  message, even though it's a different Cut's video entirely. Varying
  `theme` per-Cut to dodge this would break `play.py`'s theme-fallback
  visibility (`lessons.get(child.theme) or lessons.get("neutral")` —
  `"neutral"` is the universal fallback every theme falls back to; a
  Cut-specific theme value would make that lesson invisible to a child
  unless their selected theme happened to match it exactly). Accepted for
  a first version — this matches the household-scale, personal-tool scope
  the rest of this feature already assumes; revisiting it would mean
  either giving LESSON packages a real `family` field (a schema change
  touching hand-authored content too) or changing `release()`'s dedup key,
  neither of which belongs in this spec.
- Out of scope: transcoding/resizing the source video, multiple lessons per
  video, editing an already-imported package (packages are immutable by
  design, PKG-2), any change to the child-facing app's routes, auth, or
  state machine. (This does NOT exclude the one narrow display change
  Components §5 specifies — a new `<video>` branch in the existing media
  macro — which is the one deliberate, pre-planned exception to this
  bullet, not a contradiction of it.)

## Components

### 1. Schema (`engine/learning/package.schema.json`)

- Add `"video"` to the `media.kind` enum (currently `["image", "audio"]`).
- No new required fields — a video media item still needs `sha256`, `alt`,
  `rights` like image/audio do.

### 2. Media validation (`engine/learning/packages.py`)

- `media_type()`: add an MP4 signature check (box type at byte offset 4 —
  `ftyp`, mirroring the sniff `engine/render/media_policy.py` already does
  for the render pipeline, but kept as its own minimal check here since this
  module imports nothing from `engine.render` today and shouldn't start).
  Returns `"video/mp4"`.
- `every_part_has_audio()`: a part whose media includes a `"video"` item
  counts as satisfying the audio requirement — the narration is baked into
  the video, there is no separate audio file to check for.
- `MAX_BUNDLE_BYTES` (currently 50MB) stays as-is. A single short-form
  vertical clip from this pipeline is a few MB to low tens of MB; one video
  + a handful of small JSON check files fits comfortably. `from_cut()`
  (below) raises a clear `PackageError` if a specific Cut's video doesn't
  fit, rather than silently truncating or raising the global cap for every
  bundle.

### 3. New builder — `engine/learning/from_cut.py`

A new module, not added to `packages.py`, so the Cut-reading/LLM-calling
code (which legitimately needs to import `api.models.Cut` and
`engine.generation.metered_llm`) stays out of the module that handles
untrusted bundle bytes. `from_cut.py` must never be imported by
`packages.py`/`play.py`/`children.py` (the three `engine.learning` modules
`child_app.py` already legitimately imports) — note this invariant in the
new module's own docstring, since nothing enforces it structurally besides
"don't wire it in." **`from_cut.py` must import `engine.generation.metered_llm`
and `engine.generation.llm` at module level** (plain top-of-file `import`,
not inside `from_cut()`'s body) — this is what makes the existing
child-app isolation test (see Testing) catch an accidental future wiring
automatically; a lazy function-body import would defeat that safety net
silently, since `engine.generation` would never reach `sys.modules` until
`from_cut()` actually ran.

```
def from_cut(db: Session, cut_id: int) -> bytes:
```

Steps, in this exact order — the order matters for both cost (don't spend
budget/LLM calls on a request that a cheap local check would have rejected)
and correctness (every value a later step needs must already exist):

1. Loads the `Cut`; raises `PackageError` if missing or `status` isn't
   `approved`/`published`. `Cut.video_path` is a nullable `String` column
   (`api/models.py`) — nothing in `CUT_TRANSITIONS` structurally guarantees
   an `approved`/`published` Cut has one set (existing code is already
   defensive about this elsewhere: `cut_media.py`/`cuts.py` both check
   `if not cut.video_path:` before touching it). This step also raises
   `PackageError` ("this cut has no rendered video") if `cut.video_path`
   is falsy — before step 2 ever constructs a `Path` from it, which would
   otherwise raise a raw `TypeError` on `None`, not a clean error.
2. Reads `cut.video_path`'s file size (`Path.stat().st_size`) wrapped in a
   try/except converting `OSError`/`FileNotFoundError` to `PackageError`
   ("video file missing or unreadable") — this is the step that makes the
   Error-handling table's "missing or unreadable on disk → `PackageError`,
   not a crash" claim actually true, not just an asserted outcome. On a
   successful stat, rejects with `PackageError` naming the limit if the
   size alone exceeds `MAX_BUNDLE_BYTES` minus a fixed 1MB margin for the
   JSON package files (a concrete number, not hand-waved — the JSON files
   are a few KB each, so 1MB is comfortably more margin than needed) —
   before any paid call. (Relying on `import_bundle()`'s own
   `MAX_BUNDLE_BYTES` check, which only runs on the final built zip, would
   mean an oversized Cut burns one real, budget-counted LLM call before
   ever being rejected for size — this check has to happen first and
   locally.)
3. Builds the joined `vo_script` text across the Cut's beats. If that
   joined text is blank or whitespace-only (a `silent`/`music_only`
   `voiceover_mode` Cut — a real, reachable case; the status gate above
   doesn't exclude it), raises `PackageError` ("this video has no narration
   to write questions from") — the schema's `text`/`narration` fields
   require `minLength: 1`, and an empty string would also starve the LLM of
   any content to draft from.
4. Only now calls `engine.generation.metered_llm::enforce_budget(db,
   cut.reel_id)` — the same hard per-reel paid-call budget gate every other
   LLM stage in this codebase goes through
   (`Settings.max_paid_llm_calls_per_reel`). `metered_call()` itself does
   **not** enforce this unless `best_effort=True`, so skipping this call
   would let a retried/duplicated `POST .../from-cut/{cut_id}` request run
   up an unbounded NVIDIA bill against the same reel. **`enforce_budget()`
   raises a bare `ValueError`, not a `PackageError`** (confirmed against
   `engine/generation/metered_llm.py` — `PackageError` is a `ValueError`
   subclass, not the reverse) — `from_cut()` must catch that specific
   `ValueError` and re-raise as `PackageError(str(e))`, matching the "every
   error out of `from_cut()` is a `PackageError`" rule the rest of this
   builder follows, and matching every existing caller in
   `api/routers/learning.py`, which catches `packages.PackageError`
   specifically, not bare `ValueError`.
5. Reads the video's full bytes (same `OSError`/`FileNotFoundError` →
   `PackageError` wrapping as step 2 — a file that stats fine but fails to
   read in full is the same user-visible error), hashes them (sha256) for
   the media filename. Read directly (not through
   `cut_media.py::_resolve_within_video_store()`); that's fine today
   because `video_path` is written only by `render_output.record()`, never
   operator- or attacker-supplied text — not a traversal vector, just worth
   naming so a future repurposing of `video_path` doesn't silently lose
   that guarantee without anyone reconsidering this read site too.
6. Builds the parts of the `LESSON` package dict that don't depend on the
   checks: one scene (`kind="context"`), `media` is the video, `narration`
   is the joined `vo_script` text (trimmed to the schema's 400-char cap),
   `text` is the Cut's own caption. **Not yet complete** — the schema's
   `lesson` def also requires `skill` and `theme` on the lesson itself
   (`package.schema.json`), and neither is known until step 9 determines
   the shared skill. Step 9 finalizes this dict; nothing may hand it to
   `import_bundle()` before then.
7. Calls the metered LLM (`engine.generation.metered_llm::metered_call`,
   new stage name `"learning_from_cut"`, billed against `cut.reel_id`) with
   the joined `vo_script` text, asking for exactly 3 check questions: a
   `skill` code (one of the 5 offered: `M01`/`M03`/`M04`/`L02`/`L04` — see
   Scope), `prompt`, 3 distinct `options`, `correct_option_id`, `hint`,
   `explanation`. Reuses `engine.generation.llm::unwrap_json_list` to parse
   the reply.
8. Checks each drafted check's `skill` is actually one of the 5 offered
   codes — **explicitly, before building the rest of the dict or calling
   `validate_content()`**. The schema's own `skill` enum includes `G01`
   too (never offered, but nothing stops the LLM emitting it anyway), and
   `G01` triggers the schema's own conditional requirement for a `covers`
   field this builder never supplies — left unchecked, that reply would
   fail deep inside `validate_content()`'s schema validation with a
   `covers`-related message, not the clear "skill outside what this video
   can be tagged with" error this design intends. Raises `PackageError`
   immediately if any of the 3 checks names an unoffered skill.
9. Only after step 8: assembles each check into a complete dict —
   `type`/`schema_version` set directly, `role` fixed to `"ACQUIRE"` for
   all 3 (not asked of the LLM; this is first-exposure content from a video
   the child just watched, not a transfer or delayed-recall check),
   `narration` set equal to `prompt` (the read-aloud text for a
   non-reader — `narration` is never rendered separately from `prompt`
   anywhere in the child app, so there's no reason for it to differ),
   `media: []` on the check itself and on each of its 3 options (required
   by the schema; a check's own media is distinct from the lesson's video —
   this builder never attaches media to a check), and one shared `skill`
   and one shared `family` code (the skill tiebreak rule from Scope — the
   *first* drafted check's — generated the same way
   `pack_code()`/`version_code()` already hash things in `packages.py` —
   not reused directly, since a family must match the schema's
   `^[A-Z][0-9]{2}-F[0-9]{2}$` pattern, built from the shared skill code +
   a short hash of the Cut id). Every field the schema's `check` def
   requires is now present on every check dict — `covers` is never needed,
   since step 8 already ruled out `G01`. **This is also where step 6's
   `LESSON` dict is finalized**: its `skill` is set to this same shared
   skill, and its `theme` to the fixed value `"neutral"` (a real existing
   theme value in this package set — `docs/specs/2026-12-learning-p0-build-spec.md`
   documents "all six skills have a lesson in the neutral theme" — not
   invented for this feature, and satisfies the schema's `^[a-z_]+$`
   pattern trivially since it's a fixed literal, never derived from
   anything the LLM or the Cut's own text controls).
10. Validates each complete check dict with `packages.py::validate_content()`
    — not just relying on `import_bundle()` to catch a problem downstream.
    A single-shot LLM call (no closed-loop retry like the main generation
    pipeline has) can realistically return schema-shape-valid JSON that
    still fails a content rule, most plausibly the existing "two options
    have the same text" check on near-identical distractors from a
    small/cheap model. On a validation failure, **redrafts all 3 checks
    together**: re-runs step 7's call once more (not a per-check patch —
    the original call already asks for all 3 at once) with the specific
    violated rule's message appended as feedback, **then re-runs steps 8
    and 9 fresh against the new reply** — re-checking skill membership and
    re-deriving the shared `skill`/`family` (and re-finalizing the lesson's
    own `skill`/`theme` from step 9), never reusing anything step 8 or 9
    computed from the original, rejected attempt.

    Getting this wrong is a real failure mode, not a theoretical one.
    Patching only the violating field onto the original attempt's
    already-assembled dicts would silently ship a package whose shared
    `skill`/`family` came from the first attempt while its content came
    from the retry, and would let a retry reply that happens to name `G01`
    skip the step-8 check entirely, since that check would never re-run.

    If the retry also fails — whether at the re-run step 8 or at
    `validate_content()` again — raises `PackageError` naming whatever
    check it actually failed on this time, not assumed to be the same one
    attempt 1 failed. Deliberately a single retry, not the main pipeline's
    best-of-N loop — this is a secondary feature, and an operator who can
    just re-run `from_cut()` on the same Cut.
11. Builds the zip fully in memory (`packages/0.json` lesson,
    `packages/1.json`..`3.json` checks, `media/<sha256>`) and returns the
    bytes — nothing is written to the database here. If any step above
    fails, or returns something `unwrap_json_list`/schema validation/the
    retry can't resolve, the function raises and nothing is written
    anywhere.
- The caller (the route below) passes the returned bytes straight into the
  existing `import_bundle(db, data)` unchanged. One failure anywhere in
  `from_cut()` means zero packages imported, not a partial
  lesson-without-checks.

### 4. Operator route (`api/routers/learning.py`)

- `POST /api/learning/packages/from-cut/{cut_id}` — operator-authenticated
  (same `OperatorAuthMiddleware` as the rest of the main app), calls
  `from_cut()` then `import_bundle()`, returns the same packages-list
  fragment a manual zip upload returns today.
- A small picker on the existing packages page: a `<select>` of Cuts with
  `status in {approved, published}`, one "Make a lesson from this" button
  per row. No new page, reuses `_change`-style helpers already in that
  router.
- This route lives in the main app (`api/main.py`'s router set), never in
  `child_app.py` — consistent with the existing isolation rule.

### 5. Child-facing display (`ui/child/templates/media.html`, `child.css`)

- `media.html`'s macro gets one more branch:
  `{% elif m.kind == "video" %}<video controls preload="metadata" src="/media/{{ m.sha256 }}"></video>`.
- `GET /media/{sha256}` (`api/child_app.py`) serves by content hash with its
  own locked-down per-route CSP override (`default-src 'none'; style-src
  'unsafe-inline'; sandbox` — no change needed there). Playback works
  because the *embedding page* (`lesson.html`) is covered by the app's
  page-default `SECURITY_HEADERS`, which already includes `media-src
  'self'` — that's the header that actually governs a same-origin
  `<video src="/media/...">` subresource load, not the `/media` route's own
  response header. No CSP change needed anywhere for this to work.
- `child.css`: the existing `audio { width: 100%; }`-style rule needs a
  `video` sibling (`max-width: 100%`, `border-radius: 10px` to match `img`).

## Error handling

Every case below surfaces as a `PackageError` out of `from_cut()` — which
the route catches the same way `api/routers/learning.py` already catches
`packages.PackageError` everywhere else, so none of these show as a 500.
Where the underlying function raises something else (`enforce_budget()`'s
bare `ValueError` — see Components §3 step 4), `from_cut()` itself catches
and rewraps it; this is not left to the route.

- Cut not found / wrong status → `PackageError`, same pattern every other
  `PackageError` in `packages.py` already uses.
- `cut.video_path` is falsy (step 1, before any disk access) →
  `PackageError` ("this cut has no rendered video") — its own distinct
  message, separate from the wrong-status case above.
- Video file missing or unreadable on disk (step 2's `stat()` or step 5's
  read, both wrapped the same way) → `PackageError`, not a crash.
- Video file size alone (before any paid call) exceeds the bundle's
  effective cap → `PackageError` naming the limit, same style as
  `_read_bundle()`'s existing "the file is too large" — checked first,
  locally, so an oversized Cut never reaches the LLM call.
- Blank/whitespace-only joined `vo_script` (silent/music_only Cut) →
  `PackageError`, before any LLM call.
- Paid-call budget already exhausted for this reel → `PackageError`
  (rewrapped from `enforce_budget()`'s `ValueError`), before any LLM call.
- LLM returns malformed/incomplete JSON → `PackageError` before any zip
  bytes are built; nothing partial reaches `import_bundle()`.
- LLM names a skill outside the 5 offered codes → `PackageError` naming the
  problem directly, checked before `validate_content()` runs (not left to
  surface as a confusing `covers`-field schema error). This check (step 8)
  re-runs on the retry's reply too (step 10) — so the single retry can
  itself end in this same clear error, not only in the
  `validate_content()`-failure error below.
- LLM returns otherwise schema-shape-valid content that fails
  `validate_content()` (e.g. duplicate option text) → one retry of the
  full 3-question draft with the violated rule as feedback, then
  `PackageError` naming whatever check the retry failed on — not
  necessarily the same rule attempt 1 failed (the retry re-runs the
  step-8 skill check too, per above, so it can fail there instead of in
  `validate_content()` again) — if the retry fails too.

## Testing

Mirrors existing `engine/learning` test conventions, not a generic list:

- Schema: a video media item validates; an unknown kind still rejects.
- `media_type()`: real MP4 bytes (and a few near-miss non-MP4 byte
  sequences) sniff correctly.
- `every_part_has_audio()`: a video-only part counts as having audio.
- `from_cut()`, using a `FakeLLM`-style scripted fixture matching
  `tests/test_metered_llm.py`'s pattern exactly (a scripted `.complete()`
  with a `.seen` list of calls made, so call counts are asserted as
  `len(llm.seen) == N`, never a vaguer "a retry happened"). The video
  fixture is a short MP4-signature-shaped byte literal (the `ftyp`-box
  style used in `tests/test_sourcer_sniffing.py`'s `MP4` constant) — not a
  real decodable video; `from_cut()` only hashes the bytes, and the bundle
  still needs to pass the new `media_type()` sniff for the content-fidelity
  test below to mean anything (a non-MP4-shaped fixture would make
  `import_bundle()` reject the bundle, contradicting that same test's own
  "accepts it" assertion).
  - wrong-status Cut rejected, missing-`video_path` (None) rejected,
    missing-file-on-disk rejected (real `FileNotFoundError` from a
    nonexistent path, not mocked away — exercises step 2's `stat()`
    try/except), a SEPARATE case where the path exists and stats fine but
    the read itself raises (e.g. a mock/fixture that deletes the file
    between the stat and the read, or patches `Path.read_bytes` to raise —
    exercises step 5's own try/except specifically, not just step 2's;
    these are two different code paths per Components §3 and need two
    different tests), oversized-video rejected, and blank joined
    `vo_script` rejected — all six asserting `len(llm.seen) == 0` (never
    reaches the LLM, not just "eventually raises").
  - budget-already-exhausted rejected: `len(llm.seen) == 0` **and** the
    video file is never opened (spy on the read, not just the LLM) —
    pinning the step-2/3/4 ordering in Components §3, not only the
    end state.
  - a scripted reply with valid schema content produces a bundle where
    `import_bundle()` accepts it AND: exactly 1 lesson + 3 checks exist,
    all 3 checks share one skill and one `family` matching the schema's
    pattern, the lesson shares that same skill (pinning step 9's
    lesson-finalization explicitly — this is the test that would have
    failed loudly, on the very first run, before the lesson's `skill`
    fix landed) with its `theme` set to `"neutral"` — **the lesson has no
    `family` of its own at all** (a `LESSON` package's schema carries no
    top-level `family` field; only a `worked_example` scene does, which
    this builder never produces), so this test must not assert one for
    it, matching the Scope section's documented release-collision
    limitation rather than contradicting it. `correct_option_id` on each
    check points at the option whose text matches the FakeLLM's scripted
    "correct" text (not a hardcoded id), and the lesson's video media
    `sha256` equals the real hash of the fixture's bytes — content
    fidelity, not just schema-shape acceptance.
  - a scripted reply whose 3 checks name different skills (e.g. check 1
    `M01`, check 2 `L02`, check 3 `M04`) produces a bundle where all 3
    checks and the lesson share `M01` — the *first* check's skill, not a
    majority or any other check's — pinning the Scope tiebreak rule
    directly, not just stating it.
  - a scripted reply with a skill code outside the 5 offered values (e.g.
    `G01`) is rejected with a clear `PackageError` naming the skill problem
    directly, asserted to NOT contain "covers" (i.e. genuinely caught by
    the step-8 check, not accidentally passing through to fail inside
    `validate_content()`'s own schema error for a different reason), with
    `len(llm.seen) == 1` — this is the first-attempt path, step 10's retry
    is never reached.
  - a scripted reply with two identical option texts triggers exactly one
    retry (`len(llm.seen) == 2`), and a second identical reply on retry
    raises `PackageError` naming the duplicate-text rule (`len(llm.seen) == 2`,
    not 3 — confirming no second retry).
  - **retry freshness**: a scripted first reply has duplicate option text
    AND names skill `M01` on its first check; the scripted retry reply has
    distinct option text AND names skill `L02` on ITS first check. Asserts
    the final imported package's shared skill/family is `L02` (the
    retry's, not the stale `M01` from the rejected first attempt) —
    directly catching an implementation that patches only the violating
    field onto the original attempt's already-assembled dicts instead of
    re-deriving skill/family fresh per step 10. A second variant: the
    retry reply's first check names `G01` (an unoffered skill) — asserts
    this is still caught by the step-8 check on the retry path (not
    skipped), raising the same clear "skill outside what this video can be
    tagged with" `PackageError`, not a `covers`-field schema error, with
    `len(llm.seen) == 2` (one original attempt, one retry, no third call —
    pinned the same way the duplicate-option-text retry case above is,
    not left as a vaguer "still caught").
  - malformed/unparseable LLM JSON raises with `len(llm.seen) == 1` and
    before any `import_bundle()` call (spy that it was never called).
- Router: the new endpoint is operator-authenticated (covered by the
  existing `tests/test_auth.py` route walk) and returns the expected
  operator-side fragment on success / clear error on failure.
- `media.html`'s new video branch: render the template directly with a
  `video`-kind media item and assert a `<video src="/media/<sha256>">` tag
  is actually in the output — the markup change in this spec has no
  coverage otherwise.
- Isolation: the existing `test_the_child_app_loads_no_operator_code`
  (`tests/test_child_app.py`) checks `sys.modules` against a fixed prefix
  tuple that includes `engine.generation` — so if `from_cut.py` were ever
  accidentally wired into `child_app.py`, and its `engine.generation`
  imports are genuinely module-level (per Components §3's explicit
  requirement), that existing test already fails with no changes needed.
  This safety net depends on one implementation fact — module-level, not
  lazy, imports — that's easy to get wrong silently, so pin it directly
  rather than arguing it by inspection alone: one cheap new test, run the
  same way `test_the_child_app_loads_no_operator_code` already does
  (`subprocess.run([sys.executable, "-c", ...])`, a brand-new
  interpreter), imports only `engine.learning.from_cut` and asserts
  `"engine.generation" in sys.modules` afterward. This has to be a fresh
  subprocess, not an in-process assertion — by the time any one test file
  runs inside the normal `pytest` process, dozens of other files have
  already imported `engine.generation` for unrelated reasons, so an
  in-process version of this assertion would be true regardless of
  whether `from_cut.py` imports anything at module level at all,
  silently proving nothing. If a future edit moved the import inside
  `from_cut()`'s body, this test (run in isolation) catches that the
  moment it happens, before it could ever silently reopen the isolation
  gap.

## Out of scope / deferred

- No UI for picking *which* Cuts have already been turned into a lesson
  (an operator could re-run `from_cut()` on the same Cut and get a second,
  differently-worded package — harmless, since packages are immutable and
  content-hash deduped, just a possible duplicate to approve/skip).
- No automatic skill-balance logic (the existing `plan()`/`next_activity()`
  machinery already decides what a child sees next from whatever's
  released; this only adds more candidates to that pool).
- `ready.py`'s readiness report will show "has no recording" for every
  check this builder produces, since `every_part_has_audio()` only looks
  at a check's own `media` list (always `[]` here — see Components §3
  step 9) and has no concept of "narration baked into a sibling lesson's
  video." Cosmetic only — that function feeds a display line, never a
  release/import gate — not worth special-casing for a first version.
- **(Done since, in PR #76: `api/learning_media.py` answers ranges. A real iPad is still to be tried.)**
  **No HTTP byte-range support on `GET /media/{sha256}`** (`api/child_app.py`),
  found by the implementation's final whole-branch review, not addressed
  here: the route is a plain full-body `Response`, re-reading and
  re-hashing the whole file (`packages.read_media()`) on every request,
  with no `Accept-Ranges`/206 handling and `Cache-Control: private,
  no-store` stamped on every response by `ChildGuard`. A video lesson's
  mp4 can be tens of MB — some browsers (notably Safari, the likely
  platform for a household iPad) refuse to play a `<video>` whose server
  won't answer a range request at all, and even where it does play,
  seeking won't work and every view re-reads/re-hashes the full file.
  Before relying on this for the actual family trial: play one real
  lesson's video on the real target device first. If it doesn't play or
  seek, the fix is a range-aware `FileResponse`-style handler for the
  stored path, scoped to this one route — not attempted here, since it's
  a change to existing child-app serving behavior well outside this
  feature's 8-task scope, not a one-line addition.
