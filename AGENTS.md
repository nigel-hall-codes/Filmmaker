# Agent guide: DJI footage pipeline

Read this before running or changing anything. [README.md](README.md) has setup and the everyday commands; this file has the rules, how the parts fit together, and how to make edits.

The project gets videos off a DJI camera (built for the Osmo Nano), files them, backs them up to Google Drive, describes them with AI, catalogs them for search, and cuts highlight videos to music. Everything runs through `python main.py <command>`. Use `.venv\Scripts\python.exe` unless the venv is active. The user may not want to edit video by hand: you pick the shots, they review drafts in the browser.

## Rules

- **Never modify or delete anything on the camera or its SD card.** Clearing it is the user's job. Tell them it's safe only after `ingest` **and** `backup` have both finished and verified.
- **Originals in the library are read-only.** Their contents never change. Only `rename` changes their names, and it renames the cloud copy first. Everything else (previews, frames, JSON, catalog, drafts) is derived and lives in `<library>\_pipeline\`.
- **Backup is one-way.** Use `rclone copy` and `rclone check --one-way`, never `sync` or anything else that could spread a local deletion or corruption to the cloud.
- **Delete local originals only when the user asks,** and only after re-checking those files against Drive by MD5. Keep the `.LRF` previews, thumbnails and `_pipeline`, so search and the app keep working.
- **Ask before anything that costs money.** Run `describe --estimate` first and tell the user the cost.
- **Never commit** `.env` (the API key), `music\` (bought songs), `edits\` (personal plans and comments), or footage.
- **Keep the PC usable.** Don't run `backup` and `describe` (especially `--local`) at the same time: together they have run a 32 GB PC out of memory. Ingest refuses to fill the library drive past `max_disk_used`.

## Code map

| File | What it does |
|---|---|
| `main.py` | The command line: ingest, backup, describe, compare, catalog, rename, edit, review, comments, app, search. `--library PATH` before the command overrides the library root. |
| `footage/config.py` | Loads `config.toml`, and `.env` into the environment. |
| `footage/camera.py` | Finds the camera's drive by volume label (Windows API) and groups each clip's files. |
| `footage/dates.py` | Works out a clip's date from its file name, falling back to ExifTool or ffprobe metadata. |
| `footage/importlog.py` | The import log, `<library>\_pipeline\imports.db`, keyed on (camera file name, size). |
| `footage/ingest.py` | Plans, copies and verifies imports. Copies go to `.partial`, get renamed after a SHA-256 check, then are set read-only with the camera's modified time kept. |
| `footage/backup.py` | `rclone copy --immutable` to the remote, then `rclone check --one-way` by MD5. Results go in the import log's `backed_up_at`. |
| `footage/describe.py` | Frames, a transcript (faster-whisper), and AI descriptions and scene captions, saved as one JSON sidecar per clip. |
| `footage/catalog.py` | SQLite FTS5 search index built from the sidecars. |
| `footage/names.py` | Clip IDs (see below). |
| `footage/rename.py` | Descriptive file names, on Drive first, then locally. |
| `footage/webapp.py`, `app.html` | The local search-and-play app at http://127.0.0.1:8765. |
| `footage/review.py`, `review.html` | Edit revisions and review comments. |
| `footage/edit.py` | Renders an edit plan to a video, cut to the song's beat. |
| `footage/compare.py` | Side-by-side page of two models' descriptions. |
| `tests/` | One script per module; each runs on its own in temp folders. No test calls the Claude API. Run the relevant one after changing a module. |

## How it fits together

### Camera and library

- **Osmo Nano layout:**
  - It mounts over USB as an exFAT drive labelled `OsmoNano`.
  - Clips are in `DCIM\DJI_001\`: `.MP4` (HEVC 4K original) or `.JPG`, plus `.LRF` (a 720p H.264 preview).
  - Thumbnails (`.THM`, `.SCR`) are in `MISC\THM\DJI_001\`.
  - USB copies run at about 30 MB/s.
- **File names** are `DJI_YYYYMMDDHHMMSS_NNNN_D.MP4`, in local time. Clips recorded before the clock was set get bogus dates such as 2070. Anything before `earliest_valid_date` or in the future goes to `<library>\Undated\`.
- **Other DJI sources** (an SD card, a second camera, an O4 drone) work with `ingest --source E:\ --day YYYY-MM-DD`.
  - Different cameras' clocks can be off from each other by an hour or more. Line them up by content, not filename times.
  - O4 drone clips have no audio track and no LRF. The edit renderer gives them silence.
- **Library layout:** `<library>\YYYY\YYYY-MM-DD[ event]\` holds the MP4/JPG and LRF, with THM/SCR in a `thumbs\` subfolder.
  - Ingest reuses any existing folder starting with the date, so the user can rename day folders in Explorer.
  - They should do that before the first backup, or Drive gets a second copy.
- **Clip IDs:** a clip's identity is its camera name, e.g. `DJI_20261028152335_0214_D`.
  - After `rename`, its files are called `HH.MM Title - <ID>.<ext>`.
  - All code matches files to clips, sidecars, frames and the import log with `names.clip_id(stem)`, never by the full name. Keep it that way.

### Describe

- Frames come from the LRF (one every `frame_interval` s, at most `max_frames`, scaled to `frame_size`). The MP4 is probed when present, so describe still works after local originals are deleted.
- **Transcripts** use faster-whisper `large-v3-turbo` on the GPU, with VAD, falling back to CPU.
  - Audio is decoded with ffmpeg, because faster-whisper 1.2.1 breaks with PyAV 19.
  - On Windows, GPU transcription needs pip's `nvidia-cublas-cu12`; its `bin` folder is added to the DLL path at runtime.
  - Whisper sometimes misdetects the language on noise and hallucinates text such as "subscribe to our channel".
- **Two Claude requests per clip,** with structured output:
  - A description: title, summary, tags, activity, setting, location guess, people, quality, highlights and thumbnail time.
  - Time-coded scene captions.
  - The bulk pass uses `model` (Haiku). `--rich` uses `rich_model` (Sonnet, about 30× the cost) and is stored alongside, not over, the bulk pass.
  - Results go under `descriptions.<model>` in `<library>\_pipeline\sidecars\<ID>.json`. Frames are kept in `_pipeline\frames\<ID>\`.
  - Real cost was about $0.002 per clip for both requests with Haiku.
- **`--local [MODEL]`** uses an Ollama vision model instead (default `qwen3-vl:8b-instruct`, about 9.5 GB of GPU memory).
  - **Always pass `--day` with `--local`,** or it redoes every clip in the library.
  - Ollama spends about 1,040 tokens per frame whatever its size, so it gets at most `local_max_frames`.
  - The catalog uses a Claude description when a clip has one, and the local model's otherwise.
- Each clip is described on its own, so neighbouring clips can disagree (one clip guesses one city, the next clip another). Check location guesses across a day before relying on them.

### Catalog and app

- **`<library>\_pipeline\catalog.db`** has these tables:
  - `clips`
  - `highlights` (clip, start, end, score, reason)
  - `moments` (clip, start, end, kind = scene, speech or highlight, text)
  - `frames`
  - FTS5 indexes `clip_text` and `moment_text`, using the porter stemmer
- It rebuilds itself when sidecars change. `python main.py catalog` forces a rebuild, e.g. after renaming folders.
- Search ranking weights the title highest, then tags, highlights, summary, place, transcript, description and people. FTS5 syntax works; anything it can't parse falls back to plain words.
- **The app** binds to 127.0.0.1 only and checks the Host header. Its one POST endpoint needs an `X-Footage: 1` header.
  - It plays the LRF, with a toggle to the 4K original.
  - State lives in the URL hash.

## Making an edit

The user asks for a highlight video; you write the plan, render drafts, and revise from their comments. **Do the shot picking yourself by reading the catalog; don't call the Anthropic API for it.**

### The plan: `edits/<name>/plan.json`

`<name>` is lowercase letters, digits and dashes, e.g. `beach-trip-2026`.

```json
{"name": "Beach Trip 2026",
 "music": "music/your-song.mp3",
 "shots": [
   {"clip": "DJI_20260704101500_0012_D", "in": 0.0, "out": 4.5, "sound": "ambient",
    "title": ["Beach Trip", "July 2026"], "title_style": "poster", "why": "calm wide opener"},
   {"clip": "DJI_20260704103012_0015_D", "in": 12.3, "out": 17.9, "sound": "voice",
    "why": "\"Look, a crab!\" and the reveal"}]}
```

- **`sound`:**
  - `voice` shots keep their own sound up front and their exact length; the music dips under them.
  - `ambient` shots keep their sound quietly under the music.
- **`title`** (1–2 lines) and **`title_style`:**
  - `poster`: Georgia bold italic, best on a calm opening shot.
  - `opening`
  - `day`: a day card; this is the default.
- **`fill`** (0–1): crops a 4:3 or other non-16:9 clip to fill the frame, instead of adding side bars. 0 keeps the top, 1 the bottom.
- **`speed`** (0.5–1.0): slow motion by motion interpolation. It's slow to render at 4K, so keep these shots short.
- **`brighten`** (0–1): lifts shadows and midtones in dark shots.
- **`why`**: shown in the review app. Keep it current.

### How it renders

- **Fitting the song:**
  - Ambient shots are scaled so the total equals the song's length. The scale must stay within 0.7–1.4, so adding shots means trimming or dropping others.
  - Each cut then moves to the nearest beat if it's within 0.6 of a beat.
  - Cuts are rounded to whole frames at 29.97 fps, and the last shot runs to the end of the song.
  - Voice shots can grow or shrink by up to a beat when cuts snap.
- **Drafts:** `python main.py edit <name>` renders a 720p draft from the LRFs in about 30 s. It becomes the next review revision under `<library>\_pipeline\edits\<name>\NNN\`.
- **Finals:** `--size 1080p` or `--size 4k` renders from the originals into `<library>\Edits\<name> (<size>).mp4`. It never overwrites; repeats get " v2" and so on. This needs the original MP4s on disk, so pull them back from Drive first if they were deleted.
- **Encoding and mix:**
  - Video uses `h264_nvenc`, so it needs an NVIDIA GPU.
  - Titles use Windows fonts (Segoe UI, Georgia).
  - The finished mix is normalised to about −15 LUFS.

### Picking shots

- **Where to look:** start from `highlights` and scene/speech `moments` in the catalog, or `python main.py search ...`.
- **Look before committing.** Captions and highlights can be wrong about framing (a sleeve over the lens, a dark room).
  - Grab frames from the LRFs with ffmpeg (`-ss T -i <LRF> -frames:v 1`), tile them into a contact sheet, and look at it.
- **Voice shots must hold whole sentences.**
  - Check the speech moments' start and end times. Make sure no sentence starts just before the in point or ends just after the out point.
  - Leave about 0.5 s after the last word.
- **Never open on black or a dark shot:** the first frame is the share thumbnail. A poster title over a calm, bright shot works well.
- **End on a strong, well-lit moment,** not a dark one.
- **Check people who bend over or turn away in the 4K original,** not just the preview, for anything they wouldn't want shared.

### Review loop

1. The user runs `python main.py review <name>`. They comment on a moment or a whole shot, then click "Ready for revision" or "Approve".
2. `python main.py comments <name>` prints the latest revision's status and comments. Each comment carries the source clip ID and time, so it still makes sense after shots move. Proceed only if the status is "ready for revision", unless the user says otherwise.
3. **Files** in `edits/<name>/`:
   - `plan.json`: the current plan. Edit this one.
   - `revisions/NNN/`: `revision.json` (status), `plan.json` (the snapshot), `timeline.json` (where each shot landed), `comments.json`, and `changes.md`.
4. Edit `plan.json` and run `python main.py edit <name>`. That renders revision NNN+1 and marks the old one revised.
5. Write `edits/<name>/revisions/<new>/changes.md` with one entry per comment: quote it, then say what changed (shot numbers, clip IDs, times) or why it couldn't be done. If a comment is ambiguous, say how you read it.
6. Record each outcome on the old revision so the app shows it: `review.resolve(name, old_number, comment_id, "what was done")`.
7. Check the new draft: its length matches the song, the cuts are on beats, and a contact sheet looks right.
8. When a revision is approved, render the final with `--size 4k` and/or `--size 1080p`. Back it up with `backup`.

Claude Code users get the same steps as a skill in `.claude/skills/revise-edit/SKILL.md`.

## Environment gotchas (Windows)

- **Tools installed with winget** (FFmpeg, ExifTool, rclone) need a new terminal to show up on PATH.
  - IDE terminals (PyCharm, VS Code) copy the environment from when the IDE started, so restart the IDE itself.
  - Quick fix in an open PowerShell: `$env:Path += ';' + [Environment]::GetEnvironmentVariable('Path','User')`.
- **A winget upgrade of FFmpeg or rclone changes the versioned folder name** and can break a hand-added PATH entry.
- **The user PATH is a `REG_EXPAND_SZ` registry value.** Edit it through the registry and keep that type, not with `[Environment]::SetEnvironmentVariable`.
- **rclone's shared Google client ID is heavily rate-limited,** so big uploads restart and can send 2–3× the data. Set up a personal client ID (https://rclone.org/drive/#making-your-own-client-id) before large backups.
- With the `drive.file` scope, rclone only sees files it uploaded itself.

## Known issues

- A few shots in a render come out one frame short, so the frame before that cut is held for 1/30 s. Shots still start on time, so there's no audio drift. It's probably an off-by-one between `-ss` and the fps filter in `edit._render_shot`.
- Describe can't reconcile locations across a day (see above).

## Notes about this machine

Keep notes specific to one PC or one person's footage in `CLAUDE.md` or `LOCAL_NOTES.md`, which are git-ignored, not in this file. That covers drive space, what's been imported and backed up, and edit history.
