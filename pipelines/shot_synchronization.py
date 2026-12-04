"""Pipeline 9 - Shot Synchronization (V1). Python only: no LLM, no API calls.

Workflow node "Shot Synchronization" (merge point of the image and narration
branches): for each storyboard shot, join
    - the generated image          (Pipeline 7, output/<run>/manifest.json)
    - the measured audio duration  (Pipeline 8, output/<run>/audio_manifest.json)
    - the camera movement          (Pipeline 6 storyboard)
override the storyboard's duration estimate with the measured audio length,
and write the result for Pipeline 10:
    output/<run>/sync_manifest.json

Shots are matched by shot_id only (never by position) and kept in storyboard
order. Shot n starts where shot n-1 ends (no gaps, no overlaps); the total is
the sum of the measured durations. Timing is computed in whole milliseconds so
it is exact and deterministic.

Every check runs before anything is written. Any problem (missing or invalid
image/audio, stale prompt or narration, duplicate IDs, manifest mismatch,
bad duration) stops the run with the full list; nothing is substituted,
generated, regenerated, cropped, animated or mixed here. Only
sync_manifest.json is written; rerunning with the same inputs gives the same
file.

The checks reuse the frozen Pipeline 7/8 read-only functions (validate_run,
plan_images, validate_audio_run, plan_audio) without changing them.
"""

import hashlib
import json
import math
import os
from pathlib import Path

from pipelines.audio_generation import (
    DEFAULT_PROVIDER as DEFAULT_TTS_PROVIDER, DEFAULT_VOICE, MANIFEST_NAME as AUDIO_MANIFEST,
    PROVIDERS as TTS_PROVIDERS, plan_audio, validate_audio_run,
)
from pipelines.image_generation import (
    DEFAULT_PROVIDER as DEFAULT_IMAGE_PROVIDER, PROVIDERS as IMAGE_PROVIDERS, plan_images,
    validate_run,
)
from schemas.storyboard_schema import Storyboard
from schemas.video_requirements_schema import VideoRequirements
from schemas.visual_style_guide_schema import VisualStyleGuide

IMAGE_MANIFEST = "manifest.json"
SYNC_MANIFEST = "sync_manifest.json"


class SyncError(ValueError):
    """Inputs are incomplete or conflicting; `problems` lists every issue found."""
    def __init__(self, problems: list[str]):
        self.problems = problems
        super().__init__("shot synchronization stopped:\n  - " + "\n  - ".join(problems))


def storyboard_hash(storyboard: Storyboard) -> str:
    data = json.dumps(storyboard.model_dump(mode="json"), ensure_ascii=False, sort_keys=True)
    return hashlib.sha256(data.encode("utf-8")).hexdigest()[:16]


def read_manifest(path: Path) -> tuple[dict | None, str | None]:
    """(manifest, problem). A missing or unreadable manifest is a problem, never skipped."""
    if not path.is_file():
        return None, f"{path.name} is missing"
    try:
        manifest = json.loads(path.read_text(encoding="utf-8"))
    except (json.JSONDecodeError, UnicodeDecodeError) as error:
        return None, f"{path.name} is not valid JSON: {error}"
    if not isinstance(manifest, dict) or not isinstance(manifest.get("shots"), dict):
        return None, f"{path.name} has no 'shots' mapping"
    return manifest, None


def valid_duration(value) -> bool:
    return (isinstance(value, (int, float)) and not isinstance(value, bool)
            and math.isfinite(value) and value > 0)


def sync_problems(storyboard: Storyboard, guide: VisualStyleGuide, requirements: VideoRequirements,
                  out_dir: Path, shot_ids: list[str] | None = None) -> list[str]:
    """Every reason the run folder cannot be synchronized (empty list = ready). No writes."""
    out_dir = Path(out_dir)
    ids = [s.shot_id for s in storyboard.shots]
    if not ids:
        return ["the storyboard has no shots"]
    problems = []
    duplicates = sorted({i for i in ids if ids.count(i) > 1})
    if duplicates:
        problems.append(f"duplicate shot IDs in the storyboard: {duplicates}")
    if shot_ids is not None:
        if not shot_ids:
            problems.append("no shots selected")
        unknown = [i for i in shot_ids if i not in ids]
        if unknown:
            problems.append(f"selected shots are not in the storyboard: {unknown}")
    if problems:
        return problems
    selected = [i for i in ids if shot_ids is None or i in shot_ids]

    images, problem = read_manifest(out_dir / IMAGE_MANIFEST)
    if problem:
        problems.append(f"images: {problem}")
    audio, problem = read_manifest(out_dir / AUDIO_MANIFEST)
    if problem:
        problems.append(f"audio: {problem}")
    if problems:
        return problems

    # Frozen Pipeline 7/8 checks: files exist, valid, correctly mapped, durations match files
    problems += [f"images: {p}" for p in validate_run(out_dir, storyboard, requirements.orientation, selected)]
    problems += [f"audio: {p}" for p in validate_audio_run(out_dir, storyboard, selected)]

    # Stale inputs: image made for another prompt / audio made from other narration or voice
    image_provider = images.get("provider", DEFAULT_IMAGE_PROVIDER)
    if image_provider not in IMAGE_PROVIDERS:
        problems.append(f"images: unknown provider {image_provider!r} in {IMAGE_MANIFEST}")
    else:
        plan = plan_images(storyboard, guide, requirements, out_dir, selected, image_provider)
        if plan["conflicts"]:
            problems.append(f"images: {plan['conflicts']} were made for a different prompt "
                            "(stale storyboard or style guide)")
    tts_provider = audio.get("provider", DEFAULT_TTS_PROVIDER)
    if tts_provider not in TTS_PROVIDERS:
        problems.append(f"audio: unknown provider {tts_provider!r} in {AUDIO_MANIFEST}")
    else:
        for shot_id in selected:
            entry = audio["shots"].get(shot_id) or {}
            plan = plan_audio(storyboard, out_dir, [shot_id], tts_provider,
                              entry.get("voice", audio.get("voice", DEFAULT_VOICE)))
            if plan["conflicts"]:
                problems.append(f"audio: {shot_id} was made from different narration, voice or model")

    # Manifest entries must describe the shot they are filed under, with a usable duration
    for shot_id in selected:
        for label, manifest in (("images", images), ("audio", audio)):
            entry = manifest["shots"].get(shot_id)
            if entry is not None and entry.get("shot_id") != shot_id:
                problems.append(f"{label}: entry {shot_id} is labelled {entry.get('shot_id')!r}")
        duration = (audio["shots"].get(shot_id) or {}).get("measured_duration_seconds")
        if shot_id in audio["shots"] and not valid_duration(duration):
            problems.append(f"audio: {shot_id} has an invalid measured duration ({duration!r})")
    return problems


def build_sync_manifest(storyboard: Storyboard, out_dir: Path,
                        shot_ids: list[str] | None = None) -> dict:
    """The synchronization manifest (call only after sync_problems() returned [])."""
    out_dir = Path(out_dir)
    images = json.loads((out_dir / IMAGE_MANIFEST).read_text(encoding="utf-8"))
    audio = json.loads((out_dir / AUDIO_MANIFEST).read_text(encoding="utf-8"))
    shots, cursor_ms = [], 0
    for shot in storyboard.shots:
        if shot_ids is not None and shot.shot_id not in shot_ids:
            continue
        image, clip = images["shots"][shot.shot_id], audio["shots"][shot.shot_id]
        duration_ms = round(clip["measured_duration_seconds"] * 1000)
        shots.append({
            "shot_id": shot.shot_id,
            "scene_number": shot.script_scene_number,
            "image_path": image["file"],
            "audio_path": clip["file"],
            "audio_duration_seconds": clip["measured_duration_seconds"],
            "camera_move": shot.camera_movement,
            "transition": shot.transition,
            "start_time_seconds": cursor_ms / 1000,
            "end_time_seconds": (cursor_ms + duration_ms) / 1000,
            "duration_seconds": duration_ms / 1000,
        })
        cursor_ms += duration_ms
    return {
        "pipeline": "9 - Shot Synchronization (V1)",
        "storyboard_hash": storyboard_hash(storyboard),
        "timing_source": "measured audio duration (Pipeline 8); storyboard estimates ignored",
        "paths_relative_to": "run folder",
        "image_provider": images.get("provider"),
        "image_model": images.get("model"),
        "tts_model": audio.get("model"),
        "tts_voice": audio.get("voice"),
        "n_shots": len(shots),
        "total_duration_seconds": cursor_ms / 1000,
        "shots": shots,
    }


def synchronize(storyboard: Storyboard, guide: VisualStyleGuide, requirements: VideoRequirements,
                out_dir: Path, shot_ids: list[str] | None = None, write: bool = True) -> dict:
    """Validate, then build (and by default write) out_dir/sync_manifest.json.
    Raises SyncError with every problem before anything is written."""
    problems = sync_problems(storyboard, guide, requirements, out_dir, shot_ids)
    if problems:
        raise SyncError(problems)
    manifest = build_sync_manifest(storyboard, out_dir, shot_ids)
    problems = sync_manifest_problems(manifest)
    if problems:
        raise SyncError(problems)
    if write:
        text = json.dumps(manifest, indent=2, ensure_ascii=False)
        path = Path(out_dir) / SYNC_MANIFEST
        if not path.is_file() or path.read_text(encoding="utf-8") != text:
            tmp = path.with_name(SYNC_MANIFEST + ".tmp")
            tmp.write_text(text, encoding="utf-8")
            os.replace(tmp, path)          # never leaves a half-written manifest
    return manifest


def sync_manifest_problems(manifest: dict) -> list[str]:
    """Internal consistency of a synchronization manifest (also usable by Pipeline 10)."""
    shots = manifest.get("shots") or []
    if not shots:
        return ["sync manifest has no shots"]
    problems, cursor = [], 0.0
    ids = [s.get("shot_id") for s in shots]
    if len(ids) != len(set(ids)):
        problems.append("sync manifest has duplicate shot IDs")
    for s in shots:
        if not valid_duration(s.get("duration_seconds")):
            problems.append(f"{s.get('shot_id')}: invalid duration {s.get('duration_seconds')!r}")
            continue
        if s["duration_seconds"] != round(s["audio_duration_seconds"], 3):
            problems.append(f"{s['shot_id']}: duration differs from the measured audio")
        if abs(s["start_time_seconds"] - cursor) > 1e-9:
            problems.append(f"{s['shot_id']}: starts at {s['start_time_seconds']} s, expected {cursor} s")
        if abs(s["end_time_seconds"] - (s["start_time_seconds"] + s["duration_seconds"])) > 1e-6:
            problems.append(f"{s['shot_id']}: end time != start + duration")
        cursor = s["end_time_seconds"]
    if manifest.get("n_shots") != len(shots):
        problems.append("n_shots does not match the shot list")
    if abs((manifest.get("total_duration_seconds") or 0) - cursor) > 1e-6:
        problems.append("total duration is not the sum of the shot durations")
    return problems


def load_sync_manifest(out_dir: Path) -> dict | None:
    path = Path(out_dir) / SYNC_MANIFEST
    return json.loads(path.read_text(encoding="utf-8")) if path.is_file() else None
