# Stock video workflow (M2: select → review → download)

Status: **M2 approved and frozen as V1 on 2026-12-04** (S1–S7, including one
controlled live trial: Pixabay 974 for SHOT_046, 4.66 MB, validated and registered).
Approved clips are rendered into a finished run by M3-D
(`tools/render_stock_video.py`, [m3_stock_video_integration_design.md](m3_stock_video_integration_design.md)
section 14). The automatic mode in `main.py` (M4, [stock_auto_mode.md](stock_auto_mode.md))
uses the same select and download functions without a manual review. Search itself (M1)
is documented in [stock_video_search.md](stock_video_search.md).

```
storyboard shots ──select──▶ candidates.json + review.html ──review──▶ approvals.json ──download──▶ library + selection.json
 (you choose IDs)   1 search/shot, top 3 ranked     you approve 1 clip per shot      only approved clips, validated
```

| Stage | Module | What it does |
|---|---|---|
| S1 | `pipelines/stock_video_selector.py` `build_query` | rule-based search words per shot (no AI) |
| S2 | same, `rank_candidates` | hard filters, 0–100 score, top 3 or `no_suitable_clip` |
| S3 | same, `select_for_shots` | runs the searches for a job, writes `candidates.json` |
| S4 | `pipelines/stock_video_downloader.py` | downloads + validates one approved clip |
| S5 | `pipelines/stock_video_library.py` | shared library `assets/stock_videos/`, reuse, duplicates, lock |
| S6 | `pipelines/stock_video_review.py`, `tools/stock_videos.py` | review page, approvals, command-line tool, `selection.json` |

## Configuration

| Setting | Where | Default |
|---|---|---|
| `PIXABAY_API_KEY` | project `.env` (never printed, logged or written to any file) | required for `select` only |
| FFmpeg + ffprobe | `FFMPEG_PATH` / `FFPROBE_PATH`, else ffprobe next to ffmpeg, else `PATH` | required for `download` |
| Library folder | `download --library` | `assets/stock_videos` (must be inside the project; git-ignored) |
| Searches per job | `select --max-searches` | 20 (maximum 20) |
| Clip size limit | `download --max-clip-mb` | 60 MB; a clip over the limit is refused, never swapped for a smaller rendition |
| Job size limit | `download --max-job-mb` | 500 MB of *new* downloads (clips reused from the library don't count) |
| Free disk reserve | S4 `DISK_RESERVE_BYTES` | 200 MB kept free beyond the clip |

Fixed rules: top 3 candidates per shot, relevance at least 15/50, clip at least
shot duration + 1 s, landscape, https MP4 from `pixabay.com`, no automatic retries,
M1's 24-hour search cache (cached searches still count against the job budget).

## 1. `select` — search and rank

```powershell
.venv\Scripts\python.exe tools\stock_videos.py select output\run-XXXX\06_storyboard.json --shots SHOT_013,SHOT_046 --query SHOT_046="modern city skyline"
```

- The storyboard is only read (it may be in an `output/run-*` folder; nothing is written there).
- `--shots` is required: you decide which shots get stock footage (nothing is classified automatically).
- Search words come from S1 (override → first `must_show` → `key_concept` → `visual_description`).
  `--query SHOT_ID="words"` replaces them for one shot; it must be one of the `--shots`.
  Use it when S1's words are too specific for Pixabay tags (Pixabay matches *all* words).
- Shots with identical queries share one search. At most 20 searches per job.
- Writes a **new** folder `output/stock-selection-<UTC time>/` (a `-2`, `-3` suffix if
  needed; existing folders are never touched) with `candidates.json` and `review.html`.
- Per-shot status: `ranked`, `no_suitable_clip`, `no_query`, `invalid_shot`,
  `duplicate_shot`, `skipped_budget`, `search_error`, `not_searched_after_error`.
  The job stops at the first search error (exit 1); nothing is retried.

## 2. `review` — look, approve, reject

Open `output/stock-selection-…/review.html` in a browser. For every shot it shows the
description, key concept, must-show items, the search words and status; for every
candidate the Pixabay thumbnail (loaded from Pixabay, not downloaded), ID, tags,
duration, resolution, aspect ratio, score with breakdown, matched words, risk tags
(people/logo/brand), contributor, a link to the Pixabay page, and the decision.
The page is static: no scripts, and it can only load images from Pixabay.

```powershell
.venv\Scripts\python.exe tools\stock_videos.py review output\stock-selection-20261204-101500 --approve SHOT_046:1234567
```
```powershell
.venv\Scripts\python.exe tools\stock_videos.py review output\stock-selection-20261204-101500 --reject SHOT_046:7654321
```
```powershell
.venv\Scripts\python.exe tools\stock_videos.py review output\stock-selection-20261204-101500 --reset SHOT_046
```

- Nothing is ever approved automatically. **One approved clip per shot**: to change
  your mind, reject it or `--reset SHOT_ID` first, then approve another.
- `--reset all` clears every decision. Running `review JOB` without options only
  regenerates the page; decisions are kept.
- Decisions live in `approvals.json` (schema `stock_video_approvals` v1: job ID,
  SHA-256 of `candidates.json`, and per decision shot, candidate, decision, time).
  `candidates.json` is never modified.

## 3. `download` — fetch approved clips

```powershell
.venv\Scripts\python.exe tools\stock_videos.py download output\stock-selection-20261204-101500
```

- Only **approved** candidates are fetched; rejected and unreviewed ones never are.
  With no approvals at all the command refuses (exit 2).
- `approvals.json` is re-validated first: right job, each shot and candidate exists
  in `candidates.json`, the candidate belongs to that shot, one approval per shot,
  no unknown fields, and `candidates.json` unchanged since the approvals were made
  (otherwise "outdated"). A hand-edited or stale file is refused, nothing downloaded.
- Each approved clip goes through S5 → S4:
  - **reused**: already in the library and its SHA-256 still verifies — no request.
  - **adopted**: a valid file is already in `pixabay/` but not recorded — recorded, no request.
  - **downloaded**: https from `pixabay.com` only (redirects checked, max 3), streamed to a
    `.part` file with size limits, then validated: MP4 signature, ffprobe width/height (±4 px)
    and duration (±1 s), codec decodable by the installed FFmpeg plus a 2-second test decode;
    then renamed into place (never overwriting).
  - **duplicate_reused**: identical bytes already stored under another key.
- Writes `JOB/selection.json` (schema `stock_video_selection` v1) with, per shot:
  status, Pixabay ID, library key, **relative** path, SHA-256, duration, width,
  height, how it was fetched, and any error. An older `selection.json` is kept as
  `selection-<time>.json`.
- Per-shot results: `selected`, `failed` (error recorded; other shots continue),
  `rejected`, `not_approved`, `skipped_job_limit`, the S3 status for shots without
  candidates, and `not_attempted` after a library error (which stops the job).
- Exit codes (all commands): 0 done · 1 some shots failed or the job stopped · 2 invalid input.

## The shared library

`assets/stock_videos/` (git-ignored, shared by all jobs):

```
assets/stock_videos/
  library.json        schema stock_video_library v1, key "pixabay:<id>:<w>x<h>"
  library.json.bak    previous version (written before each update)
  library.lock        present only while a job is writing
  pixabay/<id>_<w>x<h>.mp4
```

Each entry records Pixabay ID, page URL, contributor, tags, duration, size,
rendition, source URL (query removed), file size, SHA-256, ffprobe facts, codec,
status (`ok`/`failed`/`invalid`), error, licence and timestamps. A file whose
checksum no longer matches is set aside as `.invalid-*` (never deleted) and
downloaded again only if approved again.

## Attribution and licensing

Pixabay videos are under the **Pixabay Content License**
(https://pixabay.com/service/license-summary/): free to use and modify,
attribution not required. You may **not** sell or redistribute clips unaltered as
stock, imply that people, brands or places shown endorse the video, or use
identifiable people, logos or trademarks in misleading or offensive ways. The API
terms ask that clips are stored on your side (which the library does) and forbid
systematic mass downloading (hence the per-job limits and manual approval).

Practice for this project:
- Prefer candidates without risk tags (people, logo, brand); the score already
  subtracts 15 points for them, but check the thumbnail yourself.
- Credit is appreciated: `library.json` keeps `page_url` and `contributor` for every
  clip so a credits line (e.g. "Stock footage: <contributor> via Pixabay") can be made.
- Re-check the current licence page before any public release.

## Error recovery and troubleshooting

| Message / situation | What to do |
|---|---|
| `MissingApiKeyError` | put `PIXABAY_API_KEY=` in `.env` (only `select` needs it) |
| `PixabayAuthError` | key wrong or revoked; replace it in `.env` |
| `PixabayRateLimitError` | wait the reported seconds (100 requests/60 s); then run `select` again — it makes a new job |
| `no_suitable_clip` for a shot | run a new `select` for that shot with a broader `--query`, or keep the AI image for it |
| `already has approved candidate` | `review JOB --reject SHOT:ID` or `--reset SHOT` first |
| `approvals … outdated` / invalid reference | `candidates.json` or `approvals.json` was changed; `review JOB --reset all` and decide again |
| `failed` with `SizeLimitError` | the clip is larger than `--max-clip-mb`; raise the limit deliberately or choose another candidate (never silently downsized) |
| `failed` with `FileValidationError` | file was not a valid/decodable video or did not match Pixabay's facts; choose another candidate |
| `failed` with HTTP/timeout errors | run `download JOB` again later; finished clips are reused, nothing is downloaded twice |
| `skipped_job_limit` | raise `--max-job-mb` or download in a later run |
| `ToolMissingError` | install FFmpeg (ffmpeg + ffprobe), or set `FFMPEG_PATH` / `FFPROBE_PATH` |
| `LibraryLockedError` | another job is writing — wait. If that job surely crashed and the lock can't be verified automatically, run `python -c "from pipelines.stock_video_library import release_abandoned_lock; print(release_abandoned_lock('assets/stock_videos', confirm_no_job_running=True))"` (refuses if the owner is still running; the old lock is renamed aside, not deleted) |
| `LibraryCorruptError` / `LibrarySchemaError` | `library.json` was not changed; restore `library.json.bak`, or move the broken file aside — valid clips in `pixabay/` are re-adopted when requested again |
| Leftover `.part` / `library.json.tmp-*` files | removed automatically the next time a job holds the lock |
| `output/run-*` given as a job | refused: jobs live only in `output/stock-selection-*` |

## Tests (offline, no network)

```powershell
$env:PYTHONIOENCODING="utf-8"; foreach ($t in "selector","ranking","selection_job","downloader","library","review") { .venv\Scripts\python.exe -m "tests.test_stock_video_${t}_offline" | Select-Object -Last 1 }
```

S1 55 · S2 78 · S3 57 · S4 77 · S5 64 · S6 64 checks (M1: 71 in `tests.test_stock_video_search_offline`).
