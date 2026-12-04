# Production-prompt comparison: 3.1 Flash-Lite Image vs 3.1 Flash Image

- **Date:** 2026-12-02
- **Scope:** 2 images, made with the real Pipeline 7 prompt and request code.
- **Unchanged:** production configuration (`IMAGE_MODEL` is still `gemini-3.1-flash-lite-image`). No pipeline was run.

## Setup

| Item | Value |
|---|---|
| Shot | **SHOT_004**: "Cross-section of the human heart highlighting the structural division between the two upper atrium chambers and two lower ventricle chambers, separated by an internal septum." Camera: zoom_in, 18.5 s. |
| Storyboard | Saved real Pipeline 6 output (gemini-3.8-flash): `tests/output/storyboards_gemini.json` → "Test 2 - Human heart (5 min)" |
| Style guide | Real Pipeline 5 heart guide used by that storyboard: `tests/fixtures/style_guides.json` → `heart` (3D medical animation, slate background, red = left/oxygenated, blue = right/deoxygenated, gold = conduction, no text) |
| Prompt | `pipelines.image_generation.build_image_prompt(...)`, unchanged, and identical for both models. Saved in `prompt.txt` (2,525 characters). |
| Request | `gemini_image_request(prompt, "landscape", "1K", model)`, sent through the Interactions API v1beta with the same client options as `gemini_image_generator`: 1 attempt, 180 s timeout, no automatic continuation. Parsed with the production `image_from_interaction`. |
| Identical settings | 16:9, 1K, same prompt, no reference images. **Only the model ID differed.** |
| Validation | Production `image_problems()`: **no problems** for either image |

**Prompt path:** this storyboard was saved before Phase 1, so the shot has no `key_concept`, `must_show` or focus points. Pipeline 7 therefore built its **original-format prompt**: shot content, then the full style block (style, colours, lighting, background, mood), composition, quality, consistency rules and the no-text rule.

A storyboard made today would get the Phase 1 content-first prompt. That prompt has the same style block, consistency rules and no-text rule, but puts the `key_concept`, `must_show` and `must_avoid` first. I used the saved real storyboard rather than make a new Pipeline 6 call, which wasn't approved.

## Results

| | 3.1 Flash-Lite (production) | 3.1 Flash |
|---|---|---|
| File | `SHOT_004_flash_lite.jpg` | `SHOT_004_flash.jpg` |
| Resolution / format | 1376×768 JPEG (16:9) | 1376×768 JPEG (16:9) |
| Generation time | **7.3 s** | 11.5 s |
| Tokens (input / output / thinking) | 499 / 1,540 / 0 | 499 / 1,502 / 0 |
| **Cost** (calculated from the token counts) | **$0.0344** | **$0.0686** |
| Errors / retries | none / none | none / none |

The side-by-side image is `side_by_side.jpg`, with Flash-Lite on the left and Flash on the right. Total cost of this test was **$0.103 (about ₹9)**.

## Evaluation

| Criterion | 3.1 Flash-Lite | 3.1 Flash |
|---|---|---|
| **Prompt adherence** | Cross-section with 4 chambers ✓. The **septum is weak**: there's no clear wall between the ventricles, and the right ventricle's outflow tract runs down the middle of the heart, so the main point of the shot ("separated by an internal septum") is barely shown. | Four chambers ✓. A **clear, thick interventricular septum** runs from the valves to the apex, with the interatrial division visible. The shot's main point is clearly shown. |
| **Style guide adherence** | Semi-translucent 3D shading ✓, dark slate/navy background with faint particles ✓, soft rim light ✓. Closest to "semi-translucent". | Same 3D medical look ✓, slate background ✓, rim light ✓. Slightly more saturated and crisper, less translucent. |
| **No text** | ✓ No text, labels, numbers or symbols | ✓ No text, labels, numbers or symbols |
| **Anatomical accuracy** | Blue right side and red left side, on the correct sides ✓. Tricuspid and mitral valves with chordae ✓, pulmonary valve ✓, aortic arch with 3 branches ✓, vena cavae ✓, left ventricle wall thicker ✓. Weak points: unclear septum, ventricle layout slightly off, and gold lines that trace the chamber outlines decoratively instead of following a real conduction path. | Correct sides ✓. Tricuspid and mitral valves with chordae and papillary muscles ✓, pulmonary trunk leaving the right ventricle ✓, aortic arch and 3 branches ✓, vena cavae into the right atrium ✓, **left ventricle wall clearly thicker** ✓. The gold conduction system follows the real route: SA node in the right atrium wall → AV node → bundle down the septum → left/right branches → Purkinje fibres. **Most accurate.** |
| **Educational clarity** | Good overall shape, but the "two atria above, two ventricles below, divided by a septum" idea isn't obvious. | Very clear: four distinct chambers in two colours split by the septum. It reads at a glance. |
| **Composition and framing** | Centred, one subject, no edges touched ✓. The heart is **small** (about 30% of the frame width), leaving a lot of empty space. | Centred, one subject, comfortable margins ✓. The heart is larger (about 37% of the width) and fills the frame better. |
| **Visual consistency** | Matches the style guide's colour coding. The gold conduction appears faintly, as a consistency rule asked for. | Matches the style guide's colour coding. The gold conduction is **prominent**. It's accurate and follows a style-guide rule, but it pulls some attention away from the chambers in a shot about chambers. |
| **Suitability for camera animation** (zoom_in, up to 1.15–1.25×) | Safe margins. Because the subject is small, a 1.15× push still leaves a lot of background, and the soft detail holds up less well when enlarged. | Safe margins at 1.25× ✓. Sharper internal detail (chordae, valve cusps, conduction fibres) holds up better under zoom ✓. |

**Shared observation:** both models drew the gold conduction system even though the shot doesn't ask for it. It comes from the style guide's colour role and consistency rule ("pacemaker nodes must always be gold"). This is a prompt-design effect, not a model difference, and Phase 1 content-first prompts with `must_avoid` would control it better.

## Conclusion

- **3.1 Flash produced the better educational image.** It shows the shot's main point (the septum dividing the four chambers), its anatomy is more accurate (an accurate conduction path and a clearly thicker left ventricle), and it frames the subject better for zooming.
- Both models fully obeyed the **no-text rule** and the **style guide**. That was the main uncertainty left from the 20-image test, and it is now settled for this shot.
- 3.1 Flash-Lite was acceptable but **missed the shot's main point**. In a video, that is the shot the narration would describe as "separated by a septum", and the septum wouldn't be clear.
- Cost and speed: Flash costs **2.0× as much** (+$0.034 per image, about +₹24 for an 8-image 1-minute video) and took **+4.2 s per image**.

This supports the 20-image test: **`gemini-3.1-flash-image` is the better production model for accuracy-critical educational shots.** It is still one shot with one image per model, so model variation isn't measured.

## If you approve the switch (not done)

Production would change in `pipelines/image_generation.py` only:
- `IMAGE_MODEL = "gemini-3.1-flash-image"`
- `PRICE_PER_IMAGE_USD = {"1K": 0.067}`
- the module docstring's price note

Then I would update the offline P7 tests that check the model name and price, and add the decision to `docs/v2_improvements.md`. Prompts are unchanged, so images in existing run folders are still reused, not regenerated.
