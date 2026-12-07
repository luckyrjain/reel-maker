# The niche on the structured-script path

Candidate C6 of the 2026-11-03 full-codebase architecture review ("Niche profile", rated
"Speculative"). Status: implemented.

## 1. Decision on the candidate

No niche-profile abstraction. Football is the only niche that has been run, so a profile would be a
seam with one real variant. Two narrow problems are fixed instead.

## 2. Problems

1. A structured script with no niche was enriched as football (`beat_enrichment` had its own
   blank-means-football rule) but its guide got `niche = "general"`, so `score_guide()` used the
   universal vocabulary.
2. For any niche, the structured path's fallbacks were football: when the caption call failed the
   hashtags were `#football`, `#soccer` and so on, and a beat with no usable visual direction got a
   football shot description (a finance beat: `football match the verdict intense action`).

## 3. Design

- `engine/generation/niche.py::structured_path_niche(niche)`: the niche unchanged, or `"football"`
  when cleaning leaves nothing. `_generate_from_structured_script()` resolves it once and passes it
  to enrichment, both shallow-beat counts, the visuals and caption prompts, `guide.niche` and the
  fallback visuals.
- `beat_enrichment._is_football_niche()` is removed; the module uses `is_football_niche()`. Its
  generic prompt labels a blank niche "general".
- `_fallback_visual(stub, niche)`: football niche as before; otherwise
  `"{person} {niche} detail close up shot"` or `"{niche} {section} detail close up shot"`.
  The niche is cleaned and lower-cased (a capitalised "Personal Finance" would be looked up on
  Wikipedia as a person), and the query is at least five words, which the scorer needs.
- `_fallback_caption_hashtags(reel.niche)`: football or blank niche as before; otherwise
  `"{Niche} breakdown: what would you add? #{tag}"` (at least 30 characters, the scorer's minimum)
  and up to 15 hashtags, the niche's own four first, then generic ones, duplicates removed. The tag
  keeps letters, combining marks and digits, without the U+FE00-FE0F and U+E0100-E01EF variation
  selectors; with no letter or digit left it is omitted. `PlatformGuide` needs 5 hashtags and the scorer wants 10; the list has at least 11.

## 4. Behavior changes

Structured path, no niche (or whitespace/control characters only):

- `guide.niche` is `football` (was `general`, or the whitespace itself), so scoring uses the football
  vocabulary and the structured quality gate can score differently.
- The visuals prompt and the caption prompt say `NICHE: football` (were `general`, or the
  whitespace itself).
- Unchanged: the title "Squad Review" and the fallback caption, hashtags and visuals. (A
  whitespace-only niche, which used to appear verbatim in the title and fallback caption, is now
  treated as none.)

Because the vocabulary changes, a blank-niche script can land on the other side of the quality
threshold than before (on review scripts with every visual falling back the rule score moved from
20 points lower to 3 higher; one went from accepted to the standard path).

Structured path, explicit non-football niche: the fallbacks above. Their rule score differs from
what the football fallbacks scored, in both directions. On review scripts with every visual falling
back it ran from 4 points lower to 2 higher for "personal finance", and from 13 lower to 10 higher
across the niches tried (see the keyword rules in section 5). For example, with niche "weight loss
journey" one script's rule score fell from 64 to 51. At the local threshold (65) it was accepted
before (combined score 73, judge stubbed at 80) and now goes to the standard path: 51 is below the
judge cutoff of 55, so the judge is not called and 51 is its final score.

Standard path: a whitespace-only `guide.niche` from the LLM now gets the generic enrichment prompt
(was football), matching how it is scored.

## 5. Not done

- The conflict beat stays sports-worded ("sports video", "this squad"), and so does the
  caption/hashtags system prompt ("sports short-form videos").
- A football niche that names no football keyword ("Premier League", "La Liga", the accented
  "fútbol") is not recognised, so it now gets the neutral fallbacks. Enrichment and scoring already
  treated it that way. A keyword beyond the first 64 characters is not seen either.
- The niche is part of every neutral fallback query, so its words reach the scorer's keyword rules
  (so does a section name on a beat with no person, which the old default visual often carried
  too). "journey", "soul", "legacy" or "feeling" mark a visual abstract (no clip points);
  "generic" marks it generic; "analysis", "goal", "skill", "win", "title" or "warm up" put every
  beat in one visual category (variety penalty); "running" or "league" can instead satisfy an
  alignment check and raise the score. The queries are not reworded to dodge these: the same rules
  apply to a model-written visual, and the query is meant for stock search.
- The neutral fallbacks drop zero-width joiners with the other non-printable characters, which
  changes some non-Latin and emoji niches. The football branch still uses the niche uncleaned, as
  before.
- `hook_variants` still receives `reel.niche`: an unset or empty niche reads as general there, and
  a whitespace-only one is passed through as it is.
- A named beat with no Wikipedia photo still searches stock footage and the Hugging Face tiers with
  the name in the query, so someone else's face (or a generated likeness) can appear under it. The
  football fallbacks did and do the same.
- The visuals prompt examples, the judge prompt and the default TTS voice are unchanged.

## 6. Verification

- `tests/test_structured_niche.py`: 5 tests committed first, passing on the old code (football and
  blank fallbacks, an explicit niche's title); 37 more for the new behavior and the review findings.
- `test_enrichment.py`: the tests of the removed blank-means-football rule are replaced.
  `test_generate_task.py`: two calls gain the new required `niche` argument; wording in two comments.
- Hand-written mutants over the changed modules, 20 before review, 15 for the round 1 findings and
  6 for round 2: all killed.

## 7. Review

Round 1 found a regression in the first version: the neutral fallback visuals were only the
person's name, or the niche and section (often under five words), which cost an all-fallback
non-football guide up to about 19 rule-score points on the test script and could push an accepted
structured guide onto the standard path; for a short niche the caption was also under the scorer's
30 characters. Both strings were lengthened. It also found a capitalised niche being looked up on
Wikipedia as a person, an emoji niche leaving invisible hashtags, test gaps and stale docs.

Round 2 found that niche and section words in the longer visuals can move the score either way
(sections 4 and 5), that "close up portrait" asked stock search for a face next to a real name
(player beats now use the same non-portrait wording and leave the section out), three untested hashtag
cases and doc errors.

Round 3 found only doc errors: a comment that promised more than dropping the portrait wording
does, score figures that mixed rule and combined scores or came from a script the parser cannot
produce, and two imprecise statements about selectors and blank niches. Round 4 found two more
imprecisions: the threshold behind the example in section 4, and which selectors are removed.
