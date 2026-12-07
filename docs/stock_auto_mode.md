# Automatic stock video in `main.py` (M4) — user guide

Status: M4-A, M4-B, M4-C and M4-D are frozen (2026-12-05). No live auto run has been
made yet: the first one (M4-F) needs separate approval. M3 is not frozen (M3-E visual
acceptance is pending). Design and decisions: [m4_stock_integration_design.md](m4_stock_integration_design.md).
Project overview: [README](../README.md).

> **Clips are chosen without a person looking at them.** The checks use Pixabay tags and
> technical data only. A clip that is wrong on screen can reach `final_video.mp4` and
> `videos/<topic>/`. Watch every auto video and record bad clips (section 5).

## 1. Modes

In `main.py`:

```python
STOCK_MODE = "off"  # "off" | "auto"
```

| Mode | Behaviour |
|---|---|
| `"off"` (default) | the image-only workflow. No stock code runs; outputs are byte-identical to the workflow before M4. |
| `"auto"` | after P6 a few suitable shots are searched on Pixabay; after P9 the first clip per shot that passes every check is downloaded; P10 renders stock clips and AI images together. No approval step. |
| anything else | `main.py` exits at startup: `STOCK_MODE must be "off" or "auto"`. Nothing is created. |

`STOCK_VIDEO_SELECTION` (the M3 guard) is separate and must stay `None` in both modes.

## 2. What happens in an auto run

```
startup   preflight (no folder, no API call yet)
P1 … P6
S1        classify shots (local)                         → stock_plan.json
S2        Pixabay search for ≤ 3 shots (24 h cache)      → output/stock-selection-<time>/
          any search error → run STOPS (exit 1)
P7        AI images for ALL shots      P8 narration      P9 sync
S3        automatic choice per shot (local)              → approvals.json in the job
S4        download chosen clips only                      → assets/stock_videos/, selection.json
          a failed download → that shot uses its AI image
P10       one render: stock clips + AI images            → final_video.mp4, visual_assets.json
report    finalised                                       → stock_auto_report.json
```

Every shot always gets its AI image in P7, so each stock shot has a fallback ready.

### 2.1 Preflight

With `STOCK_MODE = "auto"`, `main.py` checks before anything is created:
- `PIXABAY_API_KEY` is set (the value is never shown);
- the library folder `assets/stock_videos/` is writable;
- the library is not locked by another job;
- the visual-rejection registry can be read and is valid;
- FFmpeg is found.

Any problem: `STOCK_MODE = "auto" cannot start (nothing was run, no API calls made):`
followed by the list.

## 3. Classification and search (S1, S2)

**S1 — classify** (`pipelines/stock_shot_classifier.py`, `m4a-1`, local):
- If the visual style guide (P5) is not photographic (3D, animation, illustration …),
  every shot is `ai` and nothing is searched.
- Otherwise each shot is labelled `stock`, `either` or `ai` by keyword rules on its
  visual description, must_show, key concept and image prompt. Invisible processes
  (pressure, energy, updraft …), microscope views and views from space are `ai`.
- Only `stock` shots qualify. At most **3 shots and at most 40 %** of the shots,
  taken by score.
- Written to `output/<run>/stock_plan.json`.

**S2 — search** (M2 `select_for_shots`):
- One search per qualifying shot (at most 3), with M2's query rules, filters and
  scoring. Results come from the 24-hour cache when possible.
- Creates a normal M2 job folder `output/stock-selection-<UTC time>/` with
  `candidates.json`. It is outside the run folder by design.
- **Any search error stops the run** (rule D7): `run_info.json` gets status `failed` and
  failed pipeline `S2 Stock Search (M4)`, the process exits with code 1, nothing is
  retried. P1–P6 outputs and the job folder are kept; continue later with section 8.
- No `stock` shot, or a non-photographic style: no search, an image-only video, and
  the report says why.

## 4. Automatic selection (S3) and download (S4)

`pipelines/stock_auto_selection.py`, rule version `m4c-1`. Candidates are walked in
M2's rank order; the **first** candidate that passes all checks is chosen. Rank never
changes and is not treated as proof of fit.

| Check | Rejects when |
|---|---|
| H1 | not in M2's ranked list (M2 filters, relevance below 15/50) |
| H2 | shorter than the measured P9 shot time + 0.5 s transition overlap (more than 1 s short, or unknown length) |
| H3 | no downloadable MP4 of at least 1280x720 from the Pixabay CDN over https |
| H4 | over 60 MB, or the job would exceed 500 MB |
| H5 | every word of a must_avoid phrase is in the tags |
| V1 | the clip is in the visual-rejection registry for the same requirement (section 5) |
| S1 | fewer than half (rounded up) of the shot's must_show items match the tags |
| S2 | more than **1 risk point** |

Risk points (S2):

| Signal | Points |
|---|---|
| some words of a must_avoid phrase in the tags | 1 per phrase |
| one related tag (vegetation, animals, buildings, vehicles) | 1 per phrase |
| two or more related tags for the same phrase | 2 per phrase |
| partial or related match in the **people** or **text** group | 2 per phrase |
| M2 risk tags (people, faces, logo, brand …) | 2 |
| visually rejected before for a **different** requirement | 1 |
| borderline length / last-frame hold ≤ 1 s | 0 (recorded only) |

So one weak signal is allowed; two weak signals, any strong signal, any people/text
signal or M2 risk tags make the candidate ineligible.

Candidate outcomes in the report: `selected`, `eligible_lower_rank` (would pass, but a
higher-ranked one was chosen), `rejected_hard`, `rejected_visual`,
`ineligible_coverage`, `ineligible_risk`, `skipped_no_advisory` (its M4-B advisory data
was missing, invalid or unavailable; never selected). M2's own rejects appear as
`rejected_by_m2`.

The choice is recorded with M2's normal `approvals.json`. Then **S4** runs M2's
`download_approved` for the chosen clips only (validation, library reuse, size limits,
`selection.json`).

**AI image fallback** — a shot keeps its P7 image when:
- no candidate passes (`no_suitable_clip` / `no_candidate_met_auto_criteria`);
- the clip download or validation fails (no retry, no switch to the next candidate);
- the library is locked or corrupt during download (remaining shots `not_attempted`);
- at render time the library file changed, is below 720p, cannot be decoded or is too
  short (M3-B fallback codes);
- FFmpeg fails on the clip (`render_failed`).

If S3/S4 fails as a whole (for example an unreadable registry), every shot uses its AI
image and the run continues; `run_info.json` shows `failed (AI images used)` for that
stage. If no clip is usable at all, P10 makes the normal image-only render.

## 5. Visual-rejection registry and the `reject` command

`assets/stock_review/visual_rejections.json` (schema `stock_visual_rejections` v1)
lists clips a person found unsuitable. Each entry has the Pixabay ID, a **requirement
fingerprint** (SHA-256 of the shot's normalised must_show, must_avoid, key concept and
visual description), run, storyboard, shot ID, reason, date and source (`manual` or
`seed`).
- Same clip + same requirement (identical fingerprint, or ≥ 0.75 word overlap) → V1,
  never chosen again for that requirement.
- Same clip + another requirement → 1 risk point.
- A missing file means an empty registry; an invalid file stops auto selection
  (shots keep their AI images) and fails the preflight of the next run.

After watching an auto video, record a bad clip (no API call):

```powershell
.venv\Scripts\python.exe -m pipelines.stock_auto_selection reject output\run-YYYYMMDD-HHMMSS SHOT_006 --reason "rain and foliage, no pebble"
```

- The clip is read from the run's `visual_assets.json`. Give `--pixabay-id N` when that
  shot did not render a stock clip.
- Prints `Recorded …` or `Already recorded …` (exit 0); an identical entry is never
  duplicated. On a problem it prints `Not recorded: …` (exit 1).
- It affects **future** selections. To get a video without that clip now, see
  section 10 (there is no image-only re-render tool yet).

## 6. Rendering (P10, hybrid)

P10 renders once with the job (M3-C behaviour):
- stock clips are scaled/cropped to 1280x720, 30 fps, and trimmed to the exact P9
  frames; a clip up to 1 s too short holds its last frame, otherwise the AI image is
  used;
- clip audio is discarded (narration only);
- crossfades between all shots; Phase 1 camera moves and Phase 2A effects only on
  image shots;
- subtitles are burned in after joining, over stock shots too;
- the same QC; `qc_report.json` gets a `stock_video` block and extra manual-review
  lines when stock was used.

## 7. Output files

In `output/<run>/` (auto mode only, in addition to the normal files):

| File | Content |
|---|---|
| `stock_plan.json` | S1 labels, scores, reasons, cap; `storyboard_hash` |
| `stock_auto_report.json` | every decision (below) |
| `visual_assets.json` | what P10 planned and actually rendered per shot (below) |
| `run_info.json` → `stock` | mode, rule version, stage states, job folder, summary; `configuration.stock_mode = "auto"` |

The M2 job `output/stock-selection-<time>/` holds `candidates.json`, `review.html`,
`approvals.json` and `selection.json`. Clips are in `assets/stock_videos/pixabay/`.

### 7.1 `stock_auto_report.json`

Written after the search (`stage: searched`), updated after selection/download
(`downloaded`) and finalised after P10 (`rendered`). Writes are atomic; it contains no
key and no URL with a query string. Main fields:
- `notice`: "automatic selection - clips were not visually reviewed by a person";
- `rule_version`, `mode`, `run`, `stage`, `job`;
- `classification`: classifier version, visual style, limits, per-shot labels;
- `search`: queries, cache hits vs API requests;
- `rules`: the checks applied and the near-match threshold;
- `selection_error`: set if S3/S4 failed as a whole;
- `shots[]`: per searched shot, every candidate with rank, Pixabay ID, M2 score, each
  check's result (H1–H5, V1, S1, S2), risk signals and points, outcome and reason,
  `validation` / `advisory_status`; `candidate_counts`; the selected clip and why;
  `download` (status, fetch = downloaded / reused / adopted, library key, redacted
  error); `fallback` (why the AI image was used); `final_visual`; `credit`
  (contributor, page URL, licence) for a clip actually shown;
- `download`: M2 job status, downloaded bytes and M2 summary;
- `summary`: searched shots, selected clips, candidate / validated / skipped /
  M2-rejected totals, and (after P10) the shots actually rendered as stock.

### 7.2 `visual_assets.json`

Written by P10 on a successful render (an older file is kept as
`visual_assets-<time>.json`). Per shot: `planned` (visual, reason, fallback),
`rendered` (status, visual, fallback), required seconds/frames, image path, and for
stock shots the Pixabay ID, library key, local path, SHA-256, size, fps, trim/hold
policy, `audio: discarded`, page URL, contributor and licence. `summary` counts
planned and rendered stock/image shots. Field reference:
[m3_stock_video_integration_design.md](m3_stock_video_integration_design.md) section 4.

## 8. Continuing an interrupted run (`tools/continue_stock_run.py`)

For any `main.py` run that stopped (an API error, a search error, Ctrl-C, a crash),
auto **or** image-only:

```powershell
.venv\Scripts\python.exe tools\continue_stock_run.py output\run-YYYYMMDD-HHMMSS --dry-run
```
```powershell
.venv\Scripts\python.exe tools\continue_stock_run.py output\run-YYYYMMDD-HHMMSS
```

- First it checks every saved file (no API call). Then it prints the plan: what is
  complete, which stages will run, paid image/TTS counts with an estimated cost, Pixabay
  searches (cache vs API) and clips reused vs downloaded. `--dry-run` stops there.
- Without `--dry-run` it runs **only the unfinished stages**, in the order S1-S2, P7,
  P8, P9, S3-S4, P10, publish, report. P1–P6 are loaded from the saved JSON and never run
  again (no text-model calls). Existing images, WAVs, approvals and downloaded clips are
  reused; a failed download is not retried.
- A recorded M2 job is reused if it is complete and matches the run. Otherwise the
  search runs again, cache first (also after more than 24 hours).
- An existing `final_video.mp4` that did not pass QC is kept aside as
  `final_video-before-continue-<time>.mp4` before P10 renders again.
- Output is appended to `run_console.txt`; each attempt is recorded in
  `run_info.json` → `continuations`. Completed outputs are hashed before and checked
  after.
- Exit codes: **0** completed or nothing to do · **1** failed or stopped · **2** refused,
  nothing written.
- `--confirm-stopped` is needed only when `run_info.json` still says `running` with no
  end time (the process was killed). Use it only when that process is certainly gone.

It refuses (exit 2) instead of guessing. Typical reasons are in section 11.

## 9. Which tool for which situation

| Situation | Tool |
|---|---|
| a `main.py` run (auto or image-only) stopped before it finished | `tools\continue_stock_run.py RUN` |
| an old image-only run stopped in P8 | `tools\continue_stock_run.py RUN` (preferred) or `tools\resume_run.py RUN` |
| add M2-approved clips to a **completed image-only** run | `tools\render_stock_video.py RUN JOB` (M3-D) |
| record a bad auto-chosen clip for the future | `python -m pipelines.stock_auto_selection reject …` |

**`tools/resume_run.py` is image-only.** It resumes from P8 (P8 → P9 → P10), needs P7
to be complete, and has no stock support. **Never use it to continue a
`STOCK_MODE = "auto"` run**: it would render without the chosen clips and leave
`stock_auto_report.json` unfinished. It also has no `--help` (it takes only the run
folder).

**`tools/render_stock_video.py` on an auto run:** it re-renders P10 with the job you give
it and writes a new `visual_assets.json`, but it does **not** update
`stock_auto_report.json`. Afterwards the report describes the earlier render; trust
`visual_assets.json` for what is in the video.

## 10. Costs, API use and safety

Per auto run, compared with an image-only run:
- **Pixabay:** at most 3 search requests (fewer with cache hits) and at most 3 clip
  downloads (none for clips already in the library). Free; 100 requests per 60 s per
  key; at most 60 MB per clip and 500 MB of new downloads per job.
- **Gemini:** unchanged. P7 still makes one paid image (~$0.034) per shot, including
  stock shots, so every stock shot has a fallback.
- **No retries:** a search error stops the run; a download failure falls back to the AI
  image.
- **Secrets:** the Pixabay key travels in the query string, so all errors and reports
  are redacted; reports store only parameter-free URLs.
- **Nothing is overwritten:** job files, library files, older reports and videos are
  kept aside with timestamps.
- **No image-only re-render tool yet** (open point U5): to remove a bad clip from a
  finished auto video, record it with `reject` and make a new run.

## 11. Troubleshooting and recovery

| Message / situation | Cause | What to do |
|---|---|---|
| `PIXABAY_API_KEY is not set` (preflight) | no key in `.env` | add `PIXABAY_API_KEY=` to `.env`, or use `STOCK_MODE = "off"` |
| `the stock library is locked (…)` | another M2 job or run is writing | wait; for a crashed job see `LibraryLockedError` in [stock_video_workflow.md](stock_video_workflow.md) |
| `the stock library folder is not writable` | permissions / path | fix access to `assets/stock_videos/` |
| registry error in preflight | `visual_rejections.json` is invalid | restore the file from Git or a backup; never delete it to get past the check |
| FFmpeg problem in preflight | not installed / wrong path | install FFmpeg or fix `FFMPEG_PATH` |
| run stopped at `S2 Stock Search (M4)` | Pixabay error (rate limit, network, key) | fix the cause, then `continue_stock_run.py RUN` |
| `Stock selection could not be completed (…); every shot uses its AI image` | S3/S4 failed as a whole | the video is image-only; read `selection_error` in the report |
| `… clip N failed — the shot uses its AI image (U1)` | download/validation failed | nothing to do; not retried |
| a clip looks wrong in the video | tag-based checks cannot see the picture | `reject RUN SHOT_ID --reason "…"`; make a new run for a clean video |
| continue: `run_info.json says the run is still running (no end time)…` | process was killed | confirm it is gone, add `--confirm-stopped` |
| continue: `another continuation holds .continuation.lock` | a continuation is running | wait; a live lock is never taken over |
| continue: `…: no manifest record points to this file (orphan) (D5: stopping; the file is not touched)` | an image/WAV without a manifest record (e.g. killed mid-write) | decide yourself (the tool never moves or deletes it): e.g. move the named file out of the run folder, then run again; a missing image or WAV is then generated again (a paid call for images) |
| continue: `image provider/model changed since the run` / `TTS provider/model changed` | `main.py` settings differ from the run's | restore the run's settings, or start a new run |
| continue: `… is not valid …; Pipelines 1-6 cannot be continued without new text-model calls: start a new run` | a P1–P6 JSON is missing or broken | start a new run |
| continue: `storyboard_hash mismatch` | storyboard edited after P9/S1 | start a new run |
| continue: `clip N was chosen and recorded, but the rules now give …` / `has a recorded rejection` | registry or rules changed since the choice (D3) | start a new run |
| continue: `run_info.json says the run is completed, but … would run again` | completed outputs are missing or changed | restore them; nothing is regenerated over a completed run |
| continue: `Nothing to do: the run is already complete` | | none (exit 0) |

## 12. Tests (offline)

```powershell
$env:PYTHONIOENCODING="utf-8"; foreach ($t in "stock_shot_classifier","stock_review_advisory","stock_auto_selection","main_stock_mode","continue_stock_run") { .venv\Scripts\python.exe -m "tests.test_${t}_offline" | Select-Object -Last 1 }
```

M4-A 62 · M4-B 78 · M4-C 120 · `main.py` harness 35 · M4-D 70 checks. Network access
is blocked and paid clients are faked; the last two make real local FFmpeg renders and
take a few minutes.
