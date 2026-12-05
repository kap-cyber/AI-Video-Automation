"""Offline tests for M3-C: Pipeline 10 rendering of approved stock clips (real local FFmpeg).

A temporary project holds a real P7/P8/P9 run (frozen fake generators, short shots),
M2 jobs made with the frozen M2 functions (fake search, fake HTTP serving MP4s made
locally with FFmpeg, with a loud sine audio track) and a real S5 library. Every
stock render is compared with the image-only render of the same run. Any real
network call fails the test. Run from the project root:
    python -m tests.test_video_assembly_stock_offline
"""

import hashlib
import json
import subprocess
import sys
import tempfile
from datetime import datetime, timezone
from pathlib import Path
from unittest import mock

import requests

from pipelines import stock_video_downloader as dl
from pipelines import stock_video_review as rv
from pipelines import stock_video_selector as sel
from pipelines import video_assembly as va
from pipelines.shot_synchronization import synchronize
from tests.test_image_generation_offline import GUIDE, REQUIREMENTS
from tests.test_shot_synchronization_offline import IDS, board_with, make_run
from tests.test_stock_video_integration_offline import QUERIES, TAGS
from tests.test_stock_video_review_offline import RouteGet
from tests.test_stock_video_selection_job_offline import FakeSearch, hit

NOW = datetime(2026, 12, 4, 12, 0, 0, tzinfo=timezone.utc)
# Measured narration. SHOT_002 crossfades (+0.5 s): needs 3.3 s. SHOT_004 is last (no fade).
DURATIONS = [3.0, 2.8, 3.5, 2.0]
# clip id -> (shot, width, height, seconds, fps, pattern)
CLIPS = {101: ("SHOT_001", 1920, 1080, 8, 25, "testsrc"),     # long, 1080p, 25 fps -> trim, scale, 30 fps
         201: ("SHOT_002", 1280, 720, 3, 30, "testsrc"),      # 0.3 s short -> hold last frame (moving source)
         301: ("SHOT_003", 1280, 720, 2, 30, "rgbtestsrc"),   # 1.5 s short -> generated image
         302: ("SHOT_003", 1280, 720, 5, 24, "testsrc2"),     # long enough, 24 fps
         401: ("SHOT_004", 1280, 720, 4, 25, "smptehdbars")}  # trim, 25 fps


def run_tool(args, binary=False):
    out = subprocess.run(args, capture_output=True, timeout=600, stdin=subprocess.DEVNULL)
    return out.stdout if binary else out.stdout.decode("utf-8", "replace") + out.stderr.decode("utf-8", "replace")


def make_clip(path: Path, ffmpeg: str, w, h, secs, fps, pattern) -> bytes:
    subprocess.run([ffmpeg, "-v", "error", "-y", "-f", "lavfi", "-i", f"{pattern}=size={w}x{h}:rate={fps}:duration={secs}",
                    "-f", "lavfi", "-i", f"sine=frequency=1000:duration={secs}", "-shortest",
                    "-c:v", "libx264", "-preset", "ultrafast", "-pix_fmt", "yuv420p", "-c:a", "aac", str(path)],
                   check=True, capture_output=True, stdin=subprocess.DEVNULL)
    return path.read_bytes()


def real_images(run: Path, ffmpeg: str):
    """The frozen P7 fake generator writes header-only PNGs (enough for P7/P9 checks, not
    decodable). Real renders need pictures: replace each with a decodable PNG of the same
    1376x768 size, made locally. P7/P9 manifests stay valid (no image hashes are stored)."""
    for i, img in enumerate(sorted((run / "images").glob("SHOT_*.png"))):
        subprocess.run([ffmpeg, "-v", "error", "-y", "-f", "lavfi", "-i",
                        f"{('mandelbrot', 'life', 'cellauto', 'gradients')[i % 4]}=size=1376x768",
                        "-frames:v", "1", str(img)], check=True, capture_output=True, stdin=subprocess.DEVNULL)


def checks():
    results = []

    def check(name, ok, detail=""):
        results.append((name, bool(ok), detail))

    ffmpeg, ffprobe = dl.find_tools()

    def audio_pcm(video: Path) -> str:
        return hashlib.sha256(run_tool([ffmpeg, "-v", "error", "-i", str(video), "-map", "0:a:0", "-f", "s16le",
                                        "-ac", "1", "-ar", "48000", "-"], binary=True)).hexdigest()

    def frame_md5s(video: Path) -> list[str]:
        text = run_tool([ffmpeg, "-v", "error", "-i", str(video), "-map", "0:v:0", "-f", "framemd5", "-"])
        return [line.split(",")[-1].strip() for line in text.splitlines() if line and not line.startswith("#")]

    def gray_frames(video: Path, w=160, h=90) -> list[bytes]:
        data = run_tool([ffmpeg, "-v", "error", "-i", str(video), "-map", "0:v:0", "-vf", f"scale={w}:{h}",
                         "-pix_fmt", "gray", "-f", "rawvideo", "-"], binary=True)
        return [data[i:i + w * h] for i in range(0, len(data), w * h)]

    def diff(a: bytes, b: bytes) -> float:
        return sum(abs(x - y) for x, y in zip(a, b)) / len(a)

    def probe(video: Path) -> dict:
        data = json.loads(run_tool([ffprobe, "-v", "error", "-show_streams", "-count_frames", "-of", "json",
                                    str(video)], binary=True))
        v = next(s for s in data["streams"] if s["codec_type"] == "video")
        return {"frames": int(v["nb_read_frames"]), "size": (v["width"], v["height"]), "fps": v["r_frame_rate"],
                "audio": any(s["codec_type"] == "audio" for s in data["streams"])}

    no_net = mock.Mock(side_effect=AssertionError("real network call attempted"))
    with tempfile.TemporaryDirectory() as tmp, mock.patch.object(requests.Session, "request", no_net):
        root = Path(tmp).resolve() / "project"
        out = root / "output"
        run = out / "run-20261204-120000"
        run.mkdir(parents=True)
        board = board_with(lambda d: [s.update(estimated_duration_seconds=1.0) for s in d["shots"]])
        make_run(run, board, IDS, DURATIONS)
        real_images(run, ffmpeg)
        (run / "06_storyboard.json").write_text(json.dumps(board.model_dump(mode="json"), ensure_ascii=False, indent=2),
                                                encoding="utf-8")
        synchronize(board, GUIDE, REQUIREMENTS, run, IDS)
        raw = json.loads((run / "06_storyboard.json").read_text(encoding="utf-8"))
        media = Path(tmp) / "media"
        media.mkdir()
        routes, hits = {}, {q: [] for q in QUERIES.values()}
        for cid, (sid, w, h, secs, fps, pattern) in CLIPS.items():
            h_ = hit(cid, TAGS[sid], w=w, h=h, duration=secs)
            h_["videos"].pop("medium", None)                     # serve exactly this size
            hits[QUERIES[sid]].append(h_)
            routes[f"https://cdn.pixabay.com/video/{cid}_large.mp4"] = make_clip(media / f"{cid}.mp4", ffmpeg,
                                                                                 w, h, secs, fps, pattern)

        def new_job(approve, reject=()):
            doc = sel.select_for_shots([s for s in raw["shots"] if s["shot_id"] in IDS], overrides=QUERIES,
                                       storyboard_path=f"output/{run.name}/06_storyboard.json", output_root=out,
                                       search=FakeSearch(hits=hits), now=NOW)
            job = Path(doc["job_dir"])
            for ref in reject:
                rv.decide(job, ref, "rejected", project_root=root)
            for ref in approve:
                rv.decide(job, ref, "approved", project_root=root)
            with mock.patch.object(dl.requests, "get", RouteGet(routes)):
                rv.download_approved(job, project_root=root)
            return job

        outputs = {}

        def render(label, job=None, effects=False, patch_ffmpeg=None):
            """assemble_video into the run; copies the published files aside under `label`."""
            for name in ("visual_assets.json",):
                (run / name).unlink(missing_ok=True)
            for old in run.glob("visual_assets-*.json"):
                old.unlink()
            ctx = mock.patch.object(va, "run_ffmpeg", patch_ffmpeg) if patch_ffmpeg else mock.MagicMock()
            with ctx:
                report = va.assemble_video(board, GUIDE, REQUIREMENTS, run, environment_effects=effects,
                                           stock_selection=job)
            keep = Path(tmp) / "renders" / label
            keep.mkdir(parents=True)
            for name in ("final_video.mp4", "subtitles.json", "qc_report.json", "visual_assets.json"):
                if (run / name).exists():
                    (keep / name).write_bytes((run / name).read_bytes())
            for clip in (run / "clips").glob("*.mp4"):
                (keep / clip.name).write_bytes(clip.read_bytes())
            outputs[label] = keep
            return report

        with mock.patch.object(rv, "PROJECT_ROOT", root):
            # ---------------- baseline: image-only ----------------
            plan0 = va.dry_run(board, GUIDE, REQUIREMENTS, run)
            r0 = render("image_only")
            base = outputs["image_only"]
            check("image-only baseline renders and passes QC", r0["passed"] and "stock_video" not in r0)
            check("feature off: no visual_assets.json, no stock block in the QC report",
                  not (base / "visual_assets.json").exists() and "stock_video" not in r0)

            # ---------------- mixed: stock + images ----------------
            job1 = new_job(["SHOT_001:101", "SHOT_002:201", "SHOT_003:301", "SHOT_004:401"])
            dry = va.dry_run(board, GUIDE, REQUIREMENTS, run, stock_selection=job1)
            shots = {s["shot_id"]: s for s in dry["plan"]["shots"]}
            cmds = dict(zip(IDS, dry["commands"]))
            check("dry run: SHOT_001/002/004 use stock_clip_command, SHOT_003 (1.5 s short) its image",
                  [shots[i].get("visual") for i in IDS] == ["stock_video", "stock_video", None, "stock_video"]
                  and "-loop" in cmds["SHOT_003"] and "-ss" in cmds["SHOT_001"], [shots[i].get("visual") for i in IDS])
            vf1 = cmds["SHOT_001"][cmds["SHOT_001"].index("-vf") + 1]
            check("stock command: starts at 0 s, video stream only, -an, scale-to-cover + crop 1280x720, fps=30, "
                  "exact -frames:v",
                  cmds["SHOT_001"][cmds["SHOT_001"].index("-ss") + 1] == "0" and "0:v:0" in cmds["SHOT_001"]
                  and "-an" in cmds["SHOT_001"] and "force_original_aspect_ratio=increase" in vf1
                  and "crop=1280:720" in vf1 and "fps=30" in vf1
                  and cmds["SHOT_001"][cmds["SHOT_001"].index("-frames:v") + 1] == str(shots["SHOT_001"]["render_frames"]),
                  cmds["SHOT_001"])
            vf2 = cmds["SHOT_002"][cmds["SHOT_002"].index("-vf") + 1]
            check("short clip: tpad holds the last frame for the planned 0.3 s (+0.1 s margin cut by -frames:v)",
                  "tpad=stop_mode=clone:stop_duration=0.4" in vf2 and "loop" not in vf2 and "setpts" not in vf2, vf2)
            check("no looping or slow-down in any stock command",
                  all("loop" not in " ".join(c) and "setpts" not in " ".join(c) for i, c in cmds.items()
                      if shots[i].get("visual") == "stock_video"))
            check("final join/encode command identical to the image-only plan's (same inputs, offsets, subtitles)",
                  dry["commands"][-1] == plan0["commands"][-1])

            r1 = render("mixed", job1)
            mixed = outputs["mixed"]
            check("mixed render passes all QC checks", r1["passed"], [c for c in r1["checks"] if not c["passed"]])
            m = {i: probe(mixed / f"{i}.mp4") for i in IDS}
            check("every clip has exactly the frame count P10 planned (stock and image)",
                  all(m[i]["frames"] == shots[i]["render_frames"] for i in IDS),
                  {i: (m[i]["frames"], shots[i]["render_frames"]) for i in IDS})
            check("stock clips: 1280x720, 30 fps (25 fps / 1080p sources converted), no audio stream",
                  all(m[i]["size"] == (1280, 720) and m[i]["fps"] == "30/1" and not m[i]["audio"] for i in IDS), m)
            check("final video: decoded frames = planned total (QC)",
                  r1["measured"]["decoded_frames"] == plan0["plan"]["total_frames"])
            check("stock audio removed: final audio samples identical to the image-only render",
                  audio_pcm(mixed / "final_video.mp4") == audio_pcm(base / "final_video.mp4"))
            check("narration sync unchanged: joins/offsets and total frames identical to image-only",
                  r1["plan"]["joins"] == r0["plan"]["joins"] and r1["plan"]["total_frames"] == r0["plan"]["total_frames"])
            check("subtitles identical to the image-only render (same captions and times, burned in)",
                  (mixed / "subtitles.json").read_bytes() == (base / "subtitles.json").read_bytes()
                  and r1["subtitles"]["burned_in"])
            check("stock shots really show the stock footage (clip differs from the image clip)",
                  frame_md5s(mixed / "SHOT_001.mp4")[:5] != frame_md5s(base / "SHOT_001.mp4")[:5])
            check("image shot (SHOT_003, planned fallback) identical to the image-only clip",
                  frame_md5s(mixed / "SHOT_003.mp4") == frame_md5s(base / "SHOT_003.mp4"))
            g = gray_frames(mixed / "SHOT_002.mp4")
            held = shots["SHOT_002"]["render_frames"] - 90           # 3 s source at 30 fps = 90 frames
            last = g[89]                                             # last real source frame
            hold_diff = max(diff(last, f) for f in g[90:])
            motion = diff(g[59], last)
            check("held last frame: frames 91-99 repeat source frame 90 (0.3 s); the footage moves before it "
                  "(lossy encode, so compared by picture difference)",
                  held == 9 and len(g) == 99 and hold_diff < 1.0 and motion > 3 * max(hold_diff, 0.5),
                  {"held": held, "frames": len(g), "max diff in hold": round(hold_diff, 3), "motion 1 s before": round(motion, 3)})
            va_doc = json.loads((mixed / "visual_assets.json").read_text(encoding="utf-8"))
            vs = {s["shot_id"]: s for s in va_doc["shots"]}
            check("visual_assets.json: planned vs rendered per shot, render complete",
                  va_doc["render_status"] == "rendered"
                  and [(vs[i]["planned"]["visual"], vs[i]["rendered"]["visual"]) for i in IDS]
                  == [("stock_video", "stock_video"), ("stock_video", "stock_video"),
                      ("generated_image", "generated_image"), ("stock_video", "stock_video")], va_doc["summary"])
            check("visual_assets.json: SHOT_003 fallback reason too_short (clip 301); stock shots carry key, "
                  "Pixabay ID, page and contributor",
                  vs["SHOT_003"]["planned"]["fallback"]["code"] == "too_short"
                  and vs["SHOT_003"]["planned"]["fallback"]["pixabay_id"] == 301
                  and vs["SHOT_001"]["stock"]["library_key"] == "pixabay:101:1920x1080"
                  and vs["SHOT_001"]["stock"]["pixabay_id"] == 101 and vs["SHOT_001"]["stock"]["contributor"] == "maker"
                  and vs["SHOT_001"]["stock"]["page_url"] == "https://pixabay.com/videos/x-101/")
            sv = r1["stock_video"]
            check("QC report: stock block (job, per-shot planned/rendered/credits), stock pre-checks, extra manual review",
                  sv["shots"]["SHOT_001"]["rendered"] == "stock_video" and sv["shots"]["SHOT_003"]["fallback"] == "too_short"
                  and any(c["check"].startswith("stock video:") for c in r1["checks"])
                  and va.STOCK_MANUAL_REVIEW[0] in r1["manual_review"], sv)
            check("never another shot's clip: each stock shot uses the clip approved for it",
                  {i: vs[i]["stock"]["pixabay_id"] for i in IDS if vs[i]["stock"]} ==
                  {"SHOT_001": 101, "SHOT_002": 201, "SHOT_004": 401})

            # ---------------- stock-only ----------------
            job2 = new_job(["SHOT_001:101", "SHOT_002:201", "SHOT_003:302", "SHOT_004:401"])
            r2 = render("stock_only", job2)
            s2 = outputs["stock_only"]
            va2 = json.loads((s2 / "visual_assets.json").read_text(encoding="utf-8"))
            check("stock-only render: all 4 shots stock, QC passes",
                  r2["passed"] and va2["summary"]["rendered"]["stock_video"] == 4, va2["summary"])
            check("stock-only: 24 fps source converted; frame counts exact; audio identical to image-only",
                  probe(s2 / "SHOT_003.mp4")["frames"] == shots["SHOT_003"]["render_frames"]
                  and probe(s2 / "SHOT_003.mp4")["fps"] == "30/1"
                  and audio_pcm(s2 / "final_video.mp4") == audio_pcm(base / "final_video.mp4"))

            # ---------------- image-only via the stock path (nothing approved) ----------------
            job3 = new_job([], reject=["SHOT_001:101"])
            dry3 = va.dry_run(board, GUIDE, REQUIREMENTS, run, stock_selection=job3)
            check("stock enabled but nothing approved: every command identical to the image-only plan",
                  dry3["commands"] == plan0["commands"])
            r3 = render("nothing_approved", job3)
            check("stock enabled, nothing approved: video frames and audio identical to the image-only render",
                  frame_md5s(outputs["nothing_approved"] / "final_video.mp4") == frame_md5s(base / "final_video.mp4")
                  and audio_pcm(outputs["nothing_approved"] / "final_video.mp4") == audio_pcm(base / "final_video.mp4")
                  and r3["passed"])
            check("... and no stock manual-review lines when no shot used stock",
                  not any(line in r3["manual_review"] for line in va.STOCK_MANUAL_REVIEW))

            # ---------------- FFmpeg failure on a stock clip -> same shot's image ----------------
            real = va.run_ffmpeg

            def fail_stock_401(ffm, args, timeout=va.FFMPEG_TIMEOUT_SECONDS):
                if "-ss" in args and any("401_" in a for a in args):
                    return subprocess.CompletedProcess(args, 1, "", "Error: simulated decoder failure")
                return real(ffm, args, timeout)
            r4 = render("stock_fail", job1, patch_ffmpeg=fail_stock_401)
            va4 = {s["shot_id"]: s for s in json.loads((outputs["stock_fail"] / "visual_assets.json")
                                                       .read_text(encoding="utf-8"))["shots"]}
            check("stock render failure: SHOT_004 re-rendered from its own image, QC passes, others stay stock",
                  r4["passed"] and va4["SHOT_004"]["rendered"]["visual"] == "generated_image"
                  and va4["SHOT_004"]["rendered"]["fallback"]["code"] == "render_failed"
                  and va4["SHOT_004"]["planned"]["visual"] == "stock_video"
                  and va4["SHOT_001"]["rendered"]["visual"] == "stock_video", va4["SHOT_004"])
            check("... the fallback clip equals the image-only clip, and the failure is in the report and log",
                  frame_md5s(outputs["stock_fail"] / "SHOT_004.mp4") == frame_md5s(base / "SHOT_004.mp4")
                  and r4["stock_video"]["fallbacks"][0]["shot_id"] == "SHOT_004"
                  and "simulated decoder failure" in (run / "assembly_log.txt").read_text(encoding="utf-8"))

            before = hashlib.sha256((run / "final_video.mp4").read_bytes()).hexdigest()

            def fail_both(ffm, args, timeout=va.FFMPEG_TIMEOUT_SECONDS):
                if any("401_" in a for a in args) or any("SHOT_004." in a for a in args):
                    return subprocess.CompletedProcess(args, 1, "", "Error: simulated failure")
                return real(ffm, args, timeout)
            try:
                with mock.patch.object(va, "run_ffmpeg", fail_both):
                    va.assemble_video(board, GUIDE, REQUIREMENTS, run, stock_selection=job1)
                both = "no error"
            except va.AssemblyError as exc:
                both = str(exc)
            check("stock clip AND image both fail -> clear error, nothing published",
                  "both failed to render" in both
                  and hashlib.sha256((run / "final_video.mp4").read_bytes()).hexdigest() == before, both)

            # ---------------- invalid assets / jobs ----------------
            lib_clip = root / "assets/stock_videos/pixabay/101_1920x1080.mp4"
            good = lib_clip.read_bytes()
            lib_clip.write_bytes(good[:-1] + bytes([good[-1] ^ 1]))
            dry5 = va.dry_run(board, GUIDE, REQUIREMENTS, run, stock_selection=job1)
            lib_clip.write_bytes(good)
            check("SHA-256 mismatch: SHOT_001 planned on its image (command identical to image-only), others stock",
                  dry5["commands"][0] == plan0["commands"][0] and dry5["plan"]["shots"][1].get("visual") == "stock_video"
                  and dry5["plan"]["visual_assets"]["shots"][0]["planned"]["fallback"]["code"] == "sha256_mismatch")
            nodl = Path(sel.select_for_shots([s for s in raw["shots"] if s["shot_id"] in IDS], overrides=QUERIES,
                                             storyboard_path=f"output/{run.name}/06_storyboard.json", output_root=out,
                                             search=FakeSearch(hits=hits), now=NOW)["job_dir"])
            try:
                va.assemble_video(board, GUIDE, REQUIREMENTS, run, stock_selection=nodl)
                err = "no error"
            except va.AssemblyError as exc:
                err = str(exc)
            check("job without selection.json -> AssemblyError before rendering, video untouched",
                  "stock video:" in err and "selection.json" in err
                  and hashlib.sha256((run / "final_video.mp4").read_bytes()).hexdigest() == before, err)
            sel_path = job1 / "selection.json"
            keep = sel_path.read_bytes()
            d = json.loads(keep)
            d["shots"][0]["pixabay_id"] = 201                     # SHOT_002's clip for SHOT_001
            sel_path.write_text(json.dumps(d), encoding="utf-8")
            dry6 = va.dry_run(board, GUIDE, REQUIREMENTS, run, stock_selection=job1)
            try:
                va.assemble_video(board, GUIDE, REQUIREMENTS, run, stock_selection=job1)
                err6 = "no error"
            except va.AssemblyError as exc:
                err6 = str(exc)
            sel_path.write_bytes(keep)
            check("selection pointing SHOT_001 at another shot's clip -> refused before rendering, no stock planned, "
                  "video untouched",
                  any("never substituted" in p for p in dry6["problems"]) and "never substituted" in err6
                  and not any(s.get("visual") == "stock_video" for s in dry6["plan"]["shots"])
                  and hashlib.sha256((run / "final_video.mp4").read_bytes()).hexdigest() == before, err6)
            img = next((run / "images").glob("SHOT_002.*"))
            keep_img = img.read_bytes()
            img.write_bytes(b"broken")
            dry7 = va.dry_run(board, GUIDE, REQUIREMENTS, run, stock_selection=job1)
            img.write_bytes(keep_img)
            check("invalid generated image -> P10 stops (P9 check), even when the shot has a stock clip",
                  dry7["problems"] and dry7["commands"] == [], dry7["problems"][:2])

            # ---------------- Phase 2A compatibility ----------------
            plan_fx = {"version": 1, "note": "test", "shots": {
                "SHOT_001": [{"type": "fog", "intensity": "light", "seed": 1}],
                "SHOT_003": [{"type": "dust", "intensity": "light", "seed": 2}]}}
            (run / "effects_plan.json").write_text(json.dumps(plan_fx), encoding="utf-8")
            dfx = va.dry_run(board, GUIDE, REQUIREMENTS, run, environment_effects=True, stock_selection=job1)
            fx = dict(zip(IDS, dfx["commands"]))
            check("effects: stock SHOT_001 gets none (D3, kept for an image fallback); image SHOT_003 keeps its dust",
                  "-filter_complex" not in fx["SHOT_001"] and "-filter_complex" in fx["SHOT_003"]
                  and dfx["plan"]["shots"][0].get("image_effects") and not dfx["plan"]["shots"][0].get("effects"))
            r8 = render("effects", job1, effects=True)
            check("effects render passes QC; report lists effects only on the image shot",
                  r8["passed"] and r8["environment_effects"]["shots"] == {"SHOT_003": ["dust"]},
                  r8["environment_effects"])
            plain_fx = va.dry_run(board, GUIDE, REQUIREMENTS, run, environment_effects=True)
            check("image-only with effects: commands unchanged by the M3 code (SHOT_001 still gets fog)",
                  "-filter_complex" in plain_fx["commands"][0])
            (run / "effects_plan.json").unlink()

            # ---------------- manifest preservation ----------------
            render("again_1", job1)
            render_again = va.assemble_video(board, GUIDE, REQUIREMENTS, run, stock_selection=job1)
            check("a re-render keeps the earlier visual_assets.json as visual_assets-<time>.json",
                  render_again["passed"] and len(list(run.glob("visual_assets-*.json"))) == 1)
            text = (run / "visual_assets.json").read_text(encoding="utf-8")
            check("visual_assets.json has only relative paths and no URL query strings",
                  str(root) not in text and str(root).replace("\\", "/") not in text and "?" not in text)
            check("M2 job files never modified by P10",
                  all((job1 / n).exists() for n in ("candidates.json", "approvals.json", "selection.json"))
                  and not list(job1.glob("selection-*.json")))
        check("no real network call was attempted", no_net.call_count == 0)
    return results


def main():
    results = checks()
    for name, ok, detail in results:
        print(f"  [{'PASS' if ok else 'FAIL'}] {name}" + ("" if ok or detail in ("", None) else f"\n         {detail}"))
    passed = sum(ok for _, ok, _ in results)
    print(f"{passed}/{len(results)} checks passed")
    sys.exit(0 if passed == len(results) else 1)


if __name__ == "__main__":
    main()
