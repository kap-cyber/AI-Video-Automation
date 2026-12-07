# AI educational video generator (Hindi narration)

`main.py` turns one topic prompt into a narrated Hindi educational video. Ten
pipelines run in order and write everything into a new run folder
`output/run-<time>/`. The finished video is copied to `videos/<topic>/final_video.mp4`.
Optionally (`STOCK_MODE = "auto"`), a few shots use Pixabay stock footage instead of
AI images.

This README is the entry point. Detailed documents are listed in [Documentation map](#documentation-map).

## 1. Pipelines (P1–P10)

| # | Pipeline | Module | Output in `output/run-<time>/` | Calls |
|---|---|---|---|---|
| 1 | Video requirements | `pipelines/video_requirements.py` | `01_video_requirements.json` | text model |
| 2 | Research planning | `pipelines/research_planning.py` | `02_research_plan.json` | text model |
| 3 | Research report | `pipelines/research_report.py` | `03_research_report.json` | text model + public Wikipedia API (no key) |
| 4 | Hindi script | `pipelines/script_generation.py` | `04_video_script.json` | text model |
| 5 | Visual style guide | `pipelines/visual_style_guide.py` | `05_visual_style_guide.json` | text model |
| 6 | Storyboard | `pipelines/storyboard_generation.py` | `06_storyboard.json` | text model |
| 7 | Images | `pipelines/image_generation.py` | `images/SHOT_###.*` + manifest | Gemini image model (**paid**) |
| 8 | Hindi narration (TTS) | `pipelines/audio_generation.py` | `audio/SHOT_###.wav` + `audio_manifest.json` | Gemini TTS |
| 9 | Shot synchronization | `pipelines/shot_synchronization.py` | `sync_manifest.json` | local |
| 10 | Video assembly + QC | `pipelines/video_assembly.py`, `video_qc.py`, `subtitles.py`, `environment_effects.py` | `final_video.mp4`, `qc_report.json`, `subtitles.json`, `effects_plan.json`, `assembly_log.txt` | local FFmpeg |

Every run also has `run_info.json` (status, configuration, per-pipeline state) and
`run_console.txt` (a copy of the console output).

P10 renders 1280x720 at 30 fps. It adds camera moves to images (Phase 1), optional
environmental effects (Phase 2A: fog, dust, rain, snow, light flicker, lightning),
crossfades, and burned-in Hindi subtitles. An automated QC report decides whether the
video is published.

With `STOCK_MODE = "auto"`, four extra stock stages run inside the same run: S1/S2 after
P6 and S3/S4 after P9 (see section 5).

## 2. Setup

Requirements:
- Windows with Python 3.13 (pinned versions are in `requirements.txt`).
- FFmpeg and ffprobe, either on `PATH` or given as full paths with `FFMPEG_PATH` /
  `FFPROBE_PATH` in `.env`.

```powershell
py -3.13 -m venv .venv
```
```powershell
.venv\Scripts\python.exe -m pip install -r requirements.txt
```
```powershell
Copy-Item .env.example .env
```

Then fill in `.env` (never commit it; `.gitignore` ignores `.env` and `.env.*` but
keeps `.env.example`):

| Variable | Needed for |
|---|---|
| `GOOGLE_API_KEY` | P1–P6 with `TEXT_LLM_PROVIDER = "gemini"` (the default), P7 images, P8 narration |
| `GROQ_API_KEY` | only with `TEXT_LLM_PROVIDER = "groq"` |
| `PIXABAY_API_KEY` | only for `STOCK_MODE = "auto"` and `tools/stock_videos.py select` |
| `FFMPEG_PATH`, `FFPROBE_PATH` | optional, when FFmpeg is not on `PATH` |

Keys are read from `.env` or the process environment. They are never printed or
written to run files, and Pixabay error messages are redacted (`key=***REDACTED***`).

## 3. Running

```powershell
.venv\Scripts\python.exe main.py
```

`main.py` asks for the topic ("Enter your video topic or prompt:"), then runs P1–P10
without further questions. At the end it prints the final status and the QC report
path, and copies the video to `videos/<topic-slug>/final_video.mp4`. An existing
`videos/` folder is never overwritten: a `-2`, `-3` … folder is used instead.

Startup checks run **before** any folder is made or any API is called. `main.py` exits
at once if `STOCK_VIDEO_SELECTION` is not `None`, if `STOCK_MODE` is not `"off"` or
`"auto"`, if the auto-mode preflight fails, or if `IMAGE_RUN_NAME` names a folder that
already holds a run.

## 4. Settings in `main.py`

Edit the constants at the top of `main.py`. These are the values in the code; some
older comments in `main.py` still call images, audio and effects "opt-in" or "off by
default", but all three are **on**.

| Setting | Value in code | Meaning |
|---|---|---|
| `TEXT_LLM_PROVIDER` | `"gemini"` | `"gemini"` = one Gemini model for P1–P6; `"groq"` = each pipeline's own Groq default (`openai/gpt-oss-20b`) |
| `GEMINI_TEXT_MODEL` | `"gemini-3.8-flash"` | text model for P1–P6 |
| `GEMINI_THINKING_LEVEL` | `"medium"` | |
| `GEMINI_TIMEOUT_SECONDS` | `300` | |
| `GENERATE_IMAGES` | `True` | P7: one image per shot, `gemini-3.1-flash-lite-image`, 1376x768 |
| `IMAGE_PROVIDER` | `"gemini"` | the only image provider |
| `IMAGE_RUN_NAME` | `""` | empty = new `output/run-<time>/`; a folder that already holds a run is never reused |
| `GENERATE_AUDIO` | `True` | P8: one Hindi WAV per shot |
| `TTS_PROVIDER` / `TTS_VOICE` | `"gemini"` / `"Kore"` | model `gemini-3.8-flash-lite-tts` |
| `ASSEMBLE_VIDEO` | `True` | P10 render + QC |
| `ENVIRONMENT_EFFECTS` | `True` | Phase 2A effects, chosen per shot and saved to `effects_plan.json` |
| `STOCK_VIDEO_SELECTION` | `None` | M3 guard: **must stay `None`** (stock clips for a finished run are added with `tools/render_stock_video.py`) |
| `STOCK_MODE` | `"off"` | `"off"` = image-only, unchanged; `"auto"` = automatic Pixabay clips for a few shots |

No pipeline retries a provider error automatically and there is no switch to another
provider: an API error stops the run, and the run can be continued later (section 6).

## 5. Stock video (Pixabay)

Three ways to use stock footage, built in stages M1–M4:

| Way | When | Guide |
|---|---|---|
| **Automatic, inside `main.py`** (M4) | `STOCK_MODE = "auto"`; no person approves the clips | [docs/stock_auto_mode.md](docs/stock_auto_mode.md) |
| **Manual select → review → download** (M2) | you choose shots and approve each clip yourself | [docs/stock_video_workflow.md](docs/stock_video_workflow.md) |
| **Offline re-render of a finished run** (M3-D) | add M2-approved clips to a completed image-only run | [docs/m3_stock_video_integration_design.md](docs/m3_stock_video_integration_design.md) section 14 |

Shared pieces: Pixabay search with a 24-hour cache (M1,
[docs/stock_video_search.md](docs/stock_video_search.md)) and the shared clip library
`assets/stock_videos/` (git-ignored). Any shot without a usable clip keeps its AI image.

**Important:** in auto mode no person looks at a clip before the video is published.
Watch the result; record a bad clip with the `reject` command
([docs/stock_auto_mode.md](docs/stock_auto_mode.md) section 5).

## 6. Command reference

All commands run from the project root.

| Command | What it does | Exit codes |
|---|---|---|
| `.venv\Scripts\python.exe main.py` | new run, P1–P10 | 0 / non-zero on error |
| `.venv\Scripts\python.exe tools\continue_stock_run.py RUN [--dry-run] [--confirm-stopped]` | continue an interrupted `main.py` run (auto **or** image-only) from its saved state | 0 done or nothing to do · 1 failed/stopped · 2 refused, nothing written |
| `.venv\Scripts\python.exe tools\resume_run.py RUN` | older tool: resume an **image-only** run from P8 (P8, P9, P10). Never use it for an auto run | 0 / 1 |
| `.venv\Scripts\python.exe tools\render_stock_video.py RUN JOB` | M3-D: re-render a completed run with an M2 job's approved clips (P10 only, no API) | 0 rendered · 1 render failed, old video kept · 2 refused |
| `.venv\Scripts\python.exe tools\stock_videos.py select STORYBOARD --shots IDS [--query SHOT_ID="words"] [--max-searches N]` | M2: search and rank clips (Pixabay) | 0 · 1 · 2 |
| `.venv\Scripts\python.exe tools\stock_videos.py review JOB [--approve SHOT:ID] [--reject SHOT:ID] [--reset SHOT\|all]` | M2: decisions and `review.html` | 0 · 1 · 2 |
| `.venv\Scripts\python.exe tools\stock_videos.py download JOB [--library DIR] [--max-clip-mb N] [--max-job-mb N]` | M2: download approved clips | 0 · 1 · 2 |
| `.venv\Scripts\python.exe -m pipelines.stock_auto_selection reject RUN SHOT_ID --reason TEXT [--pixabay-id N]` | M4: record that a clip is visually unsuitable for a shot | 0 recorded or already recorded · 1 not recorded |
| `.venv\Scripts\python.exe -m pipelines.stock_review_advisory RUN JOB` | M4-B: read-only advisory for an M2 job | |

`--help` works for every command except `tools\resume_run.py`, which takes only the
run folder (it treats `-h` as a folder name and fails without writing anything).

Which continuation tool to use: [docs/stock_auto_mode.md](docs/stock_auto_mode.md)
section 9. In short: use `tools\continue_stock_run.py` for every interrupted
`main.py` run.

## 7. Costs, limits and safety

| Service | Used by | Cost / limit |
|---|---|---|
| Gemini text (`gemini-3.8-flash`) | P1–P6 | billed per token by Google |
| Gemini image (`gemini-3.1-flash-lite-image`) | P7 | **paid, no free tier**: about $0.034 per image (one per shot) |
| Gemini TTS (`gemini-3.8-flash-lite-tts`) | P8 | free tier, or about $0.009 per minute of audio if billed (Google's listed price doubles on 2027-01-01); requests spaced 6.5 s apart; on HTTP 429 at most 2 retries of the same clip, waiting at most 120 s |
| Wikipedia API | P3 | free, no key |
| Pixabay video API | M1/M2/M4 search | free; 100 requests per 60 s per key; 24 h cache; one HTTP attempt per search, no retries |
| Pixabay CDN | M2/M4 download | free; at most 60 MB per clip and 500 MB of new downloads per job |
| FFmpeg | P10, clip validation | local |

Safety rules built into the code:
- Paid image/TTS calls never repeat for files that already exist and validate.
- A Pixabay search error stops an auto run (no retry); a failed clip download falls
  back to the shot's AI image (no retry, no other candidate).
- Existing run folders, `videos/` copies, library files and job files are never
  overwritten; older versions are kept aside with a timestamp.
- Pixabay clips are under the Pixabay Content License (no attribution required, but
  `page_url` and `contributor` are kept for credits). Re-check the licence before any
  public release: [docs/stock_video_workflow.md](docs/stock_video_workflow.md).

## 8. Troubleshooting

| Situation | What to do |
|---|---|
| `ffmpeg`/`ffprobe` not found, `ToolMissingError` | install FFmpeg or set `FFMPEG_PATH` / `FFPROBE_PATH` in `.env` |
| a provider/API error stopped the run | fix the cause, then `tools\continue_stock_run.py RUN --dry-run`, then without `--dry-run` |
| the process was killed (`run_info.json` still says `running`) | make sure it is not running, then add `--confirm-stopped` |
| `STOCK_MODE = "auto" cannot start` | the listed preflight problem (missing `PIXABAY_API_KEY`, library not writable, library locked, registry invalid, no FFmpeg) |
| `STOCK_VIDEO_SELECTION must be None` | set it back to `None`; use `tools\render_stock_video.py` for M3 renders |
| `... already holds a run` | choose a new `IMAGE_RUN_NAME` or leave it empty |
| QC failed | read `qc_report.json` and `assembly_log.txt` in the run folder |

Stock-specific problems: [docs/stock_auto_mode.md](docs/stock_auto_mode.md) section 11
and [docs/stock_video_workflow.md](docs/stock_video_workflow.md).

## 9. Tests

All `*_offline` tests run without network or API calls (paid clients are faked):

```powershell
$env:PYTHONIOENCODING="utf-8"; .venv\Scripts\python.exe -m tests.test_continue_stock_run_offline
```

Replace the module name with any `tests\test_*_offline.py` file. Tests without
`_offline` in the name may call real APIs; read their docstring first.

## Documentation map

| Document | Content |
|---|---|
| [docs/stock_auto_mode.md](docs/stock_auto_mode.md) | user guide: `STOCK_MODE = "auto"`, reports, `reject`, continuation, troubleshooting |
| [docs/stock_video_search.md](docs/stock_video_search.md) | M1: Pixabay search, filters, cache, rate limits |
| [docs/stock_video_workflow.md](docs/stock_video_workflow.md) | M2: select, review, download, shared library, licence |
| [docs/m3_stock_video_integration_design.md](docs/m3_stock_video_integration_design.md) | M3: hybrid P10, `visual_assets.json`, offline `render_stock_video.py` |
| [docs/m4_stock_integration_design.md](docs/m4_stock_integration_design.md) | M4 design record and decisions (A–D) |
| [docs/v2_improvements.md](docs/v2_improvements.md) | history of each pipeline's changes and freezes |
| `docs/*.html` | P1–P10 architecture diagrams (made before the stock stages; they show Groq as the text model) |
