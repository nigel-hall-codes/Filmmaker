---
name: revise-edit
description: Revise an automatic video edit (edits/<name>/) from the user's review comments, render the next draft, and log what changed. Use when the user says their review or comments are ready, says "revise <edit>", or gives the go-ahead after commenting in the review app. Also covers rendering the final once a revision is approved.
---

# Revising an edit from review comments

The user reviews drafts in the app (`python main.py review <name>`), leaves comments at time
points or on whole shots, then clicks "Ready for revision". The edit is made here by Claude Code
reading the catalog. Don't call the Anthropic API for it.

## 1. Read the round

- `python main.py comments <name>` prints the latest revision's status and comments.
  Each comment has its time in the draft, the shot number, and the source clip ID and source time,
  so it still means the same thing after shots move.
- The files are in `edits/<name>/`:
  - `plan.json`: the current plan. Edit this one.
  - `revisions/NNN/`: `revision.json` (status), `timeline.json` (where each shot landed), `comments.json`, and `plan.json` (the snapshot that was rendered).
- Proceed only if the status is "ready for revision", or the user asked you to anyway.

## 2. Work out each change

- Find replacement or extra shots in `<library>\_pipeline\catalog.db` (SQLite; the library is `root` in config.toml). The tables are `clips`, `moments` (kind scene, speech or highlight, with start and end times), `highlights` and `frames`. `python main.py search ...` works too.
- **Voice shots** (`"sound": "voice"`) must hold whole sentences. Check the speech moments' start and end times, and that no sentence starts just before the in point or ends just after the out point.
- **Look before committing.** Grab frames from the clips' previews with ffmpeg (`-ss T -i <LRF> -frames:v 1`, tiled into one image) and view them. Scene captions and highlights can be wrong about framing, e.g. a sleeve over the lens.
- **Keep the edit fitting the song.** Voice shots keep their length. The ambient shots get scaled so the total equals the song's length, and that scale must stay within 0.7–1.4. So adding shots means trimming or dropping others; say which.
- If a comment can't be done (no such footage, contradicts another comment), say so instead of guessing.

## 3. Render and record

1. Edit `edits/<name>/plan.json`. Keep each shot's `why` field current: it's what the review app shows.
2. Run `python main.py edit <name>`. This renders the next revision (NNN+1) as a 720p draft in about 30 s, and marks the old revision "revised".
3. Write `edits/<name>/revisions/<new>/changes.md`. One entry per comment: quote it, then say what changed (shot numbers, clip IDs, times) or why it wasn't done.
4. Record each comment's outcome on the old revision, so the app shows it. Call `review.resolve(name, old_number, comment_id, "what was done")` from `footage/review.py`, e.g. via `.venv\Scripts\python.exe -c "import sys; sys.path.insert(0,'.'); from footage import review; review.resolve(...)"`.
5. Check the new draft: the length matches the song, and every cut is on a beat. Build a contact sheet (one frame per shot from the draft) and look at it.
6. Tell the user what changed, briefly, and how to review it: `python main.py review <name>` (or reload the review page).

## Approved

When a revision's status is "approved", render the final from the 4K originals:
`python main.py edit <name> --size 4k` and/or `--size 1080p`. It writes to `<library>\Edits\`, never overwriting; a repeat render gets " v2".
