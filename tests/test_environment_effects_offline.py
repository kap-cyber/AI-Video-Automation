"""Offline tests for Phase 2A environmental effects (no API calls).

Selection rules, plan file, Pipeline 10 integration (effects off = byte-identical
commands), the per-shot fallback, and - when FFmpeg is on PATH - real local
renders of every effect to the null muxer plus reproducibility (frame checksums).
Run from the project root:
    python -m tests.test_environment_effects_offline
"""

import json
import shutil
import subprocess
import sys
import tempfile
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

from pipelines import environment_effects as fx
from pipelines import video_assembly as va
from schemas.storyboard_schema import Storyboard
from tests.test_image_generation_offline import BOARDS, GUIDE, REQUIREMENTS, STORYBOARD
from tests.test_video_assembly_offline import FakeFFmpeg, patched, synced_run, with_ffmpeg

FIXTURE = json.loads((Path(__file__).parent / "fixtures" / "clip_commands_before_phase2.json")
                     .read_text(encoding="utf-8"))


def shot(desc, prompt="", shot_id="SHOT_001", **extra):
    return SimpleNamespace(shot_id=shot_id, visual_description=desc, image_prompt=prompt,
                           key_concept=extra.get("key_concept", ""), must_show=extra.get("must_show", []),
                           focus_points=extra.get("focus_points", []))


def types(s):
    return [e["type"] for e in fx.select_effects(s)]


def checks():
    results = []

    def check(name, ok, detail=""):
        results.append((name, bool(ok), detail))

    # ---------------- Selection rules ----------------
    cases = [
        ("heavy rain", shot("A city street during heavy rain at night"), ["rain"]),
        ("thunderstorm -> lightning + rain", shot("A thunderstorm over the sea with lightning"), ["lightning", "rain"]),
        ("after the rain -> no rain", shot("A rainbow over green hills after the rain"), []),
        ("wet ground -> no rain", shot("Wet grass glistening in the morning sun"), []),
        ("snowfall", shot("Snow falling on a quiet mountain village"), ["snow"]),
        ("candlelit room -> flicker", shot("An old study lit by a single candle"), ["light_flicker"]),
        ("misty forest -> fog", shot("A misty pine forest at dawn"), ["fog"]),
        ("dusty attic -> dust", shot("A dusty attic with sunbeams through a small window"), ["dust"]),
        ("haunted + candles -> 2 effects max", shot("A haunted hall, foggy, dusty, lit by candles"),
         ["light_flicker", "fog"]),
        ("diagram excluded", shot("Cross-section diagram of rain clouds and rain"), []),
        ("close-up excluded", shot("Close-up of a candle flame"), []),
        ("inside a droplet excluded", shot("Light inside the droplet, misty background"), []),
        ("space scene -> nothing in 2A", shot("A black hole in deep space with stars"), []),
    ]
    for name, s, expect in cases:
        check(f"select: {name}", types(s) == expect, types(s))
    s1 = shot("Snow on a misty lake")
    check("seeds deterministic and different per shot and effect",
          fx.select_effects(s1) == fx.select_effects(shot("Snow on a misty lake"))
          and fx.effect_seed("SHOT_001", "fog") != fx.effect_seed("SHOT_002", "fog")
          and fx.effect_seed("SHOT_001", "fog") != fx.effect_seed("SHOT_001", "snow"))
    saved = [Storyboard.model_validate(b["storyboard"]) for b in BOARDS.values()
             if isinstance(b, dict) and "storyboard" in b]
    flagged = {sh.shot_id: types(sh) for b in saved for sh in b.shots if types(sh)}
    check(f"no false positives on the {sum(len(b.shots) for b in saved)} saved educational shots (AI, heart, transformers)",
          not flagged, flagged)

    # ---------------- Plan file ----------------
    with tempfile.TemporaryDirectory() as tmp:
        plan, created = fx.load_or_create_plan(Path(tmp), STORYBOARD)
        check("plan created and saved as effects_plan.json", created and (Path(tmp) / fx.PLAN_NAME).is_file()
              and set(plan["shots"]) == {s.shot_id for s in STORYBOARD.shots})
        edited = {"version": 1, "shots": {STORYBOARD.shots[0].shot_id: [{"type": "fog", "intensity": "light", "seed": 5}]}}
        (Path(tmp) / fx.PLAN_NAME).write_text(json.dumps(edited), encoding="utf-8")
        plan2, created2 = fx.load_or_create_plan(Path(tmp), STORYBOARD)
        check("an existing (edited) plan is used unchanged", not created2 and plan2 == edited)
    ids = [s.shot_id for s in STORYBOARD.shots]
    bad = {"rain-x": {"shots": {"SHOT_001": [{"type": "volcano"}]}},
           "3 effects": {"shots": {"SHOT_001": [{"type": "fog"}] * 3}},
           "bad intensity": {"shots": {"SHOT_001": [{"type": "fog", "intensity": "huge"}]}},
           "unknown shot": {"shots": {"SHOT_999": []}},
           "no shots": {}}
    for name, plan in bad.items():
        check(f"plan validation rejects: {name}", fx.plan_problems(plan, ids) != [])
    check("plan validation accepts a good plan", fx.plan_problems(edited, ids) == [])

    # ---------------- Pipeline 10 integration ----------------
    for name, s in FIXTURE["shots"].items():
        s = dict(s)
        if "focus_points" in s:
            s["focus_points"] = [tuple(x) for x in s["focus_points"]]
            s["beats"] = [tuple(x) for x in s["beats"]]
        now = va.clip_command(s, Path("images/SHOT_001.jpg"), Path("clips/SHOT_001.mp4"))
        check(f"effects off: {name} clip command byte-identical to before Phase 2A", now == FIXTURE["commands"][name])
        no_fx = va.clip_command({**s, "effects": []}, Path("images/SHOT_001.jpg"), Path("clips/SHOT_001.mp4"))
        check(f"effects=[] also keeps the original command ({name})", no_fx == FIXTURE["commands"][name])
    legacy = dict(FIXTURE["shots"]["legacy"])
    with_fx = va.clip_command({**legacy, "effects": [{"type": "rain", "seed": 3}, {"type": "lightning", "seed": 4}]},
                              Path("i.jpg"), Path("o.mp4"))
    graph = with_fx[with_fx.index("-filter_complex") + 1]
    vf = FIXTURE["commands"]["legacy"][FIXTURE["commands"]["legacy"].index("-vf") + 1]
    check("effects on: same camera chain feeds the effects, output [clip], same frames/codec",
          graph.startswith(f"[0:v]{vf}[cam];") and "[clip]" in graph and with_fx[with_fx.index("-map") + 1] == "[clip]"
          and with_fx[with_fx.index("-frames:v") + 1] == "300" and "libx264" in with_fx and "-vf" not in with_fx)

    with tempfile.TemporaryDirectory() as tmp:
        run, ffmpeg = synced_run(tmp)
        off = patched(with_ffmpeg(ffmpeg, FakeFFmpeg()),
                      lambda: va.assembly_problems(STORYBOARD, GUIDE, REQUIREMENTS, run))
        check("ENVIRONMENT_EFFECTS off: no effects in the plan, no effects_plan.json written",
              off[0] == [] and all("effects" not in s for s in off[2]["shots"]) and not (run / fx.PLAN_NAME).exists())
        plan = {"version": 1, "shots": {"SHOT_001": [{"type": "fog", "intensity": "medium", "seed": 11}],
                                        "SHOT_003": [{"type": "rain", "intensity": "light", "seed": 12}]}}
        (run / fx.PLAN_NAME).write_text(json.dumps(plan), encoding="utf-8")
        on = patched(with_ffmpeg(ffmpeg, FakeFFmpeg()),
                     lambda: va.assembly_problems(STORYBOARD, GUIDE, REQUIREMENTS, run, environment_effects=True))
        got = {s["shot_id"]: [e["type"] for e in s.get("effects", [])] for s in on[2]["shots"]}
        check("ENVIRONMENT_EFFECTS on: effects from the plan file attached to the right shots",
              on[0] == [] and got == {"SHOT_001": ["fog"], "SHOT_002": [], "SHOT_003": ["rain"], "SHOT_004": []}, got)
        (run / fx.PLAN_NAME).write_text(json.dumps({"shots": {"SHOT_001": [{"type": "lava"}]}}), encoding="utf-8")
        badp = patched(with_ffmpeg(ffmpeg, FakeFFmpeg()),
                       lambda: va.assembly_problems(STORYBOARD, GUIDE, REQUIREMENTS, run, environment_effects=True))
        check("an invalid effects plan stops before rendering", any("unknown effect" in p for p in badp[0]), badp[0])
        (run / fx.PLAN_NAME).write_text(json.dumps(plan), encoding="utf-8")

        # Fallback: an effects render fails -> same shot re-rendered without effects; run completes
        class EffectsFail(FakeFFmpeg):
            def __call__(self, cmd, **kw):
                if "-filter_complex" in cmd and "[cam]" in " ".join(cmd):
                    self.calls.append(cmd[1:])
                    return SimpleNamespace(stdout="", stderr="Error initializing complex filters (simulated)", returncode=1)
                return super().__call__(cmd, **kw)
        fake = EffectsFail(frames=1531, audio_seconds=51.02)
        report = patched(with_ffmpeg(ffmpeg, fake),
                         lambda: va.assemble_video(STORYBOARD, GUIDE, REQUIREMENTS, run, environment_effects=True))
        log = (run / va.LOG_NAME).read_text(encoding="utf-8")
        clip_calls = [a for a in fake.calls if a[-1].endswith(".mp4") and "clips" in a[-1].replace("\\", "/")]
        check("fallback: failed effect shots re-rendered without effects; video completes; QC passes",
              report["passed"] and (run / va.FINAL_NAME).is_file()
              and report["environment_effects"]["fallbacks"] == [{"shot_id": "SHOT_001", "failed_effects": "fog"},
                                                                  {"shot_id": "SHOT_003", "failed_effects": "rain"}]
              and len(clip_calls) == 6, report.get("environment_effects"))
        check("fallback: clear warning with shot ID and effect in the log",
              "WARNING SHOT_001: environmental effect(s) [fog] failed" in log
              and "WARNING SHOT_003: environmental effect(s) [rain] failed" in log)

        class AllFail(FakeFFmpeg):
            def __call__(self, cmd, **kw):
                if cmd[-1].endswith("SHOT_001.mp4"):
                    self.calls.append(cmd[1:])
                    return SimpleNamespace(stdout="", stderr="Error (simulated)", returncode=1)
                return super().__call__(cmd, **kw)
        accepted = (run / va.FINAL_NAME).read_bytes()
        try:
            patched(with_ffmpeg(ffmpeg, AllFail(frames=1531, audio_seconds=51.02)),
                    lambda: va.assemble_video(STORYBOARD, GUIDE, REQUIREMENTS, run, environment_effects=True))
            check("fallback also failing stops the run (previous video kept)", False)
        except va.AssemblyError:
            check("fallback also failing stops the run (previous video kept)",
                  (run / va.FINAL_NAME).read_bytes() == accepted)

    # ---------------- Real FFmpeg (local only), if available ----------------
    ffmpeg = shutil.which("ffmpeg")
    if not ffmpeg:
        check("FFmpeg checks skipped (ffmpeg not on PATH)", True)
        return results
    with tempfile.TemporaryDirectory() as tmp:
        img = Path(tmp) / "test.png"
        subprocess.run([ffmpeg, "-v", "error", "-f", "lavfi", "-i", "testsrc2=s=1376x768", "-frames:v", "1", str(img)],
                       check=True)
        base = {"shot_id": "SHOT_001", "image_size": [1376, 768], "crop": [1365, 767], "render_frames": 30,
                "camera_move": "zoom_in"}

        def render(spec, out=("-f", "null", "-")):
            cmd = va.clip_command(spec, img, Path("x.mp4"))[:-1]
            cmd = [c for c in cmd if c not in ("-an",)]
            return subprocess.run([ffmpeg, *cmd, "-an", *out], capture_output=True, text=True)

        ok, detail = True, {}
        for kind in fx.EFFECT_TYPES:
            r = render({**base, "effects": [{"type": kind, "intensity": "medium", "seed": 42}]})
            if r.returncode != 0:
                ok, detail[kind] = False, r.stderr.strip().splitlines()[-1:]
        check("FFmpeg: every effect renders (30 frames, null output)", ok, detail)
        r = render({**base, "effects": [{"type": "rain", "seed": 1}, {"type": "lightning", "seed": 2}]})
        check("FFmpeg: two effects chained render", r.returncode == 0, r.stderr[-200:])

        def md5(spec):
            r = render(spec, out=("-f", "framemd5", "-"))
            # framemd5 line: stream, dts, pts, duration, size, HASH[, side data...]
            return [l.split(",")[5].strip() for l in r.stdout.splitlines() if l and not l.startswith("#")]
        a = md5({**base, "effects": [{"type": "snow", "seed": 7}, {"type": "fog", "seed": 8}]})
        b = md5({**base, "effects": [{"type": "snow", "seed": 7}, {"type": "fog", "seed": 8}]})
        c = md5({**base, "effects": [{"type": "snow", "seed": 9}, {"type": "fog", "seed": 8}]})
        plain = md5(base)
        check("reproducible: same seeds give identical frames; a different seed changes them",
              len(a) == 30 and a == b and a != c, (len(a), a[:1], c[:1]))
        check("effects change the picture; effects-off frames are reproducible too",
              plain != a and plain == md5(base))
    return results


def main():
    results = checks()
    for name, ok, detail in results:
        print(f"  [{'PASS' if ok else 'FAIL'}] {name}" + ("" if ok or not detail else f"  -> {str(detail)[:300]}"))
    failed = sum(not ok for _, ok, _ in results)
    print(f"\n{len(results) - failed}/{len(results)} checks passed")
    return failed


if __name__ == "__main__":
    sys.exit(1 if main() else 0)
