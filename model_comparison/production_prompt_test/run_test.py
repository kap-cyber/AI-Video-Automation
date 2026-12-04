"""Controlled 2-image test with the REAL Pipeline 7 prompt and request code (approved 2026-12-02).

Shot: SHOT_004 of the saved Pipeline 6 heart storyboard (tests/output/storyboards_gemini.json,
"Test 2 - Human heart (5 min)", gemini-3.8-flash) with its Pipeline 5 style guide
(tests/fixtures/style_guides.json "heart"). Prompt = pipelines.image_generation.build_image_prompt
(unchanged). Request = gemini_image_request (16:9, 1K) + image_from_interaction, same client options
as gemini_image_generator; only the model ID differs. Production config is not touched.

One request per image, SDK retries off, no automatic continuation, existing images never
regenerated, stop at the first error. API key from .env, never printed.
Run from the project root with the project venv:
    .venv/Scripts/python.exe model_comparison/production_prompt_test/run_test.py
"""
import json
import os
import sys
import time
from datetime import datetime
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT))
from pipelines.image_generation import (PROVIDERS, build_image_prompt, gemini_image_request,  # noqa: E402
                                        image_from_interaction, image_info, image_problems)
from schemas.storyboard_schema import Storyboard  # noqa: E402
from schemas.visual_style_guide_schema import VisualStyleGuide  # noqa: E402

OUT = Path(__file__).resolve().parent
RESULTS = OUT / "results.json"
SHOT_ID, ORIENTATION, SIZE = "SHOT_004", "landscape", "1K"
MODELS = {"gemini-3.1-flash-lite-image": "flash_lite", "gemini-3.1-flash-image": "flash"}
# Gemini API Standard prices (USD per 1M tokens): input, image output, other output/thinking
PRICES = {"gemini-3.1-flash-lite-image": (0.25, 30.0, 1.50), "gemini-3.1-flash-image": (0.50, 60.0, 3.00)}


def load_shot_and_guide():
    boards = json.loads((ROOT / "tests/output/storyboards_gemini.json").read_text(encoding="utf-8"))
    storyboard = Storyboard.model_validate(boards["Test 2 - Human heart (5 min)"]["storyboard"])
    guides = json.loads((ROOT / "tests/fixtures/style_guides.json").read_text(encoding="utf-8"))
    guide = VisualStyleGuide.model_validate(guides["heart"])
    shot = next(s for s in storyboard.shots if s.shot_id == SHOT_ID)
    return shot, guide


def cost_usd(model: str, usage: dict | None) -> float | None:
    if not usage:
        return None
    inp, img, txt = PRICES[model]
    image_tokens = sum(x["tokens"] for x in usage.get("output_tokens_by_modality", []) if x["modality"] == "image")
    other = usage.get("total_output_tokens", 0) - image_tokens + usage.get("total_thought_tokens", 0)
    return round((usage.get("total_input_tokens", 0) * inp + image_tokens * img + other * txt) / 1e6, 5)


def main():
    from dotenv import load_dotenv
    from google import genai
    from google.genai import types

    shot, guide = load_shot_and_guide()
    prompt = build_image_prompt(shot.image_prompt, guide, ORIENTATION, "gemini", shot)
    (OUT / "prompt.txt").write_text(prompt, encoding="utf-8")

    load_dotenv(ROOT / ".env")
    if not os.getenv("GOOGLE_API_KEY"):
        sys.exit("GOOGLE_API_KEY must be set in .env")
    client = genai.Client(api_key=os.getenv("GOOGLE_API_KEY"),
                          http_options=types.HttpOptions(api_version=PROVIDERS["gemini"]["api_version"],
                                                         timeout=180_000,
                                                         retry_options=types.HttpRetryOptions(attempts=1)))
    results = json.loads(RESULTS.read_text(encoding="utf-8")) if RESULTS.exists() else {
        "shot_id": SHOT_ID, "storyboard": "tests/output/storyboards_gemini.json :: Test 2 - Human heart (5 min)",
        "style_guide": "tests/fixtures/style_guides.json :: heart", "prompt_file": "prompt.txt",
        "prompt_path": "legacy (shot has no Phase 1 key_concept)" if not getattr(shot, "key_concept", "")
        else "content-first (Phase 1)", "images": []}

    for model, tag in MODELS.items():
        if list(OUT.glob(f"{SHOT_ID}_{tag}.*")):
            print(f"skip   {model} (already generated)")
            continue
        body = gemini_image_request(prompt, ORIENTATION, SIZE, model)
        entry = {"model": model, "request_settings": body["response_format"],
                 "started": datetime.now().isoformat(timespec="seconds")}
        t0 = time.perf_counter()
        try:
            interaction = client.interactions.create(**body, automatic_continuation=False)
            latency = time.perf_counter() - t0
            data = image_from_interaction(interaction)
        except Exception as error:
            entry.update(status="error", latency_seconds=round(time.perf_counter() - t0, 2),
                         error=f"{type(error).__name__}: {str(error)[:400]}")
            results["images"].append(entry)
            RESULTS.write_text(json.dumps(results, indent=2, ensure_ascii=False), encoding="utf-8")
            print(f"ERROR  {model}: {entry['error']}")
            sys.exit(1)
        fmt, w, h = image_info(data)
        path = OUT / f"{SHOT_ID}_{tag}.{fmt}"
        path.write_bytes(data)
        usage = interaction.usage.model_dump(exclude_none=True) if getattr(interaction, "usage", None) else None
        entry.update(status="ok", latency_seconds=round(latency, 2), file=path.name, format=fmt, width=w,
                     height=h, bytes=len(data), usage=usage, cost_usd=cost_usd(model, usage),
                     pipeline7_image_problems=image_problems(data, ORIENTATION, "gemini"))
        results["images"].append(entry)
        RESULTS.write_text(json.dumps(results, indent=2, ensure_ascii=False), encoding="utf-8")
        print(f"ok     {model}: {w}x{h} {fmt} {latency:.1f}s ${entry['cost_usd']}")
    print("done")


if __name__ == "__main__":
    main()
