"""Offline unit test for Pipeline 8 - Audio Generation (V1, Gemini Flash-Lite TTS).

Zero API calls: a fake generator (synthetic sine-wave WAVs) stands in for the
TTS provider, and the Gemini client is mocked.
Run from the project root:
    python -m tests.test_audio_generation_offline
"""

import base64
import io
import json
import math
import sys
import tempfile
import wave
from array import array
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

from pipelines.audio_generation import (
    DEFAULT_VOICE, MANIFEST_NAME, PROVIDERS, STYLE_INSTRUCTION,
    AudioRunConflictError, audio_from_interaction, audio_problems, audio_warnings,
    estimate_cost, gemini_tts_generator, generate_audio, interaction_request, pcm_rate,
    pcm_to_wav, plan_audio, tts_generator, tts_text, validate_audio_run, wav_info,
)
from schemas.storyboard_schema import Storyboard

OUTPUT = Path(__file__).parent / "output"
BOARDS = json.loads((OUTPUT / "storyboards_gemini.json").read_text(encoding="utf-8"))
STORYBOARD = Storyboard.model_validate(BOARDS["Test 1 - AI for beginners (2 min)"]["storyboard"])
SAMPLES = [s.shot_id for s in STORYBOARD.shots[:3]]


# ---------------- Fakes (no network) ----------------

def tone_pcm(seconds, rate=24_000, amplitude=8_000):
    samples = array("h", (int(amplitude * math.sin(2 * math.pi * 220 * i / rate))
                          for i in range(int(seconds * rate))))
    if sys.byteorder == "big":
        samples.byteswap()
    return samples.tobytes()


def tone_wav(seconds, rate=24_000, amplitude=8_000, channels=1):
    pcm = tone_pcm(seconds, rate, amplitude)
    if channels == 2:
        buffer = io.BytesIO()
        with wave.open(buffer, "wb") as w:
            w.setnchannels(2); w.setsampwidth(2); w.setframerate(rate)
            w.writeframes(pcm + pcm)
        return buffer.getvalue()
    return pcm_to_wav(pcm, rate)


class FakeTTS:
    """Records every narration sent; returns a ~1 s tone (fast); can fail on call N."""
    def __init__(self, fail_on=None, seconds=1.0, amplitude=8_000):
        self.prompts, self.fail_on, self.seconds, self.amplitude = [], fail_on, seconds, amplitude

    def __call__(self, prompt):
        self.prompts.append(prompt)
        if self.fail_on == len(self.prompts):
            raise RuntimeError("429 RESOURCE_EXHAUSTED (fake)")
        return tone_wav(self.seconds, amplitude=self.amplitude)


def board_with(narration_change=None, duplicate=False):
    data = STORYBOARD.model_dump()
    if narration_change:
        data["shots"][0]["narration_segment"] += narration_change
    if duplicate:
        data["shots"][1]["shot_id"] = data["shots"][0]["shot_id"]
    return Storyboard.model_validate(data)


def interaction_with(data=None, status="completed", mime="audio/wav", encode=True):
    """A fake Interactions API response (output_audio.data is base64 text)."""
    audio = None
    if data is not None:
        audio = SimpleNamespace(data=base64.b64encode(data).decode() if encode else data,
                                mime_type=mime)
    return SimpleNamespace(status=status, output_audio=audio)


# ---------------- Checks ----------------

def checks():
    results = []

    def check(name, ok, detail=""):
        results.append((name, bool(ok), detail))

    shot = STORYBOARD.shots[0]

    # Model and request (documented Interactions API format)
    check("model is gemini-3.8-flash-lite-tts on the v1beta API",
          PROVIDERS["gemini"]["model"] == "gemini-3.8-flash-lite-tts"
          and PROVIDERS["gemini"]["api_version"] == "v1beta")
    check("prices: $6/M audio out, $0.50/M text in, 25 audio tokens/s",
          (PROVIDERS["gemini"]["output_usd_per_million_tokens"],
           PROVIDERS["gemini"]["input_usd_per_million_tokens"],
           PROVIDERS["gemini"]["audio_tokens_per_second"]) == (6.0, 0.5, 25))
    body = interaction_request(shot.narration_segment)
    content = body["input"][0]["content"][0]
    check("request text = exact narration segment (style not spoken)",
          content["text"] == shot.narration_segment.strip() == tts_text(shot.narration_segment)
          and STYLE_INSTRUCTION not in content["text"])
    check("request: style as speech_metadata, voice Kore, audio response, no language field",
          content["annotations"] == [{"type": "speech_metadata", "style": STYLE_INSTRUCTION}]
          and body["generation_config"] == {"speech_config": [{"voice": DEFAULT_VOICE}]}
          and body["response_format"] == {"type": "audio"} and body["input"][0]["type"] == "user_input"
          and "language" not in json.dumps(body))
    check("narration is Devanagari only (no Latin letters)",
          all(not any("a" <= c.lower() <= "z" for c in s.narration_segment) for s in STORYBOARD.shots))

    # WAV helpers
    info = wav_info(tone_wav(2.0))
    check("pcm_to_wav + wav_info: 2.0 s, 24 kHz, mono, 16-bit",
          info == {"sample_rate": 24000, "channels": 1, "sample_width_bytes": 2,
                   "frames": 48000, "duration_seconds": 2.0}, info)
    check("valid tone has no problems", audio_problems(tone_wav(1.0)) == [])
    check("silent clip is flagged", audio_problems(tone_wav(1.0, amplitude=0)) == ["audio is silent"])
    check("too-short clip is flagged", "too short" in " ".join(audio_problems(tone_wav(0.2))))
    check("non-WAV bytes are flagged", audio_problems(b"not audio") == ["not a valid WAV file"])
    check("stereo clip is flagged", "mono" in " ".join(audio_problems(tone_wav(1.0, channels=2))))
    check("duration warning only outside 0.5-2x estimate",
          audio_warnings(10, 12) == [] and audio_warnings(5, 12) and audio_warnings(30, 12))

    # Provider response handling
    check("pcm_rate parses mime / defaults to 24000",
          pcm_rate("audio/l16;rate=16000") == 16000 and pcm_rate(None) == 24000)
    riff = tone_wav(1.0)
    check("base64 WAV response is decoded unchanged", audio_from_interaction(interaction_with(riff)) == riff)
    wav = audio_from_interaction(interaction_with(tone_pcm(1.0), mime="audio/l16;rate=24000"))
    check("raw PCM response is wrapped as WAV", wav_info(wav)["duration_seconds"] == 1.0)
    check("bytes (not base64) response accepted",
          audio_from_interaction(interaction_with(riff, encode=False)) == riff)
    for label, response in (("no audio", interaction_with(None)),
                            ("incomplete status", interaction_with(riff, status="requires_continuation"))):
        try:
            audio_from_interaction(response)
            check(f"response with {label} raises", False)
        except ValueError:
            check(f"response with {label} raises", True)

    # SDK validates the request body against its own CreateInteractionRequest model
    from google.genai._gaos.models import CreateInteractionRequest
    dumped = CreateInteractionRequest(body=body).model_dump(mode="json", exclude_none=True)["body"]
    check("SDK request model accepts the body and keeps every field",
          dumped["model"] == "gemini-3.8-flash-lite-tts"
          and dumped["generation_config"]["speech_config"] == [{"voice": DEFAULT_VOICE}]
          and dumped["response_format"]["type"] == "audio"
          and dumped["input"][0]["content"][0]["annotations"][0]["style"] == STYLE_INSTRUCTION, dumped)
    try:
        CreateInteractionRequest(body=interaction_request(shot.narration_segment, voice=5))
        check("SDK request model rejects a malformed voice", False)
    except Exception:
        check("SDK request model rejects a malformed voice", True)

    # Gemini generator: v1beta, SDK retries off, no continuation, one call (client mocked)
    from google import genai
    fake_client = mock.MagicMock()
    fake_client.interactions.create.return_value = interaction_with(tone_wav(1.0))
    with mock.patch("dotenv.load_dotenv"), mock.patch.object(genai, "Client", return_value=fake_client) as ctor:
        generate = gemini_tts_generator()
        out = generate(shot.narration_segment)
    options = ctor.call_args.kwargs["http_options"]
    call = fake_client.interactions.create.call_args.kwargs
    check("Gemini generator: v1beta API, SDK retries disabled (attempts=1)",
          options.api_version == "v1beta" and options.retry_options.attempts == 1)
    check("Gemini generator: one Interactions call, Flash-Lite model, no auto-continuation, WAV out",
          fake_client.interactions.create.call_count == 1 and not fake_client.models.generate_content.called
          and call["model"] == "gemini-3.8-flash-lite-tts" and call["automatic_continuation"] is False
          and call["input"] == body["input"] and wav_info(out) is not None)
    try:
        tts_generator("cloudflare")
        check("unknown provider raises (no fallback)", False)
    except ValueError:
        check("unknown provider raises (no fallback)", True)

    # Cost estimate
    expected = (12 * 25 * 6.0 + 100 / 2 * 0.5) / 1e6
    check("cost formula: 25 audio tokens/s x $6/M + input", abs(estimate_cost(12, 100) - expected) < 1e-12)

    with tempfile.TemporaryDirectory() as tmp:
        out_dir = Path(tmp) / "run"

        # Dry run
        plan = plan_audio(STORYBOARD, out_dir, SAMPLES)
        check("plan: 3 to generate, 0 skip, cost > 0, nothing written",
              plan["generate"] == SAMPLES and not plan["skip"] and plan["estimated_cost_usd"] > 0
              and not out_dir.exists(), plan)

        # Generate 3
        fake = FakeTTS()
        manifest = generate_audio(STORYBOARD, out_dir, fake, SAMPLES)
        check("generate: exactly 3 calls, in storyboard order",
              len(fake.prompts) == 3 and all(p == s.narration_segment
                                             for p, s in zip(fake.prompts, STORYBOARD.shots)))
        check("generate: SHOT_###.wav files written",
              all((out_dir / "audio" / f"{i}.wav").is_file() for i in SAMPLES))
        entry = manifest["shots"][SAMPLES[0]]
        check("manifest entry: measured duration, estimate, voice, model, status ok",
              entry["measured_duration_seconds"] == 1.0 and entry["status"] == "ok"
              and entry["estimated_duration_seconds"] == shot.estimated_duration_seconds
              and entry["voice"] == DEFAULT_VOICE and entry["file"] == f"audio/{SAMPLES[0]}.wav", entry)
        check("manifest written to audio_manifest.json", (out_dir / MANIFEST_NAME).is_file())
        check("validate: clean run has no problems", validate_audio_run(out_dir, STORYBOARD, SAMPLES) == [])

        # Re-run: no calls
        again = FakeTTS()
        manifest = generate_audio(STORYBOARD, out_dir, again, SAMPLES)
        check("re-run: 0 calls, all skipped (never regenerated)",
              not again.prompts and all(manifest["shots"][i]["skipped_existing"] for i in SAMPLES))

        # Conflicts are refused before any call
        for label, board, voice in (("changed narration", board_with(" अतिरिक्त"), DEFAULT_VOICE),
                                    ("changed voice", STORYBOARD, "Puck")):
            calls = FakeTTS()
            try:
                generate_audio(board, out_dir, calls, SAMPLES, voice=voice)
                check(f"conflict ({label}) stops the run", False)
            except AudioRunConflictError:
                check(f"conflict ({label}) stops the run before any call", not calls.prompts)

        # Validation catches tampering
        manifest_path = out_dir / MANIFEST_NAME
        data = json.loads(manifest_path.read_text(encoding="utf-8"))
        data["shots"][SAMPLES[1]]["measured_duration_seconds"] = 9.9
        manifest_path.write_text(json.dumps(data), encoding="utf-8")
        (out_dir / "audio" / f"{SAMPLES[2]}.wav").unlink()
        problems = validate_audio_run(out_dir, STORYBOARD, SAMPLES)
        check("validate: wrong duration and missing file reported",
              any("duration" in p for p in problems) and any("missing" in p for p in problems), problems)
        check("validate: missing manifest reported",
              validate_audio_run(Path(tmp) / "nothing", STORYBOARD) != [])

    with tempfile.TemporaryDirectory() as tmp:
        out_dir = Path(tmp) / "run"
        failing = FakeTTS(fail_on=2)
        try:
            generate_audio(STORYBOARD, out_dir, failing, SAMPLES)
            check("provider error stops the run", False)
        except RuntimeError:
            manifest = json.loads((out_dir / MANIFEST_NAME).read_text(encoding="utf-8"))
            check("provider error stops the run: no 3rd call, error recorded",
                  len(failing.prompts) == 2 and manifest["shots"][SAMPLES[1]]["status"] == "error"
                  and SAMPLES[2] not in manifest["shots"])
        resume = FakeTTS()
        generate_audio(STORYBOARD, out_dir, resume, SAMPLES)
        check("resume after error: only the 2 missing clips generated", len(resume.prompts) == 2)

    with tempfile.TemporaryDirectory() as tmp:
        out_dir = Path(tmp) / "run"
        silent = FakeTTS(amplitude=0)
        manifest = generate_audio(STORYBOARD, out_dir, silent, SAMPLES[:1])
        check("silent clip: status invalid, validate reports it, no retry",
              manifest["shots"][SAMPLES[0]]["status"] == "invalid" and len(silent.prompts) == 1
              and validate_audio_run(out_dir, STORYBOARD, SAMPLES[:1]) != [])
        plan = plan_audio(STORYBOARD, out_dir, SAMPLES[:1])
        check("invalid clip is planned for regeneration only on a new explicit run",
              plan["generate"] == SAMPLES[:1])

    try:
        generate_audio(board_with(duplicate=True), Path(tempfile.gettempdir()) / "never", FakeTTS(), SAMPLES)
        check("duplicate shot IDs stop the run", False)
    except AudioRunConflictError:
        check("duplicate shot IDs stop the run", True)

    main_text = (Path(__file__).parent.parent / "main.py").read_text(encoding="utf-8")
    check("main.py: audio generation is off by default", "GENERATE_AUDIO = False" in main_text)
    return results


def main():
    results = checks()
    for name, ok, detail in results:
        print(f"  [{'PASS' if ok else 'FAIL'}] {name}" + ("" if ok or not detail else f"  -> {detail}"))
    failed = sum(not ok for _, ok, _ in results)
    print(f"\n{len(results) - failed}/{len(results)} checks passed")
    return failed


if __name__ == "__main__":
    sys.exit(1 if main() else 0)
