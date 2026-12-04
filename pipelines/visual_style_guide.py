import re

from groq import BadRequestError
from langchain_core.exceptions import OutputParserException
from langchain_core.runnables import RunnableLambda
from pydantic import ValidationError

from config.llm_config import get_groq_llm
from prompts.visual_style_guide_prompt import visual_style_guide_prompt
from schemas.research_report_schema import ResearchReport
from schemas.script_schema import VideoScript
from schemas.video_requirements_schema import VideoRequirements
from schemas.visual_style_guide_schema import VisualStyleGuide


class StyleGuideCheckError(ValueError):
    """The style guide broke a rule that can be checked in code."""


def is_bad_output_error(error: BaseException) -> bool:
    """Retry only malformed or invalid model output, never quota/auth/network errors."""
    if isinstance(error, (OutputParserException, ValidationError, StyleGuideCheckError)):
        return True
    return isinstance(error, BadRequestError) and "json_validate_failed" in str(error)


# ---------------- Compact inputs (save tokens) ----------------

REQUIREMENT_FIELDS = {"topic", "main_objective", "category", "target_audience",
                      "depth_level", "orientation", "visual_style", "tone"}


def frame_for(orientation: str) -> str:
    return "16:9 landscape" if orientation == "landscape" else "9:16 portrait"


def summarise_report(report: ResearchReport) -> str:
    """Only what shapes the look: overview, section titles, example subjects."""
    lines = [f"Overview: {report.overview}",
             "Sections: " + "; ".join(s.title for s in report.sections)]
    if report.examples:
        lines.append("Examples: " + "; ".join(e.example for e in report.examples))
    return "\n".join(lines)


def summarise_script(script: VideoScript) -> str:
    """Scene titles and key messages only (Hindi), not the full narration."""
    return "\n".join(f"{s.scene_number}. {s.scene_title}: {s.key_message}" for s in script.scenes)


# ---------------- Code checks ----------------

HEX_COLOUR = re.compile(r"#[0-9A-Fa-f]{6}\b")
DEVANAGARI = re.compile(r"[ऀ-ॿ]")

# Decisions that belong to Pipeline 6 (storyboard) or 7 (images), not to the style guide
OUT_OF_SCOPE = re.compile(
    r"\b(camera|zoom\w*|pan|panning|transitions?|fade\w*|cross-?fade|fonts?|typography|"
    r"scene \d+|shot \d+|image prompts?)\b",
    re.IGNORECASE,
)

# Composition rules MAY mention leaving room for the later zoom/pan (Ken Burns)
# animation, e.g. "generous negative space for effortless panning". They may
# NOT give actual camera-movement instructions ("zoom toward the subject",
# "pan left", anything about a camera).
ROOM_FOR_MOTION = re.compile(
    r"\b(space|room|margin|safe area|headroom|breathing|crop\w*)\b", re.IGNORECASE)
CAMERA_MOVEMENT = re.compile(
    r"\b(camera\w*|zoom\w*\s+(?:in|out|into|toward\w*|on|onto|to)\b|"
    r"pan\w*\s+(?:left|right|up|down|across|over|to)\b)",
    re.IGNORECASE)
MOTION_WORDS = re.compile(r"^(zoom\w*|pan|panning)$", re.IGNORECASE)

GENERIC_STYLE_WORDS = {"style", "visual", "clean", "simple", "with", "and", "the", "modern"}


def all_items(guide: VisualStyleGuide) -> list[str]:
    return [guide.art_style, *guide.color_palette, guide.lighting_style,
            guide.environment_style, guide.visual_mood,
            *guide.composition_guidelines, *guide.consistency_rules]


def all_text(guide: VisualStyleGuide) -> str:
    return " ".join(all_items(guide))


def out_of_scope_terms(item: str) -> set[str]:
    """Storyboard/camera/text-layout wording in one guide item.

    Zoom/pan wording is allowed only when the item is about leaving room for
    the later animation and gives no actual camera-movement instruction.
    """
    hits = {m.group(0).lower() for m in OUT_OF_SCOPE.finditer(item)}
    hits |= {m.group(0).lower() for m in CAMERA_MOVEMENT.finditer(item)}
    room_only = (hits and all(MOTION_WORDS.match(h) for h in hits)
                 and ROOM_FOR_MOTION.search(item) and not CAMERA_MOVEMENT.search(item))
    return set() if room_only else hits


def style_words(text: str) -> set[str]:
    """Significant words, compared by their first 5 letters (visualization ~ visual)."""
    return {w[:5] for w in re.findall(r"[a-z0-9]+", text.lower())
            if len(w) > 2 and w not in GENERIC_STYLE_WORDS}


def style_guide_problems(guide: VisualStyleGuide, requirements: VideoRequirements) -> list[str]:
    """Every rule the guide breaks (empty list = guide is fine)."""
    problems = []
    text = all_text(guide)

    if DEVANAGARI.search(text):
        problems.append("write the whole style guide in English (no Hindi/Devanagari)")

    if not 4 <= len(guide.color_palette) <= 6:
        problems.append(f"color_palette needs 4-6 colours, got {len(guide.color_palette)}")
    no_hex = [c for c in guide.color_palette if not HEX_COLOUR.search(c)]
    if no_hex:
        problems.append(f"every colour needs a #RRGGBB hex code; missing in {no_hex}")

    if not 3 <= len(guide.composition_guidelines) <= 6:
        problems.append(f"composition_guidelines needs 3-6 rules, "
                        f"got {len(guide.composition_guidelines)}")
    if not 3 <= len(guide.consistency_rules) <= 8:
        problems.append(f"consistency_rules needs 3-8 rules, got {len(guide.consistency_rules)}")

    composition = " ".join(guide.composition_guidelines).lower()
    expected = ["16:9", "landscape"] if requirements.orientation == "landscape" else ["9:16", "portrait"]
    if not any(e in composition for e in expected):
        problems.append(f"composition_guidelines must state the {frame_for(requirements.orientation)} frame")

    if not style_words(requirements.visual_style) & style_words(guide.art_style):
        problems.append(f"art_style must build on the requested visual style "
                        f"'{requirements.visual_style}', not replace it")

    if not any(w in " ".join(guide.consistency_rules).lower() for w in ["text", "label"]):
        problems.append("consistency_rules must say images contain no text, labels, "
                        "logos or watermarks")

    out_of_scope = sorted(set().union(*(out_of_scope_terms(i) for i in all_items(guide))))
    if out_of_scope:
        problems.append(f"remove storyboard/camera/text-layout decisions {out_of_scope}; "
                        "they belong to later pipelines")
    return problems


def check_style_guide(guide: VisualStyleGuide, requirements: VideoRequirements) -> None:
    """Raise StyleGuideCheckError listing ALL broken rules, so a retry can fix them together."""
    problems = style_guide_problems(guide, requirements)
    if problems:
        raise StyleGuideCheckError("; ".join(problems))


# ---------------- Chain ----------------

def create_visual_style_guide_chain(llm=None, max_attempts: int = 3, check_in_pipeline: bool = True):
    """Chain input: {"video_requirements": VideoRequirements JSON,
                     "research_report": ResearchReport JSON,
                     "video_script": VideoScript JSON}.
    Output: VisualStyleGuide.

    `llm` is optional: by default the project model (Groq gpt-oss-20b) is used.
    Tests can pass another LangChain chat model (e.g. Gemini) and use
    max_attempts=1, check_in_pipeline=False (one call; checks run offline).
    """

    if llm is None:
        # Step 1: Initialize LLM (Groq, low reasoning effort keeps output focused)
        llm = get_groq_llm(model="openai/gpt-oss-20b", temperature=0, reasoning_effort="low")
        # Step 2: Enable structured output (strict: Groq rejects malformed JSON)
        structured_llm = llm.with_structured_output(
            VisualStyleGuide, method="json_schema", strict=True
        )
    else:
        # `strict` is a Groq option; other providers use their own JSON-schema mode
        structured_llm = llm.with_structured_output(VisualStyleGuide, method="json_schema")

    def write_guide(inputs: dict) -> VisualStyleGuide:
        requirements = VideoRequirements.model_validate_json(inputs["video_requirements"])
        report = ResearchReport.model_validate_json(inputs["research_report"])
        script = VideoScript.model_validate_json(inputs["video_script"])

        # Step 3: Write and check the guide; a failed check is fed back to the next attempt
        feedback = {"text": ""}

        def draft_and_check(_):
            try:
                guide = (visual_style_guide_prompt | structured_llm).invoke({
                    "video_requirements": requirements.model_dump_json(include=REQUIREMENT_FIELDS),
                    "research_summary": summarise_report(report),
                    "script_summary": summarise_script(script),
                    "frame": frame_for(requirements.orientation),
                    "feedback": feedback["text"],
                })
            except BadRequestError as error:
                if "json_validate_failed" in str(error):
                    feedback["text"] = ("\nYOUR PREVIOUS ATTEMPT WAS INVALID JSON for the schema. "
                                        "Close every list and string.\n")
                raise
            if not check_in_pipeline:
                return guide  # caller checks it (e.g. tests, offline)
            try:
                check_style_guide(guide, requirements)
            except StyleGuideCheckError as error:
                feedback["text"] = f"\nYOUR PREVIOUS ATTEMPT WAS REJECTED: {error}. Fix all of these.\n"
                raise
            return guide

        if max_attempts == 1:
            return draft_and_check(None)
        return RunnableLambda(draft_and_check).with_retry(
            retry_if_exception_type=is_bad_output_error,
            stop_after_attempt=max_attempts,
            wait_exponential_jitter=True,
        ).invoke(None)

    return RunnableLambda(write_guide)
