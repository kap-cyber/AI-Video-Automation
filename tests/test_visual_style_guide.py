"""Test for the Visual Style Guide pipeline (Pipeline 5).

Run from the project root:
    python -m tests.test_visual_style_guide --gemini                      # re-score saved guides (0 API calls)
    python -m tests.test_visual_style_guide heart --gemini --regenerate   # one API call for one scenario

Inputs are saved outputs of the frozen Pipelines 1-4:
    tests/fixtures/research_reports.json  (VideoRequirements + ResearchReport)
    tests/fixtures/video_scripts.json     (VideoScript, Hindi)
A scenario is generated (exactly one LLM call, no retries) ONLY with
--regenerate; otherwise saved guides are re-scored offline. The run stops at
the first API/quota/config error.
"""

import json
import sys
from pathlib import Path

from pipelines.visual_style_guide import (
    create_visual_style_guide_chain, style_guide_problems,
)
from schemas.research_report_schema import ResearchReport
from schemas.script_schema import VideoScript
from schemas.video_requirements_schema import VideoRequirements
from schemas.visual_style_guide_schema import VisualStyleGuide
from tests.test_script_generation import GEMINI_MODEL, GEMINI_THINKING_LEVEL, classify, gemini_llm

FIXTURES = Path(__file__).parent / "fixtures"
REPORTS = json.loads((FIXTURES / "research_reports.json").read_text(encoding="utf-8"))
SCRIPTS = json.loads((FIXTURES / "video_scripts.json").read_text(encoding="utf-8"))

CASES = [
    ("Test 1 - Human heart (3D anatomical animation)", "heart"),
    ("Test 2 - AI for beginners (clean 2D technical illustration)", "ai_beginners"),
    ("Test 3 - Transformers (clean 2D technical illustration)", "transformers"),
]


def load_inputs(key):
    return (VideoRequirements.model_validate(REPORTS[key]["video_requirements"]),
            ResearchReport.model_validate(REPORTS[key]["research_report"]),
            VideoScript.model_validate(SCRIPTS[key]))


def score(guide, requirements):
    """All deterministic checks, run locally (no API calls)."""
    print(f"  art_style: {guide.art_style}")
    print(f"  palette: {guide.color_palette}")
    problems = style_guide_problems(guide, requirements)
    print(f"  [{'PASS' if not problems else 'FAIL'}] all code checks "
          f"(English only, 4-6 hex colours, list sizes, {requirements.orientation} frame, "
          f"builds on '{requirements.visual_style}', no-text rule, no camera/storyboard content)")
    for p in problems:
        print(f"      - {p}")
    return len(problems)


def run_tests(only=None, use_gemini=False, regenerate=False):
    model_label = (f"{GEMINI_MODEL} (thinking_level={GEMINI_THINKING_LEVEL})" if use_gemini
                   else "openai/gpt-oss-20b on Groq (reasoning_effort=low)")
    out_file = Path("tests/output") / ("style_guides_gemini.json" if use_gemini else "style_guides.json")
    out_file.parent.mkdir(exist_ok=True)
    saved = json.loads(out_file.read_text(encoding="utf-8")) if out_file.exists() else {}
    saved["model"] = model_label
    print(f"Pipeline 5 model: {model_label}")

    chain, failures, api_calls = None, 0, 0
    for name, key in CASES:
        if only and key != only:
            continue
        print(f"\n========== {name} ==========")
        requirements, report, script = load_inputs(key)

        if name in saved and not regenerate:
            print("  [REUSED] saved guide, no API call")
            guide = VisualStyleGuide.model_validate(saved[name]["style_guide"])
        elif not regenerate:
            print("  [SKIPPED] no saved guide; run this scenario with --regenerate to generate it")
            continue
        else:
            if chain is None:
                chain = create_visual_style_guide_chain(
                    gemini_llm() if use_gemini else None, max_attempts=1, check_in_pipeline=False)
            api_calls += 1
            try:
                guide = chain.invoke({"video_requirements": requirements.model_dump_json(),
                                      "research_report": report.model_dump_json(),
                                      "video_script": script.model_dump_json()})
            except Exception as e:
                # Only the error type and a short message (never the API key). Stop here.
                print(f"  [FAIL] {classify(e)}: {type(e).__name__}: {str(e)[:300]}")
                print("  Stopping: no further API calls in this run.")
                failures += 1
                break
            saved[name] = {"visual_style_requested": requirements.visual_style,
                           "style_guide": guide.model_dump()}
            out_file.write_text(json.dumps(saved, indent=2, ensure_ascii=False), encoding="utf-8")
            print("  [PASS] generated with one API call and saved")
        failures += score(guide, requirements)

    out_file.write_text(json.dumps(saved, indent=2, ensure_ascii=False), encoding="utf-8")
    print(f"\nGuides saved to {out_file.as_posix()} | API calls this run: {api_calls}")
    print(f"Total failed checks: {failures}")
    return failures


if __name__ == "__main__":
    args = sys.argv[1:]
    scenario = next((a for a in args if not a.startswith("--")), None)
    sys.exit(1 if run_tests(scenario, use_gemini="--gemini" in args,
                            regenerate="--regenerate" in args) else 0)
