"""Pipeline 7 - Image Generation (V1).

Workflow nodes covered:
  Image Prompt Processing  (code only): image_prompt + VisualStyleGuide +
                            orientation + quality/composition + no-text rule -> final prompt
  AI Image Generation       one image per shot, saved locally
  Generated Images          SHOT_001.png/.jpg ... + manifest.json

Provider (the only one): Google Gemini image generation,
  gemini-3.1-flash-lite-image (Gemini 3.1 Flash-Lite Image, stable) at
  1K in Standard (non-batch) mode, through the v1beta Interactions API with the
  existing GOOGLE_API_KEY. Switched back on 2026-12-02 from gemini-3.1-flash-image
  to halve the image cost for low-cost test videos (gemini-3.1-flash-image gave
  clearer, more accurate images in model_comparison/ at 2x the price). It
  generates the 16:9 landscape frame natively (1K = 1376x768), so no
  square-to-16:9 crop is needed: Video Assembly only trims a few pixels to exact
  16:9 and scales to 1280x720.
  PAID: image output has no free tier ($0.0336 per 1K image + $0.25 per 1M
  prompt tokens, Standard pricing checked 2026-12-02).

Images are generated one at a time; existing valid images are skipped (never
generated twice, never overwritten); the run stops at the first API/provider
error (no retries, no other provider).
"""

import base64
import json
import re
import struct
from datetime import datetime
from pathlib import Path

from schemas.storyboard_schema import Storyboard
from schemas.video_requirements_schema import VideoRequirements
from schemas.visual_style_guide_schema import VisualStyleGuide

IMAGE_MODEL = "gemini-3.1-flash-lite-image"
IMAGE_SIZE = "1K"                      # 16:9 at 1K = 1376x768 (>= the 1280x720 video frame)
# Standard (non-batch) paid price per output image, Gemini API pricing page, checked
# 2026-12-02. Only 1K is used (the model also offers 512 / 2K / 4K, not priced here).
PRICE_PER_IMAGE_USD = {"1K": 0.0336}
PROVIDERS = {
    "gemini": {"model": IMAGE_MODEL, "price_usd": PRICE_PER_IMAGE_USD[IMAGE_SIZE],
               "max_prompt_chars": None, "native_aspect": True, "api_version": "v1beta"},
}
DEFAULT_PROVIDER = "gemini"

# The final video is 1280x720 (workflow)
MIN_WIDTH, MIN_HEIGHT = 1280, 720
# For cropped providers: the centre 16:9 crop should be at least this big (then upscaled)
MIN_CROP_WIDTH = 1024

NO_TEXT_RULE = ("Absolutely no text, letters, words, numbers, digits, symbols, labels, "
                "captions, logos or watermarks anywhere in the image. "
                "All devices and objects are generic and unbranded, with plain surfaces: "
                "no logo, emblem or brand mark on any screen, bezel, stand or casing. "
                "Screens show only simple abstract shapes.")

HEX_COLOUR = re.compile(r"\s*#[0-9A-Fa-f]{6}\b")
TEXT_RULE_WORDS = re.compile(r"\b(text|labels?|watermarks?|logos?|letters?)\b", re.IGNORECASE)


# ---------------- Image Prompt Processing (code only) ----------------

def aspect_ratio(orientation: str) -> str:
    return "16:9" if orientation == "landscape" else "9:16"


def short_role(role: str) -> str:
    """'Used for tech canvases, deep backdrops, and ...' -> 'tech canvases'."""
    role = re.sub(r"^(used for|for)\s+", "", role.strip(), flags=re.IGNORECASE)
    return role.split(",")[0].split(" and ")[0].strip()


def colour_names(palette: list[str], roles: str | bool = "full") -> list[str]:
    """Readable colours with their visual roles, never hex codes (image models
    tend to draw hex codes as text).
      roles="full":  'Oxygenated Red (Left chambers, aorta, and oxygen-rich blood flow)'
      roles="short": 'Oxygenated Red (Left chambers)'
      roles="none":  'Oxygenated Red'
    """
    roles = {True: "full", False: "none"}.get(roles, roles)
    names = []
    for entry in palette:
        name, _, use = HEX_COLOUR.sub("", entry).partition(" - ")
        name, use = name.strip(), use.strip()
        if roles == "none" or not use:
            names.append(name)
        else:
            names.append(f"{name} ({use if roles == 'full' else short_role(use)})")
    return names


QUALITY_LINE = ("Quality: a high-quality educational image with strong visual storytelling: "
                "cinematic composition, considered high-quality lighting, a detailed but "
                "uncluttered environment, and a scientifically accurate depiction of the subject "
                "(correct shapes, proportions and physical behaviour). Keep the style above.")


def composition_line(orientation: str, provider: str = DEFAULT_PROVIDER) -> str:
    """The frame is generated natively in the video's aspect ratio. The video slowly
    zooms or pans (up to ~1.15x), trimming up to ~8% at each edge, so the subject
    must sit well inside the frame."""
    return (f"Composition: {aspect_ratio(orientation)} {orientation} frame, framed for an "
            "educational video. One clear focal subject, positioned well inside the frame and "
            "away from all edges (a slow zoom or pan will trim the edges); leave space around it "
            "and keep a clear separation between subject and background.")


def position_phrase(x: float, y: float) -> str:
    """Frame position in words for the image model: (0.2, 0.3) -> 'left third, upper part'."""
    horizontal = "left third" if x < 0.38 else "right third" if x > 0.62 else "centre"
    vertical = "upper part" if y < 0.38 else "lower part" if y > 0.62 else "middle"
    if vertical == "middle":
        return horizontal
    return f"{horizontal}, {vertical}"


def build_content_first_prompt(shot, guide: VisualStyleGuide, orientation: str,
                               provider: str = DEFAULT_PROVIDER) -> str:
    """Phase 1 prompt for shots planned with key_concept / must_show / focus_points:
    the shot's content comes first and the style block is compact (background and
    mood dropped, short colour roles) so the model attends to what must be shown."""
    consistency = [HEX_COLOUR.sub("", r).strip().rstrip(".") + "." for r in guide.consistency_rules
                   if not TEXT_RULE_WORDS.search(r)]
    parts = [f"Show: {shot.key_concept.strip().rstrip('.')}.", shot.image_prompt.strip()]
    if shot.must_show:
        parts.append("Must show: " + "; ".join(s.strip().rstrip(".") for s in shot.must_show) + ".")
    if shot.must_avoid:
        parts.append("Must not show: " + "; ".join(s.strip().rstrip(".") for s in shot.must_avoid) + ".")
    if shot.focus_points:
        parts.append("Placement: " + "; ".join(f"the {f.label.strip()} in the {position_phrase(f.x, f.y)}"
                                               for f in shot.focus_points) + ".")
    parts += [f"Style: {guide.art_style}",
              "Colours: " + "; ".join(colour_names(guide.color_palette, "short")) + ".",
              f"Lighting: {guide.lighting_style}",
              (f"Composition: {aspect_ratio(orientation)} {orientation} frame for an educational "
               "video; place the subjects as stated in Placement, each fully inside the frame and "
               "clear of the outer edges; keep a clear separation between subjects and background."),
              QUALITY_LINE]
    if consistency:
        parts.append("Consistency: " + " ".join(consistency))
    return "\n".join(parts + [NO_TEXT_RULE])


def build_image_prompt(image_prompt: str, guide: VisualStyleGuide, orientation: str,
                       provider: str = DEFAULT_PROVIDER, shot=None) -> str:
    """Final prompt for one shot. With a Phase 1 shot (key_concept set) the
    content-first prompt is used; otherwise the original prompt below, unchanged,
    so images of earlier runs keep matching their recorded prompts.

    Original prompt = shot content (unchanged), compact style block, composition, no-text rule.

    If the provider has a prompt-length limit, optional details are removed
    step by step; the consistency rules (e.g. "flat 2D") are essential style
    and are kept as long as possible:
      1. colour roles shortened to their first phrase
      2. background and mood dropped
      3. colour names without roles
      4. consistency rules dropped
    Shot content, art style, colours, lighting, composition and the no-text
    rule are always kept."""
    if shot is not None and getattr(shot, "key_concept", ""):
        return build_content_first_prompt(shot, guide, orientation, provider)
    consistency = [HEX_COLOUR.sub("", r).strip().rstrip(".") + "." for r in guide.consistency_rules
                   if not TEXT_RULE_WORDS.search(r)]  # the no-text rule is added once below

    def core(roles):
        return [image_prompt.strip(), f"Style: {guide.art_style}",
                "Colours: " + "; ".join(colour_names(guide.color_palette, roles)) + ".",
                f"Lighting: {guide.lighting_style}"]

    optional = [f"Background: {guide.environment_style}", f"Mood: {guide.visual_mood}"]
    frame = [composition_line(orientation, provider), QUALITY_LINE]
    extra = ["Consistency: " + " ".join(consistency)] if consistency else []

    limit = PROVIDERS[provider]["max_prompt_chars"]
    for parts in (core("full") + optional + frame + extra + [NO_TEXT_RULE],
                  core("short") + optional + frame + extra + [NO_TEXT_RULE],
                  core("short") + frame + extra + [NO_TEXT_RULE],
                  core("none") + frame + extra + [NO_TEXT_RULE],
                  core("none") + frame + [NO_TEXT_RULE]):
        prompt = "\n".join(parts)
        if limit is None or len(prompt) <= limit:
            return prompt
    # Last resort: shorten the style block but always keep the frame and no-text rule
    tail = "\n" + "\n".join(frame + [NO_TEXT_RULE])
    return "\n".join(core("none"))[: limit - len(tail)].rstrip() + tail


# ---------------- Image checks (offline, no extra dependencies) ----------------

PNG_SIGNATURE = b"\x89PNG\r\n\x1a\n"


def png_size(data: bytes) -> tuple[int, int] | None:
    """(width, height) from a PNG header, or None if the bytes are not a PNG."""
    if len(data) < 24 or not data.startswith(PNG_SIGNATURE) or data[12:16] != b"IHDR":
        return None
    return struct.unpack(">II", data[16:24])


def jpeg_size(data: bytes) -> tuple[int, int] | None:
    """(width, height) from a JPEG's SOF marker, or None if not a JPEG."""
    if not data.startswith(b"\xff\xd8"):
        return None
    i = 2
    while i + 9 < len(data):
        if data[i] != 0xFF:
            i += 1
            continue
        marker = data[i + 1]
        if marker in (0xD8, 0x01) or 0xD0 <= marker <= 0xD7:  # markers without a length
            i += 2
            continue
        length = struct.unpack(">H", data[i + 2:i + 4])[0]
        if 0xC0 <= marker <= 0xCF and marker not in (0xC4, 0xC8, 0xCC):  # SOFn
            height, width = struct.unpack(">HH", data[i + 5:i + 9])
            return width, height
        i += 2 + length
    return None


def image_info(data: bytes) -> tuple[str, int, int] | None:
    """('png'|'jpg', width, height) or None for an unknown/invalid image."""
    if (size := png_size(data)):
        return "png", *size
    if (size := jpeg_size(data)):
        return "jpg", *size
    return None


def crop_16x9(width: int, height: int, orientation: str) -> tuple[int, int]:
    """Largest centred 16:9 (or 9:16) crop that fits in width x height."""
    if orientation == "landscape":
        w = min(width, height * 16 // 9)
        return w, w * 9 // 16
    h = min(height, width * 16 // 9)
    return h * 9 // 16, h


def image_problems(data: bytes, orientation: str, provider: str = DEFAULT_PROVIDER) -> list[str]:
    """Problems with one generated image (empty list = image is usable).

    Gemini images must be the native 16:9 frame at >= 1280x720. Images recorded
    by an earlier provider in old run folders (not native 16:9) are still
    validated by the crop rule: the centred 16:9 crop must be >= 1024 wide.
    """
    info = image_info(data)
    if info is None:
        return ["not a valid PNG or JPEG image"]
    _fmt, width, height = info
    problems = []
    if PROVIDERS.get(provider, {}).get("native_aspect", False):
        target = 16 / 9 if orientation == "landscape" else 9 / 16
        if abs(width / height - target) > 0.05 * target:
            problems.append(f"aspect ratio {width}x{height} is not {aspect_ratio(orientation)}")
        low_w, low_h = (MIN_WIDTH, MIN_HEIGHT) if orientation == "landscape" else (MIN_HEIGHT, MIN_WIDTH)
        if width < low_w or height < low_h:
            problems.append(f"{width}x{height} is smaller than the {low_w}x{low_h} video frame")
    else:
        crop_w, crop_h = crop_16x9(width, height, orientation)
        if max(crop_w, crop_h) < MIN_CROP_WIDTH:
            problems.append(f"{width}x{height} gives only a {crop_w}x{crop_h} "
                            f"{aspect_ratio(orientation)} crop (needs >= {MIN_CROP_WIDTH})")
    if len(data) < 10_000:
        problems.append(f"file is suspiciously small ({len(data)} bytes)")
    return problems


def estimate_cost(n_images: int, provider: str = DEFAULT_PROVIDER, size: str = IMAGE_SIZE) -> float:
    """USD estimate (paid tier; Gemini image output has no free tier)."""
    if provider not in PROVIDERS:
        raise ValueError(f"unknown image provider: {provider}")
    return round(n_images * PRICE_PER_IMAGE_USD[size], 4)


# ---------------- Provider: Gemini (the only one) ----------------

def gemini_image_request(prompt: str, orientation: str = "landscape", size: str = IMAGE_SIZE,
                         model: str = IMAGE_MODEL) -> dict:
    """Body of one Interactions API image request (documented format). No mime_type:
    the returned format (PNG or JPEG) is detected from the bytes by image_info()."""
    return {"model": model, "input": prompt,
            "response_format": {"type": "image", "aspect_ratio": aspect_ratio(orientation),
                                "image_size": size}}


def image_from_interaction(interaction) -> bytes:
    """Image bytes from an Interactions API response (base64 or raw). Anything else
    (no image, unfinished interaction, not a PNG/JPEG) raises, so the run stops."""
    status = getattr(interaction, "status", None)
    data = getattr(getattr(interaction, "output_image", None), "data", None)
    if not data:  # convenience property missing: look through the output steps
        for step in getattr(interaction, "steps", None) or []:
            for block in getattr(step, "content", None) or []:
                if getattr(block, "type", None) == "image" and getattr(block, "data", None):
                    data = block.data
    if not data:
        raise ValueError(f"the model returned no image (status: {status})")
    if status not in (None, "completed"):
        raise ValueError(f"interaction not completed (status: {status})")
    if isinstance(data, str):
        data = base64.b64decode(data)
    if image_info(data) is None:
        raise ValueError("the model returned data that is not a PNG or JPEG image")
    return data


def gemini_image_generator(model: str = IMAGE_MODEL, size: str = IMAGE_SIZE,
                           orientation: str = "landscape", timeout_seconds: int = 180):
    """Return generate(prompt) -> image bytes via the Gemini Interactions API
    (GOOGLE_API_KEY from .env, never printed). Exactly one HTTP request per image:
    SDK retries off (attempts=1), no automatic continuation; any error propagates
    so the run stops."""
    import os
    from dotenv import load_dotenv
    from google import genai
    from google.genai import types

    load_dotenv()
    if not os.getenv("GOOGLE_API_KEY"):
        raise ValueError("GOOGLE_API_KEY must be set in .env")
    client = genai.Client(
        api_key=os.getenv("GOOGLE_API_KEY"),
        http_options=types.HttpOptions(api_version=PROVIDERS["gemini"]["api_version"],
                                       timeout=timeout_seconds * 1000,
                                       retry_options=types.HttpRetryOptions(attempts=1)),
    )

    def generate(prompt: str) -> bytes:
        interaction = client.interactions.create(
            **gemini_image_request(prompt, orientation, size, model), automatic_continuation=False)
        return image_from_interaction(interaction)

    return generate


def image_generator(provider: str = DEFAULT_PROVIDER, orientation: str = "landscape"):
    """The image generator. Gemini is the only provider; there is no fallback."""
    if provider == "gemini":
        return gemini_image_generator(orientation=orientation)
    raise ValueError(f"unknown image provider: {provider!r} (Gemini is the only image provider)")


# ---------------- Generation ----------------

class RunConflictError(ValueError):
    """The run folder cannot be used safely (e.g. it holds images for a different storyboard)."""


def run_folder(topic: str, run_name: str | None = None, base: str = "output") -> Path:
    """output/<run-name>/ . Without a run name: output/<topic-slug>-<YYYYmmdd-HHMMSS>/.
    Re-using the same run name resumes that run."""
    if run_name:
        return Path(base) / run_name
    slug = re.sub(r"[^a-z0-9]+", "-", topic.lower()).strip("-")[:40] or "video"
    return Path(base) / f"{slug}-{datetime.now():%Y%m%d-%H%M%S}"


def existing_image(images_dir: Path, shot_id: str) -> Path | None:
    for ext in ("png", "jpg"):
        if (path := images_dir / f"{shot_id}.{ext}").exists():
            return path
    return None


def load_manifest(out_dir: Path) -> dict | None:
    path = Path(out_dir) / "manifest.json"
    return json.loads(path.read_text(encoding="utf-8")) if path.exists() else None


def image_entry(shot, path: Path | None, data: bytes | None, prompt: str, provider: str,
                orientation: str, status: str, error: str | None = None,
                skipped_existing: bool = False) -> dict:
    """One manifest entry: everything needed to resume, review and assemble the video."""
    info = image_info(data) if data else None
    width, height = (info[1], info[2]) if info else (None, None)
    return {
        "shot_id": shot.shot_id,
        "script_scene_number": shot.script_scene_number,
        "file": f"images/{path.name}" if path else None,
        "provider": provider,
        "model": PROVIDERS[provider]["model"],
        "prompt": prompt,
        "format": info[0] if info else None,
        "width": width,
        "height": height,
        "status": status,
        "error": error,
        "problems": image_problems(data, orientation, provider) if data else [],
        "crop_required": not PROVIDERS[provider]["native_aspect"],
        "crop_16x9": list(crop_16x9(width, height, orientation)) if info else None,
        "skipped_existing": skipped_existing,
    }


def plan_images(storyboard: Storyboard, guide: VisualStyleGuide, requirements: VideoRequirements,
                out_dir: Path, shot_ids: list[str] | None = None,
                provider: str = DEFAULT_PROVIDER) -> dict:
    """Dry run (no API calls): which shots would be generated, skipped, or conflict.

    skip      - a valid image already exists for the same prompt (never generated twice)
    generate  - no valid image yet
    conflicts - an image exists but was made for a DIFFERENT prompt (another
                storyboard or style): the run must stop rather than reuse it
    """
    orientation = requirements.orientation
    images_dir = Path(out_dir) / "images"
    manifest = load_manifest(out_dir) or {"shots": {}}
    plan = {"provider": provider, "model": PROVIDERS[provider]["model"], "out_dir": str(out_dir),
            "generate": [], "skip": [], "conflicts": []}
    for shot in storyboard.shots:
        if shot_ids is not None and shot.shot_id not in shot_ids:
            continue
        path = existing_image(images_dir, shot.shot_id)
        if not path or image_problems(path.read_bytes(), orientation, provider):
            plan["generate"].append(shot.shot_id)
            continue
        recorded = manifest["shots"].get(shot.shot_id, {})
        prompt = build_image_prompt(shot.image_prompt, guide, orientation, provider, shot)
        if recorded.get("prompt") and recorded["prompt"] != prompt:
            plan["conflicts"].append(shot.shot_id)
        else:
            plan["skip"].append(shot.shot_id)
    plan["n_generate"] = len(plan["generate"])
    plan["estimated_cost_usd"] = estimate_cost(len(plan["generate"]), provider)
    return plan


def generate_images(storyboard: Storyboard, guide: VisualStyleGuide,
                    requirements: VideoRequirements, out_dir: Path, generate,
                    shot_ids: list[str] | None = None, provider: str = DEFAULT_PROVIDER) -> dict:
    """Generate one image per shot into out_dir/images and write out_dir/manifest.json.

    `generate(prompt) -> bytes` is injected (Gemini, or a fake in
    tests). `shot_ids` limits the run (e.g. 1 test image). Images are made one
    at a time, in storyboard order. Existing valid images for the same prompt
    are skipped (no API call). Before any call, the run stops if shot IDs are
    duplicated or the folder holds images for a different prompt. Any exception
    from `generate` stops the run (after saving the manifest); there is no
    automatic switch to another provider.
    """
    ids = [s.shot_id for s in storyboard.shots]
    duplicates = sorted({i for i in ids if ids.count(i) > 1})
    if duplicates:
        raise RunConflictError(f"duplicate shot IDs in the storyboard: {duplicates}")
    plan = plan_images(storyboard, guide, requirements, out_dir, shot_ids, provider)
    if plan["conflicts"]:
        raise RunConflictError(f"{out_dir} already has images for different prompts "
                               f"{plan['conflicts']}; use a new run name")

    orientation = requirements.orientation
    images_dir = Path(out_dir) / "images"
    images_dir.mkdir(parents=True, exist_ok=True)
    manifest_path = Path(out_dir) / "manifest.json"
    cropped = not PROVIDERS[provider]["native_aspect"]
    manifest = load_manifest(out_dir) or {
        "provider": provider, "model": PROVIDERS[provider]["model"],
        "aspect_ratio": aspect_ratio(orientation), "crop_required": cropped,
        "note": ("Images are centre-cropped to the frame and scaled to 1280x720 "
                 "by Video Assembly.") if cropped else "",
        "shots": {}}

    def save_manifest():
        manifest_path.write_text(json.dumps(manifest, indent=2, ensure_ascii=False), encoding="utf-8")

    for shot in storyboard.shots:
        if shot_ids is not None and shot.shot_id not in shot_ids:
            continue
        prompt = build_image_prompt(shot.image_prompt, guide, orientation, provider, shot)

        if shot.shot_id in plan["skip"]:
            path = existing_image(images_dir, shot.shot_id)
            manifest["shots"][shot.shot_id] = image_entry(
                shot, path, path.read_bytes(), prompt, provider, orientation, "ok",
                skipped_existing=True)
            continue  # already generated: never generate twice

        try:
            data = generate(prompt)
        except Exception as error:
            manifest["shots"][shot.shot_id] = image_entry(
                shot, None, None, prompt, provider, orientation, "error",
                error=f"{type(error).__name__}: {str(error)[:200]}")
            save_manifest()
            raise
        info = image_info(data)
        path = images_dir / f"{shot.shot_id}.{info[0] if info else 'bin'}"
        path.write_bytes(data)
        entry = image_entry(shot, path, data, prompt, provider, orientation, "ok")
        if entry["problems"]:
            entry["status"] = "invalid"
        manifest["shots"][shot.shot_id] = entry
        save_manifest()

    save_manifest()
    return manifest


# ---------------- Run validation (offline) ----------------

def validate_run(out_dir: Path, storyboard: Storyboard, orientation: str,
                 shot_ids: list[str] | None = None) -> list[str]:
    """Problems with a finished run (empty list = images are ready for assembly).

    Checks the manifest, the shot -> image mapping and every image file.
    Cannot check for text, logos or visual quality: that needs a human review.
    """
    try:
        manifest = load_manifest(out_dir)
    except json.JSONDecodeError as error:
        return [f"manifest.json is not valid JSON: {error}"]
    if not manifest or not isinstance(manifest.get("shots"), dict):
        return ["manifest.json is missing or has no 'shots'"]

    problems = []
    ids = [s.shot_id for s in storyboard.shots]
    if len(ids) != len(set(ids)):
        problems.append("duplicate shot IDs in the storyboard")
    expected = [i for i in ids if shot_ids is None or i in shot_ids]
    entries = manifest["shots"]

    unknown = sorted(set(entries) - set(ids))
    if unknown:
        problems.append(f"manifest has shots that are not in the storyboard: {unknown}")
    files = [e.get("file") for e in entries.values() if e.get("file")]
    if len(files) != len(set(files)):
        problems.append("two shots point to the same image file")

    for shot_id in expected:
        entry = entries.get(shot_id)
        if not entry:
            problems.append(f"{shot_id}: no image mapping in the manifest")
            continue
        if entry.get("shot_id", shot_id) != shot_id:
            problems.append(f"{shot_id}: manifest entry is labelled {entry.get('shot_id')}")
        if entry.get("status") != "ok":
            problems.append(f"{shot_id}: status {entry.get('status')} {entry.get('error') or ''}".strip())
            continue
        path = Path(out_dir) / (entry.get("file") or "")
        if not entry.get("file") or not path.is_file():
            problems.append(f"{shot_id}: image file missing ({entry.get('file')})")
            continue
        if path.stem != shot_id:
            problems.append(f"{shot_id}: mapped to a file named {path.name}")
        data = path.read_bytes()
        if not data:
            problems.append(f"{shot_id}: image file is empty")
            continue
        provider = entry.get("provider", manifest.get("provider", DEFAULT_PROVIDER))
        problems += [f"{shot_id}: {p}" for p in image_problems(data, orientation, provider)]
    return problems
