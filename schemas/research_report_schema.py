from typing import Literal

from pydantic import BaseModel, Field

# V1 citation rule:
#   source_ids = IDs of provided Wikipedia sources whose excerpt passed a
#   WORD-MATCHING relevance check in code (pipelines/research_report.py).
#   Word matching is NOT fact verification: a cited claim can still be wrong.
#   Every claim is therefore labelled UNVERIFIED and needs manual review.
#   An EMPTY list means no relevant source was found for the claim.
# Sections only carry related_source_ids: sources on the same subject.
# V2 idea: an LLM-based claim check (see docs/v2_improvements.md).

UNVERIFIED = "Unverified — requires manual review"

SOURCE_IDS_DESCRIPTION = (
    "IDs of the provided sources whose excerpt states this item. "
    "Empty list if it is based only on your own knowledge"
)


class ReportSection(BaseModel):
    title: str = Field(min_length=1, description="Key area from the research plan")
    explanation: str = Field(
        min_length=1,
        description="Clear explanation of this key area at the requested depth"
    )
    question_numbers: list[int] = Field(
        description="Numbers of the research questions this section answers"
    )
    # Sections are long, so a short excerpt can never verify all of them.
    # These are RELATED sources only; verified claims live in key_facts.
    related_source_ids: list[int] = Field(
        description="IDs of provided sources on the same subject as this section. "
                    "This does not mean every sentence is verified. Empty if none"
    )


class KeyFact(BaseModel):
    statement: str = Field(min_length=1, description="One important, accurate fact")
    source_ids: list[int] = Field(description=SOURCE_IDS_DESCRIPTION)


class ReportExample(BaseModel):
    example: str = Field(min_length=1, description="A concrete real-world example or analogy")
    concept_explained: str = Field(min_length=1, description="The concept this example explains")
    source_ids: list[int] = Field(description=SOURCE_IDS_DESCRIPTION)


class Misconception(BaseModel):
    misconception: str = Field(min_length=1, description="The wrong belief")
    correction: str = Field(min_length=1, description="What is actually true and why")
    source_ids: list[int] = Field(description=SOURCE_IDS_DESCRIPTION)


class ResearchReportDraft(BaseModel):
    """The part of the report written by the LLM (structured output schema)."""

    topic: str = Field(min_length=1, description="Topic of the video")
    overview: str = Field(min_length=1, description="2-3 sentence summary of the topic")
    sections: list[ReportSection] = Field(
        min_length=1,
        description="One section per key area of the research plan, in plan order"
    )
    key_facts: list[KeyFact] = Field(
        min_length=1,
        description="The most important facts the video should state"
    )
    examples: list[ReportExample] = Field(
        description="Examples for the video. Empty list if examples are not required"
    )
    misconceptions: list[Misconception] = Field(
        description="Misconceptions to correct. Empty list if none are relevant"
    )
    uncertainties: list[str] = Field(
        description="Points that are uncertain, disputed or still being researched. "
                    "Empty list if none"
    )


class Source(BaseModel):
    id: int
    title: str
    url: str
    excerpt: str


# Final-output versions of the claims: the same fields plus a status that
# code sets and that can only ever be UNVERIFIED in V1 (not written by the LLM).

class LabelledKeyFact(KeyFact):
    status: Literal["Unverified — requires manual review"] = UNVERIFIED


class LabelledExample(ReportExample):
    status: Literal["Unverified — requires manual review"] = UNVERIFIED


class LabelledMisconception(Misconception):
    status: Literal["Unverified — requires manual review"] = UNVERIFIED


class ResearchReport(ResearchReportDraft):
    """Final Pipeline 3 output: the LLM draft plus the sources it was given.

    `sources` is filled by code (never by the LLM), so every cited ID can be
    traced to a real Wikipedia excerpt. Every claim carries
    status = "Unverified — requires manual review".
    """

    key_facts: list[LabelledKeyFact] = Field(min_length=1)
    examples: list[LabelledExample]
    misconceptions: list[LabelledMisconception]
    sources: list[Source] = Field(description="Wikipedia sources provided to the model")
