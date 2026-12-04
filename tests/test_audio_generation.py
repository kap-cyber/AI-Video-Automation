"""Live audio test for Pipeline 8 (Gemini 3.8 Flash-Lite TTS, Hindi).

Run from the project root:
    python -m tests.test_audio_generation                        # plan only, 0 API calls
    python -m tests.test_audio_generation --generate --count 1   # 1 TTS call

Input: the saved Pipeline 6 AI-for-beginners storyboard (Pipelines 1-7 are
not re-run). Output: output/<run-name>/audio/SHOT_###.wav + audio_manifest.json
(default run name: ai-storyboard-test, next to the Pipeline 7 test image).
Existing valid clips are skipped, the run stops at the first API/provider
error, there are no automatic retries and no switch to another provider.
Pronunciation and skipped words can only be checked by listening.

Options: --count N (first N shots, default 1), --run-name NAME, --voice NAME
"""

import sys

from pipelines.audio_generation import (
    DEFAULT_VOICE, PROVIDERS, generate_audio, plan_audio, tts_generator, validate_audio_run,
)
from pipelines.image_generation import run_folder
from tests.test_audio_generation_offline import STORYBOARD


def option(args, name, default):
    return args[args.index(name) + 1] if name in args else default


def main(args):
    provider = "gemini"
    voice = option(args, "--voice", DEFAULT_VOICE)
    count = int(option(args, "--count", "1"))
    out_dir = run_folder("", option(args, "--run-name", "ai-storyboard-test"))
    shots = STORYBOARD.shots[:max(1, count)]
    shot_ids = [s.shot_id for s in shots]

    plan = plan_audio(STORYBOARD, out_dir, shot_ids, provider, voice)
    print(f"Provider:         {provider}")
    print(f"Model:            {PROVIDERS[provider]['model']}")
    print(f"Voice:            {voice}")
    print(f"Run folder:       {out_dir.as_posix()}")
    print(f"Shots requested:  {shot_ids}")
    for s in shots:
        print(f"  {s.shot_id}: {len(s.narration_segment)} chars, ~{s.estimated_duration_seconds} s")
    print(f"Will generate:    {plan['n_generate']} clip(s) {plan['generate']} "
          f"(= {plan['n_generate']} API call(s), ~{plan['estimated_audio_seconds']} s of audio)")
    print(f"Will skip:        {plan['skip'] or 'none'} (valid clips already exist)")
    if plan["conflicts"]:
        print(f"CONFLICT:         {plan['conflicts']} were made from different narration/voice; "
              "use another --run-name")
    print(f"Estimated cost:   ${plan['estimated_cost_usd']:.4f} if billed "
          "($0 if the Gemini free tier applies)")

    if "--generate" not in args:
        print("\nPlan only: no API calls. Add --generate to create the clip(s).")
        return 0

    try:
        manifest = generate_audio(STORYBOARD, out_dir, tts_generator(provider, voice),
                                  shot_ids=shot_ids, provider=provider, voice=voice)
    except Exception as error:
        # Only the error type and a short message (never the credentials)
        print(f"\n[FAIL] {type(error).__name__}: {str(error)[:300]}")
        print(f"Stopped: no further API calls. See {out_dir.as_posix()}/audio_manifest.json")
        return 1

    for shot_id in shot_ids:
        e = manifest["shots"][shot_id]
        print(f"  [{'PASS' if e['status'] == 'ok' else 'FAIL'}] {shot_id}: {e['file']} | "
              f"{e['measured_duration_seconds']} s measured (est. {e['estimated_duration_seconds']} s) | "
              f"{e['sample_rate']} Hz | {'skipped (existing)' if e['skipped_existing'] else 'generated'} "
              f"{e['problems'] or ''} {e['warnings'] or ''}")
    problems = validate_audio_run(out_dir, STORYBOARD, shot_ids)
    print(f"  [{'PASS' if not problems else 'FAIL'}] run validation {problems or ''}")
    print("Listen to the clip(s) to check pronunciation and that no words were skipped.")
    return len(problems)


if __name__ == "__main__":
    sys.exit(1 if main(sys.argv[1:]) else 0)
