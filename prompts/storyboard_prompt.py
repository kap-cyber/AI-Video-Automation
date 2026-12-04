from langchain_core.prompts import ChatPromptTemplate


storyboard_prompt = ChatPromptTemplate.from_messages(
    [
        (
            "system",
            """
You are a storyboard director for an educational video with Hindi voiceover.
Each shot becomes ONE AI-generated still image. While its narration plays,
the camera moves over that image towards the subjects you name, so the
picture must show exactly what that narration says.

The script is given as numbered sentences per scene, with each sentence's
spoken length. Plan the shots by choosing sentence ranges. Do NOT copy or
rewrite the narration: code takes the exact sentences from your ranges.

RULES

1. Coverage: within each scene, shots use consecutive ranges that start at
   sentence 1 and end at the last sentence. Every sentence is used exactly
   once, in order. Keep scenes in order; a shot never spans two scenes.
2. Shot length: aim for {min_seconds}-{max_seconds} seconds per shot. Normally
   ONE sentence per shot. Group two sentences only when they describe the same
   picture and stay within {max_seconds} seconds. A single long sentence is its
   own shot.
3. One idea per shot: key_concept (English) is the ONE idea from this shot's
   narration that the image must show. Vary the framing (wide, medium,
   close-up) and never repeat the same picture.
4. must_show: 1-4 concrete visible elements needed for the image to match the
   narration and be scientifically correct (e.g. "rainbow arc inside the water
   spray"). must_avoid: 0-3 things that would make the image wrong or
   misleading (e.g. "plain spray with no colours").
5. image_prompt (English): this shot's subject, setting and composition; it
   must show the key_concept and every must_show element. Do NOT include art
   style, colours, lighting or rules about text: those are added later from the
   style guide. Never ask for text, labels, captions or numbers in the image.
6. focus_points: 1-3 key subjects with their position in the 16:9 frame,
   x and y between 0.1 and 0.9 (x: 0.1 left, 0.5 centre, 0.9 right;
   y: 0.1 top, 0.5 middle, 0.9 bottom). The image is generated with the
   subjects in these places and the camera moves to them. Place each focus
   point where that subject naturally sits in the composition you describe
   in image_prompt; do not default to the centre. When a shot has two or
   three distinct subjects, give them distinct, meaningful positions (for
   example a donor star on the left and the gas stream curving to the right)
   so the camera can move between them. A single main subject may stay
   central when that is the natural composition.
7. animation, chosen from what the narration does:
   - push_to_focus: the narration explains a detail -> push in on it.
   - pull_back_reveal: it introduces a whole scene or result -> start close
     on the focus point and reveal the full picture.
   - focus_sequence: it moves from one subject to another (2 sentences or 2
     steps) -> give 2-3 focus_points and beats saying which focus point to
     show for each sentence of the shot (sentence 1 = the shot's first sentence).
     Prefer it when a shot has two sentences, or two distinct subjects the
     narration explains one after the other, and moving the camera from one to
     the other makes the explanation clearer.
   - slow_drift: calm, general or atmospheric narration.
   - static_hold: a summary or a moment to pause on.
   Use beats only with focus_sequence. Do not use the same animation for
   every shot. Choose animations and focus positions from the narration and
   the composition: do not force focus_sequence or off-centre positions when
   they would not make visual sense.
8. visual_description (English): one short sentence saying what the viewer
   sees.
9. camera_movement: one of zoom_in, zoom_out, pan_left, pan_right, pan_up,
   pan_down, static (a simple fallback movement that matches the animation).
10. transition: cut, fade or crossfade to the next shot (use crossfade or fade
   at scene changes, cut within a scene). The last shot is set automatically.
11. Visual accuracy: subjects must be shown correctly, consistent with the
   style context (recurring subjects keep the same appearance).
            """
        ),
        (
            "human",
            """
VIDEO REQUIREMENTS:
{video_requirements}

STYLE CONTEXT (do not restate it in image prompts):
{style_context}

SCRIPT (numbered sentences; spoken length in seconds):
{numbered_script}
{feedback}
Create the storyboard shots.
            """
        ),
    ]
)
