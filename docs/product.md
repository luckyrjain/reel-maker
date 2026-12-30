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
- **Exactly one module crosses the other way**: `engine/learning/from_cut.py`, which turns an
  approved Cut into a lesson bundle. Everything else in the platform gets what it needs from
  `packages.py` / `play.py` / `children.py`, so the platform's own surface can be described without
  reference to video rendering.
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
- **Reaching a child** requires two approvals of that exact version — an educator's and a parent's —
  before `release()` will serve it.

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
- On the structured path, a floor failure falls through to the standard path, the same as a low score.
- The judge's per-dimension scores are persisted on its `StageEvent`, so a refusal can be explained
  after the fact.

**Only those two**, deliberately. Age-appropriateness was considered and held back: nothing currently
asks the model about it, so a floor there would need its own judged dimension and a calibration set
first — a floor on an uncalibrated signal rejects good content at a rate nobody can predict. The same
reasoning is why the existing weighted dimensions stay weights.

**Fails open when the judge does not run.** An LLM or parse failure yields a neutral 50 and no
dimensions, and no dimensions means no floor was *measured*, so nothing is refused. Refusing every
guide whenever the judge is unreachable would turn a provider outage into a total outage, and a person
still approves every cut.

**What this is not.** It refuses confidently-wrong content *as judged by an LLM reading the same
source the guide came from*. That is a materially better gate than a weighted average — a
dull-but-correct guide can no longer lose to an engaging-but-wrong one — but it is not fact-checking,
and it cannot catch a claim that was already wrong in the source context. That is the remaining open
question below.

### Both products, one repository, one direction

**Decided 2026-12-31.** As above. The learning platform needs the reel generator's components to
produce videos, so they ship together; the dependency direction is a rule, enforced by a test, so
that a split remains a choice rather than a rewrite.

---

## Still to decide

Carried from `docs/known-limitations.md`. Each is load-bearing for a decision someone will otherwise
make casually, in a pull request, without noticing a line was crossed.

**What may be sent to an external AI provider about a child?** Today: nothing, by construction rather
than by policy. `from_cut()` drafts questions from a Cut's voiceover, which contains no child data,
and the child's app cannot reach the internet. The first feature that wants to personalise to a
child's level would cross this silently.

**What are the retention and deletion guarantees for a child's learning record?** Partly built,
undocumented. Deleting a child destroys their encryption key, which makes every existing backup of
their data unreadable — a strong guarantee that is written down nowhere, including whether it is
recoverable, what happens to shared content, and what remains in logs. There is no retention period
at all: `kls_event` is append-only forever.

**What level of educational-accuracy verification is mandatory before a child sees a lesson?** Today:
a teacher approval and a parent approval of a specific version, neither of which checks a fact. An
LLM drafts the check questions from the video's own narration, so if the narration is wrong the
questions are confidently wrong in the same direction.

---

## See also

- `docs/known-limitations.md` — what the system does not guarantee, and the enforced invariants.
- `docs/design.md` — the engineering decisions and their trade-offs.
- `docs/architecture.md` — module-by-module breakdown.
- `docs/specs/2026-12-learning-p0-build-spec.md` — the children's platform's own requirements.
