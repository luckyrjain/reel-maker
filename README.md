# Reel Maker

Local-first, single-operator tool that turns a topic into a publishable faceless short-form video. You enter context, it generates a production guide with an LLM, sources stock footage, synthesizes voiceover, and renders platform-specific 9:16 MP4s for YouTube Shorts, Instagram Reels, and TikTok (render/review only — see Publishing below).

## How it works

```
Context entry → context scoring/enrichment → LLM guide generation → quality evaluation
             → stock footage/photos/AI assets + TTS + music → MoviePy render → Review → Publish
```

Everything slow runs in a background Celery worker. The browser UI polls for progress and shows results without a page reload.

---

## Prerequisites

| Requirement | Version | Notes |
|---|---|---|
| Python | ≥ 3.11 | |
| Docker | any recent | Postgres + Redis via `docker compose` |
| FFmpeg | any recent | Required by MoviePy for encoding |
| Ollama | latest | Serves the local LLM. Optional if you use NVIDIA NIM instead |
| Pexels API key | — | Free at pexels.com/api — for stock footage |
| NVIDIA NIM key | — | Optional but recommended. Free at build.nvidia.com — used for enrichment, the quality judge, and (optionally) generation |

Install FFmpeg on macOS: `brew install ffmpeg`

---

## Setup

### 1. Clone and install

```bash
git clone <repo-url> reel-maker
cd reel-maker

python3 -m venv .venv
.venv/bin/pip install -c constraints.txt -e ".[dev]"     # [dev] adds pytest
.venv/bin/pip install -c constraints.txt edge-tts        # voiceover — see TTS note below
.venv/bin/pip install --no-deps -r overrides.txt         # a newer Pillow; again after any other pip install
```

### 2. Configure environment

```bash
cp .env.example .env
```

Open `.env` and fill in at minimum:

```env
APP_PASSWORD=                  # required, 16+ characters; the app refuses every request without it
PEXELS_API_KEY=your_key_here
NVIDIA_API_KEY=your_key_here   # optional; falls back to local Ollama when blank
```

Generate `APP_PASSWORD` with `python -c "import secrets; print(secrets.token_urlsafe(24))"`. The browser asks for it once; any username works. Everything else has working defaults for local dev. See [Publishing setup](#publishing-setup) below before you try to connect YouTube/Instagram.

### 3. Start infrastructure

```bash
docker compose up -d postgres redis   # Postgres on :5432 and Redis on :6379 (this machine only)
```

### 4. Run database migrations

```bash
.venv/bin/alembic upgrade head
```

### 5. Pull the LLM model

```bash
ollama pull qwen3:14b      # ~9 GB download; runs locally via Ollama
```

A smaller model works if VRAM is tight — change `LLM_MODEL` in `.env`. The 3.2B `llama3.2` model is too small and fails schema validation; test any new model with one generation before relying on it.

### 6. The lesson-video fonts (optional, macOS)

The kids learning app draws its slides with Pillow, so it needs a letter font and **the CBDT (bitmap) build** of NotoColorEmoji. The Dockerfile and CI install both, so everything works in the container and in CI without this step. Skip it unless you want the ~163 lesson tests to run on the host too — without the fonts they skip, with a reason that says so.

On macOS neither font is present, and Homebrew's `font-noto-color-emoji` is the **COLRv1** build, which Pillow loads happily and then draws nothing from (`lesson_video._emoji_path()` probes a real glyph, so it is rejected rather than silently producing blank squares). Fetch the same package CI installs:

```bash
mkdir -p data/fonts/noto data/fonts/andika
d=$(mktemp -d)   # not fixed /tmp names: on a shared host another user can pre-plant what we copy
curl -fsSL --retry 3 -o "$d/noto.deb" \
  https://deb.debian.org/debian/pool/main/f/fonts-noto-color-emoji/fonts-noto-color-emoji_2.051-1_all.deb
(cd "$d" && ar x noto.deb && tar -xJf data.tar.xz ./usr/share/fonts/truetype/noto/NotoColorEmoji.ttf)
cp "$d/usr/share/fonts/truetype/noto/NotoColorEmoji.ttf" data/fonts/noto/ && rm -rf "$d"

brew install --cask font-andika                       # the letters
cp ~/Library/Fonts/Andika-{Bold,Regular}.ttf data/fonts/andika/
```

Then set `LEARNING_FONTS_DIR=./data/fonts` in `.env`. `data/` is git-ignored, so the fonts are not committed. Check it took:

```bash
python -c "from engine.learning import lesson_video as v; print(v.fonts_available())"   # True
```

---

## Running the app

Tasks are routed to three named queues, so a worker started without `-Q` consumes
**nothing**. Open **four terminal tabs** (API, two workers, beat) from the project root (one more each for local Ollama and the learning app):

**Tab 1 — API server**
```bash
.venv/bin/uvicorn api.main:app --reload
```

**Tab 2 — Generation worker** (LLM, enrich, render-adjacent, publish, and metrics-pull tasks — I/O-bound)
```bash
.venv/bin/celery -A worker.celery_app worker -Q generation -c 4 -l info
```

**Tab 3 — Render worker** (ffmpeg, CPU-bound — keep concurrency at 1)
```bash
.venv/bin/celery -A worker.celery_app worker -Q rendering --concurrency=1 -l info
```

**Tab 4 — Beat scheduler** (stuck-job reaper every 60s, metrics pull every 6h)
```bash
.venv/bin/celery -A worker.celery_app beat -l info
```

**Tab 5 — Lesson worker** (only for the kids learning app)
```bash
.venv/bin/celery -A worker.celery_app worker -Q learning -c 2 -l info
```

**Tab 6 — LLM** (skip if using NVIDIA NIM)
```bash
ollama serve
```

Open `http://localhost:8000` in your browser.

### Alternative: everything in Docker

`docker-compose.yml` also defines `api`, `worker-generation`, `worker-learning`, `worker-rendering`,
and `beat` services (in addition to `postgres`/`redis`) — one image
(`Dockerfile`), built once, run five ways via `command:` overrides. This is a
real deploy path, not just the dev database:

```bash
cp .env.example .env              # fill in at minimum PEXELS_API_KEY + NVIDIA_API_KEY
docker compose up -d postgres redis
docker compose run --rm api alembic upgrade head   # once, before first `up` — see the
                                                     # comment in docker-compose.yml for why
                                                     # this can't be baked into a container's
                                                     # own startup (N workers would race it)
docker compose up -d
```

The containers start again by themselves after a restart. Use a current Docker (28 or later): older ones can let
other computers in the same network reach ports that are meant for this computer only.

`http://localhost:8000` as above. `ollama serve` still runs on the host (skip
entirely if using NVIDIA NIM) — it isn't containerized here, since most local
setups already run it that way. The image installs `edge-tts` for you, so
voiceover works out of the box in Docker without a separate install step.

---

## Kids learning app

The same installation can make short lessons for a child of 7 to 9: a video, questions and a paper activity on a topic you
choose or from a list. An AI writes and checks them, a parent approves each one, and the child uses them on a tablet through a
separate app that has no way to the internet. Start with [the family trial, step by step](docs/learning-trial.md). The rules
are in [the build spec](docs/specs/2026-12-learning-p0-build-spec.md).

---

## Using the app

### Generate a guide

1. Enter a **context** — what the reel is about. Be specific: *"5 money habits that helped me save $10k in one year"* beats *"saving money"*.
2. Set a **niche** (e.g. `personal finance`).
3. Choose **platforms** — YouTube Shorts and Instagram Reels are checked by default; TikTok is selectable too, but publishing isn't implemented for it (render/review only — see [Publishing](#publishing) below).
4. Choose **voiceover mode**: `Voiceover` (AI voice), `Music only`, or `Silent`.
5. Pick a **voice** (voiceover mode only) from a curated list of edge-tts neural voices (British/American/Australian/Irish/Indian, male/female) — or leave it on `Default` (`EDGE_VOICE` in `.env`, else `en-GB-RyanNeural`). This only applies when `TTS_PROVIDER=edge`; Kokoro always uses its own default voice.
6. Pick a **text color** for on-screen captions from a curated list (white/yellow/cyan/red/orange/black) — or leave it on `Default` (white).
7. Choose a **target length**: 30s, 45s, 60s, 75s, or 90s.
8. Choose **how the script is written**: `Decide for me`, `I wrote the script: use my words` (your words are used exactly as you wrote them, about 90 s; `[Visual: …]` lines say what to show and are not spoken), or `Write the script for me` (the full LLM path, 2–5 min).
9. Click **Write the script**.

The input is first scored for engagement potential (0–100) and enriched by an LLM if it scores below 60 — skipped automatically when you supply a structured script, since enrichment would drift off topic.

The page polls in the background. When the job completes, a "View guide →" link appears.

### Review the guide

The guide page shows a beat-by-beat production plan for each platform cut (one `Cut` row per selected platform), including:
- Voiceover script per beat
- Stock footage search query per beat (`visual_direction`)
- On-screen text overlays
- Platform caption and hashtags

### Render a video

Click **Render** on any cut. The worker will:
1. Source visuals per beat through a fallback chain: Wikipedia player/subject photos (when a full name is named in the visual direction) → Pexels stock footage → HuggingFace-generated video → HuggingFace-generated image → a black frame as a last resort (see [AI-generated asset fallback](#ai-generated-asset-fallback-huggingface) below)
2. Synthesize voiceover (requires optional TTS install — see below)
3. Mix in background music from your local library, if configured (see [Background music](#background-music-local-library))
4. Use the clips you picked on the page (**See the clips**, then **Another one**), and find the others
5. Change the footage every 2 to 4 seconds, with up to six different clips for one beat
6. Composite clips, text overlays, and audio with MoviePy; a beat naming two people (two resolved photos) renders as a side-by-side 2-up collage instead of cycling sequentially
7. Export a 1080×1920 MP4 at 30 fps, plus a `.srt` caption file (see [Captions](#captions--subtitles))

A progress bar polls every 3 seconds. When rendering completes, the whole cut card is replaced with its editable form — caption, hashtags, the beat table, the hook-variant buttons and the thumbnail picker — around an inline video player, with **Download MP4** and (when captions were produced) **Download captions (.srt)** links underneath. If any beat found no real footage/photo anywhere in the fallback chain, a warning banner lists which beats played as a black screen and tells you to rewrite that scene's visual direction.

The render also samples 4 thumbnail candidate frames and, if the guide cleared the quality gate, generates 3 alternate hook-line variants — both pickable from the `in_review` card (see below).

### Re-render

Renders can be triggered again from `in_review` (click **Re-render** below the video player) or after a failure. This re-sources footage (reusing any beat whose `visual_direction` hasn't changed) and re-runs the full compositing pipeline. A re-render replaces the thumbnail candidates and any picked hook variant's effect wholesale, same as the video file itself.

### Pick a thumbnail or hook variant

While a cut is `in_review`:
- **Thumbnail** — click any of the 4 sampled thumbnail frames shown under the video to make it the cut's thumbnail. The currently chosen one is outlined.
- **Hook alternates** — if hook-variant generation succeeded, up to 3 alternate opening lines are listed above the caption editor. Clicking one swaps beat 0's voiceover script to that line (and re-derives its on-screen text) without a re-render.

Both actions are gated to `in_review` — they're not available once a cut is approved or published.

### Edit and approve

Before the first render, while `in_review`, or after a failure, the caption, hashtags, and every beat field (duration, voiceover script, visual direction, on-screen text) are editable inline. Click **Save changes** to persist an edit, then **Approve** when the cut is ready to render into a final video (or publish, if it's already rendered how you want). Approve asks for confirmation, since an approved cut is not editable — but it is reversible: **Back to review** returns it to `in_review`, up until something has actually been posted.

Each platform gets its own copy of the script, so an edit here applies to this version only. **Copy to the others** writes this version's script, caption and hashtags onto the reel's other versions, skipping any that are already approved or published.

### Publishing

Once a cut is `approved`, click **Publish** (it asks for confirmation — this app cannot take a post down again). The worker will:
1. Enforce the `safe_to_publish` gate — any bound asset (typically a Wikipedia photo without a clear license) blocks the publish with an actionable error instead of risking a copyright issue.
2. Check that the rendered video still matches the cut's current pinned assets and current guide content (a guide edit or re-pin followed by a failed re-render is caught here rather than silently shipping a stale video).
3. Upload via the platform's publisher (YouTube Data API resumable upload, or Instagram Graph API container create/poll/publish) using a caption built from the saved caption plus a Wikipedia attribution block, if any assets need it.
4. Commit the platform's post ID the moment the upload succeeds — a retried publish on an already-posted cut finalizes without re-uploading.

A reel whose generation failed shows the error and a **Write the script again** button, which re-runs enrichment and generation with the same settings rather than making you re-paste the context. A cut that fails to publish lands in `failed` with the real error shown on the card; "Retry publish" tries again without re-rendering (unless the video is now stale relative to the guide, in which case you're asked to re-render first). **TikTok publishing is not implemented on purpose** — `TikTokPublisher.publish()` raises an explicit error; TikTok cuts can be rendered and reviewed but must be uploaded to the platform manually. Once published, the cut card shows views/likes/comments, refreshed automatically every 6 hours (`pull_publish_metrics`) once the platform allows it; before the first pull it shows "checked every 6h".

#### Publishing setup

Publishing to YouTube or Instagram needs OAuth app credentials, connected from **Connected accounts** (linked in the top nav, `/api/credentials`):

1. **YouTube** — register an app at [console.cloud.google.com](https://console.cloud.google.com), enable the YouTube Data API v3, and add `{PUBLIC_BASE_URL}/api/credentials/youtube/callback` as an authorized redirect URI. Set `YOUTUBE_OAUTH_CLIENT_ID` / `YOUTUBE_OAUTH_CLIENT_SECRET` in `.env`.
2. **Instagram** — register an app at [developers.facebook.com](https://developers.facebook.com). You need a Facebook Page linked to an Instagram Business/Creator account. Add `{PUBLIC_BASE_URL}/api/credentials/instagram/callback` as a valid OAuth redirect URI. Set `META_OAUTH_APP_ID` / `META_OAUTH_APP_SECRET` in `.env`.
3. **`PUBLIC_BASE_URL`** must be a real, publicly reachable **HTTPS** URL, not `localhost` — it's used both to build the OAuth redirect URI above and, for Instagram specifically, as the base of the video URL Instagram's Graph API fetches directly from your server (Instagram does not accept an uploaded video body the way YouTube does). For local development, tunnel your server with something like `ngrok http 8000` and set `PUBLIC_BASE_URL` to the generated HTTPS URL. A tunnel makes the login page reachable by anyone, so close it when you are not publishing. Only two things work through it without the login: the OAuth callback, and a signed video link that expires after an hour.
4. Click **Connect** next to each provider on the Connected accounts page to run the OAuth flow; **Disconnect** removes the stored credential (it asks first — reconnecting needs the whole sign-in flow again). A connected card shows the account label and token expiry when known.
5. Credentials are encrypted at rest with `CREDENTIALS_KEY` (a Fernet key) — see the config reference below. Without it, tokens are stored as plaintext with a warning (fine for local dev, not for anything shared).

### Insights

The **Insights** page (linked in the top nav, `/api/insights`) has three sections:

1. **Quality ↔ engagement correlation** — a Pearson *r* between each reel's quality score and its max cut views, always shown together with the sample size (`n = ...`), never *r* alone. It refuses to compute below 5 measured reels, or when either series has zero variance, and always shows a caveat that quality scores cluster near the acceptance threshold by construction, which weakens any correlation this can detect — correlation, not causation.
2. **Top / bottom performers** — a table of your best- and worst-performing published reels by views (combined into one table if you don't have enough data yet for a meaningful split), each row showing quality score, views, and the hook line from whichever cut drew the most views. This is meant to inform performance notes below — raw reel content is never fed back into generation automatically.
3. **Performance notes** — plain-English notes you write yourself (e.g. *"Hooks phrased as a direct question outperform statement hooks"*). Every *active* note is seeded into the standard LLM generation path's feedback from attempt 1 onward (structured-script generation doesn't use this). Invisible Unicode tag characters are stripped from notes, so no hidden tag-character text reaches the model. Toggle a note's checkbox to activate/deactivate it, or click × to delete it — both update immediately.

### Reel list and pipeline panel

`GET /api/reels` lists every reel with status, per-cut platform badges, latest quality score, and max views, filterable by status (`?status=failed`) so a reel that needs attention is findable without reading the whole list. Clicking into a reel (`GET /api/reels/{id}`) shows a pipeline cost/latency/quality panel sourced from `StageEvent` rows (one per LLM stage, however many calls it made, plus each render's composite stage and every asset-generation call and publish-adjacent call this reel has made), followed by each cut's card.

---

## Voiceover

`TTS_PROVIDER` defaults to `edge` — Microsoft Edge neural voices, free, no GPU, Python 3.14 compatible:

```bash
.venv/bin/pip install edge-tts
```

If `edge-tts` is not installed the provider falls back to `SilentProvider`, which emits a
1-second silence stub per beat and logs a warning. Renders still complete, but with no audio.

Synthesized audio is cached by `sha256(voice + rate + text)`. A reel has one speaking
speed: if all beats together are more than 15% longer or shorter than planned, `fit_to_length()` makes
them all again at one adjusted rate (clamped ±25%).

Per-reel voice selection (the **Voice** dropdown on the create-reel form) only applies to the `edge` provider — its curated voice IDs (e.g. `en-US-JennyNeural`) are a different namespace than Kokoro's (e.g. `af_heart`), so a chosen edge voice is never forwarded to Kokoro.

On-screen captions show every spoken word, each piece on its own word times from edge-tts. If you write your own on-screen lines for a beat, those are shown instead.

**Kokoro** (`TTS_PROVIDER=kokoro`) is an alternative local neural TTS. Unlike edge-tts it sends
nothing anywhere — the model runs on this machine. It needs no torch, and runs on any Python this
project does (kokoro-onnx declares < 3.15).

Three things it does **not** do, all worth knowing before you set it:

- **It does not cover the kids' app.** `TTS_PROVIDER` governs reel narration only; lesson narration
  constructs edge-tts directly and never reads the setting, so a lesson's text still goes to
  Microsoft. That is the wrong way round for privacy and is tracked as `K-22` — not a one-line
  change, because a lesson's audio is content-hashed into its package and the package's rights
  metadata names the voice, so switching voices remints every released lesson.
- **It has no speaking-rate control**, so the `fit_to_length` pass that holds a reel near its target
  length is skipped and a 30 s guide renders at whatever the voice takes (`K-23`).
- **It does not work in the Docker image**, which installs neither the extra nor the model files —
  a container falls back to edge-tts even with `TTS_PROVIDER=kokoro` in `.env`.

```bash
.venv/bin/pip install -e ".[tts,captions]"  # kokoro-onnx (onnxruntime, no torch); captions = Whisper, for the check below
.venv/bin/pip install --no-deps -r overrides.txt   # any install puts the old Pillow back — see that file

mkdir -p data/kokoro                        # the two model files, ~350 MB, not in the repo
B=https://github.com/thewh1teagle/kokoro-onnx/releases/download/model-files-v1.0
curl -fsSL --retry 3 -o data/kokoro/kokoro-v1.0.onnx "$B/kokoro-v1.0.onnx"
curl -fsSL --retry 3 -o data/kokoro/voices-v1.0.bin   "$B/voices-v1.0.bin"

# The bytes this project was tested against, and what CI checks. NOT an upstream attestation:
# GitHub publishes no digest for either asset, and voices-v1.0.bin was re-uploaded 12 days after
# that tag was first published — a release tag is mutable, so pin the bytes yourself.
cd data/kokoro && shasum -a 256 -c <<'SUMS' && cd -
7d5df8ecf7d4b1878015a32686053fd0eebe2bc377234608764cc0ef3636a6c5  kokoro-v1.0.onnx
bca610b8308e8d99f32e6fe4197e7ec01679264efed0cac9140fe9c29f1fbf7d  voices-v1.0.bin
SUMS
```

`KOKORO_MODEL_DIR` points elsewhere if you keep them outside the repo (`data/` is git-ignored).
kokoro-onnx's own error message names `model-files-v1.1/voices-v1.0.bin`; the `v1.0` tag above
carries both assets and is what the digests match, so don't "fix" it to match the library.

With the package missing, the files missing, or the files present but far too small — which is what
a cut-off download leaves behind — `TTS_PROVIDER=kokoro` falls back to edge-tts and says which of
the two is at fault. A right-sized but *corrupt* model is the one case it cannot catch early: that
raises inside onnxruntime at the first beat (`K-25`).

The per-reel **Voice** dropdown does not apply: Kokoro always uses its own default (`af_heart`),
because its voice IDs are a different namespace from edge's. To hear it for yourself:

```bash
.venv/bin/pytest -m kokoro_audio           # synthesizes real audio, then transcribes it back
```

That test is deselected by default and CI runs it as its own job. It checks intelligibility by
running Whisper over the output rather than asserting a duration, since a buzz of the right length
would pass that — which is also why it needs `.[captions]`.

---

## Captions / subtitles

Whisper transcription (see below) is optional, but when it's available the compositor uses the word-level timestamps to also write a `.srt` file alongside the MP4 — downloadable from the cut card once a render completes (**Download captions (.srt)**). Without Whisper, timing falls back to a proportional, sentence-based estimate, which also still produces an `.srt`.

If a YouTube cut is published and has a caption file, `YouTubePublisher` makes one best-effort attempt to upload it via the YouTube Captions API (`captions.insert`) right after the video upload succeeds — this never fails the publish itself if it doesn't work, it's recorded as its own instrumentation event either way. This requires the `youtube.force-ssl` OAuth scope in addition to `youtube.upload`; if you connected YouTube before this was added, disconnect and reconnect to pick up the wider grant.

---

## Optional: Word-level captions with Whisper

```bash
.venv/bin/pip install -e ".[captions]"
.venv/bin/pip install --no-deps -r overrides.txt
# ffmpeg must be on PATH
```

When installed, the compositor transcribes each beat's audio and drives on-screen text timing from
word-level timestamps instead of proportional word-count estimates, and produces the `.srt` caption
file from the same transcription pass. Without it, timing falls back to proportional automatically
and captions are still produced from the fallback sentence-split — no configuration needed either way.

---

## AI-generated asset fallback (HuggingFace)

When a beat's visual direction finds nothing on Wikipedia or Pexels, set `HUGGINGFACE_API_KEY` in `.env` to let the asset sourcer generate media instead of falling straight to a black frame:

```env
HUGGINGFACE_API_KEY=your_key_here
```

- `HuggingFaceVideoSource` generates a short clip with LTX-Video (`HUGGINGFACE_VIDEO_MODEL`, default `Lightricks/LTX-Video`).
- `HuggingFaceImageSource` generates a static image with FLUX.1-schnell (`HUGGINGFACE_IMAGE_MODEL`, default `black-forest-labs/FLUX.1-schnell`) as a further fallback if video generation also comes up empty.
- Full chain per beat: **Wikipedia → Pexels → HF Video → HF Image → black frame**.
- Both HF sources cache results locally by prompt fingerprint, so repeated/re-renders don't re-generate the same asset.
- Generation cost is tracked per call (not per cache hit) as `StageEvent` rows, visible in a reel's pipeline panel, using `HUGGINGFACE_PRICE_PER_IMAGE` / `HUGGINGFACE_PRICE_PER_VIDEO_SECOND` — both default to `0.0` (cost tracking inert) until you set them from your actual HF billing plan.
- All HF-generated assets are marked `safe_to_publish=True`.

---

## Background music (local library)

Reel Maker does not call any paid music API — `music_cue` (a short mood description per guide, e.g. "tense, minimal") is matched by keyword overlap against filenames in a local directory you populate yourself:

```env
MUSIC_LIBRARY_DIR=./data/music
```

Drop royalty-free tracks there with mood words in the filename, e.g. `tense_minimal_01.mp3`, `upbeat_energetic_02.mp3` — sourced yourself from somewhere like Pixabay's music page (browser-only, no API), the Free Music Archive, or your own library. An empty or missing directory just means no music gets mixed in, same as today. When a track matches, the render mixes it in with sidechain ducking under the voiceover (or a plain lower-volume mix when there's no voiceover track).

---

## Configuration reference

All values are read from `.env` (or environment variables). Defaults below are the real `pydantic-settings` field defaults in `api/config.py`.

| Variable | Default | Description |
|---|---|---|
| `DATABASE_URL` | `postgresql+psycopg2://reelmaker:reelmaker@localhost:5432/reelmaker` | Postgres connection string (explicit `+psycopg2` driver — the project depends on `psycopg2-binary`, not `psycopg` v3) |
| `REDIS_URL` | `redis://localhost:6379/0` | Celery broker and result backend |
| `LLM_BASE_URL` | `http://localhost:11434/v1` | OpenAI-compatible LLM endpoint (Ollama). A URL containing "nvidia" is billed as NVIDIA; `NVIDIA_API_KEY` is sent to it only over https to `nvidia.com` or a subdomain (for a gateway that needs the key, set `NVIDIA_BASE_URL`, `USE_NVIDIA_FOR_GENERATION=true` and `NVIDIA_GENERATION_MODEL`) |
| `LLM_MODEL` | `qwen3:14b` | Main model for full guide generation and visuals prompts |
| `LLM_ENRICHMENT_MODEL` | `qwen3:14b` | Local model for enrichment + quality judge |
| `NVIDIA_API_KEY` | *(empty)* | When set, enrichment + judge calls route to NVIDIA NIM instead of local Ollama |
| `NVIDIA_BASE_URL` | `https://integrate.api.nvidia.com/v1` | NVIDIA NIM API base URL |
| `NVIDIA_ENRICHMENT_MODEL` | `nvidia/nemotron-3.5-super-vl-120b-a12b` | Hosted enrichment/judge model |
| `NVIDIA_GENERATION_MODEL` | `nvidia/nemotron-3.5-super-vl-120b-a12b` | Hosted generation model |
| `USE_NVIDIA_FOR_GENERATION` | `false` | Route main guide generation to NVIDIA NIM too (higher measured quality, 81/100 vs 50/100) |
| `TTS_PROVIDER` | `edge` | `edge` (needs `edge-tts`), `kokoro` (needs `.[tts]` + the model download), or `silent` |
| `KOKORO_MODEL_DIR` | `./data/kokoro` | Where `kokoro-v1.0.onnx` and `voices-v1.0.bin` live |
| `ASSET_STORE_DIR` | `./data/assets` | Where footage clips, photos, and TTS cache are stored |
| `KEEP_UNUSED_FILES_DAYS` | `90` | Downloaded clips and photos and voice files that no render used for so long are removed, and had again by the next render that needs them (a clip you did not pick yourself may then be another one, and if Pexels finds nothing any more, the scene goes on to the AI-made pictures, which can cost money, when you have set a key for them). Finished videos, AI-made pictures and everything of the kids' app stay. `0` keeps everything |
| `VIDEO_STORE_DIR` | `./data/videos` | Where rendered MP4s, thumbnails, and caption files are stored |
| `PEXELS_API_KEY` | *(empty)* | Stock footage; next in the fallback chain is HuggingFace, then a black frame |
| `PIXABAY_API_KEY` | *(empty)* | Reserved, not yet wired in — Pixabay's public REST API has no documented Music endpoint; see Background music above |
| `HUGGINGFACE_API_KEY` | *(empty)* | Enables AI-generated video/image fallback when Wikipedia and Pexels find nothing — see above |
| `HUGGINGFACE_IMAGE_MODEL` | `black-forest-labs/FLUX.1-schnell` | Model for HF image generation |
| `HUGGINGFACE_VIDEO_MODEL` | `Lightricks/LTX-Video` | Model for HF video generation |
| `HUGGINGFACE_PRICE_PER_IMAGE` | `0.0` | USD per HF image generation, for cost tracking — set from your real HF billing plan |
| `HUGGINGFACE_PRICE_PER_VIDEO_SECOND` | `0.0` | USD per second of HF video generation, for cost tracking |
| `MUSIC_LIBRARY_DIR` | `./data/music` | Local royalty-free music library for background mixing — see above |
| `MAX_PAID_LLM_CALLS_PER_REEL` | `20` | Hard ceiling on paid (NVIDIA NIM) LLM stages per reel (a metered stage counts once, however many calls it makes), as a backstop against a stuck retry loop |
| `NVIDIA_PRICE_PER_1M_INPUT_TOKENS` | `0.0` | USD per 1M input tokens for NVIDIA NIM cost tracking — set from your real billing plan |
| `NVIDIA_PRICE_PER_1M_OUTPUT_TOKENS` | `0.0` | USD per 1M output tokens for NVIDIA NIM cost tracking |
| `CREDENTIALS_KEY` | *(empty)* | Fernet key encrypting `credentials.token_blob`/`refresh_token_blob`; plaintext with a warning when blank |
| `APP_PASSWORD` | _(blank)_ | **Required.** Login for the whole web app, 16+ characters. API and workers must share it |
| `PUBLIC_BASE_URL` | `http://localhost:8000` | Publicly reachable HTTPS URL for this server — builds the OAuth redirect URI and, for Instagram, the video URL it fetches. Required for real OAuth/Instagram publishing — see Publishing setup above |
| `YOUTUBE_OAUTH_CLIENT_ID` | *(empty)* | YouTube Data API OAuth client ID |
| `YOUTUBE_OAUTH_CLIENT_SECRET` | *(empty)* | YouTube Data API OAuth client secret |
| `META_OAUTH_APP_ID` | *(empty)* | Meta/Instagram Graph API OAuth app ID |
| `META_OAUTH_APP_SECRET` | *(empty)* | Meta/Instagram Graph API OAuth app secret |
| `EVALUATOR_AXIS_WEIGHT_MULTIPLIERS` | `{}` | JSON object scaling individual evaluator axis deductions, e.g. `'{"insight": 0.5}'` — a manual lever informed by the Insights correlation data, not auto-tuned |

---

## Development

```bash
# Run all tests (6403; 2 more — `golden` and `kokoro_audio` — are deselected by default)
.venv/bin/pytest

# Run the golden-reel smoke test too (real edge-tts + real ffmpeg, ~20s, needs network)
.venv/bin/pytest -m golden

# Single test
.venv/bin/pytest tests/test_foo.py::test_bar -s

# Create a new Alembic migration after changing models.py
.venv/bin/alembic revision --autogenerate -m "describe the change"
.venv/bin/alembic upgrade head
```

See [`docs/architecture.md`](docs/architecture.md) for a full technical deep-dive, [`docs/api.md`](docs/api.md) for every HTTP endpoint, [`docs/data-model.md`](docs/data-model.md) for the full schema and state machines, [`docs/roadmap.md`](docs/roadmap.md) for what's shipped, and [`docs/backlog.md`](docs/backlog.md) for what is known and not fixed.
