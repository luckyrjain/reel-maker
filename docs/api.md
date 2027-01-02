# API Reference

All endpoints are prefixed with `/api` (7 routers: `reels`, `jobs`, `cuts`, `cut_media`, `credentials`, `insights`, `learning` — mounted in `api/main.py`). The browser receives HTML fragments (Jinja2 templates via HTMX) for every endpoint except `GET /api/jobs/{job_id}`, which is the one JSON endpoint in the app. `GET /` (not prefixed) serves the context-entry form.

**Login:** every path, including `/static` and `/docs`, needs HTTP Basic with `APP_PASSWORD` (any username). `401` = missing or wrong login, `403` = a state-changing request from another site, `503` = `APP_PASSWORD` not set. Exceptions: `GET /api/credentials/{provider}/callback` (guarded by its one-time `state`) and `GET /api/cuts/{cut_id}/video` with a valid `expires` + `signature`. See `api/auth.py`.

---

## Reels

### `POST /api/reels`

Create a reel (+ one `Cut` per selected platform) and enqueue **context enrichment** (which in turn enqueues guide generation). Accepts `multipart/form-data`.

**Form fields:**

| Field | Type | Required | Default | Description |
|---|---|---|---|---|
| `context` | string | yes | — | Topic/prompt for the reel. Invisible Unicode tag characters (U+E0000-E007F) are removed before saving (the England/Scotland/Wales flag emoji excepted) |
| `niche` | string | no | `null` | Content category. When empty, it is read off the text: football or general. Tag characters are removed as for `context` |
| `voiceover_mode` | string | no | `voiceover` | `voiceover` \| `music_only` \| `silent`; any other value is silently dropped to `voiceover` (same policy as `tts_voice`) |
| `target_length_s` | float | no | `45.0` | Target video length in seconds (30/45/60/75/90) |
| `generation_path` | string | no | `auto` | `auto` \| `structured` ("I wrote a script": its words are used as they are, nothing is added or replaced) \| `standard` — see guide generation paths in `docs/architecture.md` |
| `platforms` | list of strings (repeated form field) | no | `["youtube_shorts", "instagram_reels"]` | One `Cut` is created per valid value in `CutPlatform` (`youtube_shorts`, `instagram_reels`, `tiktok`). Unrecognized values are silently dropped rather than causing a 422; if nothing valid remains, the default two-platform set is used. |
| `tts_voice` | string | no | `null` | Must be one of `engine/render/tts.py::CURATED_EDGE_VOICES`; any other value (including a stale/typo'd one) is silently dropped to `null` (`EDGE_VOICE`, else the provider default) rather than a 422 |
| `text_color` | string | no | `null` | Must be one of `engine/render/compositor.py::CURATED_TEXT_COLORS`; same silent-drop policy as `tts_voice` — this one is also a security-relevant validation, not just UX (see `docs/architecture.md`) |

**Response:** `text/html` — `fragments/pipeline_status.html` fragment polling `GET /api/reels/{reel_id}/active-job-fragment` every 2 s.

**Errors:**
- `422` — `context` is missing, or is empty once invisible tag characters are removed (a whitespace-only context is accepted)
- `503` — the job could not be queued (broker unreachable); the reel and job are rolled back to `failed` so it can be retried at once

---

### `POST /api/reels/estimate`

Pre-generation cost/time estimate for the create-reel form, sourced from real `StageEvent` history on the resolved generation path (not a guessed token count). Accepts `multipart/form-data`. Called via htmx as the operator fills in the form — not part of the create flow itself.

**Form fields:**

| Field | Type | Required | Default |
|---|---|---|---|
| `context` | string | no | `""` |
| `generation_path` | string | no | `auto` |

The context is cleaned of invisible Unicode tag characters first, exactly as `POST /api/reels` does, so the reported path is the one the stored context takes.

**Response:** `text/html` — `fragments/cost_estimate.html`. Reports "no history yet" rather than fabricating a number when there's no matching history.

---

### `GET /api/reels`

Paginated reel list.

**Query params:** `page` (default `1`, clamped to ≥ 1; page size is 50, `REEL_LIST_PAGE_SIZE`), `status` (a `ReelStatus` name — an unrecognized value is dropped and the full list is shown, the same "drop, don't 422" policy as `tts_voice`, so a stale bookmark shows the list rather than an error)

**Response:** `text/html` — `reels_list.html`. Status badges, per-cut platform badges (the badge text is the platform and its colour the cut status, with the status repeated in a `.visually-hidden` span), and two computed columns per reel: **Quality** (the latest job's `quality_score`, shown out of 100) and **Views** (max across the reel's cuts). The count in the heading and the pagination links both follow the active filter.

---

### `POST /api/reels/{reel_id}/regenerate`

Run enrichment and generation again for a `failed` reel, reusing its stored context and the `generation_path` the original run asked for. `REEL_TRANSITIONS` has allowed `failed → draft` all along and no endpoint ever used it, so the most expensive and most failure-prone stage in the app was the one with no retry: a transient 429 from the model host meant going back to the form and re-pasting the whole context.

**Response:** `text/html` — `fragments/pipeline_status.html`, which polls from there.

**Errors:**
- `404` — reel not found
- `409` — the reel is not `failed`
- `503` — the job could not be queued (see `api/enqueue.py`)

---

### `GET /api/reels/{reel_id}/active-job-fragment`

HTMX polling endpoint. Returns the currently active job (status `pending` or `running`) for the reel, falling back to the most recently created job when none are active. Used to track seamlessly through the enrich → generate job chain without a URL change.

**Response:** `text/html` — `fragments/pipeline_status.html`

**Errors:**
- `404` — reel not found, or the reel has no jobs at all

---

### `GET /api/reels/{reel_id}`

Render the full reel detail page: beat-by-beat production guide, hashtags, render/approve/publish controls for each cut, and a pipeline cost/latency/quality panel aggregated from `StageEvent`/`Job` rows.

The route precomputes, per cut: the live in-flight render/publish `Job` (so a fresh page load embeds the real self-polling status fragment instead of a static "refresh to update" message for a cut already `rendering`/`publishing`), and the most recently failed `Job` (so a `"failed"` cut or reel shows the real `job.error` instead of a generic message). It also resolves the reel's own in-flight enrich/generate `Job` (`active_job_for_reel()`), so a reel that is still being prepared shows live progress rather than a frozen page whose every cut reads "Generate a guide first" — about the guide being written right then.

**Response:** `text/html` — `reel.html`

**Errors:**
- `404` — reel not found

---

## Jobs

### `GET /api/jobs/{job_id}`

Fetch job status as JSON — the only JSON endpoint in the app.

**Response:** `application/json`

```json
{
  "id": 42,
  "status": "running",
  "progress": 70,
  "error": null
}
```

**Status values:** `pending` | `running` | `done` | `failed`

**`error` field:** `null` on success; human-readable error string (truncated to 2000 chars, sanitized) on failure.

Quality score and context score on success are in `job.meta.quality_score` and `job.meta.context_score` respectively (not part of this JSON shape — read via the ORM/DB directly, or see them surfaced as "quality score NN/100 · context score NN/100" in the HTML `pipeline_status.html` fragment).

**Errors:**
- `404` — job not found

---

## Cuts

Most `/cuts/{cut_id}/*` routes are defined in `api/routers/cuts.py`; the 3 `GET` file-streaming routes (`video`, `subtitles`, `thumbnail/{index}`) live in `api/routers/cut_media.py` — split out as candidate 2 of the `improve-codebase-architecture` review (see `docs/specs/2026-09-cut-media-router-split-module-design.md`), both mounted under the same `/api` prefix so the URL paths below are unaffected. Row-mutating routes (`render`, `PATCH`, `approve`, `publish`, `thumbnail`, `hook-variant`) take the cut row `SELECT ... FOR UPDATE` so a double-click or two concurrent actions on the same cut serialize instead of both passing the same status guard.

### `POST /api/cuts/{cut_id}/render`

Transition a cut to `rendering` and enqueue `render_cut`.

**Valid from statuses:** `draft`, `in_review` (re-render), `failed` (auto-resets to `draft` first) — except a cut that already has a `platform_post_id`, which is refused outright (re-rendering a posted cut would point it at stale assets while a later "finalize" publish never re-uploads).

**Response:** `text/html` — `fragments/render_status.html` with an HTMX polling trigger.

**Errors:**
- `404` — cut not found
- `422` — cut has no guide yet
- `409` — cut is already `rendering`, is in a non-renderable status, or is already posted (`platform_post_id` set)
- `503` — the job could not be queued (broker unreachable); the job and cut are rolled back so it can be retried at once

---

### `GET /api/cuts/{cut_id}/render-status`

HTMX polling endpoint for render progress.

**Query params:** `job_id` (required)

**Response:** `text/html` — `fragments/render_status.html`, which swaps itself into `#render-section-{cut_id}` and polls itself until the job is `done` or `failed`. The fragment carries `aria-busy` while in flight; the live region is on the stable `#render-section-{cut_id}` wrapper in `cut_card.html`, not on the fragment, which its own first swap would destroy.

When `done`, the fragment shows the `<video>`, "Re-render" and "Approve" — and fires one `hx-get` at `GET /api/cuts/{cut_id}/card` to replace the whole card. Everything the review stage offers (the caption field, hashtags, the editable beat table, the hook-variant buttons, the thumbnail picker) lives OUTSIDE this fragment's hole, so without that the operator saw a finished video inside a card that was still read-only and pre-render.

**Errors:**
- `404` — job or cut not found

---

### `GET /api/cuts/{cut_id}/card`

The whole cut card, for a fragment that has outgrown the hole it was swapped into (see `render-status` above). A pure read — no lock, no state change.

**Response:** `text/html` — `fragments/cut_card.html`, with `active_job` and `failed_job` resolved the same way `reel_detail()` resolves them.

**Errors:**
- `404` — cut not found

---

### `PATCH /api/cuts/{cut_id}`

Edit a cut's guide beats, caption, and hashtags. Allowed while the cut is `draft`, `in_review` or `failed` and was never posted, so that a beat that cannot be rendered can be repaired. A beat's length is kept between 1 and 30 s. Accepts `multipart/form-data`.

| Field | Type | Description |
|---|---|---|
| `caption` | string | Replacement caption (only applied if non-empty after `.strip()`) |
| `hashtags_raw` | string | Comma-separated hashtag list (no `#`; only applied if non-empty) |
| `beat_{i}_duration_s` | float | Duration override for beat `i`, seconds |
| `beat_{i}_visual_direction` | string | New stock-footage/photo search query for beat `i` |
| `beat_{i}_vo_script` | string | New voiceover script for beat `i` |
| `beat_{i}_on_screen_text` | string | Newline-separated text overlay lines for beat `i` (capped at 5, blanks stripped — not deduped) |

`i` is zero-indexed. Any subset of fields can be submitted — omitted fields keep existing values. Each beat field is only **written** when its normalized value genuinely differs from what's already stored (both sides normalized identically — CRLF/strip for `vo_script`, strip for `visual_direction`, strip-blanks+cap-5 for `on_screen_text`, plain compare for `duration_s`) via `engine/generation/guide_edit.py::set_beat_field()` — a full-form resubmit that touched nothing leaves `cut.guide` byte-for-byte unchanged, which matters because `Cut.rendered_guide_fingerprint`'s publish-time staleness comparison would otherwise be spuriously tripped by a pure caption-only save. The body is read **before** the row lock is taken, so a slow client never holds the lock (and a pool connection) while its request trickles in.

**Response:** `text/html` — `fragments/cut_card.html` replacing the whole cut card.

**Errors:**
- `404` — cut not found
- `409` — cut is not `draft`, `in_review` or `failed`, or it was already posted

---

### `POST /api/cuts/{cut_id}/approve`

Transition a cut from `in_review` to `approved`.

**Response:** `text/html` — `fragments/cut_card.html` with updated status.

**Errors:**
- `404` — cut not found
- `409` — cut is not in `in_review` status

---

### `POST /api/cuts/{cut_id}/unapprove`

Back to `in_review`, so an approved cut can be edited again. Approving used to be a one-way door — `CUT_TRANSITIONS` had no edge back and nothing tried — so a caption typo noticed one click too late left the operator publishing a cut they knew was wrong or abandoning it.

**Response:** `text/html` — the re-rendered `fragments/cut_card.html`.

**Errors:**
- `404` — cut not found
- `409` — not `approved`, or `platform_post_id` is already set (past a live post, editing does not correct it — it produces a different video from the one that is published)

---

### `POST /api/cuts/{cut_id}/copy-guide`

Copy this cut's guide, caption and hashtags onto the reel's other cuts. A default reel has one cut per platform and their guides start byte-identical, so one voiceover typo meant the same edit two or three times by hand — and an operator who fixed only the first shipped platforms that disagree with each other.

Only overwrites a sibling still in `draft` or `in_review`; an approved, publishing or published cut is skipped rather than rewritten underneath the operator. `guide["platform"]` is kept per cut. Each sibling's own `rendered_guide_fingerprint` still decides whether its video went stale.

**Response:** `text/html` — the re-rendered `fragments/cut_card.html` for the source cut.

**Errors:**
- `404` — cut not found
- `409` — the source cut is not `in_review`, or has no guide

---

### `POST /api/cuts/{cut_id}/publish`

Transition a cut to `publishing` and enqueue `publish_cut`. The three publish-time gates (`assert_safe_to_publish`, `assert_video_matches_pins`, `assert_video_matches_guide` — see `docs/architecture.md`) run inside the task itself. This route asks the first question too: with a picture that may not be posted it answers `409` and the cut keeps its status.

**Valid from statuses:** `approved`, `scheduled`, `failed` (auto-resets to `approved` first — a publish failure doesn't need a re-render, unlike a render failure).

**Requires `approved_at`.** Nothing is published unapproved, and `status` cannot carry that on its own: `failed` is reached both by a failed publish (the cut *was* approved) and by a failed re-render (it may never have been) while still pointing at the previous render's video. The `failed → approved` shortcut is gated on a real approval existing, and a second check covers any state reached another way; `publish_cut` checks again before any credential lookup or upload. See `docs/known-limitations.md`'s invariant section.

If the cut already has a `platform_post_id` (a previous run posted it but didn't finish recording that — reaped, or shut down before the done-stamp), the task finalizes without uploading again, and none of the three gates run on that branch.

**Response:** `text/html` — `fragments/publish_status.html` with an HTMX polling trigger.

**Errors:**
- `404` — cut not found
- `422` — cut has no rendered video
- `409` — the cut has no `approved_at` (never approved, or the approval was withdrawn by an edit or a re-render); cut is already `publishing`, or is in a non-publishable status
- `503` — the job could not be queued (broker unreachable); the job and cut are rolled back so it can be retried at once

---

### `GET /api/cuts/{cut_id}/publish-status`

HTMX polling endpoint for publish progress.

**Query params:** `job_id` (required)

**Response:** `text/html` — `fragments/publish_status.html`. Polling stops when status is `done` or `failed`.

**Errors:**
- `404` — job or cut not found

---

### `GET /api/cuts/{cut_id}/video`

Stream the rendered MP4 file.

**Response:** `video/mp4` — `FileResponse` with `Content-Disposition: attachment`, filename `reel_{reel_id}_{platform}.mp4`.

**Errors:**
- `404` — cut not found or not yet rendered
- `403` — resolved path falls outside `VIDEO_STORE_DIR`

---

### `GET /api/cuts/{cut_id}/subtitles`

Stream the SRT caption file `composite_cut()` writes alongside the MP4 (word-level Whisper transcription, or the proportional vo_script-sentence-split fallback when Whisper isn't installed). Same path-traversal guard as the video and thumbnail streams.

**Response:** `application/x-subrip` — `FileResponse` with `Content-Disposition: attachment`, filename `reel_{reel_id}_{platform}.srt`.

**Errors:**
- `404` — cut not found or `subtitle_path` unset (not yet rendered under this feature, or the render had nothing captionable — e.g. silent `voiceover_mode`)
- `403` — resolved path falls outside `VIDEO_STORE_DIR`

---

### `GET /api/cuts/{cut_id}/captions.vtt`

The same captions as `/subtitles`, converted to WebVTT, for the `<track>` on the review page. A `<track>` renders WebVTT and nothing else: handed the `.srt` the render actually writes, a browser shows no captions and says nothing about why. The `.srt` stays the download — it is what an editor and both publish targets want.

**Response:** `text/vtt; charset=utf-8`

**Errors:**
- `404` — cut not found, or `subtitle_path` unset
- `403` — the stored path resolves outside `VIDEO_STORE_DIR`

---

### `POST /api/cuts/{cut_id}/clips`

The clips of every scene, before the render (`fragments/clips.html`). Looks clips up on Pexels for scenes that have none,
for about 4 seconds, and stores them in the guide; the fragment asks again until all scenes are done. A cut whose video
is up to date is only shown, never changed.

**Errors:** `404` no such cut or no guide · `409` the cut is not in `draft`, `in_review` or `failed`, or is posted

### `POST /api/cuts/{cut_id}/scenes/{position}/clips`

Form field `clip`: the id of a clip that the scene shows; the next one of the search takes its place. Without it: clips
from the top of the search, instead of a photo or after all were turned down. Cancels an earlier approval. Returns
`fragments/clip_scene.html`.

**Errors:** `404` no such scene · `409` not editable, changed meanwhile, or Pexels gave nothing (the text says which)

### `GET /api/cuts/{cut_id}/clips/{asset_id}`

A downloaded clip or photo that the cut uses. `404` not this cut's, or the file is gone · `403` outside `ASSET_STORE_DIR`

---

### `GET /api/cuts/{cut_id}/thumbnail/{index}`

Stream one of the render's sampled thumbnail candidate frames.

**Path params:** `index` — 0-based index into `cut.thumbnail_candidates`

**Response:** `image/jpeg`

**Errors:**
- `404` — cut not found, no thumbnail candidates, or `index` out of range
- `403` — resolved path falls outside `VIDEO_STORE_DIR`

---

### `POST /api/cuts/{cut_id}/thumbnail`

Choose one of the sampled thumbnail candidates as `cut.thumbnail_path`. Only allowed when the cut is `in_review`. Accepts `multipart/form-data`.

| Field | Type | Description |
|---|---|---|
| `index` | integer | 0-based index into `cut.thumbnail_candidates` |

**Response:** `text/html` — `fragments/cut_card.html`.

**Errors:**
- `404` — cut not found
- `409` — cut is not `in_review`
- `422` — `index` is not an integer, or out of range / no candidates exist

---

### `POST /api/cuts/{cut_id}/hook-variant`

Swap the hook beat's (`beats[0]`) `vo_script` for one of the generated alternates, re-deriving `on_screen_text` as a side effect. Only allowed when the cut is `in_review`. Accepts `multipart/form-data`.

| Field | Type | Description |
|---|---|---|
| `index` | integer | 0-based index into `cut.hook_variants` |

**Response:** `text/html` — `fragments/cut_card.html`.

**Errors:**
- `404` — cut not found
- `409` — cut is not `in_review`
- `422` — `index` is not an integer, out of range / no variants exist, or the cut's guide has no beats / beat 0 isn't a `"hook"` beat

---

## Credentials

All routes in `api/routers/credentials.py`. `provider` is always one of `SUPPORTED_PROVIDERS = ("youtube", "instagram")` — any other value 404s before anything else runs.

### `GET /api/credentials`

Connected-accounts page — connect/disconnect UI per provider. TikTok is shown as not-yet-available (no route exists for it; `TikTokPublisher` itself raises `NotImplementedError`).

**Response:** `text/html` — `credentials.html`

---

### `GET /api/credentials/{provider}/authorize`

Redirects the browser into the provider's OAuth2 consent screen, with a fresh CSRF `state` value (`api/oauth.py::new_state()`, process-local, single-operator tool).

**Response:** `302` redirect to the provider's authorization URL.

**Errors:**
- `404` — unknown provider
- `422` — that provider's OAuth client id/secret isn't configured in `.env`

---

### `GET /api/credentials/{provider}/callback`

OAuth2 callback. Exchanges the authorization code for tokens; for Instagram, additionally swaps to a long-lived token and discovers the connected Facebook Page's IG Business Account + Page access token (publishing rides on the Page token, not the user token). Upserts one `Credential` row per provider (encrypted at rest).

**Query params:** `code`, `state` (both required unless `error` is present), `error` (set by the provider on a denied consent)

**Response:** `303` redirect to `/api/credentials` on success.

**Errors:**
- `404` — unknown provider
- `400` — the provider returned `error`; missing `code`/`state`; `state` doesn't match what `authorize` issued (invalid or expired CSRF state)
- `502` — token exchange, long-lived-token exchange, or account discovery with the provider failed; or the provider returned no access token

---

### `POST /api/credentials/{provider}/disconnect`

Deletes the stored `Credential` row for that provider, if any.

**Response:** `303` redirect to `/api/credentials`.

**Errors:**
- `404` — unknown provider

---

## Insights

All routes in `api/routers/insights.py`.

### `GET /api/insights`

Quality↔engagement correlation (Pearson `r` + sample size, always shown together with a restriction-of-range caveat — never `r` alone; refuses to compute below `MIN_SAMPLE=5` reels or on zero variance in either series) + a top/bottom-3 performer table (or one combined list when fewer than `2 × k` (6) reels have both a quality score and views — hook line sourced from the max-views cut) + the `PerformanceNote` list/form.

**Response:** `text/html` — `insights.html`

---

### `POST /api/insights/notes`

Create a new, active `PerformanceNote`. Accepts `multipart/form-data`.

| Field | Type | Description |
|---|---|---|
| `text` | string | Required; a blank/whitespace-only value is silently ignored (no row created, no error). Invisible Unicode tag characters (U+E0000-E007F) are removed before saving -- the England/Scotland/Wales flag emoji excepted -- so a value that is only hidden text is also ignored |

**Response:** `text/html` — `fragments/performance_notes.html` (the full current list).

---

### `POST /api/insights/notes/{note_id}/toggle`

Flip a note's `active` flag — active notes are seeded into `generate_guide`'s standard-LLM-path `prior_feedback`; inactive ones are excluded without being deleted.

**Response:** `text/html` — `fragments/performance_notes.html`

**Errors:**
- `404` — note not found

---

### `DELETE /api/insights/notes/{note_id}`

Hard-delete a note (no soft-delete/undo).

**Response:** `text/html` — `fragments/performance_notes.html`. A missing `note_id` is a silent no-op (not a 404) — the response still reflects the current list either way.

---

## UI routes (not prefixed with `/api`)

### `GET /`

Context-entry form page (`index.html`) — niche/platform/voiceover/target-length/generation-path selects, plus the curated TTS-voice and text-color pickers, and a live cost/time estimate wired to `POST /api/reels/estimate`.

---

## Status badge CSS classes

The HTML fragments use `.badge-{status}` classes (`ui/static/main.css`) for color coding, covering both `Job` and `Reel`/`Cut` status enums. The **class** keys off the raw enum value; the **text** does not — it goes through the `status_label` filter (`api/templating.py`), so the page reads "Needs review" where the class is `badge-in_review`. Colour is never the only carrier: `reels_list.html`'s per-cut badge prints the platform and colours itself by the cut's status, so the status is repeated in a `.visually-hidden` span.

| Status | Class | Color |
|---|---|---|
| `pending` | `badge-pending` | Grey |
| `running` | `badge-running` | Amber |
| `done` | `badge-done` | Green |
| `failed` | `badge-failed` | Red |
| (quality-score warning) | `badge-warn` | Yellow, `cursor: help` |
| `draft` | `badge-draft` | Grey |
| `enriching` | `badge-enriching` | Amber |
| `generating` | `badge-generating` | Amber |
| `guide_ready` | `badge-guide_ready` | Blue |
| `rendering` | `badge-rendering` | Amber |
| `in_review` | `badge-in_review` | Blue |
| `approved` | `badge-approved` | Green |
| `scheduled` | `badge-scheduled` | Purple |
| `publishing` | `badge-publishing` | Amber |
| `published` | `badge-published` | Green |

---

## Error handling

- LLM validation errors and quality evaluation failures are caught in `generate_guide` and stored in `jobs.error` (truncated to 2000 chars, NUL bytes stripped, lone surrogates replaced, SQLAlchemy `[parameters: …]` redacted)
- Quality failures include the final score and per-axis issues: `"Guide quality score 42/100 after 3 attempts — Issues: Script coverage 20% …"`
- Render and publish exceptions are caught by their respective tasks and stored the same way
- The render/publish status fragment displays `job.error` when status is `failed`; a fresh page load of the reel/cut (not just the tab that triggered the job) also shows it, via `latest_failed_job_for_cut()`/`latest_failed_job_for_reel()`
- HTTP 4xx/5xx responses from Pexels, Wikipedia, HuggingFace, Edge TTS, the LLM, or a publish platform's API surface as job failures (not HTTP errors to the browser) — except OAuth connect/callback errors in `credentials.py`, which do return real HTTP error codes directly, since that flow is itself a synchronous request/response, not a background job
- Transient failures (connection errors, timeouts, HTTP 429/5xx) are retried twice with 30 s/60 s backoff before the job is failed (`generate_guide` and `render_cut` only — `enrich_context` and `publish_cut` never retry automatically: an enrichment retry re-runs a paid call for no gain, and a publish retry after an accepted upload could post twice). During backoff the job sits at `pending` with `error` set to `"transient failure, retry N: ..."`; the message is cleared if a later attempt succeeds
- Wikimedia CDN 429 rate-limits are handled silently (retry + fallback) and never fail the job; the beat falls through the asset chain instead
- A router whose `.delay()` call itself raises (broker unreachable) fails the job immediately (`fail_unenqueued`, via the shared `api/enqueue.py::enqueue_job`) and returns `503` to the browser, rather than leaving a `pending` job for the reaper's much longer (240 min) staleness window to eventually catch
- **What a failed request renders depends on who asked.** `api/main.py` registers HTML handlers for `StarletteHTTPException` and `RequestValidationError`, so a plain page navigation that fails (clicking Connect with OAuth unconfigured, opening `/api/reels/9999`, an expired OAuth `state`) gets `error.html` — a real page with the nav, the status, and the reason — instead of the raw JSON body it used to dump with no heading and no way back. Two exceptions keep the JSON: a request carrying `HX-Request: true`, because `ui/static/htmx-errors.js` parses `detail` out of the body for its alert; and anything under `_JSON_PATHS` (`/api/jobs`, this app's one JSON endpoint). A test asserting on `resp.json()["detail"]` for a router route must therefore send that header — see `_HX` in `tests/test_cuts_publish_router.py`
- **htmx failures that are not responses at all.** `htmx-errors.js` handles `htmx:sendError` and `htmx:timeout` as well as `htmx:responseError`. Without the first two, a request that never reached the server (uvicorn restarting — routine here, since the Celery workers must be restarted for code changes anyway) made Save changes, Approve and Publish do nothing whatsoever: no alert, no DOM change, no way to tell "saved" from "never sent"

---

## Learning content

Parent screens for the learning module (`docs/specs/2026-12-learning-p0-build-spec.md`). A refused change re-renders the page with the reason and a `409` (`422` for a bad upload); an unknown code is `404`.

| Endpoint | Does |
|---|---|
| `GET /api/learning/lessons` | Lessons, and a form to make one |
| `POST /api/learning/lessons` | Make a lesson (`topic`, `kind` `S` or `T`, `brief`) in the background |
| `GET /api/learning/lessons/{skill}` | Everything of one lesson on one page; records that the parent opened each item |
| `POST /api/learning/lessons/{skill}/approve` | Approve and release what the page showed (`shown`, `name`, `checked_by` for a family topic, `first`). 409 if it changed since |
| `POST /api/learning/lessons/{skill}/change` | A new version with a `note`; not for a lesson in use |
| `POST /api/learning/lessons/{skill}/retry` | Start a failed or cut-off run again |
| `POST /api/learning/lessons/{skill}/more` | Make about ten new questions for a lesson in use. 409 when it cannot have more |
| `POST /api/learning/lessons/{skill}/stop` | Revoke a whole lesson in use, with its questions (`reason`). A corrected version can be made afterwards |
| `POST /api/learning/lessons/{skill}/skip` | Remove a lesson that is not in use, or only the new questions of one that is; a course goes on without it. Leads to the next one that waits |
| `POST /api/learning/studio` | Start (`on`, `stock` 5, 10, 20 or 50) or stop making the lessons of all courses in the background |
| `POST /api/learning/courses` | Add a course of the parent's own (`topic`, `brief`) |
| `POST /api/learning/courses/{id}/next` | "Make this next": this course comes before all others |
| `POST /api/learning/courses/{id}/active` | Leave a course out, or use it again (`on`) |
| `GET /api/learning/packages` | List packages with status and approvals |
| `POST /api/learning/packages` | Import a zip (`packages/*.json`, `media/*`), all or nothing |
| `POST /api/learning/packages/from-cut/{cut_id}` | Make a lesson and three questions from an approved or published reel |
| `GET /api/learning/packages/{code}` | Preview; also records that the parent opened it |
| `POST /api/learning/packages/{code}/approvals` | Parent approval (`name`, and for a family topic `checked_by`), then on to the next item to check |
| `POST /api/learning/packages/{code}/release` | Release; needs the parent's approval of this exact version, and a teacher's approval or an AI check. A family topic needs a teacher or someone who knows it instead |
| `POST /api/learning/releases` | Release every approved item (of two versions, the later one); lists the ones it could not |
| `GET /api/learning/ready` | What the app can check before the trial, and what it cannot |
| `POST /api/learning/packages/{code}/revoke` | Final (`reason`: `content_error`, `rights`, `other`) |
| `POST /api/learning/educator-approvals` | Record a teacher's reply for `codes`; it must quote the pack code or every item code. Revoked and already approved items are left out |
| `POST /api/learning/ai-checks` | Import an AI checker's report (`report`, JSON). Records `ai_check` for each item that passed and `ai_failed` for each that did not, lists the failures, and counts what was not new or not imported |
| `POST /api/learning/review-packs` | Download one self-contained HTML page for the teacher |
| `GET /api/learning/media/{sha256}` | Preview one media file; answers `Range` requests |
| `GET, POST /api/learning/children` | List children and devices, add a child (`alias`, `confirmed`) |
| `POST /api/learning/children/{id}/status` | `active` or `paused`; a paused child's devices stop working at once |
| `POST /api/learning/children/{id}/pairing-code` | Shows a one-use, 10-minute code; only its hash is stored |
| `POST /api/learning/children/{id}/age-band` | `in_band` true or false; false stops everything for the child and keeps the history |
| `GET /api/learning/children/{id}/progress` | Stages, counts, the answers behind them, and what comes next |
| `POST /api/learning/children/{id}/next` | Move one offered activity (`code`) to the front |
| `POST /api/learning/devices/{id}/revoke` | Disconnect a device |
| `GET /api/learning/children/{id}/export` | Download everything stored about one child, as JSON |
| `GET, POST /api/learning/children/{id}/delete` | Confirm and delete (`alias`, `spare_removed`): rows, backup key and local backup files |
| `GET, POST /api/learning/backups` | List backups and spare-key status; make a backup now |
| `POST /api/learning/children/{id}/backup-key` | Download the child's backup key, making it if there is none |
| `POST /api/learning/children/{id}/backup-key/saved` | The parent confirms that key `code` is stored |

## Child app

A separate process (`api/child_app.py`, port 8100), not part of the operator app and without its login. Every page except `/pair` needs a paired device's cookie (`401` with the pairing form otherwise; `403` with "Taking a break" when the device's child is paused or outside the age band). Unknown, revoked, not offered and another child's activities are all `404`. The routes are in section 12 of the build spec.

### The child's app

A separate application on port 8100 (`api/child_app.py`), reached only through the HTTPS proxy. Plain HTML forms, no JavaScript. The child always comes from the device's cookie, never from the request.

| Endpoint | Does |
|---|---|
| `GET /` | Leads to `/home` |
| `POST /pair` | Connect this device with a one-use `code` |
| `GET /home` | What comes next, and the pictures to choose |
| `POST /theme` | Choose the pictures (`theme`) |
| `GET /journal` | What the child practised, without scores or failures |
| `GET /again` | Finished lessons to watch again |
| `GET /activities/{code}` | One open lesson or question |
| `POST /activities/{code}/open` · `/finish` · `/hint` · `/answer` · `/skip` | What the child does with it. An answer carries `choice` and `key`; the same `key` is scored once |
| `GET /media/{sha256}` | A recording, picture or video of something that is open for this child; answers `Range` requests |

`GET /media/{sha256}` answers a single byte range (`206` with `Content-Range`, and `Accept-Ranges: bytes` on every response), because a lesson *is* a video: Safari asks for one range up front and gives up on a `200` carrying the whole file, so without it a multi-MB lesson would not play or seek at all. A range header no media element would send — several ranges, a unit that is not bytes, a reversed range, nonsense, or anything alongside an `If-Range` it cannot check — is answered with the whole file rather than a `416`, on the grounds that a child losing their lesson to a header they did not send is worse than an over-generous response. A range whose START is past the end is the one exception and does get a `416` with `Content-Range: bytes */len`: answering that with the whole file would have a player believe it received the part it asked for.

A lesson's media may include a `captions` part (WebVTT), which the player renders as a `<track>` inside the `<video>` it belongs to. The narration is baked into the video, so without it a deaf or hard-of-hearing child receives no lesson content at all; `engine/learning/from_cut.py` carries the source Cut's own `.srt` across, converted.

Those `404`s, plus a malformed form post (`422`) and a sitting that has gone cold (`LookupError("activity is not open")` once the 30-minute `SITTING_GAP` passes), all render the ONE `gone.html` page. They look the same on purpose — telling the child which of those it was would leak which activities exist — so the page's words cannot accuse the child of anything: a child called away for dinner and coming back used to be told the page was not here. A `403` for a paused child renders `break.html`. A `401` renders `pair.html`, which is also what a returning child sees when a device token expires, so its copy says the tablet needs a new code and that nothing they did is lost.
