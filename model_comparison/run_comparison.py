"""Isolated Pipeline 7 image-model comparison (approved 2026-12-02).

5 identical prompts x 4 Gemini image models = 20 images. Standalone: does not run
or modify any pipeline; pipelines/image_generation.py is only imported for its
offline image_info() helper.

Rules: one request per image, SDK retries off, no automatic continuation; images
that already exist are never regenerated; the run stops at the first error.
The API key comes from .env and is never printed.

Run from the project root:  python model_comparison/run_comparison.py
"""
import base64
import json
import os
import sys
import time
from datetime import datetime
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
from pipelines.image_generation import image_info  # noqa: E402  (offline helper only)

OUT = ROOT / "model_comparison"
RESULTS = OUT / "results.json"

# name -> (folder, price per image USD, image_size or None when unsupported)
MODELS = {
    "gemini-3.1-flash-lite-image": ("gemini_3_1_flash_lite_image", 0.0336, "1K"),
    "gemini-2.5-flash-image": ("gemini_2_5_flash_image", 0.039, None),   # fixed resolution only
    "gemini-3.1-flash-image": ("gemini_3_1_flash_image", 0.067, "1K"),
    "gemini-3-pro-image": ("gemini_3_pro_image", 0.134, "1K"),
}
ASPECT = "16:9"
PROMPTS = [
    ("heart_01", "A highly detailed, scientifically accurate 3D anatomical illustration of the human heart, "
                 "showing all four chambers, major blood vessels, and surrounding structures. Professional "
                 "medical educational visualization."),
    ("chambers_02", "A detailed anatomical cutaway of the human heart clearly showing the right atrium, right "
                    "ventricle, left atrium, and left ventricle. Correct anatomical positioning and proportions."),
    ("circulation_03", "A scientifically accurate 3D medical visualization showing the complete blood circulation "
                       "pathway through the heart and lungs. Blue represents deoxygenated blood and red represents "
                       "oxygenated blood. Show correct blood-flow directions and vessel connections."),
    ("valves_04", "A detailed medical illustration showing the heart valves and how they maintain one-way blood "
                  "flow between the chambers and major vessels."),
    ("contraction_05", "A cinematic but scientifically accurate 3D anatomical visualization showing the heart during "
                       "contraction, with blood being pumped from the ventricles into the pulmonary artery and aorta."),
]


def request_body(model: str, prompt: str) -> dict:
    fmt = {"type": "image", "aspect_ratio": ASPECT}
    if MODELS[model][2]:
        fmt["image_size"] = MODELS[model][2]
    return {"model": model, "input": prompt, "response_format": fmt}


def image_bytes(interaction) -> bytes:
    data = getattr(getattr(interaction, "output_image", None), "data", None)
    if not data:
        for step in getattr(interaction, "steps", None) or []:
            for block in getattr(step, "content", None) or []:
                if getattr(block, "type", None) == "image" and getattr(block, "data", None):
                    data = block.data
    if not data:
        raise ValueError(f"no image returned (status: {getattr(interaction, 'status', None)})")
    return base64.b64decode(data) if isinstance(data, str) else data


def usage_of(interaction) -> dict | None:
    usage = getattr(interaction, "usage", None)
    if usage is None:
        return None
    try:
        return usage.model_dump(exclude_none=True)
    except AttributeError:
        return {"raw": str(usage)[:500]}


def main():
    from dotenv import load_dotenv
    from google import genai
    from google.genai import types

    load_dotenv(ROOT / ".env")
    if not os.getenv("GOOGLE_API_KEY"):
        sys.exit("GOOGLE_API_KEY must be set in .env")
    client = genai.Client(api_key=os.getenv("GOOGLE_API_KEY"),
                          http_options=types.HttpOptions(api_version="v1beta", timeout=180_000,
                                                         retry_options=types.HttpRetryOptions(attempts=1)))
    results = json.loads(RESULTS.read_text(encoding="utf-8")) if RESULTS.exists() else {"images": []}
    done = {(r["model"], r["prompt_name"]) for r in results["images"] if r["status"] == "ok"}

    def save():
        RESULTS.write_text(json.dumps(results, indent=2, ensure_ascii=False), encoding="utf-8")

    for model, (folder, price, size) in MODELS.items():
        (OUT / folder).mkdir(parents=True, exist_ok=True)
        for name, prompt in PROMPTS:
            if (model, name) in done or list((OUT / folder).glob(f"{name}.*")):
                print(f"skip   {model:28} {name} (already generated)")
                continue
            body = request_body(model, prompt)
            entry = {"model": model, "prompt_name": name, "prompt": prompt,
                     "settings": body["response_format"], "started": datetime.now().isoformat(timespec="seconds")}
            t0 = time.perf_counter()
            try:
                interaction = client.interactions.create(**body, automatic_continuation=False)
                latency = time.perf_counter() - t0
                data = image_bytes(interaction)
                info = image_info(data)
                if info is None:
                    raise ValueError("returned data is not a PNG or JPEG")
            except Exception as error:  # stop the whole run: no retry, no other model
                entry.update(status="error", latency_seconds=round(time.perf_counter() - t0, 2),
                             error=f"{type(error).__name__}: {str(error)[:400]}")
                results["images"].append(entry)
                save()
                print(f"ERROR  {model:28} {name}: {entry['error']}")
                sys.exit(1)
            fmt, w, h = info
            path = OUT / folder / f"{name}.{fmt}"
            path.write_bytes(data)
            entry.update(status="ok", latency_seconds=round(latency, 2), file=path.relative_to(ROOT).as_posix(),
                         format=fmt, width=w, height=h, aspect=round(w / h, 4), bytes=len(data),
                         interaction_status=getattr(interaction, "status", None),
                         usage=usage_of(interaction), list_price_usd=price,
                         warnings=[] if abs(w / h - 16 / 9) < 0.02 else [f"aspect {w}x{h} is not 16:9"])
            results["images"].append(entry)
            save()
            print(f"ok     {model:28} {name}: {w}x{h} {fmt} {latency:.1f}s")
    print("done")


if __name__ == "__main__":
    main()
