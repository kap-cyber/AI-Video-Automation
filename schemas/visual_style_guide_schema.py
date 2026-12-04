from pydantic import BaseModel, Field


class VisualStyleGuide(BaseModel):
    """Pipeline 5 output: ONE visual identity for every image in the video.

    Written in English (Pipeline 6 writes English image prompts from it).
    It never contains per-scene descriptions, image prompts, camera moves,
    transitions or text overlays; those belong to Pipelines 6 and 7.
    List sizes are checked in code (pipelines/visual_style_guide.py), not with
    hard schema limits, so one extra item does not fail the whole call.
    """

    art_style: str = Field(
        min_length=1,
        description="One concrete still-image art style for the whole video, "
                    "based on the requested visual_style"
    )

    color_palette: list[str] = Field(
        min_length=1,
        description='4-6 colours, each written as "name #RRGGBB - where it is used"'
    )

    lighting_style: str = Field(
        min_length=1,
        description="Lighting characteristics used in every image"
    )

    environment_style: str = Field(
        min_length=1,
        description="The kind of backgrounds and environments; details may vary per scene"
    )

    visual_mood: str = Field(
        min_length=1,
        description="The overall emotional and visual atmosphere"
    )

    composition_guidelines: list[str] = Field(
        min_length=1,
        description="3-6 framing rules, including the frame orientation (16:9 or 9:16)"
    )

    consistency_rules: list[str] = Field(
        min_length=1,
        description="3-8 rules that keep every image consistent, including that "
                    "images contain no text, labels, logos or watermarks"
    )
