from pydantic import BaseModel, Field


class ResearchPlan(BaseModel):
    """Research plan created from VideoRequirements.

    It tells the Research Report pipeline what to research. Per the workflow,
    the Research Report also receives VideoRequirements directly, so audience,
    depth, tone and special instructions are NOT copied here.
    Every field is required so no value is silently defaulted. List sizes are
    guided by the prompt (workflow ranges) and checked by the tests, not hard
    limits here, so one extra item does not fail the whole call. Lists that may
    legitimately be empty (examples, misconceptions) must still be returned.
    All values are in English.
    """

    topic: str = Field(
        min_length=1,
        description="Topic copied from the video requirements"
    )

    objective: str = Field(
        min_length=1,
        description="What the research must enable the video to teach, "
                    "based on the requirements' main_objective"
    )

    video_duration_minutes: int = Field(
        ge=1,
        le=15,
        description="Video duration copied from the video requirements"
    )

    key_areas: list[str] = Field(
        min_length=2,
        description="Main subject areas the report must cover, "
                    "including every requested key point"
    )

    important_facts_to_cover: list[str] = Field(
        min_length=1,
        description="Specific facts, concepts, mechanisms or comparisons the report "
                    "must explain or verify. Name what to find; do not state "
                    "unverified numbers or dates"
    )

    examples_to_research: list[str] = Field(
        description="Concrete real-world examples or analogies to research. "
                    "Empty list if examples are not required"
    )

    misconceptions_to_clarify: list[str] = Field(
        description="Common misconceptions the report should correct. "
                    "Empty list if none are relevant"
    )

    # Keep this field LAST. gpt-oss-20b often failed to close this list
    # (items end with "?") and wrote the following fields inside it,
    # producing malformed JSON. With nothing after it, that cannot happen.
    research_questions: list[str] = Field(
        min_length=2,
        description="Topic-specific questions the research report must answer, "
                    "in a logical learning order"
    )
