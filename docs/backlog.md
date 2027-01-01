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
| R-4 | 2 | Ordinary phrases count as people ("Compound Interest", "Black Hole", "Machine Learning") and are looked up on Wikipedia before Pexels | `engine/names.py` | run | Accept a page only if it is about a person |
| R-6 | 2 | The voice speeds up or slows down by up to 25% from beat to beat, to fit a planned length that is then dropped | `synth_to_budget()` | run (stand-in voice) | One speed for the whole reel |
| R-7 | 2 | Prompts are made for sports: the examples for pictures, the added "conflict" beat ("this squad") and the AI judge ("sports video scripts") | `prompt.py`, `beat_enrichment.py`, `llm_judge.py` | read | Choose the wording by niche |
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
| R-22 | 3 | After "Use video clips instead" there is no way back to the photo of a person, except another visual direction | `clip_choice.py` | read | A button for it; the next render must then look for the photo again |
| R-23 | 3 | Notes about a scene (black screen, licence) count from the number the AI model gave it, the table from its place in the list. If the model does not start at 0, they differ by one | `generate.py` | run | Number the scenes again when a script is saved |
| R-21 | 3 | A clip on Pexels that never downloads is tried again on every render of a part that is short of clips | `PexelsVideoSource` | run (simulated) | Bounded by the time for extra clips; remember failed clips only if it is seen in practice |
| R-22 | 2 | The quality floors are measured only against the NVIDIA judge. No Ollama was installed when they were set, and a smaller local model is where a 12/20 floor is most likely to misjudge | `llm_judge.py`, `docs/evaluation.md` | – | Re-run the comparison in `docs/evaluation.md` on a local model before trusting it |
| R-23 | 3 | A guide accepted while the judge was FAILING is not marked as unmeasured in `job.meta`: that flag keys on the rule score alone. The judge's own StageEvent does carry it | `generate.py` | read | A fourth return value from `_combined_score`, which 25 test sites unpack |
| R-17 | 3 | The same local Ollama serves reels and lessons: a call may reach its 6-minute limit | `llm.py` | expected | |

## Kids learning app

| ID | Pr. | What happens | Where | Proven | Idea |
|---|---|---|---|---|---|
| K-1 | 1 | The parts below were never tried for real: the AI model writing lessons, the real voice inside them, and an iPad | `docs/learning-trial.md` | – | Do the checks by hand with the first five lessons |
| K-2 | 2 | A paused child sees "This device needs a code", as if the tablet had lost its connection. | `api/child_app.py` | run | A page of its own |
| K-3 | 2 | Hints and explanations have no recording, so a child who reads slowly gets no help with them | `make_lesson.py`, player | read | Record them too |
| K-4 | 2 | "Ready for the trial?" can never be complete with lessons from the app alone: it wants the six built-in skills. | `engine/learning/ready.py` | run | Count what is there |
| K-5 | 2 | With more than 1,000 items, the forms on "Learning content" fail ("Too many fields"). | `api/routers/learning.py` | run | Send a filter, not each code |
| K-6 | 2 | A child who gets much wrong still collects open lessons: a subject without questions left does not count for SES-10 | `engine/learning/play.py` | run (simulated) | Count it until the new questions are there |
| K-7 | 3 | The page for backups says 30 days, but the newest four stay longer. | `learning_backups.html` | read | |
| K-8 | 3 | An address with `%00` in it gives an error page of the kind "something broke" on PostgreSQL, instead of "not found" | `api/routers/learning.py` | expected | |
| K-9 | 3 | Dates of devices are not in the household's time zone; the packages table is too wide for a small screen. | templates | read | |
| K-10 | 3 | No "last used" date for a device | `kls_device` | read | |
| K-11 | 3 | A course cannot be renamed, and the list of suggestions is gone after "Stop" | `learning_lessons.html` | read | |
| K-12 | 3 | Two backups in the same second: the second one fails | `engine/learning/backup.py` | read | |
| K-13 | 3 | Joined emoji and flags are left out of the drawings, and a very large empty zip is slow to refuse | `make_lesson.py`, `packages.py` | run | |
| K-15 | 3 | The answer-key AI check is written twice: `from_cut.py` and `make_lesson.py` build the same verdict through different code | `engine/learning/` | read | One path; `packages.ai_check_report()` already shares the envelope |
| K-14 | 3 | The stop-lesson lock is tested for its order only. The race itself was checked by hand on PostgreSQL | `tests/test_learning_more.py` | – | A PostgreSQL job on GitHub |

Ideas, not defects: a weekly report for the parent, a starting level, harder questions, and things done with the hands as evidence.
Open decisions are in section 17 of [the build spec](specs/2026-12-learning-p0-build-spec.md): a teacher for anyone else's child
(DEC-6), and data protection (DEC-8).

## Running it, and security

| ID | Pr. | What happens | Where | Proven | Idea |
|---|---|---|---|---|---|
| O-1 | 2 | Pillow 11.3.0 has published security problems. MoviePy 2.2.1 does not allow Pillow 12 | `constraints.txt` | read | Follow MoviePy; add `pip-audit` to the checks |
| O-2 | 2 | The child's app logs in to the database with all rights, although it needs a few tables | `docker-compose.yml` | read | A database user of its own |
| O-3 | **1** | The NVIDIA key is sent to any `LLM_BASE_URL` with "nvidia" anywhere in it, over plain http too — `http://nvidia.evil.com/v1` and `http://host/nvidia` both get it. Still live on `main` (re-checked 1 Jan 2027); pull request **#63** fixes it and is open, 21 commits behind | `engine/generation/llm.py:95` | run | Finish #63 |
| O-4 | 2 | The folders with voice recordings and clips only grow (up to six clips for each part of a reel), and so do Docker's logs | `ASSET_STORE_DIR`, `docker-compose.yml` | read | Remove files unused for 90 days; limit the logs |
| O-9 | 1 | A hosted model that NVIDIA retires takes the whole pipeline down silently, and this has now happened TWICE (`qwen3-next-80b`, then `nemotron-3-super-120b`). `validate_configured_models()` only warns at startup, so a dead default shipped both times | `llm.py`, `api/main.py` | run | Fail startup for an unreachable HOSTED model; keep the warning for local Ollama, which legitimately starts after the API |
| O-5 | 3 | No limit on the number of requests. The login is one password for one person, by design | `api/auth.py` | read | Only needed if it ever gets public |
| O-6 | 3 | The limit on paid AI calls counts stages, not calls, and is not checked between the stages of a script | `metered_llm.py` | read | |
| O-7 | 3 | Calls to YouTube and Instagram have no size limit, and some send the token in the form body | `api/platform_http.py` | read | |
| O-8 | 3 | Instagram's access is not renewed by itself; if it runs out, connect again | `engine/publish/instagram.py` | read | |

## Not built, on purpose or not yet

TikTok upload, a way to schedule a post, take down or post again, a chart of views over time, a logo on the video, settings for
each channel, and more than two pictures side by side. The reasons are in "What is not yet built" in
[`architecture.md`](architecture.md).
