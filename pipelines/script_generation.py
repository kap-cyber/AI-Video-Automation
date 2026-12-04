import re

from groq import BadRequestError
from langchain_core.exceptions import OutputParserException
from langchain_core.runnables import RunnableLambda
from pydantic import ValidationError

from config.llm_config import get_groq_llm
from prompts.script_generation_prompt import script_generation_prompt
from schemas.research_report_schema import ResearchReport
from schemas.script_schema import VideoScript
from schemas.video_requirements_schema import VideoRequirements

# Workflow: about 120-140 spoken Hindi words per minute. One target (the
# midpoint) with a +-10% band keeps the spoken length close to the requested
# duration; a range like 120-140 x minutes let scripts run 40% long.
TARGET_WORDS_PER_MINUTE = 130
LENGTH_TOLERANCE = 0.10


class ScriptCheckError(ValueError):
    """The script broke a rule that can be checked in code (structure, length, language)."""


def is_bad_output_error(error: BaseException) -> bool:
    """Retry only malformed or invalid model output, never quota/auth/network errors."""
    if isinstance(error, (OutputParserException, ValidationError, ScriptCheckError)):
        return True
    return isinstance(error, BadRequestError) and "json_validate_failed" in str(error)


def word_target(minutes: int) -> int:
    return minutes * TARGET_WORDS_PER_MINUTE


def word_range(minutes: int) -> tuple[int, int]:
    """Allowed narration words: the target +-10% (5 min -> 585-715)."""
    target = word_target(minutes)
    return round(target * (1 - LENGTH_TOLERANCE)), round(target * (1 + LENGTH_TOLERANCE))


def scene_range(minutes: int) -> tuple[int, int]:
    """About 1-2 main scenes per minute, plus the introduction and conclusion."""
    return minutes + 2, 2 * minutes + 2


def format_report(report: ResearchReport) -> str:
    """The report's content as compact text: no source excerpts, IDs or status labels."""
    lines = [f"Topic: {report.topic}", f"Overview: {report.overview}", "", "Sections:"]
    lines += [f"- {s.title}: {s.explanation}" for s in report.sections]
    lines += ["", "Key facts:"] + [f"- {f.statement}" for f in report.key_facts]
    if report.examples:
        lines += ["", "Examples:"] + [f"- {e.example} (explains: {e.concept_explained})"
                                     for e in report.examples]
    if report.misconceptions:
        lines += ["", "Misconceptions:"] + [f"- Wrong: {m.misconception} | Correct: {m.correction}"
                                           for m in report.misconceptions]
    if report.uncertainties:
        lines += ["", "Uncertain or debated points:"] + [f"- {u}" for u in report.uncertainties]
    return "\n".join(lines)


def narration_words(script: VideoScript) -> int:
    return sum(len(s.narration.split()) for s in script.scenes)


def devanagari_share(text: str) -> float:
    """Share of letters that are Devanagari (vs Latin)."""
    hindi = len(re.findall(r"[ऀ-ॿ]", text))
    latin = len(re.findall(r"[A-Za-z]", text))
    return hindi / max(hindi + latin, 1)


def latin_words(text: str) -> list[str]:
    """Words written in Latin script (English, Hinglish or Roman Hindi)."""
    return re.findall(r"[A-Za-z][A-Za-z'-]*", text)


def all_script_text(script: VideoScript) -> str:
    """Every field the user will see or hear: title, scene titles, key messages, narration."""
    return " ".join([script.title, *(f"{s.scene_title} {s.key_message} {s.narration}"
                                     for s in script.scenes)])


# English wording is already rejected by the Latin-script rule
FORBIDDEN_IN_NARRATION = ["रिपोर्ट", "सत्यापित"]

# Characters a text-to-speech voice would read out or stumble over
VOICEOVER_SYMBOLS = set("_*#@/\\=<>{}[]|~^$%`")

# Audience words by category. Beginner phrases always name an audience.
# The other words also appear as normal content ("विशेषज्ञों का मानना है",
# "इंजीनियरों को संतुलन बनाना होता है"), so they only count when the
# narration ADDRESSES that group (see ADDRESS_PATTERNS).
BEGINNER_PHRASES = ["शुरुआती लोग", "शुरुआती दर्शक", "शुरुआत करने वाल", "नौसिखि", "बिगिनर",
                    "नए सीखने वाल"]
AUDIENCE_TERMS = {
    "beginners": BEGINNER_PHRASES,
    "students": ["छात्र", "विद्यार्थी", "विद्यार्थि"],
    "children": ["बच्च"],
    "experts/developers": ["डेवलपर", "प्रोग्रामर", "इंजीनियर", "विशेषज्ञ", "पेशेवर"],
}
# {T} = the audience word with any ending, e.g. डेवलपर्स, छात्रों
ADDRESS_PATTERNS = [
    r"{T}\s+के\s+लि[एये]",                              # "डेवलपर्स के लिए"
    r"(?:आप|हम)\s+(?:जैसे|सभी)\s+(?:\S+\s+)?{T}",        # "आप जैसे डेवलपर्स"
    r"आप\s+(?:\S+\s+){{0,2}}{T}\s+(?:हैं|हो)",           # "आप एक डेवलपर हैं"
    r"{T}\s+को[^।?!]{{0,120}}?(?:सक्षम|मदद|फ़ायदा|फायदा)",  # "डेवलपर्स को ... सक्षम बनाती है"
]


def target_audience_category(requirements: VideoRequirements) -> str:
    """Map the requested audience to one AUDIENCE_TERMS category."""
    text = f"{requirements.target_audience} {requirements.depth_level}".lower()
    if any(w in text for w in ["developer", "engineer", "programmer", "expert",
                               "professional", "experienced", "advanced"]):
        return "experts/developers"
    if "student" in text:
        return "students"
    if any(w in text for w in ["child", "kid"]):
        return "children"
    return "beginners"


def audience_mentions(narration: str, requirements: VideoRequirements) -> tuple[list, list]:
    """(other_audience, same_audience): audience words found in the narration.

    other_audience = the narration targets a DIFFERENT audience than requested.
    same_audience  = it names the requested audience, which the prompt forbids.
    """
    target = target_audience_category(requirements)
    other, same = [], []
    for category, terms in AUDIENCE_TERMS.items():
        for term in terms:
            word = re.escape(term) + r"\S*"
            if term in BEGINNER_PHRASES:
                found = term in narration
            else:
                found = any(re.search(p.format(T=word), narration) for p in ADDRESS_PATTERNS)
            if found:
                (same if category == target else other).append(f"{term} ({category})")
    return other, same


def voiceover_symbols(narration: str) -> list[str]:
    return sorted({c for c in narration if c in VOICEOVER_SYMBOLS})


def check_script(script: VideoScript, requirements: VideoRequirements) -> None:
    """Raise ScriptCheckError if the script breaks a rule we can check in code."""
    minutes = requirements.duration_minutes
    scenes = script.scenes
    numbers = [s.scene_number for s in scenes]
    if numbers != list(range(1, len(scenes) + 1)):
        raise ScriptCheckError(f"scene numbers must be 1..{len(scenes)} in order, got {numbers}")

    types = [s.scene_type for s in scenes]
    if types[0] != "introduction" or types[-1] != "conclusion" or \
            any(t != "main_content" for t in types[1:-1]):
        raise ScriptCheckError(
            "first scene must be the only introduction, last scene the only conclusion, "
            f"all others main_content; got {types}"
        )

    low, high = scene_range(minutes)
    if not low <= len(scenes) <= high:
        raise ScriptCheckError(f"need {low}-{high} scenes for {minutes} minutes, got {len(scenes)}")

    words = narration_words(script)
    w_low, w_high = word_range(minutes)
    if not w_low <= words <= w_high:
        raise ScriptCheckError(
            f"narration has {words} words; a {minutes}-minute video needs "
            f"{word_target(minutes)} words (allowed {w_low}-{w_high})"
        )

    # Hindi only: no Latin script anywhere (title, scene titles, key messages, narration)
    english = latin_words(all_script_text(script))
    if english:
        raise ScriptCheckError(
            "write everything in Devanagari Hindi only; translate or write these in "
            f"Devanagari: {sorted(set(english))[:15]}"
        )

    narration = " ".join(s.narration for s in scenes)
    found = [w for w in FORBIDDEN_IN_NARRATION if w in narration]
    if found:
        raise ScriptCheckError(f"narration must not mention {found}")

    other, same = audience_mentions(narration, requirements)
    if other:
        raise ScriptCheckError(
            f"narration targets a different audience {other}; requested: "
            f"{requirements.target_audience}"
        )
    if same:
        raise ScriptCheckError(f"narration must not name the audience: {same}")

    symbols = voiceover_symbols(narration)
    if symbols:
        raise ScriptCheckError(
            f"narration contains symbols a voiceover cannot read naturally: {symbols}; "
            "write them in words"
        )


def create_script_generation_chain(llm=None, max_attempts: int = 3, check_in_pipeline: bool = True):
    """Chain input: {"video_requirements": VideoRequirements JSON,
                     "research_report": ResearchReport JSON}.
    Output: VideoScript.

    `llm` is optional: by default the project model (Groq gpt-oss-20b) is used.
    Tests can pass another LangChain chat model (e.g. Gemini) instead.
    Tests that must save API quota use max_attempts=1 (exactly one LLM call)
    and check_in_pipeline=False (the draft is returned and checked offline).
    """

    if llm is None:
        # Step 1: Initialize LLM (Groq, low reasoning effort keeps output focused)
        llm = get_groq_llm(
            model="openai/gpt-oss-20b",
            temperature=0,
            reasoning_effort="low"
        )
        # Step 2: Enable structured output (strict: Groq rejects malformed JSON)
        structured_llm = llm.with_structured_output(
            VideoScript,
            method="json_schema",
            strict=True
        )
    else:
        # `strict` is a Groq option; other providers use their own JSON-schema mode
        structured_llm = llm.with_structured_output(VideoScript, method="json_schema")

    def write_script(inputs: dict) -> VideoScript:
        requirements = VideoRequirements.model_validate_json(inputs["video_requirements"])
        report = ResearchReport.model_validate_json(inputs["research_report"])
        minutes = requirements.duration_minutes
        w_low, w_high = word_range(minutes)
        s_low, s_high = scene_range(minutes)

        # Step 3: Write and check the script. A failed check is fed back to the
        # next attempt, because repeating the identical request repeats the mistake.
        feedback = {"text": ""}

        def draft_and_check(_):
            try:
                script = (script_generation_prompt | structured_llm).invoke({
                    "video_requirements": requirements.model_dump_json(),
                    "research_report": format_report(report),
                    "word_target": f"{word_target(minutes)} (between {w_low} and {w_high})",
                    "scene_count": f"{s_low}-{s_high}",
                    "feedback": feedback["text"],
                })
            except BadRequestError as error:
                if "json_validate_failed" in str(error):
                    feedback["text"] = ("\nYOUR PREVIOUS ATTEMPT WAS INVALID JSON for the schema. "
                                        "Close every list and string.\n")
                raise
            if not check_in_pipeline:
                return script  # caller checks it (e.g. tests, offline)
            try:
                check_script(script, requirements)
            except ScriptCheckError as error:
                feedback["text"] = f"\nYOUR PREVIOUS ATTEMPT WAS REJECTED: {error}. Fix this.\n"
                raise
            return script

        if max_attempts == 1:
            return draft_and_check(None)
        return RunnableLambda(draft_and_check).with_retry(
            retry_if_exception_type=is_bad_output_error,
            stop_after_attempt=max_attempts,
            wait_exponential_jitter=True
        ).invoke(None)

    return RunnableLambda(write_script)
