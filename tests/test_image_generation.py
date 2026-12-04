"""Live image test for Pipeline 7 (Gemini gemini-3.1-flash-lite-image, PAID ~$0.0336/image).

Run from the project root:
    python -m tests.test_image_generation                        # plan only, 0 API calls
    python -m tests.test_image_generation --generate --count 1   # generate 1 image (PAID)

Input: the saved Pipeline 6 AI-for-beginners storyboard and its saved
Pipeline 5 style guide (Pipelines 1-6 are not re-run). Output:
output/<run-name>/images/SHOT_###.jpg + manifest.json (default run name:
ai-storyboard-test). Existing valid images are skipped, the run stops at the
first API/provider error, and there is no automatic switch to another provider.
Text, logos and visual quality can only be checked by looking at the images.

Options: --count N (first N shots, default 1), --run-name NAME,
         (Gemini is the only image provider)
"""

import sys

from pipelines.image_generation import (
    PROVIDERS, generate_images, image_generator, plan_images, run_folder, validate_run,
)
from tests.test_image_generation_offline import GUIDE, REQUIREMENTS, STORYBOARD


def option(args, name, default):
    return args[args.index(name) + 1] if name in args else default


def main(args):
    provider = option(args, "--provider", "gemini")
    count = int(option(args, "--count", "1"))
    out_dir = run_folder(REQUIREMENTS.topic, option(args, "--run-name", "ai-storyboard-test"))
    shot_ids = [s.shot_id for s in STORYBOARD.shots[:max(1, count)]]

    plan = plan_images(STORYBOARD, GUIDE, REQUIREMENTS, out_dir, shot_ids, provider)
    print(f"Provider:         {provider}")
    print(f"Model:            {PROVIDERS[provider]['model']}")
    print(f"Run folder:       {out_dir.as_posix()}")
    print(f"Shots requested:  {shot_ids}")
    print(f"Will generate:    {plan['n_generate']} image(s) {plan['generate']}")
    print(f"Will skip:        {plan['skip'] or 'none'} (valid images already exist)")
    if plan["conflicts"]:
        print(f"CONFLICT:         {plan['conflicts']} were made for different prompts; "
              "use another --run-name")
    print(f"Estimated cost:   ${plan['estimated_cost_usd']:.4f}"
          + " (PAID, no free tier)")

    if "--generate" not in args:
        print("\nPlan only: no API calls. Add --generate to create the image(s).")
        return 0

    try:
        manifest = generate_images(STORYBOARD, GUIDE, REQUIREMENTS, out_dir,
                                   image_generator(provider, REQUIREMENTS.orientation),
                                   shot_ids=shot_ids, provider=provider)
    except Exception as error:
        # Only the error type and a short message (never the credentials)
        print(f"\n[FAIL] {type(error).__name__}: {str(error)[:300]}")
        print(f"Stopped: no further API calls. See {out_dir.as_posix()}/manifest.json")
        return 1

    for shot_id in shot_ids:
        e = manifest["shots"][shot_id]
        print(f"  [{'PASS' if e['status'] == 'ok' else 'FAIL'}] {shot_id}: {e['file']} | "
              f"{e['format']} {e['width']}x{e['height']} | 16:9 crop {e['crop_16x9']} | "
              f"{'skipped (existing)' if e['skipped_existing'] else 'generated'} {e['problems'] or ''}")
    problems = validate_run(out_dir, STORYBOARD, REQUIREMENTS.orientation, shot_ids)
    print(f"  [{'PASS' if not problems else 'FAIL'}] run validation {problems or ''}")
    print("Check the image(s) by eye for text, logos and quality.")
    return len(problems)


if __name__ == "__main__":
    sys.exit(1 if main(sys.argv[1:]) else 0)
