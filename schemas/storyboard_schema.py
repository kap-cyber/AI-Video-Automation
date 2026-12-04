from pydantic import BaseModel, Field, model_serializer
from typing import Literal

CameraMovement = Literal[
    "zoom_in",
    "zoom_out",
    "pan_left",
    "pan_right",
    "pan_up",
    "pan_down",
    "static"
]

Transition = Literal[
    "cut",
    "fade",
    "crossfade",
    "none"
]

# Phase 1 visual planning: how Video Assembly animates the still image
Animation = Literal[
    "push_to_focus",      # hold, then eased push-in onto the main focus point
    "pull_back_reveal",   # start close on the focus point, ease out to the full scene
    "focus_sequence",     # move between focus points, one per narration sentence
    "slow_drift",         # gentle eased drift towards the focus point
    "static_hold",        # almost still (very slow breathing zoom)
]


class FocusPoint(BaseModel):
    label: str = Field(min_length=1, description="Short English name of a key subject in the image")
    x: float = Field(ge=0.1, le=0.9,
                     description="Horizontal centre of that subject in the frame: 0.1 left, 0.5 centre, 0.9 right")
    y: float = Field(ge=0.1, le=0.9,
                     description="Vertical centre of that subject in the frame: 0.1 top, 0.5 middle, 0.9 bottom")


class Beat(BaseModel):
    sentence: int = Field(ge=1, description="Sentence number within this shot (1 = the shot's first sentence)")
    focus: str = Field(min_length=1, description="Label of the focus point to show while that sentence is spoken")


# New Phase 1 fields; optional so storyboards made before Phase 1 stay valid
PHASE1_FIELDS = ("key_concept", "must_show", "must_avoid", "focus_points", "animation", "beats")


# ---------------- Final output (workflow fields + optional Phase 1 fields) ----------------

class StoryboardShot(BaseModel):

    shot_id: str = Field(
        pattern=r"^SHOT_\d{3}$",
        description="Unique shot ID in format SHOT_001, SHOT_002, etc."
    )

    script_scene_number: int = Field(
        ge=1,
        description="The script scene number this shot belongs to"
    )

    narration_segment: str = Field(
        min_length=1,
        description="Exact narration segment from the original script assigned to this shot"
    )

    visual_description: str = Field(
        min_length=1,
        description="Detailed description of what viewers will see in this shot"
    )

    image_prompt: str = Field(
        min_length=1,
        description="Detailed English prompt for generating the AI image for this shot"
    )

    camera_movement: CameraMovement = Field(
        description="Camera movement suitable for animating a still image"
    )

    transition: Transition = Field(
        description="Transition from this shot to the next shot"
    )

    estimated_duration_seconds: float = Field(
        gt=0,
        description="Estimated duration of this shot in seconds"
    )

    # --- Phase 1 (optional; empty/None = planned before Phase 1) ---
    key_concept: str = Field(default="", description="The single idea this shot must show (English)")
    must_show: list[str] = Field(default_factory=list, description="Elements that must be visible")
    must_avoid: list[str] = Field(default_factory=list, description="Things that would be wrong in the image")
    focus_points: list[FocusPoint] = Field(default_factory=list, description="Where key subjects sit in the frame")
    animation: Animation | None = Field(default=None, description="How Video Assembly animates this shot")
    beats: list[Beat] = Field(default_factory=list, description="focus_sequence: focus point per sentence")

    @model_serializer(mode="wrap")
    def _omit_unset_phase1(self, handler):
        """Leave Phase 1 fields out while they are empty, so storyboards made before
        Phase 1 serialise (and hash, see Pipeline 9) exactly as before."""
        data = handler(self)
        for field in PHASE1_FIELDS:
            if field in data and not data[field]:
                del data[field]
        return data


class Storyboard(BaseModel):

    shots: list[StoryboardShot] = Field(
        description="All storyboard shots in sequential order"
    )


# ---------------- What the LLM writes (Pipeline 6 V1) ----------------
# The model only picks sentence ranges; code builds narration_segment from the
# original script (exact by construction), plus shot_id, the duration estimate
# and the final transition. See pipelines/storyboard_generation.py.

class ShotDraft(BaseModel):
    script_scene_number: int = Field(ge=1, description="Script scene this shot belongs to")

    first_sentence: int = Field(
        ge=1, description="Number of the first sentence of this shot within its scene"
    )

    last_sentence: int = Field(
        ge=1, description="Number of the last sentence of this shot within its scene"
    )

    visual_description: str = Field(
        min_length=1, description="One short English sentence: what the viewer sees"
    )

    image_prompt: str = Field(
        min_length=1,
        description="English prompt with only this shot's subject, setting and "
                    "composition (no art style, colours or text rules)"
    )

    camera_movement: CameraMovement = Field(
        description="Movement used to animate the still image"
    )

    transition: Transition = Field(description="Transition from this shot to the next shot")

    # --- Phase 1 visual planning (defaults keep drafts saved before Phase 1 loadable;
    # the storyboard checks require them for new drafts) ---
    key_concept: str = Field(
        default="", description="The ONE idea from this shot's narration that the image must show (English)")
    must_show: list[str] = Field(
        default_factory=list, description="1-4 concrete elements that must be visible for the image to be correct")
    must_avoid: list[str] = Field(
        default_factory=list, description="0-3 things that would make the image wrong or misleading")
    focus_points: list[FocusPoint] = Field(
        default_factory=list, description="1-3 key subjects and where they sit in the frame")
    animation: Animation | None = Field(
        default=None, description="How the still image is animated, chosen from what the narration says")
    beats: list[Beat] = Field(
        default_factory=list, description="Only for focus_sequence: which focus point to show for each sentence")


class StoryboardDraft(BaseModel):
    shots: list[ShotDraft] = Field(
        min_length=1, description="All shots in order, scene by scene"
    )
