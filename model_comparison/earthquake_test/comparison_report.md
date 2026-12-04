# Earthquake topic: 3.1 Flash-Lite Image vs 3.1 Flash Image (real Pipeline 7 prompts)

- **Date:** 2026-12-02
- **Scope:** Pipelines 1–6 (text only), then 2 shots × 2 models = 4 images.
- **Not done:** no audio or video was made, and `main.py`, the pipelines and the production model are unchanged.

## Setup

- **Topic:** the user prompt in `user_prompt.txt`, sent unchanged to Pipeline 1.
- **Pipelines 1–6:** `run_text_pipelines.py`, the same chains and Gemini settings as `main.py` (gemini-3.8-flash, thinking medium, temperature 0, no retries).
  - Pipeline 1 chose **6 minutes** (the prompt gives no length).
  - Pipeline 6 produced **46 shots**, all with Phase 1 fields.
  - All six outputs are saved as `01…06_*.json`.
- **Images:** `run_images.py` used the production `build_image_prompt`, which chose the **Phase 1 content-first prompt** (`key_concept`, Must show, Must not show, Placement, style block, consistency, no-text rule). The prompts are saved in `SHOT_0xx_prompt.txt`.
  - Request: production `gemini_image_request` (16:9, 1K) and `image_from_interaction`, with Pipeline 7's client options.
  - **Only the model ID differed.**

| Shot | Narration (Hindi) | Why chosen |
|---|---|---|
| **SHOT_028** (focus_sequence, pan_right, 10.6 s) | The epicentre shows the location on a map; the hypocentre's depth decides how destructive the shaking is | A scientific cutaway with two subjects placed left and right, and the focus/epicentre distinction your brief asked for |
| **SHOT_036** (push_to_focus, zoom_out, 6.5 s) | Surface waves are slower but cause the most damage | A cinematic ground-shaking scene with buildings and roads |

## Results

| Image | Time | Cost | Size | Pipeline 7 image check |
|---|---|---|---|---|
| SHOT_028 Flash-Lite | 7.3 s | $0.0345 | 1376×768 JPEG | OK |
| SHOT_028 Flash | 12.9 s | $0.0690 | 1376×768 JPEG | OK |
| SHOT_036 Flash-Lite | 5.8 s | $0.0345 | 1376×768 JPEG | OK |
| SHOT_036 Flash | 13.9 s | $0.0689 | 1376×768 JPEG | OK |
| **Images total** | | **$0.207** | | |

All 4 requests succeeded first time, with no retries. Costs are calculated from the token counts each response returned.

**Text pipelines:** token usage was not recorded. My estimate is about **$0.05–0.10**, higher than the $0.03–0.05 I quoted, because Pipeline 1 picked 6 minutes and Pipeline 6 wrote 46 shots.

The side-by-side image is `side_by_side.jpg`:
- top row: SHOT_028, Flash-Lite (left) and Flash (right)
- bottom row: SHOT_036, Flash-Lite (left) and Flash (right)

## Evaluation

### SHOT_028: shallow vs deep focus

| Criterion | 3.1 Flash-Lite | 3.1 Flash |
|---|---|---|
| Prompt adherence | ✓ Two cutaway blocks: shallow focus with tight rings and collapsed buildings above, deep focus with wide arcs and buildings mostly intact. | ✓ Two cutaway blocks: shallow focus with tight rings, a cracked surface and collapse at the epicentre; deep focus with wide arcs and the city intact. **Clearer depth contrast.** |
| Style guide | ✓ Layered rock, amber waves, abyssal-blue background, rim light | ✓ Same, with richer rock texture and stronger rim light |
| No text | ✓ No text, but a **white vertical divider line** splits the frame like a two-panel graphic | ✓ No text, no graphic elements |
| Scientific accuracy | ✗ Both blocks have an odd **carved-out V-shaped pit**, with the shallow focus sitting in a dug-out bowl (wrong geometry). **A molten orange layer** lies under the shallow block. | ✓ Rock geometry is believable, with fault cracks running from the focus to the surface. ✗ **The deep focus sits inside a molten orange layer**, which wrongly suggests earthquakes start in magma. |
| Educational clarity | Medium: the concept is there, but the pit geometry is confusing | High: shallow = violent and local, deep = wide and gentle, readable at a glance |
| Composition / placement | ✓ Subjects in the left and right thirds (matches the focus points 0.25 / 0.75) | ✓ Left and right thirds. The blocks differ in size and terrain (mountains and coast vs city), which makes it a less controlled comparison. |
| Consistency between the two halves | ✓ Same terrain in both blocks | ✗ Different landscapes in each block |
| Suitability for camera animation (pan_right between the two foci) | ✓ | ✓ Sharper detail holds up better when zoomed |

### SHOT_036: surface-wave damage

| Criterion | 3.1 Flash-Lite | 3.1 Flash |
|---|---|---|
| Prompt adherence | Tilted buildings ✓ (strongly tilted), leaning power poles ✓, cracked pavement. Only **slight rolling** of the road, which is weak for "buckled wavy pavement". Not a ground-level view. | **The road visibly rolls in a wave** ✓ (the shot's main point), leaning poles ✓, cracked walls and one collapsed structure ✓. Facades are only **mildly** tilted, which is weaker for "tilted building facades". Not a ground-level view. |
| Style guide | ✓ | ✓ More detailed, more realistic materials |
| No text / no logos | Two blank roadside signs show a **blue swoosh mark** (logo-like), a minor breach of the no-logo rule | ✓ The shop sign is blank |
| Scientific accuracy | ✗ The focus sits in a **molten orange layer** at the bottom of the block. The surface damage is believable. | ✗ Same molten layer around the focus. ✓ The surface wave is shown lifting the ground surface, a good depiction of how surface waves move. |
| Educational clarity | Medium: it reads as "damage", but the *wave* is not obvious | High: "a wave rolling through the ground causes the damage" reads at once |
| Composition / placement | The focus point (centre, lower part) lands on the underground cutaway, not on the pavement | The focus point is close to the rolling pavement ✓ |
| Suitability for camera animation (zoom_out) | ✓ Centred block with margins | ✓ The block fills the frame. The left edge is close to the frame edge but still inside it. |

## Findings shared by both models (Pipelines 5 and 6, not the image model)

1. **Molten-magma glow at the earthquake focus (4 of 4 images).**
   - This contradicts the brief ("avoid incorrect geological structures"): earthquakes happen in brittle rock, not in magma.
   - It comes from the style guide: the colour "Mantle Magma Orange (hot convective currents)", plus lighting with "an internal glow emanating from deep subterranean energy points", plus the consistency rule "amber waves emanating radially from the focus point".
   - Neither shot's `must_avoid` excluded magma at the focus.
2. **"Ground-level view of a town street" became an isometric cutaway block (SHOT_036, both models).**
   - The style guide's art style is "geological **cutaway** illustration" for every shot, which overrides the shot's own framing.
   - This makes all shots look alike, which ties in with the repetition problem in the Phase 2B proposal.
3. **Both images obeyed the no-text rule.** The only non-text graphic slips (a divider line, logo-like sign marks) were both in Flash-Lite.

These are the problems the Phase 2B proposal targets: M2 (vision review) would catch them, and M4 (continuity and pre-image review) would add "no molten rock at the focus" to `must_avoid` before any image is made.

## Conclusion

- **3.1 Flash was better on both shots** for the main point of each:
  - the shallow vs deep contrast in SHOT_028
  - the visibly rolling surface wave in SHOT_036

  It also had more believable rock geometry and no graphic or logo slips.
- **Flash-Lite was weaker on both shots:**
  - an unrealistic pit geometry in SHOT_028
  - only a weak wave in SHOT_036
  - a divider line and logo-like marks
  - It was better at "tilted facades" and at keeping both halves of SHOT_028 on the same terrain.
- The biggest accuracy problem (the magma glow) came from the **style guide, not the model**, and changing the model won't fix it.
- Cost and speed: Flash costs 2.0× as much per image ($0.069 vs $0.0345) and took about 7 s longer per image (13.4 s vs 6.6 s on average).

Across the three tests (20-image comparison, heart SHOT_004, earthquake SHOT_028 and SHOT_036), **3.1 Flash was better in every case on scientific clarity and the shot's main point.** The production model is unchanged and waits for your approval.
