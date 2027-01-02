# Architecture

## Overview

Reel Maker is a local-first, single-operator pipeline that turns a text prompt into platform-specific short-form video, carries it through review and editing, publishes it to YouTube/Instagram, and pulls engagement metrics back. The system is designed around a single architectural principle: **every slow operation runs as an async background job**. Nothing slow happens inside a request cycle.

```
┌──────────────────────────────────────────────────────────────────────┐
│                           Browser (HTMX)                             │
│  form submit ──► POST /api/reels                                     │
│  polls every 2s ◄── GET /api/reels/{id}/active-job-fragment          │
│  render button ──► POST /api/cuts/{id}/render                        │
│  polls every 3s ◄── GET /api/cuts/{id}/render-status                 │
│  approve ──► POST /api/cuts/{id}/approve                             │
│  publish button ──► POST /api/cuts/{id}/publish                      │
│  polls every 3s ◄── GET /api/cuts/{id}/publish-status                │
│  connect account ──► GET /api/credentials/{provider}/authorize       │
│  insights / notes ──► GET /api/insights, POST /api/insights/notes    │
└──────────────────────────┬─────────────────────────────────────────┘
                           │ HTTP
┌──────────────────────────▼─────────────────────────────────────────┐
│                      FastAPI (api/)                                 │
│  Routers: reels · jobs · cuts · cut_media · credentials · insights · │
│           learning (the parent's pages of the kids learning app)    │
│  Returns HTML fragments (Jinja2) — only GET /api/jobs/{id} is JSON  │
└────────────┬────────────────────────┬────────────────────────────────┘
             │ SQLAlchemy             │ Celery .delay()
┌────────────▼──────────┐  ┌──────────▼────────────────────────────────┐
│   PostgreSQL           │  │   Redis (broker + backend)                │
│   reels, cuts,         │◄─┤   visibility_timeout = 7200 s             │
│   cut_metric_snapshots,│  └──────────┬────────────────────────────────┘
│   assets, cut_assets,  │             │ task execution
│   jobs, stage_events,  │  ┌──────────▼────────────────────────────────┐
│   credentials,         │  │   Celery Worker (worker/)                  │
│   performance_notes,   │  │   enrich_context      [generation Q]       │
│   kls_* (learning)     │  │   make_lesson         [learning Q]         │
│                        │  │   keep_lessons_coming [learning Q, beat]   │
└────────────────────────┘  │   generate_guide      [generation Q]       │
                             │   render_cut          [rendering Q]        │
                             │   publish_cut         [generation Q]       │
                             │   pull_publish_metrics[generation Q, beat] │
                             │   reap_stuck_jobs     [generation Q, beat] │
                             └──┬────────────────┬───────────────────────┘
                                │                │
             ┌──────────────────▼──┐   ┌─────────▼───────────────────────────┐
             │  engine/            │   │  External services                   │
             │  generation/        │   │  Ollama / NVIDIA NIM (LLM, 2 tiers)  │
             │  render/            │   │  Pexels API (stock footage)          │
             │  publish/           │   │  Wikipedia REST (player photos)      │
             │  analytics/         │   │  HuggingFace (LTX-Video / FLUX)      │
             │  observability.py   │   │  Edge TTS / Kokoro (narration)       │
             └──────────────────────┘   │  Whisper (optional, word timing)     │
                                         │  YouTube Data API / Instagram Graph  │
                                         └───────────────────────────────────────┘
```

The child's app is a second, separate application and is not in this diagram: see "Kids learning app" below.

---

## Request / response pattern

The browser never fetches JSON for its own rendering. Every route except `GET /api/jobs/{id}` returns an HTML fragment (Jinja2 templates); HTMX swaps these into the DOM. This is deliberate and load-bearing — see CLAUDE.md's Key Conventions, "Routers return HTML, not JSON."

**Generation flow:**
1. Form `POST /api/reels` (multipart form data — `context`, `niche`, `voiceover_mode`, `target_length_s`, `generation_path`, `platforms[]`, `tts_voice`, `text_color`)
2. API creates `Reel` + one `Cut` per selected platform + a `Job(type=enrich)` row, transitions the reel to `enriching`, enqueues `enrich_context`, returns `fragments/pipeline_status.html`
3. Fragment polls `GET /api/reels/{id}/active-job-fragment` every 2 s — always returns the currently active job (enrich or generate), so the UI tracks seamlessly through both phases
4. `enrich_context`: scores context (5-axis rule scorer, 0–100); if score < 60 and the script isn't structured, calls the enrichment LLM; stores the result in `reel.enriched_context`; creates + enqueues a `Job(type=generate)`
5. `generate_guide` picks up with `effective_context = reel.enriched_context or reel.context`
6. When the generate job is `done`, the fragment shows "Guide ready · quality score NN/100 · context score NN/100 →"; when `failed`, it shows `job.error`

**Render flow:**
1. Button `POST /api/cuts/{id}/render`
2. API transitions the cut, creates a `Job`, enqueues `render_cut`, returns `fragments/render_status.html`
3. Fragment polls `GET /api/cuts/{id}/render-status?job_id={id}` every 3 s
4. When done, shows the `<video>` player, a thumbnail-candidate picker, a hook-variant picker, the "Download captions (.srt)" link (when `subtitle_path` is set), and **Approve** / **Re-render** buttons

**Review & edit flow:**
1. Cut is `in_review` (or `draft`/`failed`, so that a beat that cannot be rendered can be repaired) — the cut card renders as an editable form
2. Operator edits beat fields (duration, visual direction, VO script, on-screen text), caption, hashtags, picks a thumbnail candidate, or swaps in a hook variant
3. `PATCH /api/cuts/{id}` updates `cut.guide`/`caption`/`hashtags` — writes a beat field only when its normalized value actually changed (`engine/generation/guide_edit.py::set_beat_field()`), so an untouched resubmit never spuriously dirties `cut.guide`/its fingerprint
4. Re-render: `resolve_or_reuse()` only re-resolves beats whose `visual_direction` fingerprint changed; others reuse pinned assets
5. Approve: `POST /api/cuts/{id}/approve` transitions the cut to `approved`

**Publish flow:**
1. Button `POST /api/cuts/{id}/publish` (from `approved`, `scheduled`, or `failed`) — creates a `Job(type=publish)`, transitions the cut to `publishing`, enqueues `publish_cut`, returns `fragments/publish_status.html`
2. Fragment polls `GET /api/cuts/{id}/publish-status?job_id={id}` every 3 s
3. `publish_cut` runs three gates in order before any network call: `assert_safe_to_publish()` (every bound asset's `Asset.safe_to_publish`), `assert_video_matches_pins()` (the rendered video's asset pins vs. current `CutAsset` pins), `assert_video_matches_guide()` (the rendered video's guide content vs. current `cut.guide`) — then builds the caption via `build_published_caption()` (appends Wikipedia attribution), dispatches to `engine/publish/registry.py::get_publisher(platform)`, and commits `platform_post_id` the moment the upload is live so a later retry finalizes instead of re-uploading
4. A YouTube publish also makes one best-effort `captions.insert` call with the cut's `.srt` file if `subtitle_path` is set — never fails the publish

**Credentials flow:**
1. `GET /api/credentials` shows connect/disconnect state per provider (`youtube`, `instagram`; `tiktok` shown as not-yet-available)
2. `GET /api/credentials/{provider}/authorize` redirects into that provider's OAuth2 consent screen
3. `GET /api/credentials/{provider}/callback` exchanges the code, discovers the right account (for Instagram: swaps to a long-lived token, then discovers the connected Facebook Page's IG Business Account and its Page access token), stores the (encrypted) token, redirects back to `/api/credentials`
4. Every 6 hours, Celery beat's `pull_publish_metrics` pulls views/likes/comments for every `published` cut whose platform has a `MetricsFetcher`, forward-filling `Cut.views`/`likes`/`comments`/`metrics_updated_at` and appending a raw snapshot row to `cut_metric_snapshots`

**Insights flow:**
1. `GET /api/insights` shows a Pearson correlation between quality score and views (refusing to compute below 5 reels or on zero variance), a top/bottom-3 performer table, and the `PerformanceNote` list/form
2. `POST /api/insights/notes` / `POST /api/insights/notes/{id}/toggle` / `DELETE /api/insights/notes/{id}` all return the same `fragments/performance_notes.html` partial for an htmx swap
3. Every *active* note is seeded into `generate_guide`'s standard-LLM-path `prior_feedback` from attempt 1 onward (structured path never sees it — it never calls `build_messages()`)

---

## Module breakdown

### `api/`

| File | Responsibility |
|---|---|
| `main.py` | FastAPI app factory; mounts static files, Jinja2 templates, all 7 routers; `lifespan` hook starts `_watch_models()`, a daemon thread that runs `validate_configured_models()` once and then checks for missing models every hour (every minute while one is missing), so a slow AI service never holds up startup; the `StarletteHTTPException`/`RequestValidationError` handlers that render `error.html` for a plain page navigation while leaving JSON to htmx and to `/api/jobs` |
| `config.py` | `pydantic-settings` `Settings` — LLM/NVIDIA/HuggingFace/Pexels keys, `credentials_key`, OAuth client id/secret pairs, `public_base_url`, `music_library_dir`, `max_paid_llm_calls_per_reel`, `evaluator_axis_weight_multipliers` (dict, the first dict-typed setting) |
| `crypto.py` | Fernet `seal()`/`open_()` + `Encrypted` SQLAlchemy TypeDecorator for encrypted columns (`Credential.token_blob`/`refresh_token_blob`, both `deferred()` so a stale key fails only where a token is read); fails loud on a removed key (Phase 8a) |
| `display.py` | `safe_text()` — display-time cleaning of DB free text (controls, lone surrogates, bidi overrides; whitespace controls collapsed, outer whitespace trimmed); registered in `templating.py`, so it is available on every page rather than only the insights one; stored values are never rewritten (Phase 8b) |
| `db.py` | SQLAlchemy engine (`pool_pre_ping=True`, `hide_parameters=True`), `SessionLocal`, `get_db()` FastAPI dependency |
| `enqueue.py` | `enqueue_job(db, job, task, *, what)` — the one router-side add → commit → `task.delay` → unwind-on-failure (`fail_unenqueued` + 503) sequence, used by `create_reel`, `trigger_render`, `trigger_publish` |
| `models.py` | All ORM models and status enums — `Reel`, `Cut`, `CutMetricSnapshot`, `Asset`, `CutAsset`, `Job`, `StageEvent`, `PerformanceNote`, `Credential`, and the `Learning…` models (tables `kls_*`) |
| `oauth.py` | Generic OAuth2 authorization-code flow; `YouTubeOAuth`, `InstagramOAuth`; `new_state()`/`consume_state()` (process-local CSRF state); token and discovery calls go through `platform_http` |
| `platform_http.py` | `get`/`post`/`put` over `httpx` — the one place platform API calls go through (Phase 8i): default timeout 30 s (300 s for the video PUT), `raise_for_status` always, `bearer=` builds `Authorization: Bearer`, an enforced secret-in-URL guard (secret-named query keys, URL userinfo, unparseable URL/params raise `ValueError` before the request), header/bearer/timeout validation, and an allowlisted `server_supplied_url` for the YouTube upload session URL. Imports nothing from `api`/`engine`/`worker` |
| `schemas.py` | `JobResponse` — the one JSON endpoint's response shape |
| `templating.py` | The one `Jinja2Templates` for the operator UI and its filters. Each router used to build its own, so a filter registered in one was invisible to the others. Holds the status/platform/beat-type/voiceover label maps: a database enum value (`in_review`, `guide_ready`, `music_only`, `youtube_shorts`) is an identifier, not language, and was the operator's main status signal on every page |
| `state.py` | `REEL_TRANSITIONS`, `CUT_TRANSITIONS` dicts + `transition()` guard; `JOB_IN_FLIGHT` — the owner state each job type rolls back to `failed` |
| `routers/reels.py` | `POST /api/reels`, `POST /api/reels/estimate`, `GET /api/reels`, `GET /api/reels/{id}/active-job-fragment`, `GET /api/reels/{id}` (pipeline cost/latency/quality panel; embeds live render/publish status and failure reasons per cut) |
| `routers/jobs.py` | `GET /api/jobs/{id}` (JSON) — the only JSON endpoint |
| `routers/cuts.py` | Render/PATCH/approve/publish/render-status/publish-status, thumbnail-pick and hook-variant-swap endpoints (both share `_cut_card()` with the lifecycle routes — see Key conventions) |
| `routers/clips.py` | The clips of each scene on the cut card: show them, and change one |
| `routers/cut_media.py` | Video/subtitle/captions.vtt/thumbnail file streams (`GET`, raw bytes, no template) + `_resolve_within_video_store()` — split out of `cuts.py` (CAR candidate 2, `improve-codebase-architecture` review) |
| `routers/credentials.py` | Connect/disconnect UI, OAuth authorize/callback per provider |
| `routers/insights.py` | Quality↔engagement correlation + top/bottom performers + `PerformanceNote` CRUD |
| `routers/cuts.py` (cont.) | `GET /api/cuts/{id}/card` returns the whole card, for the render and publish fragments to pull down when they finish — everything the review stage offers lives outside those fragments' holes |
| `routers/learning.py` | The parent's pages of the kids learning app: lessons, courses, approvals, children, devices, progress, backups |
| `auth.py` | `OperatorAuthMiddleware`: the login (`APP_PASSWORD`) in front of every path of this app |
| `child_app.py` | The child's app, a separate FastAPI process on port 8100 |
| `learning_media.py` | Sends recordings, pictures and videos of lessons for both apps; answers `Range` requests |

### `worker/`

| File | Responsibility |
|---|---|
| `celery_app.py` | Celery instance; `task_acks_late=True`, `visibility_timeout=7200`, split `generation`/`learning`/`rendering` queues, beat schedule (`reap_stuck_jobs` every 60 s, `pull_publish_metrics` every 6 h, `keep_lessons_coming` every 2 min, a learning backup check every hour) |
| `tasks/common.py` | `job_task()` — the shared Job lifecycle decorator every task body runs under (atomic claim with fencing-token bump, captured once as an immutable `Claim` → heartbeat thread → `prepare` → body → fenced done-stamp → `after_commit`; retry-reset or failure stamp + per-job-type owner rollback on error, every write a compare-and-set); `heartbeat()`, `rollback_owner()`, `should_retry()`/`is_transient_error()` |
| `tasks/enrich_context.py` | `enrich_context(job_id)` — `evaluate_context()` → `is_structured()` guard → optional `llm_enrich()` → stores `reel.enriched_context` → creates + enqueues the generate job |
| `tasks/generate.py` | `generate_guide(job_id)` — a short orchestration sequence (Phase 7q decomposition) over `_try_structured_path()` / `_run_standard_path_attempts()` / `_maybe_regenerate_caption_hashtags()` / `_maybe_generate_hook_variants()` / `_persist_guide()`, sharing one `_GenerationContext` dataclass; retries transient failures twice |
| `tasks/render.py` | `render_cut(job_id)` — `resolve_or_reuse()` per beat (under `safe_fetch.asset_budget`, asset time only, timed with `safe_fetch.now()`) → one speaking speed for all beats (`fit_to_length()`) → TTS-accurate timecodes → atomic MP4; after `composite_cut()` and its posted-while-rendering refresh it builds a `RenderOutput` and calls `render_output.record()`, which writes the eight render-artifact columns (`video_path`, `duration_s`, `thumbnail_path`, `thumbnail_candidates`, `black_frame_beat_indices`, `subtitle_path`, `rendered_pins_fingerprint`, `rendered_guide_fingerprint`) — Phase 8h; retries transient failures twice |
| `tasks/publish.py` | `publish_cut(job_id)` — `assert_safe_to_publish()` → `assert_video_matches_pins()` → `assert_video_matches_guide()` → `build_published_caption()` → dispatch via `engine/publish/registry.py` → commit `platform_post_id` the moment the upload is live; `max_retries=0` (irreversible external side effect) |
| `tasks/metrics.py` | `pull_publish_metrics()` — Celery beat task (every 6 h); pulls views/likes/comments per published cut via `get_metrics_fetcher()`, forward-fills `Cut.*`, appends a `CutMetricSnapshot` row; tolerates per-cut failures |
| `tasks/maintenance.py` | `reap_stuck_jobs()` — Celery beat, every 60 s; fails/resumes stale jobs (see "Reliability" below) via compare-and-set, rolling back only the owner state the job's type owns. `remove_unused_files()` — every 6 h on the `rendering` queue; see `stored_files.py` |

### `engine/`

| File | Responsibility |
|---|---|
| `hidden_text.py` | `strip_tag_chars()` — removes invisible Unicode tag characters from operator text shown to a person and fed to an LLM (a reel's context and niche, performance notes), keeping only the England/Scotland/Wales flag emoji by an exact allowlist (stdlib-only; used by `create_reel`, `estimate_reel`, `create_note` and `generate.py`'s prompt seeding) (Phase 8c) |
| `hindi.py` | What counts as Hindi in a reel, and what the AI models are told about it |
| `names.py` | `person_names()` / `first_person_name()` — the one shared person-name extractor — strips leading sentence openers, excludes clubs/leagues/tournaments (stdlib-only; used by `evaluator.py`, `visual_fallback.py` and `asset_sourcer.py`) |
| `observability.py` | `record_stage()` context manager — writes a `StageEvent` row on exit (success or failure); `paid_call_count()` |

#### `engine/generation/`

| File | Responsibility |
|---|---|
| `guide_schema.py` | `Beat`, `PlatformGuide`, `MasterGuide` Pydantic models (`compute_guide_fingerprint()` moved to `engine/render/render_output.py` in Phase 8h) |
| `llm.py` | `LLMProvider` + `OllamaProvider` (OpenAI-compatible, captures token usage, carries its `billing_label` "nvidia"/"ollama" and `model`); `get_llm_provider()`, `get_enrichment_provider()` (each sets the label from the branch that picks the endpoint), `is_nvidia_generation()` (reads that label); `unwrap_json_list()` — the one reader of "a JSON object wrapping a list"; `validate_configured_models()` — best-effort startup model-availability ping; `refresh_missing_models()`/`missing_models()` — the notice on every page when the service answers and no longer offers a configured model |
| `metered_llm.py` | `metered_call()` — runs one LLM stage as `call(meter)` and writes its one `StageEvent`: provider and `model_name` from the provider, tokens summed over the calls that reported usage (a failed call's included), cost, `detail["calls"]`/`["failed_calls"]`, the stage's own detail keys and score; re-raises a soft time limit a helper swallowed (one a call or its usage accounting raised; a best-effort second line behind the helpers' own re-raise); `best_effort=True` skips the stage once the paid-call budget is spent. `budget_exhausted()`, `enforce_budget()` (the hard gate at generate entry and before each standard attempt). Every LLM stage goes through it (ten call sites, eight stage names); a provider whose billing label is anything but exactly "ollama" is billed as NVIDIA |
| `pricing.py` | `llm_cost_usd()` — NVIDIA per-token cost from `Settings` rates (0 until configured) |
| `estimate.py` | `estimate_generation()` — pre-generation call-count/time/cost estimate sourced from real `StageEvent` history |
| `prompt.py` | `build_messages(prior_feedback=)` — closed-loop retry + seeded `PerformanceNote`s; `build_visuals_messages()` — anchors the LLM to per-beat VO only |
| `script_parser.py` | `parse()`, `is_structured()` (≥3 labelled sections — single source of truth shared with `enrich_context.py`'s guard), `derive_on_screen()` (the single canonical VO→on-screen-text word-wrap implementation) |
| `context_enricher.py` | `evaluate_context()` — 5-axis rule scorer; `llm_enrich()` |
| `evaluator.py` | `score_guide()` — decomposed (Phase 7s) into 17 `_score_<axis>(ctx)` functions in `_AXIS_SCORERS`, sharing one `_ScoringContext`; see `docs/evaluation.md` |
| `llm_judge.py` | `judge_guide()` — LLM semantic judge, 5 dimensions × 0–20 |
| `postprocess.py` | `clean_guide()` — strips label prefixes; derives up to 5 `on_screen_text` segments via `script_parser.derive_on_screen()` |
| `visual_fallback.py` | Fallback `visual_direction` synthesis when the LLM returns a degenerate one: football shot descriptions for a football niche, a neutral niche-based query otherwise |
| `niche.py` | `clean_niche()` / `is_football_niche()` — the shared definition of a football niche (substring match) and prompt-safe niche cleaning, and `niche_for()` (the typed niche, else football or general from the text); imported by `evaluator.py`, `beat_enrichment.py`, `visual_fallback.py` and `worker/tasks/generate.py` |
| `beat_enrichment.py` | `_enrich_with_insight()` (both generation paths, niche-aware: football vs. generic vocabulary/prompt) / `_make_conflict_stub()` (structured path only) — topic-fenced |
| `engine/render/stored_files.py` | Removes downloaded clips and photos and voice files that no render used for `KEEP_UNUSED_FILES_DAYS` (90) days; the next render gets them again |
| `engine/render/clip_choice.py` | The clips a person picked for a scene before the render; kept in the guide (`beat["clips"]`) |
| `guide_edit.py` | `set_beat_field()` / `replace_beat_vo()` — operator-driven guide edits (PATCH beat-edit form, hook-variant swap), extracted from `api/routers/cuts.py` with no HTTP knowledge |
| `hook_variants.py` | `generate_hook_variants()` — one best-effort LLM call for 3 alternate hook lines; `[]` on any failure except a soft time limit (re-raised) |

#### `engine/render/`

| File | Responsibility |
|---|---|
| `asset_sourcer.py` | the adapters and the ledger: `PexelsVideoSource` + `WikipediaImageSource` (+ license metadata) + `HuggingFaceVideoSource`/`HuggingFaceImageSource`, the adapters' own limits (byte caps, per-download deadlines, per-search budgets) passed to `safe_fetch` as arguments, the two URL allowlists `_pexels_url_ok()` / `_wikimedia_url_ok()` (passed as `url_ok` to `safe_fetch.open_download()`); the refusal-marker WRITE (the marker's name/stamp/check are `media_policy`'s); pure selection decisions `_choose_video_file()` / `_license_from_extmetadata()` / `_image_extension()` (Phase 7z); remote-id validation `_numeric_id()` / `_title_id()`, `PexelsVideoSource._pick()` (Phase 7aa); fallback chain Wikipedia → Pexels → HF Video → HF Image → black frame; `_generate_gated_hf_asset()` — shared gate/record_stage/cost shell for both HF tiers; `resolve_or_reuse()` — per-beat asset pinning; `LocalMusicSource.find()` (the pins-fingerprint functions moved to `render_output.py` in Phase 8h). No socket, redirect, decode or pixel logic (Phase 8g: that moved to the two modules below) |
| `safe_fetch.py` | the hardened fetch layer (Phase 8g, split out of `asset_sourcer.py`): `open_download()` (https only, redirects followed by hand with `url_ok` re-checked on every hop, size caps, per-hop and wall-clock deadlines, `_Watchdog`, DNS gate), `iter_capped()`, `api_get()` / `api_post()` (streamed and capped, with their own deadline), `body_too_large()` / `TooLarge`, `https_host()`, `MAX_API_JSON_BYTES`, and the clock and the render-wide budget: `now()` (reads `_monotonic`, the one patch point), `asset_budget()` (1200 s per render), `clip_to_asset_budget()`, `asset_budget_spent()`, `RENDER_ASSET_BUDGET_S`. Host-agnostic: the allowlist is the caller's `url_ok`; knows nothing about Pexels, Wikipedia or Hugging Face. Imports nothing from `api`/`engine` |
| `media_policy.py` | the media policy (Phase 8g, split out of `asset_sourcer.py`): `sniff_ok()` (magic bytes), `image_ok()` (Pillow decode, 50 Mpx / 20 Mpx WebP, TIFF tile guard), `fit_image()` (downscale) + `OversizedImage`, `refusal_marker()` / `refusal_stamp()` / `refusal_recorded()` (`.refused` markers), `require_media()`, `cached_media_ok()`. Admits, downscales or refuses bytes it is handed and never fetches; depends on nothing in `safe_fetch` or `asset_sourcer`; Pillow is imported lazily |
| `render_output.py` | Phase 8h (C3): the one owner of the eight `Cut` columns a successful render writes together and replaces wholesale, and of the publish-time staleness checks on two of them. `RENDER_ARTIFACT_COLUMNS`; frozen `RenderOutput` (video path, candidate thumbnails, duration, black-frame beats, subtitle path — `thumbnail_path` is `candidates[0]`); `record(db, cut, output)` (computes into locals, then one assignment block: all or none in memory; no commit/flush/refresh/expire; called by `render_cut` after `composite_cut()` and its posted-while-rendering refresh); `compute_pins_fingerprint()` / `compute_pins_fingerprint_for_render()` / `EMPTY_PINS_FINGERPRINT` / `compute_guide_fingerprint()` (moved here unchanged); `assert_pins_not_stale()` / `assert_guide_not_stale()` (`None` skips without computing, else `ValueError`). Depends on `api.models` and the standard library only |
| `pricing.py` | `hf_image_cost_usd()` / `hf_video_cost_usd()` — HF asset-generation cost (0 until configured) |
| `ass.py` | Lines with Hindi in them, as a subtitle file that libass draws: `drawtext` joins the letters in one ffmpeg version only |
| `spoken_captions.py` | On-screen captions that show every spoken word on its own time, unless the operator wrote the lines |
| `tts.py` | `EdgeTTSProvider`/`KokoroProvider`/`SilentProvider`; `synthesize()` + `fit_to_length()` (one rate for all beats, at most ±25%); `audio_duration()` (public since Phase 8h); `CURATED_EDGE_VOICES` |
| `captions.py` | `transcribe_audio()` — one Whisper pass producing both `.words` (burned-in text) and `.segments` (SRT export); no-op if Whisper isn't installed |
| `srt.py` | `write_srt()` — pure `list[CaptionSegment]` → `.srt` formatter, no ffmpeg/network |
| `compositor.py` | `composite_cut()` — MoviePy stage + FFmpeg drawtext stage, returns `(duration, thumbnail_candidates, subtitle_path)`; reader lifetime managed via `contextlib.ExitStack` (Phase 7r) rather than manual tuple-threading; `_build_collage_clip()` for a 2-item beat; `CURATED_TEXT_COLORS`; `_proportional_spans()`/`_split_vo_sentences()` (Phase 7y) — the shared placement core of the no-Whisper drawtext and SRT timing fallbacks; music mixing with sidechain ducking; atomic `os.replace()` |

#### `engine/publish/`

| File | Responsibility |
|---|---|
| `base.py` | `Publisher` interface + `PublishResult` dataclass; `publish()` takes an explicit `caption` param |
| `registry.py` | `get_publisher(platform)` / `credential_provider_for_platform(platform)` / `get_metrics_fetcher(platform)` (returns `None`, not a raise, for an unmapped platform) |
| `gate.py` | `assert_safe_to_publish()` / `unsafe_assets()`; `assert_video_matches_pins()`; `assert_video_matches_guide()` — the three publish-time gates (the last two are one-line delegates to `render_output.assert_pins_not_stale()` / `assert_guide_not_stale()`) |
| `attribution.py` | `build_attribution_block()` / `build_published_caption()` — appends Wikipedia attribution without mutating the DB-stored caption |
| `metrics.py` | `EngagementMetrics` + `MetricsFetcher` base; `YouTubeMetricsFetcher`, `InstagramMetricsFetcher` (with metric-name-drift detection via `record_stage`); HTTP via `api/platform_http.py` |
| `youtube.py` | `YouTubePublisher` — resumable upload (via `api/platform_http.py`; the PUT passes `server_supplied_url=True`); best-effort `captions.insert` when `subtitle_path` is set; `get_valid_access_token()` |
| `instagram.py` | `InstagramPublisher` — container create/poll/publish (Reels, via `api/platform_http.py`); requires `public_base_url` |
| `tiktok.py` | `TikTokPublisher` — deliberately `NotImplementedError` (Content Posting API needs a separate audited app review) |

#### `engine/analytics/`

| File | Responsibility |
|---|---|
| `reel_performance.py` | `ReelPerformance`, `performance_for()`, `quality_from()` — the one definition of a reel's quality score and views; the reel list and `correlation.py` use `performance_for()`, the reel detail page uses `quality_from()` |
| `correlation.py` | `load_reel_stats()` — the one read of reels/cuts/jobs, paired into `ReelStat`s and shared by both analyses below; `quality_engagement_correlation()` — Pearson `r` + sample size, refusing below `MIN_SAMPLE=5` or on zero variance; `top_bottom_performers()` — top/bottom-3 (or one combined list below `2k`) |

### `ui/`

Two separate surfaces, with different rules.

| Path | Responsibility |
|---|---|
| `ui/templates/` | The operator's pages and htmx fragments. `fragments/nav.html` is the one nav for all of them but the print-only review pack, as a `<nav aria-label="Main">` landmark — there used to be five different link sets and Learning was linked only from the home page, so from a reel or any learning screen half the app was reachable only by typing a URL. A page's own parent link sits in a `<p class="crumbs">` under it. `error.html` is what a failed page navigation renders |
| `ui/static/main.css` | The whole operator design system: a `:root` token block, the `.badge-*` status classes for all three enums, `.notice--ok/warn/bad` (one component replacing nine inline alert recipes across six learning templates), `:focus-visible` for buttons and links, `.page-prose` (the list-and-paragraph rhythm each learning page used to re-declare in its own `<style>` block), `.visually-hidden` |
| `ui/static/htmx.min.js` | htmx 2.0.4, vendored. It came from `unpkg.com` with no SRI hash, so on a local-first tool an offline machine or a CDN outage killed every interaction silently |
| `ui/static/htmx-errors.js` | Turns a failed htmx request into an alert — `responseError` (reads `detail` from the JSON body) plus `sendError` and `timeout`, without which a request that never reached the server made Save, Approve and Publish do nothing at all |
| `ui/child/templates/` | The child's pages. Plain HTML forms, **no JavaScript at all**, nothing loaded from outside the app |
| `ui/child/static/child.css` | The child design system: 20px base text, every target at least 52px, a real `:focus-visible` ring, the `.outcome--right/try/shown` states that make a right answer look different from a wrong one, `.steps` progress dots, `prefers-reduced-motion`, `prefers-contrast` and `prefers-color-scheme: dark` |

Rules that are load-bearing rather than cosmetic:

- **A polled fragment needs its live region on the container, not on itself.** `render_status.html`, `publish_status.html` and `pipeline_status.html` all replace themselves with `hx-swap="outerHTML"`, so a `role="status"` on the fragment is destroyed by its own first swap. The region goes on the stable `#render-section-{id}` / `#publish-section-{id}` wrapper; the fragment carries `aria-busy`.
- **A fragment that finishes must bring down whatever grew outside it** — see `GET /api/cuts/{id}/card`.
- **Status is never carried by colour alone.** The `.badge-*` class keys off the raw enum; the text goes through `status_label`. Where a badge's text is one field and its colour another (the reel list's per-cut badge: platform in text, cut status in hue), the status is repeated in a `.visually-hidden` span.
- **The child's app must never look like it is judging.** No scores, no streaks, no competitive signal; a wrong answer is blue, never red; and every "you cannot have this" renders one deliberately identical page, so its words cannot accuse the child of anything.

### `tests/`

113 test files + `conftest.py` (and three helper modules, `_seam_oracle.py` / `_seam_ast.py` / `_platform_http_helpers.py`, that are not test files), **6473 tests run by default / 6474 total** (1 golden-reel test, marked `golden`, is deselected by default — real edge-tts + real ffmpeg, ~20 s, run explicitly by CI). The per-file counts below are a SNAPSHOT and drift: regenerate with `pytest --collect-only -q` rather than trusting a row.

| File | Tests | File | Tests |
|---|---|---|---|
| `test_platform_http.py` | 1361 | `test_module_seams.py` | 317 |
| `test_learning_make.py` | 209 | `test_sourcer_download_guards.py` | 199 |
| `test_sourcer_image_check.py` | 178 | `test_display.py` | 173 |
| `test_learning_packages.py` | 152 | `test_job_lifecycle.py` | 133 |
| `test_sourcer_contracts.py` | 124 | `test_metered_llm.py` | 121 |
| `test_sourcer_sniffing.py` | 110 | `test_names.py` | 109 |
| `test_job_claim.py` | 100 | `test_learning_more.py` | 108 |
| `test_sourcer_selection.py` | 96 | `test_sourcer_ids.py` | 87 |
| `test_own_script.py` | 86 | `test_crypto.py` | 85 |
| `test_render_output.py` | 84 | `test_learning_studio.py` | 80 |
| `test_llm_billing_label.py` | 138 | `test_platform_http_callsites.py` | 77 |
| `test_sourcer_api_streaming.py` | 72 | `test_reels_router.py` | 62 |
| `test_sourcer_cache_and_chain.py` | 56 | `test_sourcer_watchdog.py` | 53 |
| `test_hidden_text.py` | 53 | `test_maintenance.py` | 52 |
| `test_learning_progress.py` | 51 | `test_learning_topics.py` | 50 |
| `test_insights_router.py` | 48 | `test_evaluator.py` | 47 |
| `test_learning_backup.py` | 47 | `test_structured_niche.py` | 78 |
| `test_r3_proposed.py` | 40 | `test_llm_json_unwrap.py` | 40 |
| `test_sourcer_pins_and_music.py` | 38 | `test_metered_call_sites.py` | 39 |
| `test_cuts_publish_router.py` | 52 | `test_correlation.py` | 36 |
| `test_compositor.py` | 34 | `test_spoken_captions.py` | 32 |
| `test_enrichment.py` | 32 | `test_child_app.py` | 36 |
| `test_r4_gaps.py` | 30 | `test_generate_task.py` | 39 |
| `test_proportional_timing.py` | 28 | `test_sourcer_render_budget.py` | 27 |
| `test_auth.py` | 26 | `test_sourcer_dns.py` | 25 |
| `test_youtube_token_refresh.py` | 24 | `test_llm_stage_events.py` | 24 |
| `test_sourcer_budgets.py` | 23 | `test_sourcer_api_limits.py` | 22 |
| `test_niche.py` | 22 | `test_jobs_router.py` | 21 |
| `test_prompts_by_niche.py` | 81 | | |
| `test_from_cut.py` | 35 | `test_render_task.py` | 28 |
| `test_sourcer_soft_limit.py` | 18 | `test_common.py` | 18 |
| `test_visual_fallback.py` | 17 | `test_metrics_task.py` | 17 |
| `test_llm_provider.py` | 18 | `test_tts.py` | 25 |
| `test_reel_performance.py` | 16 | `test_guide_edit.py` | 16 |
| `test_credentials_router.py` | 16 | `test_audio_text_sync.py` | 16 |
| `test_state.py` | 15 | `test_asset_sourcer_cost.py` | 15 |
| `test_publish_task.py` | 15 |
| `test_product_boundary.py` | 16 | `test_oauth.py` | 14 |
| `test_llm_helpers_soft_limit.py` | 14 | `test_enrich_context_task.py` | 14 |
| `test_cut_media.py` | 17 | `test_context_enricher.py` | 14 |
| `test_asset_sourcer.py` | 14 | `test_publish_gate.py` | 13 |
| `test_enqueue.py` | 13 | `test_metrics_fetcher.py` | 12 |
| `test_sourcer_tmp_files.py` | 11 | `test_script_parser.py` | 11 |
| `test_youtube_publisher.py` | 9 | `test_hook_variants.py` | 9 |
| `test_variants_router.py` | 8 | `test_srt.py` | 8 |
| `test_music_source.py` | 8 | `test_learning_ready.py` | 10 |
| `test_estimate.py` | 8 | `test_attribution.py` | 8 |
| `test_tasks_real_db.py` | 7 | `test_publish_registry.py` | 7 |
| `test_observability.py` | 7 | `test_instagram_publisher.py` | 7 |
| `test_guide_schema.py` | 7 | `test_asset_sourcer_names.py` | 7 |
| `test_hindi.py` | 89 | | |
| `test_learning_suggestions.py` | 6 | `test_wikipedia_image_source.py` | 28 |
| `test_pricing.py` | 4 | `test_main.py` | 3 |
| `test_child_db_user.py` | 3 | `test_packages.py` | 1 |
| `test_missing_model.py` | 36 | `test_stored_files.py` | 31 |
| `test_llm_judge.py` | 9 | `test_config.py` | 2 |
| `test_golden_reel.py` | 1 (deselected) | `test_shots.py` | 54 |
| `test_clip_choice.py` | 55 | `test_licence_notice.py` | 20 |

Notable areas of coverage beyond what the filenames suggest: `test_job_lifecycle.py` and `test_maintenance.py` together carry the Job-fencing-token mechanism's regression suite (zombie resumed-while-still-alive detection at every `heartbeat()`/`lock_job()`/done-stamp/CAS checkpoint, differentiated per-job-type resume budgets), and `test_job_claim.py` pins the structure of that mechanism (a signature guard against any fence parameter having a default, a 13-scenario behavioral ledger of exactly which `_advance` writes are unfenced, an AST guard against writing `Job` rows around `_advance`, and the two deliberate SQL deltas); `test_compositor.py` covers the `ExitStack` reader-lifetime migration and the 2-up collage layout with real ffmpeg frame sampling; `test_evaluator.py` covers all 17 per-axis scorer functions in isolation; `test_publish_gate.py`/`test_cuts_publish_router.py` cover both staleness gates end-to-end; `test_render_output.py` pins the `render_output` module that owns the eight render-artifact columns and both fingerprints (`record()` on a real `Cut`, the checks and writer-to-reader round trips, plus AST/ledger guards G-A..G-D: every `Cut` column classified, `record()` changes exactly the eight, no other writer in `api/`/`engine/`/`worker/`, import direction); `test_module_seams.py` guards the `safe_fetch` / `media_policy` split (AST guards G1-G6: no stale or moved-name access through `asset_sourcer` in tests, strict patches, no seam captured in production code, one clock, dependency direction, no transport in `asset_sourcer`; plus seam probes that patch a sentinel on the owning module and watch each consumer use it, fixture-effectiveness tests for the conftest switch-offs, and logger-name tests), its checkers live in `tests/_seam_ast.py` and its name oracle in `tests/_seam_oracle.py`; the sourcer test files patch the OWNING module (`safe_fetch._http_stream`, `safe_fetch._monotonic`, `media_policy.image_ok`, ...) and conftest's four autouse switch-offs do too. `test_platform_http.py` and `test_platform_http_callsites.py` (Phase 8i) pin the platform HTTP module: the characterization test of the 14 call sites was written first on the old raw-`httpx` code (301 scripted mutants, all killed) and passes unmodified after the move; the module tests carry the secret-in-URL guard, header/bearer/timeout validation and the `server_supplied_url` allowlist, and AST guards (PH-G1, PH-G2, PH-G4, PH-G5) that confine raw `httpx` to three modules and fail closed on every call site's URL, params and bearer use.

---

## Guide generation — two paths

### Pre-generation context evaluation and enrichment

Before generation begins, `enrich_context` runs a rule-based quality check on the raw input:

```
reel.context
  └── evaluate_context()   →  (score, issues)   [5 axes × 20 pts = 100 max]
        └── script_parser.is_structured()  →  bool (≥3 labelled sections)
              ├── if score < 60 AND NOT structured:
              │     llm_enrich()   →  enriched text stored in reel.enriched_context
              │     metered_call(..., "context_enrich")
              └── if structured: skip enrichment (context topic is already locked in)
        └── create Job(generate) + enqueue generate_guide

generate_guide:
  effective_context = reel.enriched_context or reel.context
  (all generation, scoring, and evaluation use effective_context)
```

**5 scoring axes:** Length (word count) · Specificity (named entities + numbers) · Stakes/tension (conflict vocabulary) · Narrative arc (discourse connectors) · Hook potential (question / direct address / bold claim in first sentence). Score < 60 triggers enrichment; original context always preserved.

**Structured script guard:** `enrich_context.py` imports `script_parser.is_structured()` — the same ≥3-labelled-sections test `parse()` applies, so the guard and the parser can never disagree about the same input. When True, `llm_enrich()` is skipped entirely — the script's topic is already locked in and enrichment would cause context drift. `job.meta["enrich_skipped"]` records the reason (`"structured_script"` or `"score_above_threshold"`).

---

### Path selection

The form's "How the script is written" dropdown sends `generation_path=auto|structured|standard`. The router stores this in the enrich job's `meta["generation_path"]`; `enrich_context` copies it into the generate job's meta. The task reads it:

- `standard` — forces standard LLM path even if context has ≥3 headers
- `structured` ("I wrote a script") — uses the operator's words as they are: a text without headers is split by paragraphs or sentences, no sentence or beat is added, and the score is only advice (never a fallback to the standard path)
- `auto` (default) — detects from context via `script_parser.parse()`

`job.meta["path"]` records which path was actually taken; `job.meta["stub_count"]` records the number of beats parsed.

### `generate_guide()` orchestration (Phase 7q decomposition)

`generate_guide()` is no longer one long function — it builds one `_GenerationContext` (13 read-only values every section needs: db, job, reel, cuts, platforms, target lengths, effective context, active `PerformanceNote`s, axis multipliers, quality threshold, llm) and runs a short sequence:

```
_strip_stale_fallback_meta()
  → _load_active_performance_notes()      # then _note_texts_for_prompt(): tag characters stripped, hidden-only notes dropped
  → _try_structured_path(ctx, stubs)       # falls back to:
  → _run_standard_path_attempts(ctx, stubs)
  → _maybe_regenerate_caption_hashtags(ctx, guide)   # standard path only
  → _maybe_generate_hook_variants(ctx, guide)
  → _persist_guide(cuts, guide, hook_variants)
  → transition + final job.meta write
```

Both path-runners return a `GuideResult(guide, score, issues, exc)` NamedTuple. This is a pure refactor — see CLAUDE.md's Key Conventions entry for the mutation-testing and 4-persona-review history behind it.

### Structured-script path (~60–120 s)

```
context
  └── script_parser.parse()
        └── list[BeatStub]
              ├── _enrich_with_insight()   # enrichment LLM — tactical sentences (NVIDIA NIM or Ollama)
              │     └── metered_call(..., "enrich")
              └── _make_conflict_stub()    # if no conflict/tension beat exists
                    └── build_visuals_messages()
                          └── main LLM (visuals only)
                                └── _stubs_to_platform_guide()
                                      └── MasterGuide
```

**Enrichment**: beats with < 25 words or no causal language get one tactical insight sentence appended, batched in groups of 3. `_enrich_batch()` handles both single-dict and list LLM responses.

**Conflict injection**: if no body beat contains tension words, `_make_conflict_stub()` generates a 2–3 sentence weakness beat. Inserted before the CTA.

**Visual fallback**: `_is_degenerate_visual()` catches empty or boilerplate visuals. For a football niche `_fallback_visual()` maps VO keywords (beats with a player) or the section to football shot descriptions; any other niche gets a neutral query from the person or section, plus the niche.

**"I wrote a script"** (`generation_path = "structured"`): none of the additions above apply. The words are used as they are, no insight sentence or conflict beat is added, and the score is only advice: there is no fallback to the standard path. A text without section labels is split by paragraphs or sentences. `[Visual: …]` lines become the picture of their beat and are never spoken.

**Quality gate (auto-detected scripts only)**: if `score_guide()` on the structured-path guide falls below the quality threshold, generation falls through to the standard LLM path (`job.meta["structured_fallback"] = True`, `job.meta["structured_score"]` records the discarded score).

### Standard LLM path (2–5 min)

```
context + prior_feedback (active PerformanceNotes, then + prior issues on retry)
  └── build_messages(prior_feedback=issues)
        └── main LLM (full MasterGuide JSON)
              └── MasterGuide.model_validate_json()
                    ├── clean_guide()
                    └── score_guide() + judge_guide()   # two-tier eval
                          ├── metered_call(..., "generate")
                          ├── metered_call(..., "judge")
                          ├── combined ≥ threshold → accept   (80 NVIDIA / 65 local Ollama)
                          ├── combined < threshold → feedback = active_notes + issues; retry (up to 3×)
                          └── if all 3 fail → accept best-of-3
```

**Closed-loop retry**: failure issues from `score_guide()` + `judge_guide()` are appended to `active_notes` (never a plain replace — see CLAUDE.md's Key Conventions) as a second user message in the next attempt. If no attempt clears the threshold, the highest-scoring guide is accepted rather than failing the job.

**Caption/hashtag regeneration**: after a standard-path guide is accepted, one best-effort extra LLM call regenerates `caption`/`hashtags` from the guide's real VO content (`_generate_caption_hashtags()`, shared with the structured path), overwriting every platform guide's caption/hashtags on success and leaving the model-generated values untouched on failure — same paid-call-budget gate as hook variants, skipped outright when every beat's `vo_script` is empty (`music_only`/`silent` mode).

### Two-tier quality evaluation

```
score_guide()     deterministic, 17 axes, decomposed into _score_<axis>(ctx) functions
                   (max deductions exceed 100; score clamped 0–100):
  Retention Architecture  20 pts   (hook strength + open loops + momentum shifts)
  Narrative Quality       15 pts   (HOOK→CONTEXT→ANALYSIS→CONFLICT→CONCLUSION arc)
  Context Coverage        10 pts   (≥50% of source sentences echoed in VO)
  Insight Density         15 pts   (stats, causal language, tactical terms, comparisons)
  Script↔Visual Align     20 pts   (entity + action + context match, redistributed when a
                                    sub-signal doesn't apply to the niche)
  Clip Availability       10 pts   (visual_direction describes sourceable footage)
  Visual Editability      10 pts   (specific enough for automation)
  Emotional Impact        13 pts   (density 10 + distribution across beats 3)
  Audio Delivery          10 pts   (WPS range, hook capped tighter + sentence length + rhythm)
  Visual Variety           5 pts   (mix of shot types; skipped when every beat is uncategorized)
  Duration Fit             5 pts   (beat durations within ±30% of target, per cut)
  Caption & Hashtag        5 pts   (caption ≥30 chars, ≥10 hashtags, per cut)
  CTA Action               3 pts   (quality-weighted: prediction/opinion > passive follow)
  Conversational Tone     10 pts   (penalise encyclopaedic phrasing; reward direct address)
  Hook-CTA Throughline     5 pts   (CTA references the hook's tension or player)
  Per-Beat Specificity     5 pts   (each body beat makes a falsifiable claim)
  Repetition               5 pts   (body beats use distinct vocabulary)

  Beat-level axes de-duplicate beats across guide.cuts by
  (index, vo_script, visual_direction) — both platform guides normally hold
  identical beats. Per-cut axes (duration, caption, hashtags) deduct once per
  platform by design. `evaluator_axis_weight_multipliers` scales a named axis's
  deduction after every axis function has run, via one small correction block.

  if rule ≥ 55:
    judge_guide()  LLM semantic, 5 dimensions × 0–20:
      Factual accuracy · Expertise depth · Natural speech
      Hallucination risk · Shareability

combined = int(rule × 0.4 + llm × 0.6)   threshold 80 (NVIDIA) / 65 (local Ollama)
```

See `docs/evaluation.md` for the full tuning guide.

---

## Reliability

### Celery configuration (`worker/celery_app.py`)

| Setting | Value | Reason |
|---|---|---|
| `task_acks_late` | `True` | Ack only after task returns — killed worker requeues (the redelivered message finds the job `running`/`failed` and no-ops; recovery is the reaper, then an operator retry) |
| `task_reject_on_worker_lost` | `True` | SIGKILL redelivers the message rather than dropping it |
| `broker_transport_options.visibility_timeout` | 7200 s | Outlasts normal broker/worker hiccups; a redelivery of a still-running job is a safe no-op via the atomic claim |
| `worker_prefetch_multiplier` | 1 | No worker hoards multiple long tasks |
| `worker_max_tasks_per_child` | 10 | Respawn render workers to reclaim MoviePy/ffmpeg memory |
| `max_retries` | 2 (via `should_retry()`) | 30 s/60 s backoff on transient failures only (`generate_guide`/`render_cut`); `enrich_context`/`publish_cut` stay at 0 — enrichment retry re-runs a paid call for no gain, and a publish retry after an accepted upload would post twice |

### Idempotency and the fencing token

`job_task` lets only a `pending` job run; `done`/`running` are redelivery no-ops, and `failed` is terminal (an operator retry creates a new Job). The claim is an atomic `UPDATE … WHERE status = 'pending'`, bumping `Job.claim_token` (a monotonic fencing counter, migration `0013`).

**Why a token, not just status**: `reap_stuck_jobs` can resume a `running`-stale job of a resumable type (`enrich`/`render`/`generate` — never `publish`) back to `pending` for a second worker to claim, instead of only ever failing it. Once that's possible, `status='running'` alone can no longer distinguish "the run that currently owns this row" from "a run that used to" — a live-but-falsely-detected-stale zombie's own `heartbeat()`/`lock_job()` calls would otherwise still pass. Eight writes carry the captured token (`heartbeat()`, `lock_job()`, the done-stamp CAS, `_settle_failure`'s retry-reset CAS, `_settle_failure`'s fail-CAS, `_heartbeat_loop`'s own periodic write, `_fail_interrupted`'s shutdown path, and the owned branch of `_fail_rejected_retry`) so a superseded run is fenced off at its very next checkpoint instead of corrupting the resumed run's result. `generate`'s own resume budget is capped at 1 (not 2, like `enrich`/`render`) because a killed standard-path attempt has already durably spent part of the reel's paid-call budget. `publish` is structurally excluded (never resumed — an irreversible external side effect) via both dict omission and a module-level assert. The token is captured once per run into an immutable `Claim(job_id, token, owner_kind, owner_state)` that `job_task` pins onto the Job as `job._claim`; every fenced write goes through `Claim.advance()` / `_advance(..., *, claim)`, where `claim` is a required keyword, and the few deliberately unfenced writes (the claim write itself, `_fail_job_keep_owner`, and `_fail_unclaimed` for a Job this process never claimed) are enumerated and pinned by tests (`tests/test_job_claim.py`) rather than left to an omitted argument; the reaper's own CAS sites and `enrich_context.py::_abandon_generate` are outside that scope (CLAUDE.md, known gaps). See CLAUDE.md's Key Conventions entry for the review history and the known gaps behind this mechanism.

### Heartbeat + stuck-job reaper

`job_task` refreshes `job.heartbeat_at` every 30 s from a background thread while the body runs, and bodies call `heartbeat(db, job, progress)` for progress. `reap_stuck_jobs` (Celery beat, 60 s interval) fails or resumes three kinds of stalled job:

- **`running`, stale heartbeat** (> 5 min, `STALE_MINUTES`) — worker killed mid-task, or a body past its `max_runtime_s`. A resumable type under budget goes back to `pending` and is re-enqueued; otherwise it's failed.
- **`pending`, stale `updated_at`** (> 240 min, `PENDING_STALE_MINUTES`) — never picked up at all. Deliberately long: render runs at concurrency 1 and can take an hour; generation slots can be busy for hours. Keyed on `updated_at`, not `created_at`, so retry backoff isn't mistaken for staleness.
- **`done`, no error, owner still mid-flight** (> 15 min, `DONE_ORPHAN_STALE_MINUTES`) — `job_task`'s own `after_commit_failed` cleanup hook hit a compound failure recording its own recovery, so the fail-stamp that should have flipped the Job to `failed` never landed. This sweep is the backstop for that narrow gap.

Each reap is a compare-and-set that re-checks staleness in the UPDATE, and rolls back only the owner state the job's type owns (`JOB_IN_FLIGHT`). The task is routed to the `generation` queue with a 55 s message expiry so a starved queue doesn't drain a backlog in a burst.

### Atomic file writes

The compositor writes FFmpeg output to `{out}.tmp.mp4`, then `os.replace()` to the final path. A killed process never leaves a servable half-written video. The same rule applies to every asset download (Pexels, Wikipedia, both HuggingFace sources) and to `EdgeTTSProvider.synthesize()`.

**TTS duration override caveat:** `render_cut` replaces each beat's `duration_s` with the measured audio length, but skips this when the active provider is `SilentProvider`.

---

## Observability

`engine/observability.py` provides `record_stage()` — a context manager that writes a `StageEvent` row on exit (success or failure), and `paid_call_count()` as a shared helper. An LLM stage does not open it by hand: it runs through `engine/generation/metered_llm.py::metered_call()` (Phase 8l), which opens `record_stage` and fills the label, model, tokens, cost and call counts from the provider.

```python
def judge(m):                      # m: the Meter, used as the stage's LLM
    score, reasons = judge_guide(context, guide, m)
    m.score = score
    m.detail["reasons"] = reasons
    return score, reasons

score, reasons = metered_call(db, reel_id, "judge", get_enrichment_provider(), judge, attempt=1)
```

Stages wired today: `context_enrich`, `enrich`, `enrich_conflict`, `visuals`, `generate` (each retry), `judge` (each retry), `caption_hashtags`, `hook_variants`, `composite`, `asset_hf_video`, `asset_hf_image`, `publish`, `captions_upload`, `instagram_metrics`.

`StageEvent` fields: `stage`, `provider`, `model_name`, `latency_ms`, `tokens_in`, `tokens_out`, `cost_usd`, `attempt`, `score`, `ok`, `detail` (JSON), `created_at`. `cost_usd` **is** populated — for every LLM stage, from its summed tokens and billing label (`engine/generation/pricing.py`; `None` if pricing raises) and for HF asset generation (`engine/render/pricing.py`) — both `0.0` until the operator sets a real per-unit rate; `asset_hf_*` stages only charge `cost_usd` on an actual generation call, never a cache hit.

The `/api/reels/{id}` pipeline panel sums `cost_usd`/`latency_ms` across stages, **excluding** `instagram_metrics` from the headline totals (it fires every 6 h for as long as a cut stays published — unbounded, unlike every generation/render stage) while still giving it its own row in the per-stage breakdown table.

---

## Per-beat asset pinning

`resolve_or_reuse()` in `asset_sourcer.py` provides deterministic re-renders:

1. Computes `fingerprint = sha256(visual_direction)[:16]`
2. Queries `cut_assets` for existing pins for this `(cut_id, beat_index)`
3. If all pins have matching `resolved_from`: returns pinned assets directly (no API call)
4. Otherwise: calls `resolve_beat_assets()`, deletes stale pins, inserts new ones with the fingerprint

A beat of footage can have up to six clips. `render_cut` goes over the beats twice: first `first_only=True`, one clip for each beat, then once more for the others, so that a slow connection costs variety and not whole beats. The fingerprint of a Pexels pin ends in the number of clips (`x3`) once the beat has them all (or Pexels has no more); a beat that got fewer because time ran out or a download failed keeps the plain fingerprint, and the next render adds to it without touching the clips it has.

This means editing beat 3's VO and re-rendering only triggers a new API call for beat 3; all other beats reuse cached pins. `render_output.compute_pins_fingerprint_for_render()` hashes the full set of currently-bound pins and is snapshotted onto `Cut.rendered_pins_fingerprint` by `render_output.record()` at render success (see "Publishing" below).

---

## State machines

### Reel (`REEL_TRANSITIONS`)

```
draft ──► enriching ──► generating ──► guide_ready
              │               │
              └──► failed ◄───┘
                       │
                       └──► draft
```

### Cut (`CUT_TRANSITIONS`)

```
draft ──► rendering ──► in_review ──► approved ──► publishing ──► published
              │              │                            │
              │              └──► rendering               └──► scheduled ──► publishing
              └──► failed ──► draft (render retry) / approved (publish retry)
```

`"failed"` is deliberately ambiguous — it covers both a failed render and a failed publish; which transition applies is decided by which endpoint the operator hits, not tracked on the Cut itself.

---

## Render pipeline detail

`composite_cut()` runs two stages inside one `contextlib.ExitStack` (Phase 7r — every real `VideoFileClip`/`AudioFileClip` reader is registered the moment it's opened, closed automatically on any exit path at any nesting depth):

**Stage 1 — MoviePy (video + audio, no text):**
```
For each beat:
  resolve_or_reuse() → media file(s) for this beat
  synthesize(vo_script) → .mp3; then fit_to_length() for all beats together
    ↳ one other speaking rate (±25%) for the whole reel if its total drifts > 15%

  footage → a new shot every 2 to 4 s: up to 6 clips (one Pexels search) take turns, and
            shots.build() joins them with ffmpeg into one file, read by one VideoFileClip
  1 photo → Ken Burns sub-clip
  2 photos → side-by-side collage, each half its own Ken Burns crop of the full beat
            duration (_build_collage_clip() — e.g. two Wikipedia player headshots
            named in the same beat)
  3+ photos → sequential Ken Burns sub-clips, duration split across items

  concatenate sub-clips → beat_clip
  VO audio: AudioFileClip → subclip if too long → .with_effects([AudioFadeIn(0.12), AudioFadeOut(0.12)]) → .with_start(t)

After all beats:
  concatenate beats → final video
  position each VO audio at beat offset → CompositeAudioClip
  write 4 thumbnail candidate frames across the reel → thumbnail_candidates
  build SRT cues from Whisper .segments (or proportional fallback) → subtitle_path
  write_videofile → .notxt.mp4 (libx264, aac, 30 fps)
```

**TTS duration override**: `ffprobe -show_streams` measures actual synthesized audio duration; `beat_dict["duration_s"] = actual + 0.1 s`. This overrides the guide's word-count estimate.

**CutAsset timing**: `start_s`/`end_s` are updated via SQL UPDATE after TTS measurement, so they reflect actual rendered timecodes.

**Stage 2 — FFmpeg drawtext (timed text overlays):**
```
For each beat:
  if Whisper transcripts available:
    divide word stream proportionally across on_screen_text lines → (start, end) per line
  else:
    proportional word-count timing

ffmpeg -i .notxt.mp4 -vf "<drawtext filter chain>" -c:a copy .tmp.mp4
os.replace(.tmp.mp4, output.mp4)
unlink .notxt.mp4  (in finally block)
```

Every drawtext clause carries `:expansion=none` — disables ffmpeg's own `%`-expansion engine wholesale, since the previous `\%` escape for a literal percent sign was never a working escape at all (confirmed empirically against real ffmpeg) and crashed the render on any on-screen text containing `%`. Font: 60px white, black shadow, centered at 73% of frame height. Up to 5 segments per beat.

Lines with Hindi in them are not drawn by `drawtext`: they are written to an `.ass` file beside the video, and one `ass` filter at the end of the chain draws them in the same place (`engine/render/ass.py`).

**Recording the result** (Phase 8h): once `composite_cut()` has returned and `render_cut` has re-read the cut (the "posted while it rendered" check), it builds a `render_output.RenderOutput` and calls `render_output.record(db, cut, output)`, then moves the cut to `in_review`. `record()` computes both fingerprints and every stored value into locals, then assigns the eight render-artifact columns in one block — all or none in memory — without committing, flushing, refreshing or expiring; the done-stamp commit in `job_task` lands them atomically with `status = done`. A re-render replaces all eight wholesale (an operator's thumbnail pick from the previous render is reset).

---

## Asset sourcing

### Stock footage (`PexelsVideoSource`)

- Portraits at ≤ FHD (1920 px) preferred; falls back gracefully to landscape or 4K
- Cached by `(source="pexels", source_ref=video_id)` in `assets` table; `video_id` must be a non-negative integer or an ASCII digit string whose decimal form is 1-20 digits, otherwise that search hit is skipped
- A malformed search hit (missing/non-numeric duration or id, null width/height, non-string link) or a non-JSON body is skipped / gives no result — it never raises into the render task
- Downloads (Pexels and Wikipedia alike; since Phase 8g the mechanism is `engine/render/safe_fetch.py` and the media checks are `engine/render/media_policy.py`, while the adapters in `asset_sourcer.py` keep the two URL allowlists and choose the byte caps, deadlines and per-search budgets, passing them in as `url_ok`, `deadline_at` and the limit; the names below are the new ones): https only, to `*.pexels.com` / `upload.wikimedia.org` (no userinfo, port 443, plain `[a-z0-9.-]` host); redirects are followed by hand with every hop re-checked (max 3), never by httpx; `Accept-Encoding: identity` is sent and an encoded response is rejected (API calls differ: gzip / deflate is decoded from the raw stream under the same cap, only br / zstd / stacked encodings are refused); the body is capped (250 MB video / 50 MB image) and bounded in wall-clock time (600 s / 120 s, one budget shared by the redirect hops and the 429 retry, checked on every network read). A download to a disallowed URL (first request or redirect target) is logged at WARNING by host; an oversized, encoded, over-redirected or per-hop/per-chunk-too-slow one is rejected silently (a deadline the watchdog had to enforce by closing the connection is logged by host). Either way the search moves on to the next hit/candidate. A `safe_fetch._Watchdog` (armed from httpcore's connect-time trace event; it holds a `dup()` of the socket so it still works after the TLS wrap, i.e. for every real host) shuts the connection down when the budget runs out, which is the only thing that can interrupt a read blocked on dripped response headers, a chunked-encoding size line or a TLS handshake; a fired watchdog fails the download even if the read ended cleanly (a close-delimited body reads the shutdown as EOF). A `SoftTimeLimitExceeded` raised in ANY sourcer network call (downloads, the Pexels search, the Wikipedia lookups, HuggingFace) is re-raised and ends the task, never swallowed as an ordinary failure. Each hop's httpx timeout is clamped to `min(configured, time left + 1 s)`, which bounds the connect/TLS phase before the watchdog can arm, and each `search()` has one overall budget (Pexels 900 s, Wikipedia 240 s) so the per-hit budgets cannot add up; once it is spent no further download starts, but cached hits are still served. Every download's first bytes must be a real JPEG/PNG/GIF/WebP/TIFF (images) or MP4/WebM/GIF (videos) before it is cached, and a file already on disk is checked the same way on a cache hit (a poisoned or empty one is deleted and re-downloaded); an HTML/JSON/empty body is discarded and the search moves on. Before each hop the host is resolved on a daemon thread and waited on for at most the hop's timeout (`getaddrinfo` takes no timeout), skipped for IP literals and env-proxy setups. Temp files are unique per download (`<name>.<hex>.tmp`) and old leftovers are swept when a source is created. The API calls (Pexels search, Wikipedia lookups, HuggingFace) are streamed through `safe_fetch.open_download` and read through `safe_fetch.iter_capped` (`safe_fetch._api_call`, reached as `api_get` / `api_post`): reading stops at the limit (8 MB for JSON, the image/video limits for HuggingFace), so the read buffer is bounded, and each call has its own wall-clock budget (`max(30 s, 2 x timeout)`) with the same hop clamp, DNS gate and connection watchdog as a download (not clipped to `safe_fetch.asset_budget()`, so the searches still find cached files); an oversized body is never parsed or cached (`body_too_large` stays as defense in depth) and a HuggingFace one is not billed. An image (Wikipedia download, HuggingFace image, or a cached file) must also decode in Pillow and declare at most `media_policy._pixel_cap(format)` pixels -- 50 megapixels, 20 for WebP (`media_policy.image_ok`: the declared size is checked first and the pixels are decoded only if it passed, so a truncated file is refused and an over-cap one is never decoded). An oversized original is downscaled instead of replaced by the thumbnail (`media_policy.fit_image`: a JPEG by DCT-scaled decode, PNG/TIFF/GIF between 50 and 75 megapixels and WebP between 20 and 30 by a full decode and integer `reduce()` (a TIFF declaring tiles above 4096 per side is refused from its header: libtiff allocates a tile-sized buffer regardless of the image size; an MPO counts as a JPEG) -- non-JPEG decode memory is bounded in bytes per format: `_MAX_DECODE_BYTES` 400 MB over a per-format bytes-per-pixel estimate for the check, `_MAX_DOWNSCALE_DECODE_BYTES` 600 MB for the one-off downscale decode; EXIF rotation baked in; PNG stays PNG, the rest become JPEG); one outside those windows (a non-JPEG past its decode window, or any image past Pillow's bomb limit) falls back to the thumbnail and is remembered in a `wiki_<id>.<ext>.<sha256(url)[:12]>.refused` marker next to the file it would have been (holding the limits it was refused under, so changing any of them forgets it) so later searches do not download it again; a decode failure inside the windows is never remembered, and a refused cached file is deleted and fetched again. Each beat's `resolve_or_reuse()` runs inside `safe_fetch.asset_budget(safe_fetch.RENDER_ASSET_BUDGET_S - asset time spent so far)` (20 min in total, TTS time not charged): each search's budget is clipped to it, and once it is spent no download starts and the HuggingFace `generate()` calls refuse the paid API -- after their cache lookup, so cached files (Pexels, Wikipedia and HuggingFace) are still served. It gates starts only: the small API calls and anything in flight are not interrupted.
- `safe_to_publish=True` (Pexels license is permissive)

### Player photos (`WikipediaImageSource`)

- Triggered when a person name (`engine/names.py::person_names()` — clubs and tournaments are excluded) is found in `visual_direction`
- Flow: opensearch → page summary REST → image download + `extmetadata` license fetch (filename `urllib.parse.unquote()`-decoded before the MediaWiki `titles=` lookup — an encoded filename otherwise matches no page and silently defaults to `license="unknown"`)
- Rate-limit handling: 0.5 s between players, 2 s retry on 429
- A malformed summary body (non-object, non-string image `source`) gives no photo instead of raising; the file name id is the numeric `pageid`, else the title if it is already lowercase `[a-z0-9_-]{1,64}` (so two titles differing only in case can never be one file on a case-insensitive filesystem), else `t` + 16 hex of its sha256
- License fields stored: `license`, `license_url`, `attribution`, `safe_to_publish`
- `safe_to_publish` is `True` only for CC0/CC-BY/public domain — most player headshots are CC-BY-SA (attribution required at publish)

### Generated fallback (HuggingFace)

- `HuggingFaceVideoSource` (LTX-Video) and `HuggingFaceImageSource` (FLUX.1-schnell) — last resorts in the chain, before a black frame
- A response body that is not a real image/video (and a cached file that is not) is discarded: neither cached nor billed, the same as the existing content-type rejection
- Both cache by prompt fingerprint; cost (`asset_hf_video`/`asset_hf_image` StageEvents) is charged only on an actual generation call, never a cache hit
- Always `safe_to_publish=True`

### TTS audio

`tts_provider` config defaults to `"edge"`. Valid values are `edge`, `kokoro`, and `silent`; anything else logs a warning and falls back to `SilentProvider` (shared 1 s placeholder file for every beat).

`EdgeTTSProvider` (activated by `TTS_PROVIDER=edge`):
- `_normalize_for_tts()`: contraction restoration → acronym expansion → diacritic stripping
- `synthesize(text, rate="+0%")`: cache key = `sha256(voice + rate + text)`; atomic tmp-then-replace write; one retry on a 60 s timeout
- `fit_to_length(texts, paths, planned_s)`: if all beats together drift > 15% from the plan, makes them all again at one adjusted rate
- `Reel.tts_voice` (nullable) lets each reel pick one of `CURATED_EDGE_VOICES` — edge provider only

`KokoroProvider` (activated by `TTS_PROVIDER=kokoro`, requires Python < 3.13) — local neural TTS, no per-reel voice choice yet.

### Caption export

`composite_cut()` writes an `.srt` file alongside the MP4 (`engine/render/srt.py::write_srt()`) from Whisper's `.segments` (or the proportional vo_script-sentence-split fallback), shifted to the reel's absolute timeline. `Cut.subtitle_path` is `None` when there was nothing to caption (e.g. silent `voiceover_mode`). Served at `GET /api/cuts/{id}/subtitles`; also best-effort-uploaded to YouTube via `captions.insert` at publish time.

---

## Publishing

`engine/publish/` holds one `Publisher` per platform behind `engine/publish/registry.py::get_publisher()`. `YouTubePublisher` does a resumable upload (init POST + PUT) and refreshes expired tokens via a stored refresh token; `InstagramPublisher` requires a real public HTTPS `public_base_url` (Instagram's Graph API fetches the video itself); `TikTokPublisher.publish()` raises `NotImplementedError` on purpose. Every platform HTTP call (OAuth, upload, publish, metrics) goes through `api/platform_http.py` (default timeout, `raise_for_status`, a bearer builder and an enforced secret-in-URL guard).

Three gates run in `publish_cut`, in order, before any upload:
1. `assert_safe_to_publish()` — every bound `CutAsset`'s `Asset.safe_to_publish`
2. `assert_video_matches_pins()` (delegates to `render_output.assert_pins_not_stale()`) — `Cut.rendered_pins_fingerprint` vs. a fresh `render_output.compute_pins_fingerprint_for_render()` (catches a re-pin followed by a render that failed before `video_path` caught up)
3. `assert_video_matches_guide()` (delegates to `render_output.assert_guide_not_stale()`) — `Cut.rendered_guide_fingerprint` vs. a fresh `render_output.compute_guide_fingerprint(cut.guide)` (catches a guide edit followed by a failed re-render)

Both fingerprint checks treat `None` as "unknown, don't block" (pre-migration/never-rendered rows), never as a mismatch. None of the three gates run on the "finalize" branch (a cut that already has `platform_post_id` — nothing is uploaded there, so blocking it would leave a live post unrecorded with no operator way out).

`Credential.token_blob`/`refresh_token_blob` are transparently Fernet-encrypted (`api/crypto.py::Encrypted`); application code reads/writes them as plain strings. `pull_publish_metrics()` (Celery beat, every 6 h) refreshes YouTube tokens proactively (short-lived, ~1 h) and best-effort-skips a cut whose platform has no `MetricsFetcher` or whose stored credential is unreadable (a stale `CREDENTIALS_KEY`).

---

## Insights & performance feedback

`engine/analytics/correlation.py::load_reel_stats()` reads every reel, cut and job once (the insights page shares that one load between the two analyses below). `quality_engagement_correlation()` computes a Pearson `r` between each reel's latest `quality_score` and its max per-cut `views` (both defined in `engine/analytics/reel_performance.py`), refusing below `MIN_SAMPLE=5` reels or on zero variance in either series (`GET /api/insights` always shows `r` with `sample_size` together, with a permanent restriction-of-range caveat). `top_bottom_performers()` returns a top/bottom-3 table (or one combined list below `2×k`) for the operator to write `PerformanceNote`s from — a deliberate human-in-the-loop design, not automatic few-shot injection of raw past-reel content (see `docs/specs/2026-09-phase5-quality-engagement-feedback.md`). Every active note is seeded into `generate_guide`'s standard-path `prior_feedback`; `evaluator_axis_weight_multipliers` is a manual, human-set per-axis scoring lever informed by the same data — nothing in this repo fits it statistically.

---

## LLM provider routing

```python
get_llm_provider()
  if NVIDIA_API_KEY set
  and USE_NVIDIA_FOR_GENERATION: →  OllamaProvider(NVIDIA_BASE_URL, NVIDIA_GENERATION_MODEL, api_key=key)
  else:                          →  OllamaProvider(LLM_BASE_URL, LLM_MODEL)
                                    default: qwen3:14b @ localhost:11434/v1
                                    (labelled "nvidia" when LLM_BASE_URL contains "nvidia"
                                    in any case; sent the key only if it is https to
                                    nvidia.com or a subdomain)

is_nvidia_generation()      →  True when the above's billing_label is "nvidia"; selects the
                               quality threshold (80 vs 65). The StageEvent label comes
                               from the provider's billing_label (metered_call)

get_enrichment_provider()
  if NVIDIA_API_KEY set:    →  OllamaProvider(NVIDIA_BASE_URL, NVIDIA_ENRICHMENT_MODEL, api_key=key)
                               default: nvidia/nemotron-3.5-super-vl-120b-a12b @ integrate.api.nvidia.com/v1
  else:                     →  OllamaProvider(LLM_BASE_URL, LLM_ENRICHMENT_MODEL)
                               default: qwen3:14b @ localhost:11434/v1
                               (labelled "nvidia", with no key, when LLM_BASE_URL
                               contains "nvidia" in any case)
```

`OllamaProvider` is fully OpenAI-compatible (`/chat/completions`), with a 360 s HTTP timeout. The `api_key` adds `Authorization: Bearer {key}`.

---

## Guide schema

```python
Beat:
  index: int
  type: "hook" | "body" | "cta"   # coerced from unknown strings
  duration_s: float                # sum ≈ target_length_s; overridden by actual TTS duration at render
  visual_direction: str            # must start with player FULL NAME to trigger Wikipedia
  on_screen_text: list[str]        # up to 5 items, max 7 words each; shown sequentially
  vo_script: str                   # TTS input; empty if music-only
  music_cue: str | None            # mood keyword; matched to a local library track by LocalMusicSource
  transition: "cut" | "fade" | "slide"

PlatformGuide:
  platform: "youtube_shorts" | "instagram_reels" | "tiktok"
  target_length_s: float
  beats: list[Beat]               # min 3; first=hook, last=cta
  caption: str
  hashtags: list[str]             # 5–25, no # prefix

MasterGuide:
  title: str
  niche: str
  cuts: list[PlatformGuide]       # one per requested platform
```

`render_output.compute_guide_fingerprint(guide)` — sha256 of `json.dumps(guide, sort_keys=True)` — fingerprints a guide's content for the publish-time staleness gate; dict-key order is normalized, list order (beats, hashtags) is deliberately significant.

---

## Kids learning app

A private, family-first app for ages 7 to 9 in the same repository. The rules are in [the build spec](specs/2026-12-learning-p0-build-spec.md), the steps for a parent in [learning-trial.md](learning-trial.md).

```
parent's pages (api, port 8000, login)          tablet
        │                                          │ HTTPS, port 443
        │                                       proxy (Caddy)
        │                                          │
        │                                  child's app (port 8100, no internet)
        ▼                                          ▼
   engine/learning/  ◄──────────  PostgreSQL (kls_*)  +  media files
        ▲
        │
worker-learning: keep_lessons_coming (every 2 min) ─► make_lesson ─► AI model, voice, video
```

| `engine/learning/` | Responsibility |
|---|---|
| `packages.py` | One lesson or question is a package that never changes. Import, approvals, release, stopping. `servable_package()` and `servable_media()` are the only lookups for the child's app |
| `make_lesson.py` | A lesson, or new questions for one in use: the AI writes, code checks shape and sums, the AI answers without the key and reviews, and the result waits for the parent |
| `lesson_video.py` | Draws the scenes and adds the voice |
| `suggestions.py`, `courses.py` | The list of topics; courses, chapters and levels, and which chapter is open for a child |
| `studio.py` | Decides what is made next, without being asked: first new questions for a child who has none left, then chapters. Approves nothing |
| `play.py`, `evidence.py` | What a child is offered, how an answer is scored, and the stages worked out from the answers |
| `children.py`, `clock.py` | Children, connection codes and devices; the household's day |
| `backup.py` | Daily backup with one key per child, export, delete, restore |
| `ready.py` | What is still missing before a child can start |
| `from_cut.py` | A lesson from an approved reel |

**What the child's app may load.** It never imports the reel, publishing or credential code, the AI code, or `make_lesson`, `studio` and `backup`. A test checks its loaded modules and its exact list of routes. Its container has no way to the internet.

**Limits of what is sent out.** The AI service gets subjects, chapter names, levels and the parent's notes, and the voice service gets the words of a lesson. Nothing about a child is sent.

---

## What is not yet built

Defects and smaller gaps are in [backlog.md](backlog.md). This section is about whole features.


- **TikTok publishing**: `CutPlatform.tiktok` exists (render/review works); `TikTokPublisher.publish()` raises `NotImplementedError` on purpose — the Content Posting API needs a separate audited app review, unlike YouTube/Instagram's self-serve OAuth
- **Scheduling trigger**: `scheduled` cut status and `publish_cut` both handle a cut already sitting in `scheduled`; nothing currently transitions a cut *into* it (no date/time picker, no beat-driven scheduled publish)
- **Multi-image collage beyond 2 items**: a beat with 3+ resolved media items still cycles sequentially; a 2-item beat gets the side-by-side collage (shipped — see "Render pipeline detail")
- **Unpublish / re-publish flows**: a published cut has no "take down" or "publish again" action
- **Analytics beyond raw views/likes/comments and quality↔views correlation**: `cut_metric_snapshots` (Phase 7p) now accumulates history, but no chart/trend UI reads it yet; no engagement-rate normalization, no per-axis correlation (which of the 17 evaluator axes predicts engagement), no per-niche correlation, no likes/comments composite metric
- **Automatic/statistical tuning of `evaluator_axis_weight_multipliers`**: the lever exists for a human to act on the correlation data; fitting it statistically from an n≈10–20 sample is the same overfitting risk `PerformanceNote`s were designed to avoid on the prompt side
- **`PIXABAY_API_KEY`**: unused by design — Pixabay's public REST API has never documented a Music endpoint; music sourcing uses `LocalMusicSource` against an operator-populated local library instead

Everything else referenced in CLAUDE.md's Build phase status as shipped (word-level SRT caption export, YouTube/Instagram OAuth publishing, `safe_to_publish`/pins/guide staleness gates, hook-variant and thumbnail-variant generation, per-reel TTS voice and text color, music mixing with sidechain ducking, HF asset-generation cost tracking, caption attribution, post-publish metrics pull-back, quality↔engagement correlation and performance-informed feedback, the reaper-resume/fencing-token mechanism, and the Phase 7q/7r/7s refactors of `generate_guide()`/`compositor.py`/`evaluator.py`) is reflected in this document. See CLAUDE.md's "Build phase status" section for the full phase-by-phase history and `docs/roadmap.md` for sequencing rationale.
