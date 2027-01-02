# The family trial, step by step

For the parent running it. The rules behind it are in [the build spec](specs/2026-12-learning-p0-build-spec.md). Never write a child's name, answers or progress in this repository: it is public.

## 1. Set up (once, about an hour, plus listening)

1. Update the app:
   ```
   git pull
   docker compose --profile learning build
   docker compose --profile learning run --rm api alembic upgrade head
   docker compose --profile learning up -d
   ```
   `--profile learning` matters: without it the child's app is not started. On Linux, first run `mkdir -p data && sudo chown 1000 data`, because the app may write only there. The app starts again by itself after the computer restarts, as long as Docker does.
2. Open `http://localhost:8000/api/learning/packages` and import the six `_with_video.zip` files. If you imported older bundles, items marked **older version** have been replaced: open those, and only those, and revoke them ("Another reason"). Check first that the one you keep is the lesson with the video. Revoking cannot be undone, and a question that did not change is shared by both bundles.
3. Get the content checked, in the way that fits:
   - **For your own child:** choose `ai-check-report.json` under "Import an AI check report". Items with a note need a closer look from you. An item marked "AI: not passed" cannot be released without a teacher (a family topic: without someone who knows it). An AI can miss what a person would see, so do not skip the next step.
   - **With a teacher:** record the reply there exactly as it was written. You need this before anyone else's child uses the app. It can also be added later.
   - **For a family topic** (a subject you added yourself, with a number like T01): someone who knows the topic looks at every item first. You type that person's name the first time you approve each one. An AI check does not count here.
4. Choose **Check and approve the items one by one**. Listen to each recording and watch each video to the end. After each approval the next item opens.
5. Press **Release the … approved items**.
6. Connect the tablet: follow "Connecting a tablet" in section 3 of the spec. If Docker says that port 443 is already in use, another program on this computer holds it. Close that program, then run `docker compose --profile learning up -d --force-recreate proxy`. A plain second `up` can say "Started" and still leave the port closed.
7. On **Backups and spare keys**, download the child's key and store it away from this computer.
8. Open **Ready for the trial?** and work through what it lists.

### Making your own lessons

Open **Lessons** (`http://localhost:8000/api/learning/lessons`), type a topic and press **Make the lesson**, or press **Make** beside one of the suggestions lower on the page. This needs an AI model: set `NVIDIA_API_KEY` in `.env`, or run Ollama on this computer with the model named there (on Linux, Ollama has to listen on all addresses: `OLLAMA_HOST=0.0.0.0`). After some minutes one page shows the video, the questions and what the AI check found. Watch and listen to all of it, then press **Approve and release** once, or write what should be different. An AI wrote it and an AI checked it, so facts can be wrong. For a family topic someone who knows it looks at the page too. An imported lesson can be approved on such a page as well.

### Letting the lessons come by themselves

On the same page, choose how many lessons should wait for you and press **Start**. The app then plans chapters for every subject, makes them one after the other, and goes on to a deeper level when your child has understood one. When your child has used up the questions of a lesson, it makes new ones, and they wait for you like a lesson. Press **Look at the next lesson** (new questions for a lesson in use come first), watch it, approve it, and go on to the next. Nothing reaches your child without your approval. Try two or three lessons first, to see whether the AI model writes well enough. If many wait for you, choose a smaller number: a lesson approved without watching is a lesson nobody has checked. The computer and the worker and beat containers have to run.

## 2. Check by hand (once)

| Check | How | Test |
|---|---|---|
| Only one door is open | From a phone on the same Wi-Fi, `http://<this computer's address>:8000` must not open, and neither must port 5432 or 6379 | P0-03 |
| The tablet works | Add a pretend child called "Tester" and connect the tablet to it. Do the first lesson, with its video, and three questions by touch, with sound | P0-24 |
| It works without touch | On this computer, do one question with the Tab, arrow and Enter keys. If you can, do one with the tablet's screen reader | P0-24 |
| The child's page is kind | Get one answer wrong on purpose: it should read "Good try", in blue, never red. Then look at the home page and "Things I have done". No scores, no failures, no other child | P0-42 |
| Walking away is not a punishment | Open a question, leave it for over half an hour, then tap Check. The page must say the activity has gone away and that it is nobody's fault — not that the page is missing | P0-42 |
| The video actually plays | Play a lesson video to the end on the real tablet, and **seek within it** — scrubbing is what byte-range support exists for. If it will not play, the page should say so in words rather than showing a black box | — |
| Captions appear | Turn captions on in the player during a lesson. A lesson built from a reel carries its own captions; the narration is baked into the video, so for a child who cannot hear it this is the whole lesson | — |
| A lost computer is not a lost year | Restore a backup on another computer: section 11 of the spec. Write down how long it took | P0-39 |

Then delete "Tester" and connect the tablet to your child.

## 3. Run it

- **Six weeks**, three or four sittings a week, about 10 to 15 minutes each. A sitting is at most one lesson and three questions; the app stops by itself.
- Do not stop much sooner. "Remembering it later" questions come a week or more after a skill is secure. In a simulation with three sittings a week and every answer right, all six skills got there after 30 days. A real child needs longer.
- On some days there is nothing new, and the app says so. That is normal.
- **Sit nearby, but do not help.** If your child asks, point to "Help me" or "Show me the answer". Help that the app does not see makes the progress page wrong.
- Let your child stop at any time. Do not turn it into a reward or a punishment.
- **Once a week**, look at the progress page and at *Ready for the trial?*, and copy `data/learning-backups` to another disk. Never copy `data/learning-keys` with it.

After each sitting, note three things on paper: did they want to go on, what confused them, and did anything look or sound wrong.

## 4. Stop straight away if

- a question or its answer is wrong. Open the item and choose **Revoke**, with "The content or answer is wrong". Answers to it stop counting;
- your child is upset or anxious about it, more than once;
- you see another child's name or work, or anyone else can open the app;
- the backup page says that it needs attention for more than two days.

To stop everything at once, press **Pause** next to your child on *Children and devices*. The next tap on the tablet is refused. Nothing is lost.

## 5. Decide afterwards

| Question | Look at |
|---|---|
| Did they learn? | Which skills reached "Remembered later". Try two of them again with real things: count spoons, tell a story in order |
| Was it the right level? | Many skills secure with no wrong answer: too easy. Many hints and skips: too hard, or badly explained |
| Did they like it? | Your paper notes, and whether they asked for it |
| Was it worth your time? | Hours spent making, checking and fixing, for each skill |
| Can others use it? | Not yet. It first needs a teacher's approval of every item, advice on children's data (DEC-8) and new recordings (DEC-11) |

One child for six weeks shows whether it works at home. It does not prove that it teaches better than a book.
