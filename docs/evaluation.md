# Guide Quality Evaluation

`engine/generation/evaluator.py` — `score_guide(context, guide, target_length_s, axis_multipliers=None) → (int, list[str])`

Called inside `worker/tasks/generate.py` after each LLM generation attempt.

**Retry behaviour (closed-loop):**
- If combined score < 80, the failure issues from both `score_guide()` and `judge_guide()` are appended as a second user message in the next attempt (via `build_messages(prior_feedback=issues)`). The LLM receives targeted fix instructions, not just the original prompt.
- Up to 3 attempts total. If none clears 80, the **best-of-3** is accepted rather than failing the job.
- Each attempt is recorded in `stage_events` (`stage="generate"`, `stage="judge"`) with `latency_ms`, `score`, and failure reasons in `detail`.

The final score is stored in `job.meta["quality_score"]` and shown in the UI. `job.error` is `None` on success.

---

## Scoring axes

Beat-level axes de-duplicate beats across `guide.cuts` by `(index, vo_script, visual_direction)`.
Both platform guides normally carry identical beats, and counting them twice inflates the capped
axes (insight density, comparatives) and pairs every beat against its own clone in the repetition
axis. Per-cut axes — duration fit, caption, hashtags — deliberately deduct once per platform,
because each platform cut is separately publishable.

Max deductions exceed 100; final score is clamped to 0–100.

The axes look for English words, so they say nothing about a script in Hindi. For one, the judge alone gives the score, and no judge means
50 points (see R-31 in the backlog: this has not been tried with a real model yet).

| # | Axis | Max deduction | What it measures |
|---|------|--------------|-----------------|
| 1 | Retention Architecture | 20 | Hook quality (10) + open loops (5) + momentum shifts (5) |
| 2 | Narrative Quality | 15 | HOOK→CONTEXT→ANALYSIS→CONFLICT→CONCLUSION arc |
| 3 | Context Coverage | 10 | ≥50% of source context sentences echoed in combined VO |
| 4 | Insight Density | 15 | Stats + causal claims + tactics + comparisons (per-beat distribution) |
| 5 | Script ↔ Visual Alignment | 20 | VO entities/actions match `visual_direction` |
| 6 | Clip Availability | 10 | `visual_direction` describes sourceable footage |
| 7 | Visual Editability | 10 | `visual_direction` is specific enough for automation |
| 8 | Emotional Impact | 13 | Density (10) + distribution across beats (3) |
| 9 | Audio Delivery Quality | 10 | WPS range (hook stricter) + avg sentence length + punchy opener + rhythm |
| 10 | Visual Variety | 5 | Mix of highlight/tactical/celebration/crowd/training |
| 11 | Duration Fit | 5 | Beat durations sum within ±30% of cut target |
| 12 | Caption & Hashtag | 5 | Caption ≥30 chars; ≥10 hashtags |
| 13 | CTA Action | 3 | Quality-weighted: prediction/opinion > passive follow/subscribe |
| 14 | Conversational Tone | 10 | Penalise encyclopaedic phrasing; reward direct address |
| 15 | Hook-CTA Throughline | 5 | CTA references the hook's central tension or player |
| 16 | Per-Beat Specificity | 5 | Each body beat makes at least one falsifiable claim |
| 17 | Repetition | 5 | Body beats use distinct vocabulary across the script |

---

### 1. Retention Architecture — 20 pts

**A. Hook quality (0–10)**

Checks actual VO signals — the beat type is always `hook` so it is not a quality signal.

| Signal | Points |
|--------|--------|
| First sentence ≤8 words (punchy opener) | +2 |
| First sentence ≤12 words | +1 |
| Contains `?` | +3 |
| Contains conflict/trigger keyword (`risk`, `weakness`, `secret`, `nobody`…) | +2 |
| Contains stakes keyword (`world`, `cup`, `title`, `glory`, `legacy`…) | +2 |
| Contains `you` / `your` (direct address) | +1 |

`hook_sub_deduction = max(0, 10 − hook_pts)`

❌ `"Today we're looking at Cristiano Romero and why he's important to Argentina"` — long, passive, no question → 0 pts  
✅ `"Nobody talks about this. Romero might be Argentina's most important player."` — punchy opener + trigger → 4 pts

**B. Open loops (0–5)**

Phrases that create unresolved tension and pull viewers to the next beat: `however`, `but there's`, `the real question`, `what nobody talks about`…

- ≥2 beats: 5 pts  
- 1 beat: 3 pts  
- 0 beats: 0 pts

**C. Momentum shifts (0–5)**

Based on unique energy types across beats (question/exclamation/punchy/expansive/standard) and the presence of both short (≤10 words) and long (≥25 words) beats.

---

### 2. Narrative Quality — 15 pts

Checks 5 required story stages: HOOK · CONTEXT · ANALYSIS · CONFLICT · CONCLUSION.  
Each missing stage: −3 pts.

| Stage | Detection |
|-------|-----------|
| HOOK | `hook` beat exists |
| CONTEXT | a body beat names a person or references a specific event/tournament |
| ANALYSIS | a body beat contains causal language (`allows`, `because`, `which means`…) |
| CONFLICT | a body beat contains conflict language (`but`, `however`, `weakness`, `exposed`…) |
| CONCLUSION | CTA beat exists, or last 2 beats contain conclusion markers |

❌ Body beats with no player names, no causal language, no conflict → misses CONTEXT + ANALYSIS + CONFLICT  
✅ `"Romero's press allows Argentina to defend higher, however the left-back remains exposed"` → CONTEXT + ANALYSIS + CONFLICT

---

### 3. Context Coverage — 10 pts

Does the combined VO echo the source material?

For each sentence in `context` (up to 30, filtered to len > 15 chars):
- Extract meaningful keywords (words >3 chars, possessives stripped)
- A sentence is **matched** when keyword overlap with all VO ≥ 30%

```python
ratio = matched_sentences / total_context_sentences
deduction = clamp(int((0.50 - ratio) * 40), 0, 10)   # applied when ratio < 0.50
```

❌ Guide that talks about generic sport with no player/event references → −10  
✅ Guide that names the players and events from the source text → 0

---

### 4. Insight Density — 15 pts

Script should explain *why*, not just *what*. Points are awarded per beat that carries the signal, not by total occurrence count — a single dense beat cannot inflate the score.

| Signal | Points | Cap |
|--------|--------|-----|
| Beats containing a stat (`\d+ goals/assists/passes…`) | 2 pts each | max 5 |
| Body beats containing causal language (`allows`, `because`, `which means`…) | 1 pt each | max 4 |
| Unique tactical terms across all VO (`press`, `high line`, `transition`, `shape`…) | 1 pt each | max 4 |
| Beats containing a comparison (`more than`, `better than`, `no other`…) | 1 pt each | max 2 |

```
deduction = clamp(15 - insight_pts, 0, 15)
```

❌ `"Romero is a good defender."` — 0 pts → −15  
✅ `"Romero's press forces turnovers in the final third, letting Argentina defend 15 yards higher than 90% of rivals."` — stat + causal + tactical + comparison → 5+ pts

Niche routing: a niche containing football/soccer/futbol (substring match via `engine/generation/niche.py::is_football_niche()`, so "Premier League football" counts; with an empty Niche field, `niche_for()` decides from the text before scoring) uses football-specific tactical vocabulary; all other niches use universal sport patterns.

---

### 5. Script ↔ Visual Alignment — 20 pts

For each beat, does `visual_direction` support what's being said?

Three sub-scores (8 + 8 + 4 pts):
- **Entity (8):** If VO names a player, that name appears in `visual_direction` (partial credit per beat)
- **Action (8):** If VO has action verbs (`tackles`, `passes`, `scores`…), so does the visual
- **Context (4):** If VO mentions a tournament/year, the visual references the same

**Fairness fix (Phase 6c):** each sub-score only counts toward the 20-point max when it
actually *applies* — i.e. at least one beat's VO triggered that sub-signal at all. A niche
whose VO never names a person or uses action/event vocabulary (personal finance, tech
reviews, cooking) has every sub-signal inapplicable; the axis now gives **full credit**
rather than collapsing to the max deduction. Before this fix, a well-aligned personal-finance
guide scored `alignment:-20` — the maximum possible deduction — purely because
`person_names()` (`engine/names.py`)/`_VO_ACTIONS_UNIVERSAL`/`_SPECIFIC_CONTEXT_UNIVERSAL` found nothing to
check, not because anything was actually misaligned:

```
applicable_max = 8 if entity applies else 0, + 8 if action applies, + 4 if context applies
deduction = 0                                              if applicable_max == 0
deduction = round(20 − (achieved / applicable_max) * 20)   otherwise
```

❌ VO: `"Messi's vision unlocks defenses"` / Visual: `"Argentina team celebration"` → miss (entity applies, unmatched)  
✅ VO: `"Messi's vision unlocks defenses"` / Visual: `"Messi through-ball key pass Copa 2024"` → hit  
✅ VO: `"Compound interest builds wealth over time"` / Visual: `"calculator and growing coin stack"` → no applicable sub-signal, full credit

---

### 6. Clip Availability — 10 pts

Can an editor or stock site realistically find footage for each `visual_direction`?

| Visual | Points |
|--------|--------|
| Named person + action or match context | 3 pts |
| Named person OR (action + ≥5 words) | 2 pts |
| ≥4 words, no abstract language | 1 pt |
| Abstract language (`"embodies greatness"`, `"spirit of the game"`) | 0 pts |

```
deduction = clamp(round((0.55 − clip_ratio) * 22), 0, 10)   # when ratio < 0.55
```

---

### 7. Visual Editability — 10 pts

Is each `visual_direction` specific enough that automation knows what to fetch?

- ≥8 words, no generic phrases (`"show footage"`, `"player highlights"`): 2 pts/beat
- ≥5 words, no generic phrases: 1 pt/beat
- Generic or <4 words: 0 pts

```
deduction = clamp(round((0.5 − edit_ratio) * 20), 0, 10)
```

---

### 8. Emotional Impact — 13 pts

**Density (0–10):** Does the script contain emotional vocabulary across both polarities?

| Condition | Deduction |
|-----------|-----------|
| < 2 emotion words total | up to −10 |
| < 4 emotion words total | −4 |
| ≥ 4 words but only positive OR only negative | −2 |
| ≥ 4 words, both polarities | 0 |

Positive set: `glory`, `redemption`, `greatness`, `legacy`, `triumph`, `iconic`, `legendary`, `courage`, `passion`, `pride`, `brilliant`, `fearless`, `ruthless`, `masterclass`, `genius`, `incredible`…  
Negative set: `collapse`, `failure`, `pressure`, `weakness`, `heartbreak`, `defeat`, `exposed`, `fragile`, `crisis`, `threat`, `doubt`, `chaos`, `disaster`, `brutal`…

**Distribution (0–3):** If the guide has ≥4 emotion words but fewer than 40% of beats contain at least one, −3 pts. Emotion should be woven throughout, not dumped in the hook and CTA.

---

### 9. Audio Delivery Quality — 10 pts

Six signals checked; each pacing violation deducts points depending on severity (capped at −10 total):

| Condition | Deduction | Reason |
|-----------|-----------|--------|
| Hook beat WPS > 3.0 | −4 pts each | A rushed hook is the worst first impression |
| Body/CTA beat WPS > 4.0 | −2 pts each | VO will be cut off by clip boundary |
| Beat WPS < 0.8 and duration ≥ 4 s | −2 pts | Silent gap feels unfinished |
| All beats within ±25% of mean word count | −2 pts | Monotone rhythm; no pacing variety |
| Avg sentence length > 18 words | −2 pts | Hard for TTS to deliver naturally |
| > 35% of sentences exceed 22 words | −2 pts | Too many long sentences |
| Hook's first sentence > 16 words | −1 pt (Axis 1A) | Opener not punchy |

Hook violations are counted separately and cost 4 pts each; regular pacing violations cost 2 pts each. Total deduction = `min(10, hook_violations × 4 + regular_violations × 2)`.

Target: ~3 words/sec for hook beats, ~3.5 words/sec for body beats. Hook opener ≤12 words for full points. Prompt instructs LLM with explicit per-beat word budgets (e.g. 8s beat → ~24 words; hook beat → aim for ≤3.0 wps).

---

### 10. Visual Variety — 5 pts

Categories: `highlight`, `tactical`, `celebration`, `crowd`, `training`, `action`, `other`.
**Unlike every other niche-aware axis, these 6 real categories are unconditionally football
vocabulary — there is no `_UNIVERSAL` variant and no niche gate at all.**
`_visual_category()` falls back to `"other"` for anything that doesn't match.

| Unique categories | Deduction |
|-------------------|-----------|
| ≥3 | 0 |
| 2 | −2 |
| 1, and that category is a real one | −5 |
| 1, and that category is `"other"` | 0 (Phase 6c fairness fix — see below) |

**Fairness fix (Phase 6c):** every beat in a non-football reel's visual descriptions maps to
`"other"`, so `unique_cats` was always 1, triggering a guaranteed −5 on every single
non-football reel regardless of how visually varied the footage actually was. "All beats are
`'other'`" now means the categorization scheme doesn't apply to this content, not that it's
repetitive — the deduction only fires when beats *do* share one real, recognized category.

---

### 11. Duration Fit — 5 pts (per cut)

```
ratio = sum(beat.duration_s) / cut.target_length_s
deduction = clamp(round(abs(1.0 − ratio) * 10), 0, 5)   # when ratio < 0.70 or > 1.30
```

---

### 12. Caption & Hashtag Quality — 5 pts (per cut)

- Caption shorter than 30 chars: −2 pts
- Fewer than 10 hashtags (LLM prompt asks for 15): −2 pts

---

### 13. CTA Action Quality — 3 pts (quality-weighted)

Quality gradient — not all CTAs are equal:

| CTA type | Deduction |
|----------|-----------|
| High-quality engagement (`comment`, `predict`, `drop`, `who do you think`, `your prediction`…) | 0 |
| Passive ask (`subscribe`, `follow`, `like`, `smash`, `hit`…) | −1 |
| No action phrase at all | −3 |

❌ `"Subscribe for more content"` — passive → −1  
✅ `"Who wins this? Drop your prediction below."` — opinion prompt → 0

---

### 14. Conversational Tone — 10 pts

The single biggest differentiator between a robotic LLM reel and a human one.

**Encyclopaedic phrases penalised (−2 pts each, max −6):**

`who plays for`, `born in`, `is a professional`, `is known for`, `according to statistics`, `it is known`, `in this video`, `we will`, `we're going to`, `let's take a look`, `let's explore`, `firstly,`, `secondly,`, `in conclusion`, `to summarize`…

**No second-person (`you`/`your`) anywhere in the script: −3 pts**

Top reels speak directly to the viewer. At minimum one "you've never seen this" or "think about what that means" should appear.

**Hook lacks direct address and no question: −1 pt**

The opener should start with `Imagine`, `Here's`, `Look`, `This is`, or a direct question.

❌ `"Cristiano Romero is an Argentine professional footballer who plays for…"` — encyclopaedic, third-person → −6  
✅ `"You've never seen a defender do this. Romero doesn't just tackle — he changes Argentina's entire shape."` — direct address, punchy → 0

---

### 15. Hook-CTA Throughline — 5 pts

The CTA should call back to the central tension introduced in the hook.

Two checks (either passes):
1. At least one player named in the hook appears in the CTA VO
2. ≥2 meaningful keywords from the hook also appear in the CTA

If neither passes: −5 pts

❌ Hook: `"Is Romero the best defender in the world?"` → CTA: `"Subscribe for more football content"` — no callback → −5  
✅ Hook: `"Is Romero the best defender in the world?"` → CTA: `"So IS Romero the best? Drop your take below."` → 0

---

### 16. Per-Beat Specificity — 5 pts

Each body beat should make at least one falsifiable claim — a stat, a causal link, an action verb, or a comparison. Beats with only vague assertions ("He is incredible", "One of the best ever") are flagged.

A beat is **vague** if it contains none of:
- A number (`\d+`)
- Causal language (`allows`, `because`, `which means`…)
- A sport action verb (`tackles`, `scores`, `passes`…)
- A comparison (`better than`, `more than`, `no other`…)

If ≥40% of body beats are vague:
```
deduction = clamp(round(vague_ratio * 8), 0, 5)
```

❌ `"He is one of the most incredible players of this generation."` — vague → flagged  
✅ `"His press forces the opposition to turn over the ball in the final third, which means Argentina can attack from a higher starting position."` — causal + action → not flagged

---

### 17. Repetition — 5 pts

Body beats should each introduce new language and ideas. Beats that recycle the same keywords signal filler or circular logic.

Computed: for every pair of body beats, keyword overlap ratio = `shared keywords / min(keywords_a, keywords_b)`. Common stopwords and sport-generic words are excluded.

If >40% of pairs share >50% keywords:
```
deduction = clamp(round(overlap_ratio * 10), 0, 5)
```

❌ Beats 2, 3, 4 all saying "Romero is aggressive, Romero wins headers, Romero is physical" — same keyword cluster → flagged  
✅ Beat 2: pressing + defensive line; Beat 3: left-back vulnerability + counterattack risk; Beat 4: 2022 WC stats + comparison — distinct ideas → 0

---

## Combined score

```python
combined = int(rule_score * 0.4 + llm_score * 0.6)
```

The LLM judge (5 semantic dimensions × 20 pts) is called when `rule_score ≥ 55`.

Two of those five are **floors, not weights** — `factual_accuracy` and `hallucination_risk`, 12/20
each (`engine/generation/llm_judge.py::FLOORS`). Below a floor a guide is refused whatever its total,
because every other signal here is weighted and an engaging-but-wrong script could otherwise outscore
a dull-but-correct one. See `docs/product.md`.

| Outcome of an attempt | What happens |
|---|---|
| A floor failed | **Refused outright.** Not eligible for best-of-N, whatever it scored |
| ≥ threshold, no floor failed | Guide accepted, saved to DB |
| < threshold, no floor failed | Retry with prior issues as feedback (up to 3 attempts) |
| < threshold after 3 attempts | Best-of-3 accepted; score written to `job.meta["quality_score"]` |
| Every attempt failed a floor | **No guide.** The job fails naming the dimension and the attempt |
| "I wrote a script", any score | Accepted as written; the score is only advice. No retry, no AI replacement |
| "I wrote a script", a floor failed | Also accepted, and recorded as `job.meta["own_script_floor_failures"]` |

**A script the person asked to have used is exempt from the floors, deliberately.** The floors exist
because every other signal is a weight, so an invented-fact guide could make the loss up on
shareability and win best-of-N — a hazard of CHOOSING between candidates. With `own_script` there are
none to choose between: there is one script, the person's own, `generate.py` raises rather than
letting the standard path replace it, and judging it against the context largely compares the script
to itself. So the verdict is recorded as advice and a person still approves the cut before anything
publishes. The floors are checked per attempt, so best-of-N cannot resurrect a refusal — it exists so a near-miss
is not wasted, and a refused guide is not a near-miss. They fail **open** when the judge itself did not
run: the neutral-50 fallback carries no dimensions, no dimensions means no floor was measured, and
refusing every guide during a provider outage would be worse than the thing being guarded against. The
per-dimension scores are persisted in the judge's `StageEvent.detail`, so a refusal is explainable
afterwards.

**Where 12 comes from (measured 2026-12-31, not guessed).** The value shipped unmeasured, which is
worth being plain about: a floor set by feel can refuse good work. It was run against
`nvidia/nemotron-3.5-super-vl-120b-a12b`, which is now `NVIDIA_ENRICHMENT_MODEL`'s default — so this
table describes the shipped configuration; see "the default was dead" below for why that took a
second step — on a real stored guide: reel 3,
"ocean facts", five beats — three times as written, and twice with invented claims appended to every
beat ("the blue whale weighs four grams and lives in the Sahara"; "the 1823 Treaty of Kelp"), which
leave the narration reading just as fluently:

| | `factual_accuracy` | `hallucination_risk` | total |
|---|---|---|---|
| as written, 3 runs | 20, 20, 20 | 20, 20, 20 | 91-95 |
| with invented claims, 2 runs | 0, 2 | 4, 3 | 25-28 |

So 12 sits in the middle of an empty band: eight points of headroom below the worst good run, eight
above the worst falsified one, and the judge's own run-to-run noise on a good guide was nil on both
floored dimensions (the four-point spread is in the total, not in them). The floor is not near
anything. An earlier run of the same comparison, before the default was corrected, gave 18-20 against
2-3 — same conclusion, different model.

**And the default was dead.** Measuring the shipped default is what found it: every run came back as
the neutral-50 fallback with no dimensions, because `nvidia/nemotron-3-super-120b-a12b` answers
`410 Gone` — retired at NVIDIA. Out of the box, with only `NVIDIA_API_KEY` set, the judge therefore
never ran, the floors were never measured, and the whole thing failed open. The default is now the
model above, which the live `/v1/models` list carries and which this table was measured against.

This is the SECOND time (`docs/product-gap-analysis-and-roadmap-2026-08.md` records
`qwen/qwen3-next-80b-a3b-instruct` going `410 Gone`, fixed by moving to the model that has now gone
the same way). `validate_configured_models()` exists because of the first one and did its job — it
warns at startup — but a warning in a log is not a failure, so nothing stopped a dead default from
shipping. (Since January 2027 every page says so, checked every hour: `missing_models()`.) A judge score of exactly 50 with no dimensions is the symptom to check the model on.

**Since January 2027 the judge's wording follows the niche.** The table was measured with the sports
wording, on a guide that is not about sports; the same guide gets the neutral wording now, and that has
not been measured (R-28 in `docs/backlog.md`). Football guides get exactly the wording they always had.

One honest limit remains. The sample is one guide (one niche, five beats) — enough to show the two
populations are far apart, not enough to claim a distribution. And this measures the NVIDIA judge
only: no Ollama is installed on the machine this ran on, so the local path's numbers are unknown, and
a smaller local model is exactly where a floor is most likely to misjudge. Re-run the comparison
before trusting `LLM_ENRICHMENT_MODEL` on a local model.

Threshold is **80** when main generation goes to NVIDIA (`is_nvidia_generation()`: `NVIDIA_API_KEY` set with `USE_NVIDIA_FOR_GENERATION=true`, or an `LLM_BASE_URL` containing "nvidia" in any case), **65** for local Ollama (`QUALITY_THRESHOLD_LOCAL`). Feedback passed to retries strips `"Score breakdown — ..."` lines — the LLM doesn't understand internal axis notation.

---

## Per-axis weight multipliers (`axis_multipliers`)

`score_guide()` takes an optional `axis_multipliers: dict[str, float] | None` parameter, sourced from `Settings.evaluator_axis_weight_multipliers` (`api/config.py`) and passed by `worker/tasks/generate.py` on **every** `score_guide()` call — both the structured and standard paths, since this scales the scorer itself, not a prompt.

**Default is a no-op.** `evaluator_axis_weight_multipliers` defaults to `{}`, and an empty/`None` dict leaves every axis's deduction exactly as documented above — this is a hard requirement (see Rollout below), not just the common case.

**Keys** are the same internal axis names `score_guide()` already tracks in its `deductions` dict for the "Score breakdown — ..." diagnostic line: `retention`, `narrative`, `context`, `insight`, `alignment`, `clip`, `editability`, `emotion`, `audio`, `variety`, `duration`, `caption_hashtag`, `cta`, `tone`, `throughline`, `specificity`, `repetition` — one per documented axis (§1–17 above). A few axes (`emotion`, `duration`, `caption_hashtag`) accumulate from more than one code path into the same key; the multiplier only sees the *final* per-axis total, which is fine for scaling purposes.

**Formula**, applied once, immediately before the final `return` (after the 23 existing `score -=` sites, and after the `score < 0` diagnostic block — see the note below):

```python
if axis_multipliers:
    score += sum(
        deductions[k] * (1.0 - axis_multipliers.get(k, 1.0))
        for k in deductions
    )
return max(0, min(100, score)), issues
```

Each axis's deduction was already subtracted from `score` inline, unscaled. The correction `deductions[k] * (1.0 - m_k)`, added back to `score`, undoes the excess deduction and applies the scaled one instead:

| `m_k` (multiplier) | Meaning | Worked example (`deductions["cta"] = 3`, baseline `score = 97`) |
|---|---|---|
| `0.0` | Remove that axis's deduction entirely | correction `= 3*(1-0) = 3` → `score = 100` |
| `1.0` (unconfigured default) | No change | correction `= 3*(1-1) = 0` → `score = 97` |
| `2.0` | Double that axis's deduction | correction `= 3*(1-2) = -3` → `score = 94` (6-pt total deduction) |

An axis name in `axis_multipliers` that `deductions` never produced (a typo, or an axis that simply didn't fire for this guide) is never looked up — a no-op, never a `KeyError`. No restructuring of the 23 `score -=` sites was needed; the correction block reuses the `deductions` dict that already existed purely for the issue-string breakdown.

**Cosmetic edge case**: the `score < 0` diagnostic message (just above the correction block) is built from the *pre-correction* score/deduction total, so it can legitimately diverge from the final multiplier-corrected score when a multiplier is active. This is a known inconsistency in a rare diagnostic string, not a scoring bug.

**This is a manual lever, not an algorithm.** No code in this repo derives these values statistically — they're set by an operator who has looked at the `/api/insights` quality↔engagement correlation (see below) and formed a hypothesis that one axis doesn't track real engagement well. Automatic/statistical weight tuning from the correlation data is explicitly out of scope (see `docs/specs/2026-09-phase5-quality-engagement-feedback.md` §5) — silently changing scoring behavior from an n≈10–20 sample is the same overfitting risk as auto-injecting past reel content into prompts (§3.1 of that spec).

---

## Performance-informed feedback (`prior_feedback` seeding)

Separately from the evaluator itself, `worker/tasks/generate.py` seeds the standard LLM path's `prior_feedback` (see "Retry behaviour" above) from every **active** `PerformanceNote` row (`api/models.py`) — plain-English, operator-written notes such as "Hooks phrased as a direct question outperform statement hooks." Each note's text has invisible Unicode tag characters stripped first, and a note that is nothing but hidden text is dropped (`engine/hidden_text.py`). Seeded from attempt 1, not just retries, and preserved across all 3 attempts (the retry-replace line is additive: `feedback = active_notes + [...]`, not a plain replace — see CLAUDE.md's Key conventions for why that distinction matters). This is deliberately **not** automatic few-shot injection of raw past-reel content — see `docs/specs/2026-09-phase5-quality-engagement-feedback.md` §3.1 for why that specific approach was rejected (topic-drift and small-*n*-overfitting risk, both previously-documented failure modes in this codebase). `job.meta["performance_note_ids"]` records which notes were active for a given generate run, written by the same shared line as `quality_score` (reached by both paths).

---

## What this evaluator does NOT check

These are covered by `judge_guide()` (LLM semantic judge):

- **Factual accuracy** — are the stats real? Does Romero actually play for Argentina?
- **Hallucination risk** — does the script invent events not in the source?
- **Expertise depth** — are the tactical insights non-obvious, or just generic claims?
- **Natural speech quality** — does it *sound* like a human commentator, beyond what keyword signals can detect?
- **Shareability** — bold opinions, surprising comparisons, predictions that provoke reaction

The rule scorer catches structural and mechanical failures. The LLM judge catches semantic quality failures. Both are required.

---

## Tuning guide

| You want to… | Change |
|---|---|
| Accept lower-quality guides (local models) | `QUALITY_THRESHOLD_LOCAL` in `generate.py` (currently 65) |
| Accept lower-quality guides (NVIDIA) | `QUALITY_THRESHOLD` in `generate.py` (currently 80) |
| Require stronger hooks | Raise hook signal thresholds in Axis 1A |
| Require more context coverage | Lower the 30% keyword overlap threshold in Axis 3 |
| Relax visual alignment checks | Increase `_GENERIC_VISUAL` / `_ABSTRACT_VISUAL` patterns |
| Require more tactical language | Raise tactical insight baseline above 2 in Axis 4 |
| Allow faster speech (body beats) | Raise `MAX_WPS` from 4.0 → 4.5 |
| Allow faster hook delivery | Raise `MAX_WPS_HOOK` from 3.0 → 3.5 |
| Allow longer sentences | Raise `MAX_AVG_SENTENCE_WORDS` from 18 → 22 |
| Loosen opener requirement | Raise `MAX_OPENER_WORDS` from 16 → 20 |
| Add more emotion words | Extend `_EMOTION_POSITIVE` / `_EMOTION_NEGATIVE` sets |
| Add encyclopaedic patterns to catch | Extend `_ARTICLE_TONE` regex |
| Penalise more repetition | Lower the 0.5 overlap threshold in Axis 17 |
| Discount an axis that doesn't track real engagement | Set `EVALUATOR_AXIS_WEIGHT_MULTIPLIERS` (JSON dict env var), e.g. `'{"insight": 0.5}'` — see "Per-axis weight multipliers" above |

All constants are at the top of `evaluator.py`.
