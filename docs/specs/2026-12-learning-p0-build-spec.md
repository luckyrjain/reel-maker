# P0 build spec: family pilot (v2.2)

Date: 28 December 2026. Implementation is tracked by ticket (section 15).

**This file is the only authority for building P0.** If it is silent, stop and ask; do not guess.

## 1. Scope

One parent, one or more children aged 7–9, English, home network, one developer.

| In P0 | Later |
|---|---|
| Six skills: M01, M03, M04, L02, L04, G01 | The other 61 skills |
| Hand-written lessons and checks, and lessons the app makes, from a topic the parent types or by itself (section 5) | – |
| Interactive player | MP4 export (a lesson may contain a ready-made MP4) |
| Parent and child progress views | Weekly plans, printable reports |
| Offline educator approval, or an AI check for the owner's own child. For family topics, someone who knows the topic | Reviewer accounts |
| Two themes plus neutral, teaching scenes only | Custom themes |
| Export, delete, backup, restore | Import, adult handover |
| Fixed difficulty | Challenge levels (R41), placement (R44) |
| Optional paper activity printed in the lesson, not recorded | Practical observations as evidence |

The prerequisites are complete within the set: M01 → M03 → M04, L02 → L04, and G01 has none.

## 2. Processes and network

| Process | Listens on | Serves |
|---|---|---|
| Operator app (existing `api.main`) | 127.0.0.1:8000 | Parent screens and existing reel tools, behind `APP_PASSWORD` |
| Child app (new, separate FastAPI app) | The containers' own network, port 8100 | Child routes only |
| HTTPS proxy | Home network, port 443 | Forwards to the child app only |
| PostgreSQL, Redis | 127.0.0.1 | Nothing on the network |

- **NET-1** Only the proxy listens on the home network.
- **NET-2** The child app does not import or mount any operator, reel, credential or publishing router.
- **NET-3** A tunnel may point only at port 8000. The child app rejects any `Host` other than its configured name.
- **NET-4** Parent screens are used on the host computer in P0.
- **NET-6** The child app's container is on a network with no way out, so it cannot send anything to the internet. The same setting means that its port cannot be opened on this computer: the tablets reach it through the proxy.
- **NET-7** The child app has a database user of its own: it can read lessons and questions, and store devices, what was shown and answers. It sees nothing of the reels or the connected accounts, and cannot change or delete an answer. From its network the database lets no other user in. This is so in the containers; started by hand, the app uses the `DATABASE_URL` it is given.
- **NET-5** Family tablets trust the proxy's local certificate. There is no plain-HTTP fallback.

## 3. Pairing a child's device

- **PAIR-1** The parent picks a child and gets a code of at least 8 random characters. It works once and expires after 10 minutes.
- **PAIR-2** Five wrong codes in 10 minutes lock pairing for 10 minutes.
- **PAIR-3** The device receives a random token in a `Secure`, `HttpOnly`, `SameSite=Strict` cookie. Only the token's SHA-256 is stored.
- **PAIR-4** A token belongs to exactly one child. The child id always comes from the token, never from the request.
- **PAIR-5** Tokens expire after 90 days. The parent can list devices and revoke one; the next request from it is refused.
- **PAIR-6** The device of a paused child, or of one outside the age band, shows "Taking a break" on every page, and not the page that asks for a code: nothing is lost and nothing is wrong. A grown-up can type a new code there, to give the tablet to another child.

### Connecting a tablet

1. In `.env`, set `LEARNING_CHILD_HOST` to the name the tablet will use for this computer, for example `my-computer.local`.
2. Run `docker compose run --rm api alembic upgrade head` and import a content bundle once, so that `data/learning` exists. Then run `docker compose --profile learning build` and `docker compose --profile learning up -d`. This opens port 443 to the home network; nothing else is opened.
3. Copy the local certificate with `docker compose cp proxy:/data/caddy/pki/authorities/local/root.crt .` and install it on the tablet as a trusted certificate.
4. On this computer open `/api/learning/children`, add the child and choose "Connect a device".
5. On the tablet open `https://my-computer.local` and type the code.

## 4. Content packages

This section defines what a child can be served. Nothing else can be served.

| Type | Contains | Scored |
|---|---|---|
| `LESSON` | Teaching scenes and worked examples for one skill, in one theme | No |
| `CHECK` | Exactly one question, neutral theme | Yes |

- **PKG-1** Every package matches `engine/learning/package.schema.json`.
- **PKG-2** A package's version code is the SHA-256 of its canonical JSON (sorted keys, UTF-8, no extra whitespace), including the SHA-256 of every media file.
- **PKG-3** Any change creates a new package with a new code and no approval.
- **PKG-4** Each question belongs to one family. No family used in a lesson may be used in a check.
- **PKG-5** Each check has one role: `ACQUIRE`, `TRANSFER` or `DELAYED`.
- **PKG-6** Every check has exactly three options and exactly one correct option.
- **PKG-7** Options are shuffled when shown, and the order is stored. A question with a recording keeps its own order, because the voice reads the options and a slow reader follows it. For lessons the app makes, the app mixes the options before it records them. Answers are recorded by option id.

States: `DRAFT → APPROVED → RELEASED → REVOKED`. `REVOKED` is final. There are two backward steps: `RELEASED → APPROVED` after a restore (BAK-5), and `APPROVED → DRAFT` when an AI check adds something that the parent has to read first (APP-4).

## 5. Educator approval, offline

1. The parent exports a review pack: one file showing every screen, picture, narration text, question, answer, hint and explanation, with the version code of each package.
2. The parent sends it to a qualified primary teacher. It contains no child data.
3. The teacher replies with the date and the codes approved, or with corrections.
4. The parent records the teacher's name, qualification, date, codes and the reply text.

- **APP-1** A package can be released only with a parent approval and either an educator approval or an AI check, all for its exact code. Family topics have their own rule (TOP-3).
- **APP-2** The educator must be a different person from the parent. This is a procedure, not something the software can prove, and the screen says so.
- **APP-3** The parent must open the exact package preview before approving it.
- **APP-4** An AI check can stand in for the educator **for the owner's own child only** (DEC-13). It is stored as `ai_check` with the checker's name, never as an educator or a parent, and every screen says so. The checker answers each question without seeing the key; the app compares the answers with the key itself, and a question answered differently is not approved whatever the checker's verdict. Before anyone else's child uses the content, an educator approval is needed. It can be added after release. That the child is the owner's own, and that the checker did not see the key, are procedures, not something the software can prove (the import files and the review pack contain the key). A check that did not pass is kept as `ai_failed` and shown; it takes an earlier AI pass away, also from a released item, which stays in use until the parent revokes it. A note or a failure undoes the parent's approval of an item that is not released yet, so that the parent reads it first. The report is JSON: `{"report": "ai-check-1", "checker": "...", "checked_on": "2026-12-30", "items": [{"code": "<full version code>", "verdict": "ok", "answer": "o2", "notes": ""}]}`. `verdict` is `ok` or `fix`; `answer` is null for a lesson. A report never undoes a later one, and of a pass and a failure on the same day the failure counts.

### Family topics

A family can add subjects of its own, such as a hobby, a language or its traditions. This repository is public, so nothing in it names one.

- **TOP-1** A family topic has the skill code `T01` to `T9999`. A school topic that the parent adds has `S01` to `S9999`: for it an AI check counts, as for the six school skills. Every package of both carries its name in `topic`. The six school skills may not have a `topic`.
- **TOP-2** One code has one name. An import that gives a known code another name is refused, also after its items were revoked: what a child did stays under the code, so another subject needs another number.
- **TOP-3** Release needs the parent and someone who knows the topic, whom the parent names when approving (stored as `elder`), or an educator. An AI check may be recorded but does not count towards release, and the app refuses "AI" as that person's name. The parent types the name for every item, or once for a page that shows all of them (MAKE-6); it is never filled in. As with an AI check, this is for the family's own child: anyone else's child needs an educator's approval. That it is a person, and that they saw exactly this version, is a procedure, not something the software can prove.
- **TOP-4** A topic has no prerequisites and has to be complete on the Ready page like any other subject in use: a lesson, and the fewest questions a child can get through with (section 7). Everything else is the same: evidence, limits, order, backup. In the order of section 8 topics come after school skills of the same rank, and the parent can move one to the front.

### Lessons made by the app

- **MAKE-1** The parent types a topic, its kind (`S` or `T`) and, if wanted, what it should teach. The topic gets a number of its own. It is never used for another once anything was made for it. The topic and the notes go to the AI service set in `.env`, and the lesson's words go to the voice service (section 13). Nothing about a child is sent.
- **MAKE-2** The AI model writes 4 to 7 scenes, a recap, a paper activity and 10 questions. Code accepts only the expected shape, lengths, letters and slide types, and no dash with spaces around it, or between numbers, in a text that has a number: the voice cannot know whether it is a minus, a "to" or a pause. Between plain numbers before "=" it becomes a minus; anything else goes back to the writer. At least 3 questions for now, 1 in a new situation and 1 for later must remain, because without them a child cannot get through (section 7). For a family topic no drawing of a person is used.
- **MAKE-3** Code works out every sum of whole numbers that is written out. Then the model answers the questions without the key, and in a third call reads the whole for mistakes. The app compares the answers with the key (APP-4). The same model writes and checks, so it can miss its own mistaken beliefs: the parent is the real check.
- **MAKE-3a** The voice also reads the hint, and the answer with its explanation ("hint_media" and "explanation_media" in the package, both optional: older questions do not have them).
- **MAKE-4** A draft with problems is written again, three times at most. A question with a problem is left out while enough others remain. What is still wrong after that is shown to the parent and cannot be released on an AI check.
- **MAKE-5** "Make it again with this change" makes a new version, with codes of its own, and revokes the one before when the new one is there. If it fails, the version before stays. A lesson in use is not changed: it is stopped, or a new one is made.
- **MAKE-6** One page shows everything of a lesson that is not revoked, and one approval covers exactly that: if anything came or changed since the page was opened, nothing is approved. Items that may not be released (APP-1, TOP-3) are left out and named. If the lesson itself is one of them, or too few questions would remain, nothing is approved or released, and the parent can ask for a change.
- **MAKE-7** The work is a row in `kls_lesson`, not backed up: what it made is. A run that was cut off can be started again after 65 minutes; the old run can then no longer write. A new version, its check and the end of the version before are saved together or not at all.
- **MAKE-8** Until the parent starts the courses below, the Lessons page suggests topics for ages 7 to 9 in twelve areas: numbers, words, science, thinking, feelings, body, art, our world, safety, learning how to learn, machines and computers, and India. The list is fixed, written by hand, and uses nothing about the child. The areas with the fewest of these topics and built-in skills come first; topics the parent types belong to no area. Each area also names something to do together, because a video cannot teach movement, speaking or making by itself. Suggested lessons are school topics (`S`) and go through MAKE-1 to MAKE-6 like any other.

### Courses that go on by themselves

- **MAKE-9** When a child has no question left for its next step in a school lesson that was made here, the app makes about ten new ones, before anything else and whatever the number of waiting lessons is. They go through MAKE-2 to MAKE-4, repeat no earlier question, and join the lesson after the parent's approval. The lesson stays as it is. A set that fails is tried again after 1, 2, 4, 8 and then every 16 days, and the lesson's page shows what went wrong. When the parent removes a set, more are made only when the parent asks. The parent can also ask for more questions on the lesson's page. For a family topic only the parent asks.
- **MAKE-10** A lesson in use can be stopped as a whole, with one reason (section 4). After that a corrected version can be made from the same page.
- **COURSE-1** Every suggested subject, and every subject the parent adds as a course, is a course (`kls_course`) with chapters (`kls_chapter`). A chapter is one lesson. The AI model plans 1 to 6 chapters of a level when the course gets its turn; after three plans that cannot be used, the subject itself is the only chapter. A lesson that has the same name already is the first chapter. A family topic is never part of a course, because it needs someone who knows it (TOP-3).
- **COURSE-2** The parent starts it once and chooses how many lessons should wait (5, 10, 20 or 50). From then on a beat task does one step every two minutes: plan a course, or make its next chapter by MAKE-2 to MAKE-4. It rests while enough chapters wait for the parent. The parent's own courses come first, then the area with the fewest lessons, and in it the first course that is not finished. It never approves or releases anything (APP-1).
- **COURSE-3** A child gets the chapters in order. A chapter opens once the released ones before it in its level are understood (stage Independent), and a level once the one before is remembered later (stage Retained). A chapter whose questions are used up, or whose lesson was stopped, does not hold up the rest. What the child has started stays open. The parent can approve in any order: a chapter that is not in use closes nothing.
- **COURSE-4** Level 1 is written for ages 7 to 9, level 2 for 9 to 11, level 3 for 11 to 13. A higher level is planned when one child understands every chapter in use of the level before (a chapter whose questions are used up counts too if no new ones will come), and none of the course waits for the parent. What goes to the AI service is the level, the subject and the names of earlier chapters: never a child's age, name or answers. That a higher level is asked for does show that some child is ready for it.
- **COURSE-5** A lesson that the check would not let through is not shown for approval. Nothing of it is kept. A chapter whose drafts cannot be used gets three tries, a day apart, and then the course goes on without it. An outage of a service or the database does not count as a try, but a model that is too slow for one chapter does when another lesson was finished since that chapter was first tried, and so does a lesson that was interrupted. Pressing Save tries again at once, except that after an interrupted lesson the next step can take up to 70 minutes, because the worker may still be alive. A course or chapter that failed rests for a day while all others go on. After three failures in a row everything rests for six hours and then tries again, and the page says why.
- **COURSE-6** The parent can leave out a course, or remove a lesson that is not in use. A removed lesson is not made again.
- **COURSE-7** Courses are in the shared part of a backup. After a restore they are switched off, and a chapter whose lesson was not finished is made again.

## 6. Sessions and questions

- **SES-1** A learning day is a calendar date in the household time zone. "Different sessions" in the evidence rules means different learning days.
- **SES-2** A sitting offers at most one lesson and three checks. The child can stop at any point. A new sitting starts after 30 minutes with no activity (DEC-9).
- **SES-3** At most two `ACQUIRE` checks for one skill are served per learning day.
- **SES-4** The family counts as seen when the server sends the question, before any answer.
- **SES-5** One answer is scored per question shown. A repeat of the same `Idempotency-Key` returns the first result; a different second answer gets 409. `Idempotency-Key` is the only duplicate-protection key. The child pages are plain HTML forms, so it is sent as the form field `key`.
- **SES-6** The correct answer, hint and explanation are never sent before they are due, and neither are their recordings. File names, alt text and page source must not reveal the answer.
- **SES-7** Asking for a hint marks the answer as assisted. "I don't know" is a skip, not a wrong answer.
- **SES-8** There is no timer, streak, score or ranking for the child.
- **SES-9** Every request rechecks that the package is `RELEASED`, the child is active, and the age band is 7–9.
- **SES-10** No new lesson is offered while three subjects that were taught still have practice questions and are not Independent yet. Otherwise lessons come faster than their questions, and a child is asked weeks after watching. A subject whose practice questions are used up counts as well while its lesson is in use and new ones wait for the parent, are being made, or will be made by themselves (MAKE-9). It does not count when a set failed, when the parent removed one, or when nobody makes any. What waits for the parent starts with such questions. The parent can still put a lesson first.
- **SES-11** A child can watch every finished lesson that is still in use again, from "Watch a lesson again". It does not count as the one new lesson of a sitting. It does count as an explanation for EV-4: "remembering it later" is asked 24 hours after the last time at the earliest, because an answer right after watching shows no memory. A lesson that is open and not finished stays open however long it is on screen.

## 7. Evidence rules

A **fresh answer** is a first, unassisted answer to a check from a family this child has not seen before.

| Stage | Reached when |
|---|---|
| Not introduced | Nothing shown |
| Exploring | A lesson or check was shown |
| Developing | One correct answer, assisted or not |
| Independent | At least 3 fresh `ACQUIRE` answers, and the last 2 are correct on different learning days |
| Applied | After Independent, 1 fresh correct `TRANSFER` answer |
| Retained | After Applied, 1 fresh correct `DELAYED` answer, at least 168 hours after Independent and at least 24 hours after the last lesson, hint or explanation for that skill |

- **EV-1** Stages come only from stored events, replayed in order. The same events always give the same result.
- **EV-2** A stage never drops because of a wrong answer or time. It drops only when evidence is invalidated.
- **EV-3** Two fresh wrong answers in a row after Independent set a "needs practice" flag. A fresh correct answer clears it.
- **EV-4** `TRANSFER` is served only after Independent, and `DELAYED` only when its time conditions are met.
- **EV-5** Revoking a package for a wrong answer invalidates its evidence. Revoking for rights does not. Seen families stay seen in both cases.
- **EV-6** A skill opens when its prerequisites are Independent or higher.
- **EV-9** G01 has three parts. It reaches Independent only when fresh correct `ACQUIRE` answers also cover wheel, axle and ramp. Each G01 check lists the parts it proves in `covers`. A part not yet proved is served first.
- **EV-7** Parent screens call Independent "Early evidence" and show the raw counts, for example "2 of 3 correct". A child who guesses reaches this stage about 11% of the time within three questions and 26% within five.
- **EV-8** Skills are labelled by what was tested: M03 is "Add within 100, without carrying" and M04 is "Subtract within 100, without borrowing".

## 8. Choosing what comes next

In this order: a flagged skill, a due `DELAYED` check, a due `TRANSFER` check, a skill in progress, then a new skill whose prerequisites are met. Ties go to the lowest skill id. The parent can pick another eligible item.

Details settled while building B5 (DEC-10):

- Each skill has at most one item in the list at a time. A question or lesson that is already open comes back before anything else.
- A flagged skill gets an unseen `ACQUIRE` question.
- A skill in progress gets its lesson first, then `ACQUIRE` questions.
- The parent's pick moves one listed item to the front until it is opened. It cannot open a locked skill or go past the limits in section 6.
- A lesson revoked for wrong content no longer counts as taught, so the corrected lesson is offered.

If no unseen released check exists for the required role, show "Needs new questions" to the parent and offer the child something else. Never repeat a seen family as evidence.

## 9. Progress views

- **DASH-A** Counts cover the released skills and family topics. There is no overall score.
- **DASH-B** "No evidence yet" is shown differently from "0 correct".
- **DASH-C** Each stage opens to the answers behind it, with dates.
- **DASH-D** The child sees what they practised and what is next. No failures, percentages, or other children.
- **DASH-E** Twice a year the parent is asked to confirm the child's age band. If it is no longer 7–9, checks stop and history stays.

## 10. Data

| Table | Holds |
|---|---|
| `kls_child` | Alias, age band, theme, state, band confirmed on, the parent's pick |
| `kls_device` | Child, token hash, expiry, revoked at |
| `kls_pairing_code` | Child, code hash, expiry, used at |
| `kls_package` | Version code, type, skill, role, family, content JSON, state |
| `kls_approval` | Version code, role (educator, ai_check, ai_failed, elder or parent), name, qualification, date, reply |
| `kls_shown` | Child, package, option order, shown at. Unique per child and family for checks |
| `kls_event` | Child, sequence, type (`open`, `finish`, `hint`, `answer`, `skip`), package, option, correct, assisted, time |

- **DATA-1** Every child-linked table has the child id, and foreign keys that prevent linking to another child's rows.
- **DATA-2** `kls_event` is append-only. Stages are computed, not stored as the truth.
- **DATA-3** No full name, birth date, photo, voice, school or free text from a child is stored.
- **DATA-4** No child data goes to any outside service or log. This repository is public, so never commit released question answers or any family data.

## 11. Backup, delete and restore

There is no separate deny journal.

- **BAK-1** The daily backup writes one file for shared content and one file per child. Each child's file is encrypted with that child's own key. It runs once per household day, in the first hour that the computer is on, because a home computer is often off at night.
- **BAK-2** Child keys live outside the backup folder, with one spare copy the parent controls. The parent downloads it from the Backups page and confirms that it is stored. The page asks again if the key ever had to be replaced.
- **BAK-3** Deleting a child removes their rows, their key and the spare copy. Older backup files for that child then cannot be read. The screen reminds the parent to remove the spare copy and waits for confirmation, with the nickname typed in. Backup files for that child on this computer go too. If the key cannot be removed, the child stays.
- **BAK-4** Files the parent already exported cannot be recalled. The screen says so.
- **BAK-5** After any restore the child app starts locked. All devices are revoked and every `RELEASED` package returns to `APPROVED`, or to `DRAFT` without the parent's approval if it failed an AI check while in use. The parent reconfirms each child and re-releases each package. Restored children are paused, and resuming one is the confirmation. Devices and pairing codes are not in the backup at all.
- **BAK-6** `APP_PASSWORD` is not in the database, so a restore cannot bring back an old one.
- **BAK-7** Backups older than 30 days are deleted, one of each past day is kept, and after 7 days one of each week, because each holds all the videos. The newest four that are not dated in the future stay whatever their age. A backup dated in the future, made while the clock was wrong, does not count as today's. One restore onto a clean machine must pass before the pilot.

The backup covers the learning module only: not the video projects, and not `.env`. A copy on the same disk does not survive that disk, so copy `data/learning-backups` to another disk now and then. Never copy `data/learning-keys` with it.

**Restoring onto a clean machine (P0-39)**

1. Get the code, write a new `.env` with a new `APP_PASSWORD`, set `LEARNING_CHILD_HOST`, then run `docker compose --profile learning build` and `docker compose run --rm api alembic upgrade head`.
2. Put the newest backup folder (a name like `2026-12-28_091500`) into `data/learning-backups/`, and the spare key files into `data/learning-keys/`. Keep the folder's name. Do not put back the key of a child you deleted.
3. Run `docker compose run --rm api python -m engine.learning.backup restore data/learning-backups/2026-12-28_091500`. It refuses a database that already holds learning data, and changes nothing if anything is wrong, also when a child's file or key is missing. For a child that was deleted, or cannot be brought back, add `--without-missing-children`.
4. Run `docker compose --profile learning up -d`. The new computer has a new certificate: install it on each tablet as in section 3. On *Children and devices*, resume each child and connect the devices again. On *Learning content*, release each package again.
5. Write down how long it took.

If the database was restored in some other way, such as from a copy of the whole PostgreSQL volume, run `docker compose run --rm api python -m engine.learning.backup lock` before starting the child app. Such a copy can also bring back a deleted child: delete that child again.

## 12. Routes

Operator app, all under `/api/learning`:

| Route | Does |
|---|---|
| `GET, POST /children` · `POST /children/{id}/status` · `/age-band` | List, add, pause and resume children, confirm the age band |
| `GET, POST /children/{id}/delete` | Confirm and delete a child |
| `GET, POST /backups` | List backups, back up now |
| `POST /children/{id}/backup-key` · `/backup-key/saved` | Download the spare key, confirm that it is stored |
| `POST /children/{id}/pairing-code` | Create a code |
| `POST /devices/{id}/revoke` | Disconnect a device (devices are listed on `/children`) |
| `GET /children/{id}/progress` · `POST /children/{id}/next` | Progress, and the parent's pick |
| `GET /children/{id}/export` | JSON export |
| `GET, POST /packages` · `GET /packages/{code}` | List, import, preview |
| `POST /packages/{code}/approvals` · `/release` · `/revoke` | Approval steps. After an approval the next item to check opens |
| `POST /releases` | Release every approved item; of two versions, only the later one |
| `GET, POST /lessons` · `GET /lessons/{skill}` | Ask for a lesson; one page with all of it |
| `POST /lessons/{skill}/approve` · `/change` · `/retry` · `/skip` | One approval and release, a new version, another try, remove |
| `POST /lessons/{skill}/more` · `/stop` | More questions, or stop the whole lesson (MAKE-9, MAKE-10) |
| `POST /studio` · `/courses` · `/courses/{id}/active` · `/courses/{id}/next` | Lessons that come by themselves (COURSE-1 to COURSE-7) |
| `POST /packages/from-cut/{cut_id}` | A lesson from an approved reel |
| `GET /ready` | What is still missing before a child can start (section 18) |
| `POST /educator-approvals` | Record a teacher's reply |
| `POST /ai-checks` | Import an AI check report (APP-4) |
| `POST /review-packs` | Export the review pack |

Child app:

| Route | Does |
|---|---|
| `POST /pair` | Exchange a code for a device token |
| `GET /` · `GET /home` · `POST /theme` | Next activity, theme choice |
| `POST /activities/{code}/open` | Record a lesson or check as shown |
| `GET /activities/{code}` | Show an activity already opened in this sitting |
| `POST /activities/{code}/finish` | Finish a lesson |
| `POST /activities/{code}/hint` · `/answer` · `/skip` | Respond to a check |
| `GET /again` | Finished lessons to watch again (SES-11) |
| `GET /journal` · `GET /media/{sha256}` | Child view, media for an opened package |

Unknown ids and other children's ids both return 404.

## 13. Narration

Audio is made while writing content, never while a child is using the app. The default is the existing `en-IN` voice, whose text goes to an outside service, so it must never include child data. A person listens to every file before approval.

Checked on 28 December 2026: the clips are made with `edge-tts`, an unofficial way to use the voice that is built into the Edge browser. We found no published Microsoft terms that clearly allow or forbid using it this way. A [moderator's answer](https://learn.microsoft.com/en-us/answers/questions/2392491/unofficial-edge-tts-api) sees no problem with personal use, and [another](https://learn.microsoft.com/en-us/answers/questions/2088770/are-opensource-edge-tts-free-for-commercial-use) points to the paid Azure service for commercial use. Neither is legal advice. Decision: use the clips at home for the pilot only. Before anyone outside the family uses the app, make them again with an Azure Speech key or a person's voice. New clips mean new version codes and new approvals (DEC-11).

## 14. Content still to write

Each skill needs 5 `ACQUIRE`, 3 `TRANSFER`, 3 `DELAYED` and 2 worked examples: 78 in total. Drafts live in the private spec package, not in this public repository.

| Skill | Checks drafted | Checks needed |
|---|---:|---:|
| G01 | 11 | 11 |
| M03 | 11 | 11 |
| M04 | 11 | 11 |
| L04 | 11 | 11 |
| M01 | 11 | 11 |
| L02 | 11 | 11 |

All 66 checks are drafted, and each has a hint and an explanation. All six skills have a lesson in the neutral theme, two worked examples, pictures, alt text, a narration script and recorded audio in the voice `en-IN-NeerjaNeural` (111 clips), but no second theme. Each lesson also has a version with a video, which is the one in use. A teacher has had a first look at G01 and found it good; nothing is formally approved.

## 15. Build order

| Ticket | Work | Needs | Done when |
|---|---|---|---|
| B1 | Login on every route, loopback ports, pinned versions | – | Patch merged, P0-01 to P0-03 pass |
| B2 | Child app, proxy, pairing, devices | B1 | P0-04 to P0-10 pass |
| B3 | Package import, schema check, approval, release, revoke, review pack | B1 | P0-11 to P0-16 pass |
| B4 | Player and scoring with **G01** only | B2, B3 | P0-17 to P0-24 pass |
| B5 | Evidence stages, next activity, progress views | B4 | P0-25 to P0-34 and P0-43 pass |
| B6 | Export, delete, backup, restore | B5 | P0-35 to P0-39 pass |
| B7 | Teacher comments on the G01 draft now; formal approval by version code once audio exists | B3 | Approval recorded, minutes per item known |
| B8 | Remaining five skills, two themes | B5, B7 | All six skills released |
| B9 | Pilot entry | B6, B8 | P0-40 to P0-42 pass, owner signs off |

## 16. Acceptance tests

One check per row, one automated test each unless marked manual.

| ID | Rule | Must be true |
|---|---|---|
| P0-01 | NET-1 | Every operator route without a login returns 401, except the OAuth callback and a valid signed video link |
| P0-02 | NET-1 | A cross-site change request with a valid login returns 403 |
| P0-03 | NET-1 | Manual: from a second device, only port 443 on the host answers |
| P0-04 | NET-2 | The child app has only the routes in section 12 |
| P0-05 | NET-3 | A child request with a wrong `Host` is refused |
| P0-06 | PAIR-1 | A used code and an expired code both fail |
| P0-07 | PAIR-2 | The sixth attempt after five wrong codes is refused |
| P0-08 | PAIR-3 | The database contains no usable token |
| P0-09 | PAIR-4 | Child A's token cannot read child B's activity, media or journal |
| P0-10 | PAIR-5 | A revoked device's next request is refused |
| P0-11 | PKG-1 | A package with an unknown field or a missing answer is rejected |
| P0-12 | PKG-2 | Changing one media byte changes the version code |
| P0-13 | PKG-4 | Importing a check whose family appears in a lesson is rejected |
| P0-14 | APP-1 | Release fails without the parent, with neither an educator approval nor a passed AI check (for a family topic: neither an educator nor someone who knows it), or if an approval is for another code |
| P0-15 | APP-1 | The review pack shows every item and its code, and no child data |
| P0-16 | SES-9 | A revoked package cannot be opened, answered or streamed |
| P0-17 | SES-6 | Before answering, no response, page, file name or alt text contains the answer |
| P0-18 | SES-5 | Repeating a request with the same key returns the same result and one event |
| P0-19 | SES-5 | Two different answers sent at once give one scored event and one 409 |
| P0-20 | SES-4 | Reloading after opening shows the same option order and no second exposure |
| P0-21 | SES-7 | A correct answer after a hint is stored as assisted |
| P0-22 | SES-7 | A skip adds no wrong answer and marks the family as seen |
| P0-23 | SES-2 | The fourth check in a sitting is not offered |
| P0-24 | SES-8 | Manual: G01 works by touch, keyboard and screen reader |
| P0-25 | EV-1 | Replaying all events gives the same stages as computing them live |
| P0-26 | SES-1 | Three correct answers stored on one learning day do not reach Independent |
| P0-27 | EV-1 | Wrong, correct, then correct on the next day reaches Independent |
| P0-28 | EV-4 | A `TRANSFER` check is never offered before Independent |
| P0-29 | EV-4 | `DELAYED` is refused at 167 h 59 m and offered at 168 h |
| P0-30 | EV-4 | An explanation 23 hours earlier blocks `DELAYED`; 24 hours does not |
| P0-31 | EV-5 | Revoking for a wrong answer can lower a stage; revoking for rights cannot |
| P0-32 | EV-6 | M03 is not offered until M01 is Independent |
| P0-33 | DASH-B | A new child shows "No evidence yet", not 0% |
| P0-34 | EV-7 | Parent progress shows "Early evidence" with raw counts |
| P0-35 | DATA-3 | The export contains only the chosen child's data |
| P0-36 | BAK-3 | After deletion no table, file or cache holds the child's rows |
| P0-37 | BAK-3 | After deletion the child's older backup file cannot be decrypted |
| P0-38 | BAK-5 | After a restore no device works and no package is served |
| P0-39 | BAK-7 | Manual: a clean machine is restored from backup, with the time recorded |
| P0-40 | DATA-4, NET-6 | Recorded outbound traffic during a child session is empty, and the child app's container cannot reach the internet |
| P0-41 | APP-1 | Manual: every released package has the approvals of APP-1 on file |
| P0-42 | DASH-D | Manual: the child view shows no failures, percentages or other children |
| P0-43 | EV-9 | G01 with axle and ramp correct but wheel never correct stays below Independent |

Besides the automated tests, `tests/learning_stack.py` runs on GitHub for every change. It starts the real containers, connects a pretend tablet over HTTPS, checks that only port 443 is open and that the child app cannot reach the internet, makes the daily backup through the worker, and restores it onto an empty system. It does not replace the manual checks at home (P0-03, P0-24, P0-39, P0-42).

## 17. Decisions

| ID | Decision | Status |
|---|---|---|
| DEC-1 | No VPN; educator reviews offline | Follows from owner's constraint |
| DEC-2 | Six skills, no MP4 export in P0. It also said "no AI generation": replaced by DEC-14 | Proposed, owner to confirm |
| DEC-3 | Two themes plus neutral, teaching scenes only | Proposed, owner to confirm |
| DEC-4 | Per-child backup keys replace the deny journal | Proposed, owner to confirm |
| DEC-5 | Keep the Independent rule but show it as "Early evidence" | Proposed, educator to confirm |
| DEC-6 | Who the educator is | Open |
| DEC-7 | Where the spare child keys are kept | The parent chooses when downloading the key: a USB stick or a password manager. Owner to say which |
| DEC-9 | A new sitting starts after 30 minutes with no activity | Proposed, owner to confirm |
| DEC-10 | The details in section 8 | Proposed, owner to confirm |
| DEC-11 | Computer voice from the Edge browser, for use at home during the pilot only (section 13) | Owner chose the voice on 28 December 2026; limits proposed |
| DEC-12 | The second theme waits until after the pilot. The pilot starts with the neutral theme only | Proposed, owner to confirm |
| DEC-13 | An AI check plus the parent may release content for the owner's own child, without waiting for the educator | Owner, 30 December 2026 |
| DEC-14 | The app makes lessons itself and the parent approves each on one page | Owner, 30 December 2026 |
| DEC-8 | Data-protection position before anyone outside the family uses it | Open, needs counsel |

## 18. Pilot entry (B9)

The parent opens **Ready for the trial?** on the Learning content page. It checks what the app can see: that every subject in use is complete, a check by a teacher or AI (for a family topic, by someone who knows it) and the parent's approval on every released item, a recording and intact files for each, a recent backup, stored spare keys, an address for the tablets, and a connected device.

The rest is in [`docs/learning-trial.md`](../learning-trial.md): the checks by hand, how to run the trial, when to stop, and what to decide afterwards. The parent signs off by starting it.
