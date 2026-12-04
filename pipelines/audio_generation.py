"""Pipeline 8 - Audio Generation (Hindi narration TTS), V1.

One storyboard shot -> one narration segment -> one WAV file:
    output/<run>/audio/SHOT_###.wav   (24 kHz, 16-bit, mono PCM)
    output/<run>/audio_manifest.json  (measured duration per shot, for Pipeline 9)

Provider: Gemini 3.8 Flash-Lite TTS (GOOGLE_API_KEY, v1beta Interactions API). The narration_segment text
from Pipeline 6 is spoken as is (no re-segmentation, no audio processing:
music, effects and mixing belong to Stage 10b).

API-conservation rules:
  - plan_audio() is a dry run: no API calls.
  - Existing valid clips for the same narration/voice/model are skipped.
  - One call per shot, in storyboard order, no automatic retries
    (SDK retries disabled), no automatic switch to another provider.
  - Any API/provider error stops the run (after saving the manifest).
  - Clip checks report problems; nothing is regenerated automatically.
"""

import base64
import hashlib
import io
import json
import re
import sys
import time
import wave
from array import array
from pathlib import Path

from schemas.storyboard_schema import Storyboard

PROVIDERS = {
    "gemini": {
        # Cost-efficient Gemini TTS model (Hindi supported; same API schema and
        # voices as gemini-3.8-flash-tts; needs the v1beta Interactions API).
        "model": "gemini-3.8-flash-lite-tts",
        # Paid-tier prices (Gemini Developer API, through 2026-12-31; they double
        # on 2027-01-01 to $1.00 / $12.00). The free tier lists this model as
        # free of charge; the estimate is the "if billed" cost.
        "output_usd_per_million_tokens": 6.00,
        "input_usd_per_million_tokens": 0.50,
        "audio_tokens_per_second": 25,
        "api_version": "v1beta",
    },
}
DEFAULT_PROVIDER = "gemini"
DEFAULT_VOICE = "Kore"          # Gemini prebuilt voice (firm, clear)
# Manifest label only: the model detects the language from the Devanagari
# text, so no language field is sent in the request.
LANGUAGE_CODE = "hi-IN"
# Sent as a speech_metadata style annotation (not spoken), never inside the text.
STYLE_INSTRUCTION = ("Read exactly as written, word for word, in a calm, clear and "
                     "friendly educational tone.")

MANIFEST_NAME = "audio_manifest.json"
SAMPLE_RATE = 24_000            # Gemini TTS returns raw 16-bit mono PCM at 24 kHz
MIN_DURATION_SECONDS = 0.5
SILENCE_PEAK = 300              # peak amplitude (of 32767) below this = silent clip
DURATION_RATIO_WARN = (0.5, 2.0)  # measured/estimated outside this -> warning only


# ---------------- Text and identity ----------------

def tts_text(narration: str) -> str:
    """The exact text spoken: the Pipeline 6 narration segment, unchanged (trimmed)."""
    return narration.strip()


def interaction_request(narration: str, model: str = PROVIDERS["gemini"]["model"],
                        voice: str = DEFAULT_VOICE, style: str = STYLE_INSTRUCTION) -> dict:
    """Body of one single-speaker Interactions API TTS request (documented format)."""
    text = {"type": "text", "text": tts_text(narration)}
    if style:
        text["annotations"] = [{"type": "speech_metadata", "style": style}]
    return {
        "model": model,
        "input": [{"type": "user_input", "content": [text]}],
        "response_format": {"type": "audio"},          # unary default: WAV 24 kHz mono 16-bit
        "generation_config": {"speech_config": [{"voice": voice}]},
    }


def narration_hash(narration: str, voice: str, model: str) -> str:
    """Identifies what a clip was made from; a different value = conflict, never reuse."""
    key = json.dumps([tts_text(narration), STYLE_INSTRUCTION, voice, model], ensure_ascii=False)
    return hashlib.sha256(key.encode("utf-8")).hexdigest()[:16]


# ---------------- WAV helpers (stdlib only) ----------------

def pcm_to_wav(pcm: bytes, sample_rate: int = SAMPLE_RATE, channels: int = 1,
               sample_width: int = 2) -> bytes:
    buffer = io.BytesIO()
    with wave.open(buffer, "wb") as w:
        w.setnchannels(channels)
        w.setsampwidth(sample_width)
        w.setframerate(sample_rate)
        w.writeframes(pcm)
    return buffer.getvalue()


def wav_info(data: bytes) -> dict | None:
    """Sample rate, channels, sample width, frames and measured duration; None if not a WAV."""
    try:
        with wave.open(io.BytesIO(data), "rb") as w:
            rate, frames = w.getframerate(), w.getnframes()
            return {"sample_rate": rate, "channels": w.getnchannels(),
                    "sample_width_bytes": w.getsampwidth(), "frames": frames,
                    "duration_seconds": round(frames / rate, 3) if rate else 0.0}
    except (wave.Error, EOFError):
        return None


def peak_amplitude(data: bytes) -> int:
    """Largest absolute sample of a 16-bit WAV (0 = silence)."""
    with wave.open(io.BytesIO(data), "rb") as w:
        if w.getsampwidth() != 2:
            return 0
        samples = array("h", w.readframes(w.getnframes()))
    if sys.byteorder == "big":
        samples.byteswap()
    return max((abs(s) for s in samples), default=0)


def audio_problems(data: bytes) -> list[str]:
    """Hard problems: the clip cannot be used (status 'invalid')."""
    info = wav_info(data)
    if not info:
        return ["not a valid WAV file"]
    problems = []
    if info["channels"] != 1 or info["sample_width_bytes"] != 2:
        problems.append(f"expected 16-bit mono, got {info['sample_width_bytes'] * 8}-bit "
                        f"{info['channels']}-channel")
    if info["duration_seconds"] < MIN_DURATION_SECONDS:
        problems.append(f"too short ({info['duration_seconds']} s)")
    elif peak_amplitude(data) < SILENCE_PEAK:
        problems.append("audio is silent")
    return problems


def audio_warnings(measured: float | None, estimated: float) -> list[str]:
    """Soft checks: reported for review only, never a reason to regenerate."""
    if not measured or not estimated:
        return []
    ratio = measured / estimated
    low, high = DURATION_RATIO_WARN
    if ratio < low or ratio > high:
        return [f"measured {measured:.1f} s vs estimated {estimated:.1f} s "
                f"(x{ratio:.2f}); check for skipped or extra words"]
    return []


# ---------------- Cost ----------------

def estimate_cost(seconds: float, chars: int, provider: str = DEFAULT_PROVIDER) -> float:
    """Upper-bound USD cost IF the calls are billed (free tier may make it $0).
    Output: estimated audio seconds x 25 tokens/s. Input: about 1 token per 2
    characters of prompt (a generous guess for Devanagari)."""
    p = PROVIDERS[provider]
    output_tokens = seconds * p["audio_tokens_per_second"]
    input_tokens = chars / 2
    return (output_tokens * p["output_usd_per_million_tokens"]
            + input_tokens * p["input_usd_per_million_tokens"]) / 1_000_000


# ---------------- Provider ----------------

def pcm_rate(mime_type: str | None) -> int:
    match = re.search(r"rate=(\d+)", mime_type or "")
    return int(match.group(1)) if match else SAMPLE_RATE


def audio_from_interaction(interaction) -> bytes:
    """WAV bytes from an Interactions API response (base64 audio; raw PCM is
    wrapped in a WAV header). Anything else raises, so the run stops."""
    status = getattr(interaction, "status", None)
    audio = getattr(interaction, "output_audio", None)
    data = getattr(audio, "data", None) if audio is not None else None
    if not data:
        raise ValueError(f"the model returned no audio (status: {status})")
    if status not in (None, "completed"):
        raise ValueError(f"interaction not completed (status: {status})")
    if isinstance(data, str):
        data = base64.b64decode(data)
    if data[:4] == b"RIFF":
        return data
    return pcm_to_wav(data, pcm_rate(getattr(audio, "mime_type", None)))


# ---------------- Rate limits (Gemini TTS, Tier 1: 10 requests per minute) ----------------

MIN_REQUEST_INTERVAL_SECONDS = 6.5    # 60 s / 10 requests = 6 s, plus a small margin
MAX_RATE_LIMIT_RETRIES = 2            # extra attempts for the SAME clip after an HTTP 429
DEFAULT_RATE_LIMIT_WAIT_SECONDS = 60  # when the 429 gives no retry delay
MAX_RATE_LIMIT_WAIT_SECONDS = 120     # a longer requested wait stops the run instead


class RateLimitExhausted(RuntimeError):
    """HTTP 429 could not be resolved by waiting (retries used up, daily quota, or a
    very long requested wait). The run stops; finished clips are kept for resume."""


def is_rate_limit_error(error: BaseException) -> bool:
    status = getattr(error, "status_code", None) or getattr(error, "code", None)
    text = str(error)
    return status == 429 or "429" in text or "RESOURCE_EXHAUSTED" in text or "rate limit" in text.lower()


def is_daily_quota_error(error: BaseException) -> bool:
    """A per-day quota is not fixed by waiting a minute."""
    text = f"{error} {getattr(error, 'body', '')}".lower()
    return "per day" in text or "perday" in text or "daily" in text


def retry_delay_seconds(error: BaseException) -> float | None:
    """Retry delay from a 429: Retry-After header, `retryDelay` in the error body,
    or 'retry in 57s' in the message. None if not given."""
    response = getattr(error, "response", None)
    header = getattr(response, "headers", {}).get("retry-after") if response is not None else None
    if header:
        try:
            return float(header)
        except ValueError:
            pass
    text = f"{error} {getattr(error, 'body', '')}"
    match = re.search(r"retry(?:[ _-]?delay)?\D{0,12}?(\d+(?:\.\d+)?)\s*s", text, re.IGNORECASE)
    return float(match.group(1)) if match else None


def rate_limited(request, min_interval: float = MIN_REQUEST_INTERVAL_SECONDS,
                 max_retries: int = MAX_RATE_LIMIT_RETRIES, sleep=None, clock=None, log=print):
    """Wrap request(narration) -> bytes:
      - spacing: requests start at least `min_interval` seconds apart;
      - HTTP 429: wait the delay the API asks for (or 60 s) and retry only this
        clip, at most `max_retries` times; a daily quota or a wait over 120 s
        stops at once;
      - any other error is raised immediately (no retry)."""
    sleep = sleep or time.sleep
    clock = clock or time.monotonic
    last_start = [None]

    def call(narration: str) -> bytes:
        retries = 0
        while True:
            if last_start[0] is not None:
                wait = min_interval - (clock() - last_start[0])
                if wait > 0:
                    sleep(wait)
            last_start[0] = clock()
            try:
                return request(narration)
            except Exception as error:
                if not is_rate_limit_error(error):
                    raise
                if is_daily_quota_error(error):
                    raise RateLimitExhausted(f"daily TTS quota reached: {str(error)[:200]}") from error
                delay = retry_delay_seconds(error) or DEFAULT_RATE_LIMIT_WAIT_SECONDS
                if retries >= max_retries:
                    raise RateLimitExhausted(f"still rate-limited after {retries + 1} attempts for this "
                                             f"clip: {str(error)[:200]}") from error
                if delay > MAX_RATE_LIMIT_WAIT_SECONDS:
                    raise RateLimitExhausted(f"API asked to wait {delay:.0f} s (over "
                                             f"{MAX_RATE_LIMIT_WAIT_SECONDS} s): {str(error)[:200]}") from error
                retries += 1
                log(f"   ⏳ TTS rate limit (429): waiting {delay:.0f} s, then retrying this clip "
                    f"(retry {retries} of {max_retries})")
                sleep(delay + 1)

    return call


def gemini_tts_generator(model: str = PROVIDERS["gemini"]["model"], voice: str = DEFAULT_VOICE,
                         timeout_seconds: int = 120):
    """Return generate(narration) -> WAV bytes via the v1beta Interactions API.
    One HTTP request per attempt (SDK retries off, no automatic continuation).
    Requests are spaced for the 10-per-minute limit; an HTTP 429 is retried for
    the same clip only (see rate_limited). Any other error propagates so the run stops."""
    import os
    from dotenv import load_dotenv
    from google import genai
    from google.genai import types

    load_dotenv()
    client = genai.Client(
        api_key=os.getenv("GOOGLE_API_KEY"),
        http_options=types.HttpOptions(api_version=PROVIDERS["gemini"]["api_version"],
                                       timeout=timeout_seconds * 1000,
                                       retry_options=types.HttpRetryOptions(attempts=1)),
    )

    def request(narration: str) -> bytes:
        interaction = client.interactions.create(
            **interaction_request(narration, model, voice), automatic_continuation=False)
        return audio_from_interaction(interaction)

    return rate_limited(request)


def tts_generator(provider: str = DEFAULT_PROVIDER, voice: str = DEFAULT_VOICE):
    """The generator for an explicitly chosen provider (no automatic fallback)."""
    if provider == "gemini":
        return gemini_tts_generator(voice=voice)
    raise ValueError(f"unknown TTS provider: {provider}")


# ---------------- Run (plan / generate) ----------------

class AudioRunConflictError(ValueError):
    """The run folder holds audio made from different narration, voice or model."""


def load_audio_manifest(out_dir: Path) -> dict | None:
    path = Path(out_dir) / MANIFEST_NAME
    return json.loads(path.read_text(encoding="utf-8")) if path.exists() else None


def selected_shots(storyboard: Storyboard, shot_ids: list[str] | None):
    return [s for s in storyboard.shots if shot_ids is None or s.shot_id in shot_ids]


def plan_audio(storyboard: Storyboard, out_dir: Path, shot_ids: list[str] | None = None,
               provider: str = DEFAULT_PROVIDER, voice: str = DEFAULT_VOICE) -> dict:
    """Dry run (no API calls): which shots would be generated, skipped, or conflict."""
    model = PROVIDERS[provider]["model"]
    audio_dir = Path(out_dir) / "audio"
    manifest = load_audio_manifest(out_dir) or {"shots": {}}
    plan = {"provider": provider, "model": model, "voice": voice, "out_dir": str(out_dir),
            "generate": [], "skip": [], "conflicts": []}
    seconds = chars = 0
    for shot in selected_shots(storyboard, shot_ids):
        path = audio_dir / f"{shot.shot_id}.wav"
        if not path.exists() or audio_problems(path.read_bytes()):
            plan["generate"].append(shot.shot_id)
            seconds += shot.estimated_duration_seconds
            chars += len(tts_text(shot.narration_segment)) + len(STYLE_INSTRUCTION)
            continue
        recorded = manifest["shots"].get(shot.shot_id, {})
        if recorded.get("narration_hash") != narration_hash(shot.narration_segment, voice, model):
            plan["conflicts"].append(shot.shot_id)   # also: a clip with no manifest record
        else:
            plan["skip"].append(shot.shot_id)
    plan["n_generate"] = len(plan["generate"])
    plan["estimated_audio_seconds"] = round(seconds, 1)
    plan["estimated_cost_usd"] = estimate_cost(seconds, chars, provider)
    return plan


def audio_entry(shot, path: Path | None, data: bytes | None, provider: str, voice: str,
                status: str, error: str | None = None, skipped_existing: bool = False) -> dict:
    model = PROVIDERS[provider]["model"]
    info = wav_info(data) if data else None
    measured = info["duration_seconds"] if info else None
    return {
        "shot_id": shot.shot_id,
        "script_scene_number": shot.script_scene_number,
        "file": f"audio/{path.name}" if path else None,
        "provider": provider,
        "model": model,
        "voice": voice,
        "language_code": LANGUAGE_CODE,
        "narration_chars": len(shot.narration_segment),
        "narration_hash": narration_hash(shot.narration_segment, voice, model),
        "estimated_duration_seconds": shot.estimated_duration_seconds,
        "measured_duration_seconds": measured,
        "sample_rate": info["sample_rate"] if info else None,
        "channels": info["channels"] if info else None,
        "sample_width_bytes": info["sample_width_bytes"] if info else None,
        "status": status,
        "error": error,
        "problems": audio_problems(data) if data else [],
        "warnings": audio_warnings(measured, shot.estimated_duration_seconds),
        "skipped_existing": skipped_existing,
    }


def generate_audio(storyboard: Storyboard, out_dir: Path, generate,
                   shot_ids: list[str] | None = None, provider: str = DEFAULT_PROVIDER,
                   voice: str = DEFAULT_VOICE) -> dict:
    """Generate one WAV per shot into out_dir/audio and write out_dir/audio_manifest.json.

    `generate(narration) -> WAV bytes` is injected (Gemini, or a fake in tests).
    Before any call, the run stops on duplicate shot IDs or conflicting clips.
    Any exception from `generate` stops the run (manifest saved first).
    """
    ids = [s.shot_id for s in storyboard.shots]
    duplicates = sorted({i for i in ids if ids.count(i) > 1})
    if duplicates:
        raise AudioRunConflictError(f"duplicate shot IDs in the storyboard: {duplicates}")
    plan = plan_audio(storyboard, out_dir, shot_ids, provider, voice)
    if plan["conflicts"]:
        raise AudioRunConflictError(f"{out_dir} already has audio for different narration/voice "
                                    f"{plan['conflicts']}; use a new run name")

    audio_dir = Path(out_dir) / "audio"
    audio_dir.mkdir(parents=True, exist_ok=True)
    manifest_path = Path(out_dir) / MANIFEST_NAME
    shots = (load_audio_manifest(out_dir) or {}).get("shots", {})
    # Header always reflects the current settings (per-shot entries keep their
    # own model/voice; the narration_hash guard stops any mixing).
    manifest = {
        "provider": provider, "model": PROVIDERS[provider]["model"], "voice": voice,
        "language": LANGUAGE_CODE + " (auto-detected from text)", "format": "WAV 16-bit mono PCM",
        "note": ("measured_duration_seconds is the final shot length for Shot "
                 "Synchronization (Pipeline 9)."),
        "shots": shots}

    def save_manifest():
        manifest_path.write_text(json.dumps(manifest, indent=2, ensure_ascii=False), encoding="utf-8")

    for shot in selected_shots(storyboard, shot_ids):
        path = audio_dir / f"{shot.shot_id}.wav"
        if shot.shot_id in plan["skip"]:
            manifest["shots"][shot.shot_id] = audio_entry(
                shot, path, path.read_bytes(), provider, voice, "ok", skipped_existing=True)
            continue  # already generated: never generate twice

        try:
            data = generate(shot.narration_segment)
        except Exception as error:
            manifest["shots"][shot.shot_id] = audio_entry(
                shot, None, None, provider, voice, "error",
                error=f"{type(error).__name__}: {str(error)[:200]}")
            save_manifest()
            raise
        path.write_bytes(data)
        entry = audio_entry(shot, path, data, provider, voice, "ok")
        if entry["problems"]:
            entry["status"] = "invalid"
        manifest["shots"][shot.shot_id] = entry
        save_manifest()

    save_manifest()
    return manifest


# ---------------- Run validation (offline) ----------------

def validate_audio_run(out_dir: Path, storyboard: Storyboard,
                       shot_ids: list[str] | None = None) -> list[str]:
    """Problems with a finished run (empty list = audio ready for Pipeline 9).
    Cannot check pronunciation or skipped words: that needs listening."""
    try:
        manifest = load_audio_manifest(out_dir)
    except json.JSONDecodeError as error:
        return [f"{MANIFEST_NAME} is not valid JSON: {error}"]
    if not manifest or not isinstance(manifest.get("shots"), dict):
        return [f"{MANIFEST_NAME} is missing or has no 'shots'"]

    problems = []
    ids = [s.shot_id for s in storyboard.shots]
    if len(ids) != len(set(ids)):
        problems.append("duplicate shot IDs in the storyboard")
    entries = manifest["shots"]
    unknown = sorted(set(entries) - set(ids))
    if unknown:
        problems.append(f"manifest has shots that are not in the storyboard: {unknown}")

    for shot in selected_shots(storyboard, shot_ids):
        shot_id = shot.shot_id
        entry = entries.get(shot_id)
        if not entry:
            problems.append(f"{shot_id}: no audio mapping in the manifest")
            continue
        if entry.get("status") != "ok":
            problems.append(f"{shot_id}: status {entry.get('status')} {entry.get('error') or ''}".strip())
            continue
        path = Path(out_dir) / (entry.get("file") or "")
        if not entry.get("file") or not path.is_file():
            problems.append(f"{shot_id}: audio file missing ({entry.get('file')})")
            continue
        if path.name != f"{shot_id}.wav":
            problems.append(f"{shot_id}: mapped to a file named {path.name}")
        data = path.read_bytes()
        problems += [f"{shot_id}: {p}" for p in audio_problems(data)]
        info = wav_info(data)
        if info and entry.get("measured_duration_seconds") != info["duration_seconds"]:
            problems.append(f"{shot_id}: manifest duration {entry.get('measured_duration_seconds')} "
                            f"!= file duration {info['duration_seconds']}")
        expected_hash = narration_hash(shot.narration_segment, entry.get("voice"), entry.get("model"))
        if entry.get("narration_hash") != expected_hash:
            problems.append(f"{shot_id}: audio was made from different narration text")
    return problems
