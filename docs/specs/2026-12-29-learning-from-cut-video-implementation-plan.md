# implementation_plan — video lessons from a Cut's own rendered video (v1)

## Payload

```yaml
implementation_plan:
  plan_set_id: PLANSET-learning-from-cut-9f21ab
  plan_id: PLANSET-learning-from-cut-9f21ab-01
  title: Video lessons built from an approved Cut's own rendered mp4
  readiness: READY
  target_repo: https://github.com/luckyrjain/reel-maker
  executor: loop-task-implementer

  source_set:
    system_design_spec:
      path: docs/specs/2026-12-29-learning-from-cut-video-design.md
      status: 6-round adversarial 4-persona review (Security, Correctness,
        Test-Quality, Documentation), 0 remaining findings at round 6
    architecture_review_report: null
      # See "Architecture review scope note" below.
    change_impact_report: null
      # Folded into the design doc's own 6-round review (Security persona covered
      # trust-boundary/resource-exhaustion impact directly against real code each
      # round) rather than produced as a separate artifact — see scope note below.
    specialist_reports: []

  tasks:
    - id: T1
      title: Schema — add "video" media kind
      dependencies: []
      target_paths:
        - engine/learning/package.schema.json
      action: >
        Add `"video"` to `$defs.media.properties.kind.enum` (currently
        `["image", "audio"]`). No other schema changes — a video media item still
        needs `sha256`/`alt`/`rights` like image/audio do (design §Components-1).
      required_tests:
        - "tests/test_learning_packages.py: a package whose media list includes a
           `kind: video` item with a valid sha256/alt/rights validates against the
           schema (use `packages.validate_content()` on a hand-built CHECK dict —
           follow this file's existing pattern for an image/audio media item,
           same shape with kind swapped to video)."
        - "An unknown kind (e.g. `kind: film`) still rejects — if this case isn't
           already covered by an existing test in the file, add it."
      verification_commands:
        - ".venv/bin/pytest tests/test_learning_packages.py -v -k schema"
      estimate_loc: 2
      source_trace: [system_design_spec Components §1]

    - id: T2
      title: media_type() MP4 sniff + every_part_has_audio() video-counts-as-audio
      dependencies: []
      target_paths:
        - engine/learning/packages.py
        - tests/test_learning_packages.py
      action: >
        In `media_type()`, add an MP4 signature check to the `_SIGNATURES` dict:
        a box-type check at byte offset 4 (`b"ftyp"`), mirroring
        `engine/render/media_policy.py`'s sniff but implemented standalone here (this
        module imports nothing from `engine.render` and shouldn't start now) —

        ```python
        _SIGNATURES = {
            "image/png": lambda b: b.startswith(b"\x89PNG\r\n\x1a\n"),
            "image/jpeg": lambda b: b.startswith(b"\xff\xd8\xff"),
            "audio/mpeg": lambda b: b.startswith(b"ID3") or (len(b) > 1 and b[0] == 0xFF and b[1] & 0xE0 == 0xE0),
            "image/svg+xml": lambda b: b.lstrip().startswith((b"<svg", b"<?xml")),
            "video/mp4": lambda b: len(b) >= 8 and b[4:8] == b"ftyp",
        }
        ```

        In `every_part_has_audio()`, treat a `"video"` media item as satisfying the
        audio requirement — the narration is baked into the video, there's no
        separate audio file to check for:

        ```python
        def every_part_has_audio(content: dict) -> bool:
            parts = content["scenes"] if content["type"] == "LESSON" else [content]
            return all(
                any(m["kind"] in ("audio", "video") for m in part["media"])
                for part in parts
            )
        ```
      required_tests:
        - "media_type(): real MP4 bytes (an ftyp-box literal, e.g.
           `b'\\x00\\x00\\x00\\x18ftypmp42\\x00\\x00\\x00\\x00' + b'x' * 10`, matching
           the style of `tests/test_sourcer_sniffing.py`'s `MP4` constant) sniffs as
           `video/mp4`; a few near-miss non-MP4 byte sequences (box type not at offset
           4, too-short input) still raise `PackageError('unsupported media file...')`."
        - "every_part_has_audio(): a CHECK (or LESSON scene) whose only media item is
           `kind: video` returns True; an all-image part still returns False (existing
           behavior unchanged)."
      verification_commands:
        - ".venv/bin/pytest tests/test_learning_packages.py -v"
      estimate_loc: 15
      source_trace: [system_design_spec Components §2]

    - id: T3
      title: New builder engine/learning/from_cut.py
      dependencies: [T1, T2]
      target_paths:
        - engine/learning/from_cut.py
        - tests/test_from_cut.py
      action: >
        New module, deliberately separate from `packages.py` (which handles
        untrusted bundle bytes) because this one legitimately needs to import
        `api.models.Cut` and `engine.generation.metered_llm`/`engine.generation.llm`
        — **both at module level** (plain top-of-file `import`, never inside
        `from_cut()`'s body). This is load-bearing, not a style preference: it is
        what makes the existing child-app isolation test
        (`tests/test_child_app.py::test_the_child_app_loads_no_operator_code`)
        automatically catch an accidental future wiring of this module into
        `child_app.py` — that test's `sys.modules` prefix tuple already includes
        `"engine.generation"`, so importing this module anywhere pulls that prefix
        in transitively. T6 below adds a dedicated test pinning this fact directly,
        since a lazy function-body import would silently defeat the safety net.

        Module docstring must state both things: "never import this from
        packages.py/play.py/children.py" and "import engine.generation.metered_llm
        and engine.generation.llm at module level, not inside from_cut() — see
        tests/test_child_app.py's isolation test."

        Implementation — one function, 11 steps in this exact order (cost and
        correctness both depend on the order: cheap local checks before any paid
        call, and nothing used before it exists):

        ```python
        """Builds a learning package bundle (one LESSON + 3 CHECKs) from an already-
        approved/published Cut's own rendered video, with the check questions
        LLM-drafted from the Cut's own vo_script. Reuses the existing, unmodified
        packages.import_bundle() to ingest the result — same schema validator, same
        size caps, same two-approval gate before anything releases to a child.

        Never import this from packages.py/play.py/children.py (the three
        engine.learning modules child_app.py already legitimately imports).

        Imports engine.generation.metered_llm and engine.generation.llm at MODULE
        LEVEL on purpose, not inside from_cut()'s body — see
        tests/test_child_app.py's isolation test, which relies on this module-level
        import to catch an accidental future wiring of this module into child_app.py.
        """
        import hashlib
        import io
        import zipfile
        from pathlib import Path

        from sqlalchemy.orm import Session

        from api.models import Cut, CutStatus
        from engine.generation import metered_llm
        from engine.generation.llm import get_enrichment_provider, unwrap_json_list
        from engine.generation.guide_schema import PlatformGuide
        from engine.learning import packages

        _OFFERED_SKILLS = ("M01", "M03", "M04", "L02", "L04")  # G01 needs `covers` — see design Scope
        _MAX_VIDEO_BYTES = packages.MAX_BUNDLE_BYTES - 1 * 1024 * 1024  # margin for the JSON files
        _N_CHECKS = 3


        def from_cut(db: Session, cut_id: int) -> bytes:
            # Step 1: load, status gate, video_path-is-set gate.
            cut = db.query(Cut).filter(Cut.id == cut_id).one_or_none()
            if cut is None:
                raise packages.PackageError("cut not found")
            if cut.status not in (CutStatus.approved, CutStatus.published):
                raise packages.PackageError(f"cut is {cut.status.value}, not approved or published")
            if not cut.video_path:
                raise packages.PackageError("this cut has no rendered video")

            # Step 2: size check before any paid call.
            video_path = Path(cut.video_path)
            try:
                size = video_path.stat().st_size
            except OSError as e:
                raise packages.PackageError("video file missing or unreadable") from e
            if size > _MAX_VIDEO_BYTES:
                raise packages.PackageError(
                    f"video is too large ({size} bytes, limit {_MAX_VIDEO_BYTES})"
                )

            # Step 3: joined vo_script, blank guard.
            guide = PlatformGuide(**cut.guide)
            vo_script = " ".join(b.vo_script for b in guide.beats if b.vo_script).strip()
            if not vo_script:
                raise packages.PackageError("this video has no narration to write questions from")

            # Step 4: budget gate — ValueError, not PackageError, must be rewrapped.
            try:
                metered_llm.enforce_budget(db, cut.reel_id)
            except ValueError as e:
                raise packages.PackageError(str(e)) from e

            # Step 5: read the video's full bytes, hash for the media filename.
            try:
                video_bytes = video_path.read_bytes()
            except OSError as e:
                raise packages.PackageError("video file missing or unreadable") from e
            video_sha256 = hashlib.sha256(video_bytes).hexdigest()

            # Step 6: partial LESSON dict — skill/theme finalized in step 9/10.
            lesson = {
                "type": "LESSON", "schema_version": 1,
                "scenes": [{
                    "scene_id": "s1", "kind": "context",
                    "text": (cut.caption or "")[:400],
                    "narration": vo_script[:400],
                    "media": [{
                        "kind": "video", "sha256": video_sha256,
                        "alt": "the video this lesson is about", "rights": "household content",
                    }],
                }],
            }

            llm = get_enrichment_provider()
            draft_result = {"checks": None}

            def draft(meter):
                reply = meter.complete(_messages(vo_script, feedback=None), json_mode=True)
                return unwrap_json_list(reply)

            raw_checks = metered_llm.metered_call(db, cut.reel_id, "learning_from_cut", llm, draft)
            checks, lesson = _assemble(raw_checks, lesson, video_sha256, cut.id)

            try:
                for c in checks:
                    packages.validate_content(c)
            except packages.PackageError as e:
                def retry(meter):
                    reply = meter.complete(_messages(vo_script, feedback=str(e)), json_mode=True)
                    return unwrap_json_list(reply)
                raw_checks = metered_llm.metered_call(db, cut.reel_id, "learning_from_cut", llm, retry)
                checks, lesson = _assemble(raw_checks, lesson, video_sha256, cut.id)
                for c in checks:
                    packages.validate_content(c)  # raises PackageError again if still bad — propagates

            # Step 11: build the zip in memory.
            buf = io.BytesIO()
            with zipfile.ZipFile(buf, "w") as z:
                z.writestr("packages/0.json", _dumps(lesson))
                for i, c in enumerate(checks, start=1):
                    z.writestr(f"packages/{i}.json", _dumps(c))
                z.writestr(f"media/{video_sha256}", video_bytes)
            return buf.getvalue()
        ```

        `_assemble(raw_checks, lesson, video_sha256, cut_id)` is the private helper
        implementing steps 7–9 (and reused verbatim by the retry): validates
        `raw_checks` is a list of exactly 3 dicts each carrying
        `skill`/`prompt`/`options`/`correct_option_id`/`hint`/`explanation` (raise
        `packages.PackageError("malformed LLM reply")` on anything else — covers the
        "malformed/incomplete JSON" and "not a list of 3" cases in one place); checks
        every check's `skill` is in `_OFFERED_SKILLS`, raising
        `packages.PackageError(f"skill {skill!r} is not one of the skills this video
        can be tagged with")` immediately if not (step 8 — must run before step 9
        assembly, and must run again on every call to `_assemble`, which is exactly
        why the retry calls it too); then assembles each into a complete dict with
        `type`/`schema_version` set directly, `role="ACQUIRE"`, `narration` = `prompt`,
        `media: []` on the check and each of its 3 options, one shared `skill` (the
        *first* check's — not reconciled across the 3) and one shared `family`
        (`f"{skill}-F{int(hashlib.sha256(str(cut_id).encode()).hexdigest(), 16) % 100:02d}"`
        — satisfies `^[A-Z][0-9]{2}-F[0-9]{2}$` and the "family starts with
        {skill}-" rule in `validate_content()`); finally sets `lesson["skill"] =
        shared_skill` and `lesson["theme"] = "neutral"` on the passed-in lesson dict
        (mutates and returns it — `theme="neutral"` is a fixed literal matching the
        real existing neutral-theme content documented in
        `docs/specs/2026-12-learning-p0-build-spec.md`, never derived from anything
        the LLM or the Cut controls). Returns `(checks, lesson)`.

        `_messages(vo_script, feedback)` builds the LLM prompt: ask for a JSON array
        of exactly 3 objects, each with `skill` (one of the 5 `_OFFERED_SKILLS`),
        `prompt`, `options` (array of exactly 3 strings, all distinct), `correct_option_id`-equivalent
        (index 0/1/2 of the correct option — translate to `o1`/`o2`/`o3` in `_assemble`),
        `hint`, `explanation`, grounded only in the given `vo_script` text; when
        `feedback` is not None, append it as a second user message (mirrors
        `build_messages(prior_feedback=...)`'s existing shape in `prompt.py`, but this
        module does not import `prompt.py` — it's a self-contained message list, no
        shared helper needed for one call site). `_dumps(d)` is `json.dumps(d)`.

        One thing the sketch above elides for brevity that the real implementation
        must not: `_assemble`'s LLM-reply parsing needs to map each drafted option's
        correct-index to `option_id` in `{"o1", "o2", "o3"}` and build the `options`
        list as `[{"option_id": f"o{i+1}", "text": t, "media": []} for i, t in
        enumerate(raw["options"])]`.
      required_tests:
        - "A FakeLLM fixture matching tests/test_metered_llm.py's exact pattern: a
           scripted `.complete(messages, json_mode)` method, a `.seen` list appended
           to on every call, `billing_label` unset (bills as nvidia, irrelevant to
           these tests). Video fixture: a short MP4-signature-shaped byte literal
           (T2's ftyp-box style), not a real decodable video."
        - "wrong-status Cut rejected, missing-video_path (None) rejected,
           missing-file-on-disk rejected (real FileNotFoundError from a nonexistent
           path — exercises step 2's try/except), a SEPARATE case where the path
           exists and stats fine but Path.read_bytes() is patched to raise (exercises
           step 5's own try/except), oversized-video rejected, and blank joined
           vo_script rejected (a Cut whose guide's beats all have vo_script='') — all
           six assert len(llm.seen) == 0."
        - "budget-already-exhausted rejected (seed enough StageEvent rows, or patch
           metered_llm.enforce_budget to raise ValueError directly): len(llm.seen) ==
           0 AND the video file is never opened (patch Path.read_bytes with a spy,
           assert never called) — pins the step 2→3→4→5 ordering, not only the end
           state."
        - "a scripted reply with valid schema content produces a bundle where
           packages.import_bundle() accepts it AND: exactly 1 lesson + 3 checks exist
           in the DB afterward, all 3 checks share one skill and one family matching
           ^[A-Z][0-9]{2}-F[0-9]{2}$, the lesson shares that same skill (NOT a family
           — a LESSON package has no family field in the schema at all; do not assert
           one for it) with theme == 'neutral', correct_option_id on each check points
           at the option whose text matches the FakeLLM's scripted 'correct' text (not
           a hardcoded id), and the lesson's video media sha256 equals the real sha256
           of the fixture's bytes."
        - "a scripted reply whose 3 checks name different skills (check 1 'M01', check
           2 'L02', check 3 'M04') produces a bundle where all 3 checks AND the lesson
           share 'M01' — the first check's skill, not a majority or any other check's."
        - "a scripted reply with a skill outside _OFFERED_SKILLS (e.g. 'G01') is
           rejected with a PackageError naming the skill problem, NOT containing
           'covers', with len(llm.seen) == 1 (first-attempt path, no retry reached)."
        - "a scripted reply with two identical option texts triggers exactly one
           retry (len(llm.seen) == 2); a second identical-option reply on retry
           raises PackageError naming the duplicate-text problem, still len(llm.seen)
           == 2 (confirms no second retry)."
        - "retry freshness: first reply has duplicate options AND names skill 'M01'
           on check 1; retry reply has distinct options AND names skill 'L02' on check
           1. Assert the final package's shared skill is 'L02', not the stale 'M01'
           from the rejected first attempt — directly catches an implementation that
           patches only the violating field onto the original attempt's already-built
           dicts instead of re-running _assemble fresh on the retry's reply."
        - "retry freshness, second variant: retry reply's check 1 names 'G01' (an
           unoffered skill) — assert this is still caught (not skipped) on the retry
           path, same clear error as the first-attempt case, with len(llm.seen) == 2."
        - "malformed/unparseable LLM JSON (reply = 'not json') raises with
           len(llm.seen) == 1, and packages.import_bundle is never called (spy)."
      verification_commands:
        - ".venv/bin/pytest tests/test_from_cut.py -v"
      estimate_loc: 220
      source_trace: [system_design_spec Components §3, Error handling, Testing — this
        is the task the spec's 6-round review concentrated on; every numbered step
        above traces to a numbered step in the design doc's Components §3]

    - id: T4
      title: Operator route + picker UI
      dependencies: [T3]
      target_paths:
        - api/routers/learning.py
        - ui/templates/learning_packages.html
        - tests/test_learning_packages.py
      action: >
        New route in api/routers/learning.py, next to the existing `import_packages`
        route, reusing the same error-handling shape:

        ```python
        from api.models import Cut, CutStatus
        from engine.learning import from_cut as from_cut_module

        @router.post("/packages/from-cut/{cut_id}", response_class=HTMLResponse)
        def make_lesson_from_cut(cut_id: int, request: Request, db: Session = Depends(get_db)):
            try:
                data = from_cut_module.from_cut(db, cut_id)
                added, present = packages.import_bundle(db, data)
            except (packages.PackageError, IntegrityError) as e:
                db.rollback()
                message = str(e) if isinstance(e, packages.PackageError) else "another import ran at the same time: retry"
                return _list_page(request, db, error=f"Nothing was imported. {message}", status_code=422)
            return _list_page(request, db, message=f"Imported {added}. Already present: {present}.")
        ```

        In `_list_page()` (or its caller `list_packages`), add a query for Cuts with
        `status in (CutStatus.approved, CutStatus.published)` and pass them to the
        template. In `learning_packages.html`, add a small picker above or below the
        import form: a `<select>` of those Cuts (label: reel title/cut id/platform —
        follow `reels_list.html`'s existing cut-labeling convention) with one "Make a
        lesson from this" button per row, posting to
        `/api/learning/packages/from-cut/{cut_id}`.
      required_tests:
        - "POST /api/learning/packages/from-cut/{cut_id} with a valid approved Cut
           and a patched from_cut()/import_bundle() (or a real FakeLLM end-to-end, if
           cheap enough given T3's fixtures) returns the packages-list fragment with a
           success message."
        - "A PackageError from from_cut() (e.g. wrong-status cut_id) returns the
           list page with a 422 and the error message shown, same pattern as
           import_packages()'s existing failure test."
        - "tests/test_auth.py's existing full-route walk picks up the new route
           automatically (it enumerates FastAPI's route table) — run it and confirm
           no manual addition is needed; if it IS a static list somewhere, add the
           new route to it."
      verification_commands:
        - ".venv/bin/pytest tests/test_learning_packages.py tests/test_auth.py -v"
      estimate_loc: 45
      source_trace: [system_design_spec Components §4]

    - id: T5
      title: Child-facing video display
      dependencies: [T1]
      target_paths:
        - ui/child/templates/media.html
        - ui/child/static/child.css
        - tests/test_child_app.py
      action: >
        In `media.html`'s macro, add one more branch:

        ```jinja
        {% macro media(items) %}{% for m in items %}
        {% if m.kind == "image" %}<img src="/media/{{ m.sha256 }}" alt="{{ m.alt }}">
        {% elif m.kind == "video" %}<video controls preload="metadata" src="/media/{{ m.sha256 }}"></video>
        {% else %}<audio controls preload="none" src="/media/{{ m.sha256 }}" aria-label="Listen"></audio>{% endif %}
        {% endfor %}{% endmacro %}
        ```

        In `child.css`, add a `video` sibling rule next to the existing `audio { ... }`
        rule: `video { display: block; width: 100%; max-width: 100%; border-radius:
        10px; margin: 0 0 20px; background: #000; }`. No CSP change needed anywhere
        (the page-default SECURITY_HEADERS in api/child_app.py already includes
        `media-src 'self'`, which is what governs this subresource load — verified
        against the real header, not assumed).
      required_tests:
        - "Render media.html directly (Jinja2 Environment, not a full request) with a
           `video`-kind media item and assert a `<video src=\"/media/<sha256>\">` tag
           is in the output — the markup change has no other coverage."
      verification_commands:
        - ".venv/bin/pytest tests/test_child_app.py -v -k media"
      estimate_loc: 10
      source_trace: [system_design_spec Components §5]

    - id: T6
      title: Isolation test pinning the module-level-import requirement
      dependencies: [T3]
      target_paths:
        - tests/test_child_app.py
      action: >
        Add, right next to `test_the_child_app_loads_no_operator_code`, a new test
        run the same subprocess way (this MUST be a fresh subprocess, not an
        in-process assertion — by the time any test file runs inside the normal
        pytest process, dozens of other files have already imported
        `engine.generation` for unrelated reasons, which would make an in-process
        version of this assertion pass regardless of whether `from_cut.py` imports
        anything correctly):

        ```python
        def test_from_cut_imports_metered_llm_at_module_level():
            code = "import sys, engine.learning.from_cut; print('engine.generation' in sys.modules)"
            result = subprocess.run([sys.executable, "-c", code], capture_output=True, text=True, check=True)
            assert result.stdout.strip() == "True"
        ```

        This pins the one implementation fact
        `test_the_child_app_loads_no_operator_code`'s safety net for this module
        depends on: if a future edit moved `from_cut.py`'s `engine.generation`
        imports inside the function body, THIS test would fail immediately, before
        it could ever silently reopen the isolation gap.
      required_tests:
        - "The test above, which is itself the required test — no further test needed."
      verification_commands:
        - ".venv/bin/pytest tests/test_child_app.py -v -k from_cut"
      estimate_loc: 8
      source_trace: [system_design_spec Testing — Isolation]

    - id: T7
      title: Documentation updates
      dependencies: [T1, T2, T3, T4, T5, T6]
      target_paths:
        - CLAUDE.md
      action: >
        Add a module-layout entry for `engine/learning/from_cut.py` in CLAUDE.md's
        `engine/learning/` section, following the `packages.py`/`ready.py` entries'
        existing style: what it does, the module-level-import isolation dependency,
        the one-lesson-per-skill release-collision limitation (a LESSON package has
        no `family` field, so `release()`'s `(type, skill, family, theme)` dedup key
        collides across different Cuts sharing a skill — accepted, documented, not
        worked around). Add one line to the existing `packages.py` entry noting the
        media kind enum now includes `"video"`. Add the new route to
        `api/routers/learning.py`'s existing module-layout entry's route list.
      required_tests: []
      verification_commands:
        - "grep -n 'from_cut' CLAUDE.md"
      estimate_loc: 25
      source_trace: [system_design_spec — the one-lesson-per-skill limitation in
        particular must not be silently left undocumented, per the design's own
        Scope section]

    - id: T8
      title: Independent adversarial review of the merged diff
      dependencies: [T1, T2, T3, T4, T5, T6, T7]
      target_paths: []
      action: >
        Dispatch an independent reviewer (isolated context, no access to this plan's
        own reasoning) against the real merged diff, focused on the two highest-risk
        claims the design's 6-round review could only verify against prose, not
        against real running code: (1) re-derive end to end that a real `from_cut()`
        call against a real (test) Cut row actually produces a bundle
        `packages.import_bundle()` accepts — run T3's full test file and additionally
        construct one fresh scenario not already in the test file; (2) re-derive that
        the retry path (step 10) genuinely re-runs the skill-membership check and
        re-derives skill/family fresh, not just by reading the diff but by running a
        case where the retry's first check names a different skill than the original
        attempt's and confirming the final imported package reflects the retry's
        skill. Also re-run the full default suite (`.venv/bin/pytest -q`) and
        `ruff check --select F,E9 .` to confirm nothing else regressed.
      required_tests: []
      verification_commands:
        - ".venv/bin/pytest -q"
        - "ruff check --select F,E9 ."
      estimate_loc: 0
      source_trace: [system_design_spec — six rounds of review are strong evidence
        of correctness on paper; this task is the one check against the actual
        running code, which no amount of document review substitutes for]

  execution_waves:
    - wave: 1
      tasks: [T1, T2]
    - wave: 2
      tasks: [T3]
    - wave: 3
      tasks: [T4, T5, T6]
    - wave: 4
      tasks: [T7]
    - wave: 5
      tasks: [T8]

  traceability:
    T1: [system_design_spec Components §1]
    T2: [system_design_spec Components §2]
    T3: [system_design_spec Components §3, Error handling, Testing]
    T4: [system_design_spec Components §4]
    T5: [system_design_spec Components §5]
    T6: [system_design_spec Testing — Isolation]
    T7: [system_design_spec Scope — known limitation]
    T8: [system_design_spec — final real-code verification]
```

## Architecture review scope note

`architecture_review_report` is `null` — a deliberate scope call, not a gap. This
change adds one new leaf module (`engine/learning/from_cut.py`), one schema enum
value, one route, and one template branch onto an already-shipped, already-approved
pipeline architecture (the learning subsystem, tickets B2-B9, and the reel-maker
render pipeline, Phases 0-8, are both `docs/roadmap.md`-tracked as done). It does not
introduce, revise, or challenge any architectural decision either existing system has
made — it explicitly reuses `import_bundle()`, the two-approval gate, and the
metered-LLM budget machinery unchanged, by design (see the spec's own "Decision"
section rejecting both a direct-DB-bridge alternative and a parallel-ingestion-path
alternative specifically to avoid architectural change). The risk in this change is
implementation correctness — which is exactly what the 6-round, 4-persona design
review spent its effort on, and exactly what T8 re-verifies against real running
code rather than prose one more time.

## Readiness

**READY.** All tasks have grounded target paths (confirmed against the real
repository: exact test file names, exact router/template file names, exact model
field names — `Cut.video_path`/`Cut.guide`/`Cut.caption`/`Cut.reel_id`,
`LearningPackage.family`'s own code comment "CHECK only" confirming the
round-6-found release-collision limitation is real and already implied by the
existing schema design, not a new invention). A valid dependency DAG with no
cycles, deterministic execution waves, complete traceability back to
`system_design_spec` sections, and named verification commands on every task.
The one known, accepted limitation (at most one `from_cut()`-built lesson
releasable per skill at a time) is carried forward into T7 as a documentation
task, not silently dropped.
