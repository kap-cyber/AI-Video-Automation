"""Live test for the Research Planning pipeline (calls the real Groq API).

Run from the project root:
    python -m tests.test_research_planning

Tests 1-3 use fixed VideoRequirements. Test 4 runs Pipeline 1 first
(like main.py does) and feeds its real output into Pipeline 2.
"""

import re
import sys

from pipelines.research_planning import create_research_planning_chain
from pipelines.video_requirements import create_video_requirements_chain
from schemas.research_schema import ResearchPlan
from schemas.video_requirements_schema import VideoRequirements


# ---------------- Test inputs ----------------

HEART = VideoRequirements(
    topic="How the human heart works",
    main_objective="Explain how the human heart pumps blood through the body.",
    category="Health",
    key_points=["Heart chambers and valves", "Blood circulation", "Heartbeat"],
    narration_language="Hindi",
    duration_minutes=5,
    target_audience="Beginners",
    depth_level="beginner",
    orientation="landscape",
    visual_style="3D anatomical animation",
    tone="Engaging and educational",
    examples_required=True,
    research_required=True,
    special_instructions=None,
)

AI_BEGINNERS = VideoRequirements(
    topic="How Artificial Intelligence works",
    main_objective="Explain how AI learns from data to make predictions.",
    category="Technology",
    key_points=["Machine learning", "Training data", "Predictions"],
    narration_language="Hindi",
    duration_minutes=2,
    target_audience="Beginners",
    depth_level="beginner",
    orientation="landscape",
    visual_style="clean 2D technical illustration",
    tone="Friendly",
    examples_required=True,
    research_required=True,
    special_instructions="Use simple real-world examples.",
)

TRANSFORMERS = VideoRequirements(
    topic="Transformer architecture",
    main_objective="Explain how the transformer architecture works internally.",
    category="Technology",
    key_points=["Attention", "Embeddings", "Positional encoding", "Inference"],
    narration_language="Hindi",
    duration_minutes=10,
    target_audience="Experienced software developers",
    depth_level="advanced",
    orientation="landscape",
    visual_style="clean 2D technical illustration",
    tone="Engaging and educational",
    examples_required=True,
    research_required=True,
    special_instructions=None,
)


# ---------------- Helper checks ----------------

def text_of(items):
    return " ".join(items).lower()


def mentions(text, word):
    """Whole-word (or word-prefix) match, so 'ai' does not match 'explain'."""
    return re.search(r"\b" + re.escape(word.lower()), text) is not None


def scope_range(minutes):
    """Allowed (min, max) research questions, as defined in
    docs/video_generator_workflow.html (Research Planning node)."""
    if minutes <= 3:
        return 3, 5
    if minutes <= 7:
        return 5, 7
    return 8, 12


def common_checks(req, plan):
    """Checks that apply to every scenario."""
    low, high = scope_range(req.duration_minutes)
    n_questions = len(plan.research_questions)

    checks = {
        "research_questions not empty": n_questions > 0,
        "key_areas not empty": len(plan.key_areas) > 0,
        "important_facts_to_cover not empty": len(plan.important_facts_to_cover) > 0,
        "topic copied": plan.topic.strip().lower() == req.topic.strip().lower(),
        "duration copied": plan.video_duration_minutes == req.duration_minutes,
        f"scope: {low}-{high} questions for {req.duration_minutes} min (got {n_questions})":
            low <= n_questions <= high,
        "examples match examples_required": (len(plan.examples_to_research) > 0)
        == req.examples_required,
    }
    # Audience, depth and special_instructions are not copied into the plan
    # (the Research Report reads them from VideoRequirements). Depth alignment
    # is checked through the plan's content by beginner_check / advanced_check.

    # The audience must not be written into the plan's items: Pipeline 3
    # copies such wording into the report ("in a resting beginner").
    plan_text = text_of(plan.research_questions + plan.key_areas + plan.important_facts_to_cover
                        + plan.examples_to_research + plan.misconceptions_to_clarify)
    audience_terms = {"beginner", req.target_audience.lower()} - {"general audience"}
    found = [t for t in audience_terms if t in plan_text]
    checks[f"audience not written into plan items (found {found})"] = not found
    return checks


def key_point_checks(plan, terms):
    """Every requested key point term must appear in key_areas AND research_questions."""
    areas = text_of(plan.key_areas)
    questions = text_of(plan.research_questions)
    return {
        f"key point '{t}' in key_areas and questions": mentions(areas, t) and mentions(questions, t)
        for t in terms
    }


def relevance_check(plan, words):
    """At least 75% of research questions mention a topic word."""
    hits = sum(
        any(mentions(q.lower(), w) for w in words) for q in plan.research_questions
    )
    return {
        f"topic-relevant questions ({hits}/{len(plan.research_questions)})":
            hits >= 0.75 * len(plan.research_questions)
    }


BEGINNER_BANNED = ["equation", "derivation", "calculus", "differential", "mathematical proof"]


def beginner_check(plan):
    everything = text_of(
        plan.research_questions + plan.key_areas + plan.important_facts_to_cover
    )
    found = [w for w in BEGINNER_BANNED if w in everything]
    return {f"beginner-friendly (no {found or 'math-heavy terms'})": not found}


BASIC_AI_QUESTIONS = [
    "what is artificial intelligence",
    "what is ai",
    "what is machine learning",
    "what is a neural network",
    "what is deep learning",
]


def advanced_check(plan):
    questions = text_of(plan.research_questions)
    found = [q for q in BASIC_AI_QUESTIONS if q in questions]
    return {f"no basic AI questions (found {found})": not found}


# ---------------- Scenarios ----------------

def test_heart(plan):
    return {
        **common_checks(HEART, plan),
        **relevance_check(plan, ["heart", "blood", "valve", "chamber", "beat", "cardiac"]),
        **beginner_check(plan),
    }


def test_ai(plan):
    return {
        **common_checks(AI_BEGINNERS, plan),
        **key_point_checks(plan, ["machine learning", "training data", "prediction"]),
        **relevance_check(plan, ["ai", "artificial intelligence", "machine learning",
                                 "training", "data", "prediction", "model"]),
        **beginner_check(plan),
    }


def test_transformers(plan):
    return {
        **common_checks(TRANSFORMERS, plan),
        **key_point_checks(plan, ["attention", "embedding", "positional encoding", "inference"]),
        **relevance_check(plan, ["transformer", "attention", "embedding", "positional",
                                 "inference", "token", "encoder", "decoder", "layer"]),
        **advanced_check(plan),
    }


def test_black_holes(plan, req):
    checks = {
        **common_checks(req, plan),
        **relevance_check(plan, ["black hole", "event horizon", "singularity",
                                 "gravity", "star", "hawking"]),
    }
    if req.depth_level == "beginner":
        checks.update(beginner_check(plan))
    return checks


# ---------------- Runner ----------------

def run_case(name, chain, requirements, check_fn):
    print(f"\n========== {name} ==========")
    try:
        plan = chain.invoke({"user_request": requirements.model_dump_json(indent=2)})
    except Exception as e:
        # Only the error type and message are printed (never the API key)
        print(f"  [FAIL] API call / structured output: {type(e).__name__}: {e}")
        return 1

    if not isinstance(plan, ResearchPlan):
        print(f"  [FAIL] expected ResearchPlan, got {type(plan).__name__}")
        return 1

    print(plan.model_dump_json(indent=2))
    print("  [PASS] API call succeeded and ResearchPlan validated")

    failures = 0
    for check_name, passed in check_fn(plan).items():
        print(f"  [{'PASS' if passed else 'FAIL'}] {check_name}")
        failures += 0 if passed else 1
    return failures


def run_tests():
    chain = create_research_planning_chain()
    failures = 0

    failures += run_case("Test 1 - Beginner topic (heart)", chain, HEART, test_heart)
    failures += run_case("Test 2 - AI for beginners", chain, AI_BEGINNERS, test_ai)
    failures += run_case("Test 3 - Advanced (transformers)", chain, TRANSFORMERS, test_transformers)

    # Test 4: requirements come from the real Pipeline 1
    print("\n========== Test 4 - Minimal input (Pipeline 1 -> Pipeline 2) ==========")
    try:
        req = create_video_requirements_chain().invoke({"user_prompt": "Explain black holes."})
        print("Pipeline 1 requirements:")
        print(req.model_dump_json(indent=2))
    except Exception as e:
        print(f"  [FAIL] Pipeline 1 call: {type(e).__name__}: {e}")
        failures += 1
    else:
        failures += run_case("Test 4 - Research plan", chain, req,
                             lambda plan: test_black_holes(plan, req))

    print(f"\nTotal failed checks: {failures}")
    return failures


if __name__ == "__main__":
    sys.exit(1 if run_tests() else 0)
