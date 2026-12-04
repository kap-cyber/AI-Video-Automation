# Pipeline 7 image model comparison: human heart test

- **Date:** 2026-12-02
- **Scope:** an isolated image-generation test (5 prompts × 4 models = 20 images).
- **What it did not touch:** no pipeline was run, and no production code, settings, Phase 1 or Phase 2A files were changed. Production stays on `gemini-3.1-flash-lite-image`.

- **Script:** `model_comparison/run_comparison.py`, run with the project's `.venv` Python.
- **Raw metrics per image:** `model_comparison/results.json`. It records latency, resolution, token usage and cost.

## 1. Model and API compatibility

All four IDs were listed by the API for this key on 2026-12-02 and worked through the Interactions API (v1beta), the same API Pipeline 7 uses. No model was substituted.

| Model ID | Google's name | Available | Settings sent | Output |
|---|---|---|---|---|
| `gemini-3.1-flash-lite-image` | Nano Banana 2 Lite (production) | yes | 16:9, `image_size` 1K | 1376×768 JPEG |
| `gemini-2.5-flash-image` | Nano Banana | yes | 16:9 only. `image_size` is not supported because the model has one fixed resolution. | 1344×768 PNG (aspect 1.75, not exactly 16:9) |
| `gemini-3.1-flash-image` | Nano Banana 2 | yes | 16:9, 1K | 1376×768 JPEG |
| `gemini-3-pro-image` | Nano Banana Pro | yes | 16:9, 1K | 1376×768 JPEG |

Model-specific differences:
- **Resolution setting:** 2.5 Flash Image ignores 1K/2K. Its 16:9 frame is 1344×768, which Pipeline 10 would trim slightly.
- **Deprecation:** Google's pricing page marks 2.5 Flash Image as deprecated, with shutdown on 15 March 2027 (stated on one page only).
- **Thinking:** 3 Pro Image "thinks" before drawing (47–263 thought tokens per image). The 3.1 models reported 0 thought tokens. Both 3.1 models still returned about 430–600 output tokens beyond the image, which are billed at the text rate.
- **One failed attempt, not billed:** the first attempt used the system Python, which has Google SDK 2.22.0, instead of the project `.venv` (SDK 3.2.0). The SDK rejected the request on this machine before sending it, so nothing reached Google and nothing was billed. It is kept in `results.json` as an `error` entry. The run was restarted with `.venv`, and all 20 requests then succeeded first time with no retries.

## 2. Generated images (20 of 20 succeeded)

| Prompt | 3.1 Flash-Lite | 2.5 Flash | 3.1 Flash | 3 Pro |
|---|---|---|---|---|
| Complete heart | `gemini_3_1_flash_lite_image/heart_01.jpg` | `gemini_2_5_flash_image/heart_01.png` | `gemini_3_1_flash_image/heart_01.jpg` | `gemini_3_pro_image/heart_01.jpg` |
| Four chambers | `…/chambers_02.jpg` | `…/chambers_02.png` | `…/chambers_02.jpg` | `…/chambers_02.jpg` |
| Circulation | `…/circulation_03.jpg` | `…/circulation_03.png` | `…/circulation_03.jpg` | `…/circulation_03.jpg` |
| Valves | `…/valves_04.jpg` | `…/valves_04.png` | `…/valves_04.jpg` | `…/valves_04.jpg` |
| Contraction | `…/contraction_05.jpg` | `…/contraction_05.png` | `…/contraction_05.jpg` | `…/contraction_05.jpg` |

All paths are under `model_comparison/`. The files are saved exactly as returned, with no conversion or editing.

## 3. Latency and cost

| Model | Avg latency | Range | Price per image (list) | Per image (from tokens) | 5 images (from tokens) |
|---|---|---|---|---|---|
| 3.1 Flash-Lite | **7.0 s** | 5.9–8.2 s | $0.0336 | $0.0344 | $0.172 |
| 2.5 Flash | 11.6 s | 10.5–12.8 s | $0.039 | $0.0387 | $0.194 |
| 3.1 Flash | 14.4 s | 11.6–23.2 s | $0.067 | $0.0687 | $0.343 |
| 3 Pro | 21.6 s | 18.6–23.6 s | $0.134 | $0.1386 | $0.693 |
| **Total** | | | $1.368 | | **≈ $1.40** (about ₹123) |

How the "from tokens" figures are calculated: input tokens × input price, plus image tokens × image price, plus other output and thinking tokens × the text-output price. Google's billing page is the final word.

Cost for a typical 1-minute video (about 8 images):

| Model | 8 images |
|---|---|
| 3.1 Flash-Lite | $0.28 |
| 2.5 Flash | $0.31 |
| 3.1 Flash | $0.55 |
| 3 Pro | $1.11 |

## 4. Image-by-image assessment

**Important caveat: these prompts produced labelled diagrams.** The test prompts don't include Pipeline 7's no-text rule, and they ask for "educational" or "medical" illustrations. As a result, **all 20 images contain text labels**, and 3 Pro also drew app or screen interfaces.

Production prompts forbid text, so the labels themselves would not appear in our videos. Even so, whether each label points at the right structure is a useful proxy for whether the model "understands" the anatomy. I judged mainly the drawn anatomy:
- chamber positions: the patient's right shows on the viewer's left
- the left ventricle wall is thicker than the right
- the vessel connections are correct
- blood colour: red for oxygen-rich, blue for oxygen-poor
- flow direction and valve positions

**This test cannot show how well each model obeys the no-text rule.**

### Image 1: Complete human heart
- **3.1 Flash-Lite:** realistic external heart with lungs on a dark background. Vessels are plausible and chamber sides are correct, though the four chambers are only implied because it isn't a cutaway. Many labels are right, plus one nonsense label ("Aortic Valtricle"). Good.
- **2.5 Flash:** clean heart in a ghosted body. **Wrong sides:** "Right atrium" is drawn on the viewer's right and "Left ventricle" on the viewer's left. Spelling errors ("PULMNARY", "ARERIES"). Poor.
- **3.1 Flash:** detailed cutaway showing all four chambers with valves, chordae and papillary muscles, the septum, a thick left ventricle wall, the aortic arch and its branches, plus the surrounding lungs, diaphragm and ribs. Labels are almost all correct. **Best of the four.**
- **3 Pro:** cutaway in a rib cage with lungs, trachea and flow arrows, with excellent drawing quality. But several labels point at the wrong structure ("Esophagus" and "Coronary vein/artery" point at vessels and lung). **It drew an app interface around the picture** (a "Heart" title bar, zoom slider and edit icons). Very good art, but not usable as a video frame.

### Image 2: Four chambers
- **3.1 Flash-Lite:** cutaway with right atrium, right ventricle, left atrium and left ventricle on the correct sides, a thicker left ventricle wall, and flow arrows. Labels are mostly correct. Very good.
- **2.5 Flash:** simplified cutaway. **"Right atrium" appears twice, and "Left atrium" points at a lower chamber.** Misspellings ("RIGHT VENCICLE"). Poor.
- **3.1 Flash:** cutaway with blue and red flow arrows through each chamber, inside a soft torso. Chamber anatomy is correct. Labelling errors: "Left Pulmonary Trunk", and the mitral and tricuspid valves are confused in one label. Very good.
- **3 Pro:** vintage textbook illustration inside the rib cage. The chambers are accurate and well proportioned, and the labels are correct and spelled correctly. One label is cut off at the bottom edge. Very good, though the "old print" look departs from the 3D style requested.

### Image 3: Blood circulation (heart and lungs, blue and red)
- **3.1 Flash-Lite:** full body loop with lungs, heart, capillary insets and both blood colours. The concept is clear, but some labels are vague ("Right Cavae") and a few arrows are ambiguous. Good.
- **2.5 Flash:** glowing heart and lungs. Arrows point in many directions with no clear pathway, and the labels are unreadable. Poor on adherence.
- **3.1 Flash:** best explanation of the pathway: vena cavae → right atrium → tricuspid valve → right ventricle → pulmonary valve → pulmonary artery → lungs → pulmonary veins → left atrium → mitral valve → left ventricle → aorta. Blue and red are correct throughout, with alveolus insets showing oxygen and CO₂ exchange. **Best of the four.**
- **3 Pro:** good glowing x-ray look with correct colours and plausible flow. **It drew the picture on a monitor or TV screen with a bezel** (a framing artifact). Good content, unusable framing.

### Image 4: Heart valves (one-way flow)
- **3.1 Flash-Lite:** two cutaway hearts with flow arrows. Several garbled labels ("Aortdae Tendineae", "HV", "EV"), and "Superior vena cava" is placed at the bottom of the heart where the inferior vena cava belongs. The flow is mostly right. Fair.
- **2.5 Flash:** an external heart, so the valves aren't actually visible, with a separate valve-icon chart. Many nonsense labels ("TRICCIP", "PULONTIC"). Poor.
- **3.1 Flash:** large cutaway with all four valves, chordae and papillary muscles, plus small systole and diastole insets. Strong teaching image. Errors: "Pulmonary Vein Veins", "Pulmonary/Arunk", and one footer says the tricuspid valve is "open during ventricular systole", which contradicts its own correct header. Very good.
- **3 Pro:** dramatic close-up drawn in a hand-drawn engraving style. Tricuspid, mitral and aortic valves are shown with flow arrows: blue from the right atrium to the right ventricle and up into the pulmonary artery, red from the left atrium to the left ventricle. Labels are correct. It frames only part of the heart and drifts away from "medical illustration" towards an art print. Very good accuracy, different style.

### Image 5: Contraction (cinematic)
- **3.1 Flash-Lite:** translucent glowing heart with blood colour inside. Labels are duplicated ("Aortic Valve" ×2, "Pulmonary Artery" pointing at the vena cava). The contraction is not obvious. Fair.
- **2.5 Flash:** red and blue streams leave the heart sideways as if they were external jets, which is not anatomical, and the labels are nonsense ("AOT VENICILE"). Poor.
- **3.1 Flash:** dark, cinematic heart in the chest. Red blood goes into the aorta, blue blood goes from the pulmonary artery to the lungs, and the left ventricle is lit. "Right atrium" is labelled twice. Very good, and well suited to video.
- **3 Pro:** most cinematic: a holographic heart with particle blood moving into the aorta (red) and the pulmonary artery (blue). It includes **a heads-up-display interface with ECG traces and on-screen titles**. Striking, but the interface is unwanted in our frames.

## 5. Scores (1–5; anatomical accuracy has the most weight)

| Criterion | 3.1 Flash-Lite | 2.5 Flash | 3.1 Flash | 3 Pro |
|---|---|---|---|---|
| 1 Anatomical accuracy | 3.5 | 1.5 | **4.5** | 4 |
| 2 Educational clarity | 3.5 | 2 | **5** | 3.5 |
| 3 Realism and detail | 3.5 | 3 | 4 | **4.5** |
| 4 Prompt adherence | 4 | 2 | **4.5** | 3 (interfaces, styles that drift from the prompt) |
| 5 Composition and framing | 4 | 3.5 | **4** | 2.5 (3 of 5 inside UI or screen frames) |
| 6 Colour accuracy (red/blue) | 4 | 2.5 | **5** | 4.5 |
| 7 Suitability for video animation | 4 | 3 | **4.5** | 3 |
| 8 Style consistency across the 5 images | 3.5 (dark vs light) | 3.5 | 3.5 (3D vs flat) | 2 (UI / engraving / x-ray / HUD) |
| 9 Speed | **5** (7 s) | 4 | 3.5 | 2 (22 s) |
| 10 Cost | **5** ($0.034) | 5 ($0.039) | 3.5 ($0.069) | 1.5 ($0.139) |

## 6. Strengths and weaknesses

- **3.1 Flash-Lite (production):**
  - Strengths: fastest and cheapest. Anatomy is mostly right and composition is clean.
  - Weaknesses: more label and detail errors in the complex images (valves, contraction), and less internal detail than 3.1 Flash.
- **2.5 Flash:**
  - Strengths: cheap, with a clean look.
  - Weaknesses: the most anatomical errors (chamber sides and labels swapped, flow not anatomical), and the weakest prompt adherence. Deprecated, and no 1K/16:9-exact output. **Not recommended.**
- **3.1 Flash:**
  - Strengths: the most consistently correct anatomy and blood-flow logic, the clearest teaching compositions, and correct red/blue use everywhere. It follows the prompt closely.
  - Weaknesses: twice the cost and twice as slow as Lite, and a few label slips.
- **3 Pro:**
  - Strengths: the best rendering quality and the strongest cinematic look, with labels spelled correctly.
  - Weaknesses: tends to place the picture inside app, monitor or HUD frames, and changes style from image to image. Some labels point at the wrong structure. Four times the cost and three times the latency of Lite.

## 7. Best model for educational anatomical illustrations
**`gemini-3.1-flash-image`.** It was the most accurate and clearest in 4 of the 5 prompts, and the best on circulation and valves, where scientific correctness matters most.

## 8. Best model for cinematic educational visuals
**`gemini-3-pro-image`** had the most cinematic rendering (contraction, circulation). But its interface and screen framing make it risky without prompt changes. Among the images usable as-is, **3.1 Flash's contraction image** is the best cinematic frame.

## 9. Overall recommendation (for your decision; nothing has been changed)
1. **Strongest candidate: `gemini-3.1-flash-image`.** It gives the best balance of accuracy, clarity and framing. It costs about +$0.035 per image (about +₹25 for a 1-minute video) and adds about 7 s per image.
2. **Keeping `gemini-3.1-flash-lite-image` is reasonable** if cost matters most. Its anatomy was mostly correct and the gap narrows on simpler subjects.
3. **Don't use 3 Pro as the default.** It costs 4× as much, is slower, and its framing artifacts would need prompt work. It could be an optional "premium" setting later.
4. **Don't use 2.5 Flash.** It is the least accurate and it is deprecated.

**Before switching**, I suggest a small check with the real Pipeline 7 prompt, which includes the style block and no-text rule. Generate 3–5 shots from an existing storyboard with 3.1 Flash, at about $0.20–0.35, and compare them with the Lite images already saved for those shots. This would confirm two things this test cannot show: that 3.1 Flash follows the no-text rule, and that it follows the style guide.

## Limitations of this assessment
- The scoring is my visual judgement, checked against standard heart anatomy. No extra LLM calls were used, as requested. One image per prompt per model is a small sample, and each model's output varies from run to run.
- The labels appeared because the test prompts had no no-text rule, so the label findings reflect understanding rather than production behaviour.
- Costs are calculated from token counts and list prices. Billing may differ slightly.
