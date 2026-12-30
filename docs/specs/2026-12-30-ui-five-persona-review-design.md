# UI review — every page, five personas

A record of the first review pass aimed at the *interface* rather than the code: what was read, what
was found, what was fixed, what was rejected, and what is still open. Unlike the other specs in this
directory it was not written before the work — the work was a review, and this is its account.

## Problem

Every prior review in this repository was a code review. The four standing personas (Security/
Red-Team, Correctness/Edge-Case, Test-Quality Auditor, Documentation-Consistency) are good at the
things they are named for, and between them they have caught genuine, mutation-confirmed bugs in the
job lifecycle, the publish gates and the compositor. None of them has ever opened a page and asked
whether a person could use it.

So nothing had. The symptoms were spread thin enough to look like polish and were not:

- A child could not tell a right answer from a wrong one.
- A finished render never revealed the review-and-edit form it exists to produce.
- The operator's primary status vocabulary was database enum values.
- Nothing in the operator UI had a focus style, and the reel list could not be opened without a mouse.
- Four CSS classes were referenced in markup and defined in no stylesheet.

`docs/design.md` had eight sections on engineering decisions and nothing at all about the UI, which
is the most likely explanation for how several of its conventions came to be kept only by accident.

## Method

Five reviewers, dispatched in parallel, read-only, each given the full file list and the project's
hard constraints (server-rendered Jinja2 + htmx; no SPA, no build step, no external hosts; and for
the child's app, no JavaScript whatsoever, no scores, no streaks).

| Persona | Lens | Surface |
|---|---|---|
| Usability | Task flows, dead ends, missing feedback, empty states, cognitive load | Operator |
| Accessibility | WCAG 2.2 AA, with measured contrast ratios and target sizes | Both |
| Visual craft | Token spine, hierarchy, the badge system, consistency between the reel pages and the learning pages | Both |
| Child experience | A 7-year-old and a 10-year-old on a tablet: reading load, the answer moment, mis-tap hazards, tone | Child |
| Copy & IA | Terminology drift, jargon leaking on screen, error and empty-state text, button labels | Both |

Scope: 28 templates (20 operator, 8 child) and both stylesheets, 1,765 lines in all, plus the routers
and `play.py`/`child_app.py` where behaviour was unclear.

The accessibility and child-experience agents both died mid-run on API errors and were relaunched
with instructions to keep compact notes and quote only the line being cited, which is what the first
pair ran out of room doing.

### Verification policy

**A reviewer's claim is not a finding.** Every structural claim was checked against the code before
anything was changed. Three did not survive:

- Two CSS classes (`.bad`, `.warn`) were reported as undefined. They were defined — in
  `learning_backups.html`'s own `<style>` block, as background pills. Acted on differently as a
  result: rather than inventing text colours for them, those two uses became the shared `.notice`
  component, which is what the inline block was approximating.
- The accessibility reviewer wanted the question to stay `<h1>` on the child's answered page; the
  visual-craft reviewer wanted it demoted so the outcome owns the page. Both cannot hold. Resolved
  toward the design read: the prompt became a quiet `<p class="recap">` and the outcome the only
  `<h1>`, which leaves the heading order valid (one `h1`, nothing skipped) while giving the page's
  weight to the thing the child is waiting for.
- One reviewer proposed splitting the child's `gone.html` into separate pages for "revoked" and
  "sitting expired". Rejected — see Decisions.

## What shipped

### Child surface

| Finding | Fix |
|---|---|
| A right and a wrong answer rendered in the identical white card — same border, radius and black text — so a child who reads slowly learned the result only after decoding a sentence | `.outcome--right/try/shown` state classes carrying colour and a mark, plus a `pop` keyframe behind `prefers-reduced-motion`. A wrong answer is **blue, never red**: red is the colour of being told off |
| "I don't know" ended the question irreversibly and sat 14px from "Give me a hint", in one flex row with "Stop" | Renamed "Show me the answer", moved to its own `.give-up` block well clear of "Help me" |
| "Stop" sat in the lesson's button row, one mis-tap from "Back" | Moved out to its own `.leave` line |
| `<video>`/`<audio>` had no fallback content and no `playsinline`, and a lesson's narration is baked into its video — so a video that would not play was the whole lesson missing, shown as a silent black box | Fallback text inside the element, `playsinline`, descriptive `aria-label`s |
| An answer option is a `<label>`, and the package schema allows any media kind on one, so a player inside it hands every tap on play/pause/seek to the radio as well | `media.html` split into `pictures()` and `players()`; pictures stay inside the label, players render after it |
| The home card's largest text was the curriculum's own phrasing ("Add within 100, without carrying") | `play.CHILD_SKILL_NAMES`, same keys, registered as the child app's `skill_name` filter; `SKILL_NAMES` still serves the parent screens and the teacher's review pack |
| The theme `<select>` plus a separate "Change" button: with no JavaScript it cannot submit itself, so a child picked from the iPad wheel, saw the label change, and walked away believing it saved | Radio buttons reusing `.options`, with the submit as part of the choice |
| One sentence ("That is all for now") covered a finished sitting, a daily cap, nothing released yet, and a content gap | Split into "All done for today" and "Nothing to do yet. Nothing is wrong." via `play.practised_today()` |
| Home was called four different things across five screens ("Stop", "Carry on", "Home", "Go to your home page") | One destination word, "My page"; one leaving word, "Stop for now" |
| A pairing screen shown to a child whose token simply expired read as a lockout | "This tablet needs a code. Nothing you did is lost." Plus `aria-describedby`/`aria-invalid` on the field |
| Options sat 12px apart, with the selected state a 2px border change | 20px gap, 4px border on the checked row |
| The journal — the one screen meant to make a child feel they did something — was a UA bulleted list; its "Next" was a dead end | `.journal` cards with a star, and "Start this" posting to the same gated `open_activity` route the home page uses |
| No `:active`, no tap-highlight suppression, no progress shape, no dark mode | Press feedback, `.steps` dots, `prefers-color-scheme: dark`, `prefers-contrast: more` |

### Operator surface

| Finding | Fix |
|---|---|
| A finished render never showed the review form: `render_status.html` swaps into `#render-section-{id}`, so the card around it stayed pre-render — read-only beats, no caption field, no hashtags, no hook variants, no thumbnail picker | New `GET /api/cuts/{id}/card`; the done branch fires one `hx-get` at it |
| `update_cut` read an emptied field as "not submitted", so deleting a caption returned a 200 and the old caption, and a wrong `visual_direction` could not be blanked | Membership tests for `caption`, `hashtags_raw`, `visual_direction`, matching the two fields that already behaved correctly. Mutation-tested |
| Publish, Approve, Revoke, Disconnect and Delete-child had no confirmation between them, while deleting a performance note did | `hx-confirm` on the three publish buttons and both Approve buttons, `onclick` confirms on the form-posted ones, and `.btn-danger` on the two destructive submits |
| TikTok offered a Publish button that can only ever fail | Branch on the platform, with instructions for the manual upload |
| A reel being generated showed a static page whose every cut read "Generate a guide first" — about the guide being written right then | `active_job_for_reel()`, embedding the real `pipeline_status.html` polling chain |
| A failed page navigation dumped raw JSON with no heading and no way back | `error.html` plus handlers in `api/main.py`, with htmx and `/api/jobs` keeping their JSON |
| htmx reported nothing at all when a request never reached the server | `htmx:sendError` and `htmx:timeout` handlers |
| Enum values were the status language of every page | `status_label`/`platform_label`/`beat_type_label`/`voiceover_label` in the new `api/templating.py` |
| Each router built its own `Jinja2Templates`, so `safe_text` existed on exactly one page | One shared environment |
| `onclick` `<tr>`s with no keyboard path, no focus style on any button or link, ~25 nameless beat-edit fields per card, no live region on any poll, nine colour pairs failing contrast (2.43–4.47:1), no `scope` on any table, an unused SRT the render already produces | Real links in the first cell, `:focus-visible`, per-scene `aria-label`s, live regions on the stable wrappers, one merged grey plus `--accent-ink`, `scope`/`caption` throughout, `<track kind="captions">` |
| `.badge-ok`, `.item`, `.btn-delete` and `.chosen` were referenced in markup and defined nowhere | Defined. Three learning pages had been rendering as unstyled text, and the two badges shown during generation had no fill |
| Nine inline alert recipes in three clashing palettes (two greens, two yellows, red text sometimes `#991b1b` and sometimes the body colour), six of the seven page-level `<style>` blocks, eleven `h2` overrides, 142 inline `style=` attributes | `.notice--ok/warn/bad`, `.page-prose`, a real `h2` rule (there was none, so eight files patched the UA default by hand — and the `h3` below it at 0.95rem was *smaller* than an unpatched `h2`), a `:root` token block. `learning_review_pack.html` keeps its own `<style>`: it is a standalone print document that does not load `main.css` |
| The progress shimmer ran unbounded for the whole of a render | `prefers-reduced-motion` |
| htmx came from `unpkg.com` with no SRI hash | Vendored to `ui/static/htmx.min.js` |
| Repo paths and env-var names quoted at the operator in six places | Replaced with what to actually do |

## Decisions

**The child's "gone away" page stays one page.** Unknown, revoked, another child's, a stale form and
a sitting gone cold all render it, and splitting out the cold-sitting case would read better. It is
not split, because the uniformity is a privacy property: `api/child_app.py`'s handler comment says so
explicitly, and distinguishing the cases tells a visitor which activity codes exist. The constraint
was absorbed into the copy instead — if the page cannot say *which* nothing it is, it must at least
not imply the child caused it.

**The code's names did not change.** The copy reviewer's glossary made a good case for renaming `Cut`
to version, `guide` to script and `beat` to scene throughout. Rejected as scope: those names run
through the model, every router, ~5,200 tests and every doc in this repository, and renaming them
would bury every real fix above in a diff nobody could review. Several *screens* now show the
clearer word; the mapping is recorded in `CONTEXT.md` so the split is deliberate and findable rather
than discovered later as drift.

**`:root` tokens were added but the sheet was not refactored onto them.** The design reviewer counted
~90 duplicated literals and proposed a full token migration. What shipped is the token block, the
contrast-driven substitutions (the two interchangeable greys merged; the accent split into a fill and
a text colour) and tokens in the new rules — not a sweep of every existing declaration, which would
be churn with no behavioural claim attached and would make the real changes unreviewable.

**The live region goes on the container, not the fragment.** The accessibility reviewer's own first
suggestion was `role="status"` on the polled fragment; that node is replaced wholesale by its next
swap, which deregisters it. It belongs on the stable `#render-section-{id}` wrapper, with `aria-busy`
on the fragment.

**`_wants_json` is a path prefix, not content negotiation.** A browser hitting `/api/jobs/9999`
directly sends `Accept: text/html`, so `Accept` cannot distinguish the one JSON endpoint from a page
navigation. The prefix list is honest about being a list.

## Testing

No new behaviour needed a new subsystem, so most of the test work was correcting assertions on copy
and markup these fixes deliberately changed (`test_child_app`, `test_insights_router`,
`test_reel_performance`, `test_learning_*`, `test_r3_proposed`, `test_cuts_publish_router`,
`test_reels_router`). Three genuinely new tests:

- `test_update_cut_clears_a_caption_hashtags_and_a_visual_direction_the_operator_emptied` —
  mutation-tested by restoring the three truthiness guards and confirming it fails, then reverting.
- `test_the_card_route_returns_the_whole_editable_card` and
  `test_the_finished_render_fragment_asks_for_the_card`.
- `test_a_generating_reel_shows_live_progress_not_a_frozen_page` and its negative control.

Two router tests had to start sending `HX-Request: true`, because they assert on `resp.json()["detail"]`
and that is now how the app decides to answer JSON rather than the HTML error page.

Beyond the suite, both surfaces were smoke-rendered page by page against a real database — every
operator page and every child page — asserting no 5xx and no unrendered Jinja, plus that a 404 is an
HTML page carrying the nav and the reason, that `GET /api/jobs/{id}` still answers JSON, and that an
htmx request still gets JSON so its alert can read `detail`.

Final: **5223 passed, 3 skipped, 1 deselected**; `ruff check --select F,E9` clean.

## Out of scope / still open

A follow-up pass closed everything on this list except the three below, which need more than a
template or a route — see `docs/roadmap.md`'s "Closed by the follow-up pass" for what landed, and the
Corrections section at the end of this file for the one defect the first pass shipped.

- **"Scheduled" is a state nothing can produce.** No date picker, no scheduler. The card now says so
  rather than implying one exists; closing it means a real scheduling trigger.
- **No way to delete or archive a reel.** The list can be filtered by status now, which was the
  pressing half; removal still has no route, and would have to leave `load_reel_stats()` consistent.
- **These conventions are kept by convention.** Nothing guards against a class referenced in markup
  and defined in no stylesheet, a control with no accessible name, or a polled fragment with no live
  region — each of which this review found in production, and each of which a future template can
  reintroduce silently. An AST or template-lint guard in the style of `tests/test_module_seams.py`
  would make them structural.

## See also

- `docs/design.md` §8 — the conventions this settled, and §9 on why the persona set is chosen for the
  surface.
- `docs/architecture.md` — the `ui/` section.
- `CONTEXT.md` — the UI vocabulary table.
- `CLAUDE.md` — Key conventions, for the rules a future template has to keep.

## Corrections

**The captions this review asked for were wired to the wrong format.** The first pass added
`<track kind="captions" src=".../subtitles">` to the operator's video — and `/subtitles` serves
`application/x-subrip`. A `<track>` renders WebVTT and nothing else: handed SubRip it displays no
captions and reports nothing, so the fix looked done and did nothing. Found by re-reading the diff
rather than by a reviewer, which is the argument for re-reading the diff. Closed with
`engine/render/srt.py::srt_to_vtt()` and `GET /api/cuts/{id}/captions.vtt`; the `.srt` stays the
download, since that is what an editor and both publish targets want.

Worth noting what the accessibility reviewer did and did not catch here. It correctly identified that
the SRT already existed and was never wired as a `<track>` — the finding was right. The format was
not part of the finding, and the fix inherited that gap. A finding naming the element but not the
wire format is half a specification.

Later findings from any review round on PR #77 belong below this line.
