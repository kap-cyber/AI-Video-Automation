"""Offline tests for Phase 1 visual planning (Pipelines 6, 7 and 10). No API calls.

Run from the project root:
    python -m tests.test_phase1_visuals_offline
"""

import json
import shutil
import sys
import tempfile
from pathlib import Path
from unittest import mock

from pydantic import ValidationError

from pipelines import video_assembly as va
from pipelines.image_generation import NO_TEXT_RULE, QUALITY_LINE, build_image_prompt, position_phrase
from pipelines.shot_synchronization import storyboard_hash, synchronize
from pipelines.storyboard_generation import assemble_storyboard, visual_plan_problems
from schemas.storyboard_schema import ShotDraft, Storyboard, StoryboardDraft
from tests.test_image_generation_offline import BOARDS, GUIDE, REQUIREMENTS, STORYBOARD
from tests.test_shot_synchronization_offline import make_run

PLAN = dict(key_concept="Light bends as it enters a water droplet",
            must_show=["white sunlight beam entering a spherical droplet", "beam bending inside the droplet"],
            must_avoid=["a rainbow without the droplet"],
            focus_points=[{"label": "beam entry", "x": 0.3, "y": 0.4}, {"label": "exit point", "x": 0.72, "y": 0.6}],
            animation="focus_sequence", beats=[{"sentence": 1, "focus": "beam entry"},
                                               {"sentence": 2, "focus": "exit point"}])


def draft(**changes):
    data = dict(script_scene_number=1, first_sentence=1, last_sentence=2,
                visual_description="A beam of light enters a droplet.",
                image_prompt="A single spherical water droplet with a white sunlight beam entering from the left",
                camera_movement="zoom_in", transition="cut", **PLAN)
    data.update(changes)
    return ShotDraft(**data)


def phase1_board(n=4):
    """The saved AI storyboard with Phase 1 fields on its first n shots."""
    data = STORYBOARD.model_dump()
    anims = ["push_to_focus", "focus_sequence", "pull_back_reveal", "slow_drift", "static_hold"]
    for i, shot in enumerate(data["shots"][:n]):
        shot.update(key_concept=f"Idea {i + 1}", must_show=["a computer network"], must_avoid=[],
                    focus_points=[{"label": "left node", "x": 0.25, "y": 0.4},
                                  {"label": "right node", "x": 0.75, "y": 0.6}],
                    animation=anims[i % len(anims)], beats=[])
    return Storyboard.model_validate(data)


def iff(cond, a, b):
    return a if cond else b


def evaluate(expr, **names):
    return eval(expr.replace("if(", "iff("), {"__builtins__": {}, "iff": iff, "lt": lambda a, b: a < b,
                                               "max": max, "min": min}, names)


def path(shot, iw=2560, ih=1440):
    """(zoom, x, y) for every frame of a planned Phase 1 shot, as FFmpeg's zoompan would compute."""
    c = va.animation_expressions(shot)
    out = []
    for on in range(shot["render_frames"]):
        z = evaluate(c["z"], on=on)
        out.append((z, evaluate(c["x"], on=on, iw=iw, zoom=z), evaluate(c["y"], on=on, ih=ih, zoom=z)))
    return out


def checks():
    results = []

    def check(name, ok, detail=""):
        results.append((name, bool(ok), detail))

    # ---------------- Pipeline 6: schema and rules ----------------
    saved = BOARDS["Test 1 - AI for beginners (2 min)"]["storyboard"]
    old = Storyboard.model_validate(saved)
    check("P6: storyboards made before Phase 1 load and serialise exactly as before (Pipeline 9 hash unchanged)",
          json.loads(old.model_dump_json()) == saved and storyboard_hash(old) == storyboard_hash(
              Storyboard.model_validate(json.loads(json.dumps(saved)))))
    new = phase1_board()
    check("P6: Phase 1 fields serialise and load back", Storyboard.model_validate_json(new.model_dump_json()) == new
          and "animation" in new.shots[0].model_dump() and "animation" not in new.shots[5].model_dump())
    check("P6: a complete Phase 1 shot passes", visual_plan_problems(draft(), 2) == [], visual_plan_problems(draft(), 2))
    rule_cases = {
        "missing key_concept": (dict(key_concept=""), "key_concept is missing"),
        "no must_show": (dict(must_show=[]), "must_show needs 1-4"),
        "5 must_show items": (dict(must_show=["a", "b", "c", "d", "e"]), "must_show needs 1-4"),
        "4 must_avoid items": (dict(must_avoid=["a", "b", "c", "d"]), "must_avoid allows at most 3"),
        "Hindi in must_show": (dict(must_show=["पानी की बूंद"]), "must be in English"),
        "text asked in must_show": (dict(must_show=["labels on the droplet"]), "must not ask for"),
        "no focus points": (dict(focus_points=[], animation="push_to_focus", beats=[]), "focus_points needs 1-3"),
        "duplicate focus labels": (dict(focus_points=[{"label": "a", "x": 0.3, "y": 0.5},
                                                      {"label": "A", "x": 0.7, "y": 0.5}], beats=[]), "unique"),
        "animation missing": (dict(animation=None, beats=[]), "animation is missing"),
        "focus_sequence with one point": (dict(focus_points=[{"label": "beam entry", "x": 0.3, "y": 0.4}],
                                               beats=[]), "at least 2 focus_points"),
        "beat sentence beyond the shot": (dict(beats=[{"sentence": 3, "focus": "beam entry"}]), "sentence numbers"),
        "beat with unknown focus": (dict(beats=[{"sentence": 1, "focus": "moon"}]), "unknown focus points"),
        "beats without focus_sequence": (dict(animation="push_to_focus"), "only used with"),
    }
    for name, (change, expect) in rule_cases.items():
        problems = visual_plan_problems(draft(**change), 2)
        check(f"P6 rule: {name} -> rejected", any(expect in p for p in problems), problems)
    try:
        draft(focus_points=[{"label": "a", "x": 0.95, "y": 0.5}, {"label": "b", "x": 0.5, "y": 0.5}])
        check("P6: focus point outside 0.1-0.9 rejected by the schema", False)
    except ValidationError:
        check("P6: focus point outside 0.1-0.9 rejected by the schema", True)
    from schemas.script_schema import VideoScript
    script = VideoScript(title="इंद्रधनुष", language="Hindi", scenes=[
        {"scene_number": 1, "scene_title": "बूंद", "scene_type": "introduction",
         "narration": "धूप बूंद में घुसती है। रोशनी मुड़ जाती है।", "key_message": "संदेश"},
        {"scene_number": 2, "scene_title": "रंग", "scene_type": "main_content",
         "narration": "रंग अलग होते हैं।", "key_message": "संदेश"},
        {"scene_number": 3, "scene_title": "अंत", "scene_type": "conclusion",
         "narration": "इंद्रधनुष बनता है।", "key_message": "संदेश"}])
    board = assemble_storyboard(StoryboardDraft(shots=[
        draft(), draft(script_scene_number=2, last_sentence=1, animation="push_to_focus", beats=[]),
        draft(script_scene_number=3, last_sentence=1, animation="static_hold", beats=[])]), script)
    s = board.shots[0]
    check("P6: assembly copies the visual plan; narration still built from the script",
          s.key_concept == PLAN["key_concept"] and s.animation == "focus_sequence" and len(s.beats) == 2
          and s.focus_points[1].label == "exit point" and s.narration_segment == "धूप बूंद में घुसती है। रोशनी मुड़ जाती है।")

    # ---------------- Pipeline 7: content-first prompt ----------------
    legacy_shot = STORYBOARD.shots[0]
    check("P7: shots without a visual plan keep the original prompt (byte-identical)",
          build_image_prompt(legacy_shot.image_prompt, GUIDE, "landscape", shot=legacy_shot)
          == build_image_prompt(legacy_shot.image_prompt, GUIDE, "landscape"))
    p = build_image_prompt(s.image_prompt, GUIDE, "landscape", shot=s)
    check("P7: content first (Show / image_prompt / Must show / Must not show / Placement)",
          p.startswith(f"Show: {PLAN['key_concept']}.\n{s.image_prompt}") and "Must show: white sunlight beam" in p
          and "Must not show: a rainbow without the droplet." in p
          and "Placement: the beam entry in the left third; the exit point in the right third." in p, p[:400])
    check("P7: compact style (no Background/Mood), short colour roles, quality line, no-text rule last",
          "Background:" not in p and "Mood:" not in p and "Style: " in p and "Colours: " in p
          and QUALITY_LINE in p and p.endswith(NO_TEXT_RULE) and "#" not in p)
    legacy_p = build_image_prompt(legacy_shot.image_prompt, GUIDE, "landscape")
    content_share = len(p.split("\nStyle: ")[0]) / len(p)
    legacy_share = len(legacy_p.split("\nStyle: ")[0]) / len(legacy_p)
    check("P7: shot content is a larger share of the prompt than before",
          content_share > legacy_share, (round(content_share, 2), round(legacy_share, 2)))
    check("P7: position phrases", [position_phrase(0.2, 0.2), position_phrase(0.5, 0.5), position_phrase(0.8, 0.7),
                                   position_phrase(0.5, 0.8)]
          == ["left third, upper part", "centre", "right third, lower part", "centre, lower part"])

    # ---------------- Pipeline 10: sentence beats ----------------
    sentences = ["क" * 40, "ख" * 60]  # 40% / 60% of the text
    check("P10 beats: estimate from text share when no pauses", va.sentence_start_frames(sentences, 10.0, [], 30)
          == [0, 120])
    check("P10 beats: snapped to the end of a nearby pause",
          va.sentence_start_frames(sentences, 10.0, [(3.7, 4.1)], 30) == [0, 123])
    check("P10 beats: a comma pause far from the estimate is ignored",
          va.sentence_start_frames(sentences, 10.0, [(1.5, 1.8), (7.5, 7.9)], 30) == [0, 120])
    canned = ("[silencedetect @ 0x1] silence_start: 3.88\n[silencedetect @ 0x1] silence_end: 4.21 | silence_duration: 0.33\n"
              "[silencedetect @ 0x1] silence_start: 9.9\n[silencedetect @ 0x1] silence_end: 10.2 | silence_duration: 0.3\n")
    with mock.patch.object(va, "run_ffmpeg", return_value=mock.Mock(stderr=canned)):
        check("P10: silencedetect output parsed into pauses", va.detect_pauses("ffmpeg", Path("x.wav"))
              == [(3.88, 4.21), (9.9, 10.2)])
    with mock.patch.object(va, "run_ffmpeg", side_effect=OSError("missing")):
        check("P10: pause detection failure falls back to [] (estimates)", va.detect_pauses("ffmpeg", Path("x.wav")) == [])

    # ---------------- Pipeline 10: animations (evaluated frame by frame) ----------------
    fps, n = 30, 300
    fp = [("left node", 0.25, 0.4), ("right node", 0.75, 0.6)]
    edge = [("corner", 0.1, 0.1)]
    all_ok, detail = True, ""
    for anim in ("push_to_focus", "pull_back_reveal", "focus_sequence", "slow_drift", "static_hold"):
        for points in (fp, edge):
            shot = {"animation": anim, "render_frames": n, "focus_points": points, "beats": [],
                    "beat_frames": [0, 150]}
            frames = path(shot)
            for i, (z, x, y) in enumerate(frames):
                inside = -1e-6 <= x <= 2560 - 2560 / z + 1e-6 and -1e-6 <= y <= 1440 - 1440 / z + 1e-6
                if not (1 - 1e-9 <= z <= va.FOCUS_ZOOM + 1e-9 and inside):
                    all_ok, detail = False, f"{anim} {points[0][0]} frame {i}: z={z} x={x} y={y}"
            steps = [max(abs(b[0] - a[0]) * 100, abs(b[1] - a[1]) / 25.6, abs(b[2] - a[2]) / 14.4)
                     for a, b in zip(frames, frames[1:])]
            if max(steps) > 1.0:  # no jumps: < 1% of the frame (or 0.01 zoom) per frame
                all_ok, detail = False, f"{anim}: jump of {max(steps):.2f}% at frame {steps.index(max(steps))}"
    check("P10: all 5 animations stay in zoom 1-1.25, view inside the image (no borders), no jumps", all_ok, detail)

    def centre(frame):
        z, x, y = frame
        return round((x + 2560 / z / 2) / 2560, 3), round((y + 1440 / z / 2) / 1440, 3)

    push = path({"animation": "push_to_focus", "render_frames": n, "focus_points": fp, "beats": [], "beat_frames": [0]})
    check("P10 push_to_focus: holds wide at the start, ends at 1.25 on the focus point (eased)",
          push[0][0] == push[15][0] == 1.0 and abs(push[-1][0] - 1.25) < 1e-9
          and centre(push[-1]) == (0.4, 0.4) and 1.0 < push[60][0] < push[200][0] < 1.25
          and all(b[0] >= a[0] for a, b in zip(push, push[1:])))
    pull = path({"animation": "pull_back_reveal", "render_frames": n, "focus_points": fp, "beats": [], "beat_frames": [0]})
    check("P10 pull_back_reveal: starts at 1.25 on the focus point, ends on the full frame",
          abs(pull[0][0] - 1.25) < 1e-9 and centre(pull[0]) == (0.4, 0.4) and pull[-1] == (1.0, 0.0, 0.0))
    seq = path({"animation": "focus_sequence", "render_frames": n, "focus_points": fp,
                "beats": [(1, "left node"), (2, "right node")], "beat_frames": [0, 150]})
    check("P10 focus_sequence: on point A for sentence 1, moves at the sentence-2 beat, then on point B",
          centre(seq[100]) == centre(seq[0]) and centre(seq[170]) == centre(seq[-1]) != centre(seq[0])
          and centre(seq[140]) != centre(seq[160]), [centre(seq[i]) for i in (0, 100, 140, 160, 170, n - 1)])
    one = path({"animation": "focus_sequence", "render_frames": n, "focus_points": fp, "beats": [], "beat_frames": [0]})
    check("P10 focus_sequence with one sentence: shares the shot between the focus points",
          centre(one[0]) != centre(one[-1]))
    hold = path({"animation": "static_hold", "render_frames": n, "focus_points": fp, "beats": [], "beat_frames": [0]})
    check("P10 static_hold: nearly still (1.00 -> 1.03)", hold[0][0] == 1.0 and abs(hold[-1][0] - 1.03) < 1e-9)

    # slow_drift: one focus point unchanged; 2+ points drift from the first towards the last
    single = [("subject", 0.7, 0.4)]
    one_keys = va.animation_keyframes("slow_drift", n, fps, single)
    # previous formula: halfway towards the point, then the usual framing clamp at 1.12x
    check("P10 slow_drift, one focus point: unchanged (1.05 -> 1.12, halfway towards the point, clamped)",
          one_keys == [(0, 1.05, 0.5, 0.5), (n - 1, 1.12, va.centred(1.12, 0.6), va.centred(1.12, 0.45))]
          and one_keys[-1][2] == 0.5536, one_keys)
    for label, points in (("left->right", [("flow", 0.25, 0.5), ("hole", 0.75, 0.5)]),
                          ("right->left, 3 points", [("a", 0.8, 0.6), ("b", 0.5, 0.5), ("c", 0.2, 0.4)])):
        drift = path({"animation": "slow_drift", "render_frames": n, "focus_points": points, "beats": [],
                      "beat_frames": [0]})
        cs = [centre(f) for f in drift]
        direction = 1 if points[-1][1] > points[0][1] else -1
        travel = (cs[-1][0] - cs[0][0]) * direction
        speeds = [abs(b[0] - a[0]) * 100 for a, b in zip(cs, cs[1:])]
        check(f"P10 slow_drift, 2+ focus points ({label}): starts on the first, ends towards the last, "
              "eased, more travel than before",
              cs[0][0] * direction < 0.5 * direction and cs[-1][0] * direction > 0.5 * direction
              and travel > 0.1 and abs(drift[0][0] - 1.10) < 1e-9 and abs(drift[-1][0] - 1.18) < 1e-9
              and speeds[0] < 0.01 and speeds[-1] < 0.01 and max(speeds) < 0.2
              and all((b[0] - a[0]) * direction >= -1e-9 for a, b in zip(cs, cs[1:])),
              (cs[0], cs[-1], round(travel, 3), round(max(speeds), 3)))
    try:
        va.animation_keyframes("orbit", 100)
        check("P10: unknown animation rejected", False)
    except ValueError:
        check("P10: unknown animation rejected", True)

    # ---------------- Pipeline 10: plan + commands on a real-format run ----------------
    with tempfile.TemporaryDirectory() as tmp:
        board = phase1_board()
        ids = [x.shot_id for x in board.shots[:4]]
        run = make_run(Path(tmp) / "run", board, ids)
        sync = synchronize(board, GUIDE, REQUIREMENTS, run, ids)
        legacy_sync_plan = va.plan_assembly(sync, run)
        plan = va.plan_assembly(sync, run, storyboard=board, pauses={})
        shots = plan["shots"]
        check("P10 plan: Phase 1 shots carry animation, focus points and sentence-beat frames",
              [x["animation"] for x in shots] == ["push_to_focus", "focus_sequence", "pull_back_reveal", "slow_drift"]
              and all(x["beat_frames"][0] == 0 for x in shots) and shots[0]["focus_points"][0][0] == "left node")
        check("P10 plan: frame timing identical to the plan without a storyboard (audio sync unchanged)",
              [(x["start_frame"], x["end_frame"], x["render_frames"]) for x in shots]
              == [(x["start_frame"], x["end_frame"], x["render_frames"]) for x in legacy_sync_plan["shots"]]
              and plan["total_frames"] == legacy_sync_plan["total_frames"])
        cmd = va.clip_command(shots[0], run / shots[0]["image"], Path("c.mp4"))
        vf = cmd[cmd.index("-vf") + 1]
        check("P10 clip command: Phase 1 shot uses the eased expression (if/lt), legacy shot the linear one",
              "if(lt(on," in vf and "if(" not in va.clip_command(
                  legacy_sync_plan["shots"][0], run / "x.png", Path("c.mp4"))[va.clip_command(
                      legacy_sync_plan["shots"][0], run / "x.png", Path("c.mp4")).index("-vf") + 1])

        # assembly_problems runs pause detection only for Phase 1 shots with 2+ sentences
        calls = []
        ffmpeg = Path(tmp) / "ffmpeg.exe"
        ffmpeg.write_bytes(b"")
        multi = [x.shot_id for x in board.shots[:4] if len(va.split_sentences(x.narration_segment)) > 1]
        with mock.patch.object(va, "find_ffmpeg", return_value=(str(ffmpeg), None)), \
                mock.patch.object(va, "ffmpeg_capability_problems", return_value=[]), \
                mock.patch.object(va, "detect_pauses", side_effect=lambda f, w: calls.append(Path(w).stem) or []):
            problems, _, plan2, _ = va.assembly_problems(board, GUIDE, REQUIREMENTS, run)
        check("P10 validation: pauses detected only for Phase 1 shots with 2+ sentences; no problems",
              problems == [] and calls == multi and plan2["shots"][1]["animation"] == "focus_sequence",
              (problems, calls, multi))
        legacy_run = make_run(Path(tmp) / "legacy", STORYBOARD, ids)
        synchronize(STORYBOARD, GUIDE, REQUIREMENTS, legacy_run, ids)
        calls.clear()
        with mock.patch.object(va, "find_ffmpeg", return_value=(str(ffmpeg), None)), \
                mock.patch.object(va, "ffmpeg_capability_problems", return_value=[]), \
                mock.patch.object(va, "detect_pauses", side_effect=lambda f, w: calls.append(w) or []):
            problems, _, plan3, _ = va.assembly_problems(STORYBOARD, GUIDE, REQUIREMENTS, legacy_run)
        check("P10 validation: storyboard without a visual plan -> no pause detection, legacy animation",
              problems == [] and calls == [] and all("animation" not in x for x in plan3["shots"]))

    # Optional: real FFmpeg on a synthetic WAV (local, no API), skipped if FFmpeg is not on PATH
    if shutil.which("ffmpeg"):
        import io, math, wave
        from array import array
        rate = 24000
        tone = lambda s: array("h", (int(8000 * math.sin(2 * math.pi * 220 * i / rate)) for i in range(int(s * rate))))
        quiet = lambda s: array("h", [0] * int(s * rate))
        samples = tone(2.0) + quiet(0.15) + tone(1.0) + quiet(0.4) + tone(2.5)   # comma pause, then sentence pause
        with tempfile.TemporaryDirectory() as tmp:
            wav = Path(tmp) / "x.wav"
            with wave.open(str(wav), "wb") as w:
                w.setnchannels(1); w.setsampwidth(2); w.setframerate(rate); w.writeframes(samples.tobytes())
            pauses = va.detect_pauses(shutil.which("ffmpeg"), wav)
            frames = va.sentence_start_frames(["क" * 30, "ख" * 25], 6.05, pauses, 30)
        check("P10 + real FFmpeg: sentence pause found and used; short comma pause ignored",
              len(pauses) == 1 and abs(pauses[0][1] - 3.55) < 0.06 and frames[1] == round(pauses[0][1] * 30),
              (pauses, frames))
    return results


def main():
    results = checks()
    for name, ok, detail in results:
        print(f"  [{'PASS' if ok else 'FAIL'}] {name}" + ("" if ok or not detail else f"  -> {str(detail)[:400]}"))
    failed = sum(not ok for _, ok, _ in results)
    print(f"\n{len(results) - failed}/{len(results)} checks passed")
    return failed


if __name__ == "__main__":
    sys.exit(1 if main() else 0)
