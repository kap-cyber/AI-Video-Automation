from typing import Literal
from pydantic import BaseModel, Field


class VideoRequirements(BaseModel):
    """Structured requirements extracted from the user's video idea.

    Every field is required so the model must decide each value explicitly.
    The rules for choosing values when the user does not specify them
    live in prompts/video_requirements_prompt.py.
    """

    topic: str = Field(
        min_length=1,
        description="Main topic of the video, kept as close to the user's wording as possible"
    )

    main_objective: str = Field(
        min_length=1,
        description="One sentence describing what the viewer should learn or understand"
    )

    category: str = Field(
        min_length=1,
        description="Broad subject category, for example Science, Technology, History, Health"
    )

    key_points: list[str] = Field(
        min_length=1,
        max_length=10,
        description="Short list of the most important points the video must cover, "
                    "including every topic the user explicitly asked for"
    )

    narration_language: Literal["Hindi"] = Field(
        description="Narration language. The project currently supports Hindi only"
    )

    duration_minutes: int = Field(
        ge=1,
        le=15,
        description="Video duration in whole minutes (1-15). "
                    "Use the user's value if given, otherwise choose a suitable one"
    )

    target_audience: str = Field(
        min_length=1,
        description="Who the video is for, for example General audience, "
                    "School students, Experienced software developers"
    )

    depth_level: Literal["beginner", "intermediate", "advanced"] = Field(
        description="Content depth matching the target audience"
    )

    orientation: Literal["landscape", "portrait"] = Field(
        description="Video orientation: landscape (16:9) or portrait (9:16)"
    )

    visual_style: str = Field(
        min_length=1,
        description="One concrete visual style for the images, "
                    "for example 3D medical animation or flat 2D illustration"
    )

    tone: str = Field(
        min_length=1,
        description="Narration tone, for example Friendly and conversational"
    )

    examples_required: bool = Field(
        description="Whether the video should include real-world examples"
    )

    research_required: bool = Field(
        description="Whether factual research is needed before writing the script"
    )

    special_instructions: str | None = Field(
        description="Explicit user instructions not captured by other fields, "
                    "or null if there are none"
    )
