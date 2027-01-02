import re

from pydantic import model_validator
from pydantic_settings import BaseSettings


class Settings(BaseSettings):
    # Login for the whole web app (api/auth.py). Blank or under 16 characters means every
    # request is refused — there is no unauthenticated mode.
    app_password: str = ""

    # Explicit +psycopg2 driver — the project depends on psycopg2-binary specifically,
    # not psycopg (v3). A bare "postgresql://" scheme leaves SQLAlchemy to pick a
    # default dialect, and newer SQLAlchemy releases default that to psycopg (v3) if
    # nothing forces otherwise — breaking with ModuleNotFoundError: No module named
    # 'psycopg' in any environment (e.g. fresh CI installs, no lockfile) that only has
    # psycopg2-binary installed, as this repo's pyproject.toml specifies.
    database_url: str = "postgresql+psycopg2://reelmaker:reelmaker@localhost:5432/reelmaker"
    redis_url: str = "redis://localhost:6379/0"

    llm_base_url: str = "http://localhost:11434/v1"
    llm_model: str = "qwen3:14b"
    # Enrichment/judge calls use this model — defaults to local qwen3:14b.
    # Set NVIDIA_API_KEY to route these calls to NVIDIA NIM instead.
    llm_enrichment_model: str = "qwen3:14b"

    # NVIDIA NIM — if set, enrichment + judge calls use the hosted API.
    # Get a key at build.nvidia.com. Leave blank to use local Ollama.
    nvidia_api_key: str = ""
    nvidia_base_url: str = "https://integrate.api.nvidia.com/v1"
    nvidia_enrichment_model: str = "nvidia/nemotron-3.5-super-vl-120b-a12b"
    # Set to route main guide generation through NVIDIA NIM instead of local Ollama.
    # Recommended: same model as enrichment, or a capable alternative.
    nvidia_generation_model: str = "nvidia/nemotron-3.5-super-vl-120b-a12b"
    use_nvidia_for_generation: bool = False

    # "edge" (edge-tts, default) | "kokoro" (local, needs .[tts] + the model files) | "silent"
    tts_provider: str = "edge"
    # The voice of reels that did not choose one; a name from engine/render/tts.py::CURATED_EDGE_VOICES.
    edge_voice: str = ""
    asset_store_dir: str = "./data/assets"
    # Downloaded clips and voice files that no render used for so many days are removed
    # (engine/render/stored_files.py). 0 keeps everything.
    keep_unused_files_days: int = 90
    video_store_dir: str = "./data/videos"
    # Pictures and audio of learning packages, named by SHA-256 (engine/learning/packages.py).
    learning_media_dir: str = "./data/learning"
    # Daily backups, and the key of each child's part of them (engine/learning/backup.py). Two
    # separate folders: whoever copies the backups must not get the keys with them.
    learning_backup_dir: str = "./data/learning-backups"
    learning_keys_dir: str = "./data/learning-keys"
    # Where the lesson-video fonts live. The Dockerfile and CI install them here; point it elsewhere
    # on a machine whose fonts are somewhere else (see engine/learning/lesson_video.py).
    learning_fonts_dir: str = "/usr/share/fonts/truetype"
    # Where KokoroProvider's two model files live (kokoro-v1.0.onnx, voices-v1.0.bin). They are ~350
    # MB together and not in the repo; see README's TTS section for the download. With them absent,
    # TTS_PROVIDER=kokoro falls back to edge-tts and says so.
    kokoro_model_dir: str = "./data/kokoro"
    # The only host name the child app answers to (api/child_app.py), e.g. "my-computer.local".
    learning_child_host: str = "localhost"
    # Decides when a new learning day starts.
    household_timezone: str = "Asia/Kolkata"

    pexels_api_key: str = ""
    # Reserved for a future Pixabay source — Pixabay's public REST API has only
    # ever documented Images and Video search endpoints, never Music/Audio, so
    # there's nothing to safely wire this key up to yet. See music_library_dir
    # for how background music is actually sourced today.
    pixabay_api_key: str = ""
    huggingface_api_key: str = ""
    huggingface_image_model: str = "black-forest-labs/FLUX.1-schnell"
    huggingface_video_model: str = "Lightricks/LTX-Video"

    # Cost estimation for StageEvent.cost_usd — HuggingFace Inference API asset
    # generation. HF billing varies by plan and hardware tier, not a fixed public
    # rate, so — same policy as nvidia_price_per_1m_*_tokens above — these default
    # to 0 (cost tracking inert) until set from your actual HF billing plan.
    huggingface_price_per_image: float = 0.0
    huggingface_price_per_video_second: float = 0.0

    # Local royalty-free music library, matched against each beat's music_cue by
    # filename keyword overlap (see engine/render/asset_sourcer.py::LocalMusicSource).
    # Populate it yourself — e.g. tracks from Pixabay's website (pixabay.com/music,
    # browser-only, no API), Free Music Archive, or your own library. Filenames
    # should include mood words, e.g. "tense_minimal_01.mp3", "upbeat_energetic_02.mp3".
    # Empty/missing directory means no music is mixed in — same as today.
    music_library_dir: str = "./data/music"

    # Hard ceiling on paid (NVIDIA NIM) LLM stages per reel: metered stages billed as
    # NVIDIA (engine/generation/metered_llm.py), not individual calls. A single
    # successful run already records several (more when the structured path falls
    # through to standard); this exists to stop a stuck Celery retry loop or a pathological prompt
    # from compounding that across repeated task attempts with no limit at all.
    max_paid_llm_calls_per_reel: int = 20

    # Cost estimation for StageEvent.cost_usd — USD per 1M tokens for NVIDIA NIM calls.
    # NIM rates vary by model and billing plan and change over time, so we don't ship a
    # guessed number here: both default to 0 (cost tracking inert) until set from your
    # actual NVIDIA billing plan. Local Ollama calls are always free (self-hosted).
    nvidia_price_per_1m_input_tokens: float = 0.0
    nvidia_price_per_1m_output_tokens: float = 0.0

    # 32-byte URL-safe base64 key for Fernet credential encryption.
    # Generate with: python -c "from cryptography.fernet import Fernet; print(Fernet.generate_key().decode())"
    # Leave blank in dev — tokens are stored as plaintext with a warning.
    credentials_key: str = ""

    # Publicly reachable base URL for this server — used to build the OAuth
    # redirect_uri (must match a URI registered with each provider's app) and,
    # for Instagram, the video URL the platform fetches from. Instagram's Graph
    # API requires a real public HTTPS URL; localhost/NAT alone will not work
    # for Instagram publishing even with valid credentials.
    public_base_url: str = "http://localhost:8000"

    # OAuth — YouTube Data API. Register an app at console.cloud.google.com,
    # enable the YouTube Data API v3, and add {public_base_url}/api/credentials/
    # youtube/callback as an authorized redirect URI.
    youtube_oauth_client_id: str = ""
    youtube_oauth_client_secret: str = ""

    # OAuth — Instagram publishing via the Meta Graph API. Register an app at
    # developers.facebook.com; requires a Facebook Page linked to an Instagram
    # Business/Creator account, and add {public_base_url}/api/credentials/
    # instagram/callback as a valid OAuth redirect URI.
    meta_oauth_app_id: str = ""
    meta_oauth_app_secret: str = ""

    # Per-axis scoring multipliers for score_guide()'s 17-axis rule scorer. Keys are axis
    # names as used in evaluator.py's internal deduction tracking (see docs/evaluation.md
    # for the full axis list); a multiplier scales that axis's deduction before the final
    # sum. Empty by default — every axis behaves exactly as it does today until an axis
    # name is added here. This is a manual lever informed by docs/specs/2026-09-phase5-
    # quality-engagement-feedback.md §2's correlation data, not an auto-tuned weight — no
    # code in this repo derives these values statistically. First dict-typed Settings
    # field — pydantic-settings parses it from its env var as JSON, e.g.
    # EVALUATOR_AXIS_WEIGHT_MULTIPLIERS='{"insight": 0.5}'.
    evaluator_axis_weight_multipliers: dict[str, float] = {}

    # Set by docker-compose.yml: inside a container "localhost" is the container, and the computer has this name. So an
    # Ollama that runs on the computer is found with the same .env as without Docker.
    computer_from_container: str = ""

    @model_validator(mode="after")
    def _ollama_on_this_computer(self):
        if self.computer_from_container:
            self.llm_base_url = re.sub(r"^(https?://)(?:localhost|127\.0\.0\.1)(?=[:/]|$)", rf"\g<1>{self.computer_from_container}", self.llm_base_url)
        return self

    model_config = {"env_file": ".env", "env_file_encoding": "utf-8"}


settings = Settings()
