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
- `_fallback_visual(stub, niche)`: football niche as before; otherwise the beat's person name, or
  `"{niche} {section}"` with the niche cleaned.
- `_fallback_caption_hashtags(reel.niche)`: football or blank niche as before; otherwise
  `"{Niche} breakdown #{tag}"` and up to 15 hashtags, the niche's own four first, then generic ones,
  duplicates removed. The tag keeps letters, combining marks and digits; with nothing left it is
  omitted. `PlatformGuide` needs 5 hashtags and the scorer wants 10; the list has at least 11.

## 4. Behavior changes

Structured path, no niche (or whitespace/control characters only):

- `guide.niche` is `football` (was `general`, or the whitespace itself), so scoring uses the football
  vocabulary and the structured quality gate can score differently.
- The visuals prompt and the caption prompt say `NICHE: football` (were `general`).
- Unchanged: the title "Squad Review" and the fallback caption, hashtags and visuals. (A
  whitespace-only niche, which used to appear in them verbatim, is now treated as none.)

Structured path, explicit non-football niche: the fallbacks above.

Standard path: a whitespace-only `guide.niche` from the LLM now gets the generic enrichment prompt
(was football), matching how it is scored.

## 5. Not done

- The conflict beat stays sports-worded ("sports video", "this squad").
- `hook_variants` still receives `reel.niche`, so a blank niche reads as general there.
- The visuals prompt examples, the judge prompt and the default TTS voice are unchanged.

## 6. Verification

- `tests/test_structured_niche.py`: 5 tests committed first, passing on the old code (football and
  blank fallbacks, an explicit niche's title); 18 more for the new behavior.
- `test_enrichment.py`: the tests of the removed blank-means-football rule are replaced.
  `test_generate_task.py`: two calls gain the new required `niche` argument; wording in two comments.
- 20 hand-written mutants over the four changed modules: all killed.
