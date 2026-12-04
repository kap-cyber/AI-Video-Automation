"""Earthquake test, step 1: Pipelines 1-6 only (text), approved 2026-12-02.

Same calls, inputs and Gemini settings as main.py (gemini-3.8-flash, thinking medium,
temperature 0, max_retries=0, timeout 300 s, provider errors are never retried).
main.py and the pipelines are not modified. No images, audio or video.
Outputs saved here as 01..06 JSON. An output that already exists is loaded, not regenerated.
Run from the project root:  .venv/Scripts/python.exe model_comparison/earthquake_test/run_text_pipelines.py
"""
import os
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
OUT = Path(__file__).resolve().parent
sys.path.insert(0, str(ROOT))
for stream in (sys.stdout, sys.stderr):
    stream.reconfigure(encoding="utf-8", errors="replace")

import pipelines.research_planning  # noqa: E402
import pipelines.research_report  # noqa: E402
import pipelines.script_generation  # noqa: E402
import pipelines.storyboard_generation  # noqa: E402
import pipelines.video_requirements  # noqa: E402
import pipelines.visual_style_guide  # noqa: E402
from schemas.research_report_schema import ResearchReport  # noqa: E402
from schemas.research_schema import ResearchPlan  # noqa: E402
from schemas.script_schema import VideoScript  # noqa: E402
from schemas.storyboard_schema import Storyboard  # noqa: E402
from schemas.video_requirements_schema import VideoRequirements  # noqa: E402
from schemas.visual_style_guide_schema import VisualStyleGuide  # noqa: E402

MODULES = (pipelines.video_requirements, pipelines.research_planning, pipelines.research_report,
           pipelines.script_generation, pipelines.visual_style_guide, pipelines.storyboard_generation)


class ProviderError(BaseException):
    """As in main.py: BaseException so no pipeline retry wrapper retries a provider error."""


def gemini_text_llm():
    from dotenv import load_dotenv
    from langchain_google_genai import ChatGoogleGenerativeAI

    class StopOnProviderErrorGemini(ChatGoogleGenerativeAI):
        def _generate(self, *args, **kwargs):
            try:
                return super()._generate(*args, **kwargs)
            except Exception as error:
                raise ProviderError(f"{type(error).__name__}: {str(error)[:300]}") from None

    load_dotenv(ROOT / ".env")
    if not os.getenv("GOOGLE_API_KEY"):
        raise ValueError("GOOGLE_API_KEY is missing in .env")
    return StopOnProviderErrorGemini(model="gemini-3.8-flash", temperature=0, thinking_level="medium",
                                     google_api_key=os.getenv("GOOGLE_API_KEY"), max_retries=0, timeout=300)


def step(index, filename, schema, run):
    path = OUT / filename
    if path.is_file():
        print(f"P{index}: loaded existing {filename}")
        return schema.model_validate_json(path.read_text(encoding="utf-8"))
    print(f"P{index}: running...", flush=True)
    result = run()
    path.write_text(result.model_dump_json(indent=2), encoding="utf-8")
    print(f"P{index}: saved {filename}")
    return result


def main():
    user_prompt = (OUT / "user_prompt.txt").read_text(encoding="utf-8")
    llm = gemini_text_llm()
    for module in MODULES:
        module.get_groq_llm = lambda *a, **k: llm
    S = pipelines
    req = step(1, "01_video_requirements.json", VideoRequirements, lambda: S.video_requirements
               .create_video_requirements_chain().invoke({"user_prompt": user_prompt}))
    plan = step(2, "02_research_plan.json", ResearchPlan, lambda: S.research_planning
                .create_research_planning_chain().invoke({"user_request": req.model_dump_json(indent=2)}))
    report = step(3, "03_research_report.json", ResearchReport, lambda: S.research_report
                  .create_research_report_chain().invoke({"video_requirements": req.model_dump_json(),
                                                          "research_plan": plan.model_dump_json()}))
    script = step(4, "04_video_script.json", VideoScript, lambda: S.script_generation
                  .create_script_generation_chain(llm).invoke({"video_requirements": req.model_dump_json(),
                                                               "research_report": report.model_dump_json()}))
    guide = step(5, "05_visual_style_guide.json", VisualStyleGuide, lambda: S.visual_style_guide
                 .create_visual_style_guide_chain(llm).invoke({"video_requirements": req.model_dump_json(),
                                                               "research_report": report.model_dump_json(),
                                                               "video_script": script.model_dump_json()}))
    board = step(6, "06_storyboard.json", Storyboard, lambda: S.storyboard_generation
                 .create_storyboard_chain(llm).invoke({"video_requirements": req.model_dump_json(),
                                                       "video_script": script.model_dump_json(),
                                                       "visual_style_guide": guide.model_dump_json()}))
    print(f"\nTopic: {req.topic} | {req.duration_minutes} min | shots: {len(board.shots)}")
    for s in board.shots:
        print(f"{s.shot_id} scene {s.script_scene_number} | {s.animation} | {s.key_concept}")


if __name__ == "__main__":
    try:
        main()
    except ProviderError as error:
        print(f"PROVIDER ERROR (stopped, not retried): {error}")
        sys.exit(1)
