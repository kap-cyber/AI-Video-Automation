"""Pipeline 10 on the saved test run (local FFmpeg only, never any API).

Run from the project root:
    python -m tests.test_video_assembly                 # dry run: validate + plan, renders nothing
    python -m tests.test_video_assembly --assemble      # render + QC (only after approval)

Input: the saved AI-for-beginners storyboard, style guide and requirements and
the run folder output/<run-name>/ (default: ai-storyboard-test-nologo).
FFmpeg is taken from FFMPEG_PATH (.env) or PATH.
"""

import sys
import time

from pipelines import video_assembly as va
from pipelines.image_generation import run_folder
from tests.test_image_generation_offline import GUIDE, REQUIREMENTS, STORYBOARD


def option(args, name, default):
    return args[args.index(name) + 1] if name in args else default


def short(cmd, limit=260):
    text = " ".join(f'"{a}"' if " " in a or ";" in a else a for a in cmd)
    return text if len(text) <= limit else text[:limit] + " ..."


def main(args):
    run = run_folder("", option(args, "--run-name", "ai-storyboard-test-nologo"))
    dry = va.dry_run(STORYBOARD, GUIDE, REQUIREMENTS, run)
    plan = dry["plan"]
    print(f"Run folder:   {run.as_posix()}")
    print(f"FFmpeg:       {dry['ffmpeg'] or 'NOT FOUND'}")
    print(f"ffprobe:      {dry['ffprobe'] or 'not found (not required)'}")
    if plan:
        print(f"Output:       {va.WIDTH}x{va.HEIGHT} @ {plan['fps']} fps, H.264 CRF {va.CRF} ({va.PRESET}) "
              f"+ AAC {va.AUDIO_BITRATE} {va.AUDIO_RATE} Hz mono, MP4 +faststart")
        print(f"Narration:    {plan['narration_seconds']} s -> video {plan['total_frames']} frames "
              f"= {plan['video_seconds']} s")
        print(f"{'shot':<9}{'frames':>7}{'render':>8}  {'start-end frame':<16}{'camera':<10}{'transition'}")
        for s in plan["shots"]:
            print(f"{s['shot_id']:<9}{s['frames']:>7}{s['render_frames']:>8}  "
                  f"{s['start_frame']:>5}-{s['end_frame']:<10}{s['camera_move']:<10}"
                  f"{s['transition']} -> {s['transition_applied']}")
        for j in plan["joins"]:
            print(f"  join {j['from']} -> {j['to']}: {j['type']} at {j['offset_seconds']} s")
        frames = sum(s["render_frames"] for s in plan["shots"])
        print(f"Work:         {len(plan['shots'])} clip renders ({frames} frames) + 1 final encode "
              f"({plan['total_frames']} frames) + QC (probe + 2 decodes)")
    for i, cmd in enumerate(dry["commands"], 1):
        print(f"  cmd {i}: ffmpeg {short(cmd)}")
    if dry["problems"]:
        print("[NOT READY]")
        for p in dry["problems"]:
            print(f"  - {p}")
        return 1
    if "--assemble" not in args:
        print("[READY] Dry run only: nothing rendered. Add --assemble to render.")
        return 0

    start = time.time()
    try:
        report = va.assemble_video(STORYBOARD, GUIDE, REQUIREMENTS, run)
    except va.AssemblyError as error:
        print(f"[FAIL] {error}\nSee {run.as_posix()}/{va.LOG_NAME}")
        return 1
    for c in report["checks"]:
        print(f"  [{'PASS' if c['passed'] else 'FAIL'}] {c['check']} {c['detail']}")
    print(f"[DONE] {run.as_posix()}/{va.FINAL_NAME} in {time.time() - start:.0f} s. Manual review:")
    for item in report["manual_review"]:
        print(f"  - {item}")
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
