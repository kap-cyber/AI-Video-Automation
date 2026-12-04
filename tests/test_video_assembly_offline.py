"""Offline unit test for Pipeline 10 - Video Assembly & QC (V1).

Zero API calls and no real media: FFmpeg is replaced by a fake that writes
placeholder files and returns realistic probe/decode text. Run folders are
built by the frozen Pipeline 7/8/9 code driven by fake generators.
Run from the project root:
    python -m tests.test_video_assembly_offline
"""

import hashlib
import json
import math
import random
import subprocess
import sys
import tempfile
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

from pipelines import video_assembly as va
from pipelines.shot_synchronization import synchronize
from pipelines.video_qc import parse_decode, parse_probe
from tests.test_image_generation_offline import GUIDE, REQUIREMENTS, STORYBOARD
from tests.test_shot_synchronization_offline import IDS, board_with, edit_json, make_run

FILTERS = "\n".join(f" ... {f:<16} V->V  test" for f in va.REQUIRED_FILTERS)
ENCODERS = " V....D libx264  H.264\n A....D aac  AAC"


class FakeFFmpeg:
    """Stands in for subprocess.run([...ffmpeg...]). Records every call."""
    def __init__(self, fail_on=None, frames=None, width=1280, fps=30, vcodec="h264",
                 audio_seconds=None, filters=FILTERS, decode_error=""):
        self.calls, self.fail_on, self.frames, self.width, self.fps = [], fail_on, frames, width, fps
        self.vcodec, self.audio_seconds, self.filters, self.decode_error = vcodec, audio_seconds, filters, decode_error

    def __call__(self, cmd, **kwargs):
        args = cmd[1:]
        self.calls.append(args)
        out = lambda stdout="", stderr="", code=0: SimpleNamespace(stdout=stdout, stderr=stderr, returncode=code)
        if "-filters" in args:
            return out(self.filters)
        if "-encoders" in args:
            return out(ENCODERS)
        if any("silencedetect" in a for a in args):            # pause detection: no pauses
            return out(stderr="")
        if any(a.startswith("ass=") for a in args):           # subtitle font check
            return out(stderr="[Parsed_ass_0 @ 0] fontselect: (Nirmala UI, 700, 0) -> NirmalaUI-Bold, 1, "
                              "NirmalaUI-Bold\n")
        if args[-1] == "-":                                   # decode pass
            if "0:v:0" in args:
                return out(stderr=f"frame= {self.frames} fps=0.0 q=-0.0 size=N/A time=00:00:51.03 "
                                  f"bitrate=N/A speed=99x\r{self.decode_error}")
            secs = self.audio_seconds
            return out(stderr=f"size=N/A time=00:00:{secs:05.2f} bitrate=N/A speed=500x\n")
        if args[-1].endswith(".mp4") and "-y" in args:        # render
            if self.fail_on and self.fail_on in args[-1]:
                return out(stderr="Error while filtering: simulated failure", code=1)
            Path(args[-1]).write_bytes(b"fake mp4 " + args[-1].encode())
            return out()
        if args[:2] == ["-hide_banner", "-i"]:                # probe
            h = self.width * 9 // 16
            return out(stderr=(
                "Input #0, mov,mp4,m4a,3gp,3g2,mj2, from 'final_video.partial.mp4':\n"
                "  Duration: 00:00:51.03, start: 0.000000, bitrate: 1100 kb/s\n"
                f"  Stream #0:0[0x1](und): Video: {self.vcodec} (High) (avc1 / 0x31637661), "
                f"yuv420p(progressive), {self.width}x{h} [SAR 1:1 DAR 16:9], 980 kb/s, {self.fps} fps, "
                f"{self.fps} tbr, 15360 tbn (default)\n"
                "  Stream #0:1[0x2](und): Audio: aac (LC) (mp4a / 0x6134706D), 48000 Hz, mono, fltp, "
                "128 kb/s (default)\n"
                "At least one output file must be specified\n"), code=1)
        raise AssertionError(f"unexpected ffmpeg call: {args}")


def digest(folder, skip=()):
    return {p.relative_to(folder).as_posix(): hashlib.sha256(p.read_bytes()).hexdigest()
            for p in sorted(Path(folder).rglob("*")) if p.is_file()
            and not any(p.relative_to(folder).as_posix().startswith(s) for s in skip)}


def synced_run(tmp, board=STORYBOARD):
    run = make_run(Path(tmp) / "run", board)
    synchronize(board, GUIDE, REQUIREMENTS, run, IDS)
    ffmpeg = Path(tmp) / "ffmpeg.exe"
    ffmpeg.write_bytes(b"")
    return run, ffmpeg


def with_ffmpeg(ffmpeg_path, fake):
    """Patch: FFMPEG_PATH points at a dummy file, subprocess.run is the fake, no network."""
    from google import genai
    boom = mock.Mock(side_effect=AssertionError("network call attempted"))
    return [mock.patch.dict("os.environ", {"FFMPEG_PATH": str(ffmpeg_path)}),
            mock.patch("dotenv.load_dotenv"), mock.patch.object(subprocess, "run", fake),
            mock.patch("requests.post", boom), mock.patch.object(genai, "Client", boom)]


def patched(patches, fn):
    for p in patches:
        p.start()
    try:
        return fn()
    finally:
        for p in reversed(patches):
            p.stop()


def py_eval(expr, **names):
    return eval(expr, {"__builtins__": {}}, names)


# ---------------- Checks ----------------

def checks():
    results = []

    def check(name, ok, detail=""):
        results.append((name, bool(ok), detail))

    # ---- Timing (pure) ----
    sync_like = {"total_duration_seconds": 51.01, "shots": [
        {"end_time_seconds": e} for e in (10.79, 22.41, 34.33, 51.01)]}
    bounds = va.boundary_frames(sync_like)
    check("frame boundaries from cumulative times, last rounded up",
          bounds == [0, 324, 672, 1030, 1531], bounds)
    check("per-shot frame counts sum to the total (no drift)",
          [b - a for a, b in zip(bounds, bounds[1:])] == [324, 348, 358, 501])
    rng = random.Random(7)
    ok = True
    for _ in range(200):
        durs = [rng.randint(4000, 21000) for _ in range(rng.randint(1, 60))]
        ends, t = [], 0
        for d in durs:
            t += d
            ends.append(t / 1000)
        b = va.boundary_frames({"total_duration_seconds": t / 1000,
                                "shots": [{"end_time_seconds": e} for e in ends]})
        ok &= all(abs(b[i + 1] - ends[i] * 30) <= 0.5 + 1e-9 for i in range(len(ends) - 1))
        ok &= b[-1] == math.ceil(t * 30 / 1000 - 1e-9) and b[-1] / 30 >= t / 1000
        ok &= all(y > x for x, y in zip(b, b[1:]))
    check("200 random storyboards (up to 60 shots): boundaries within 0.5 frame, never cut", ok)

    # ---- Camera (pure) ----
    n, iw, ih = 300, 2560, 1440
    cam_ok, detail = True, ""
    for move in va.CAMERA_MOVES:
        e = va.camera_expressions(move, n)
        for on in range(n):
            z = py_eval(e["z"], on=on)
            x = py_eval(e["x"], on=on, iw=iw, zoom=z)
            y = py_eval(e["y"], on=on, ih=ih, zoom=z)
            if not (1 - 1e-9 <= z <= va.MAX_ZOOM + 1e-9 and -1e-6 <= x <= iw - iw / z + 1e-6
                    and -1e-6 <= y <= ih - ih / z + 1e-6):
                cam_ok, detail = False, f"{move} frame {on}: z={z} x={x} y={y}"
    check("all 7 camera moves: zoom >= 1 and view inside the image (no black borders)", cam_ok, detail)
    ends = {m: [py_eval(va.camera_expressions(m, n)["z"], on=k) for k in (0, n - 1)] for m in va.CAMERA_MOVES}
    pr = va.camera_expressions("pan_right", n)
    check("zoom_in 1.00->1.15, zoom_out 1.15->1.00, static fixed",
          [round(v, 4) for v in ends["zoom_in"]] == [1.0, 1.15]
          and [round(v, 4) for v in ends["zoom_out"]] == [1.15, 1.0] and ends["static"] == [1, 1])
    check("pan_right moves left edge -> right edge linearly",
          py_eval(pr["x"], on=0, iw=iw, zoom=1.15) == 0
          and abs(py_eval(pr["x"], on=n - 1, iw=iw, zoom=1.15) - (iw - iw / 1.15)) < 1e-6)
    try:
        va.camera_expressions("orbit", n)
        check("unknown camera move rejected", False)
    except ValueError:
        check("unknown camera move rejected", True)

    # ---- QC parsers (pure) ----
    probe = parse_probe(FakeFFmpeg()(["ffmpeg", "-hide_banner", "-i", "x.mp4"]).stderr)
    check("probe parser: h264 1280x720 SAR 1:1 30 fps yuv420p + aac 48 kHz",
          probe["video"] == {"codec": "h264", "pix_fmt": "yuv420p", "width": 1280, "height": 720,
                             "sar": "1:1", "dar": "16:9", "fps": 30.0}
          and probe["audio"] == {"codec": "aac", "sample_rate": 48000} and probe["duration"] == 51.03, probe)
    dec = parse_decode("frame=  100 fps=0 time=00:00:03.33\rframe= 1531 fps=0 time=00:00:51.03 speed=9x\n"
                       "[h264 @ 0x1] error while decoding MB 3 4\n")
    check("decode parser: last frame count/time and error lines",
          dec["frames"] == 1531 and dec["time"] == 51.03 and len(dec["errors"]) == 1, dec)

    # ---- Real-format run folder ----
    with tempfile.TemporaryDirectory() as tmp:
        run, ffmpeg = synced_run(tmp)
        sources = digest(run)
        fake = FakeFFmpeg(frames=1531, audio_seconds=51.02)
        problems, sync, plan, path = patched(with_ffmpeg(ffmpeg, fake),
                                             lambda: va.assembly_problems(STORYBOARD, GUIDE, REQUIREMENTS, run))
        check("validation passes on a consistent run", problems == [], problems)
        check("plan: storyboard order, frames from measured audio",
              [s["shot_id"] for s in plan["shots"]] == IDS
              and [s["frames"] for s in plan["shots"]] == [324, 348, 358, 501]
              and plan["total_frames"] == 1531 and plan["narration_seconds"] == 51.01)
        tr = [s["transition_applied"] for s in plan["shots"]]
        check("transitions: cut / crossfade->xfade fade / final shot ignored",
              tr == ["cut", "fade", "cut", "ignored (final shot)"] and plan["shots"][3]["transition"] == "crossfade", tr)
        check("crossfade: outgoing clip +15 frames, offset on the Pipeline 9 boundary (22.4 s)",
              [s["render_frames"] for s in plan["shots"]] == [324, 363, 358, 501]
              and [j["offset_seconds"] for j in plan["joins"]] == [10.8, 22.4, 34.333333]
              and [j["type"] for j in plan["joins"]] == ["cut", "fade", "cut"])
        # Video length after joins = total frames (xfade overlap fully compensated)
        length = plan["shots"][0]["render_frames"]
        for j, nxt in zip(plan["joins"], plan["shots"][1:]):
            length = (round(j["offset_seconds"] * 30) if j["type"] != "cut" else length) + nxt["render_frames"]
        check("joined timeline length = total frames = narration rounded up (no drift)",
              length == plan["total_frames"] and 0 <= plan["video_seconds"] - 51.01 <= 1 / 30, length)
        check("crop: centre 16:9 of 1376x768 = 1365x767", plan["shots"][0]["crop"] == [1365, 767])

        clip = va.clip_command(plan["shots"][1], run / "images/SHOT_002.png", Path("c.mp4"))
        vf = clip[clip.index("-vf") + 1]
        check("clip command: loop image, crop, 2x upscale, zoompan 1280x720@30, frames, no audio",
              "crop=1365:767:5:0" in vf and "scale=2560:1440:flags=lanczos:out_range=tv" in vf
              and "zoompan=" in vf
              and "s=1280x720:fps=30" in vf and clip[clip.index("-frames:v") + 1] == "363"
              and "-an" in clip and "-loop" in clip, vf)
        wavs = [run / f"audio/{i}.wav" for i in IDS]
        final = va.final_command(plan, [Path(f"{i}.mp4") for i in IDS], wavs, Path("out.mp4"))
        graph = final[final.index("-filter_complex") + 1]
        check("final command: xfade at 22.4 s, concat cuts, narration concat + apad, H.264/AAC/faststart",
              "xfade=transition=fade:duration=0.5:offset=22.4" in graph and graph.count("concat=n=2") == 2
              and "concat=n=4:v=0:a=1" in graph and "apad=whole_dur=51.033333" in graph
              and all(final[final.index("-c:v") + 1] == "libx264" for _ in [0])
              and final[final.index("-c:a") + 1] == "aac" and "+faststart" in final
              and final[final.index("-frames:v") + 1] == "1531", graph)
        check("every clip is put on one timebase before concat/xfade (settb=AVTB)",
              all(f"[{i}:v]fps=30,format=yuv420p,setsar=1,settb=AVTB[v{i}]" in graph for i in range(4)))
        check("WAV files are inputs only (never an output)",
              final[-1] == "out.mp4" and all(final[final.index(str(w)) - 1] == "-i" for w in wavs))

        # ---- Full assemble with fake FFmpeg ----
        (run / va.FINAL_NAME).write_bytes(b"previous accepted video")
        report = patched(with_ffmpeg(ffmpeg, fake),
                         lambda: va.assemble_video(STORYBOARD, GUIDE, REQUIREMENTS, run))
        check("assembly: QC passed, final video + clips + report published",
              report["passed"] and (run / va.FINAL_NAME).read_bytes().startswith(b"fake mp4")
              and all((run / "clips" / f"{i}.mp4").is_file() for i in IDS)
              and json.loads((run / va.QC_REPORT).read_text(encoding="utf-8"))["passed"],
              [c for c in report["checks"] if not c["passed"]])
        check("assembly: work folder removed, log written",
              not (run / va.WORK_DIR).exists() and (run / va.LOG_NAME).is_file())
        check("assembly: 4 clip renders + 1 final encode + QC probe/decodes only",
              sum(1 for a in fake.calls if a[-1].endswith(".mp4") and "-y" in a) == 5)
        check("source images, audio and manifests unchanged",
              {k: v for k, v in digest(run).items() if k in sources} == sources)
        check("QC report lists manual-review items", len(report["manual_review"]) >= 5)

        # ---- Failures keep the previous final video ----
        accepted = (run / va.FINAL_NAME).read_bytes()
        for label, bad in (("FFmpeg failure in a clip", FakeFFmpeg(fail_on="SHOT_003", frames=1531, audio_seconds=51.02)),
                           ("FFmpeg failure in the final encode", FakeFFmpeg(fail_on="partial", frames=1531, audio_seconds=51.02)),
                           ("QC: wrong resolution", FakeFFmpeg(frames=1531, audio_seconds=51.02, width=1920)),
                           ("QC: wrong codec", FakeFFmpeg(frames=1531, audio_seconds=51.02, vcodec="mpeg4")),
                           ("QC: wrong frame rate", FakeFFmpeg(frames=1531, audio_seconds=51.02, fps=25)),
                           ("QC: missing frames", FakeFFmpeg(frames=1400, audio_seconds=51.02)),
                           ("QC: narration cut off", FakeFFmpeg(frames=1531, audio_seconds=48.0)),
                           ("QC: decode errors", FakeFFmpeg(frames=1531, audio_seconds=51.02,
                                                           decode_error="[h264] error while decoding"))):
            try:
                patched(with_ffmpeg(ffmpeg, bad), lambda: va.assemble_video(STORYBOARD, GUIDE, REQUIREMENTS, run))
                check(f"{label}: stops", False)
            except va.AssemblyError:
                check(f"{label}: stops, previous final video kept, no partial/work files",
                      (run / va.FINAL_NAME).read_bytes() == accepted and not (run / va.WORK_DIR).exists()
                      and not list(run.rglob("*.partial.mp4")))

    # ---- Validation failures (nothing rendered) ----
    def invalid(name, change, expect, board=STORYBOARD, fake=None, env=None):
        with tempfile.TemporaryDirectory() as tmp:
            run, ffmpeg = synced_run(tmp)
            change(run)
            fake = fake or FakeFFmpeg(frames=1531, audio_seconds=51.02)
            patches = with_ffmpeg(env if env is not None else ffmpeg, fake)
            try:
                patched(patches, lambda: va.assemble_video(board, GUIDE, REQUIREMENTS, run))
                check(f"stops on {name}", False)
            except va.AssemblyError as error:
                rendered = any(a[-1].endswith(".mp4") and "-y" in a for a in fake.calls)
                check(f"stops on {name} before rendering", expect in str(error) and not rendered
                      and not (run / va.FINAL_NAME).exists(), str(error)[:200])

    invalid("missing sync manifest", lambda r: (r / "sync_manifest.json").unlink(), "missing")
    invalid("corrupt sync manifest", lambda r: (r / "sync_manifest.json").write_text("{", encoding="utf-8"), "not valid JSON")
    invalid("storyboard hash mismatch (different storyboard)", lambda r: None, "storyboard_hash",
            board=board_with(lambda d: d["shots"][8].update(visual_description="changed")))
    invalid("stale/edited sync manifest",
            lambda r: edit_json(r / "sync_manifest.json", lambda d: d["shots"][1].update(camera_move="static")), "stale")
    invalid("missing image", lambda r: (r / "images/SHOT_002.png").unlink(), "SHOT_002")
    invalid("missing audio", lambda r: (r / "audio/SHOT_004.wav").unlink(), "SHOT_004")
    invalid("invalid camera move in sync manifest",
            lambda r: edit_json(r / "sync_manifest.json", lambda d: d["shots"][0].update(camera_move="orbit")), "orbit")
    invalid("broken sync timing", lambda r: edit_json(r / "sync_manifest.json",
                                                      lambda d: d["shots"][2].update(start_time_seconds=30.0)), "sync manifest")
    invalid("FFmpeg not found", lambda r: None, "FFMPEG_PATH", env=Path("C:/nowhere/ffmpeg.exe"))
    invalid("FFmpeg without xfade/zoompan", lambda r: None, "lacks",
            fake=FakeFFmpeg(filters=" ... crop  V->V  x\n ... scale  V->V  x"))
    with tempfile.TemporaryDirectory() as tmp:
        run, ffmpeg = synced_run(tmp)
        low = mock.patch("shutil.disk_usage", return_value=SimpleNamespace(free=10_000_000))
        problems = patched(with_ffmpeg(ffmpeg, FakeFFmpeg()) + [low],
                           lambda: va.assembly_problems(STORYBOARD, GUIDE, REQUIREMENTS, run)[0])
        check("low disk space reported", any("disk space" in p for p in problems), problems)
        plan = va.plan_assembly(json.loads((run / "sync_manifest.json").read_text(encoding="utf-8")),
                                run, transition_seconds=12.0)
        check("transition longer than a shot is rejected", any("not shorter" in p for p in plan["problems"]))
        dry = patched(with_ffmpeg(ffmpeg, FakeFFmpeg()), lambda: va.dry_run(STORYBOARD, GUIDE, REQUIREMENTS, run))
        check("dry run: plan + 5 commands, renders nothing",
              not dry["problems"] and len(dry["commands"]) == 5 and not (run / va.WORK_DIR).exists()
              and not (run / va.FINAL_NAME).exists())

    main_text = (Path(__file__).parent.parent / "main.py").read_text(encoding="utf-8")
    check("main.py: Step 10 present and off by default",
          "ASSEMBLE_VIDEO = False" in main_text and "assemble_video(" in main_text)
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
