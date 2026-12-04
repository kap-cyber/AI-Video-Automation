"""Offline unit test for Pipeline 5's code checks (no API calls).

Run from the project root:
    python -m tests.test_visual_style_guide_offline
"""

import json
import sys
from pathlib import Path

from pipelines.visual_style_guide import (
    style_guide_problems, summarise_report, summarise_script,
)
from schemas.research_report_schema import ResearchReport
from schemas.script_schema import VideoScript
from schemas.video_requirements_schema import VideoRequirements
from schemas.visual_style_guide_schema import VisualStyleGuide

FIXTURES = Path(__file__).parent / "fixtures"
REPORTS = json.loads((FIXTURES / "research_reports.json").read_text(encoding="utf-8"))
SCRIPTS = json.loads((FIXTURES / "video_scripts.json").read_text(encoding="utf-8"))
HEART = VideoRequirements.model_validate(REPORTS["heart"]["video_requirements"])  # 3D anatomical animation

GOOD = {
    "art_style": "Clean 3D-rendered anatomical illustration with soft, realistic textures",
    "color_palette": ["Deep crimson #8B0000 - heart muscle", "Arterial red #D7263D - oxygen-rich blood",
                      "Vein blue #1F4E79 - oxygen-poor blood", "Soft ivory #F5F0E6 - backgrounds"],
    "lighting_style": "Soft studio lighting with gentle rim light",
    "environment_style": "Minimal, softly blurred anatomical backgrounds",
    "visual_mood": "Calm, clear and curious",
    "composition_guidelines": ["Compose every image for a 16:9 landscape frame",
                               "One clear focal subject near the centre",
                               "Leave breathing space around the subject"],
    "consistency_rules": ["Images contain no text, labels, logos or watermarks",
                          "The heart always has the same shape and colours",
                          "Keep the same rendering style in every image"],
}


def problems_with(**changes):
    return style_guide_problems(VisualStyleGuide(**{**GOOD, **changes}), HEART)


def has(problems, words):
    return any(words in p for p in problems)


def run_checks():
    checks = {
        "a valid guide has no problems": problems_with() == [],
        "Hindi text is rejected": has(problems_with(visual_mood="शांत और साफ़"), "English"),
        "colour without hex is rejected": has(
            problems_with(color_palette=GOOD["color_palette"][:3] + ["Soft ivory - backgrounds"]), "hex"),
        "too few colours rejected": has(problems_with(color_palette=GOOD["color_palette"][:2]), "4-6 colours"),
        "missing 16:9 / landscape is rejected": has(
            problems_with(composition_guidelines=["One focal subject", "Balanced layout", "Clear depth"]),
            "16:9 landscape"),
        "replacing the requested style is rejected": has(
            problems_with(art_style="Flat 2D cartoon"), "requested visual style"),
        "missing no-text rule is rejected": has(
            problems_with(consistency_rules=["Same shapes", "Same colours", "Same rendering"]), "no text"),
        "camera / transition instructions are rejected": has(
            problems_with(composition_guidelines=GOOD["composition_guidelines"] + ["Use slow camera zoom"]),
            "later pipelines"),
        # Leaving room for the later Ken Burns zoom/pan is allowed ...
        "allowed: negative space for later zoom and pan animation": problems_with(
            composition_guidelines=GOOD["composition_guidelines"]
            + ["Leave generous negative space around the subject for later zoom and pan animation"]) == [],
        "allowed: the saved AI guide's 'space ... effortless panning' rule": problems_with(
            composition_guidelines=GOOD["composition_guidelines"]
            + ["Generous negative space is maintained around primary elements to ensure "
               "clarity and effortless panning"]) == [],
        "allowed: safe-area margin for later cropping/zoom": problems_with(
            composition_guidelines=GOOD["composition_guidelines"]
            + ["Keep key elements inside a safe area so a later zoom-in does not crop them"]) == [],
        # ... but real camera-movement instructions stay prohibited
        "rejected: 'zoom toward the subject'": has(problems_with(
            composition_guidelines=GOOD["composition_guidelines"] + ["Slowly zoom toward the subject"]),
            "later pipelines"),
        "rejected: 'pan left' even with space wording": has(problems_with(
            composition_guidelines=GOOD["composition_guidelines"]
            + ["Leave space on the right and pan left across the scene"]), "later pipelines"),
        "rejected: any camera instruction even with space wording": has(problems_with(
            composition_guidelines=GOOD["composition_guidelines"]
            + ["Leave headroom for a slow camera push"]), "later pipelines"),
        "rejected: transitions are still out of scope": has(problems_with(
            consistency_rules=GOOD["consistency_rules"] + ["Use soft fade transitions between images"]),
            "later pipelines"),
        "all problems are reported together": len(problems_with(
            art_style="Flat 2D cartoon", color_palette=["Red", "Blue"])) >= 3,
        "compact inputs: report summary has no source excerpts": "excerpt" not in summarise_report(
            ResearchReport.model_validate(REPORTS["heart"]["research_report"])).lower(),
        "compact inputs: script summary uses titles + key messages only": len(summarise_script(
            VideoScript.model_validate(SCRIPTS["transformers"]))) < 2500,
    }
    failures = 0
    for name, passed in checks.items():
        print(f"  [{'PASS' if passed else 'FAIL'}] {name}")
        failures += 0 if passed else 1
    print(f"\nTotal failed checks: {failures}")
    return failures


if __name__ == "__main__":
    sys.exit(1 if run_checks() else 0)
