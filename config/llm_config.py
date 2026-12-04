import os

from dotenv import load_dotenv
from langchain_google_genai import ChatGoogleGenerativeAI
from langchain_groq import ChatGroq
from langchain_ollama import ChatOllama

load_dotenv()


def get_gemini_llm(model: str, temperature: float = 0):
    """Create a Gemini chat model."""

    api_key = os.getenv("GOOGLE_API_KEY")

    if not api_key:
        raise ValueError("GOOGLE_API_KEY is missing in .env file")

    return ChatGoogleGenerativeAI(
        model=model,
        temperature=temperature,
        google_api_key=api_key
    )


def get_groq_llm(model: str, temperature: float = 0, reasoning_effort: str | None = None):
    """Create a Groq chat model.

    reasoning_effort ("low", "medium", "high") is supported by reasoning
    models such as openai/gpt-oss-20b. None keeps Groq's default.
    """

    api_key = os.getenv("GROQ_API_KEY")

    if not api_key:
        raise ValueError("GROQ_API_KEY is missing in .env file")

    return ChatGroq(
        model=model,
        temperature=temperature,
        groq_api_key=api_key,
        reasoning_effort=reasoning_effort
    )


def get_ollama_llm(model: str, temperature: float = 0):
    """Create a local Ollama chat model."""

    return ChatOllama(
        model=model,
        temperature=temperature
    )
