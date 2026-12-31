# Product

What this is for, and the decisions that follow from that. Written because several engineering
questions in `docs/known-limitations.md` could not be answered from the code — the same change is a
defect or an accepted trade-off depending on what the product is meant to be.

Scope note: this describes a tool built by one person for their own use and their own child. It is
not a multi-tenant service, and most guarantees below would need rethinking under a second operator.

---

## What it is

**Two products, sharing the parts worth sharing.**

1. **A reel generator.** An operator gives it a topic or a script; it writes a production guide with
   an LLM, sources footage and photos, synthesises a voiceover, renders a vertical video per
   platform, and publishes to YouTube Shorts or Instagram Reels after the operator approves it.

2. **A children's learning platform.** A parent releases short video lessons and check questions to
   their own child, who works through them on a tablet in a separate, deliberately minimal app.

They are not one product with two faces, and they are not two unrelated apps in one repository. The
learning platform **uses the reel generator's components to make the videos a child watches** — that
is the whole point of them living together. A lesson is built from a Cut the operator already made
and approved: its rendered video, its voiceover, its captions.

### The boundary, and why it is a rule

The two may be split later. That stays possible only while the dependency runs one way:

```
children's learning  ──uses──►  reel generator
children's learning  ◄──────    reel generator        never
```

Concretely, as enforced by `tests/test_product_boundary.py`:

- **Nothing in the reel generator may import the learning platform.** Not the render pipeline, not
  the generation pipeline, not the operator's reel routers, not the reel workers. One import the
  other way and the reel generator stops being extractable without the children's platform coming
  with it.
- **Four named modules cross the other way**, listed as `BRIDGES` in
  `tests/test_product_boundary.py`: `from_cut.py` (an approved Cut becomes a lesson),
  `make_lesson.py` (a typed topic becomes one), `lesson_video.py` (its narration and captions) and
  `studio.py` (plans a course through the same provider). Three of them exist to BUILD A VIDEO, which
  is the one thing the learning platform genuinely cannot do by itself; `studio.py` crosses only for
  the LLM provider it drafts through. Each is separately
  tested for still crossing, so the list cannot quietly overstate the rule. Everything else in the
  platform gets what it needs from `packages.py` / `play.py` / `children.py`, so the platform's own
  surface can be described without reference to video rendering.
- **The child's app crosses nothing.** `api/child_app.py` is a separate process that must not import
  an operator, reel, credential or publishing module, and whose container has no route to the
  internet. That is checked by loading it in a fresh subprocess and inspecting the modules it
  actually pulled in (`tests/test_child_app.py`), which catches a transitive import the static rules
  above cannot see.

What the two genuinely share today, and would have to be untangled by a split: one PostgreSQL
database (the `kls_*` tables sit beside `reels`/`cuts`), one operator process and login, and the LLM
provider plumbing the bridge module uses to draft check questions.

### What it is not

- Not a service for other people's children. No per-object ownership, one shared operator password,
  no audit of who did what.
- Not an unattended content pipeline. See the invariant below.
- Not an engagement product. The child's app has no scores, streaks, leaderboards, notifications or
  infinite feed, by construction and not by configuration.

---

## Decided

### Nothing reaches the public, or a child, without a person approving it

**Decided 2026-12-30.** Approval is the quality gate, the safety gate and the educational-accuracy
gate. There is no unattended path and the system is not designed to be safe if one is added.

- **Publishing** requires `Cut.approved_at`, enforced in the router and again in the worker before
  any upload. The mechanism and the hole it closed are in `docs/known-limitations.md`.
- **Reaching a child** requires the parent's approval of that exact version, plus a second reviewer:
  an educator, or a passing AI answer-key check (`packages.REVIEWERS`). For a family topic the AI
  check does not count — it takes an educator or an `elder` who knows the subject
  (`FAMILY_REVIEWERS`). The AI check never substitutes for the parent, only ever for the educator.

This is the decision that keeps several known weaknesses in the "accepted" column rather than the
"blocking" one: the quality scorer can be out-argued (ARCH-01) and a timed-out upload can be
retried into a double post (ARCH-03), and in both cases a person is standing between the system and
the outcome. Remove the human and both become defects immediately.

### Factual accuracy and groundedness are floors, not weights

**Decided 2026-12-31.** Everything else the quality system produces is a weighted signal, which meant
an engaging-but-wrong script could outscore a dull-but-correct one, and best-of-three would ship the
least-bad of three attempts that had each failed. "The operator should notice" was the only thing
between a confidently wrong guide and a platform.

Two of the LLM judge's five dimensions are now **floors** (`engine/generation/llm_judge.py::FLOORS`,
12/20 each): `factual_accuracy` and `hallucination_risk` — the two it is already asked to score
against the source. Below a floor, the guide is refused whatever its total.

- Applied **per attempt**, so three attempts that each fail a floor produce no guide and a failure
  naming the dimension and the attempt, rather than the highest-scoring refusal.
- A floor-failing candidate is not eligible for best-of-N at all. Best-of-N exists so a near-miss is
  not wasted; a refused guide is not a near-miss.
- On an AUTO-DETECTED structured guide, a floor failure falls through to the standard path, the same
  as a low score. The explicitly chosen "I wrote a script" path is EXEMPT and the guide is accepted
  with the verdict recorded as `job.meta["own_script_floor_failures"]` — the floors exist to stop a
  wrong guide WINNING against alternatives, and there are none here; falling through would replace
  the person's own words, which is the one thing that path exists to prevent. See
  `docs/evaluation.md`.
- The judge's per-dimension scores are persisted on its `StageEvent`, so a refusal can be explained
  after the fact.

**Only those two**, deliberately. Age-appropriateness was considered and held back: nothing currently
asks the model about it, so a floor there would need its own judged dimension and a calibration set
first — a floor on an uncalibrated signal rejects good content at a rate nobody can predict. The same
reasoning is why the existing weighted dimensions stay weights.

**12/20 was itself unmeasured when it shipped**, which is the same objection turned on this decision,
and it has since been measured against the judge actually configured here: a real stored guide scored
18-20 on both floored dimensions across three runs, and the same guide with invented claims appended
scored 2-3. Six points of headroom below, nine above. The numbers, the method and the two limits (one
guide; the local-Ollama path still unmeasured) are in `docs/evaluation.md`.

**Fails open when the judge does not run.** An LLM or parse failure yields a neutral 50 and no
dimensions, and no dimensions means no floor was *measured*, so nothing is refused. Refusing every
guide whenever the judge is unreachable would turn a provider outage into a total outage, and a person
still approves every cut.

**What this is not.** It refuses confidently-wrong content *as judged by an LLM reading the same
source the guide came from*. That is a materially better gate than a weighted average — a
dull-but-correct guide can no longer lose to an engaging-but-wrong one — but it is not fact-checking,
and it cannot catch a claim that was already wrong in the source context. That is the remaining open
question below.

### A child's evidence may be sent to an AI provider; a child's identity may not

**Decided 2026-12-31.** A parent may want help reading what their child is finding hard, and that
analysis may use an external model. What leaves the household is bounded by kind, not by promise.

**May be sent** — the evidence of learning:

- skill codes (`M03`), and the package code of the item answered
- whether each answer was right, and whether a hint was used (`correct`, `assisted`)
- the order and timing of attempts (`seq`, `at`), and the derived stage per skill

**Must never be sent** — anything that identifies the child:

- `alias`. This is the only free text about a child anywhere in the system, and the only field that
  names them.
- `age_band`, `band_confirmed_on`, `theme` — an age and a preference, next to a learning history, is
  a profile rather than evidence.
- device tokens, pairing codes, backup key codes, `child_id` as a stable key across requests.

**This is cheap to hold because the data is already shaped for it.** A child's answers are
multiple-choice: `kls_event` stores an `option_id`, never anything the child wrote. There is no free
text from a child in this system to leak, which is a property worth keeping — a future "explain your
answer" field would change this decision, not just extend it.

**Ask whether a model is needed at all first.** `engine/learning/evidence.py` already folds a child's
events into a stage per skill (`Independent` / `Applied` / `Retained`) and a `needs_practice` flag,
locally, with no LLM, and the parent's progress page already shows it. An external model adds
narrative and suggestions on top of an answer the system can already compute. Where the analysis can
stay local — the enrichment provider falls back to a local Ollama — it should, because the safest
version of this decision is the one where nothing leaves the machine.

**Operational rules.** Parent-initiated, never automatic or scheduled. Anything a model suggests comes
back to the *parent* as advice; it cannot become content a child sees without the two approvals that
already gate `release()`. And it belongs on the parent's side of the boundary: the child's app imports
nothing, and a module that reaches into `engine.generation` for this would be a FIFTH crossing of
the product boundary, which `tests/test_product_boundary.py` refuses until it is added to `BRIDGES`
deliberately.

### A child's record is kept while they are using it, and deletion is the mechanism

**Decided 2026-12-31.** Two parts of yesterday's recommendation did not survive contact with the
code, and are recorded here rather than quietly dropped.

**No time-based pruning of events.** The recommendation was 24 months. Reading `evidence.py` says
that is both unnecessary and incoherent:

- *Unnecessary.* A sitting is at most one lesson and three checks, three or four times a week — about
  1,500 rows over two years. There is no storage problem to solve.
- *Incoherent.* EV-1 is explicit that "a stage is always the result of replaying the events in order".
  Deleting old events does not trim a record, it **regresses the child's stages**: "Retained" is
  earned by recall spaced a week or more apart, so pruning the evidence un-earns it. Keeping a
  derived stage past the prune would mean storing what EV-1 says is never stored — a bigger design
  than the problem.

So retention is: **a child's record is kept for as long as they are using the app, and the parent
deletes it when they are done.** Export first if they want a copy. If a storage policy is ever
genuinely needed, it needs a stage-snapshot design and an EV-1 amendment, not a `DELETE` on a timer.

**Deletion is three promises, not one.** They are genuinely different strengths, and the previous
screen overstated the weakest by stating them together. The correction the code forced: this app's
**own** backup files are *deleted*, not merely orphaned — `delete_child` already unlinks them. Only
copies the parent took elsewhere are merely unreadable.

- **Deleted for good** — every row about the child, and every backup file in this app's backup folder.
- **Made unreadable, not erased** — any copy the parent saved elsewhere. The file may still exist; the
  key is destroyed, so nobody can open it again, including them.
- **Theirs to delete** — anything they exported themselves. The app cannot reach it.

**Deletion is verifiable.** `delete_child` returns a receipt — a row count per table, the number of
backup files removed, and the code of the destroyed key — counted inside the same transaction and
under the same row lock as the delete, so the number reported is the number that went. The parent
sees it on the next page. The receipt travels in the query string deliberately **without** the
child's nickname: this is the one page whose URL must not put their name in browser history. An
unrecognised table appears in the receipt under its raw name rather than being dropped, so a future
`kls_` table shows up before anyone gives it a friendly label.

**Nothing about a child is kept in the logs.** Pinned by a test that plays a whole sitting and
asserts the alias, the chosen option and the word "correct" appear in no log record — a test rather
than a habit, because retention has to mean the database and not the database plus whatever the logs
kept.

**Lessons are not deleted with the child.** They are content the parent made, shared between
children, and not a record of anyone.

### What must be true before a child sees a lesson

**Decided 2026-12-31.** Three things are mandatory, and one tempting fourth is explicitly not
promised.

**1. The parent's approval of that exact version, plus a second reviewer.** Of the content hash, not
of "the lesson" in general. The second reviewer is an educator, or — outside family topics — a
passing AI answer-key check. Already enforced by `release()`.

**2. The answer key, re-derived independently.** The drafter is asked to produce a question *and* its
key in one breath, so until now nothing had ever checked whether the key was right — and a wrong key
is the one error neither approval reliably catches, because both approvers are reading the key
itself. Both lesson paths now ask a second time: answer these questions from the narration and the
options alone, with the marked answer withheld. `make_lesson.py` has done this for a typed topic from
the start; `from_cut()` does it for a lesson built from an approved Cut. It runs on whichever set
survived validation, so a redraft is verified rather than trusted.

The verdict is **recorded, not raised**. It becomes an `ai_check` or `ai_failed` approval of that
exact version, and `release()` needs the parent plus an educator *or* an `ai_check` — so a question
whose key did not survive cannot reach a child on the AI's word, while the rest of the lesson stays
inspectable and the parent is told which question and why. An `ai_failed` also removes an earlier pass
and undoes the parent's approval, so a later failure reopens something already approved.

This **fails closed**, unlike the reel pipeline's quality floors: a disagreement, an answer outside
the options, an unreadable reply, or the verifier's own `0` — "the narration does not clearly support
any option" — all record a failure. A question the video does not answer is not a question to ask a
child. A provider that cannot be reached at all is the one case that still fails the build outright:
a reply we received but cannot trust is a verdict, no reply is not a verdict, and importing questions
nothing could release would only leave them to be deleted and redone.

This pass examines answer keys only. It says nothing about the lesson itself, so a lesson still needs
a human reviewer; the AI check never substitutes for the parent, only ever for the educator.

**3. Every claim traceable to the video's own narration.** The questions are drafted from `vo_script`
under a prompt fence, and the reel that produced that narration cleared the `factual_accuracy` and
`hallucination_risk` floors **where the judge ran**. Be precise about that last part: the floors fail
open on a judge outage and are not measured at all when the rule score is below 55, and any Cut
rendered before the floors shipped was never checked against them. `from_cut()` gates on
`cut.status`, not on how the guide scored, so it does not re-check this.

**Not promised: that the underlying facts are true.** Every gate above checks *internal consistency* —
that the question matches the video, that the video matches the context it was written from. None of
them consults an external reference, so a context that was wrong when the operator pasted it produces
a video that is wrong, questions that faithfully test the wrong thing, and an answer key the verifier
agrees with. The honest mitigation is the human one: the teacher's review pack shows the questions
and their answers, and a parent who knows the subject is the last check. Closing it properly means a
reference to check against, which is a different feature from anything here.

### Both products, one repository, one direction

**Decided 2026-12-31.** As above. The learning platform needs the reel generator's components to
produce videos, so they ship together; the dependency direction is a rule, enforced by a test, so
that a split remains a choice rather than a rewrite.

---

## Still to decide

Nothing outstanding. The questions this document was written to answer have been answered; the next
one gets a section under **Decided** when it is.

## See also

- `docs/known-limitations.md` — what the system does not guarantee, and the enforced invariants.
- `docs/design.md` — the engineering decisions and their trade-offs.
- `docs/architecture.md` — module-by-module breakdown.
- `docs/specs/2026-12-learning-p0-build-spec.md` — the children's platform's own requirements.
