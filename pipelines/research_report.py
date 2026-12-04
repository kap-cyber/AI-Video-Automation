import re

from groq import BadRequestError
from langchain_core.exceptions import OutputParserException
from langchain_core.runnables import RunnableLambda
from pydantic import ValidationError

from config.llm_config import get_groq_llm
from prompts.research_report_prompt import research_report_prompt
from schemas.research_report_schema import ResearchReport, ResearchReportDraft
from schemas.research_schema import ResearchPlan
from schemas.video_requirements_schema import VideoRequirements
from tools.wikipedia_research import collect_sources


class ReportCheckError(ValueError):
    """The report broke a rule that can be checked in code (bad citation, missing answer)."""


def is_bad_output_error(error: BaseException) -> bool:
    """Retry only malformed or invalid model output.

    Quota, rate-limit, auth and network errors are not retried here:
    a new attempt cannot fix them and only wastes tokens.
    """
    if isinstance(error, (OutputParserException, ValidationError, ReportCheckError)):
        return True
    # Groq strict mode rejects output that does not match the schema
    return isinstance(error, BadRequestError) and "json_validate_failed" in str(error)


def format_plan(plan: ResearchPlan) -> str:
    """Plan as plain text with numbered research questions (fewer tokens than JSON)."""
    lines = [
        f"Topic: {plan.topic}",
        f"Objective: {plan.objective}",
        f"Duration: {plan.video_duration_minutes} minutes",
        f"Research questions (answer ALL {len(plan.research_questions)}; every number "
        f"1-{len(plan.research_questions)} must appear in some section's question_numbers):",
        *[f"  {i}. {q}" for i, q in enumerate(plan.research_questions, 1)],
        "Key areas: " + "; ".join(plan.key_areas),
        "Facts to cover: " + "; ".join(plan.important_facts_to_cover),
        "Examples to research: " + ("; ".join(plan.examples_to_research) or "none"),
        "Misconceptions to clarify: " + ("; ".join(plan.misconceptions_to_clarify) or "none"),
    ]
    return "\n".join(lines)


def format_sources(sources: list[dict]) -> str:
    if not sources:
        return "No sources available. Use empty source_ids for every item."
    return "\n\n".join(f"[{s['id']}] {s['title']}: {s['excerpt']}" for s in sources)


STOPWORDS = {
    "the", "and", "for", "are", "how", "what", "why", "does", "with", "from", "into",
    "that", "this", "its", "their", "they", "which", "when", "can", "has", "have",
    "was", "were", "been", "being", "each", "more", "than", "also", "such", "other",
}


def content_words(text: str) -> set[str]:
    return {w for w in re.findall(r"[a-z]+", text.lower()) if len(w) > 3 and w not in STOPWORDS}


SUFFIXES = ("ations", "ation", "ings", "ing", "ies", "es", "ed", "s", "ly")


def stem(word: str) -> str:
    """Remove one common ending so 'pumped'/'pumping' and 'relaxes'/'relaxation'
    match, while 'atrial' and 'atrioventricular' stay different."""
    for suffix in SUFFIXES:
        if word.endswith(suffix) and len(word) - len(suffix) >= 4:
            return word[: -len(suffix)]
    return word


def stems(text: str) -> set[str]:
    return {stem(w) for w in content_words(text)}


def distinctive_terms(text: str) -> list[str]:
    """Names and acronyms that a supporting excerpt must also contain.

    Acronyms (LIGO, GPT) and capitalised words that are not the first word
    of a sentence (Hawking, Sagittarius).
    """
    terms = re.findall(r"\b[A-Z]{2,}\b", text)
    for sentence in re.split(r"(?<=[.!?])\s+", text):
        terms += re.findall(r"(?<!^)(?<=\s)[A-Z][a-z]{2,}\b", sentence)
    return terms


def is_related(item_text: str, excerpt: str) -> bool:
    """Loose test: the excerpt is about the same subject as the item.

    Used for sections, whose long explanations can never be fully covered
    by a short excerpt. A related source is NOT a verification.
    """
    item_words = content_words(item_text)
    needed = max(2, 0.3 * min(len(item_words), 15))
    return len(item_words & content_words(excerpt)) >= needed


def excerpt_matches_claim(claim: str, excerpt: str) -> bool:
    """Word-matching RELEVANCE test for a single claim (fact, example, misconception).

    The excerpt must contain at least 60% of the claim's word stems AND
    every name or acronym in the claim. It removes citations that point to
    the wrong article (e.g. a LIGO claim citing an excerpt that never
    mentions LIGO).

    This is NOT fact verification: a false claim can share the right words
    with an excerpt and still pass. Passing it never marks a claim as
    verified; every claim stays "Unverified — requires manual review".
    """
    claim_stems = stems(claim)
    if not claim_stems:
        return False
    coverage = len(claim_stems & stems(excerpt)) / len(claim_stems)
    names_found = all(t.lower() in excerpt.lower() for t in distinctive_terms(claim))
    return coverage >= 0.6 and names_found


def has_unsourced_number(text: str, cited_text: str) -> bool:
    return any(n not in cited_text for n in re.findall(r"\d[\d,.]*\d", text))


def drop_unsupported_citations(draft: ResearchReportDraft, sources: list[dict]) -> None:
    """Remove citations the excerpts do not back up.

    - Claims (facts, examples, misconceptions) keep a source only if it
      passes excerpt_matches_claim.
    - Sections keep a related source only if it passes is_related.
    - Any item containing a number (2+ digits) missing from its cited
      excerpts loses all its citations, so no figure looks sourced when it
      came from the model's own knowledge.
    """
    excerpts = {s["id"]: s["excerpt"] for s in sources}

    for section in draft.sections:
        text = f"{section.title} {section.explanation}"
        section.related_source_ids = [
            i for i in section.related_source_ids if is_related(text, excerpts[i])
        ]
        if has_unsourced_number(text, " ".join(excerpts[i] for i in section.related_source_ids)):
            section.related_source_ids = []

    claims = (
        [(f, f.statement) for f in draft.key_facts]
        + [(e, f"{e.example}. {e.concept_explained}") for e in draft.examples]
        + [(m, f"{m.misconception}. {m.correction}") for m in draft.misconceptions]
    )
    for item, text in claims:
        item.source_ids = [i for i in item.source_ids if excerpt_matches_claim(text, excerpts[i])]
        if has_unsourced_number(text, " ".join(excerpts[i] for i in item.source_ids)):
            item.source_ids = []


# Wording that shows the report itself treats something as unsettled
UNCERTAINTY_MARKERS = re.compile(
    r"\b(unresolved|open (?:question|problem)|not yet (?:observed|confirmed|detected|known)|"
    r"remains? unknown|debated|disputed|speculative|unconfirmed|breakdown of)\b",
    re.IGNORECASE,
)


def check_report(draft: ResearchReportDraft, plan: ResearchPlan,
                 requirements: VideoRequirements, source_count: int) -> None:
    """Raise ReportCheckError if the draft breaks a rule we can verify in code."""
    cited = [i for s in draft.sections for i in s.related_source_ids]
    cited += [i for item in (*draft.key_facts, *draft.examples, *draft.misconceptions)
              for i in item.source_ids]
    invalid = sorted({i for i in cited if not 1 <= i <= source_count})
    if invalid:
        raise ReportCheckError(f"cites sources that were not provided: {invalid}")

    answered = {n for section in draft.sections for n in section.question_numbers}
    missing = sorted(set(range(1, len(plan.research_questions) + 1)) - answered)
    if missing:
        raise ReportCheckError(f"research questions not answered: {missing}")

    # Every key area needs its own section: a section title must share a word with it
    titles = [content_words(s.title) for s in draft.sections]
    uncovered = [a for a in plan.key_areas if not any(content_words(a) & t for t in titles)]
    if uncovered:
        raise ReportCheckError(
            f"key areas without their own section (one section per key area): {uncovered}"
        )

    if requirements.examples_required and not draft.examples:
        raise ReportCheckError("examples are required but none were given")

    if plan.misconceptions_to_clarify and not draft.misconceptions:
        raise ReportCheckError(
            "the plan lists misconceptions to clarify but the misconceptions list is empty"
        )

    body = " ".join([draft.overview, *(s.explanation for s in draft.sections),
                     *(f.statement for f in draft.key_facts)])
    flagged = sorted({m.group(0).lower() for m in UNCERTAINTY_MARKERS.finditer(body)})
    if flagged and not draft.uncertainties:
        raise ReportCheckError(
            f"the report calls some points uncertain ({', '.join(flagged)}) "
            "but the uncertainties list is empty"
        )


def build_report(draft: ResearchReportDraft, sources: list[dict]) -> ResearchReport:
    """Final report: the draft plus its sources. Every claim gets the
    status "Unverified — requires manual review" (the only allowed value in V1)."""
    return ResearchReport(**draft.model_dump(), sources=sources)


def create_research_report_chain():
    """Chain input: {"video_requirements": VideoRequirements JSON,
                     "research_plan": ResearchPlan JSON}.
    Output: ResearchReport (LLM draft + the Wikipedia sources it was given).
    """

    # Step 1: Initialize LLM (Groq, low reasoning effort keeps output focused)
    llm = get_groq_llm(
        model="openai/gpt-oss-20b",
        temperature=0,
        reasoning_effort="low"
    )

    # Step 2: Enable structured output (strict: Groq rejects malformed JSON)
    structured_llm = llm.with_structured_output(
        ResearchReportDraft,
        method="json_schema",
        strict=True
    )

    def write_report(inputs: dict) -> ResearchReport:
        requirements = VideoRequirements.model_validate_json(inputs["video_requirements"])
        plan = ResearchPlan.model_validate_json(inputs["research_plan"])

        # Step 3: Research - fetch Wikipedia excerpts unless research is switched off
        focus_text = " ".join(plan.important_facts_to_cover + plan.research_questions)
        sources = (
            collect_sources(plan.topic, plan.key_areas, focus_text)
            if requirements.research_required else []
        )

        # Step 4: Write and check the report; retry only bad model output.
        # If a code check fails, the next attempt is told what was wrong,
        # because repeating the identical request usually repeats the mistake.
        feedback = {"text": ""}

        def draft_and_check(_):
            try:
                draft = (research_report_prompt | structured_llm).invoke({
                    "video_requirements": requirements.model_dump_json(),
                    "research_plan": format_plan(plan),
                    "sources": format_sources(sources),
                    "feedback": feedback["text"],
                })
            except BadRequestError as error:
                if "json_validate_failed" in str(error):
                    feedback["text"] = (
                        "\nYOUR PREVIOUS ATTEMPT WAS INVALID JSON for the schema. Keep "
                        "sections, key_facts, examples, misconceptions and uncertainties "
                        "as separate top-level lists, close every list, and keep it concise.\n"
                    )
                raise
            try:
                check_report(draft, plan, requirements, len(sources))
            except ReportCheckError as error:
                feedback["text"] = (
                    f"\nYOUR PREVIOUS ATTEMPT WAS REJECTED: {error}. Fix this.\n"
                )
                raise
            drop_unsupported_citations(draft, sources)
            return draft

        draft = RunnableLambda(draft_and_check).with_retry(
            retry_if_exception_type=is_bad_output_error,
            stop_after_attempt=3,
            wait_exponential_jitter=True
        ).invoke(None)

        return build_report(draft, sources)

    return RunnableLambda(write_report)
