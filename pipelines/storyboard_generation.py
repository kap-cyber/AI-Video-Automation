import re

from groq import BadRequestError
from langchain_core.exceptions import OutputParserException
from langchain_core.runnables import RunnableLambda
from pydantic import ValidationError

from config.llm_config import get_groq_llm
from schemas.script_schema import VideoScript
from schemas.storyboard_schema import Storyboard, StoryboardDraft, StoryboardShot
from schemas.video_requirements_schema import VideoRequirements
from schemas.visual_style_guide_schema import VisualStyleGuide

# Same speaking rate as Pipeline 4 (130 Hindi words per minute)
WORDS_PER_SECOND = 130 / 60
# Phase 1 target: 6-12 s per shot, normally ONE sentence = one idea per image
TARGET_SHOT_SECONDS = (6, 12)
# Durations are estimates (words / 130 wpm), so shots up to 13 s are accepted.
# Multi-sentence shots above this fail; single long sentences are only warnings.
MAX_ACCEPTED_SHOT_SECONDS = 13


class StoryboardCheckError(ValueError):
    """The storyboard draft broke a rule that can be checked in code."""


def is_bad_output_error(error: BaseException) -> bool:
    """Retry only malformed or invalid model output, never quota/auth/network errors."""
    if isinstance(error, (OutputParserException, ValidationError, StoryboardCheckError)):
        return True
    return isinstance(error, BadRequestError) and "json_validate_failed" in str(error)


# ---------------- Sentences ----------------

SENTENCE_END = re.compile(r"(?<=[।?!])\s+")


def split_sentences(narration: str) -> list[str]:
    """Split Hindi narration after '।', '?' or '!' (the text itself is never changed)."""
    return [s.strip() for s in SENTENCE_END.split(narration.strip()) if s.strip()]


def scene_sentences(script: VideoScript) -> dict[int, list[str]]:
    return {s.scene_number: split_sentences(s.narration) for s in script.scenes}


def spoken_seconds(text: str) -> float:
    return len(text.split()) / WORDS_PER_SECOND


def numbered_script(script: VideoScript) -> str:
    """Prompt input: every sentence numbered within its scene, with its spoken length."""
    lines = []
    for number, sentences in scene_sentences(script).items():
        lines.append(f"SCENE {number} ({len(sentences)} sentences):")
        lines += [f"  {i}. ({spoken_seconds(s):.0f}s) {s}" for i, s in enumerate(sentences, 1)]
    return "\n".join(lines)


# ---------------- Checks ----------------

DEVANAGARI = re.compile(r"[ऀ-ॿ]")
HEX_COLOUR = re.compile(r"#[0-9A-Fa-f]{6}\b")
# Pipeline 7 adds the no-text rule and the style; image prompts must not mention either
TEXT_WORDS = re.compile(
    r"\b(text|labels?|labell?ed|captions?|subtitles?|words?|letters?|titles?|logos?|"
    r"watermarks?|typography)\b", re.IGNORECASE)


def shot_text(sentences: dict[int, list[str]], shot) -> str:
    return " ".join(sentences[shot.script_scene_number][shot.first_sentence - 1:shot.last_sentence])


def storyboard_problems(draft: StoryboardDraft, script: VideoScript,
                        style_guide: VisualStyleGuide | None = None) -> tuple[list[str], list[str]]:
    """(errors, warnings). Errors break a rule and should be fixed; warnings are
    flagged for review only (e.g. one sentence that is longer than a shot should be)."""
    errors, warnings = [], []
    sentences = scene_sentences(script)

    # --- Coverage: every sentence of every scene exactly once, in order ---
    order = [s.script_scene_number for s in draft.shots]
    if order != sorted(order):
        errors.append(f"shots must follow scene order, got scenes {order}")
    unknown = sorted(set(order) - set(sentences))
    if unknown:
        errors.append(f"shots refer to scenes that do not exist: {unknown}")

    for number, scene in sentences.items():
        shots = [s for s in draft.shots if s.script_scene_number == number]
        if not shots:
            errors.append(f"scene {number} has no shots")
            continue
        expected = 1
        for shot in shots:
            if shot.first_sentence > shot.last_sentence:
                errors.append(f"scene {number}: shot range {shot.first_sentence}-{shot.last_sentence} "
                              "is reversed")
            elif shot.first_sentence < expected:
                errors.append(f"scene {number}: sentences {shot.first_sentence}-{expected - 1} "
                              "are used twice (overlap)")
            elif shot.first_sentence > expected:
                errors.append(f"scene {number}: sentences {expected}-{shot.first_sentence - 1} "
                              "are missing (gap)")
            expected = max(expected, shot.last_sentence + 1)
        if expected - 1 > len(scene):
            errors.append(f"scene {number} has only {len(scene)} sentences, "
                          f"but shots go up to {expected - 1}")
        elif expected - 1 < len(scene):
            errors.append(f"scene {number}: sentences {expected}-{len(scene)} are missing at the end")

    if errors:  # ranges are unreliable, so skip the per-shot checks
        return errors, warnings

    # --- Per shot ---
    style_phrase = style_guide.art_style.lower() if style_guide else None
    for i, shot in enumerate(draft.shots, 1):
        seconds = spoken_seconds(shot_text(sentences, shot))
        n_sentences = shot.last_sentence - shot.first_sentence + 1
        if seconds > MAX_ACCEPTED_SHOT_SECONDS:
            if n_sentences > 1:
                errors.append(f"shot {i} groups {n_sentences} sentences into {seconds:.1f}s; "
                              f"keep shots at {TARGET_SHOT_SECONDS[1]}s or less "
                              f"(up to {MAX_ACCEPTED_SHOT_SECONDS}s accepted)")
            else:
                warnings.append(f"shot {i} (scene {shot.script_scene_number}, sentence "
                                f"{shot.first_sentence}) is one long sentence of {seconds:.1f}s")

        for field in ("image_prompt", "visual_description"):
            if DEVANAGARI.search(getattr(shot, field)):
                errors.append(f"shot {i}: {field} must be in English")
        text_words = sorted({m.group(0).lower() for m in TEXT_WORDS.finditer(shot.image_prompt)})
        if text_words:
            errors.append(f"shot {i}: image_prompt must not mention {text_words} "
                          "(the no-text rule is added later)")
        if HEX_COLOUR.search(shot.image_prompt) or (style_phrase and style_phrase in shot.image_prompt.lower()):
            errors.append(f"shot {i}: image_prompt must not repeat the style guide (added later)")
        description = shot.visual_description
        if len(re.findall(r"[.!?](?:\s|$)", description)) > 1 or len(description.split()) > 30:
            errors.append(f"shot {i}: visual_description must be one short sentence")
        errors += [f"shot {i}: {p}" for p in visual_plan_problems(shot, n_sentences)]
    return errors, warnings


def visual_plan_problems(shot, n_sentences: int) -> list[str]:
    """Phase 1 visual-planning rules for one shot draft."""
    problems = []
    if not shot.key_concept.strip():
        problems.append("key_concept is missing (the one idea the image must show)")
    elif len(shot.key_concept.split()) > 20:
        problems.append("key_concept must be short (one idea, 20 words or fewer)")
    if not 1 <= len(shot.must_show) <= 4:
        problems.append(f"must_show needs 1-4 items, got {len(shot.must_show)}")
    if len(shot.must_avoid) > 3:
        problems.append(f"must_avoid allows at most 3 items, got {len(shot.must_avoid)}")
    texts = [shot.key_concept, *shot.must_show, *shot.must_avoid, *(f.label for f in shot.focus_points)]
    if any(DEVANAGARI.search(t) for t in texts):
        problems.append("key_concept, must_show, must_avoid and focus labels must be in English")
    asked_text = sorted({m.group(0).lower() for t in [shot.key_concept, *shot.must_show]
                         for m in TEXT_WORDS.finditer(t)})
    if asked_text:
        problems.append(f"key_concept/must_show must not ask for {asked_text} (no text in images)")
    labels = [f.label.strip().lower() for f in shot.focus_points]
    if not 1 <= len(labels) <= 3:
        problems.append(f"focus_points needs 1-3 items, got {len(labels)}")
    if len(labels) != len(set(labels)):
        problems.append("focus_points labels must be unique")
    if shot.animation is None:
        problems.append("animation is missing")
    if shot.animation == "focus_sequence":
        if len(labels) < 2:
            problems.append("focus_sequence needs at least 2 focus_points")
        sentences = [b.sentence for b in shot.beats]
        if sentences and (sentences != sorted(set(sentences)) or max(sentences) > n_sentences):
            problems.append(f"beats must use increasing sentence numbers 1-{n_sentences} of this shot")
        unknown = sorted({b.focus for b in shot.beats if b.focus.strip().lower() not in labels})
        if unknown:
            problems.append(f"beats refer to unknown focus points {unknown}")
    elif shot.beats:
        problems.append("beats are only used with animation focus_sequence")
    return problems


# ---------------- Assembly ----------------

def assemble_storyboard(draft: StoryboardDraft, script: VideoScript) -> Storyboard:
    """Final workflow Storyboard. Code sets narration_segment (exact script
    sentences), shot_id, estimated_duration_seconds and the last transition."""
    sentences = scene_sentences(script)
    shots = []
    for i, shot in enumerate(draft.shots, 1):
        narration = shot_text(sentences, shot)
        shots.append(StoryboardShot(
            shot_id=f"SHOT_{i:03d}",
            script_scene_number=shot.script_scene_number,
            narration_segment=narration,
            visual_description=shot.visual_description,
            image_prompt=shot.image_prompt,
            camera_movement=shot.camera_movement,
            transition="none" if i == len(draft.shots) else shot.transition,
            estimated_duration_seconds=round(spoken_seconds(narration), 1),
            key_concept=shot.key_concept,
            must_show=shot.must_show,
            must_avoid=shot.must_avoid,
            focus_points=shot.focus_points,
            animation=shot.animation,
            beats=shot.beats,
        ))
    return Storyboard(shots=shots)


# ---------------- Chain ----------------

REQUIREMENT_FIELDS = {"topic", "target_audience", "depth_level", "orientation", "tone"}


def style_context(guide: VisualStyleGuide) -> str:
    """Enough of the style guide to choose subjects and settings (not to restate it)."""
    return "\n".join([f"Art style: {guide.art_style}",
                      f"Environment: {guide.environment_style}",
                      "Consistency: " + " ".join(guide.consistency_rules)])


def create_storyboard_chain(llm=None, max_attempts: int = 3, check_in_pipeline: bool = True):
    """Chain input: {"video_requirements": VideoRequirements JSON,
                     "video_script": VideoScript JSON,
                     "visual_style_guide": VisualStyleGuide JSON}.
    Output: Storyboard (workflow fields).

    `llm` is optional: by default the project model (Groq gpt-oss-20b) is used.
    Tests can pass another LangChain chat model (e.g. Gemini) and use
    max_attempts=1, check_in_pipeline=False (one call; checks run offline).
    With check_in_pipeline=False the raw StoryboardDraft is returned so the
    caller can check it before assembly.
    """
    from prompts.storyboard_prompt import storyboard_prompt

    if llm is None:
        # Step 1: Initialize LLM (Groq, low reasoning effort keeps output focused)
        llm = get_groq_llm(model="openai/gpt-oss-20b", temperature=0, reasoning_effort="low")
        # Step 2: Enable structured output (strict: Groq rejects malformed JSON)
        structured_llm = llm.with_structured_output(StoryboardDraft, method="json_schema", strict=True)
    else:
        # `strict` is a Groq option; other providers use their own JSON-schema mode
        structured_llm = llm.with_structured_output(StoryboardDraft, method="json_schema")

    def write_storyboard(inputs: dict):
        requirements = VideoRequirements.model_validate_json(inputs["video_requirements"])
        script = VideoScript.model_validate_json(inputs["video_script"])
        guide = VisualStyleGuide.model_validate_json(inputs["visual_style_guide"])

        # Step 3: Draft, check, assemble; a failed check is fed back to the next attempt
        feedback = {"text": ""}

        def draft_and_check(_):
            try:
                draft = (storyboard_prompt | structured_llm).invoke({
                    "video_requirements": requirements.model_dump_json(include=REQUIREMENT_FIELDS),
                    "style_context": style_context(guide),
                    "numbered_script": numbered_script(script),
                    "min_seconds": TARGET_SHOT_SECONDS[0],
                    "max_seconds": TARGET_SHOT_SECONDS[1],
                    "feedback": feedback["text"],
                })
            except BadRequestError as error:
                if "json_validate_failed" in str(error):
                    feedback["text"] = ("\nYOUR PREVIOUS ATTEMPT WAS INVALID JSON for the schema. "
                                        "Close every list and string.\n")
                raise
            if not check_in_pipeline:
                return draft  # caller checks and assembles it (e.g. tests, offline)
            errors, _warnings = storyboard_problems(draft, script, guide)
            if errors:
                feedback["text"] = ("\nYOUR PREVIOUS ATTEMPT WAS REJECTED: " + "; ".join(errors)
                                    + ". Fix all of these.\n")
                raise StoryboardCheckError("; ".join(errors))
            return assemble_storyboard(draft, script)

        if max_attempts == 1:
            return draft_and_check(None)
        return RunnableLambda(draft_and_check).with_retry(
            retry_if_exception_type=is_bad_output_error,
            stop_after_attempt=max_attempts,
            wait_exponential_jitter=True,
        ).invoke(None)

    return RunnableLambda(write_storyboard)
