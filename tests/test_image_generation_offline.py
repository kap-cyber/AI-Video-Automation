"""Offline unit test for Pipeline 7 - Image Generation (V1, Gemini 3.1 Flash Image).

Zero API calls: a fake generator stands in for the image provider and the
Gemini client is mocked.
Run from the project root:
    python -m tests.test_image_generation_offline
"""

import base64
import json
import struct
import sys
import tempfile
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

import pipelines.image_generation as P7
from pipelines.image_generation import (
    IMAGE_MODEL, IMAGE_SIZE, NO_TEXT_RULE, PROVIDERS, QUALITY_LINE, RunConflictError,
    build_image_prompt, crop_16x9, estimate_cost, gemini_image_generator, gemini_image_request,
    generate_images, image_from_interaction, image_generator, image_info, image_problems,
    plan_images, png_size, run_folder, validate_run,
)
from schemas.storyboard_schema import Storyboard
from schemas.video_requirements_schema import VideoRequirements
from schemas.visual_style_guide_schema import VisualStyleGuide

FIXTURES = Path(__file__).parent / "fixtures"
OUTPUT = Path(__file__).parent / "output"
REQUIREMENTS = VideoRequirements.model_validate(
    json.loads((FIXTURES / "research_reports.json").read_text(encoding="utf-8"))["ai_beginners"]["video_requirements"])
GUIDES = {k: VisualStyleGuide.model_validate(v) for k, v in
          json.loads((FIXTURES / "style_guides.json").read_text(encoding="utf-8")).items() if k != "note"}
GUIDE = GUIDES["ai_beginners"]
BOARDS = json.loads((OUTPUT / "storyboards_gemini.json").read_text(encoding="utf-8"))
STORYBOARD = Storyboard.model_validate(BOARDS["Test 1 - AI for beginners (2 min)"]["storyboard"])
SAMPLES = [s.shot_id for s in STORYBOARD.shots[:3]]


# ---------------- Fakes (no network) ----------------

def fake_png(width, height, padding=20_000):
    """Bytes with a real PNG signature + IHDR header (enough for the size checks)."""
    ihdr = struct.pack(">II", width, height) + b"\x08\x02\x00\x00\x00"
    return b"\x89PNG\r\n\x1a\n" + struct.pack(">I", 13) + b"IHDR" + ihdr + b"\x00" * (4 + padding)


def fake_jpeg(width, height, padding=20_000):
    """Bytes with SOI, an APP0 segment and a baseline SOF0 header (enough for the size checks)."""
    app0 = b"\xff\xe0" + struct.pack(">H", 16) + b"JFIF\x00" + b"\x01\x01\x00\x00\x01\x00\x01\x00\x00"
    sof0 = b"\xff\xc0" + struct.pack(">HBHHB", 11, 8, height, width, 1) + b"\x01\x11\x00"
    return b"\xff\xd8" + app0 + sof0 + b"\x00" * padding + b"\xff\xd9"


class FakeGenerator:
    """Records every prompt it receives; can fail on a given call."""
    def __init__(self, fail_on_call=None):
        self.prompts, self.fail_on_call = [], fail_on_call

    @property
    def calls(self):
        return len(self.prompts)

    def __call__(self, prompt):
        self.prompts.append(prompt)
        if self.calls == self.fail_on_call:
            raise RuntimeError("429 quota exceeded (simulated)")
        return fake_png(1376, 768)  # what Gemini returns for 16:9 at 1K


def all_prompts(provider="gemini"):
    """Final prompts for every shot of every saved storyboard."""
    keys = {"Test 1 - AI for beginners (2 min)": "ai_beginners", "Test 2 - Human heart (5 min)": "heart",
            "Test 3 - Transformers (10 min)": "transformers"}
    return [build_image_prompt(s["image_prompt"], GUIDES[key], "landscape", provider)
            for name, key in keys.items() for s in BOARDS[name]["storyboard"]["shots"]]


def interaction(data=None, status="completed", encode=True, steps=None):
    """A fake Interactions API response."""
    image = None
    if data is not None:
        image = SimpleNamespace(data=base64.b64encode(data).decode() if encode else data)
    return SimpleNamespace(status=status, output_image=image, steps=steps)


def run(generator, out_dir, shot_ids=SAMPLES, board=STORYBOARD, guide=GUIDE):
    return generate_images(board, guide, REQUIREMENTS, Path(out_dir), generator, shot_ids, "gemini")


# ---------------- Checks ----------------

def run_checks():
    first = STORYBOARD.shots[0]
    prompt = build_image_prompt(first.image_prompt, GUIDE, "landscape")
    prompts = all_prompts()
    checks = {}

    # --- Configuration ---
    checks["model: gemini-3.1-flash-lite-image, 1K, Standard $0.0336/image, v1beta"] = (
        IMAGE_MODEL == "gemini-3.1-flash-lite-image" and IMAGE_SIZE == "1K"
        and PROVIDERS["gemini"]["model"] == IMAGE_MODEL and PROVIDERS["gemini"]["price_usd"] == 0.0336
        and PROVIDERS["gemini"]["api_version"] == "v1beta")
    checks["Gemini is the only provider; Cloudflare code removed"] = (
        list(PROVIDERS) == ["gemini"] and not hasattr(P7, "cloudflare_image_generator")
        and "cloudflare" not in Path(P7.__file__).read_text(encoding="utf-8").lower())

    # --- Prompt processing ---
    checks["shot image_prompt kept unchanged at the start"] = prompt.startswith(first.image_prompt.strip())
    checks["no hex colour codes in any prompt"] = all("#" not in p for p in prompts)
    checks["colours: readable names with their visual roles"] = "Deep Navy (" in prompt
    checks["style block: art style, colours, lighting, background, mood, consistency"] = all(
        k in prompt for k in ("Style: ", "Colours: ", "Lighting: ", "Background: ", "Mood: ", "Consistency: "))
    checks["composition: native 16:9 landscape, subject away from edges, space around it"] = all(
        w in prompt for w in ("16:9 landscape frame", "away from all edges", "leave space"))
    checks["quality line: cinematic, lighting, scientifically accurate"] = (
        QUALITY_LINE in prompt and all(w in QUALITY_LINE for w in ("cinematic", "lighting", "scientifically accurate")))
    checks["no-text rule covers text, numbers, logos, watermarks, branding"] = all(
        w in NO_TEXT_RULE for w in ("text", "numbers", "logos", "watermarks", "unbranded"))
    checks["no-text rule appears exactly once, at the end"] = (
        prompt.count(NO_TEXT_RULE) == 1 and prompt.endswith(NO_TEXT_RULE))
    checks[f"all {len(prompts)} saved-storyboard prompts complete"] = all(
        "Style: " in p and "Composition: " in p and "Quality: " in p and p.endswith(NO_TEXT_RULE)
        for p in prompts)

    # --- Image formats, sizes, aspect ratio ---
    checks["PNG and JPEG size read from header"] = (
        png_size(fake_png(1376, 768)) == (1376, 768) and image_info(fake_jpeg(1376, 768)) == ("jpg", 1376, 768))
    checks["1376x768 (16:9 at 1K) accepted"] = image_problems(fake_png(1376, 768), "landscape") == []
    checks["square 1024x1024 rejected (not 16:9)"] = any(
        "aspect" in p for p in image_problems(fake_png(1024, 1024), "landscape"))
    checks["1024x576 rejected (smaller than 1280x720)"] = any(
        "smaller" in p for p in image_problems(fake_png(1024, 576), "landscape"))
    checks["unknown format and tiny file rejected"] = (
        image_problems(b"GIF89a" + b"0" * 20_000, "landscape") == ["not a valid PNG or JPEG image"]
        and any("small" in p for p in image_problems(fake_png(1376, 768, padding=10), "landscape")))
    checks["16:9 trim for Video Assembly: 1376x768 -> 1365x767"] = crop_16x9(1376, 768, "landscape") == (1365, 767)
    checks["legacy run folders (earlier square images) still validate by the crop rule"] = (
        image_problems(fake_jpeg(1024, 1024), "landscape", "legacy") == [])

    # --- Request, response extraction, generator (no network) ---
    body = gemini_image_request("A prism", "landscape")
    checks["request: model, prompt, image response 16:9 at 1K"] = body == {
        "model": "gemini-3.1-flash-lite-image", "input": "A prism",
        "response_format": {"type": "image", "aspect_ratio": "16:9", "image_size": "1K"}}
    from google.genai._gaos.models import CreateInteractionRequest
    dumped = CreateInteractionRequest(body=body).model_dump(mode="json", exclude_none=True)["body"]
    checks["SDK request model accepts the body and keeps every field"] = dumped == body
    png = fake_png(1376, 768)
    block = SimpleNamespace(type="image", data=base64.b64encode(png).decode())
    checks["response: base64 image, raw bytes and step content all extracted"] = (
        image_from_interaction(interaction(png)) == png
        and image_from_interaction(interaction(png, encode=False)) == png
        and image_from_interaction(interaction(steps=[SimpleNamespace(content=[block])])) == png)
    bad = 0
    for resp in (interaction(), interaction(png, status="in_progress"), interaction(b"<html>error</html>" * 50)):
        try:
            image_from_interaction(resp)
        except ValueError:
            bad += 1
    checks["invalid responses (no image / unfinished / not an image) raise"] = bad == 3

    from google import genai
    client = mock.MagicMock()
    client.interactions.create.return_value = interaction(png)
    with mock.patch("dotenv.load_dotenv"), mock.patch.dict("os.environ", {"GOOGLE_API_KEY": "offline-test"}), \
            mock.patch.object(genai, "Client", return_value=client) as ctor:
        out = gemini_image_generator()("A prism")
    options = ctor.call_args.kwargs["http_options"]
    call = client.interactions.create.call_args.kwargs
    checks["generator: v1beta, SDK retries off, one call, no auto-continuation, image returned"] = (
        options.api_version == "v1beta" and options.retry_options.attempts == 1
        and client.interactions.create.call_count == 1 and call["automatic_continuation"] is False
        and call["model"] == "gemini-3.1-flash-lite-image" and out == png)
    client.interactions.create.reset_mock()
    client.interactions.create.side_effect = RuntimeError("429 RESOURCE_EXHAUSTED (simulated)")
    with mock.patch("dotenv.load_dotenv"), mock.patch.dict("os.environ", {"GOOGLE_API_KEY": "offline-test"}), \
            mock.patch.object(genai, "Client", return_value=client):
        try:
            gemini_image_generator()("A prism")
            raised = False
        except RuntimeError:
            raised = True
    checks["API error propagates after exactly 1 call (no retry)"] = (
        raised and client.interactions.create.call_count == 1)
    with mock.patch("dotenv.load_dotenv"), mock.patch.dict("os.environ", {"GOOGLE_API_KEY": ""}), \
            mock.patch.object(genai, "Client") as never:
        try:
            gemini_image_generator()
            key_stop = False
        except ValueError:
            key_stop = True
    checks["missing GOOGLE_API_KEY fails before any client/API call"] = key_stop and not never.called
    try:
        image_generator("cloudflare")
        no_fallback = False
    except ValueError:
        no_fallback = True
    checks["unknown provider (e.g. cloudflare) rejected; no fallback"] = no_fallback
    checks["cost: 6 images = $0.2016 (Standard, 1K)"] = estimate_cost(6) == 0.2016

    with tempfile.TemporaryDirectory() as tmp:
        # --- Dry run ---
        plan = plan_images(STORYBOARD, GUIDE, REQUIREMENTS, Path(tmp), SAMPLES)
        checks["dry run: 3 to generate, 0 skipped, $0.1008, no files written"] = (
            plan["generate"] == SAMPLES and plan["skip"] == [] and plan["estimated_cost_usd"] == 0.1008
            and not any(Path(tmp).iterdir()))

        # --- Generation, manifest, mapping, order ---
        fake = FakeGenerator()
        manifest = run(fake, tmp)
        expected_order = [build_image_prompt(s.image_prompt, GUIDE, "landscape")
                          for s in STORYBOARD.shots if s.shot_id in SAMPLES]
        checks["sequential: one call per shot, in storyboard order"] = fake.prompts == expected_order
        e = manifest["shots"][SAMPLES[0]]
        checks["manifest values: gemini, flash-lite-image, png 1376x768, native 16:9"] = (
            e["provider"] == "gemini" and e["model"] == "gemini-3.1-flash-lite-image"
            and (e["format"], e["width"], e["height"]) == ("png", 1376, 768)
            and e["crop_required"] is False and manifest["crop_required"] is False)
        checks["shot -> image mapping (SHOT_xxx -> images/SHOT_xxx.png)"] = all(
            manifest["shots"][s]["file"] == f"images/{s}.png" and (Path(tmp) / "images" / f"{s}.png").exists()
            for s in SAMPLES)
        checks["validate_run: complete run has no problems"] = validate_run(
            Path(tmp), STORYBOARD, "landscape", SAMPLES) == []

        # --- Skip existing (never overwritten) ---
        before = (Path(tmp) / "images" / f"{SAMPLES[0]}.png").read_bytes()
        rerun = FakeGenerator()
        manifest2 = run(rerun, tmp)
        checks["re-run: 0 calls, existing images kept unchanged, marked skipped"] = (
            rerun.calls == 0 and all(manifest2["shots"][s]["skipped_existing"] for s in SAMPLES)
            and (Path(tmp) / "images" / f"{SAMPLES[0]}.png").read_bytes() == before)

        # --- Different storyboard/style in the same folder: stop before any call ---
        other = FakeGenerator()
        try:
            run(other, tmp, guide=GUIDES["heart"])
            conflict_stopped = False
        except RunConflictError:
            conflict_stopped = True
        checks["images for a different prompt -> stop before any call"] = conflict_stopped and other.calls == 0

        # --- Validation catches broken runs ---
        (Path(tmp) / "images" / f"{SAMPLES[1]}.png").write_bytes(b"")
        checks["validate_run: empty image file detected"] = any(
            SAMPLES[1] in p for p in validate_run(Path(tmp), STORYBOARD, "landscape", SAMPLES))
        (Path(tmp) / "manifest.json").write_text("{not json", encoding="utf-8")
        checks["validate_run: invalid manifest JSON detected"] = "not valid JSON" in validate_run(
            Path(tmp), STORYBOARD, "landscape", SAMPLES)[0]

    with tempfile.TemporaryDirectory() as tmp:
        # --- Stop on error, then resume ---
        failing = FakeGenerator(fail_on_call=2)
        try:
            run(failing, tmp)
            stopped = False
        except RuntimeError:
            stopped = True
        m = json.loads((Path(tmp) / "manifest.json").read_text(encoding="utf-8"))
        checks["provider error stops the run (no 3rd call), error recorded"] = (
            stopped and failing.calls == 2 and m["shots"][SAMPLES[1]]["status"] == "error")
        resume = FakeGenerator()
        run(resume, tmp)
        checks["resume: only the 2 unfinished shots are generated"] = resume.calls == 2

    # --- Duplicate shot IDs stop before any call ---
    dup = Storyboard(shots=[STORYBOARD.shots[0], STORYBOARD.shots[0]])
    with tempfile.TemporaryDirectory() as tmp:
        g = FakeGenerator()
        try:
            run(g, tmp, shot_ids=None, board=dup)
            dup_stopped = False
        except RunConflictError:
            dup_stopped = True
    checks["duplicate shot IDs -> stop before any call"] = dup_stopped and g.calls == 0
    checks["run folder: output/<run-name>/ or a timestamped topic folder"] = (
        run_folder("x", "my-run") == Path("output/my-run")
        and run_folder("How AI works").name.startswith("how-ai-works-"))

    failures = 0
    for name, passed in checks.items():
        print(f"  [{'PASS' if passed else 'FAIL'}] {name}")
        failures += 0 if passed else 1
    print(f"\nTotal failed checks: {failures} of {len(checks)}")
    return failures


# Re-exported for tests/test_image_generation.py
__all__ = ["GUIDE", "REQUIREMENTS", "STORYBOARD"]

if __name__ == "__main__":
    sys.exit(1 if run_checks() else 0)
