# M4 — Stock video in normal video generation: design (revision 4, auto only)

Status:
- **M4-C approved and frozen 2026-12-05 (section 10)**, including the reporting fix
  in 10.5.
- **M4-D approved and frozen 2026-12-05 (section 11).**
- M4-E (documentation, 2026-12-07): user guide [stock_auto_mode.md](stock_auto_mode.md)
  and the project [README](../README.md). This file stays the design record.
  M4-F has not started; the first live trial needs your separate approval.
- Revision 4 (2026-12-04) approved, with D11, D12, U6 (seed 269147), U7 (normalise
  the fingerprint without weakening safety) and U8 (deferred to M4-F). Revision 3 replaced
  the manual-review design with a fully automatic mode, `STOCK_MODE = "off" | "auto"`.
  Revision 4 adds conservative automatic-suitability rules: must_show coverage, graded
  risk points and a visual-rejection registry (section 3.3, D11, D12). Rank is no longer
  treated as proof of suitability.
- M4-A (classifier) and M4-B (advisory checks) are done and frozen (sections 8 and 9);
  neither changes.
- Every stage after M4-C needs your approval.
- M3 stays unfrozen: M3-E visual acceptance is pending and stock discovery is paused.

Goal: a new `main.py` run can produce a hybrid video without anyone stepping in. It
uses automatically chosen Pixabay clips for a few clearly suitable shots and AI images
for the rest. The image-only workflow stays the default and stays byte-identical.

> **Main consequence of auto mode:** no person looks at a stock clip before it is
> published. Ranking and checks use tags and technical data only. A clip that is wrong
> on screen can reach the final video and `videos/<topic>/`. Section 7.1 has the details.

---

## 1. Current architecture (baseline `output/run-20261204-172815`, QC 22/22)

```
main.py (interactive topic prompt; new output/run-<time>/ each time)
 P1 requirements → P2 plan → P3 report (+Wikipedia) → P4 Hindi script → P5 style → P6 storyboard   [Gemini text]
 → P7 one image per shot [Gemini image, $0.0336 each] → P8 one Hindi WAV per shot [Gemini TTS]
 → P9 sync (measured narration; requires a valid image for every shot)
 → P10 local FFmpeg: clips, transitions, Phase 2A effects, narration-only audio, burned-in subtitles, QC
```

- **M1/M2 (frozen):** Pixabay search (24 h cache), query building and ranking,
  approvals, S4/S5 download and validation, and the shared library (SHA-256).
- **M3 (A–D accepted):**
  - M3-B binds an M2 job to the run's storyboard.
  - M3-C adds the P10 `stock_selection` path.
  - M3-D adds the offline tool `tools/render_stock_video.py` and the `main.py`
    fail-fast check `STOCK_VIDEO_SELECTION = None`.
- **M4-A:** `stock_shot_classifier.py`.
- **M4-B:** `stock_review_advisory.py`.
- **`tools/resume_run.py`:** resumes from P8 (P7 must be complete); image-only. Not for
  `STOCK_MODE = "auto"` runs: use `tools/continue_stock_run.py` (M4-D, section 11).

## 2. Decisions

| # | Decision | Status |
|---|---|---|
| D1 | Interactive console approval gate. | **WITHDRAWN** in revision 3: no gate, no manual approval, no waiting (D9) |
| D2 | Classify and search right after P6. | APPROVED, **refined**: classify and search after P6. Selection and download come after P9, because the hard duration check needs the *measured* narration. |
| D3 | At most min(3, 40% of shots) stock shots. | APPROVED, unchanged |
| D4 | One deterministic M2 search per eligible shot; no fallback searches. | APPROVED, unchanged |
| D5 | Local keyword rules; no P6 prompt/schema change; no extra Gemini calls. | APPROVED, unchanged |
| D6 | AI images for every shot (P9 needs them; they are the fallback). | APPROVED, unchanged |
| D7 | **Strict stop** on any Pixabay *search* error (missing key, quota, HTTP, network, unexpected). No retry, completed outputs kept, clear error, run_info `failed` at the stock-search stage. | APPROVED, unchanged |
| D8 | Option B: a separate `STOCK_MODE`; `STOCK_VIDEO_SELECTION` and its M3-D fail-fast unchanged; M3-D tests unchanged; `tools/render_stock_video.py` fully functional. | APPROVED, values now `"off" \| "auto"` (D9) |
| D9 | **Auto only.** `STOCK_MODE = "off"` (default, byte-identical image-only) or `"auto"`. Auto selects and downloads, in M2's rank order, the first candidate that meets every automatic criterion (section 3.3), with no manual approval. No review mode or interactive gate is built. | **NEW, decided 2026-12-04**, design awaiting approval |
| D10 | Only shots labelled `stock` are searched (`either` and `ai` keep their AI images). M2's own ranking and minimum relevance are unchanged. Hard validation failures, including exact must_avoid matches, always reject. A single advisory warning never rejects on its own. | **NEW, decided 2026-12-04** |
| D11 | **Conservative automatic suitability (revision 4).** Rank is not proof of visual fit. A candidate also needs must_show coverage (S1) and at most 1 risk point (S2), counted from partial and related must_avoid matches, people/text signals, M2 risk tags and registry history. Otherwise it is ineligible for automatic selection and the next ranked candidate is tried. If none qualifies, the shot keeps its AI image. | **NEW, proposed 2026-12-04** |
| D12 | **Visual-rejection registry (revision 4).** A clip visually rejected for a visual requirement is never chosen automatically for the same requirement (same Pixabay ID + requirement fingerprint). The same clip for another requirement adds 1 risk point. Rejections are recorded after the fact with a non-interactive command; seeded with 269147 (M3-E SHOT_006). | **NEW, proposed 2026-12-04** |
| U1 | A selected clip that fails to download or validate: that shot uses its AI image, with a logged reason; other shots continue; no retry. D7 search errors still stop the run. | APPROVED, unchanged |
| U2 | A stopped run can be continued without repeating completed stages or paid API calls. If P7 has not run, the originally planned P7–P10 may run. | APPROVED, unchanged (section 4.3) |

## 3. Automatic stock selection

### 3.1 Eligibility (after P6, local, no API)

1. **M4-A classifier (frozen).**
   - If `visual_style` is not photographic, every shot is `ai`.
   - Otherwise keyword rules label each shot `stock`, `either` or `ai`.
   - Output: `output/<run>/stock_plan.json`.
2. **Only `stock` shots qualify (D10).** The D3 cap is applied by score, in shot order.
3. **No `stock` shot, or a non-photographic style:** no search and no job folder. The
   report records this, and P10 is image-only.

### 3.2 Search (after P6; D4, D7)

- M2 `select_for_shots`, for the capped `stock` shots only:
  - storyboard = `output/<run>/06_storyboard.json`;
  - `max_searches` = number of shots (at most 3);
  - M2 query building, hard filters, scoring, `MIN_RELEVANCE` 15 and the 24 h cache
    are all unchanged;
  - no download.
- The result is a normal M2 job folder, `output/stock-selection-<time>/candidates.json`.
  It is outside the run folder because M2 refuses run folders.
- **D7 check:** the job's `status == "stopped_on_error"` or any shot with
  `search_error` stops the whole run. M2 stops its own job at the first error, and
  `SelectionJobError` and unexpected exceptions stop the run the same way.
  - The message is M1's redacted text, so it never contains the key or the full URL.
  - Nothing is retried.

### 3.3 Selection (after P9; local, no API) — revision 4

**Principle.** M2's rank order is kept: candidates are walked in that order, and no
score is changed. Rank is **not** treated as proof of visual suitability, since the M3-E
trial showed a top-ranked, technically valid clip (269147) can still be unsuitable. A
candidate is chosen automatically only if it passes **all** of the following. The first
candidate in M2's rank order that passes is chosen. If none passes, the shot keeps its
AI image.

**A. Hard validation (any failure rejects):**

| # | Check | Source |
|---|---|---|
| H1 | M2 hard filters and minimum relevance. Only candidates that passed are in `candidates[]`. | M2 (unchanged) |
| H2 | Long enough for the **measured** need: the P9 window plus 0.5 s transition overlap. An M4-B duration level `problem` (over 1 s short) or an unknown length rejects. | M4-B `duration_advice` |
| H3 | Downloadable rendition: valid id, MP4, at least 1280×720, a valid duration, and an https Pixabay CDN URL. | M2 `dl.plan_download` + `dl.check_url` (offline) |
| H4 | Size within `MAX_CLIP_BYTES` (60 MB) and the job total within `MAX_JOB_BYTES` (500 MB). | M2 limits |
| H5 | **No exact must_avoid match:** every word of a must_avoid phrase in the tags rejects. M2 already filters these out; checked again explicitly. | M2 `avoid_matches` via M4-B |

**B. Visual-rejection registry (rejects; D12):**

| # | Check |
|---|---|
| V1 | The clip has **not** been visually rejected for the same visual requirement (section 3.3.1). This is a hard exclusion, never overridden by score. |

**C. Automatic suitability (conservative; D11):**

| # | Check |
|---|---|
| S1 | **must_show coverage:** at least half of the shot's must_show items (rounded up) have at least one word matched in the candidate's tags (M2's `matched.must_show` stems). This guards against candidates that pass M2's relevance on key_concept or visual_description alone. |
| S2 | **Risk points ≤ 1**, using the table below. A single weak warning does not reject; combined or strong warnings do. |

Risk points, from the frozen M4-B findings plus the registry, computed locally:

| Signal | Points | Why |
|---|---|---|
| Partial must_avoid match (some words of a phrase in the tags) | 1 per phrase | Often harmless ("rock" vs "subterranean rocks"), but still a hint |
| Related-term match, one related tag, groups vegetation / animals / buildings / vehicles | 1 per phrase | A single related tag is weak evidence |
| Related-term match, two or more distinct related tags for the same phrase | 2 per phrase | Strong evidence (e.g. forest, moss, reeds vs "fish or plants") |
| Partial or related match in the **people** or **text** group | 2 per phrase | People (privacy, identifiable faces) and on-screen text, logos or watermarks (clash with subtitles, branding) are high-impact |
| M2 risk tags (people, faces, logo, brand…) | 2 | Same reason |
| Same clip visually rejected for a **different** requirement (registry) | 1 | It has failed a human check before |
| Borderline length or a last-frame hold (≤ 1 s) | 0 (recorded) | Technical, handled by M3-B; not a visual risk |

Effect: a candidate with exactly one weak signal is still eligible. Two weak signals,
any strong signal, any people or text signal, or M2 risk tags make it **ineligible for
automatic selection**. It is not hard-invalid, and the report shows it as
`ineligible_risk`. Points never change M2's ranking: the walk simply moves to the next
candidate.

**Applied to the saved M3-E jobs** (read-only calculation, 2026-12-04):

| Job / shot | Rank 1 | Rank 2 | Rank 3 | Auto result |
|---|---|---|---|---|
| 114153 SHOT_006 | 269147: V1 **visually rejected** (seed) | 293242: partial "rocks" = 1 point → eligible | 301821: 4 related vegetation tags = 2 points → ineligible | **293242** |
| 115109 SHOT_006 | 233867: no signals → eligible | 11066: eligible | 2305: partial "rock" = 1 | **233867** |
| 114012 SHOT_008 | 973: no signals, borderline length (0 points), must_show 2/3 | 974: 2/3 | 251083: 2/3 | **973** |

These examples show the limit honestly. The tag-based risk rules would **not** have
excluded 269147: it has only one weak signal and covers all three must_show items. Only
the registry (V1) excludes it. The clips now chosen in its place (293242, a sunset
beach; 233867) have **not** been visually checked, and they may be unsuitable too.
Automatic suitability reduces risk; it cannot establish visual fit.

SHOT_008 shows another weakness. Clip 973, a Hong Kong skyline chosen for "deep
underground fault rupture", passes S1 only because "traveling" stems to the tag
"travel" and "buildings" matches. In practice M4-A would never search this shot,
because that run's style is 3D animation, so every shot is `ai`. Still, S1 is a coarse
guard.

#### 3.3.1 Visual-rejection registry (D12)

- **File:** `assets/stock_review/visual_rejections.json`. It is new, versioned and
  owned by the M4 module. It lives outside `assets/stock_videos/`, so M2's
  `library.json` and its folder are never touched.
- **An entry holds:**
  - Pixabay ID;
  - the **requirement fingerprint**: the SHA-256 of the shot's normalised must_show,
    must_avoid, key_concept and visual_description (M2's snapshot fields without the
    duration estimate);
  - run, storyboard path and shot ID, for traceability;
  - reason;
  - date;
  - source, which is `manual` or `seed`.
- **Same requirement** means the same Pixabay ID with the same fingerprint, which gives
  V1 and a hard exclusion. The same ID with any other fingerprint gives 1 risk point.
  Shot IDs alone are not used, because they are positional (SHOT_001…) and repeat in
  every run.
- **Recording a rejection** is not an approval gate and never blocks a run. After
  watching a video, you run a non-interactive command, for example
  `python -m pipelines.stock_auto_selection reject output/run-… SHOT_006 --reason "rain and foliage, no pebble"`.
  It reads the shot's fingerprint and the clip used from the run's `visual_assets.json`
  and adds the entry. The write is atomic, and an existing identical entry is never
  duplicated.
- **Seed:** clip 269147 for the M3-E trial SHOT_006 (earthquake pebble-and-ripples
  analogy, `output/run-20261202-210519-m3e-trial`), reason "M3-E visual acceptance not
  passed: rain on a stream with foliage". M2's `approvals.json` in job 114153 keeps its
  historical "approved" entry unchanged; the registry is separate.
- **Read in auto mode only.** A missing file means an empty registry. An unreadable or
  invalid file **stops the auto selection stage** with a clear error, instead of silently
  ignoring past rejections, and the shots keep their AI images.

**Recording the choice:** the chosen candidate is recorded with M2's own `decide(job,
"SHOT:ID", "approved")`, which writes `approvals.json` with M2's validation. No other
candidate gets a decision. M2's approvals format has no "decided by" field and M2 stays
unchanged, so `stock_auto_report.json` states that every decision was automatic (rule
version `m4c-1`).

**Zero suitable candidates:**
- **For one shot** (M2 found none, or none passes H1–H5, V1, S1 and S2): that shot
  keeps its AI image. The report gives the reason (`no_suitable_clip` or
  `no_candidate_met_auto_criteria`) and the failure of every candidate.
- **For every shot:** no approval and no download. P10 takes the unchanged image-only
  call. The job folder keeps `candidates.json`, and the report says so.

### 3.4 Download (after selection; U1)

- M2 `download_approved(job)` downloads only the chosen clips. It runs S4/S5
  validation, reuses the library, applies the size limits and writes `selection.json`.
- **Per-shot failures are U1 already, inside M2.** These are HTTP or network errors,
  size, SHA, probe or too short. That shot is recorded as `failed` and later shots
  continue.
- **A library-level error** (lock held, corrupt manifest) marks the remaining shots
  `not_attempted` in M2.
- **No retry,** and no switch to the next candidate after a download failure (U1).
- M3-B then plans those shots as `generated_image`, with fallback code
  `stock_status_failed` or `stock_status_not_attempted`.

### 3.5 Rendering (unchanged M3-B/M3-C)

P10 renders once with `stock_selection = <job>`:
- exact P9 frames; trim, or hold the last frame for at most 1 s, otherwise the image;
- no clip audio (narration only);
- crossfades between stock and image shots;
- Phase 2A effects on image shots only;
- subtitles after the join;
- the same QC.

M3-B fallbacks apply: library entry changed, below 720p, decode failure or too short,
and `render_failed` in P10. `visual_assets.json` holds the planned and rendered asset
for every shot and the Pixabay credits.

### 3.6 Automatic selection report

The report is `output/<run>/stock_auto_report.json`, plus a short summary in the
console and `run_console.txt`.
- **When:** written after the search, updated after selection and download, and
  finalised after P10. Each write is atomic, and none comes from a timestamp-only change.
- **Per shot:**
  - shot ID, M4-A label, score and reasons, and whether the cap included or excluded
    it;
  - search query, from cache or not, and M2 status and reason;
  - **every candidate**, both M2's ranked `candidates[]` and M2's `rejected[]` with
    M2's reasons:
    - rank, Pixabay ID, M2 score and breakdown;
    - result and reason for each of H1–H5, V1, S1 and S2;
    - each risk signal with its points and tags, and the total;
    - registry hits;
    - M4-B advisory warnings;
    - outcome (`selected`, `rejected_hard`, `rejected_visual`, `ineligible_risk`,
      `ineligible_coverage`, `eligible_lower_rank`, `skipped_no_advisory`) with a
      one-line reason. All candidates are evaluated, including those ranked below the
      chosen one;
    - validation status: `validated` (every check ran) or `not_validated`, with
      `advisory_status` `ok` / `missing` / `invalid` / `unavailable`. A candidate whose
      M4-B advisory data is missing, invalid or unavailable is recorded as
      `skipped_no_advisory` with its ID, rank and reason, and is never selected. M2's
      `rejected[]` entries are `not_validated` / `rejected_by_m2`. No M2 candidate is
      left out;
    - per-shot `candidate_counts` (M2 candidates, validated, skipped, M2-rejected) and the
      shot's advisory status;
  - selected candidate and selection reason (for example "rank 1 visually rejected
    (V1); rank 2 passed all checks, 1 risk point (partial 'rocks')");
  - duration needed (measured + overlap) vs clip length, and trim or hold;
  - download result (M2 `selection.json` status, library key, fetch = downloaded /
    reused / adopted, error message);
  - fallback reason when the AI image was used (selection, download, M3-B plan or
    render);
  - final rendered visual from `visual_assets.json`;
  - contributor name, Pixabay page URL and licence.
- **Run level:**
  - mode, rule version, the D3 cap, and the job folder;
  - search budget used (API requests vs cache hits);
  - downloaded bytes;
  - counts of stock and image shots;
  - the fixed notice "automatic selection — clips were not visually reviewed".
- **No secrets:** no API key, no query-string URLs. Only M2-sanitised page and CDN
  URLs, without parameters.

## 4. Workflow

### 4.1 Flow

```
startup: STOCK_VIDEO_SELECTION check (M3-D, unchanged) → STOCK_MODE check
         [auto] preflight: PIXABAY_API_KEY present (never printed), library folder writable,
                no live library lock, FFmpeg found ──✗──► stop, no folder, no API call
P1 … P6
 └─[auto] S1 classify (local) → stock_plan.json
          S2 M2 search (≤3 searches, cache) → job folder ──search error──► STOP (D7), outputs kept
P7 images (all shots) → P8 narration → P9 sync
 └─[auto] S3 hard checks + automatic choice (local) → M2 decide
          S4 M2 download_approved (chosen clips only) ──per-shot failure──► that shot uses its image (U1)
P10 once: stock job with ≥1 selected clip → stock_selection path; else the unchanged image-only call
 └─[auto] report finalised from visual_assets.json → QC → videos/<topic>/
```

### 4.2 Failure table

| Situation | Result |
|---|---|
| `STOCK_MODE = "off"` | today's workflow; no M4 code runs; byte-identical outputs |
| unknown `STOCK_MODE` value | exit at startup; nothing created |
| auto preflight fails (no key, unwritable library, live lock, no FFmpeg) | exit at startup, before the run folder and any paid call |
| non-photographic style / no `stock` shot | no search; image-only P10; report says why |
| Pixabay search error of any kind | **run stops** after P6 (D7): status `failed`, stage "S2 stock search", error kept, no retry, P1–P6 outputs and the job folder kept |
| no candidate for a shot / all fail H1–H5 | that shot uses its image; reason in the report |
| no clip selected at all | image-only P10 (unchanged call) |
| download/validation fails for a clip | that shot uses its image (U1); others continue |
| library lock or corruption during download | remaining shots `not_attempted` → images (M2 behaviour); warning |
| library changed / clip short at render (M3-B) | that shot uses its image; fallback code in `visual_assets.json` |
| FFmpeg fails on a stock clip | `render_failed`, image; if the image also fails, P10 stops and nothing is published |
| process killed or crashed after P6 | run_info shows the last stage; continue with M4-D (4.3) |

### 4.3 Continuation without a manual gate (U2, M4-D)

Without a gate, the run never pauses to wait. It only *stops*, on an error or when the
process is killed. `tools/continue_stock_run.py output/run-…` (M4-D) works from what is
saved on disk:

| Stopped in | Continuation does | Never repeats |
|---|---|---|
| S2 search (D7) | S2 once more (a new M2 job; the 24 h cache usually means no new API request), then P7–P10 + S3/S4 | P1–P6 |
| P7 / P8 / P9 | the unfinished stages. P7 and P8 skip existing images/WAVs (existing skip logic). Then S3/S4, P10 | P1–P6, S2 (the saved job is reused if complete), finished images and WAVs |
| S3 / S4 | S3 reuses existing approvals (no new decision if the job already has one). S4 reuses library clips (no re-download). Then P10 | everything before |
| P10 | P10 with the same job | everything before |

`resume_run.py` and `tools/render_stock_video.py` stay unchanged. The render tool can
re-render a finished hybrid run with another job.

**Important (D8):** `tools/resume_run.py` is image-only. It must **not** be used to continue
a `STOCK_MODE = "auto"` run: it would render without the chosen stock clips and without
the stock report. Use `tools/continue_stock_run.py` for every interrupted run, auto or
image-only (section 11).

## 5. D8 — compatibility (Option B, values per D9)

**5.1 M3-D behaviour stays.**
- `STOCK_VIDEO_SELECTION = None` and its fail-fast exit (before the run folder or any
  API call) stay exactly as they are.
- `tests/test_render_stock_video_offline.py` is not edited. It asserts the default
  `None`, the first `assemble_video(storyboard…)` call without `stock_selection`, the
  check sitting before `run_folder(`, and that the exit creates no folder.

**5.2 Changes to `main.py`** (all M4 logic lives in a new module):

| Where | Change |
|---|---|
| settings | `STOCK_MODE = "off"  # "off" \| "auto"`, with a comment. It is separate from `STOCK_VIDEO_SELECTION`, which stays the frozen M3-D guard. |
| startup (after the M3-D check, before `run_folder`) | Exit unless `STOCK_MODE in ("off", "auto")`. In `auto`: import the M4 module and run `preflight()`; on failure exit with problems listed and no key value. In `off` no M4 module is imported. |
| run_info | **auto only:** `configuration.stock_mode` and a `stock` block (stage S1–S4 statuses, job folder, report path, counts). `off` adds nothing. |
| after P6 (hook 1) | `if STOCK_MODE == "auto": stock = stock_auto.search_stage(out_dir, storyboard, video_requirements, run_info, save_run_info)` |
| after P9 (hook 2) | `if STOCK_MODE == "auto" and stock has a job: stock_job = stock_auto.select_and_download(out_dir, stock, run_info, save_run_info)` (returns the job or `None`) |
| P10 | `if stock_job is None:` the **existing call, textually unchanged**; `else: assemble_video(..., environment_effects=ENVIRONMENT_EFFECTS, stock_selection=stock_job)`. Then `stock_auto.finalise_report(...)`. |
| failure handling | A D7 stop is reported as the stock stage, not as P6 or P7. M4-C either has the existing `fail()` accept the stage name "S2 Stock search (M4)", or lets the hook record the failure and stop the run itself. Off-mode paths are unchanged either way. |

**5.3 Files**

| File | Change |
|---|---|
| `main.py` | as 5.2 |
| `pipelines/stock_auto_selection.py` | **new (M4-C):** `preflight`, `search_stage`, `evaluate_candidate` (H1–H5, V1, S1, S2 + risk points), `select_and_download`, report build/write/finalise, registry load/validate, `reject` command |
| `assets/stock_review/visual_rejections.json` | **new data file (M4-C):** visual-rejection registry, seeded with 269147 / M3-E SHOT_006; outside the M2 library folder |
| `pipelines/stock_shot_classifier.py` | M4-A, frozen, unchanged |
| `pipelines/stock_review_advisory.py` | M4-B, frozen, unchanged (called read-only for H2/H5 and warnings) |
| `tools/continue_stock_run.py` | new (M4-D) |
| tests | new M4-C tests; **no existing test edited** |
| docs | this document; M3 design doc only gains a cross-reference (M4-E) |
| unchanged | M1/M2 modules, `video_assembly.py`, `stock_video_integration.py`, `render_stock_video.py`, `resume_run.py`, Phase 1/2A, subtitles, P1–P9 |

The planned `stock_review_gate.py` (console gate) from revision 2 is dropped.

**5.4 Proving image-only byte identity (`STOCK_MODE = "off"`)**
1. **Static:**
   - The existing P10 call and the `STOCK_VIDEO_SELECTION` block are textually
     unchanged; M4-C's diff of `main.py` is checked.
   - With `off`, a subprocess check shows no M4 module in `sys.modules`.
2. **Replay harness (offline, no API):**
   - Copy the saved baseline inputs into a temporary project.
   - Run the **pre-M4-C `main.py`** (saved from the current file) and the **new
     `main.py`** with `off`. Both get the same fakes: replayed P1–P6 outputs, the saved
     images and WAVs as P7/P8 results, fixed clock and input.
   - Compare every output file byte-for-byte. Only timestamps in `run_info.json` and
     `run_console.txt` may differ. This includes `final_video.mp4`, the QC report,
     the manifests and the effects plan.
3. **Untouched files:** all existing M3-D, M2 and P10 suites pass unedited, and
   SHA-256 checks show existing runs, jobs, the library and the cache unchanged.

**5.5 Offline tool.** `tools/render_stock_video.py` keeps working. It needs a completed
QC-passed run and can re-render any run, including an auto hybrid run, with another job.

## 6. Implementation stages (each stops for review)

| Stage | Scope | Acceptance | Live calls |
|---|---|---|---|
| M4-A | classifier + `stock_plan.json` | done, frozen | none |
| M4-B | advisory checks (read-only) | done, frozen | none |
| M4-C | `STOCK_MODE` off/auto, preflight, S1/S2 after P6 with D7 stop, S3 hard checks + automatic choice, S4 M2 download (U1), P10 branch, `stock_auto_report.json` | `off` byte-identical (5.4); M3-D tests unedited and passing; mocked offline tests (below) | none |
| M4-D | `tools/continue_stock_run.py` (4.3) | no P1–P6 calls; P7/P8 only for missing files; job and approvals reused; image-only completion possible | none |
| M4-E | docs (usage, report fields, recovery) | examples match commands | none |
| M4-F | one live auto run on a naturally suitable photographic topic | QC passed; report complete; credits; **you watch the result**, and stock shots are accepted or the run is re-rendered image-only | separate approval |

**M4-C offline tests** (fake M1 search, fake HTTP fetch with FFmpeg-made test clips, a
temporary project, network sockets blocked, SHA-256 checks on existing data):
- **Eligibility:** off mode runs nothing; unknown mode exits; preflight failures (no
  key, unwritable library, live lock); non-photographic style and no `stock` shot mean
  no search; `either` and `ai` are never searched; the cap of 3 / 40% holds.
- **D7:** missing key, quota (429), HTTP 5xx, network, an unexpected exception and
  `SelectionJobError`. Each stops the run with status `failed` at S2, P1–P6 outputs
  and the job kept, no retry (exact call count), and the key string absent from the
  console, run_info, the report and exceptions.
- **Selection:**
  - rank 1 passes and is chosen; rank 1 too short for the measured need makes rank 2
    chosen;
  - an exact must_avoid match is rejected;
  - one partial or one single-tag related warning (1 point) is still chosen;
  - two weak warnings, a multi-tag related match, a people/text signal or M2 risk tags
    make the candidate ineligible, and the next rank is chosen;
  - must_show coverage below half makes it ineligible;
  - a visually rejected clip with the same fingerprint is never chosen, even at rank 1
    with no warnings; the same clip with another fingerprint gets +1 point;
  - the M3-E job 114153 reproduced in a temporary project chooses 293242, not 269147;
  - all candidates failing, or no candidates, gives the AI image;
  - ranking order and scores are never changed; one search per shot (budget); the job
    size limit.
- **Registry:** missing file means empty; an invalid file stops the selection stage
  with images kept; the `reject` command adds one entry atomically, never duplicates,
  and reads the fingerprint from `visual_assets.json`; the seed entry validates.
- **Download (U1):** an HTTP error, SHA mismatch, too short on probe or decode failure
  for one clip means that shot uses its image and the others continue, with no retry;
  a library lock means `not_attempted` and images; a clip already in the library is
  reused with no fetch.
- **Rendering:** a hybrid render through the unchanged M3-C path; `render_failed`
  falls back to the image; no clip audio; credits in `visual_assets.json`.
- **Report:** every candidate (ranked and M2-rejected) with score, each check result,
  risk signals and points, registry hits and outcome reason; reasons for every choice
  and fallback; no secrets; byte-stable on rerun with the same inputs.

## 7. Risks and unresolved points

### 7.1 Consequences of removing manual approval

1. **Visually wrong clips can be published.** Ranking, H1–H5 and M4-B use tags and
   technical metadata, not pixels. The M3-E trial shows this concretely. For earthquake
   SHOT_006, clip 269147 (rank 1, score 92.45) passes every hard check and every
   tag-based suitability rule: it has one weak signal and covers 3/3 must_show items.
   Its footage is rain on a stream with foliage. Revision 4 excludes it only because it
   is in the registry. A clip that is equally wrong but has never been seen by a person
   would still be chosen. The clip auto mode would now choose instead, 293242, has not
   been visually checked either.
2. **must_avoid can be broken silently.** Foliage, text overlays, watermarks, people or
   logos that are not tagged are invisible to every check (M4-B "known limit").
3. **Style mismatch:** photographic stock next to AI-styled images.
4. **Educational accuracy:** a clip may show something subtly different from the
   narration (wrong place, scale or phenomenon), and the viewer cannot tell it was a
   guess.
5. **No checkpoint before publication.** QC checks technical properties only, so a
   wrong clip goes to `videos/<topic>/` automatically.
6. **Recovery is after the fact.** You read the report and watch the video. A run can
   be re-rendered with another job using `render_stock_video.py`. There is **no
   one-command image-only re-render** of a hybrid run yet (U5).
7. **Memory and earlier rules superseded:**
   - D1 and the M4-B clarification "manual approval mandatory" are withdrawn by D9.
   - The M4-B clarification "findings never filter a candidate" is narrowed by D11:
     combined or strong signals now make a candidate ineligible for *automatic*
     selection. A single weak warning still never does, and M4-B code is unchanged.
   - M3's freeze criterion (visual acceptance of a stock example) is unchanged; M3-E
     stays paused.

**Mitigations kept in the design (none of them removes the risk):**
- conservative eligibility: `stock` only, the 3 / 40% cap, M2's relevance threshold
  and hard filters;
- automatic suitability (D11): must_show coverage and graded risk points;
- the visual-rejection registry (D12): a known-bad clip never returns for the same
  requirement. It only learns from clips you have watched and rejected;
- the measured-duration hard check;
- the complete auditable report with the fixed "not visually reviewed" notice;
- credits;
- off by default.

### 7.2 Other risks

- Keyword-rule misclassification (M4-A).
- Measured narration longer than the estimate M2 filtered on (handled by H2).
- Phase 1 focus moves are lost on stock shots.
- D7 makes a transient Pixabay outage stop the run after P1–P6 were paid for. The
  preflight checks the key but cannot prevent an outage; M4-D continues the run.
- Auto runs consume Pixabay requests (at most 3 per run, cached for 24 h).

### 7.3 Unresolved

- **U3** — classifier keyword lists: reviewed at M4-A (frozen).
- **U4** — resolved in M4-C: hook-managed stop. The S2 hook records the failure in
  `run_info.json` and raises `StockRunStopped` (a `SystemExit`, code 1); `fail()` is
  unchanged.
- **U5** — an image-only re-render tool for hybrid runs (recovery from a bad automatic
  choice). Not in M4-C; propose for M4-D/E if wanted.
- **U6** — done: 269147 is seeded for the M3-E SHOT_006 requirement (`source: seed`).
- **U7** — resolved in M4-C. The fingerprint is built from normalised terms (NFKC,
  lower case, stop words removed, stemmed, deduplicated sets per field), so case,
  punctuation, plurals and word or item order do not change it. A near match (term
  overlap ≥ 0.75) also counts as the same requirement. This can only add exclusions,
  so rejection safety is not weakened. A heavier rewording still counts as a new
  requirement and gets the +1 risk point.
- **U8** — the thresholds (S1 at half the must_show items, S2 at ≤ 1 point, point
  values) are first estimates checked only on the three M3-E jobs; tune them at M4-F.

## 8. M4-A result (done 2026-12-04, frozen)

`pipelines/stock_shot_classifier.py` (local, no API): `style_check`, `classify_shot`,
`stock_cap`, `build_stock_plan`, `validate_stock_plan`, `write_stock_plan`. Rules as
section 3, plus: matching is whole-word, hyphen/underscore-insensitive, plural-tolerant;
must_avoid is ignored; style words in image_prompt are not shot signals; AI terms
include invisible physical processes (pressure, Coriolis, centrifugal, updraft,
latent heat, energy, rising/warm/humid air, invisible, unseen), microscope views
("microscopic view", "under a microscope", "magnified view"; not the adjective
"microscopic") and views from space (satellite, orbital, planetary perspective);
"condensation" alone is no signal and visible vapour (breath, steam, vapour, frost,
dew, mist) counts as stock (refinement 2026-12-04); the precise-detail penalty uses
angle/exact/precise/measured/degrees/percent/colour order (not bare "order").
`stock_plan.json` v1 has no timestamp (same input → same bytes); a different earlier
plan is kept as `stock_plan-<UTC>.json`; the writer accepts only run folders inside
`output/` with `06_storyboard.json`. Nothing calls the classifier yet (M4-C), and no
existing run folder received a `stock_plan.json`.

Labels on existing storyboards (read-only): all 3D/animation/illustration runs (9 of
14 folders) image-only by the style rule; black holes (documentary) all `ai`;
horror cabin 3 eligible (storm forest, candle smoke, lightning) → 3 selected, the
"unseen breath" close-up stays `ai`; hurricane 15 eligible → SHOT_011 air and
moisture over the warm sea, SHOT_021 eyewall winds and swells, SHOT_024 flooded streets; rainbow baseline 5 eligible → SHOT_001 rainbow landscape, SHOT_005
garden-hose spray, SHOT_008 rainbow arc (SHOT_004/006 `ai`, SHOT_007 `either`).

Tests: `tests/test_stock_shot_classifier_offline.py` 62/62.

## 9. M4-B result (done 2026-12-04, frozen)

**Clarification, revised for auto mode (revisions 3 and 4, 2026-12-04):**
- The M4-B module itself stays **advisory only**: it never rejects, filters or
  re-ranks anything, and its code and tests are unchanged.
- In auto mode (M4-C, revision 4) its findings **inform** the automatic selection:
  - the duration result supplies hard check H2;
  - an exact must_avoid match rejects (H5);
  - partial and related matches and M2 risk tags become graded risk points (S2). A
    single weak warning never rejects on its own; combined or strong signals make a
    candidate ineligible for automatic selection, without changing M2's ranking.
- Borderline-length and hold warnings are only recorded in `stock_auto_report.json`.
- **The advisory is not manual approval, and not visual proof.** In auto mode, no
  person approves clips. The earlier rule "manual visual approval mandatory before
  download" (approved 2026-12-04) is withdrawn by D9 (revision 3); "warnings never
  filter" is narrowed by D11 (revision 4). The risk this adds is set out in
  section 7.1.
- The M4-B code and tests are unchanged.

`pipelines/stock_review_advisory.py` (`advise`, `format_advice`, `duration_advice`,
`avoid_advice`; also `python -m pipelines.stock_review_advisory RUN JOB`). It is
**advisory only**: it never approves, rejects, re-ranks, filters, searches, downloads or
writes. The result is an in-memory document plus console text. It
reuses M2 (`job_path`, `load_candidates`, `load_approvals` without create,
`decision_map`, `avoid_matches`, `stem`, URL sanitising) and M3-B (`run_path`,
`required_frames`, `duration_policy`). M1, M2, M3, the classifier and frozen pipelines
are unchanged.

**Inputs and binding.** The run's `06_storyboard.json` and `sync_manifest.json` must
exist, must match (`storyboard_hash` and P9's own consistency checks) and must list the
same shots in the same order. The job's `candidates.json` must name this run's
storyboard, and every job shot must still equal its storyboard snapshot. These are the
pre-download part of M3-B's `load_job`, since `selection.json` does not exist yet at
review time. Any failure refuses the advisory and lists every problem.

**Duration rules** (per candidate; P10/M3-B arithmetic):
- **Needed length:** the measured P9 window plus 0.5 s when the shot crossfades or fades
  into the next. A cut or the last shot gets no overlap. The value is frame-exact (30 fps).
- **Clip length:** the library's probed length if the exact rendition is already
  downloaded (`status ok`). Otherwise Pixabay's reported whole seconds.
- **Levels:**
  - `trim` with at least 1 s spare is **ok**. An exact library length is ok with any
    spare amount.
  - `trim` with less than 1 s spare on a Pixabay-reported length is a **warning**
    (borderline).
  - A shortfall of up to 1 s is **warning**: the last frame is held. With a reported
    length it may instead fall back to the AI image.
  - A shortfall over 1 s is a **problem**: the shot would fall back to its AI image.
  - An unknown length is a **warning**.
- **Shown beside it:** the storyboard estimate and the minimum M2 filtered on
  (estimate + 1 s).

**must_avoid rules** (tags only):
- **Problem:** every word of a phrase is in the tags (M2's `avoid_matches`).
- **Warning:** some of a phrase's words are in the tags.
- **Warning:** a tag belongs to the same related-term group as a phrase word. The
  groups are vegetation, animals, people, text, buildings and vehicles, stemmed with
  M2's stemmer.
- **Warning:** M2 reported risk tags.
- **Note:** every candidate carries "tags are not visual proof".

**Display.** For each shot:
- the checklist: MUST SHOW / MUST AVOID items, key concept and visual description, all
  from the job snapshot;
- the needed time and how it is made up;
- each candidate's rank, id, score, resolution, size, whether it is in the library,
  contributor, tags, the sanitised page URL, the approval decision and the per-check
  levels;
- shots with no candidates show their status and "keeps its AI image";
- a pointer to `review.html` for the previews.

**Existing M3-E jobs (read-only, against the trial run):**

| Job | Shot | Result |
|---|---|---|
| 114153 | SHOT_006 | Needs 8.6 s (8.07 s + 0.5 s crossfade, 258 frames). 269147 [approved]: duration ok (library 19.267 s), warning: tag "rock" partly matches "subterranean rocks". 293242: same warning. 301821: warning: forest, moss and reeds are related to "fish or plants". |
| 114012 | SHOT_008 | Last shot, needs 6.1 s. 973 borderline (7 s reported). 974 ok (in library, 14.165 s). 251083 ok. |
| 115109 | SHOT_006 | 233867 ok, 11066 ok, 2305 warning ("rock"). |
| 113931 | SHOT_007 | No candidates; keeps its AI image. |
| 115239 | SHOT_001 | No candidates; keeps its AI image. |

Known limit, shown by 114153: the approved clip 269147 has no vegetation tag, but its
footage shows foliage. The tags-only check cannot catch this. In auto mode (D9) no visual
check happens before publication; see section 7.1.

**Tests:** `tests/test_stock_review_advisory_offline.py` 78/78. The tests cover:
- all five M3-E jobs, read-only;
- synthetic temporary projects for trim, borderline, an exact-length match, a hold, too
  short, unknown length, a cut, the last shot, a library probe overriding Pixabay's
  length, an unreadable library, decisions, and no `approvals.json` (none created);
- refusals for another storyboard, a changed shot, an unknown shot, a missing sync
  manifest, a sync manifest from another storyboard, an inconsistent sync manifest,
  and an unreadable `approvals.json`;
- must_avoid unit cases.

These were blocked during the tests: network sockets, the M1 search, downloads, M2
writers and library saves. A subprocess check confirmed that no Gemini or Groq client
was built. The SDK modules are imported transitively through M3-B and P9, as in M4-A.
SHA-256 hashes were unchanged for every file of the five jobs, the trial, original and
baseline runs, the library and the search cache. No file was added to `output/`, and
`git diff` shows M1/M2, the schemas and the prompts unchanged.

Regression results (unchanged):
- M3-D render 34/34;
- M4-A classifier 62/62;
- M1 search 71/71;
- downloader 77/77;
- library 64/64;
- selector 55/55;
- ranking 78/78;
- selection job 57/57;
- review 64/64;
- M3-B integration 70/70;
- P10 offline 46/46;
- P10 stock 40/40.

## 10. M4-C result (implemented 2026-12-04, approved and frozen 2026-12-05)

### 10.1 Files

- New: `pipelines/stock_auto_selection.py` (rule version `m4c-1`): fingerprint and
  registry, preflight, S1/S2 search with the D7 stop, S3 selection (H1–H5, V1, S1, S2),
  S4 download with the U1 fallback, `stock_auto_report.json`, main.py glue, and a
  `reject` command that adds registry entries.
- New: `assets/stock_review/visual_rejections.json` (schema `stock_visual_rejections`
  v1), seeded with 269147 for the M3-E SHOT_006 requirement.
- Changed: `main.py`. It adds `STOCK_MODE = "off"`, a mode check and auto-only preflight
  before the run folder, the S1/S2 hook after P6, the S3/S4 hook after P9, and a P10
  branch. The original P10 call is textually unchanged in the `stock_job is None`
  branch.
- New tests: `tests/test_stock_auto_selection_offline.py` and
  `tests/test_main_stock_mode_offline.py`, with the fixture
  `tests/fixtures/main_pre_m4c.py.txt` (an exact copy of the pre-M4-C `main.py`).
- Unchanged (hash-checked): M1, M2, M3 modules, `video_assembly.py`,
  `render_stock_video.py`, M4-A and M4-B.

### 10.2 Rules as implemented

As in section 3.3. The thresholds are `MAX_RISK_POINTS = 1`, S1 coverage at
ceil(n/2), and `NEAR_MATCH_SIMILARITY = 0.75`. Hard checks need ≥ 1280×720 landscape,
≤ 60 MB per clip and ≤ 500 MB per job. On the three M3-E jobs (read-only):
114153 → 293242, 115109 → 233867, 114012 → 973, and 113931 and 115239 → AI image.

### 10.3 Tests (all offline, no network, no real Pixabay data)

- `test_stock_auto_selection_offline`: 100/100 (120/120 after the fix in 10.5).
- `test_main_stock_mode_offline` (35/35) runs the real `main.py` with replayed P1–P6 outputs,
  the baseline's real images, fake TTS and a socket block:
  - off-mode identity, old vs new `main.py`: see 10.4;
  - an auto hybrid run: 2 stock shots rendered, 1 download failure fell back to its AI
    image, 1 candidate visually rejected through the registry, QC passed, report
    finalised, key never shown;
  - a D7 stop on HTTP 429;
  - exits for a bad mode and for a missing key.
- Regressions all pass unedited: render 34, M4-A 62, M4-B 78, downloader 77, M3-B 70,
  library 64, ranking 78, review 64, search 71, selection job 57, selector 55,
  P10 offline 46, P10 stock 40, sync 40.

### 10.4 Off-mode identity

Old and new `main.py` were each run in their own temp copy of the project with
identical replayed inputs. All 37 output files compared byte for byte are identical,
including `final_video.mp4`, every image, audio file and clip, `qc_report.json`,
`sync_manifest.json`, `effects_plan.json`, `subtitles.json` and the published
`videos/` copy. `assembly_log.txt`, `run_console.txt` and `run_info.json` differ only
in timestamps and the temp project path, which the test normalises.

Note: the existing test helper `fake_png` makes the FFmpeg rain and fog effects take
over 90 s per clip, so the harness replays the baseline's real JPEGs instead. This is
existing fixture behaviour, not a pipeline change.

### 10.5 Verification fix (2026-12-05): no candidate omitted from the report

During final verification, `plan_selection` was found to drop candidates without a
trace in two cases: when M4-B had no advisory entry for a candidate, and when a whole
shot was missing from the advisory. When the advisory failed completely, only a
`selection_error` was recorded. Fixed in `pipelines/stock_auto_selection.py` only:
- **Missing advisory:** a candidate with no advisory entry, or a shot not in the
  advisory → `skipped_no_advisory`, `advisory_status: missing`.
- **Invalid advisory:** `advisory_problems()` checks every field the automatic checks
  read: duration keys, `must_avoid` findings, and `in_library`. A failing entry, a shot
  with no candidate list, a duplicate or missing Pixabay ID, or a check that cannot run
  → `skipped_no_advisory`, `advisory_status: invalid`, with the problem as the reason.
- **Unavailable:** `advise()` raises → every candidate of every shot is
  `skipped_no_advisory`, `advisory_status: unavailable`, with the redacted error. The
  shot fallback is `advisory_unavailable: no candidate could be validated`, so it uses
  its AI image. A broken M2 `candidates.json` still raises, as before, and is recorded
  as `selection_error`.
- **Report:** skipped candidates carry ID, rank, score, reason, `validation:
  not_validated` and `advisory_status`. Validated candidates gain `validation:
  validated`. Shots gain `advisory` and `candidate_counts`. The run summary gains
  candidate, validated, skipped and M2-rejected totals, and `rules` explains
  `not_validated`.
- **Unchanged:** selection for valid candidates (same checks, same order, same choice;
  `RULE_VERSION` stays `m4c-1`), `main.py`, M1–M3, M4-A and M4-B.
- **Tests:** 20 new offline checks, bringing `test_stock_auto_selection_offline` to
  120/120. They cover a missing entry, five kinds of invalid entry, a shot with no
  candidate list, a shot absent from the advisory, an unreadable `sync_manifest.json`,
  an unexpected advisory error (key redacted), and a report written through
  `main_select`. A new git-diff check confirms M3, M4-A, M4-B and `main.py` are
  unchanged since the pushed M4-C commit.

### 10.6 Open points

- No live run yet. The first live trial needs your separate approval (API credits and
  real downloads).
- Clip choice is automatic. A bad clip that passes every rule is caught only by a
  person watching the video afterwards and recording it with the `reject` command.
  U5 (an image-only re-render tool) is still open.
- U8 thresholds are first estimates (M4-F).

## 11. M4-D result (implemented 2026-12-05, approved and frozen 2026-12-05)

Design approved 2026-12-05 with the recommended D1–D9 defaults. Clarifications: D5
orphaned images or WAVs cause a safe stop and are never quarantined, deleted, overwritten
or regenerated. D8 `tools/resume_run.py` stays unchanged and image-only.

### 11.1 Files

- New: `pipelines/stock_run_continuation.py` (`m4d-1`). Contains `inspect_run` (local
  checks, writes nothing), `plan_steps`/`format_plan`, `execute` (lock, re-inspect, run
  only unfinished stages), `continue_run`, protected-file hashing, and the run lock.
- New: `tools/continue_stock_run.py` (CLI):
  `continue_stock_run.py RUN [--dry-run] [--confirm-stopped]`. Exit codes: 0 completed or
  nothing to do, 1 failed or stopped, 2 refused (nothing written).
- New: `tests/test_continue_stock_run_offline.py`.
- Unchanged: `main.py`, `tools/resume_run.py`, `tools/render_stock_video.py`, M1–M4-C,
  P7–P10 (verified by git diff in the test).

### 11.2 How continuation works

- **Truth is on disk.** Each stage is judged by its files and hashes; `run_info.json`
  only confirms. Stage order: S1/S2 → P7 → P8 → P9 → S3/S4 → P10 → copy to `videos/` →
  report finalised. The first incomplete stage and everything after it run.
- **P1–P6** are loaded from `01_`…`06_*.json` (schema-checked). No text model is built or
  called. If any is missing or invalid, the tool stops: start a new run.
- **P7/P8** use the existing skip logic, with the provider, model and voice recorded in
  `run_info.configuration`. If those no longer match the code, the tool stops. Orphaned
  files stop the tool (D5).
- **S1/S2:** a valid job bound to the run is reused, with no search. The job must be
  `complete`, bound to this run's storyboard, have the same shots as `stock_plan.json`,
  and have shot snapshots equal to the storyboard. Otherwise the search runs again
  (D7 rules), with the M1 cache first, and the plan shows cached vs API requests (D9).
  Orphaned empty job folders are ignored.
- **S3/S4:**
  - Recorded approvals win and are not decided again, so `approvals.json` is not
    rewritten.
  - The D3 check compares the recorded choice with a fresh selection; any difference
    stops the tool.
  - `selection.json` matching the approvals means downloads are finished, and a failed
    download is not retried (D2).
  - Otherwise M2 `download_approved` continues: verified clips are reused and abandoned
    `.part` files are cleaned by the library.
  - The same fallbacks as M4-C apply, and M4-C `plan_selection`, `write_report` and
    `main_finalise` are reused.
- **P10** runs when no QC-passed video matches the current state. A matching video means
  `qc_report` passed, the storyboard hash matches, `qc_report` is at least as new as
  `final_video.mp4`, and the stock job matches. An existing unaccepted `final_video.mp4`
  is copied aside first (D7). Effects use `effects_plan.json` if present, else on (D6).
- **Copy:** if `videos/*/final_video.mp4` already holds a byte-identical copy, it is
  recorded, not copied again.
- **Safety:**
  - A run lock (`.continuation.lock`) allows one continuation at a time. A live owner's
    lock is never taken over.
  - A run that says "running" with no end time needs `--confirm-stopped` (D4).
  - A run marked completed that would need work is refused.
  - Completed outputs are SHA-256-hashed before and checked after; any change marks the
    run failed.
  - Every attempt is recorded in `run_info.continuations[]`.

### 11.3 Tests (all offline; sockets/requests blocked, no real image/TTS/search client)

`test_continue_stock_run_offline`: 70/70, two real FFmpeg renders, about 3.5 min. It covers:
- **Every interruption point, with call counts:**
  - after P6;
  - during the search (D7 stop, empty orphaned job folder);
  - after the search (0 searches);
  - during P7 (5 of 8 images generated, the 3 existing ones byte-identical);
  - during P8 (4 TTS calls);
  - after P9;
  - during downloading (approvals unchanged, verified clip reused without HTTP, `.part`
    cleaned, real hybrid render QC passed: SHOT_001/005 stock, SHOT_008 AI image);
  - after downloads (zero HTTP, D2);
  - P10 failure, then a retry (video kept aside, D7);
  - after P10 (no re-render, no second copy).
- **Fallbacks and image-only runs:** all downloads failed gives an image-only render; an
  image-only run interrupted in P8 continues with a real render.
- **Safe stops** (exit 2, nothing written, no call):
  - an orphaned image, an orphaned WAV, a truncated WAV;
  - corrupt manifest, audio manifest, `stock_plan`, report, sync manifest, `run_info`
    and `candidates.json`;
  - a missing `06`, a missing `04`;
  - `stock_plan` and sync storyboard-hash mismatches, an edited storyboard;
  - a changed image model;
  - a hard-killed run without the flag;
  - a live lock;
  - D3 (an approved clip later visually rejected);
  - a completed run with a missing output.
- **Repeat runs and CLI:** a duplicate continuation is a no-op that writes nothing; the
  CLI dry-run exits 0 and refuses with exit 2.
- **Global checks:** real runs, library, registry, cache and `videos/` unchanged; no
  network access; no text model; P1–P5 modules never loaded; no quarantine or delete
  code; `resume_run.py` still image-only; frozen code unchanged (git diff).

Regressions, all passing unedited:
- **M4:** M4-C selection 120, `main.py` harness 35 (off mode: 37 files byte-identical),
  M4-A 62, M4-B 78.
- **M1/M2:** search 71, downloader 77, library 64, ranking 78, selector 55, review 64,
  selection job 57.
- **M3 and pipelines:** M3-B 70, M3-C 40, M3-D 34, P7 40, P8 41, TTS rate limit 22,
  P9 40, P10 46, subtitles 51, effects 38.

A dry run against the real runs (read-only, hashes unchanged):
- baseline: "already complete";
- `run-20261202-210519-m3e-trial`: refused, because it is an M3 manual render with no
  M4 job;
- the skipped airplane run: refused (image model changed).

### 11.4 Open points

- **Ctrl-C timing:** stopping during an image or TTS request may already have billed that
  one call. Continuation cannot know this; it only regenerates what is missing.
- **Orphaned files:** these need a person to decide (D5). The stop message names each file.
- **Real-run P10 tests:** they patch `rv.PROJECT_ROOT`, as the M4-C harness does, because
  M3-C resolves the project from it. A real `main.py`/CLI run uses the real project root.
- **No live continuation trial yet.** It belongs with M4-F and needs your approval.
