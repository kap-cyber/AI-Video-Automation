"""Offline unit test for Pipeline 9 - Shot Synchronization (V1).

Zero API calls. Each test builds a run folder with the frozen Pipeline 7/8
code driven by fake generators (synthetic JPEGs and sine-wave WAVs), so the
manifests have exactly the real format. Network clients are patched to fail.
Run from the project root:
    python -m tests.test_shot_synchronization_offline
"""

import hashlib
import json
import sys
import tempfile
from pathlib import Path
from unittest import mock

from pipelines.audio_generation import generate_audio
from pipelines.image_generation import generate_images
from pipelines.shot_synchronization import (
    SYNC_MANIFEST, SyncError, build_sync_manifest, load_sync_manifest, storyboard_hash,
    sync_manifest_problems, sync_problems, synchronize,
)
from schemas.storyboard_schema import Storyboard
from tests.test_audio_generation_offline import tone_wav
from tests.test_image_generation_offline import GUIDE, REQUIREMENTS, STORYBOARD, FakeGenerator

IDS = [s.shot_id for s in STORYBOARD.shots[:4]]
DURATIONS = [10.79, 11.62, 11.92, 16.68]   # the real measured SHOT_001-004 lengths


class FakeTTS:
    """Returns tones of the given lengths, one per call."""
    def __init__(self, seconds):
        self.seconds, self.calls = list(seconds), 0

    def __call__(self, narration):
        self.calls += 1
        return tone_wav(self.seconds[self.calls - 1])


def make_run(out_dir, board=STORYBOARD, ids=IDS, durations=DURATIONS):
    generate_images(board, GUIDE, REQUIREMENTS, out_dir, FakeGenerator(), ids, "gemini")
    generate_audio(board, out_dir, FakeTTS(durations), ids)
    return out_dir


def edit_json(path, change):
    data = json.loads(path.read_text(encoding="utf-8"))
    change(data)
    path.write_text(json.dumps(data, indent=2, ensure_ascii=False), encoding="utf-8")


def board_with(change):
    data = STORYBOARD.model_dump()
    change(data)
    return Storyboard.model_validate(data)


def folder_digest(folder):
    return {p.relative_to(folder).as_posix(): hashlib.sha256(p.read_bytes()).hexdigest()
            for p in sorted(Path(folder).rglob("*")) if p.is_file()}


def stops(board, out_dir, ids=IDS, expect=""):
    """True if synchronize() raises SyncError mentioning `expect` and writes nothing."""
    try:
        synchronize(board, GUIDE, REQUIREMENTS, out_dir, ids)
    except SyncError as error:
        return expect in str(error) and not (Path(out_dir) / SYNC_MANIFEST).exists()
    return False


def no_network():
    """Any attempt to reach a provider fails loudly."""
    from google import genai
    boom = mock.Mock(side_effect=AssertionError("network call attempted"))
    return [mock.patch("requests.post", boom), mock.patch("requests.get", boom),
            mock.patch.object(genai, "Client", boom)]


# ---------------- Checks ----------------

def checks():
    results = []

    def check(name, ok, detail=""):
        results.append((name, bool(ok), detail))

    with tempfile.TemporaryDirectory() as tmp:
        run = make_run(Path(tmp) / "run")
        patches = no_network()
        for p in patches:
            p.start()
        try:
            manifest = synchronize(STORYBOARD, GUIDE, REQUIREMENTS, run, IDS)
        finally:
            for p in patches:
                p.stop()
        shots = manifest["shots"]
        check("no network: synchronize runs with every provider client blocked", True)
        check("storyboard order and shot-ID matching",
              [s["shot_id"] for s in shots] == IDS
              and all(s["image_path"] == f"images/{i}.png" and s["audio_path"] == f"audio/{i}.wav"
                      for s, i in zip(shots, IDS)), [s["shot_id"] for s in shots])
        check("required fields present on every shot",
              all(set(s) >= {"shot_id", "scene_number", "image_path", "audio_path",
                             "audio_duration_seconds", "camera_move", "start_time_seconds",
                             "end_time_seconds", "duration_seconds"} for s in shots))
        check("duration = measured audio, not the storyboard estimate",
              [s["duration_seconds"] for s in shots] == DURATIONS
              and [s["audio_duration_seconds"] for s in shots] == DURATIONS
              and DURATIONS != [s.estimated_duration_seconds for s in STORYBOARD.shots[:4]])
        check("cumulative start/end times, no gaps or overlaps",
              [(s["start_time_seconds"], s["end_time_seconds"]) for s in shots]
              == [(0.0, 10.79), (10.79, 22.41), (22.41, 34.33), (34.33, 51.01)],
              [(s["start_time_seconds"], s["end_time_seconds"]) for s in shots])
        check("total duration = sum of shot durations (51.01 s)",
              manifest["total_duration_seconds"] == 51.01 and manifest["n_shots"] == 4)
        check("camera move, scene number and transition copied from the storyboard",
              all(s["camera_move"] == b.camera_movement and s["scene_number"] == b.script_scene_number
                  and s["transition"] == b.transition for s, b in zip(shots, STORYBOARD.shots)))
        check("header: storyboard hash, providers, timing source",
              manifest["storyboard_hash"] == storyboard_hash(STORYBOARD)
              and manifest["image_provider"] == "gemini" and manifest["tts_voice"] == "Kore"
              and "measured" in manifest["timing_source"])
        check("output validation: written manifest is consistent and equals the result",
              sync_manifest_problems(load_sync_manifest(run)) == [] and load_sync_manifest(run) == manifest)

        # Rerun safety: identical output, nothing else touched, no temp file left
        before = folder_digest(run)
        again = synchronize(STORYBOARD, GUIDE, REQUIREMENTS, run, IDS)
        check("rerun: same result, every file byte-identical, no temp file",
              again == manifest and folder_digest(run) == before
              and not (run / (SYNC_MANIFEST + ".tmp")).exists())
        check("write=False writes nothing new",
              synchronize(STORYBOARD, GUIDE, REQUIREMENTS, run, IDS, write=False) == manifest
              and folder_digest(run) == before)

        # Manifest key order must not matter (matching is by shot ID)
        for name in ("manifest.json", "audio_manifest.json"):
            edit_json(run / name, lambda d: d.update(shots=dict(reversed(list(d["shots"].items())))))
        check("shuffled manifests: same storyboard order and timings",
              build_sync_manifest(STORYBOARD, run, IDS) == manifest)

        # Subset: timing restarts at 0 and follows storyboard order
        subset = build_sync_manifest(STORYBOARD, run, ["SHOT_003", "SHOT_002"])
        check("subset: storyboard order, starts at 0",
              [s["shot_id"] for s in subset["shots"]] == ["SHOT_002", "SHOT_003"]
              and subset["shots"][0]["start_time_seconds"] == 0.0 and subset["total_duration_seconds"] == 23.54)

        # Sync-manifest self-check catches tampering
        bad = json.loads(json.dumps(manifest))
        bad["shots"][2]["start_time_seconds"] += 0.5
        bad["total_duration_seconds"] = 60
        check("sync_manifest_problems detects a gap and a wrong total",
              len(sync_manifest_problems(bad)) >= 2 and sync_manifest_problems({"shots": []}))

    # ---- Failures: each in a fresh folder; nothing may be written ----
    def failing(name, change, expect, board=STORYBOARD, ids=IDS):
        with tempfile.TemporaryDirectory() as tmp:
            run = make_run(Path(tmp) / "run")
            change(run)
            before = folder_digest(run)
            ok = stops(board, run, ids, expect) and folder_digest(run) == before
            check(f"stops on {name} (nothing written, inputs untouched)", ok)

    failing("missing image file", lambda r: (r / "images" / "SHOT_002.png").unlink(), "SHOT_002")
    failing("missing audio file", lambda r: (r / "audio" / "SHOT_003.wav").unlink(), "SHOT_003")
    failing("missing image manifest entry",
            lambda r: edit_json(r / "manifest.json", lambda d: d["shots"].pop("SHOT_004")), "SHOT_004")
    failing("missing audio manifest entry",
            lambda r: edit_json(r / "audio_manifest.json", lambda d: d["shots"].pop("SHOT_001")), "SHOT_001")
    failing("missing image manifest", lambda r: (r / "manifest.json").unlink(), "manifest.json is missing")
    failing("missing audio manifest", lambda r: (r / "audio_manifest.json").unlink(), "audio_manifest.json is missing")
    failing("corrupt manifest JSON",
            lambda r: (r / "audio_manifest.json").write_text("{not json", encoding="utf-8"), "not valid JSON")
    failing("audio status not ok",
            lambda r: edit_json(r / "audio_manifest.json",
                                lambda d: d["shots"]["SHOT_002"].update(status="error")), "SHOT_002")
    for bad_value in (0, -1.5, None, "11.6", float("nan")):
        failing(f"invalid duration {bad_value!r}",
                lambda r, v=bad_value: edit_json(r / "audio_manifest.json",
                                                 lambda d: d["shots"]["SHOT_002"].update(
                                                     measured_duration_seconds=v)), "SHOT_002")
    failing("duration that does not match the WAV file",
            lambda r: edit_json(r / "audio_manifest.json",
                                lambda d: d["shots"]["SHOT_003"].update(measured_duration_seconds=12.5)),
            "SHOT_003")
    failing("manifest entry labelled with another shot ID",
            lambda r: edit_json(r / "audio_manifest.json",
                                lambda d: d["shots"]["SHOT_002"].update(shot_id="SHOT_003")), "labelled")
    failing("audio file swapped to another shot's clip",
            lambda r: edit_json(r / "audio_manifest.json",
                                lambda d: d["shots"]["SHOT_002"].update(file="audio/SHOT_003.wav")), "SHOT_002")
    failing("manifest shot that is not in the storyboard",
            lambda r: edit_json(r / "manifest.json",
                                lambda d: d["shots"].update(SHOT_099=d["shots"]["SHOT_001"])), "SHOT_099")
    failing("stale image prompt (storyboard changed)", lambda r: None, "different prompt",
            board=board_with(lambda d: d["shots"][1].update(image_prompt=d["shots"][1]["image_prompt"] + " Extra.")))
    failing("stale audio (narration changed)", lambda r: None, "different narration",
            board=board_with(lambda d: d["shots"][2].update(
                narration_segment=d["shots"][2]["narration_segment"] + " अतिरिक्त")))
    failing("duplicate shot IDs", lambda r: None, "duplicate",
            board=board_with(lambda d: d["shots"][1].update(shot_id="SHOT_001")))
    failing("unknown selected shot", lambda r: None, "SHOT_077", ids=IDS + ["SHOT_077"])
    failing("empty selection", lambda r: None, "no shots selected", ids=[])

    # Full storyboard but only 4 shots generated: must not silently sync a partial video
    with tempfile.TemporaryDirectory() as tmp:
        run = make_run(Path(tmp) / "run")
        check("stops when assets exist for only some storyboard shots (shot_ids=None)",
              stops(STORYBOARD, run, None, "SHOT_005"))
        check("empty storyboard is reported",
              sync_problems(Storyboard.model_construct(shots=[]), GUIDE, REQUIREMENTS, run)
              == ["the storyboard has no shots"])

    # A failed rerun leaves the previous sync manifest untouched
    with tempfile.TemporaryDirectory() as tmp:
        run = make_run(Path(tmp) / "run")
        synchronize(STORYBOARD, GUIDE, REQUIREMENTS, run, IDS)
        kept = (run / SYNC_MANIFEST).read_bytes()
        (run / "audio" / "SHOT_004.wav").unlink()
        check("failed rerun does not overwrite the existing sync manifest",
              _raises(lambda: synchronize(STORYBOARD, GUIDE, REQUIREMENTS, run, IDS))
              and (run / SYNC_MANIFEST).read_bytes() == kept)

    main_text = (Path(__file__).parent.parent / "main.py").read_text(encoding="utf-8")
    check("main.py runs Step 9 synchronization",
          "synchronize(" in main_text and "start(9," in main_text and "show(9," in main_text)
    return results


def _raises(fn):
    try:
        fn()
    except SyncError:
        return True
    return False


def main():
    results = checks()
    for name, ok, detail in results:
        print(f"  [{'PASS' if ok else 'FAIL'}] {name}" + ("" if ok or not detail else f"  -> {detail}"))
    failed = sum(not ok for _, ok, _ in results)
    print(f"\n{len(results) - failed}/{len(results)} checks passed")
    return failed


if __name__ == "__main__":
    sys.exit(1 if main() else 0)
