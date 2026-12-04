from pydantic import BaseModel, Field
from typing import Literal


class ScriptScene(BaseModel):
    scene_number: int = Field(
        ge=1,
        description="Sequential scene number starting from 1"
    )

    scene_title: str = Field(
        min_length=1,
        description="Short Hindi title describing the scene, in Devanagari"
    )

    scene_type: Literal[
        "introduction",
        "main_content",
        "conclusion"
    ] = Field(
        description="Scene category"
    )

    narration: str = Field(
        min_length=1,
        description="Complete Hindi voiceover narration for this scene, in Devanagari only"
    )

    key_message: str = Field(
        min_length=1,
        description="The main idea viewers should understand from this scene, in Hindi (Devanagari)"
    )


class VideoScript(BaseModel):
    """Pipeline 4 output.

    Everything (title, scene titles, key messages, narration) is natural Hindi
    in Devanagari script only: no English, Hinglish or Roman Hindi.
    """

    title: str = Field(
        min_length=1,
        description="Hindi title of the educational video, in Devanagari"
    )

    language: Literal["Hindi"] = Field(
        description="Narration language"
    )

    scenes: list[ScriptScene] = Field(
        min_length=3,
        description="All scenes of the video in sequential order: "
                    "one introduction, main_content scenes, one conclusion"
    )
