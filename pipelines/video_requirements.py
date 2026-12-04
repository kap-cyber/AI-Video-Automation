from config.llm_config import get_groq_llm
from schemas.video_requirements_schema import VideoRequirements
from prompts.video_requirements_prompt import video_requirements_prompt


def create_video_requirements_chain():

    # Step 1: Initialize LLM (Groq, low reasoning effort keeps output short and fast)
    llm = get_groq_llm(
        model="openai/gpt-oss-20b",
        temperature=0,
        reasoning_effort="low"
    )

    # Step 2: Enable structured output
    structured_llm = llm.with_structured_output(
        VideoRequirements,
        method="json_schema"
    )

    # Step 3: Create pipeline
    chain = video_requirements_prompt | structured_llm

    # Retry if the API call, structured output or validation fails
    chain = chain.with_retry(stop_after_attempt=3, wait_exponential_jitter=True)
    return chain
