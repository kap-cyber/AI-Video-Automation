from langchain_core.prompts import ChatPromptTemplate


visual_style_guide_prompt = ChatPromptTemplate.from_messages(
    [
        (
            "system",
            """
You are the visual director for an educational video.

Create ONE Visual Style Guide that every image in the video will follow.
The images are AI-generated STILL images, later animated with simple zoom
and pan, with Hindi voiceover. Write the guide in English.

RULES

1. Art style: build on the requested visual_style. Do not replace it with
   a different style; make it concrete for still images (e.g. "3D anatomical
   animation" -> "clean 3D-rendered anatomical illustration").
2. Colour palette: 4-6 colours that suit the topic, each written as
   "name #RRGGBB - where it is used".
3. Lighting, environment and mood: one clear, specific description each.
   Environments may vary from scene to scene; the overall look may not.
4. Composition guidelines: 3-6 rules. State that every image is composed
   for a {frame} frame, with one clear focal subject.
5. Consistency rules: 3-8 rules that keep the same art style, palette,
   lighting and appearance of recurring subjects across all images.
   Always include: images contain no text, labels, numbers, logos or
   watermarks. Diagram-like styles must work without labels.
6. Accuracy: subjects must be shown in a scientifically accurate way.
7. Boundaries: do NOT write scene-by-scene descriptions, image prompts,
   camera moves, zoom or pan, transitions, fonts or text layout. Later
   steps decide those.
            """
        ),
        (
            "human",
            """
VIDEO REQUIREMENTS:
{video_requirements}

RESEARCH SUMMARY:
{research_summary}

SCRIPT SCENES (Hindi titles and key messages):
{script_summary}
{feedback}
Create the Visual Style Guide.
            """
        ),
    ]
)
