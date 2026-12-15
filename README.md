# videoTrimmer

Split a long video into fixed-interval clips (e.g., a 2-hour video into `240` clips of `30s` each) formatted for **YouTube Shorts (Reels)**, and upload them to YouTube via the YouTube Data API v3 with automatic resume support.

## Quick One-Line Install & Launch (Web UI)

**Windows (PowerShell):**
```powershell
irm https://raw.githubusercontent.com/godsplanhk/videoTrimmer/main/install.ps1 | iex
```

**Linux / macOS / WSL:**
```bash
curl -fsSL https://raw.githubusercontent.com/godsplanhk/videoTrimmer/main/install.sh | bash
```

This downloads `videoTrimmer` into `~/videoTrimmer`, installs missing dependencies (`ffmpeg`, `python`, `.venv`), and opens the local Web UI at `http://127.0.0.1:8765`.

## Project Files

- `install.ps1` / `install.sh` — One-line installers that download from GitHub, set up dependencies, and launch the UI.

- `setup_and_run.sh` — Bash bootstrapper (Linux, macOS, WSL, and Windows Git Bash) that checks/installs `ffmpeg`/`ffprobe`/`python`, creates `.venv`, installs dependencies, and runs the CLI or UI.
- `setup_and_run.ps1` — Native Windows PowerShell bootstrapper with the same behavior (supports `winget`, `choco`, and `scoop`).
- `ui.py` & `ui_static/index.html` — Lightweight local Web UI (`http://127.0.0.1:8765`, stdlib only) with file browser, live part-count preview, SSE progress/logs, inline clip preview, and `client_secrets.json` loader.
- `trim_and_upload.py` — Cross-platform Python script that splits any video into numbered `part_XXX.mp4` clips (converted to 9:16 vertical by default for Shorts) and uploads them to YouTube.
- `requirements.txt` — Google YouTube Data API client dependencies.

## 1. Environment Setup

**Linux / macOS / WSL / Git Bash:**
```bash
./setup_and_run.sh --setup-only
# Or auto-install ffmpeg if missing:
./setup_and_run.sh --install-system-deps --setup-only
```

**Windows (PowerShell):**
```powershell
.\setup_and_run.ps1 --setup-only
# Or auto-install ffmpeg/python via winget/choco/scoop:
.\setup_and_run.ps1 --install-system-deps --setup-only
```
*(If PowerShell blocks local scripts, run `powershell -ExecutionPolicy Bypass -File .\setup_and_run.ps1 ...` or `Set-ExecutionPolicy -Scope CurrentUser RemoteSigned` once.)*

## 2. YouTube API Credentials (One-Time Setup)

To upload clips to YouTube:

1. Open [Google Cloud Console](https://console.cloud.google.com/) and create (or select) a project.
2. Go to **APIs & Services -> Library**, search for **YouTube Data API v3**, and click **Enable**.
3. Go to **APIs & Services -> OAuth consent screen**:
   - Choose **External**, fill in app name/email, and add your Google account under **Test users**.
4. Go to **APIs & Services -> Credentials -> Create Credentials -> OAuth client ID**:
   - Application type: **Desktop app**.
   - Download the JSON file and save it as `client_secrets.json` inside this `videoTrimmer/` directory.
5. On the first upload run, a browser window will open once to authorize your YouTube channel and save a reusable `token.json`.

## 3. Launch the Web UI

**Linux / macOS / WSL / Git Bash:**
```bash
./setup_and_run.sh --ui
```

**Windows (PowerShell):**
```powershell
.\setup_and_run.ps1 --ui
```

This opens a local dashboard at `http://127.0.0.1:8765` (pass `--port 9000` or `--no-browser` if needed).

## 4. CLI Usage Examples

### Trim only (test locally without uploading)

Split a 2-hour video into 240 × 30-second vertical Shorts (9:16 with blurred background):

```bash
./setup_and_run.sh -i /path/to/video.mp4 -t 30 --trim-only
```

Center-crop to 9:16 instead of blurred background:

```bash
./setup_and_run.sh -i /path/to/video.mp4 -t 30 --aspect crop --trim-only
```

Fast split without re-encoding (keeps original aspect ratio — note: horizontal videos won't be treated as YouTube Shorts):

```bash
./setup_and_run.sh -i /path/to/video.mp4 -t 30 --aspect original --fast-copy --trim-only
```

### Trim with a title / custom text overlay burned onto the video

Burn the video name + part number (or any custom text) onto the top safe zone of each Short:

```bash
./setup_and_run.sh \
  -i /path/to/video.mp4 \
  -t 30 \
  --name "My Podcast" \
  --overlay-text "{name}\nPart {part}/{total}" \
  --overlay-position top \
  --overlay-size 52 \
  --overlay-color white \
  --overlay-bg "black@0.55" \
  --trim-only
```

Placeholders supported in `--overlay-text`: `{name}`, `{part}`, `{total}`, `{title}`, and `\n` for line breaks. You can also configure this visually in the Web UI (`--ui`).

### Trim and upload to YouTube Shorts

```bash
./setup_and_run.sh \
  -i /path/to/video.mp4 \
  -t 30 \
  --name "My Podcast" \
  --title-template "{name} - Part {part}/{total} #Shorts" \
  --privacy private \
  --max-uploads 6
```

### Upload previously trimmed clips & resume automatically

Progress is saved in `output/<name>/upload_state.json`. Re-running the same command skips already-trimmed and already-uploaded parts:

```bash
./setup_and_run.sh \
  --upload-only \
  -o ./output/video \
  --name "My Podcast" \
  --privacy public \
  --max-uploads 6
```

### Schedule Shorts to auto-publish every 2 hours

```bash
./setup_and_run.sh \
  -i /path/to/video.mp4 \
  -t 30 \
  --schedule-start "2026-12-20T12:00:00Z" \
  --schedule-interval-min 120 \
  --max-uploads 6
```

## Important YouTube Shorts & Quota Notes

- **Why 9:16 matters**: YouTube only classifies a video as a **Short** if it is vertical (`9:16`) or square (`1:1`) and under 3 minutes. `--aspect blur` (default) converts horizontal 16:9 videos to `1080x1920` without cropping out subjects.
- **Default daily quota**: New Google Cloud projects get **10,000 YouTube API units/day**, and each video upload (`videos.insert`) costs **1,600 units** (~**6 uploads/day**). For a 2-hour video (`240` clips), either:
  - Re-run daily (or via cron) — `upload_state.json` resumes from the next part automatically, or
  - Request a YouTube API quota increase + app verification in Google Cloud Console (unverified API projects also lock uploaded videos to `private` until audited).
