# DJI footage pipeline

Gets videos off a DJI camera (built for the Osmo Nano) and onto your PC, backs them up to Google Drive, lets AI describe what's in every clip, and makes them searchable. It can also cut highlight videos to music automatically.

Everything runs from one command, `python main.py <step>`. It's easiest to let a coding agent like **Codex** run the steps for you: open this folder in Codex and ask in plain English. See [Using it with Codex](#using-it-with-codex).

## What it does

| Step | Command | What happens |
|---|---|---|
| 1. Import | `ingest` | Copies new clips off the camera into `C:\Footage\YYYY\YYYY-MM-DD\`, checks every copy against the original (SHA-256), and logs it so nothing is imported twice. **It never changes or deletes anything on the camera.** |
| 2. Back up | `backup` | Copies the library to Google Drive with rclone and checks every file by MD5. One-way: it never deletes anything in the cloud. |
| 3. Describe | `describe` | Pulls frames and speech out of each clip and has AI write a title, description, tags, highlights and time-coded scene captions. Uses Claude (about $0.002 per clip) or a free local model. |
| 4. Search | `search` / `app` | A full-text catalog of everything, and a web page at http://127.0.0.1:8765 for searching and watching clips from the exact moment that matched. |
| 5. Rename (optional) | `rename` | Gives files readable names like `15.23 Sunset Walk by the Lake - DJI_20261028152335_0214_D.MP4`, both on the PC and in the Drive backup. |
| 6. Edit (optional) | `edit` / `review` | Renders a highlight video from a shot list, with cuts on the beat of a song. You comment on drafts in the browser and the agent revises them. |

## What you need

- **Windows 10 or 11.** Finding the camera and a few other bits use Windows features.
- **Python 3.12.**
- **FFmpeg, ExifTool and rclone**, all on PATH.
- **An NVIDIA graphics card** to render edits (it uses NVENC). Speech-to-text is much faster with one, but falls back to the CPU without.
- **Optional:**
  - A Google Drive account, for the backup.
  - An Anthropic API key, for the AI descriptions.
  - [Ollama](https://ollama.com), to describe clips with a free local model instead. That needs a GPU with about 10 GB of memory.

## Setup

1. **Install the tools.** In PowerShell:

   ```powershell
   winget install Python.Python.3.12 Git.Git Gyan.FFmpeg OliverBetz.ExifTool Rclone.Rclone
   ```

   Then close and reopen PowerShell so it finds them. Check with `ffmpeg -version`, `exiftool -ver` and `rclone version`. If one isn't found, add its folder to your user PATH.

2. **Get the code and its Python packages:**

   ```powershell
   git clone https://github.com/nigel-hall-codes/filmmaker.git
   cd filmmaker
   py -3.12 -m venv .venv
   .venv\Scripts\pip install -r requirements.txt
   ```

3. **Edit `config.toml`:**
   - `label`: the camera's drive name. Plug the camera in over USB, set it to storage mode, and look in File Explorer. The Osmo Nano shows up as `OsmoNano`.
   - `root`: where the footage goes (default `C:\Footage`).
   - `max_disk_used`: import stops before the drive gets fuller than this (default 80%).
   - `[events]`: optional names for shoot days, used for folder names.

4. **Set up Google Drive (optional):**
   - Run `rclone config` and create a remote called `gdrive` of type Google Drive.
   - **Make your own Google client ID while you're there** ([how](https://rclone.org/drive/#making-your-own-client-id)). rclone's shared one is heavily rate-limited, so big uploads restart again and again.
   - The backup goes to `gdrive:Footage`; change `remote` in `config.toml` for somewhere else.

5. **Add an Anthropic API key (optional).** Create a file called `.env` in this folder with one line:

   ```
   ANTHROPIC_API_KEY=sk-ant-...
   ```

   It's in `.gitignore`, so it never gets committed. To skip Claude and use a local model instead, install Ollama, run `ollama pull qwen3-vl:8b-instruct`, and add `--local` to `describe`.

## Everyday use

After a shoot, plug the camera in and run these in order (use `.venv\Scripts\python.exe` in place of `python` if the venv isn't activated):

```powershell
python main.py ingest --dry-run      # see what's new and whether there's room
python main.py ingest                # copy it (about 30 MB/s over USB)
python main.py backup                # upload to Drive and verify
python main.py describe --day 2026-07-04 --estimate   # see the cost first
python main.py describe --day 2026-07-04
python main.py app                   # search and watch in the browser
```

**Only clear the camera once both `ingest` and `backup` have finished and verified.** Formatting it in the camera is quickest.

Run `backup` and `describe` one after the other, not at the same time: together they can run a PC out of memory.

### All commands

| Command | Useful options |
|---|---|
| `ingest` | `--dry-run`, `--limit N`, `--day YYYY-MM-DD`, `--source E:\` (for an SD card or a second camera), `--ignore-space-limit` |
| `backup` | `--dry-run`, `--bwlimit 2M` (cap the upload speed) |
| `describe` | `--estimate`, `--day`, `--limit N`, `--rich` (Sonnet, about 30× the cost), `--local [MODEL]`, `--force` |
| `search WORDS` | `--day YYYY-MM[-DD]`, `--min-quality good\|ok\|poor\|unusable`, `--limit N`. Supports `OR`, `NOT`, `"exact phrase"` |
| `catalog` | Rebuilds the search index, e.g. after renaming day folders |
| `app` | `--port 8765`, `--no-browser` |
| `rename` | `--dry-run`, `--day`, `--camera-names` (undo) |
| `edit NAME` | `--size draft\|1080p\|4k` |
| `review [NAME]`, `comments NAME` | Open a draft for comments; print the comments |
| `compare` | Side-by-side page of two models' descriptions |

`--library PATH`, given before the command, uses a different library folder for one run.

## Where things go

```
C:\Footage\
  2026\2026-07-04 Beach trip\     the clips (.MP4) and their 720p previews (.LRF)
       ...\thumbs\                 the camera's thumbnails
  Undated\                         clips from before the camera's clock was set
  Edits\                           finished highlight videos
  _pipeline\                       the import log, AI descriptions, frames, the search catalog, drafts
```

- **Originals are set to read-only once copied.** Nothing changes them; only `rename` changes their names.
- **When the drive fills up,** you can delete old originals once they're backed up. Keep the `.LRF` previews and `_pipeline`, and search and the app keep working. Pull originals back from Drive when you need them.

## Using it with Codex

Open this folder in Codex. It reads [`AGENTS.md`](AGENTS.md), which explains the project, the rules (never touch the camera, never delete from the backup, and so on) and how to make edits. Then ask for things in plain English, for example:

- "The camera's plugged in. Import the new footage and back it up."
- "Describe the clips from last Saturday, but tell me the cost first."
- "Find the clips where we're at the beach."
- "Make a 2-minute highlight video of the July trip, set to `music/song.mp3`."
- "I've left comments on the draft. Revise it."

For highlight videos, put the song in a `music\` folder in this project. Codex picks the shots by reading the catalog, writes `edits\<name>\plan.json` and renders a draft. You watch it with `python main.py review <name>`, comment at any moment, and click "Ready for revision". When you click "Approve", it renders the final 4K.

## Tests

Each test runs on its own and uses only temporary folders. For example, `.venv\Scripts\python.exe tests\test_catalog.py`. Some need ffmpeg or rclone on PATH, and `test_edit` needs an NVIDIA GPU. No test calls the Claude API.
