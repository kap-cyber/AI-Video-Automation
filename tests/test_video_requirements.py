"""Live test for the Video Requirements pipeline (calls the real Groq API).

Run from the project root:
    python -m tests.test_video_requirements
"""

import sys

from pipelines.video_requirements import create_video_requirements_chain
from schemas.video_requirements_schema import VideoRequirements


def has_all(texts, words):
    """True if every word appears somewhere in the given texts (case-insensitive)."""
    joined = " ".join(texts).lower()
    return all(word.lower() in joined for word in words)


TEST_CASES = [
    {
        "name": "Test 1 - Simple topic",
        "prompt": "Create a Hindi educational video explaining how the human heart works.",
        "checks": lambda r: {
            "topic mentions heart": "heart" in r.topic.lower(),
            "duration 2-8 min": 2 <= r.duration_minutes <= 8,
            "language Hindi": r.narration_language == "Hindi",
            "depth beginner": r.depth_level == "beginner",
            "research required": r.research_required,
            "visual style is concrete": "ai selected" not in r.visual_style.lower(),
        },
    },
    {
        "name": "Test 2 - Specific user requirements",
        "prompt": (
            "Create a 2-minute Hindi video explaining how AI works for beginners. "
            "Use a friendly tone and simple real-world examples. "
            "Focus on machine learning, training data, and predictions."
        ),
        "checks": lambda r: {
            "duration is 2": r.duration_minutes == 2,
            "language Hindi": r.narration_language == "Hindi",
            "depth beginner": r.depth_level == "beginner",
            "tone friendly": "friendly" in r.tone.lower(),
            "examples required": r.examples_required,
            "key points cover ML, training data, predictions": has_all(
                r.key_points, ["machine learning", "training data", "prediction"]
            ),
        },
    },
    {
        "name": "Test 3 - Advanced audience",
        "prompt": (
            "Create a 10-minute educational video explaining transformer architecture "
            "for experienced software developers. Include attention, embeddings, "
            "positional encoding, and inference."
        ),
        "checks": lambda r: {
            "duration is 10": r.duration_minutes == 10,
            "depth advanced": r.depth_level == "advanced",
            "audience is developers": "developer" in r.target_audience.lower(),
            "key points cover all 4 topics": has_all(
                r.key_points, ["attention", "embedding", "positional", "inference"]
            ),
        },
    },
    {
        "name": "Test 4 - Minimal input",
        "prompt": "Explain black holes.",
        "checks": lambda r: {
            "topic mentions black hole": "black hole" in r.topic.lower(),
            "duration 2-8 min": 2 <= r.duration_minutes <= 8,
            "language Hindi": r.narration_language == "Hindi",
            "depth beginner": r.depth_level == "beginner",
            "orientation landscape": r.orientation == "landscape",
            "no invented special instructions": r.special_instructions is None,
            "visual style is concrete": "ai selected" not in r.visual_style.lower(),
        },
    },
]


def run_tests():
    chain = create_video_requirements_chain()
    failures = 0

    for case in TEST_CASES:
        print(f"\n========== {case['name']} ==========")
        print(f"Prompt: {case['prompt']}")

        try:
            result = chain.invoke({"user_prompt": case["prompt"]})
        except Exception as e:
            # Report only the error type and message (never the API key)
            print(f"API/PIPELINE ERROR: {type(e).__name__}: {e}")
            failures += 1
            continue

        if not isinstance(result, VideoRequirements):
            print(f"FAIL: expected VideoRequirements, got {type(result).__name__}")
            failures += 1
            continue

        print(result.model_dump_json(indent=2))

        for check_name, passed in case["checks"](result).items():
            print(f"  [{'PASS' if passed else 'FAIL'}] {check_name}")
            if not passed:
                failures += 1

    print(f"\nTotal failed checks: {failures}")
    return failures


if __name__ == "__main__":
    sys.exit(1 if run_tests() else 0)
