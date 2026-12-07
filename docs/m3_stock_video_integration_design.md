# M3 — Stock video integration: architecture and design (M3-A)

Status: **M3-A approved 2026-12-04 with D1–D9 as recommended.** M3-B (asset
manifest + stock mapping, `pipelines/stock_video_integration.py`) approved. M3-C
(P10 rendering, `assemble_video(..., stock_selection=...)`) approved. M3-D (offline
rendering tool `tools/render_stock_video.py`, `main.py` fail-fast, usage docs in
section 14) accepted. **M3-E trial (2026-12-04): technically validated, awaiting
visual acceptance; stock-footage discovery paused; M3 not frozen** (see 14.9). D1 was revised in M3-D
(Option 1): stock rendering is only done by the offline tool on a completed run;
`main.py` stays image-only. Section 13's stage names B1/B2/B3/B4 correspond to
M3-B (planning module), M3-C (P10), M3-D (tool/settings/docs), trial (M3-E).

Goal: a final video may mix P7 generated images and M2-approved Pixabay clips,
assembled by P10 with the same timing, narration, subtitles and QC.

---

## 1. Current P6–P10 architecture (as implemented)

| Stage | Module | Writes (in `output/<run>/`) | Facts that matter for M3 |
|---|---|---|---|
| P6 Storyboard | `pipelines/storyboard_generation.py` | `06_storyboard.json` | `assemble_storyboard` sets `shot_id = f"SHOT_{i:03d}"` by **position** (line 195); schema pattern `^SHOT_\d{3}$`. IDs are unique inside one storyboard but **every storyboard reuses SHOT_001…**. Target 6–12 s per shot (max 13 s accepted), as an *estimate*. Phase 1 fields: `key_concept`, `must_show`, `must_avoid`, `focus_points`, `animation`, `beats`. |
| P7 Images | `pipelines/image_generation.py` | `images/SHOT_###.jpg`, `manifest.json` | `manifest.json["shots"][shot_id] = {file: "images/SHOT_###.jpg", prompt, width, height (1376×768), status, crop_16x9, …}`. Paid ($0.0336/image). `validate_run` checks every requested shot has a valid image. |
| P8 Audio | `pipelines/audio_generation.py` | `audio/SHOT_###.wav`, `audio_manifest.json` | One WAV per shot (Gemini TTS, 24 kHz, 16-bit mono). `measured_duration_seconds` is the real shot length. `narration_hash` detects stale audio. |
| P9 Sync | `pipelines/shot_synchronization.py` | `sync_manifest.json` | Joins image + audio + camera by `shot_id` (never position). `duration_seconds` = measured audio (ms precision); shots are contiguous. **`sync_problems` requires a valid P7 image for every shot** (`validate_run`) and a non-stale prompt. Fields per shot: `shot_id, scene_number, image_path, audio_path, audio_duration_seconds, camera_move, transition, start/end_time_seconds, duration_seconds`; header has `storyboard_hash` (16 hex). |
| P10 Assembly | `pipelines/video_assembly.py`, `pipelines/video_qc.py` | `final_video.mp4`, `clips/`, `qc_report.json`, `subtitles.json`, `assembly_log.txt` | See §2. |
| Phase 1 | inside `video_assembly.py` (`animation_keyframes`, `animation_expressions`, `sentence_start_frames`) | — | Eased zoompan on the still image, focus points, sentence beats snapped to WAV pauses. |
| Phase 2A | `pipelines/environment_effects.py` | `effects_plan.json` | Keyword rules over the shot's English text pick ≤ 2 effects (fog, dust, rain, snow, light_flicker, lightning); `effects_graph(effects, inp, w, h, fps, frames)` works on **any** 1280×720 stream label. Existing plan file is used as is. Failure → shot re-rendered without effects (warning). |
| Subtitles | `pipelines/subtitles.py` | `subtitles.json` | Built from `narration_segment` + sync windows + WAV pauses; burned in by the `ass` filter **after** the join, in the final encode. Independent of what the picture is. |
| Orchestration | `main.py` (steps 9–10), `tools/resume_run.py` | `run_info.json` | `ASSEMBLE_VIDEO = True`, `ENVIRONMENT_EFFECTS = True`; P10 called as `assemble_video(storyboard, guide, requirements, out_dir, environment_effects=…)`. |
| M1/M2 | `stock_video_*.py`, `tools/stock_videos.py` | `output/stock-selection-*/`, `assets/stock_videos/` | `selection.json` (v1) per job; `candidates.json` stores, per shot, a **snapshot** of the shot fields used (`visual_description, key_concept, must_show, must_avoid, estimated_duration_seconds`) and the storyboard's relative path. Library: `library.json` v1, read-only helpers `load_library`, `get_entry`, `verify_entry` (size + SHA-256, no writes). |

A run folder today (`output/run-20261202-210519`):
`01…06 *.json, images/, manifest.json, audio/, audio_manifest.json, sync_manifest.json, effects_plan.json, clips/, subtitles.json, qc_report.json, assembly_log.txt, final_video.mp4, run_info.json, run_console.txt`.

## 2. Current visual asset flow in P10

```
sync_manifest.json ──► assembly_problems()
   (P9, must equal a fresh synchronize(write=False) rebuild, same storyboard_hash)
        │  plan_assembly(): per shot  image_path → image_info → crop_16x9
        │                  frames from boundary_frames() (cumulative end times, rounded once)
        │                  render_frames = frames + 15 if the shot crossfades/fades out
        │                  Phase 1 animation + beats; Phase 2A effects from effects_plan.json
        ▼
 clip_command(shot)   still image → crop → 2× lanczos scale (out_range=tv) → zoompan → [effects]
                      → yuv420p, exactly render_frames @ 30 fps, -an (silent)      [one per shot]
        ▼
 final_command()      every clip: fps=30, yuv420p, setsar=1, settb=AVTB → concat / xfade at
                      exact boundary offsets → ass subtitles → libx264 CRF 20
                      audio = ONLY the narration WAVs (inputs n…2n-1) concat → 48 kHz → apad
        ▼
 run_qc()             H.264/AAC, 1280×720, SAR 1:1, 30 fps, yuv420p, decoded frames == plan,
                      video ≥ narration (≤ 1 frame longer), audio/video within 0.05 s
        ▼
 publish (atomic)     clips/, final_video.mp4, subtitles.json, qc_report.json
```

Key consequences:
- The only per-shot visual input is `image_path`; everything else (timing,
  transitions, subtitles, audio) is independent of the picture.
- Clip audio is already discarded twice (`-an` on clips; final encode maps only
  narration inputs). A stock clip's own audio therefore **cannot** reach the output
  if it follows the same pattern.
- P10 refuses to run unless P9 would rebuild the identical sync manifest, so P10
  inherits P9's "valid image for every shot" rule.

## 3. Proposed M3 architecture

```
 M2 (frozen)                         M3 (new)                                   P10 (opt-in change)
 output/stock-selection-X/  ──►  pipelines/stock_video_integration.py  ──►  assemble_video(..., stock_selection=X)
   candidates.json                build_visual_plan(run_dir, storyboard,       stock shots: stock_clip_command()
   approvals.json                   sync, selection_dir, library_dir)          image shots: clip_command() (unchanged)
   selection.json                 read-only; returns per-shot decisions        final_command(), subtitles, QC unchanged
 assets/stock_videos/library.json  → written by P10 as output/<run>/visual_assets.json
```

**`pipelines/stock_video_integration.py`** (new, pure + read-only):
1. Load `selection.json`, `candidates.json`, `approvals.json` of one M2 job using
   M2's own read-only validators (`stock_video_review.load_candidates`,
   `load_approvals`/`validate_approvals`) — M2 stays the only source of decisions.
2. Bind the job to *this* run: the job's `storyboard` must be
   `output/<run>/06_storyboard.json`, and each selected shot's snapshot in
   `candidates.json` must equal the run storyboard's current fields for that
   `shot_id` (catches an edited/regenerated storyboard; IDs are positional).
3. For each sync shot, in storyboard order, decide `stock_video` or
   `generated_image` (rules §5), verifying the library entry read-only
   (`load_library`, `get_entry`, `verify_entry`) and the file's probe facts.
4. Return the visual plan (§4). No downloads, no approvals, no writes to M2 files
   or the library; it never calls `fetch_clip`/`download_clip`.

**P10** gets one new optional argument (default off). Off → today's code path,
byte-for-byte the same commands. On → `assembly_problems` calls
`build_visual_plan`, stock shots get `stock_clip_command`, and the visual plan is
published as `visual_assets.json` with the other outputs.

P9 is **not** changed: every shot still needs its P7 image, which is exactly the
fallback M3 requires.

## 4. Proposed manifest: `output/<run>/visual_assets.json` (new file, v1)

Written by P10 only on a successful publish (same atomic `.tmp` + `os.replace`
pattern as `qc_report.json`); never edited by hand and never read back as an
input (it is rebuilt every render, like the plan).

```json
{
  "schema": "visual_assets", "version": 1,
  "created_at": "2026-12-05T10:00:00+00:00",
  "storyboard": "output/run-X/06_storyboard.json",
  "storyboard_hash": "261b9b423eda47b8",
  "stock_selection": {
    "job_id": "stock-selection-20261205-093000",
    "selection_sha256": "…", "approvals_sha256": "…", "candidates_sha256": "…"
  },
  "library_dir": "assets/stock_videos",
  "summary": {"stock_video": 2, "generated_image": 6, "fallback_to_image": 1},
  "shots": [
    {
      "shot_id": "SHOT_003",
      "visual": "stock_video",
      "reason": "approved_stock_clip",
      "required_seconds": 7.9, "required_frames": 237,
      "image_path": "images/SHOT_003.jpg",
      "stock": {
        "pixabay_id": 974, "library_key": "pixabay:974:1280x720",
        "local_path": "assets/stock_videos/pixabay/974_1280x720.mp4",
        "sha256": "eb29…", "width": 1280, "height": 720, "fps": 25.0,
        "source_seconds": 14.165, "start_seconds": 0.0,
        "duration_policy": "trim", "hold_seconds": 0.0, "audio": "discarded",
        "page_url": "https://pixabay.com/videos/id-974/",
        "contributor": "DistillVideos", "license": "Pixabay Content License"
      },
      "effects": [], "warnings": []
    },
    {
      "shot_id": "SHOT_004", "visual": "generated_image",
      "reason": "fallback: SHA-256 differs from the library record",
      "image_path": "images/SHOT_004.jpg", "stock": null,
      "fallback": {"from": "stock_video", "pixabay_id": 22, "code": "sha256_mismatch"},
      "warnings": ["SHOT_004: approved stock clip unusable (SHA-256 mismatch); generated image used"]
    }
  ]
}
```

`reason` codes: `approved_stock_clip`, `no_stock_selection` (feature off or shot
not in the job), `stock_status_<status>` (M2 status `rejected`, `not_approved`,
`no_suitable_clip`, `failed`, …), and `fallback: <code>` with code in
`library_entry_missing, file_missing, size_mismatch, sha256_mismatch,
status_not_ok, below_720p, unsupported_codec, too_short, render_failed`.
All paths are project- or run-relative. No URLs with query strings, no keys.

## 5. Stock-versus-generated-image selection rules

Evaluated per `shot_id` from `sync_manifest.json`, deterministic, first match wins:

| # | Condition | Result |
|---|---|---|
| 1 | Feature off / no job given | `generated_image` (`no_stock_selection`) — today's behaviour |
| 2 | Shot not in the job's `selection.json`, or its status ≠ `selected` | `generated_image` (`stock_status_…`) |
| 3 | Selected clip ≠ the clip **approved for this same shot** in `approvals.json` | **stop** (job inconsistent; never "pick another") |
| 4 | Library entry missing / status ≠ ok / file missing / size or SHA-256 mismatch | `generated_image` with `fallback` (P7 image of the same shot) |
| 5 | Clip below 1280×720, not decodable by the installed FFmpeg, or too short (§7) | `generated_image` with `fallback` |
| 6 | Otherwise | `stock_video` |

Invariants:
- A clip is only ever used for the `shot_id` it was approved for; lookups are by
  `shot_id` only, never by position, never "nearest" or "similar" clip.
- The fallback is always the **same shot's** P7 image. P9 already guarantees it
  exists and is valid; if it does not, P9/P10 stop before rendering ("missing both
  assets" is therefore reported as P9's existing image error plus the stock reason).
- M3 never searches, approves, downloads, re-validates-and-moves, or edits M2 files.

Job-level problems (stop P10, nothing rendered, previous video untouched):
selection/approvals/candidates missing or invalid, job not made from this run's
storyboard, shot snapshot differs from the run storyboard, library manifest
unreadable. Rationale: the user explicitly asked for stock footage; silently
rendering an all-image video would hide the problem (see decision D4).

## 6. P10 integration strategy

New pure function `stock_clip_command(shot, clip_path, out_path)`:

```
ffmpeg -hide_banner -y -ss 0 -i <library mp4>
  -filter_complex "[0:v]scale=1280:720:force_original_aspect_ratio=increase:flags=lanczos:out_range=tv,
                   crop=1280:720,fps=30,tpad=stop_mode=clone:stop_duration=<hold>,
                   format=yuv420p,setsar=1[cam]; <Phase 2A lines if allowed>; [..]format=yuv420p,setsar=1[clip]"
  -map "[clip]" -frames:v <render_frames> -r 30 -c:v libx264 -preset veryfast -crf 12
  -pix_fmt yuv420p -an <clips/SHOT_###.mp4>
```

- Same output contract as `clip_command`: exactly `render_frames` frames, 1280×720,
  30 fps, yuv420p, SAR 1:1, silent. `final_command`, `run_qc`, subtitles and
  transitions need **no** change because they only see these clips.
- Scale to *cover* 1280×720 then centre-crop: 16:9 sources are only rescaled;
  other landscape ratios lose edges, never get black bars. No upscaling below
  720p (rule 5 → fallback).
- No zoompan, no Phase 1 animation, no new camera moves for stock shots; the
  storyboard's `camera_move`/`animation` are ignored for them and recorded as such.
- Image shots: `clip_command` unchanged (Phase 1, crop, zoompan, effects).
- Plan fields for stock shots: `visual: "stock_video"`, `stock: {...}`; `image`,
  `image_size`, `crop` stay filled (needed for render-time fallback).
- Render-time failure of a stock clip → re-render the same shot from its image
  with `clip_command` (same pattern as the Phase 2A fallback), warning in the log,
  `qc_report.json` and `visual_assets.json` (decision D5).
- `qc_report.json` gains a `stock_video` block (job, shots, fallbacks, credits)
  and extra pre-checks/manual-review lines **only when the feature is on**; with
  it off the report is unchanged.

## 7. Duration, frame rate, audio and transitions

Source of truth stays P9 (measured narration). For each shot P10 already
computes `frames` and `render_frames` (+15 frames when it fades out). The stock
clip must cover `required_seconds = render_frames / 30`.

| Case | Policy (proposed) |
|---|---|
| Clip ≥ required | use from `start_seconds = 0` and cut at `render_frames` (`-frames:v`). |
| Clip shorter by ≤ 1.0 s | hold the last frame (`tpad=stop_mode=clone`) for the shortfall; `duration_policy: "hold_last_frame"`, warning. |
| Clip shorter by > 1.0 s | rule 5 → generated image (`too_short`). Never loop, never slow down (D2). |
| Exactly equal | nothing special (frame count still enforced). |
| Frame rate ≠ 30 | `fps=30` filter (drops/duplicates frames, no interpolation). 25→30 repeats 1 frame in 5; acceptable, flagged for manual review. |
| Stock audio | always discarded (`-an` on the clip; final mix maps only narration). Tested by comparing the final audio of a mixed render with the image-only render of the same run (identical decoded samples). |
| Narration timing | unchanged: boundaries, xfade offsets, apad and QC all come from `sync_manifest.json`; a stock shot occupies exactly the same frames an image shot would. |
| Transitions | unchanged `cut`/`crossfade`/`fade` between any two clip types; all clips are normalised (fps, yuv420p, SAR, AVTB) before `xfade`. |

Why ≤ 1.0 s: M2 already requires clips ≥ the storyboard *estimate* + 1 s, but P9
uses the *measured* narration, which can be longer than the estimate (e.g. a 3.7 s
estimate measured 4.16 s), plus 0.5 s for an outgoing crossfade.

## 8. Subtitles and environmental effects

- **Subtitles:** no change. They are timed from the sync manifest and WAVs and
  burned in on the joined video, so they appear identically over stock clips.
  Risk: stock footage may contain its own on-screen text near the caption area —
  covered by manual review (new item, only when stock is used).
- **Phase 2A:** technically compatible (`effects_graph` takes any 1280×720 stream).
  Proposed default: **no effects on stock shots** (real footage already has its
  own weather/light; keyword-chosen fog or rain over a real sunny clip looks
  wrong). `effects_plan.json` is still created/used unchanged; for stock shots its
  entries are skipped and recorded as `effects_skipped_for_stock`. Decision D3.
- **Phase 1:** applies to image shots only (unchanged).

## 9. Fallback and error handling

| Situation | Behaviour |
|---|---|
| Feature on, `selection.json` missing | stop P10: "stock selection job has no selection.json: run `stock_videos.py download` first" |
| Invalid selection / approvals / candidates (schema, JSON, job ID, tampered, outdated hash) | stop P10 with the M2 validator's message |
| Job made from another storyboard, or shot snapshot changed | stop P10 ("selection was made for a different storyboard") |
| Selected clip ≠ approved clip for that shot | stop P10 (never substitutes) |
| Library manifest unreadable / corrupt | stop P10 (library never repaired by M3) |
| Library entry missing for a selected clip | fallback to the shot's image (`library_entry_missing`) |
| Local MP4 missing | fallback (`file_missing`) |
| Size / SHA-256 mismatch | fallback (`sha256_mismatch` / `size_mismatch`); the file is **not** moved (M3 never writes to the library) |
| Corrupted video / unsupported codec | probe + 1-second test decode during planning → fallback (`unsupported_codec`) |
| FFmpeg fails rendering the stock clip | re-render from the shot's image (`render_failed`), warning |
| Stock clip too short | ≤ 1.0 s: hold last frame; > 1.0 s: fallback (`too_short`) |
| Image of a fallback shot also invalid | P9's existing check stops the run before rendering ("missing both") |
| QC fails | unchanged: nothing published, previous video kept |

Every fallback is per shot, deterministic (same inputs → same decision), logged,
and listed in `visual_assets.json` and `qc_report.json`. A strict mode that turns
fallbacks into errors is decision D4.

## 10. Offline testing strategy

All local: clips generated with FFmpeg `lavfi` (`testsrc2` / `smptebars` + `sine`
audio), fake run folders as in `tests/test_video_assembly_offline.py`
(`synced_run`), fake M2 jobs built with S6 functions and a fake search (as in
`tests/test_stock_video_review_offline.py`), temporary library folders. Any real
network call fails the test (patched `requests.Session.request`).

`tests/test_stock_video_integration_offline.py` (pure planning):
- correct shot→clip mapping by ID; two shots, swapped clips refused; clip from
  another job/storyboard refused; shot snapshot change refused
- rules §5 in order; not_approved / rejected / no_suitable_clip → image
- missing selection, invalid JSON, tampered approvals, outdated candidates → stop
- library entry missing, file missing, size/SHA mismatch, status failed → fallback
- below 720p, undecodable file (random bytes renamed .mp4), wrong codec → fallback
- duration: longer, equal, short by 0.4 s (hold), short by 1.5 s (fallback),
  crossfade adds 15 frames
- no writes: SHA-256 of every M2 job file and the library before/after
- no key/URL query in `visual_assets.json`

`tests/test_video_assembly_stock_offline.py` (P10, real local FFmpeg, ~3–4 short shots):
- **image-only regression:** feature off → `dry_run` commands and plan identical to
  today (byte-for-byte), existing 46 P10 checks unchanged
- feature on with no stock shots → same clip commands as image-only
- mixed render: 1080p 25 fps clip + 720p clip + images; QC passes (1280×720, 30 fps,
  frame count, durations)
- stock audio removed: decoded final audio identical to the image-only render
- narration sync: boundaries/xfade offsets identical in both plans
- subtitles: same `subtitles.json` and `ass` filter present in both
- effects: image shot keeps its effects, stock shot skipped (per D3)
- render-time FFmpeg failure on the stock clip → image fallback, warning, QC passes
- transitions cut/crossfade/fade between stock↔image
- `visual_assets.json` structure, relative paths; nothing published on failure

Regression: all existing suites (M1, S1–S6, P6–P10 offline, Phase 1, Phase 2A,
subtitles) must pass unchanged.

## 11. Files to change during implementation

| File | Change |
|---|---|
| `pipelines/stock_video_integration.py` | **new** (selection binding, rules, library verification, visual plan) |
| `pipelines/video_assembly.py` (P10) | opt-in argument; plan fields; `stock_clip_command`; stock branch in the clip loop with image fallback; publish `visual_assets.json`; report block. Image path untouched. |
| `main.py` | config `STOCK_VIDEO_SELECTION = None` (job folder) passed to `assemble_video`; off by default |
| `tests/test_stock_video_integration_offline.py` | **new** |
| `tests/test_video_assembly_stock_offline.py` | **new** |
| `docs/stock_video_workflow.md` / new M3 doc section, `docs/v2_improvements.md` | documentation |

Not changed: P1–P9, `image_generation.py`, `audio_generation.py`,
`shot_synchronization.py`, `subtitles.py`, `environment_effects.py`,
`video_qc.py` (pre-checks are passed in, as today), M1, M2 code and tests,
existing tests, existing runs, the library. `tools/resume_run.py` stays as is
(optional later: same config flag).

## 12. Risks and unresolved decisions

Risks:
1. **No image savings:** P9 needs a P7 image for every shot, so stock shots still
   cost one generated image each (~$0.034). Skipping P7 for stock shots needs a P9
   change (frozen) — possible later milestone.
2. **Positional shot IDs:** a selection is only valid for the exact storyboard
   file and shot content it was made from; re-running P6 invalidates it (by design).
   The existing M2 live-trial job (`stock-selection-20261204-064208`) was made from
   `model_comparison/earthquake_test/06_storyboard.json`, so it **cannot** be used
   for any run — an M3 trial needs a new M2 selection on a run storyboard.
3. **Duration shortfall:** M2 filtered on the storyboard estimate; measured
   narration may be longer → more holds/fallbacks than expected.
4. **Visual consistency:** real footage next to stylised CGI images; content may
   not show the exact concept (manual review).
5. **Frame-rate judder** (25→30 duplication), colour differences (HDR/10-bit
   sources are converted to 8-bit BT.709 yuv420p without tone mapping; flagged).
6. **On-screen text/watermarks in stock** competing with subtitles (manual review).
7. **Overwriting outputs:** P10 replaces `final_video.mp4` in the run folder. *(M3-D:
   the offline tool first copies the existing outputs to a verified backup folder;
   see section 14.)*
8. **Render time/disk:** decoding 1080p sources is heavier than stills (minor).

Decisions requiring approval:
- **D1** Where P10 learns the job: `main.py` setting `STOCK_VIDEO_SELECTION` (job
  folder) passed to `assemble_video` *(recommended)*, vs. a pointer file in the run.
  **Revised in M3-D (approved Option 1):** `main.py` always creates a new run, and an
  M2 job can only be made from an existing run's storyboard, so the setting could
  never match. The job is given to the offline tool `tools/render_stock_video.py`
  instead; `STOCK_VIDEO_SELECTION` stays `None` and any other value stops `main.py`
  at startup (section 14).
- **D2** Short clips: hold last frame up to 1.0 s, otherwise image *(recommended)*;
  alternatives: never hold (strict), or slow-motion up to 1.25×.
- **D3** Phase 2A on stock shots: off *(recommended)* vs. apply the plan as for images.
- **D4** Asset-level failures: per-shot fallback to the same shot's image with
  warnings *(recommended)*; job-level failures stop P10. Alternative: strict mode
  that stops on any stock problem.
- **D5** Render-time FFmpeg failure of a stock clip: fall back to the image
  *(recommended, mirrors Phase 2A)* vs. stop.
- **D6** Clip start: always from 0 s *(recommended for V1)* vs. a per-shot start
  offset (would need a new field outside the frozen M2 schemas).
- **D7** Credits: record contributor/page in `visual_assets.json` and
  `qc_report.json` only *(recommended)* vs. also burning an end credit.
- **D8** Minimum resolution: refuse below 1280×720 (fallback) *(recommended)* vs.
  allow upscaling with a warning.
- **D9** Trial: a new run (or a copy of a run in a new folder) + one new M2
  selection (1 live search, manual approval, 1 download) + local render, under a
  separate approval.

## 13. Implementation stages

| Stage | Scope | Live calls |
|---|---|---|
| M3-B1 | `stock_video_integration.py` + its offline tests (planning only, read-only) | none |
| M3-B2 | P10 opt-in stock path, `stock_clip_command`, fallback, `visual_assets.json`, report; offline render tests + image-only regression | none |
| M3-B3 | `main.py` setting, docs (workflow + troubleshooting), roadmap | none |
| M3-B4 | One controlled trial on a new run/copy (per D9), manual review of the video | separate approval |

Each stage stops for review before the next.

---

## 14. How to use stock clips (M3-D, offline tool)

This section is the **manual** route: `main.py` makes the video image-only
(`STOCK_MODE = "off"`, the default), and M2-approved stock clips are added
**afterwards** to the completed run with `tools/render_stock_video.py`, which runs
Pipeline 10 only.

> Since M4 (2026-12-05), `main.py` can also choose and render stock clips itself with
> `STOCK_MODE = "auto"` (no manual approval). That route, its reports and its
> continuation tool are described in [stock_auto_mode.md](stock_auto_mode.md).
> `STOCK_VIDEO_SELECTION` remains a separate guard and must stay `None` in both modes.
> Running `render_stock_video.py` on an auto run does not update its
> `stock_auto_report.json` (see stock_auto_mode.md section 9).

### 14.1 Workflow

1. Make the video as usual: `.venv\Scripts\python.exe main.py` → `output\run-<time>\`
   with a QC-passed `final_video.mp4` (or finish a run with `tools\resume_run.py`).
2. Select stock clips **from that run's storyboard** (M2, `docs/stock_video_workflow.md`;
   this step searches and downloads from Pixabay: free, needs `PIXABAY_API_KEY`):
   ```
   .venv\Scripts\python.exe tools\stock_videos.py select output\run-20261205-101500\06_storyboard.json --shots SHOT_001,SHOT_004
   .venv\Scripts\python.exe tools\stock_videos.py review output\stock-selection-20261205-111500 --approve SHOT_001:974
   .venv\Scripts\python.exe tools\stock_videos.py download output\stock-selection-20261205-111500
   ```
3. Render the run again with the approved clips (offline, no API calls):
   ```
   .venv\Scripts\python.exe tools\render_stock_video.py output\run-20261205-101500 output\stock-selection-20261205-111500
   ```
   Exit code 0 = rendered and QC passed · 1 = rendering failed, previous video kept ·
   2 = refused, nothing written. `--help` prints the usage.

Setting `STOCK_VIDEO_SELECTION` in `main.py` to anything but `None` stops `main.py`
immediately (before any folder is made or any API is called) with a message pointing
to this tool. `tools/resume_run.py` is image-only and has no stock option.

### 14.2 Which run and job belong together

A job belongs to exactly one run: the one whose `06_storyboard.json` was given to
`stock_videos.py select`. Check `output\stock-selection-<time>\candidates.json` (or
`selection.json`): its `"storyboard"` value, e.g.
`"output/run-20261205-101500/06_storyboard.json"`, must name the run folder you pass.
Shot IDs (`SHOT_001` …) are positions and repeat in every run, so a job made from
another run (or from a `model_comparison/` storyboard) is refused even if the IDs
match. The job also records each selected shot's content (`must_show`, `must_avoid`,
`key_concept`, `visual_description`, estimated duration); if the storyboard changed
since, the job is refused. The job must be downloaded (`selection.json` present,
made from the current approvals).

### 14.3 What the tool checks first (exit 2, nothing written)

- the run folder is inside `output/` and complete: `01_video_requirements.json`,
  `05_visual_style_guide.json`, `06_storyboard.json`, `manifest.json`,
  `audio_manifest.json`, `sync_manifest.json`, `final_video.mp4`, and a
  `qc_report.json` with `"passed": true`;
- P9: `sync_manifest.json` matches the storyboard hash and equals a fresh Pipeline 9
  rebuild (all images and narration WAVs present and valid);
- the M2 job (M3-B): made for this run's storyboard, shots unchanged, approvals
  current; each selected clip is the one approved **for that same shot** (never
  substituted); library record, file, size and SHA-256 verified; FFmpeg can decode it;
- at least one shot can actually use a stock clip;
- FFmpeg filters and disk space (as in normal P10).

It prints the per-shot plan before rendering, e.g.
`SHOT_001: stock_video     stock 974 (trim)` and
`SHOT_002: generated_image not_in_stock_selection` (shot not in the job).

### 14.4 Selection, fallback, duration, audio, subtitles, effects

- **Selection:** per shot ID; a shot uses stock only if its approved clip passes every
  check. Shots without an approved clip use their P7 image.
- **Fallback (per shot, video still made):** `library_entry_missing`, `status_not_ok`,
  `file_missing`, `size_mismatch`, `sha256_mismatch`, `below_720p`,
  `unsupported_codec`, `too_short` (planned) and `render_failed` (FFmpeg failed on the
  clip; the shot is rendered from its image with its normal camera move and effects).
  If the image also fails, P10 stops and publishes nothing.
- **Duration:** the clip is cut to the shot's exact frame count (narration timing from
  P9, plus the 0.5 s transition overlap); if it is up to 1.0 s short its last frame is
  held; shorter clips use the image (`too_short`). Never looped or slowed. Scaled and
  cropped to 1280x720, converted to 30 fps.
- **Audio:** the clip's own audio is never used; the video has only the Hindi
  narration (identical to the image-only render).
- **Subtitles, transitions, QC:** unchanged; subtitles are burned in over stock shots too.
- **Phase 2A effects:** used as in the original render (`qc_report.json`
  `environment_effects.enabled`), on image shots only; stock shots get no camera move
  and no effects (D3).

### 14.5 Backups and overwrite protection

Before rendering, the current `final_video.mp4`, `qc_report.json`, `subtitles.json`,
`assembly_log.txt`, `clips/` and (if any) `visual_assets.json` are copied to
`output\run-…\backups\before-stock-render-<UTC time>\` (a new folder every time, never
reused). Each copy is checked by SHA-256 and listed in `backup.json`
(`"was_stock_render"` says whether the saved video already had stock clips).
P10 renders into a work folder and replaces `final_video.mp4` only after QC passes,
so a failed render leaves the previous video in place (and in the backup). An older
`visual_assets.json` is kept as `visual_assets-<time>.json`. The run's images, audio
and manifests, the M2 job and the library are hashed before and after and reported
unchanged. To go back to the image-only video, copy `final_video.mp4` (and the other
files) from the backup folder into the run folder.

### 14.6 Where the results are

- `output\run-…\final_video.mp4` – the video with stock clips;
- `output\run-…\visual_assets.json` – per shot: planned vs rendered visual, fallback
  reason, and for stock shots the library key, Pixabay ID, page URL, contributor
  and duration policy (use it for credits);
- `qc_report.json` – `stock_video` block, stock pre-checks, manual-review lines;
- library details: `assets\stock_videos\library.json`.

### 14.7 No paid API calls

The tool makes no network request and calls no text, image or TTS model: it reads the
run, the M2 job and the library, and runs local FFmpeg. Pipelines 1–9 are never
re-run; no images or audio are generated. (Only step 2 above, M2, contacts Pixabay.)

### 14.8 Common errors and recovery

| Message (abridged) | Cause | What to do |
|---|---|---|
| `run folder must be inside the project's output/ folder` | wrong path | pass `output\run-…` |
| `… is not a completed run (missing [...])` | run unfinished | finish it with `main.py` / `tools\resume_run.py` |
| `does not show a QC-passed video` | last P10 render failed QC | re-render image-only (`resume_run.py`) first |
| `was made for storyboard '…', not this run's '…'` | job from another run | make a new M2 job from this run's `06_storyboard.json` |
| `SHOT_… changed in the storyboard after the stock selection was made` | storyboard edited | make a new M2 job |
| `stock selection job: …` | not a job folder, or nothing downloaded | check the second argument; run `stock_videos.py download` |
| `approvals changed after selection.json was written` | review after download | run `stock_videos.py download` again |
| `a clip is never substituted` | `selection.json` names another shot's clip | re-run `review`/`download`; never edit job files |
| `sync_manifest.json is stale or was edited: re-run Pipeline 9` / `storyboard_hash mismatch` | P9 manifest out of date | `tools\resume_run.py` (re-runs P9/P10 image-only) |
| `inputs: SHOT_…` | image or narration WAV missing/invalid | restore the file / resume the run |
| `no shot can use a stock clip` | every selected clip failed its checks (reasons listed) | repair the library (`stock_videos.py download` again) |
| `RENDER FAILED; the previous final_video.mp4 was not replaced` (exit 1) | FFmpeg/QC failure | see the message; the old video is still there and in `backups\` |
| plan shows `fallback: sha256_mismatch` / `file_missing` | library file changed or deleted | re-download through M2; the shot uses its image meanwhile |

Tests: `tests/test_render_stock_video_offline.py`.

### 14.9 M3-E trial result (2026-12-04) — technically validated, awaiting visual acceptance

Trial copy `output/run-20261202-210519-m3e-trial` of the completed run
`output/run-20261202-210519` ("How Earthquakes Happen", 8 shots, Phase 2A on; the
original run is unchanged). M2 job `output/stock-selection-20261204-114153`:
SHOT_006 → Pixabay 269147 (santorihan; 18,523,504 bytes, SHA-256 `07c0124c…791f`,
library key `pixabay:269147:1280x720`). Rendered with `tools/render_stock_video.py`:
P10 QC 25/25; 1280x720, 30 fps, 16:9, 61.37 s, 1841 frames, clean full decode;
narration bit-identical to the image-only render (no stock audio); `subtitles.json`
identical and captions burned in over the stock shot; the seven image shots'
clips byte-identical; SHOT_006→SHOT_007 crossfade over 15 frames; `visual_assets.json`
records planned/rendered for all 8 shots, no fallbacks; the image-only outputs are in
`backups/before-stock-render-20261204-114420/` (12 files, SHA-256 verified).

**Visual acceptance not passed:** SHOT_006 asks for a pebble striking still water with
circular ripples and no plants; clip 269147 shows rain on a stream with foliage.
Further footage searches found nothing suitable (SHOT_006 "stone splash water
ripples": job `stock-selection-20261204-115109`, three candidates rejected on preview
frames; SHOT_001 "cracked dry earth": job `stock-selection-20261204-115239`, no
candidate passed M2). Other trial jobs kept: `stock-selection-20261204-113931`
(SHOT_007, no candidates) and `-114012` (SHOT_008, cache-only, nothing approved).
Discovery is **paused**: no stock clip is forced into a video. Visual acceptance
resumes when a naturally suitable storyboard shot or footage candidate is available;
M3 is frozen as V1 only after that.
