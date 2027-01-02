# Backlog

Everything that is known and **not fixed**, in one place. The full review of 31 December 2026 found most of it; the rest comes
from older notes. `docs/roadmap.md` tells what was built, and this file tells what is open.

How to use it: take an item, fix it in a pull request, and delete its row in the same pull request. Add a row when you find
something that you do not fix.

Priority: **1** = do next, it hurts in normal use · **2** = worth doing · **3** = small, or rare.
"Proven" says how sure it is: *run* = shown by running it, *read* = seen in the code, *expected* = not shown.

## Reels

| ID | Pr. | What happens | Where | Proven | Idea |
|---|---|---|---|---|---|
| R-4 | 3 | Ordinary phrases still count as people ("Compound Interest") when a script is scored and when a missing picture text is filled in. The clips page also says a photo of them is looked for. The render itself asks Wikidata now and leaves them out | `engine/names.py`, `clip_choice.py`, `evaluator.py`, `visual_fallback.py` | run | Needs a way to tell names apart without the network |
| R-26 | 3 | A wrong Wikipedia photo stays once a scene has it: one from before the Wikidata check, or from a render in which Wikidata gave no answer. Until then: See the clips, Use video clips instead | `resolve_or_reuse()` | run | Ask again when a kept photo was never checked |
| R-28 | 2 | The limits for the AI judge were measured with its football wording. Other topics have neutral wording now, also the one guide that was measured ("ocean facts"), and nobody has compared the scores | `llm_judge.py`, `docs/evaluation.md` | – | Measure with real scripts about other topics |
| R-29 | 3 | With an empty Niche field, a text that only mentions football (the physics of a ball, a club's money, rugby without that word) still counts as football, and so does "American football" typed into the field | `niche_for()`, `is_football_niche()` | reproduced | Type a niche; or let the AI model name the topic first |
| R-30 | 3 | A scene that had a photo that may not be posted, whose file was removed as unused and for which the next render found nothing, is black, but the cut still says that it may not be posted. It errs on the safe side; "Use video clips instead" helps | `resolve_or_reuse()`, `unsafe_assets()` | reproduced | Skip pins without a file when the cut was rendered after the removal |
| R-9 | 2 | Hindi does not work and nothing says so: empty boxes as captions, English voices only, and vowel signs are removed ("पैसे" becomes "पस") | `tts.py`, `compositor.py` | run | Say so on the form, or support it |
| R-10 | 3 | With "Auto-detect", a script that scores low is replaced by an AI one even if that scores lower, and the prompt uses only the first 2,000 characters. The page now says so; "I wrote a script" avoids it | `generate.py`, `prompt.py` | run | Keep the better of the two |
| R-11 | 3 | The target length is ignored for scripts | `script_parser.py` | run | Say the expected length on the form |
| R-12 | 3 | Captions are one plain line, without highlighted words or a title. `transition` is made and never used | `compositor.py` | read | |
| R-13 | 3 | Some emoji (🔥, ✅) are missing from the caption font | `compositor.py` | run | |
| R-14 | 3 | If the AI judge is down, it counts as 50 points, so good scripts can fail | `llm_judge.py` | read | Use the rule score alone |
| R-15 | 3 | A round-bracket note that is not closed, or runs over two lines, is read aloud | `script_parser.py` | run | |
| R-16 | 3 | A partly failed Wikipedia search is kept until the picture text changes | `resolve_or_reuse()` | read | |
| R-19 | 3 | A part that names one person shows one photo for its whole length, however long it is | `resolve_beat_assets()` | read | A closer view every few seconds |
| R-20 | 3 | On a very slow connection (about 75 seconds or more for each clip, in a reel of 16 parts) the last parts can still stay black, because even one clip for each part does not fit in the 20 minutes for a render | `RENDER_ASSET_BUDGET_S` | run (simulated) | Render again: the clips that came down are kept, so each try gets further |
| R-24 | 3 | After "Use video clips instead" there is no way back to the photo of a person, except another visual direction | `clip_choice.py` | read | A button for it; the next render must then look for the photo again |
| R-25 | 3 | Notes about a scene (black screen, licence) count from the number the AI model gave it, the table from its place in the list. If the model does not start at 0, they differ by one | `generate.py` | run | Number the scenes again when a script is saved |
| R-21 | 3 | A clip on Pexels that never downloads is tried again on every render of a part that is short of clips | `PexelsVideoSource` | run (simulated) | Bounded by the time for extra clips; remember failed clips only if it is seen in practice |
| R-22 | 2 | The quality floors are measured only against the NVIDIA judge. No Ollama was installed when they were set, and a smaller local model is where a 12/20 floor is most likely to misjudge | `llm_judge.py`, `docs/evaluation.md` | – | Re-run the comparison in `docs/evaluation.md` on a local model before trusting it |
| R-23 | 3 | A guide accepted while the judge was FAILING is not marked as unmeasured in `job.meta`: that flag keys on the rule score alone. The judge's own StageEvent does carry it | `generate.py` | read | A fourth return value from `_combined_score`, which 25 test sites unpack |
| R-17 | 3 | The same local Ollama serves reels and lessons: a call may reach its 6-minute limit | `llm.py` | expected | |

## Kids learning app

| ID | Pr. | What happens | Where | Proven | Idea |
|---|---|---|---|---|---|
| K-1 | 1 | The parts below were never tried for real: the AI model writing lessons, the real voice inside them, and an iPad | `docs/learning-trial.md` | – | Do the checks by hand with the first five lessons |
| K-22 | 2 | `TTS_PROVIDER` does not reach the kids' app: `make_lesson._voice` builds `EdgeTTSProvider` itself, so a lesson's text goes to Microsoft even with `kokoro` set. That is the wrong way round — the reel text is for a public feed, the lesson text is a child's | `make_lesson.py` | read | Route through `get_tts_provider`. Not a settings change: the audio is content-hashed into the package and its rights metadata names the voice, so every released lesson is reminted |
| K-23 | 3 | Kokoro has no speaking-rate control, so `fit_to_length` is skipped (`isinstance(tts, EdgeTTSProvider)`) and nothing holds a Kokoro reel near its target length | `tts.py`, `render.py` | read | `kokoro_onnx.create(speed=)` exists; thread a `rate` through and share `fit_to_length` |
| K-24 | 3 | Edge's own temp voice file name is fixed per cache key, so two writers of the same text+voice can land on one path — the bug class `asset_sourcer._tmp_path_for` exists for. Kokoro's is unique now; edge's is not | `tts.py` | read | The same one-liner |
| K-25 | 3 | A right-sized but CORRUPT Kokoro model is only discovered at the first beat, inside onnxruntime, minutes into a render. `kokoro_model_files()` catches missing and truncated, not corrupt, and a sparse file passes on apparent size | `tts.py` | read | Call `_init()` in `get_tts_provider` (0.8 s) so the load fails at selection; or check the sha256 once per process |
| K-26 | 3 | A beat whose script is only punctuation ("...", "—") passes both `.strip()` gates and then kokoro-onnx refuses text that yields no phonemes, failing the render job. Probably the same under edge | `tts.py` | read | Treat a text with no letters as blank |
| K-5 | 2 | With more than 1,000 items, the forms on "Learning content" fail ("Too many fields"). | `api/routers/learning.py` | run | Send a filter, not each code |
| K-7 | 3 | The page for backups says 30 days, but the newest four stay longer. | `learning_backups.html` | read | |
| K-8 | 3 | An address with `%00` in it gives an error page of the kind "something broke" on PostgreSQL, instead of "not found" | `api/routers/learning.py` | expected | |
| K-9 | 3 | Dates of devices are not in the household's time zone; the packages table is too wide for a small screen. | templates | read | |
| K-10 | 3 | No "last used" date for a device | `kls_device` | read | |
| K-11 | 3 | A course cannot be renamed, and the list of suggestions is gone after "Stop" | `learning_lessons.html` | read | |
| K-12 | 3 | Two backups in the same second: the second one fails | `engine/learning/backup.py` | read | |
| K-13 | 3 | Joined emoji and flags are left out of the drawings, and a very large empty zip is slow to refuse | `make_lesson.py`, `packages.py` | run | |
| K-15 | 3 | The answer-key AI check is written twice: `from_cut.py` and `make_lesson.py` build the same verdict through different code | `engine/learning/` | read | One path; `packages.ai_check_report()` already shares the envelope |
| K-14 | 3 | The stop-lesson lock is tested for its order only. The race itself was checked by hand on PostgreSQL | `tests/test_learning_more.py` | – | A PostgreSQL job on GitHub |
| K-16 | 3 | Making a lesson from a reel: an AI answer without `choices`, or an address in `.env` that is not a web address, still ends in a bare error page | `llm.py` (`complete`), `api/routers/learning.py` | run | Turn an unusable answer into a ValueError; catch `httpx.InvalidURL` |
| K-17 | 3 | Only questions made from now on have the hint and the answer read aloud. The imported sets and lessons made before have none | `make_lesson.py` | – | "Make more questions" gives new ones with a voice |
| K-18 | 3 | If a requested change of a lesson failed and the version before is used instead, a child who uses up its questions can get one new lesson too early, until the new questions are started | `engine/learning/play.py` (`_more_are_coming`) | run | Let a failed attempt mean "none will come" only when it was for more questions |

Ideas, not defects: a weekly report for the parent, a starting level, harder questions, and things done with the hands as evidence.
Open decisions are in section 17 of [the build spec](specs/2026-12-learning-p0-build-spec.md): a teacher for anyone else's child
(DEC-6), and data protection (DEC-8).

## Running it, and security

| ID | Pr. | What happens | Where | Proven | Idea |
|---|---|---|---|---|---|
| O-5 | 3 | No limit on the number of requests. The login is one password for one person, by design | `api/auth.py` | read | Only needed if it ever gets public |
| O-6 | 3 | The limit on paid AI calls counts stages, not calls, and is not checked between the stages of a script | `metered_llm.py` | read | |
| O-7 | 3 | Calls to YouTube and Instagram have no size limit, and some send the token in the form body | `api/platform_http.py` | read | |
| O-8 | 3 | Instagram's access is not renewed by itself; if it runs out, connect again | `engine/publish/instagram.py` | read | |
| O-9 | 3 | The database user of the child's app can still store temporary tables and large objects, and change its own password. It reads nothing more that way, but could fill the disk or lock itself out | migration 0024 | reproduced | Take those rights from PUBLIC; a size limit |
| O-10 | 3 | `espeakng-loader` ships a prebuilt `libespeak-ng` inside its wheel, which `constraints.txt` cannot pin — the wheel version says nothing about the C library in it, and the text fed to that parser is LLM-written. CI and developer machines only: the Dockerfile does not install `.[tts]` | `pyproject.toml` | read | Nothing cheap. Worth knowing before Kokoro is used for anything that matters |
| O-11 | 3 | `PHONEMIZER_ESPEAK_LIBRARY` makes `.env` a way to `dlopen` arbitrary native code in the render worker, with no code change and nothing in a diff. Operator config is already trusted here, so this widens an accepted boundary rather than opening one | `.env` | read | Note it where the variable is documented; refuse a path outside the venv if it ever matters |

## Not built, on purpose or not yet

TikTok upload, a way to schedule a post, take down or post again, a chart of views over time, a logo on the video, settings for
each channel, and more than two pictures side by side. The reasons are in "What is not yet built" in
[`architecture.md`](architecture.md).
