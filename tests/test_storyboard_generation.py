"""Test for the Storyboard Generation pipeline (Pipeline 6).

Run from the project root:
    python -m tests.test_storyboard_generation --gemini                      # re-score saved drafts (0 API calls)
    python -m tests.test_storyboard_generation heart --gemini --regenerate   # one API call for one scenario

Inputs are saved outputs of the frozen Pipelines 1-5:
    tests/fixtures/research_reports.json  (VideoRequirements)
    tests/fixtures/video_scripts.json     (VideoScript, Hindi)
    tests/fixtures/style_guides.json      (VisualStyleGuide)
A scenario is generated (exactly one LLM call, no retries) ONLY with
--regenerate; otherwise the saved draft is re-checked and re-assembled offline.
The run stops at the first API/quota/config error.
"""

import json
import sys
from pathlib import Path

from pipelines.storyboard_generation import (
    assemble_storyboard, create_storyboard_chain, storyboard_problems,
)
from schemas.script_schema import VideoScript
from schemas.storyboard_schema import StoryboardDraft
from schemas.video_requirements_schema import VideoRequirements
from schemas.visual_style_guide_schema import VisualStyleGuide
from tests.test_script_generation import GEMINI_MODEL, GEMINI_THINKING_LEVEL, classify, gemini_llm

FIXTURES = Path(__file__).parent / "fixtures"
REPORTS = json.loads((FIXTURES / "research_reports.json").read_text(encoding="utf-8"))
SCRIPTS = json.loads((FIXTURES / "video_scripts.json").read_text(encoding="utf-8"))
GUIDES = json.loads((FIXTURES / "style_guides.json").read_text(encoding="utf-8"))

CASES = [
    ("Test 1 - AI for beginners (2 min)", "ai_beginners"),
    ("Test 2 - Human heart (5 min)", "heart"),
    ("Test 3 - Transformers (10 min)", "transformers"),
]


def load_inputs(key):
    return (VideoRequirements.model_validate(REPORTS[key]["video_requirements"]),
            VideoScript.model_validate(SCRIPTS[key]),
            VisualStyleGuide.model_validate(GUIDES[key]))


def score(draft, script, guide):
    """All deterministic checks + assembly, run locally (no API calls)."""
    errors, warnings = storyboard_problems(draft, script, guide)
    print(f"  [{'PASS' if not errors else 'FAIL'}] all code checks (coverage of every sentence, "
          "scene order, shot length, English, no text/style in image prompts, short descriptions)")
    for e in errors:
        print(f"      - {e}")
    for w in warnings:
        print(f"  [WARN] {w}")
    if errors:
        return len(errors), None
    board = assemble_storyboard(draft, script)
    seconds = [s.estimated_duration_seconds for s in board.shots]
    in_target = sum(12 <= s <= 20 for s in seconds)
    print(f"  assembled: {len(board.shots)} shots (= images), "
          f"{min(seconds):.0f}-{max(seconds):.0f}s, average {sum(seconds) / len(seconds):.1f}s, "
          f"{in_target}/{len(seconds)} within 12-20s, last transition '{board.shots[-1].transition}'")
    return 0, board


def run_tests(only=None, use_gemini=False, regenerate=False):
    model_label = (f"{GEMINI_MODEL} (thinking_level={GEMINI_THINKING_LEVEL})" if use_gemini
                   else "openai/gpt-oss-20b on Groq (reasoning_effort=low)")
    out_file = Path("tests/output") / ("storyboards_gemini.json" if use_gemini else "storyboards.json")
    out_file.parent.mkdir(exist_ok=True)
    saved = json.loads(out_file.read_text(encoding="utf-8")) if out_file.exists() else {}
    saved["model"] = model_label
    print(f"Pipeline 6 model: {model_label}")

    chain, failures, api_calls = None, 0, 0
    for name, key in CASES:
        if only and key != only:
            continue
        print(f"\n========== {name} ==========")
        requirements, script, guide = load_inputs(key)

        if name in saved and not regenerate:
            print("  [REUSED] saved draft, no API call")
            draft = StoryboardDraft.model_validate(saved[name]["draft"])
        elif not regenerate:
            print("  [SKIPPED] no saved draft; run this scenario with --regenerate to generate it")
            continue
        else:
            if chain is None:
                chain = create_storyboard_chain(
                    gemini_llm() if use_gemini else None, max_attempts=1, check_in_pipeline=False)
            api_calls += 1
            try:
                draft = chain.invoke({"video_requirements": requirements.model_dump_json(),
                                      "video_script": script.model_dump_json(),
                                      "visual_style_guide": guide.model_dump_json()})
            except Exception as e:
                # Only the error type and a short message (never the API key). Stop here.
                print(f"  [FAIL] {classify(e)}: {type(e).__name__}: {str(e)[:300]}")
                print("  Stopping: no further API calls in this run.")
                failures += 1
                break
            saved[name] = {"draft": draft.model_dump()}
            out_file.write_text(json.dumps(saved, indent=2, ensure_ascii=False), encoding="utf-8")
            print("  [PASS] generated with one API call and saved")

        n_errors, board = score(draft, script, guide)
        failures += n_errors
        saved[name]["storyboard"] = board.model_dump() if board else None

    out_file.write_text(json.dumps(saved, indent=2, ensure_ascii=False), encoding="utf-8")
    print(f"\nStoryboards saved to {out_file.as_posix()} | API calls this run: {api_calls}")
    print(f"Total failed checks: {failures}")
    return failures


if __name__ == "__main__":
    args = sys.argv[1:]
    scenario = next((a for a in args if not a.startswith("--")), None)
    sys.exit(1 if run_tests(scenario, use_gemini="--gemini" in args,
                            regenerate="--regenerate" in args) else 0)
