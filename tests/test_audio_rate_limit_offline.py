"""Offline tests for Pipeline 8 rate-limit handling (Gemini TTS, Tier 1: 10 requests/minute).

Zero API calls: requests are fakes or a mocked Gemini client, rate-limit errors
are real SDK RateLimitError objects built offline, and time is a fake clock
(no real waiting).
Run from the project root:
    python -m tests.test_audio_rate_limit_offline
"""

import sys
import tempfile
from pathlib import Path
from unittest import mock

import httpx

import pipelines.audio_generation as P8
from pipelines.audio_generation import (
    DEFAULT_RATE_LIMIT_WAIT_SECONDS, MAX_RATE_LIMIT_RETRIES, MIN_REQUEST_INTERVAL_SECONDS,
    RateLimitExhausted, generate_audio, is_rate_limit_error, rate_limited, retry_delay_seconds,
    validate_audio_run,
)
from tests.test_audio_generation_offline import STORYBOARD, interaction_with, tone_wav

IDS = [s.shot_id for s in STORYBOARD.shots[:3]]


def rate_limit_error(message="Rate limit exceeded for model gemini-3.8-flash-lite-tts "
                             "(limit: 10 requests per minute on Tier 1). Please retry in 57s.",
                     headers=None):
    """A real SDK RateLimitError (HTTP 429), built without any network call."""
    from google.genai._gaos.lib.compat_errors import RateLimitError
    request = httpx.Request("POST", "https://generativelanguage.googleapis.com/v1beta/interactions")
    response = httpx.Response(429, headers=headers or {}, request=request)
    return RateLimitError(message, response=response, body={"error": {"code": 429, "message": message}})


class Clock:
    """Fake time: sleep() advances the clock instead of waiting."""
    def __init__(self):
        self.now, self.sleeps = 1000.0, []

    def time(self):
        return self.now

    def sleep(self, seconds):
        self.sleeps.append(round(seconds, 2))
        self.now += seconds


class Requests:
    """Fake TTS request: plays a script of outcomes ('ok' or an exception) per call."""
    def __init__(self, clock, script=()):
        self.clock, self.script, self.calls = clock, list(script), []

    def __call__(self, narration):
        self.calls.append((narration, self.clock.now))
        outcome = self.script.pop(0) if self.script else "ok"
        if outcome != "ok":
            raise outcome
        self.clock.now += 3          # a TTS request takes a few seconds
        return tone_wav(1.0)


def wrapped(script=(), **kw):
    clock = Clock()
    req = Requests(clock, script)
    logs = []
    return rate_limited(req, sleep=clock.sleep, clock=clock.time, log=logs.append, **kw), req, clock, logs


def checks():
    results = []

    def check(name, ok, detail=""):
        results.append((name, bool(ok), detail))

    # --- Error recognition and retry delay ---
    err = rate_limit_error()
    check("real SDK RateLimitError (429) recognised as a rate limit", is_rate_limit_error(err))
    check("non-429 errors not treated as rate limits",
          not is_rate_limit_error(ValueError("the model returned no audio"))
          and not is_rate_limit_error(RuntimeError("500 INTERNAL")))
    check("retry delay read from the message ('retry in 57s')", retry_delay_seconds(err) == 57)
    check("retry delay read from Retry-After header", retry_delay_seconds(
        rate_limit_error("Rate limit exceeded", headers={"retry-after": "30"})) == 30)
    check("retry delay read from body retryDelay ('42s')", retry_delay_seconds(
        rate_limit_error('Rate limit exceeded {"retryDelay": "42s"}')) == 42)
    check("no delay given -> None (default wait used)", retry_delay_seconds(rate_limit_error("Rate limit exceeded")) is None)

    # --- Spacing for 10 requests/minute ---
    call, req, clock, _ = wrapped()
    for i in range(12):
        call(f"clip {i}")
    starts = [t for _, t in req.calls]
    gaps = [b - a for a, b in zip(starts, starts[1:])]
    in_any_minute = max(sum(1 for t in starts if s <= t < s + 60) for s in starts)
    check(f"spacing: requests start >= {MIN_REQUEST_INTERVAL_SECONDS} s apart", min(gaps) >= MIN_REQUEST_INTERVAL_SECONDS - 1e-9, gaps)
    check("spacing: never more than 10 requests in any 60 s window", in_any_minute <= 10, in_any_minute)
    check("spacing: first request is not delayed", clock.sleeps[0] > 0 and req.calls[0][1] == 1000.0)

    # --- 429 then success: only this clip retried, after the requested delay ---
    call, req, clock, logs = wrapped([rate_limit_error()])
    out = call("clip A")
    check("429 then success: same clip retried once, audio returned",
          len(req.calls) == 2 and {n for n, _ in req.calls} == {"clip A"} and out[:4] == b"RIFF")
    check("429: waited the API's retry delay (57 s + 1 s margin)", 58 in clock.sleeps, clock.sleeps)
    check("429: retry is reported on the console", any("rate limit (429)" in l for l in logs), logs)
    call, req, clock, _ = wrapped([rate_limit_error("Rate limit exceeded")])
    call("clip B")
    check(f"429 without a delay: waited the default {DEFAULT_RATE_LIMIT_WAIT_SECONDS} s",
          DEFAULT_RATE_LIMIT_WAIT_SECONDS + 1 in clock.sleeps, clock.sleeps)

    # --- Exhausted / unrecoverable: stop safely ---
    call, req, clock, _ = wrapped([rate_limit_error()] * (MAX_RATE_LIMIT_RETRIES + 5))
    try:
        call("clip C")
        check("retries exhausted -> RateLimitExhausted", False)
    except RateLimitExhausted:
        check(f"retries exhausted -> stop after {MAX_RATE_LIMIT_RETRIES + 1} attempts (RateLimitExhausted)",
              len(req.calls) == MAX_RATE_LIMIT_RETRIES + 1, len(req.calls))
    for label, error in (("daily quota", rate_limit_error("Quota exceeded: requests per day. Retry in 50s")),
                         ("requested wait over 120 s", rate_limit_error("Rate limit exceeded. Please retry in 3600s."))):
        call, req, clock, _ = wrapped([error])
        try:
            call("clip D")
            check(f"{label} -> stop", False)
        except RateLimitExhausted:
            check(f"{label} -> stop at once, no retry (1 call, no long wait)",
                  len(req.calls) == 1 and all(s < 100 for s in clock.sleeps), clock.sleeps)
    for label, error in (("server error", RuntimeError("500 INTERNAL")), ("no audio", ValueError("no audio"))):
        call, req, clock, _ = wrapped([error])
        try:
            call("clip E")
            check(f"{label} -> raised", False)
        except type(error):
            check(f"other errors ({label}) raised immediately, never retried", len(req.calls) == 1)

    # --- Pipeline 8 run: only the failed clip retried; finished clips preserved ---
    with tempfile.TemporaryDirectory() as tmp:
        out_dir = Path(tmp) / "run"
        call, req, clock, _ = wrapped(["ok", rate_limit_error()])
        manifest = generate_audio(STORYBOARD, out_dir, call, IDS)
        narr = [n for n, _ in req.calls]
        check("run with one 429: 3 clips made, 4 requests, only clip 2 repeated",
              all(manifest["shots"][i]["status"] == "ok" for i in IDS) and len(narr) == 4
              and narr[1] == narr[2] == STORYBOARD.shots[1].narration_segment
              and validate_audio_run(out_dir, STORYBOARD, IDS) == [])

    with tempfile.TemporaryDirectory() as tmp:
        out_dir = Path(tmp) / "run"
        call, req, clock, _ = wrapped(["ok"] + [rate_limit_error()] * (MAX_RATE_LIMIT_RETRIES + 1))
        try:
            generate_audio(STORYBOARD, out_dir, call, IDS)
            stopped = False
        except RateLimitExhausted:
            stopped = True
        first = (out_dir / "audio" / f"{IDS[0]}.wav").read_bytes()
        import json
        manifest = json.loads((out_dir / "audio_manifest.json").read_text(encoding="utf-8"))
        check("exhausted on clip 2: run stops, clip 1 kept, error recorded, clip 3 not attempted",
              stopped and manifest["shots"][IDS[0]]["status"] == "ok"
              and manifest["shots"][IDS[1]]["status"] == "error" and IDS[2] not in manifest["shots"]
              and not any(n == STORYBOARD.shots[2].narration_segment for n, _ in req.calls))
        call, req, clock, _ = wrapped()
        generate_audio(STORYBOARD, out_dir, call, IDS)
        check("resume: only clips 2 and 3 requested; clip 1 not regenerated (bytes unchanged)",
              [n for n, _ in req.calls] == [s.narration_segment for s in STORYBOARD.shots[1:3]]
              and (out_dir / "audio" / f"{IDS[0]}.wav").read_bytes() == first
              and validate_audio_run(out_dir, STORYBOARD, IDS) == [])

    # --- Real Gemini generator wiring (mocked client, real SDK 429, no network, no waiting) ---
    from google import genai
    client = mock.MagicMock()
    client.interactions.create.side_effect = [rate_limit_error(), interaction_with(tone_wav(1.0))]
    sleeps = []
    with mock.patch("dotenv.load_dotenv"), mock.patch.dict("os.environ", {"GOOGLE_API_KEY": "offline-test"}), \
            mock.patch.object(genai, "Client", return_value=client), \
            mock.patch.object(P8.time, "sleep", sleeps.append):
        audio = P8.gemini_tts_generator()(STORYBOARD.shots[0].narration_segment)
    kwargs = [c.kwargs for c in client.interactions.create.call_args_list]
    check("gemini_tts_generator: 429 -> waits 58 s -> same request again; model, voice, text unchanged",
          len(kwargs) == 2 and kwargs[0] == kwargs[1] and kwargs[0]["model"] == "gemini-3.8-flash-lite-tts"
          and kwargs[0]["generation_config"] == {"speech_config": [{"voice": "Kore"}]}
          and kwargs[0]["input"][0]["content"][0]["text"] == STORYBOARD.shots[0].narration_segment.strip()
          and 58 in [round(s) for s in sleeps] and audio[:4] == b"RIFF", sleeps)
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
