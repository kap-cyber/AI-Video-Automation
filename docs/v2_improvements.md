# V2 improvements

## Pipeline 3 (Research Report): LLM-based claim verification

**V1 behaviour.** Each claim (key fact, example, misconception) can cite Wikipedia
excerpts. Code keeps a citation only if the excerpt passes a word-matching
relevance test (`excerpt_matches_claim` in `pipelines/research_report.py`):
at least 60% of the claim's word stems plus every name or acronym.
This removes citations to the wrong article, but it is **not** fact
verification. In review, a false claim ("positional encodings are added at
every layer") passed it because it shares the right words with its excerpt.
So in V1 every claim has `status = "Unverified — requires manual review"`
(enforced by the schema and by `tests/test_research_report_labels.py`).

**V2 idea.** After the report is written, make one extra short LLM call that
receives each cited claim with its excerpt and answers, per pair, whether the
excerpt actually states the claim (yes / no). Only "yes" pairs would get a
new `"Supported by cited excerpt"` status; everything else stays unverified.

**Things to settle before building it:**
- Token cost: roughly 2,000-3,000 extra tokens per report; the Groq free
  tier allows 8,000 tokens per minute and 200,000 per day.
- Reliability of a 20B model as a judge: measure it on the claims already
  reviewed by hand (supported / partial / unsupported) before trusting it.
- Even a "supported" status only means "the excerpt says this", not that
  Wikipedia itself is correct.

## Pipeline 4 (Script Generation): frozen as V1 on 2026-11-26

**V1 behaviour.** Input: full VideoRequirements + ResearchReport (as in the
workflow). Output: VideoScript, entirely in Devanagari Hindi (title, scene
titles, key messages, narration). Length target 130 words/minute +-10%.
Code checks (with retry feedback in normal runs): scene numbering and
intro/main/conclusion structure, scene count, length, no Latin script, no
meta/verification wording, audience addressing, voiceover-unsafe symbols.
Tests: `tests/test_script_checks_offline.py` (offline) and
`tests/test_script_generation.py` (reuses saved scripts; calls the LLM only
with `--regenerate`, one call, no retries).

**Known limitations accepted for V1:**
- The latest prompt changes (natural spoken Hindi instead of Sanskritised
  terms, single 130 wpm target, audience examples) have not been validated on
  freshly generated scripts. The saved heart (840 words, ~6.5 min for 5 min)
  and transformers (1,498 words, ~11.5 min for 10 min; names developers; one
  "_") scripts predate them and fail the new checks. The AI script passes.
- Integration (saved Pipeline 1-3 outputs -> Pipeline 4) has no generated script.
- Audience detection is pattern-based (के लिए / आप जैसे / आप ... हैं /
  को ... सक्षम-मदद) and can miss other phrasings.
- Several test checks are weak proxies: examples ("जैसे"), the "training data"
  key point ("डेटा"), friendly tone, technical terms.
- The pipeline code check stops at the first broken rule, so a retry is told
  about one problem at a time.
- Length is a word count; real spoken duration is only known after TTS.
- Pipeline 4 stays faithful to the ResearchReport, so Pipeline 3 errors (e.g.
  the transformers report's "positional encodings added at each layer")
  reach the script. They are labelled unverified upstream and need manual review.
- Tested on Gemini `gemini-3.8-flash` (thinking_level=medium) via the test
  harness; `main.py` still runs Pipeline 4 on Groq `openai/gpt-oss-20b`
  (reasoning_effort=low), which produced more formal Hindi in earlier tests.

**V2 ideas (Pipeline 4):** validate the prompt changes with one regeneration per scenario;
report all failed checks in one retry message; replace keyword proxies with a
small human review checklist or an LLM judge (costs tokens); decide the
production model for Pipeline 4.

## Pipeline 5 (Visual Style Guide): frozen as V1 on 2026-11-26

**V1 behaviour.** Input: VideoRequirements + ResearchReport + VideoScript, sent
as compact summaries (requirement fields; report overview, section titles,
examples; script scene titles and key messages). Output: VisualStyleGuide with
the workflow's 7 fields, in English, building on `VideoRequirements.visual_style`.
Code checks report every problem at once (and feed retries in normal runs):
English only, 4-6 colours with #RRGGBB, list sizes, frame orientation stated,
art style builds on the requested style, no-text rule present, no
storyboard/camera/transition/font content (leaving room for the later
zoom/pan animation is allowed). Tests: `tests/test_visual_style_guide_offline.py`
(18 cases) and `tests/test_visual_style_guide.py` (3 saved Gemini guides,
all passing; calls the LLM only with `--regenerate`).

**Known limitations accepted for V1:**
- Validated on Gemini `gemini-3.8-flash` (thinking_level=medium) only; the
  default Groq path used by `main.py` has not been run.
- No integration scenario (there is no saved Pipeline 4 integration script).
- Guides are wordy (long sentences per field), which adds tokens to Pipeline 6.
- The heart guide's art style still says "animation style" for still images.
- Scope and style checks are word-based (e.g. style overlap by shared words,
  zoom/pan allowed only with "space/room/margin" wording).

## Pipeline 6 (Storyboard Generation): frozen as V1 on 2026-11-27

**V1 behaviour.** Input: VideoRequirements + VideoScript (Hindi) +
VisualStyleGuide. The script is split in code into numbered sentences per
scene (after "।", "?", "!"); the LLM returns, per shot, a sentence range plus
`visual_description`, `image_prompt`, `camera_movement` and `transition`.
Code builds the workflow `Storyboard`: exact `narration_segment` (original
sentences, never copied by the model), `shot_id`, `estimated_duration_seconds`
(130 words/minute) and the final transition `"none"`. Target 12-20 s per shot,
up to 21 s accepted; multi-sentence shots above 21 s fail, single long
sentences are warnings. Code checks (all problems reported together; retries
in normal runs): every sentence used once in order, scene order, shot length,
English prompts/descriptions, no text/label wording or style restatement in
image prompts, one-sentence descriptions. Tests:
`tests/test_storyboard_generation_offline.py` (23 cases) and
`tests/test_storyboard_generation.py` (saved Gemini storyboards: AI 9 shots,
heart 26, transformers 47, all passing; LLM only with `--regenerate`).

**Known limitations accepted for V1:**
- Validated on Gemini `gemini-3.8-flash` (thinking_level=medium) only; the
  default Groq path in `main.py` is untested, and a 10-minute storyboard in one
  call (~4k input tokens + output) may exceed Groq's 8k tokens/minute.
- The text check is word-based. Some passing prompts still describe things an
  image model may draw as glyphs: "number token nodes", "operator shapes",
  "document strips", "probability bar chart", "vocabulary logits"
  (transformers shots 29-31, 36). Pipeline 7 must add the style guide's
  no-text/no-numbers rule to every image prompt.
- One transformers sentence (21.2 s) is a single shot above the limit (warning).
- Some shots are shorter than 12 s because single sentences are not forced
  into groups (AI 5/9, heart 22/26, transformers 31/47 within 12-20 s).
- Sentence splitting relies on "।", "?" and "!"; a sentence without them
  becomes one long unit.
- Durations are word-count estimates; Pipeline 7 replaces them with the real
  TTS audio length.
- The transformers storyboard needed one regeneration (the first draft asked
  for "a multi-line text block diagram"); normal runs retry with feedback.

**V2 ideas (Pipeline 6):** per-scene batching for Groq; a stricter or
LLM-based "text-like visual" check; clause-level splitting for very long
sentences.

## Pipeline 7 (Image Generation): frozen as V1 on 2026-11-27

**V1 behaviour.** Input: Storyboard + VisualStyleGuide + VideoRequirements.
Provider: Cloudflare Workers AI `@cf/black-forest-labs/flux-1-schnell`
(free daily allowance; credentials `CLOUDFLARE_ACCOUNT_ID` /
`CLOUDFLARE_API_TOKEN` in `.env`). One request per shot, sequential, 4 steps,
120 s timeout, no retries; the first error stops the run. Gemini
`gemini-3.1-flash-lite-image` (~$0.0336/image, native 16:9 1376x768) is kept
as a PAID fallback that is only used when chosen explicitly; there is no
automatic provider switch.
Final prompt (code only): the shot's `image_prompt` unchanged; style block
(art style, colour names with short roles and never hex codes, lighting,
consistency rules); centre-crop composition (subject in the central band,
space around it, bold shapes, no tiny details); a no-text / no-logo rule
naming screens, bezels, stands and casings. Prompts stay within Cloudflare's
2048 characters by removing optional parts first (background and mood are
dropped in all saved prompts).
Output: `output/<run-name>/images/SHOT_###.jpg` + `manifest.json` (per shot:
shot_id, file, provider, model, final prompt, format, size, status, error,
crop_required, 16:9 crop, skipped_existing). A dry-run plan shows what will be
generated or skipped and the cost before any call; valid images for the same
prompt are never generated twice; a folder holding images for a different
prompt stops the run before any call; `validate_run` checks the manifest,
mappings and files. `main.py`: `GENERATE_IMAGES = False` by default,
`IMAGE_PROVIDER = "cloudflare"`, `IMAGE_RUN_NAME` to resume a run.
Tests: `tests/test_image_generation_offline.py` (37 checks, fake generator,
0 API calls) and `tests/test_image_generation.py` (plan by default;
`--generate --count 1` for one real image).

**Known limitations accepted for V1:**
- FLUX.1 schnell returns square 1024x1024 JPEGs. Video Assembly must
  centre-crop to 16:9 (1024x576) and scale to 1280x720: slightly soft.
- No negative prompt on Cloudflare: text, gibberish and brand logos are only
  discouraged by wording. In testing, SHOT_001 showed an Apple logo in 3 of 4
  runs with the weaker rule; the stronger rule gave a clean image in its one
  test. Every image still needs a manual look; a bad shot can be re-generated
  for free.
- The flat-2D style is only partly followed (glossy, slightly 3D shapes are
  common), and background colour can differ from the style guide.
- Consistency between images relies on the shared text style block only (no
  reference images); background and mood are dropped to fit the length limit.
- Output varies a lot between runs of the same prompt.
- Live-tested only on the saved 2-minute AI storyboard (SHOT_001-003 and
  comparison runs); a full storyboard run has not been done yet.

**V2 ideas (Pipeline 7):** Gemini Flash-Lite (cleaner, native 16:9, paid) or
another model with negative prompts; reference-image consistency; automatic
text/logo detection (OCR); larger source images for sharper 720p zooms.

## Pipeline 8 (Audio Generation, Hindi TTS): frozen as V1 on 2026-11-28

**V1 behaviour.** Input: Storyboard (each shot's `shot_id`,
`narration_segment`, `estimated_duration_seconds`). Provider: Gemini
`gemini-3.8-flash-lite-tts` (existing `GOOGLE_API_KEY`), through the
`v1beta` Interactions API (`client.interactions.create`). The 3.8 TTS models
reject `speechConfig` on `generate_content`. Prebuilt voice `Kore`. The
narration segment is spoken unchanged. A constant tone instruction is sent as a
`speech_metadata` style annotation, never in the spoken text. No language field
is sent: Hindi is detected from the Devanagari text.
Output: `output/<run>/audio/SHOT_###.wav` (WAV, 24 kHz, 16-bit mono) and
`audio_manifest.json`. For each shot the manifest records the file, model,
voice, narration hash, estimated duration, **measured duration** (stdlib
`wave`; this is the shot length for Pipeline 9), format, status, problems and
warnings, and skipped_existing.
One HTTP request per shot, in order: SDK retries off (`attempts=1`), no
automatic continuation, 120 s timeout, no provider fallback. The first error
stops the run and the manifest is saved. Valid clips are never regenerated. A
clip made from different narration, voice or model stops the run before any
call. Clip checks: valid 16-bit mono WAV, at least 0.5 s, not silent
(hard problems). A warning, not a regeneration, is raised when the measured
length is outside 0.5-2x the estimate.
`main.py`: `GENERATE_AUDIO = False` by default, `TTS_PROVIDER = "gemini"`,
`TTS_VOICE`. Audio goes into the same run folder as the images.
Tests: `tests/test_audio_generation_offline.py` (41 checks, fake generator and
mocked client, 0 API calls) and `tests/test_audio_generation.py` (plan only by
default; `--generate --count N`).
Cost if billed: $6 per million audio tokens (25 tokens/s) + $0.50 per million
input tokens, about $0.009 per minute. This doubles from 2027-01-01. The free
tier lists the model as free of charge.
Live test: the first 4 shots of the saved AI storyboard (SHOT_001-004) gave
10.79 / 11.62 / 11.92 / 16.68 s, 51.0 s in total against 54.5 s estimated. All
passed validation, and the user listened and accepted SHOT_001.

**Known limitations accepted for V1:**
- Skipped or added words, mispronunciation and voice drift can only be found by
  listening. There is no speech-to-text check.
- The model is LLM-based, so output can vary between runs of the same text.
  A bad clip must be deleted and regenerated by hand.
- No retries: a temporary provider error stops the run. Re-running resumes from
  the first missing clip.
- Flash-Lite is positioned for everyday single-speaker speech. Flash TTS
  (`gemini-3.8-flash-tts`, about 1.5x the price) is the higher-fidelity
  option.
- No loudness normalisation, trimming of leading or trailing silence, or
  pauses between shots. Those belong to Audio Processing (Stage 10b).
- Free-tier rate limits for the model are not published. Only a 4-clip run
  has been tested.

**V2 ideas (Pipeline 8):** a speech-to-text check of the spoken words against
the narration; voice comparison or selection; loudness normalisation; and
streaming or batch mode for long videos.

## Pipeline 9 (Shot Synchronization): frozen as V1 on 2026-11-30

**V1 behaviour.** This is a Python-only step: no LLM, no API calls, no new
dependencies. It is the workflow node "Shot Synchronization". Inputs: the
Storyboard, the run folder's Pipeline 7 `manifest.json` and Pipeline 8
`audio_manifest.json`, plus the VisualStyleGuide and VideoRequirements (used
only to detect stale image prompts).

- **Matching:** shots are matched by `shot_id` only and kept in storyboard order.
- **Timing:** each shot's duration is the measured audio length, and the
  storyboard estimate is ignored. Timing is cumulative, in whole milliseconds,
  with no gaps or overlaps. The total is the sum of the shot durations.
- **Output:** `output/<run>/sync_manifest.json`.
  - Header: storyboard_hash, timing source, image/TTS provider, model and voice,
    n_shots and total_duration_seconds.
  - Per shot: shot_id, scene_number, image_path, audio_path,
    audio_duration_seconds, camera_move, transition, start_time_seconds,
    end_time_seconds and duration_seconds. Paths are relative to the run folder.
- **Checks before writing.** These reuse the frozen Pipeline 7/8 `validate_run`,
  `plan_images`, `validate_audio_run` and `plan_audio`, which are unchanged. The
  run stops with every problem listed if it finds any of these:
  - an empty storyboard or selection, duplicate IDs, or unknown shots
  - a missing or corrupt manifest
  - a missing or invalid image or audio clip, or a status other than "ok"
  - a wrong file mapping, or a manifest entry that isn't in the storyboard
  - a mislabelled entry
  - an invalid duration, or a duration that doesn't match the WAV file
  - an image made for another prompt, or audio made from other narration or voice
  - assets present for only part of the storyboard
- **Writing:** nothing is substituted or generated. Only `sync_manifest.json`
  is written, in one step. An identical rerun leaves it untouched, and a failed
  run leaves the previous file as it was.
- **`main.py`:** Step 9 runs when both manifests exist in the run folder.
  Otherwise it prints a skip line.
- **Tests:**
  - `tests/test_shot_synchronization_offline.py`: 40 checks, run folders built
    by the frozen Pipeline 7/8 code with fake generators, network blocked.
  - `tests/test_shot_synchronization.py`: saved data; report only, or `--write`.
- **Real-data run:** `output/ai-storyboard-test-nologo` (SHOT_001-004: the
  accepted images and audio) gave 4 shots and 51.01 s, all checks passing.

**Known limitations accepted for V1:**
- A failed run keeps the previous `sync_manifest.json`, so Pipeline 10 must
  check `storyboard_hash` and the shot list against the storyboard it is given.
- Crossfade overlap and frame-rate rounding are not handled here. Pipeline 10
  must keep video in time with the narration (for example, rounding the
  cumulative timestamps rather than each clip's length).
- Subset runs end on the last selected shot's own transition, which may not be
  "none". Pipeline 10 should ignore the transition after the final clip.
- Image content (text, logos, style) is still only checked by eye.
- The test run is the first 4 shots of a 2-minute storyboard (51 s), so it ends
  partway through the script. A true 1-minute video needs Pipelines 1-6 run
  with a 1-minute prompt.

**V2 ideas (Pipeline 9):** optional per-shot padding or pauses between
narration segments, and loading the sync manifest from Pipeline 10 together
with the hash check.

### Pipeline 7 provider change (2026-11-30 / 2026-12-01)

Cloudflare FLUX.1 schnell was removed. Gemini is now the only image provider:
`gemini-3.1-flash-lite-image` (Gemini 3.1 Flash-Lite Image, stable) in
Standard mode, through the v1beta Interactions API with `GOOGLE_API_KEY`.

- **Output:** native 16:9 at 1K (1376x768), which Video Assembly trims to
  1365x767 and scales to 1280x720.
- **Price:** PAID, no free tier for image output. $0.0336 per image, plus
  $0.25 per 1M prompt tokens.
- **Request behaviour:** one request per image, no retries, stops on the first
  error, existing images are skipped and never overwritten.
- **Prompts:** gained a quality line (cinematic composition, lighting,
  scientific accuracy) and an "away from the edges" composition line.
- **`.env`:** `CLOUDFLARE_ACCOUNT_ID` and `CLOUDFLARE_API_TOKEN` are no longer
  used.
- **Cheaper option for V2:** the Batch API costs $0.0168 per image (50% off),
  but jobs take up to 24 hours and would need a separate asynchronous workflow.

### Pipeline 7 model switch to gemini-3.1-flash-image (2026-12-02)

`IMAGE_MODEL` is now `gemini-3.1-flash-image` (Gemini 3.1 Flash Image,
"Nano Banana 2"), approved by the user after three comparisons in
`model_comparison/`:
1. A 20-image test: 5 heart prompts on 4 models.
2. The heart storyboard SHOT_004, using the real Pipeline 7 prompt.
3. Earthquake SHOT_028 and SHOT_036, using the real Phase 1 prompt.

In every comparison it showed the shot's key concept more clearly and more
accurately than Flash-Lite, and it followed the no-text rule and the style
guide.

- **Price:** $0.067 per 1K image ($60 per 1M image tokens, $0.50 per 1M input
  tokens). That is 2x Flash-Lite, or about $0.55 instead of $0.28 for an
  8-image 1-minute video.
- **Speed:** about 11-14 s per image, compared with about 6-7 s.
- **Unchanged:** request settings (16:9, 1K, v1beta Interactions API, one
  request per image, no retries) and prompts. Images in existing run folders
  still match their recorded prompts and are reused, not regenerated.
- **Offline tests:** P7 tests updated (model, price, cost estimates). All
  suites pass: P7 40/40, Phase 1 44/44, P9 40/40, P10 46/46, Phase 2A 38/38,
  P6 0 failed, P8 41/41 + 22/22.
- **Known issue, not caused by the model:** style-guide wording can push the
  same wrong detail into every image. Example: a glowing magma layer at the
  earthquake focus in all 4 earthquake images. Phase 2B (vision review and
  continuity sheet) targets this.

## Phase 1 visual quality (Pipelines 6, 7, 10): frozen on 2026-12-01

**What changed.**

- **Pipeline 6:**
  - Shots are 6-12 s (13 s accepted), normally one sentence and one idea.
  - New optional shot fields: `key_concept`, `must_show` (1-4), `must_avoid`
    (0-3), `focus_points` (1-3, x/y 0.1-0.9), `animation` and `beats` (for
    `focus_sequence` only).
  - Rules are checked in `visual_plan_problems`. The prompt asks for focus
    points placed from the composition and prefers `focus_sequence` for
    2-sentence or 2-subject shots, without forcing it.
  - Empty Phase 1 fields are left out of the saved JSON, so storyboards made
    before Phase 1 keep the same Pipeline 9 hash.
- **Pipeline 7:** when a shot has a `key_concept`, the image prompt is
  content-first: `Show:`, the image prompt, `Must show:`, `Must not show:`,
  `Placement:` (for example "left third, upper part"), then a compact style
  section. Older shots keep the original prompt, byte-identical.
- **Pipeline 10:**
  - Sentence beats: estimated from each sentence's share of the text, then
    snapped to the end of the nearest `silencedetect` pause within 0.8 s.
  - Five eased animations, built as piecewise smoothstep zoompan expressions
    with framing clamped inside the image:
    - `push_to_focus`: 1.0 -> 1.25x
    - `pull_back_reveal`
    - `focus_sequence`: 1.2x, 1.2 s moves at sentence beats
    - `slow_drift`: one subject 1.05 -> 1.12x; 2+ subjects drift from the
      first to the last focus point at 1.10 -> 1.18x
    - `static_hold`
  - Older storyboards keep the 7 linear moves.

**Tests:** `tests/test_phase1_visuals_offline.py` (44 checks). The P6 offline
test was updated to the new limits.

**Live validation:**
- One P6 re-plan, then a refined prompt (14 shots for the 2-minute black-hole
  script).
- 3 test images and local renders, including the `slow_drift` fix.
- Full rainbow run `output/run-20261201-134453`: 7 shots, 59.7 s, QC passed,
  20/20 offline checks, all clips animated with Phase 1, about $0.30-0.36.

**Known limitations accepted:**
- Focus points are planned, not detected in the generated image. The camera
  aims at the planned position, and at 1.25x it cannot centre a subject that
  sits closer to the edge than 0.40/0.60.
- `focus_sequence` beats can be in a debatable order (rainbow SHOT_003 showed
  the refraction point before the incoming beam).
- Light direction and subject appearance can differ between related images
  (rainbow SHOT_006 light from the top, the others from the left).
- The Pipeline 5 style-guide consistency rules can override a shot's
  `must_avoid` (for example, every black hole got an accretion disk and jets,
  even a quiet one replacing the Sun).
- Pause snapping can land on a comma pause within 0.8 s of the estimate.
- Shorter shots mean about 7-10 images per minute (about INR 22-31 for images).

**Next (Phase 2 ideas):** FFmpeg overlay effects (particles, light sweeps, glow
pulses, flowing dots), keyframe-pair shots for transformations, an optional
cheap image-vs-narration check, and resolving the style-guide vs `must_avoid`
conflict.

## Phase 2A environmental effects (Pipeline 10): accepted on 2026-12-01

**What it does.** `pipelines/environment_effects.py` adds six local,
FFmpeg-only effects: fog, dust, rain, snow, light_flicker and lightning. No
APIs and no new dependencies.

- **Selection:** conservative keyword rules per shot, with exclusions
  (diagrams, cross-sections, close-ups, "after the rain") and at most 2 effects
  per shot.
- **Plan file:** a reviewable and editable `effects_plan.json` in the run folder.
- **Rendering:** effects are applied after the unchanged camera move. Every
  random element is seeded per shot and effect, so output is reproducible.
- **Switch:** off by default (`ENVIRONMENT_EFFECTS = False` in `main.py`). With
  it off, clip commands are byte-identical to before (fixture
  `tests/fixtures/clip_commands_before_phase2.json`).
- **Fallback:** a shot whose effects fail to render is re-rendered without
  effects, with a warning in the log, the console and
  `qc_report.json` (`environment_effects.fallbacks`).

**Tests:** `tests/test_environment_effects_offline.py` (38 checks, including
real-FFmpeg renders and frame-checksum reproducibility). Samples are in
`output/phase2a-samples/`.

**Known limitations:**
- Layers sit in front of the camera, with no interaction with the scene.
- Flicker is full-frame.
- Keyword rules can misread unusual wording (review the plan file).
- Rendering is about 1.0-1.8x slower, and particle clips are larger.

**Next (Phase 2B, not started):** in-scene effects tied to focus-point regions:
flame/candle glow, lava/ember glow, smoke haze, water shimmer and star twinkle.

### Pipeline 7 model switch back to gemini-3.1-flash-lite-image (2026-12-02)

`IMAGE_MODEL` is `gemini-3.1-flash-lite-image` again, at the user's request, to
cut image cost for low-cost test videos. Reviewed and frozen by the user on 2026-12-02.

- **Price:** $0.0336 per 1K image plus $0.25 per 1M prompt tokens (Standard
  pricing checked 2026-12-02). Measured cost in the comparisons was about
  $0.0345 per image, because about 430-600 extra text output tokens are billed.
- **Estimate for 34 images (a 5-minute video):** about $1.14 (Flash Image was
  about $2.28).
- **Trade-off:** in the `model_comparison/` tests Flash-Lite showed the key
  concept less clearly. It had wrong pit geometry, a weak surface wave, and a
  divider line and logo-like marks. It is about 2x faster (6-7 s per image).
- **Unchanged:** provider, v1beta Interactions API, 16:9, 1K, one request per
  image, no retries or fallback, prompts, validation and output format.
  Existing run folders are not touched.

### Burned-in Hindi subtitles in Pipeline 10 (2026-12-02, V1 FROZEN)

Every final video now has Hindi captions burned in. There is no SRT file, no
export and no on/off setting. The code is in `pipelines/subtitles.py`, called
from `pipelines/video_assembly.py`.

- **Text:** each shot's `narration_segment`, which is Pipeline 4's exact
  sentences.
  - One sentence is one caption.
  - A sentence over 84 characters is split after a comma, else before a
    joining word (और, लेकिन, क्योंकि ...), else at the space nearest the
    middle (flagged as a warning).
  - At most two lines, broken by the code at a space and preferring after a
    comma; 50 characters per line at most.
  - Captions joined back together must equal the narration, or Pipeline 10
    stops.
- **Timing:** each shot's caption window is its measured audio window from
  `sync_manifest.json`.
  - Inside a shot, each caption boundary is estimated from its share of the
    text, then matched in order to a real pause in the shot's WAV (FFmpeg
    `silencedetect`, -35 dB, 0.15 s).
  - A caption starts when speech resumes and stays until the next caption
    starts.
  - Unmatched boundaries keep the estimate and are counted.
- **Render:** an ASS file is burned in by the `ass` filter (libass with
  HarfBuzz, `shaping=complex`) in the existing final encode, after camera
  moves, effects and transitions. There is no extra encode.
  - Style: Nirmala UI bold 40 px, white, 3 px black outline, 1.5 px shadow,
    bottom-centre, 45 px bottom and 80 px side margins.
- **Font check before rendering:** libass must report Nirmala UI for all
  caption text and no missing glyphs, otherwise Pipeline 10 stops.
- **Outputs:**
  - `subtitles.json` (captions with times, shot IDs and timing sources)
  - `qc_report.json` gains a `subtitles` section (timing statistics: matched to
    audio pauses vs estimated, by boundary kind, splits, max chars/s,
    warnings), 3 subtitle QC checks, and one manual-review item.
- **Tests:** `tests/test_subtitles_offline.py`, including real local FFmpeg
  checks. The assembly tests' fake FFmpeg now also answers pause detection and
  the font check.

**Subtitle quality review (2026-12-02):** Hindi break rules were added and the
style is unchanged.

- **Long sentences:** split with a strict priority: comma, then a joining word
  (and/but/because/which/where ...), then a phrase end (after a postposition,
  a verb ending, ही/भी or a -कर participle). A plain space is used only when
  nothing else exists.
- **Two-line breaks:** scored by balance plus the same break kinds. A break is
  penalised when it would:
  - start a line with a postposition or auxiliary (का/की/के, में, से, को, है ...)
  - start a line with a light verb (जाता, लेता, देता, होता ...)
  - end a line with का/की/के, a joining word, a determiner, a number or a
    common adjective
- "और"/"या" between two nouns counts as a plain space for line breaks.
- The text is never changed, and the 50-character line limit is kept.

**Status:** approved by the user and frozen as V1 on 2026-12-02, after the
quality review and the second isolated render. Do not change
`pipelines/subtitles.py` or the subtitle parts of `pipelines/video_assembly.py`
without approval.

## M1 Pixabay stock video search: approved and frozen as V1 on 2026-12-03

New module `pipelines/stock_video_search.py` searches Pixabay's video API and
returns structured metadata (contributor, duration, renditions by real
width/height, preferred ≥1280×720, landscape filtering). Search only: no video
downloads, no asset selection, not wired into any pipeline. 24 h result cache in
`cache/stock_video_search/`, client-side rate limiter (100/60 s), one attempt per
search with no retries, and API key redaction in errors and logs. Details:
`docs/stock_video_search.md`. Offline tests: `tests/test_stock_video_search_offline.py`
(71 checks, incl. cache-key coverage and git-verified `.gitignore` rules). `.gitignore` added
(`.env`, `.env.*` except `.env.example`, `credentials*.json`, `*.pem`, `cache/`, `.venv/`, `__pycache__/`).

## M2 stock video selection & download: APPROVED and FROZEN as V1 on 2026-12-04 (S1-S7 approved; P10 use of the clips came later: M3 and M4 below)

Architecture approved 2026-12-03: `pipelines/stock_video_selector.py` (queries,
filtering, scoring, candidates) and `pipelines/stock_video_downloader.py`
(download, validation, shared library), independent of P1-P10; M1 used only
through `search_videos()`. Approved decisions: shared `assets/stock_videos/`
library (D1); manual approval before download, `--auto` only on request (D2);
rule-based queries, no AI (D3); caller lists the shots (D4); limits 1 search per
shot, 20 per job, 60 MB per clip and 500 MB per job (both configurable; never
silently fall back to a smaller rendition), top 3 candidates, relevance >= 15/50
(D5); no download retries except one short Windows rename retry (D6); ffprobe
required, codec accepted only if the project's FFmpeg can decode it (D7);
review page uses Pixabay thumbnail URLs (D8); one live trial only after
separate approval (D9).

Stages: S1 queries (approved) · S2 filtering/scoring (approved) · S3 selector (approved) · S4 single
download + validation (approved) · S5 library/duplicates (approved) · S6 approval + CLI (approved, frozen) · S7 docs (done: `docs/stock_video_workflow.md`) and live trial (done 2026-12-04: 1 search for SHOT_046 "modern city skyline" -> 3 candidates; user approved Pixabay 974; 1 download, 4,659,574 bytes, h264 1280x720 14.2 s, validated by S4, registered `pixabay:974:1280x720` by S5; job `output/stock-selection-20261204-064208`),
then the separately approved live trial.

**S1 — `build_query(shot, override=None)`** (pure, deterministic, no network/AI).
Priority: user override (kept as written, spacing tidied, cut at a word boundary
to 100 chars) > `must_show[0]` > `key_concept` > `visual_description`.
A field is split into clauses at punctuation and into word groups at filler
words (grammar, camera/picture and number words). Groups after prepositions
("on", "along", "in", "under", ...) are kept as context, a collective word before
"of" is dropped ("cluster of X" -> X), and a small fixed `SEARCH_TERMS` table swaps
technical words for stock terms ("thunderheads" -> "thunderstorm clouds"). Up to
4 words are shared between the groups, each group's last (main-noun) words
first, kept in original order. Only the first clause is used unless it has fewer
than 2 words. The first source giving 2+ words wins, else the first with any
word; nothing usable returns None. Non-string or malformed values are skipped; a
non-string override raises `InvalidQueryError`. Examples: "sun glint on water" ->
`sun glint water`; "interlocking jagged rock teeth along a fault line" -> `rock
teeth fault line`; "cluster of thunderheads" -> `thunderstorm clouds`. Tests: `tests/test_stock_video_selector_offline.py` (55 checks).

**S2 — filtering, scoring, ranking** (same module, pure and deterministic;
works on M1 video dicts). `hard_filter_reasons(video, shot)` rejects: malformed
candidates; non-film types when video_type is film (missing type is allowed);
no selected rendition with integer width/height; a selected rendition that is
not an https MP4; not landscape (width <= height); unknown clip duration or
shorter than shot duration + 1.0 s (`DURATION_MARGIN_SECONDS`, configurable);
a `must_avoid` phrase whose words ALL appear in the tags. `score_candidate()`
returns a breakdown: relevance 50 (stemmed tag-word overlap with must_show x3,
key_concept x2, visual_description x1; 3 matched words give a field full credit;
missing fields are left out of the weighting), resolution 20 (>= 1280x720, else
up to 6 scaled by pixels), aspect 10 (16:9 = 10, within 0.1 = 6, within 0.25 = 3),
duration 10 (1-4x the shot = 10, then 10*4/ratio; unknown shot length = 5),
popularity 5 (log of downloads, 100k = full), risk -15 once if any tag suggests
recognisable people, logos or brands (penalised, not rejected).
`rank_candidates(videos, shot)` drops duplicates, applies the filters and the
15/50 relevance minimum, sorts by total, then relevance, then resolution, then
Pixabay's order, and returns the top 3 with breakdowns, matched words, risk tags
and rejected clips with reasons; none left -> `no_suitable_clip` (nothing
forced). Tests: `tests/test_stock_video_ranking_offline.py` (78 checks).

**S3 — `select_for_shots(shots, ...)`** (same module; the only M2 part with side
effects so far). For an explicit list of shots: S1 `query_details` (with
optional `overrides={shot_id: query}`), one call to M1's public `search_videos`
per shot (film, 20 results per page, M1's 24 h cache reused), S2
`rank_candidates`, then one `candidates.json` (schema `stock_video_candidates`,
version 1) in a new folder `output/stock-selection-<UTC time>[-n]`; never inside
a `run-*` folder or an existing non-empty folder. Budget: at most 20 search calls
per job (configurable 1-20), counted even when M1 answers from cache; shots with
the same query share one search; the rest get `skipped_budget`. No search for
invalid or duplicate shots (`invalid_shot`, `duplicate_shot`) or shots without a
usable query (`no_query`); poor results never trigger extra searches. The first
M1 error (API, rate limit, missing key, ...) stops the job: that shot is
`search_error`, later ones `not_searched_after_error`, job status
`stopped_on_error`, error recorded redacted, results so far kept. Per shot the
file keeps the query and its source/word count, a snapshot of the shot's
requirements, the search summary (cache, hits, clips M1 skipped), the top 3
candidates with breakdowns, matched words, risk tags and full M1 metadata, and
rejected clips with reasons. Bad job input (no shots, bad overrides or budget,
invalid search settings) is refused before any search. Tests:
`tests/test_stock_video_selection_job_offline.py` (57 checks); the S1/S2 stage
guards that said "no S3 yet" now guard "no downloads yet" (counts unchanged).

**S4 — `pipelines/stock_video_downloader.py`, `download_clip(candidate, library_dir,
approved=True, shot_duration_seconds=...)`.** Downloads ONE approved candidate
(an S3 candidate or bare M1 video; refused unless `approved=True` or the
candidate has `"approved": true`). Before any request: candidate check (id,
selected MP4 rendition, width/height, duration), ffmpeg + ffprobe present (D7),
URL check, size limit (`max_clip_bytes`, default 60 MB; over it -> `SizeLimitError`,
never a silent smaller rendition), clip long enough for shot + 1 s, final file
not already present, free disk >= clip + 200 MB. URL policy: https only, host
`pixabay.com` or a subdomain by exact suffix match (`cdn.pixabay.com` ok;
`pixabay.com.evil.com`, `evilpixabay.com`, IPs, localhost, credentials, other
ports, http refused); redirects followed by hand, max 3, every hop re-checked.
Streaming GET (10 s connect / 60 s read) into `<library>/pixabay/<id>_<w>x<h>.mp4.part`,
counting bytes (stops past the limit) and hashing SHA-256; requires HTTP 200,
content type `video/mp4` / `application/mp4` / `video/x-m4v`, and Content-Length
(if sent) within the limit and equal to the bytes received. File checks: `ftyp`
signature, ffprobe MP4 container, a video stream, width/height within 4 px of
the rendition, duration within 1 s of Pixabay's and >= shot + margin. **Codec
policy:** accepted when the installed FFmpeg lists a decoder for the codec
(`ffmpeg -codecs`, flags D+V) AND a 2-second test decode runs without errors;
H.264 is not required (MPEG-4, HEVC, VP9, AV1 decode on the current build); if
the check cannot run, the file is rejected. Only then `.part` is renamed (never
over an existing file; one 1 s retry if Windows reports it locked). Any failure
(even Ctrl+C) removes the `.part`. Errors: `DownloadHTTPError`,
`DownloadTimeoutError`, `DownloadInterruptedError`, `SizeLimitError`,
`DiskSpaceError`, `FileValidationError`, `UnsafeURLError`, `NotApprovedError`,
`InvalidCandidateError`, `ToolMissingError`, `DestinationExistsError`. No
retries. Messages and the stored source URL never include query strings. Returns
the facts S5 will store (id, page, contributor, tags, size, SHA-256, probe,
local path); no library index or duplicate handling yet. Tests:
`tests/test_stock_video_downloader_offline.py` (77 checks, real local MP4s made
with FFmpeg, faked HTTP).

**S5 — `pipelines/stock_video_library.py`** (wraps S4; the S4 downloader is
unchanged). Library `assets/stock_videos/` (gitignored by one new line
`assets/stock_videos/`; existing rules incl. `!.env.example` unchanged):
`library.json` (schema `stock_video_library` v1, `videos` keyed
`pixabay:<id>:<w>x<h>`), `library.json.bak` (previous manifest), `library.lock`,
`pixabay/<id>_<w>x<h>.mp4`. Each entry: key, source, pixabay_id, page_url,
contributor, tags, duration, width/height, rendition_label, source_url (never a
query string), file_size_bytes, sha256, relative local_path (inside pixabay/),
probe, codec, status ok/failed/invalid, error {type, message, at}, downloaded_at,
license, updated_at, optional duplicate_of. The whole manifest is validated on
load and before every write; writes are temp file + `os.replace` (one 1 s retry on
a Windows lock); unrelated entries are preserved; a corrupt or invalid
manifest stops the job unchanged with a recovery hint (restore `.bak` or move it
aside; valid clips are re-adopted). `fetch_clip(candidate, library_dir,
approved=True, ...)` holds `library.lock` (see lock safety below), removes abandoned `*.part` / temporary manifest files (never finished
videos or set-aside files), then: reuses an entry only if status ok AND the file
exists AND size and SHA-256 match (no request); otherwise marks it invalid,
moves the bad file aside (`.invalid-<time>`, never deleted) and downloads once;
adopts a valid unrecorded file at the expected name after all S4 file checks;
otherwise downloads with S4 `download_clip` (all S4 protections) and records a
failure as status failed (error re-raised, no retry). After a download, identical
content (same SHA-256) already stored under another key is reused: the new copy
is removed and the entry gets `duplicate_of` and the existing path. Tests:
`tests/test_stock_video_library_offline.py` (64 checks).

S5 lock safety (revised after review, 2026-12-03): `library.lock` is created
atomically and stores token, PID, hostname, creation time and epoch. A held lock
is never waited on and is NEVER taken over because of its age. It is taken over
only when the owner is verified dead on this computer: a read-only process check
(Windows `OpenProcess` + `GetExitCodeProcess`, POSIX signal 0; `os.kill` is never
used on Windows because it would end the process), including PID reuse (a
process that started after the lock was made cannot own it). Takeovers are
serialised by `library.lock.takeover` and re-checked just before the old lock is
renamed aside (`library.lock.abandoned-*`, kept). An unreadable lock, a lock from
another hostname, or an unverifiable PID is refused with a manual recovery
instruction: `release_abandoned_lock(library_dir, confirm_no_job_running=True)`,
which also refuses a verified-running owner and renames the lock aside. A job
releases only a lock carrying its own token.

**S6 — `pipelines/stock_video_review.py` + `tools/stock_videos.py`** (done
2026-12-03, in review; not frozen). Three commands:
`select STORYBOARD --shots A,B [--query SHOT="words"] [--max-searches N<=20]` runs
S3 for the listed shots only and writes a NEW `output/stock-selection-<time>/`
(never overwrites) with `candidates.json` and `review.html`;
`review JOB [--approve SHOT:ID] [--reject SHOT:ID] [--reset SHOT|all]` records
decisions in `approvals.json` (schema `stock_video_approvals` v1: job ID, SHA-256
of `candidates.json`, and per decision shot, candidate, decision, time) and
regenerates the page; `download JOB [--library] [--max-clip-mb 60] [--max-job-mb 500]`
fetches ONLY approved candidates through S5 `fetch_clip` and writes
`selection.json` (schema `stock_video_selection` v1; relative paths only; an older
one is kept as `selection-<time>.json`). Nothing is approved automatically; one
approval per shot; rejected/unreviewed candidates are never downloaded.
`approvals.json` is fully re-validated before any download (job ID, shot,
candidate belongs to that shot, one approval per shot, no unknown fields) and is
refused as outdated if `candidates.json` changed; `candidates.json` is never
modified. Decisions survive page regeneration until an explicit `--reset`. A
failed shot is recorded (`failed` + error) and the other shots continue; a library
error stops the job (`not_attempted`). The per-job limit counts only new bytes
(reused library clips are free). The page is static HTML (no scripts, CSP allows
only Pixabay images), every metadata value is HTML-escaped, and only Pixabay https
links are rendered, with query strings removed. Paths must stay inside the
project (jobs under `output/stock-selection-*`, never `run-*` folders). Exit codes:
0 done, 1 failures/stopped, 2 invalid input. Tests:
`tests/test_stock_video_review_offline.py` (64 checks).

## M3 stock video integration (P10): IN PROGRESS (M3-A design approved 2026-12-04 with D1-D9 as recommended; M3-A to M3-D accepted; M3-E technically validated 2026-12-04, awaiting visual acceptance (discovery paused); not frozen)

Design: `docs/m3_stock_video_integration_design.md`. Stages: M3-A design (approved) ·
M3-B asset manifest + stock mapping (approved) · M3-C P10 rendering (approved) · M3-D
offline tool/settings/docs (accepted) · M3-E trial (technically validated, awaiting visual acceptance).

**M3-B — `pipelines/stock_video_integration.py`** (no P10 change yet).
`build_visual_plan(run_dir, storyboard, sync, selection_job, ffmpeg=...)` returns the
`visual_assets` v1 document; it is read-only towards the run, the M2 job and the
library. Job-level checks (any failure stops with every problem listed): run folder
inside `output/` with `06_storyboard.json`; storyboard argument, file and
`sync_manifest.json` hash agree; M2 job validated with M2's own functions
(candidates, approvals incl. outdated check); `selection.json` v1 for this job, made
for exactly this run's storyboard path, from the current approvals; every job shot's
S3 snapshot equals the run storyboard (IDs are positional); library manifest readable.
Per selected shot: the clip must be the one approved for that same shot, with the
library key and path of that clip (otherwise stop, never substituted); then library
record present / status ok / file present / size / SHA-256 (against library and
selection) / at least 1280x720 / FFmpeg test decode / duration (trim; hold last frame
<= 1.0 s; shorter -> fallback). Any per-shot failure plans the shot's own P7 image
with a fallback code; a missing or invalid image is an error. Frame needs use P10's
own `boundary_frames` + transition overlap. `record_render()` stores what P10
actually rendered (an image-planned shot can never become stock; a stock shot
rendered from its image needs `render_failed`); `write_visual_assets()` validates
(relative paths, no URL queries, render consistent with plan) and writes
`output/<run>/visual_assets.json` atomically, keeping an earlier file as
`visual_assets-<time>.json`. Nothing calls these from P10 yet. Tests:
`tests/test_stock_video_integration_offline.py` (70 checks).

**M3-C — P10 stock rendering** (`pipelines/video_assembly.py`, `main.py`). Opt-in:
`assemble_video(..., stock_selection=<M2 job folder>)` / `dry_run(...)`;
`main.py` `STOCK_VIDEO_SELECTION = None` (off). Off = the image-only code path:
against the saved pre-M3-C P10, dry-run plans/commands, QC checks, clips and
`final_video.mp4` are byte-identical. On: after the existing checks, M3-B's
`build_visual_plan` decides per shot_id (any job-level problem stops P10 before
rendering); stock shots get `stock_clip_command`: `-ss 0 -i clip -map 0:v:0 -vf
scale=1280:720:force_original_aspect_ratio=increase:flags=lanczos:out_range=tv,crop=1280:720,fps=30,tpad=stop_mode=clone:stop_duration=<hold+0.1>,format=yuv420p,setsar=1
-frames:v <P10 render_frames> -an` (no camera move/Phase 1, no Phase 2A - kept for
an image fallback; no loop or slow-down; frame rate by drop/duplicate). Joins,
narration-only audio, subtitles and QC are unchanged. If FFmpeg fails on a stock
clip, that shot is rendered from its own image (with its Phase 1 move and planned
effects), the reason is recorded and the other shots continue; if the image also
fails, P10 stops and publishes nothing. On success `visual_assets.json` is written
(planned vs rendered per shot, fallback reasons, key, Pixabay ID, page, contributor;
earlier file kept aside) and `qc_report.json` gets a `stock_video` block, three
stock pre-checks and extra manual-review lines (only when a stock clip was used).
Tests: `tests/test_video_assembly_stock_offline.py` (40 checks, real local FFmpeg
renders; stock audio removal proven by identical decoded audio vs image-only).
Note: the frozen P7 fake generator writes header-only PNGs; real renders in tests
replace them with decodable PNGs (an undecodable image with `-loop 1` makes FFmpeg
spin until P10's 30-minute timeout - pre-existing P10 behaviour, unchanged).

**M3-D — offline stock rendering** (`tools/render_stock_video.py`, `main.py`; approved
Option 1, D1 revised). `main.py` makes new videos image-only; its P10 call is the
pre-M3 call again and `STOCK_VIDEO_SELECTION = None` must stay `None` (anything else
stops `main.py` at startup, before any folder or API call, with a pointer to the
tool). `tools/resume_run.py` stays image-only. Stock clips are added to a completed
run with `python tools/render_stock_video.py RUN_DIRECTORY M2_JOB_DIRECTORY`: P10
only, no API calls. It refuses (exit 2, nothing written) an incomplete or QC-failed
run, a stale/edited P9 manifest, missing images/WAVs, a job from another storyboard,
an invalid selection, or a job where no shot can use stock; then backs up the current
outputs to `RUN/backups/before-stock-render-<UTC>/` (SHA-256 verified, `backup.json`)
and renders with the run's original Phase 2A setting. A failed render keeps the
previous video (exit 1). Usage, run/job matching, backups and troubleshooting:
design doc section 14. Tests: `tests/test_render_stock_video_offline.py`.

**M3-E — trial (technically validated, awaiting visual acceptance; paused).** Trial copy
`output/run-20261202-210519-m3e-trial`, SHOT_006 → Pixabay 269147 via
`output/stock-selection-20261204-114153`: P10 QC 25/25, mixed stock/image render,
narration and subtitles unchanged, no stock audio, crossfade, backups and original run
protection all verified. The clip (rain on a stream, foliage) does not match the shot
(pebble into still water, no plants), and further searches found no suitable footage,
so discovery is paused; no clip is forced in. M3 is frozen as V1 only after a stock
example passes visual acceptance. Details: design doc section 14.9.

## M4 stock video in main.py (automatic): M4-A to M4-D APPROVED and FROZEN (2026-12-04/05); M4-E documentation 2026-12-07; M4-F live trial not started

Design record: `docs/m4_stock_integration_design.md`. User guide: `docs/stock_auto_mode.md`.

- **M4-A** `pipelines/stock_shot_classifier.py`: labels shots `stock` / `either` / `ai`
  after P6 (local); at most 3 shots and 40 %; `stock_plan.json`. Tests 62.
- **M4-B** `pipelines/stock_review_advisory.py`: read-only advisory for an M2 job
  (duration, must_avoid findings, library state). Tests 78.
- **M4-C** `pipelines/stock_auto_selection.py` + `main.py`: `STOCK_MODE = "off" | "auto"`
  (default `"off"`, byte-identical to before). Auto: preflight, M2 search after P6 (any
  search error stops the run), automatic choice after P9 (H1-H5, visual-rejection
  registry V1, must_show coverage S1, risk points S2 <= 1), M2 download (a failure uses
  the AI image), hybrid P10, `stock_auto_report.json`, and the `reject` command. No
  manual approval. Tests 120 + `main.py` harness 35.
- **M4-D** `pipelines/stock_run_continuation.py` + `tools/continue_stock_run.py`:
  continue any interrupted `main.py` run from its saved state (`--dry-run`,
  `--confirm-stopped`); P1-P6 never re-run; orphaned files stop safely.
  `tools/resume_run.py` stays image-only and must not be used for auto runs. Tests 70.
- **Open:** first live auto run (M4-F, needs approval), U8 threshold tuning, U5
  image-only re-render tool. M3 remains unfrozen.
