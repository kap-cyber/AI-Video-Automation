"""Pipeline 9 on saved outputs (no API calls, ever).

Run from the project root:
    python -m tests.test_shot_synchronization                 # report only, writes nothing
    python -m tests.test_shot_synchronization --write         # also write sync_manifest.json

Input: the saved AI-for-beginners storyboard, style guide and requirements,
plus the images/audio already in output/<run-name>/ (default run name:
ai-storyboard-test). Options: --count N (first N shots, default 4),
--run-name NAME.
"""

import sys

from pipelines.image_generation import run_folder
from pipelines.shot_synchronization import SyncError, sync_problems, synchronize
from tests.test_image_generation_offline import GUIDE, REQUIREMENTS, STORYBOARD


def option(args, name, default):
    return args[args.index(name) + 1] if name in args else default


def main(args):
    out_dir = run_folder("", option(args, "--run-name", "ai-storyboard-test"))
    shot_ids = [s.shot_id for s in STORYBOARD.shots[:max(1, int(option(args, "--count", "4")))]]
    print(f"Run folder:  {out_dir.as_posix()}")
    print(f"Shots:       {shot_ids}")

    problems = sync_problems(STORYBOARD, GUIDE, REQUIREMENTS, out_dir, shot_ids)
    if problems:
        print("[NOT READY] synchronization would stop:")
        for p in problems:
            print(f"  - {p}")
        return 1

    try:
        manifest = synchronize(STORYBOARD, GUIDE, REQUIREMENTS, out_dir, shot_ids,
                               write="--write" in args)
    except SyncError as error:
        print(f"[FAIL] {error}")
        return 1
    for s in manifest["shots"]:
        print(f"  {s['shot_id']}  {s['start_time_seconds']:7.3f} -> {s['end_time_seconds']:7.3f} s "
              f"({s['duration_seconds']:.3f} s)  {s['camera_move']:<9} {s['image_path']}  {s['audio_path']}")
    print(f"[READY] {manifest['n_shots']} shots, total {manifest['total_duration_seconds']} s")
    print("Written: sync_manifest.json" if "--write" in args else "Report only: add --write to save.")
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
