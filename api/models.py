import enum
from datetime import datetime, timezone

from sqlalchemy import (
    Boolean, Column, Date, Float, ForeignKey, ForeignKeyConstraint, Index, Integer, JSON, String, Text,
    DateTime, Enum as SAEnum, UniqueConstraint, func, text,
)
from sqlalchemy import false as sql_false
from sqlalchemy.orm import DeclarativeBase, deferred, relationship, undefer

from api.crypto import Encrypted


def _now():
    return datetime.now(timezone.utc)


class Base(DeclarativeBase):
    pass


class ReelStatus(str, enum.Enum):
    draft = "draft"
    enriching = "enriching"
    generating = "generating"
    guide_ready = "guide_ready"
    failed = "failed"


class CutPlatform(str, enum.Enum):
    youtube_shorts = "youtube_shorts"
    instagram_reels = "instagram_reels"
    tiktok = "tiktok"


class CutStatus(str, enum.Enum):
    draft = "draft"
    rendering = "rendering"
    in_review = "in_review"
    approved = "approved"
    scheduled = "scheduled"
    publishing = "publishing"
    published = "published"
    failed = "failed"


class JobType(str, enum.Enum):
    enrich = "enrich"
    generate = "generate"
    render = "render"
    publish = "publish"


class JobStatus(str, enum.Enum):
    pending = "pending"
    running = "running"
    done = "done"
    failed = "failed"


class Reel(Base):
    __tablename__ = "reels"

    id = Column(Integer, primary_key=True)
    context = Column(Text, nullable=False)
    enriched_context = Column(Text, nullable=True)
    niche = Column(String(255))
    voiceover_mode = Column(String(50), default="voiceover")
    # Edge-tts voice name from engine/render/tts.py::CURATED_EDGE_VOICES, or None to use
    # EdgeTTSProvider.DEFAULT_VOICE. Only applies when TTS_PROVIDER=edge (the default) — see
    # get_tts_provider()'s docstring for why Kokoro doesn't get a per-reel voice choice.
    tts_voice = Column(String(100), nullable=True)
    # On-screen text color from engine/render/compositor.py::CURATED_TEXT_COLORS, or None
    # for DEFAULT_TEXT_COLOR ("white"). Not free text/hex — see CURATED_TEXT_COLORS'
    # docstring: an unvalidated value here is an ffmpeg drawtext filter-graph injection
    # point, not just a rendering-quality one.
    text_color = Column(String(20), nullable=True)
    status = Column(SAEnum(ReelStatus), default=ReelStatus.draft, nullable=False)
    created_at = Column(DateTime(timezone=True), default=_now)
    updated_at = Column(DateTime(timezone=True), default=_now, onupdate=_now)

    cuts = relationship("Cut", back_populates="reel", cascade="all, delete-orphan")
    jobs = relationship("Job", back_populates="reel", cascade="all, delete-orphan")


class Cut(Base):
    __tablename__ = "cuts"

    id = Column(Integer, primary_key=True)
    reel_id = Column(Integer, ForeignKey("reels.id"), nullable=False)
    platform = Column(SAEnum(CutPlatform), nullable=False)
    target_length_s = Column(Float)
    guide = Column(JSON)
    caption = Column(Text)
    hashtags = Column(JSON)
    video_path = Column(String(500))
    thumbnail_path = Column(String(500))
    # All candidate frames written by the last render; thumbnail_path is whichever one is
    # currently chosen (candidates[0] by default — see engine/render/compositor.py).
    thumbnail_candidates = Column(JSON)
    # Alternate opening-line text for the hook beat, generated once per guide
    # (worker/tasks/generate.py) so the operator can swap it in without a full regeneration.
    hook_variants = Column(JSON)
    # 0-indexed beat indices where resolve_beat_assets()'s whole Wikipedia -> Pexels ->
    # HF Video -> HF Image chain came up empty and the compositor rendered a black frame
    # for that beat's full duration. None/empty when every beat got real footage.
    # Written by engine/render/render_output.py::record() (called by render_cut); a re-render
    # replaces it wholesale. See
    # engine/render/asset_sourcer.py's fallback chain and docs/roadmap.md's Phase 7
    # asset_sourcer visibility item — this is operator-visible so a black-frame reel
    # doesn't silently report `done`.
    black_frame_beat_indices = Column(JSON)
    # Fingerprint (sha256, see engine/render/render_output.py::compute_pins_fingerprint) of
    # the CutAsset pins that built the CURRENTLY-STORED video_path, snapshotted at the moment
    # a render succeeds. None means either "not yet rendered" or "rendered before this column
    # existed" (a legacy row — see the None-means-skip rollout note in Key conventions).
    # engine/publish/gate.py::assert_video_matches_pins() compares this against a freshly
    # computed fingerprint at publish time to detect a re-render that re-pinned assets and
    # then failed before video_path caught up — see docs/roadmap.md's "safe_to_publish gate
    # checks the current pins, not the video that will ship" entry and
    # docs/specs/2026-09-video-pins-staleness-gate-system-design.md.
    rendered_pins_fingerprint = Column(String(64))
    # Fingerprint (sha256, see engine/render/render_output.py::compute_guide_fingerprint)
    # of the `guide` dict that built the CURRENTLY-STORED video_path, snapshotted at the
    # moment a render succeeds — the sibling of rendered_pins_fingerprint above, but for the
    # guide's own content (vo_script/on_screen_text/etc.) rather than which assets are bound.
    # None means "not yet rendered" or "rendered before this column existed" (same rollout-
    # safety semantics). Closes the "'Retry publish' on a failed cut can ship a stale
    # pre-edit video" Open Issues item: an operator can edit `guide` (PATCH /cuts/{id}, or a
    # hook-variant swap) only while a cut sits in "in_review", then trigger a re-render that
    # FAILS — video_path still points at the PRE-EDIT file, while `guide` already reflects
    # the edit. engine/publish/gate.py::assert_video_matches_guide() compares this against a
    # fresh fingerprint of the current `guide` at publish time. See
    # docs/specs/2026-09-stale-video-on-failed-rerender-system-design.md.
    rendered_guide_fingerprint = Column(String(64))
    # Path to the SRT caption file written alongside the MP4 by composite_cut(), or None
    # when there was nothing to caption (e.g. silent voiceover_mode) or the cut predates
    # this feature. Written by engine/render/render_output.py::record() (called by render_cut); a
    # re-render replaces it wholesale, same policy
    # as thumbnail_candidates/video_path/black_frame_beat_indices. See
    # engine/render/srt.py and docs/roadmap.md Phase 5 item 5d.
    subtitle_path = Column(String(500))
    duration_s = Column(Float)
    status = Column(SAEnum(CutStatus), default=CutStatus.draft, nullable=False)
    # Nothing is published unapproved. `status` alone cannot carry that: a cut reaches `failed` both
    # from a failed publish (it WAS approved) and from a failed re-render (it may never have been),
    # and in the second case it still holds the previous render's video_path. Set only by
    # approve_cut; cleared by anything that sends the cut back toward editing (unapprove, a new
    # render). Checked by trigger_publish and again by publish_cut before any upload.
    approved_at = Column(DateTime(timezone=True))
    published_at = Column(DateTime(timezone=True))
    platform_post_id = Column(String(255))

    # Latest known engagement snapshot — not a time series (see docs/roadmap.md
    # Phase 5 for that). Populated by worker/tasks/metrics.py::pull_publish_metrics,
    # a periodic beat task; None until that task has run at least once for this cut.
    views = Column(Integer)
    likes = Column(Integer)
    comments = Column(Integer)
    metrics_updated_at = Column(DateTime(timezone=True))

    reel = relationship("Reel", back_populates="cuts")
    cut_assets = relationship("CutAsset", back_populates="cut", cascade="all, delete-orphan")


class CutMetricSnapshot(Base):
    """One row per pull_publish_metrics() reading for a cut -- an append-only history
    alongside Cut.views/likes/comments above (unchanged, still the single "latest
    known" source every existing reader uses -- reel list, insights, correlation,
    the cut card). Modeled on StageEvent's own shape: a plain FK-bearing log table,
    no relationship/back_populates declared (queried directly, not via a
    Cut.metric_snapshots collection), since nothing in this codebase needs one.

    Stores the FETCH's raw, possibly-partial values (each field individually None
    when that specific pull didn't return it) -- never the post-merge, forward-
    filled Cut columns. A pull that's missing one metric (e.g. the Instagram
    metric-name-drift case engine/publish/metrics.py::InstagramMetricsFetcher
    already detects) must not fabricate a history data point for the missing
    field by carrying forward the last known value under a new timestamp -- that
    would corrupt a future trend line with a false flat segment. Closes the
    "pull_publish_metrics() overwrites rather than accumulates a time series"
    Open Issues item; no consumer for this table exists yet -- see
    docs/specs/2026-09-metrics-history-system-design.md.
    """
    __tablename__ = "cut_metric_snapshots"

    id = Column(Integer, primary_key=True)
    cut_id = Column(Integer, ForeignKey("cuts.id"), nullable=False)
    views = Column(Integer)
    likes = Column(Integer)
    comments = Column(Integer)
    recorded_at = Column(DateTime(timezone=True), default=_now, server_default=func.now(), nullable=False)


class Asset(Base):
    __tablename__ = "assets"

    id = Column(Integer, primary_key=True)
    type = Column(String(50))
    source = Column(String(100))
    source_ref = Column(String(255))
    local_path = Column(String(500))
    license = Column(String(255))
    license_url = Column(String(500))
    attribution = Column(Text)
    safe_to_publish = Column(Boolean, default=False)
    created_at = Column(DateTime(timezone=True), default=_now)

    cut_assets = relationship("CutAsset", back_populates="asset")


class CutAsset(Base):
    __tablename__ = "cut_assets"
    __table_args__ = (
        UniqueConstraint("cut_id", "beat_index", "order_in_beat", name="uq_cut_beat_order"),
    )

    id = Column(Integer, primary_key=True)
    cut_id = Column(Integer, ForeignKey("cuts.id"), nullable=False)
    asset_id = Column(Integer, ForeignKey("assets.id"), nullable=False)
    role = Column(String(100))
    beat_index = Column(Integer, nullable=False, default=0)
    order_in_beat = Column(Integer, nullable=False, default=0)
    resolved_from = Column(String(16))  # sha256(visual_direction)[:16]
    start_s = Column(Float)
    end_s = Column(Float)

    cut = relationship("Cut", back_populates="cut_assets")
    asset = relationship("Asset", back_populates="cut_assets")


class Job(Base):
    __tablename__ = "jobs"

    id = Column(Integer, primary_key=True)
    type = Column(SAEnum(JobType), nullable=False)
    reel_id = Column(Integer, ForeignKey("reels.id"))
    cut_id = Column(Integer, ForeignKey("cuts.id"))
    status = Column(SAEnum(JobStatus), default=JobStatus.pending, nullable=False)
    progress = Column(Integer, default=0)
    error = Column(Text)
    attempts = Column(Integer, default=0)
    # How many times the reaper has resumed this row (worker/tasks/maintenance.py's
    # _RESUMABLE_TASKS budget check) and the fencing counter bumped on every pending->running
    # claim (worker/tasks/common.py's job_task) — see CLAUDE.md's Key conventions entry on the
    # fencing-token mechanism for why both are server_default="0", not a nullable legacy column.
    reaper_resumes = Column(Integer, default=0, nullable=False, server_default="0")
    claim_token = Column(Integer, default=0, nullable=False, server_default="0")
    started_at = Column(DateTime(timezone=True))
    heartbeat_at = Column(DateTime(timezone=True))
    meta = Column(JSON, default=dict)
    created_at = Column(DateTime(timezone=True), default=_now)
    updated_at = Column(DateTime(timezone=True), default=_now, onupdate=_now)

    reel = relationship("Reel", back_populates="jobs")


class StageEvent(Base):
    """Instrumentation record for one stage of the generation or render pipeline."""
    __tablename__ = "stage_events"

    id = Column(Integer, primary_key=True)
    reel_id = Column(Integer, ForeignKey("reels.id"), nullable=False)
    cut_id = Column(Integer, ForeignKey("cuts.id"))
    stage = Column(String(50), nullable=False)
    provider = Column(String(100))
    model_name = Column(String(255))
    latency_ms = Column(Integer)
    tokens_in = Column(Integer)
    tokens_out = Column(Integer)
    cost_usd = Column(Float)
    attempt = Column(Integer)
    score = Column(Integer)
    ok = Column(Boolean, default=True)
    detail = Column(JSON, default=dict)
    created_at = Column(DateTime(timezone=True), default=_now)


class PerformanceNote(Base):
    """Operator-written, plain-English note synthesizing past reel performance
    (e.g. "Hooks phrased as a direct question outperform statement hooks — lean
    into that"). Every *active* note is seeded into generate_guide's
    prior_feedback on the standard LLM path — see worker/tasks/generate.py and
    docs/specs/2026-09-phase5-quality-engagement-feedback.md §3. Deliberately
    plain text, human-curated: no raw past-reel content is ever auto-injected,
    only what the operator chose to write after reviewing the /api/insights
    top/bottom performer report."""
    __tablename__ = "performance_notes"

    id = Column(Integer, primary_key=True)
    text = Column(Text, nullable=False)
    active = Column(Boolean, default=True, nullable=False)
    created_at = Column(DateTime(timezone=True), default=_now)


class Credential(Base):
    __tablename__ = "credentials"

    id = Column(Integer, primary_key=True)
    provider = Column(String(100), nullable=False)
    account_label = Column(String(255))
    # deferred: SQLAlchemy would otherwise decrypt BOTH columns whenever a Credential row is
    # loaded, so a rotated/removed CREDENTIALS_KEY made every query touching a Credential
    # raise ValueError — including the list page, disconnect and the OAuth callback that
    # the "re-authenticate" error message sends the operator to. Deferred, they are only
    # decrypted where a token is actually read (publishers/metrics), which is where the
    # clear ValueError belongs. Assigning a new value never loads (or decrypts) the old one.
    token_blob = deferred(Column(Encrypted))
    refresh_token_blob = deferred(Column(Encrypted))
    # Provider-specific ID discovered during OAuth that isn't a scope — e.g. the
    # Instagram Business Account ID behind a connected Facebook Page, or a
    # YouTube channel ID. Publishers read this to know what to post to.
    provider_account_id = Column(String(255))
    scopes = Column(JSON)
    expires_at = Column(DateTime(timezone=True))


def credential_token_loaders():
    """Load options for code that is about to USE a credential's tokens.

    token_blob/refresh_token_blob are deferred (see Credential), so a publisher's first read
    of one would otherwise lazy-load it — autobeginning a transaction that stays open for the
    whole upload/HTTP call, after the worker deliberately committed to avoid exactly that.
    Pass these to the query that loads the credential so the tokens are decrypted up front,
    where a stale CREDENTIALS_KEY raises its clear ValueError before any network call:

        db.query(Credential).options(*credential_token_loaders())...
    """
    return (undefer(Credential.token_blob), undefer(Credential.refresh_token_blob))


class LearningPackage(Base):
    """One lesson or one question. `content` never changes after import: `code` is its hash."""
    __tablename__ = "kls_package"

    code = Column(String(64), primary_key=True)
    type = Column(String(10), nullable=False)
    skill = Column(String(10), nullable=False)
    role = Column(String(10))      # CHECK only
    family = Column(String(20))    # CHECK only
    theme = Column(String(50))     # LESSON only
    content = Column(JSON, nullable=False)
    status = Column(String(10), nullable=False, default="draft")
    previewed_at = Column(DateTime(timezone=True))
    revoked_reason = Column(String(20))
    revoked_at = Column(DateTime(timezone=True))
    created_at = Column(DateTime(timezone=True), default=_now, nullable=False)


class LearningLesson(Base):
    """One attempt to make a lesson from a topic (engine/learning/make_lesson.py). Not backed up: what it made is."""
    __tablename__ = "kls_lesson"
    __table_args__ = (UniqueConstraint("skill", "version"),)  # two requests at once cannot share a number

    id = Column(Integer, primary_key=True)
    skill = Column(String(10), nullable=False, index=True)   # S01 to S9999, T01 to T9999
    topic = Column(String(60), nullable=False)
    brief = Column(Text)
    level = Column(Integer, nullable=False, default=1, server_default="1")  # courses.LEVELS
    note = Column(Text)                                      # the change the parent asked for
    more = Column(Boolean, nullable=False, default=False, server_default=sql_false())  # only new questions for a lesson in use
    version = Column(Integer, nullable=False, default=0)
    draft = Column(JSON(none_as_null=True))                  # as the writer made it; the version before, until this one is ready
    status = Column(String(10), nullable=False)              # queued | working | ready | failed
    run = Column(Integer, nullable=False, default=0)         # a run that was replaced by a later one may not write
    step = Column(String(100))
    error = Column(Text)
    updated_at = Column(DateTime(timezone=True), nullable=False)
    created_at = Column(DateTime(timezone=True), default=_now, nullable=False)


class LearningCourse(Base):
    """A subject that is taught in chapters (engine/learning/studio.py)."""
    __tablename__ = "kls_course"

    id = Column(Integer, primary_key=True)
    name = Column(String(60), nullable=False, unique=True)
    brief = Column(Text)
    area = Column(String(60))                                # of suggestions.AREAS; none for the parent's own
    planned_level = Column(Integer, nullable=False, default=0)  # the highest level that has its chapters
    active = Column(Boolean, nullable=False, default=True)   # the parent can leave a course out
    wanted_at = Column(DateTime(timezone=True))  # the parent asked for this one next
    next_try = Column(DateTime(timezone=True))               # after a plan that failed
    created_at = Column(DateTime(timezone=True), default=_now, nullable=False)


class LearningChapter(Base):
    """One lesson of a course. `skill` is its number, once it is being made."""
    __tablename__ = "kls_chapter"
    __table_args__ = (UniqueConstraint("course_id", "level", "position", name="uq_kls_chapter_place"),)

    id = Column(Integer, primary_key=True)
    course_id = Column(Integer, ForeignKey("kls_course.id"), nullable=False)
    level = Column(Integer, nullable=False)
    position = Column(Integer, nullable=False)
    title = Column(String(60), nullable=False)
    brief = Column(Text, nullable=False, default="")
    skill = Column(String(10), unique=True)
    skipped = Column(Boolean, nullable=False, default=False)  # the parent did not want it
    tries = Column(Integer, nullable=False, default=0)       # drafts that could not be used
    next_try = Column(DateTime(timezone=True))


class LearningStudio(Base):
    """The one row that says whether lessons are made without being asked for."""
    __tablename__ = "kls_studio"

    id = Column(Integer, primary_key=True)
    on = Column(Boolean, nullable=False, default=False)
    stock = Column(Integer, nullable=False)                  # lessons to keep waiting for the parent
    failures = Column(Integer, nullable=False, default=0)    # in a row
    error = Column(Text)
    wait_until = Column(DateTime(timezone=True))
    busy_until = Column(DateTime(timezone=True))             # one step at a time; a dead worker's claim runs out


class LearningApproval(Base):
    __tablename__ = "kls_approval"
    __table_args__ = (UniqueConstraint("package_code", "role", name="uq_kls_approval_package_role"),)

    id = Column(Integer, primary_key=True)
    package_code = Column(String(64), ForeignKey("kls_package.code"), nullable=False)
    role = Column(String(10), nullable=False)  # educator | ai_check | ai_failed | elder | parent
    name = Column(String(200), nullable=False)
    qualification = Column(String(300))
    approved_on = Column(Date, nullable=False)
    reply = Column(Text)
    created_at = Column(DateTime(timezone=True), default=_now, nullable=False)


class LearningChild(Base):
    __tablename__ = "kls_child"

    id = Column(Integer, primary_key=True)
    alias = Column(String(20), nullable=False, unique=True)  # a nickname, never a full name
    age_band = Column(String(10), nullable=False, default="7-9")
    theme = Column(String(50), nullable=False, default="neutral")
    status = Column(String(10), nullable=False, default="active")
    band_confirmed_on = Column(Date, nullable=False)
    next_code = Column(String(64), ForeignKey("kls_package.code"))  # the parent's pick, until it is opened
    key_code = Column(String(12))  # which key encrypts this child's backups; the key itself is a file (BAK-2)
    key_saved_at = Column(DateTime(timezone=True))  # when the parent said the spare copy is stored
    created_at = Column(DateTime(timezone=True), default=_now, nullable=False)


class LearningPairingCode(Base):
    __tablename__ = "kls_pairing_code"

    id = Column(Integer, primary_key=True)
    child_id = Column(Integer, ForeignKey("kls_child.id"), nullable=False, index=True)
    code_hash = Column(String(64), nullable=False, unique=True)
    expires_at = Column(DateTime(timezone=True), nullable=False)
    used_at = Column(DateTime(timezone=True))


class LearningDevice(Base):
    __tablename__ = "kls_device"

    id = Column(Integer, primary_key=True)
    child_id = Column(Integer, ForeignKey("kls_child.id"), nullable=False, index=True)
    token_hash = Column(String(64), nullable=False, unique=True)
    created_at = Column(DateTime(timezone=True), default=_now, nullable=False)
    expires_at = Column(DateTime(timezone=True), nullable=False)
    revoked_at = Column(DateTime(timezone=True))


class LearningShown(Base):
    """A lesson or question this child has been sent. Never deleted while the child exists."""
    __tablename__ = "kls_shown"
    __table_args__ = (
        UniqueConstraint("child_id", "package_code", name="uq_kls_shown_child_package"),
        UniqueConstraint("child_id", "family", name="uq_kls_shown_child_family"),  # NULL for lessons
        UniqueConstraint("id", "child_id", "package_code", name="uq_kls_shown_identity"),  # target of kls_event's key
    )

    id = Column(Integer, primary_key=True)
    child_id = Column(Integer, ForeignKey("kls_child.id"), nullable=False)
    package_code = Column(String(64), ForeignKey("kls_package.code"), nullable=False)
    family = Column(String(20))
    option_order = Column(JSON)  # CHECK only: option ids in the order this child sees them
    shown_at = Column(DateTime(timezone=True), nullable=False)


class LearningEvent(Base):
    """Append-only (DATA-2). Stages are computed from these rows, never stored."""
    __tablename__ = "kls_event"
    __table_args__ = (
        # DATA-1: an event cannot point at another child's activity.
        ForeignKeyConstraint(["shown_id", "child_id", "package_code"],
                             ["kls_shown.id", "kls_shown.child_id", "kls_shown.package_code"], name="fk_kls_event_shown"),
        UniqueConstraint("child_id", "seq", name="uq_kls_event_child_seq"),
        UniqueConstraint("child_id", "idempotency_key", name="uq_kls_event_child_key"),
        # SES-5: one answer or skip per question shown, whatever the application code does.
        Index("uq_kls_event_outcome", "shown_id", unique=True,
              postgresql_where=text("type IN ('answer', 'skip')"), sqlite_where=text("type IN ('answer', 'skip')")),
    )

    id = Column(Integer, primary_key=True)
    child_id = Column(Integer, nullable=False)
    seq = Column(Integer, nullable=False)
    type = Column(String(10), nullable=False)  # open | finish | hint | answer | skip
    shown_id = Column(Integer, nullable=False)
    package_code = Column(String(64), nullable=False)
    option_id = Column(String(10))
    correct = Column(Boolean)
    assisted = Column(Boolean)
    idempotency_key = Column(String(64))
    at = Column(DateTime(timezone=True), nullable=False)
