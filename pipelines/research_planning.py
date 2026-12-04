import json

from groq import BadRequestError
from langchain_core.exceptions import OutputParserException
from langchain_core.runnables import RunnableLambda
from pydantic import ValidationError

from config.llm_config import get_groq_llm
from schemas.research_schema import ResearchPlan
from prompts.research_planning_prompt import research_planning_prompt


def is_bad_output_error(error: BaseException) -> bool:
    """Retry only when the model's output was malformed or failed the schema.

    Quota, rate-limit, auth and network errors are not retried here:
    a new attempt cannot fix them and only wastes tokens.
    """
    if isinstance(error, (OutputParserException, ValidationError)):
        return True
    # Groq strict mode rejects output that does not match the schema
    return isinstance(error, BadRequestError) and "json_validate_failed" in str(error)


def question_target(user_request: str) -> int:
    """Target number of research questions for the requested duration.

    Inside the workflow ranges (docs/video_generator_workflow.html):
    1-3 min: 3-5, 4-7 min: 5-7, 8-15 min: 8-12. Stating one exact number
    is followed far more reliably by the model than a range.
    """
    minutes = json.loads(user_request).get("duration_minutes", 5)
    if minutes <= 3:
        return 4
    if minutes <= 7:
        return 6
    return 9 if minutes <= 11 else 11


def create_research_planning_chain():
    """Chain input: {"user_request": VideoRequirements as a JSON string}."""

    # Step 1: Initialize LLM (Groq, low reasoning effort keeps output focused)
    llm = get_groq_llm(
        model="openai/gpt-oss-20b",
        temperature=0,
        reasoning_effort="low"
    )

    # Step 2: Enable structured output
    # strict=True makes Groq check the output against the schema, so
    # malformed JSON is rejected (and retried) instead of returned
    structured_llm = llm.with_structured_output(
        ResearchPlan,
        method="json_schema",
        strict=True
    )

    # Step 3: Create research planning chain (adds the exact question target)
    add_target = RunnableLambda(
        lambda inputs: {**inputs, "question_target": question_target(inputs["user_request"])}
    )
    chain = add_target | research_planning_prompt | structured_llm

    # Retry only malformed / invalid model output (see is_bad_output_error)
    chain = chain.with_retry(
        retry_if_exception_type=is_bad_output_error,
        stop_after_attempt=3,
        wait_exponential_jitter=True
    )
    return chain
