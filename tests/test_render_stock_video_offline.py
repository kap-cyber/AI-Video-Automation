"""Offline tests for M3-D: tools/render_stock_video.py and the main.py stock setting.

A temporary project holds a completed image-only run (frozen fake P7/P8 generators,
decodable test images, real P9 + local FFmpeg P10 render), M2 jobs made with the frozen
M2 functions (fake search, fake HTTP serving local MP4s) and a real S5 library.
Image/TTS generators and the network are replaced by mocks that fail the test if used.
Run from the project root:
    python -m tests.test_render_stock_video_offline
"""

import ast
import contextlib
import hashlib
import io
import json
import os
import shutil
import subprocess
import sys
import tempfile
from datetime import datetime, timezone
from pathlib import Path
from unittest import mock

import requests

from pipelines import audio_generation, image_generation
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
from tests.test_video_assembly_stock_offline import make_clip, real_images
from tools import render_stock_video as tool

ROOT = Path(__file__).resolve().parents[1]
NOW = datetime(2026, 12, 4, 15, 0, 0, tzinfo=timezone.utc)
DURATIONS = [3.0, 2.8, 3.5, 2.0]
CLIPS = {101: ("SHOT_001", 1920, 1080, 8, 25, "testsrc"), 401: ("SHOT_004", 1280, 720, 4, 25, "smptehdbars")}


def sha(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


def tree(folder: Path) -> dict:
    return {p.relative_to(folder).as_posix(): sha(p) for p in sorted(folder.rglob("*")) if p.is_file()}


def checks():
    results = []

    def check(name, ok, detail=""):
        results.append((name, bool(ok), detail))

    ffmpeg, _ = dl.find_tools()
    no_net = mock.Mock(side_effect=AssertionError("real network call attempted"))
    paid = {name: mock.Mock(side_effect=AssertionError(f"{name} called")) for name in
            ("generate_images", "image_generator", "generate_audio", "tts_generator")}
    with tempfile.TemporaryDirectory() as tmp:
        root = Path(tmp).resolve() / "project"
        out = root / "output"
        run = out / "run-20261204-150000"
        run.mkdir(parents=True)
        board = board_with(lambda d: [s.update(estimated_duration_seconds=1.0) for s in d["shots"]])
        # The completed image-only run is built with the frozen fake P7/P8 test helpers, before
        # the guards below go on; from then on any generation or network call fails the test.
        report = build_run(run, board, ffmpeg)
        check("fixture: completed image-only run (P10 QC passed, effects off)", report["passed"])
        raw = json.loads((run / "06_storyboard.json").read_text(encoding="utf-8"))
        media = Path(tmp) / "media"
        media.mkdir()
        routes, hits = {}, {q: [] for q in QUERIES.values()}
        for cid, (sid, w, h, secs, fps, pattern) in CLIPS.items():
            h_ = hit(cid, TAGS[sid], w=w, h=h, duration=secs)
            h_["videos"].pop("medium", None)
            hits[QUERIES[sid]].append(h_)
            routes[f"https://cdn.pixabay.com/video/{cid}_large.mp4"] = make_clip(media / f"{cid}.mp4", ffmpeg,
                                                                                 w, h, secs, fps, pattern)

        def new_job(story_run: Path, approve, download=True):
            doc = sel.select_for_shots([s for s in raw["shots"] if s["shot_id"] in IDS], overrides=QUERIES,
                                       storyboard_path=f"output/{story_run.name}/06_storyboard.json",
                                       output_root=out, search=FakeSearch(hits=hits), now=NOW)
            job = Path(doc["job_dir"])
            for ref in approve:
                rv.decide(job, ref, "approved", project_root=root)
            if download:
                with mock.patch.object(dl.requests, "get", RouteGet(routes)):
                    rv.download_approved(job, project_root=root)
            return job

        def run_tool(*argv):
            o, e = io.StringIO(), io.StringIO()
            with contextlib.redirect_stdout(o), contextlib.redirect_stderr(e):
                code = tool.main([str(a) for a in argv], project_root=root)
            return code, o.getvalue(), e.getvalue()

        def refused(label, argv, expect, restore=None):
            before = tree(run)
            code, o, e = run_tool(*argv)
            after = tree(run)
            if restore:
                restore()
            expect = (expect,) if isinstance(expect, str) else expect
            ok = code == 2 and any(x in e for x in expect) and "nothing was written" in e \
                and not (run / "backups").exists() and after == before
            check(f"refused ({label}): exit 2, clear message, nothing written", ok, (code, e[-500:]))

        with mock.patch.object(rv, "PROJECT_ROOT", root):
            job = new_job(run, ["SHOT_001:101", "SHOT_004:401"])
            only1 = new_job(run, ["SHOT_001:101"])
            nodl = new_job(run, ["SHOT_001:101"], download=False)
            other = out / "run-20261204-151500"
            shutil.copytree(run, other)
            job_other = new_job(other, ["SHOT_001:101"])
        library = root / "assets" / "stock_videos"

        def m2_state():
            return {j.name: tree(j) for j in out.glob("stock-selection-*")} | {"library": tree(library)}

        with mock.patch.object(rv, "PROJECT_ROOT", root), \
                mock.patch.object(requests.Session, "request", no_net), \
                mock.patch.object(image_generation, "generate_images", paid["generate_images"]), \
                mock.patch.object(image_generation, "image_generator", paid["image_generator"]), \
                mock.patch.object(audio_generation, "generate_audio", paid["generate_audio"]), \
                mock.patch.object(audio_generation, "tts_generator", paid["tts_generator"]):
            image_only = sha(run / "final_video.mp4")
            sources = tool.digest_files(run, tool.SOURCE_GLOBS)
            m2 = m2_state()
            other_tree = tree(other)

            # ---------------- refusals: nothing written ----------------
            code, o, _ = run_tool(run)
            check("usage: one argument -> exit 2 and the usage text", code == 2 and "render_stock_video.py RUN" in o)
            code, o, _ = run_tool("--help", "x")
            check("--help -> exit 0 and the usage text", code == 0 and "RUN_DIRECTORY M2_JOB_DIRECTORY" in o)
            refused("run folder outside output/", [Path(tmp) / "media", job], "inside the project's output/ folder")
            refused("an M2 job folder given as the run", [job, job], "not a run folder")
            refused("M2 job made from another run's storyboard", [run, job_other], "not this run's")
            refused("a run folder given as the M2 job", [run, other], "stock selection job")
            refused("M2 job without selection.json (nothing downloaded)", [run, nodl], "selection.json (run `stock_videos.py download` first) is missing")
            sync_bytes = (run / "sync_manifest.json").read_bytes()
            d = json.loads(sync_bytes)
            d["shots"][1]["audio_duration_seconds"] = d["shots"][1].get("audio_duration_seconds", 0) + 1
            (run / "sync_manifest.json").write_text(json.dumps(d, indent=2), encoding="utf-8")
            refused("P9 sync_manifest.json edited", [run, job], "sync manifest: SHOT_002: duration differs from the measured audio",
                    lambda: (run / "sync_manifest.json").write_bytes(sync_bytes))
            d = json.loads(sync_bytes)
            d["storyboard_hash"] = "0" * 16
            (run / "sync_manifest.json").write_text(json.dumps(d, indent=2), encoding="utf-8")
            refused("P9 sync_manifest.json for another storyboard", [run, job], "storyboard_hash mismatch",
                    lambda: (run / "sync_manifest.json").write_bytes(sync_bytes))
            img = next((run / "images").glob("SHOT_002.*"))
            img_bytes = img.read_bytes()
            img.unlink()
            refused("generated image missing", [run, job], "SHOT_002: image file missing", lambda: img.write_bytes(img_bytes))
            wav = next((run / "audio").glob("SHOT_003.*"))
            wav_bytes = wav.read_bytes()
            wav.unlink()
            refused("narration audio missing", [run, job], "SHOT_003: audio file missing", lambda: wav.write_bytes(wav_bytes))
            sel_bytes = (job / "selection.json").read_bytes()
            d = json.loads(sel_bytes)
            d["shots"][0]["pixabay_id"] = 401
            (job / "selection.json").write_text(json.dumps(d), encoding="utf-8")
            refused("selection naming another shot's clip", [run, job], "never substituted",
                    lambda: (job / "selection.json").write_bytes(sel_bytes))
            qc_bytes = (run / "qc_report.json").read_bytes()
            (run / "qc_report.json").unlink()
            refused("run not completed (no qc_report.json)", [run, job], "not a completed run",
                    lambda: (run / "qc_report.json").write_bytes(qc_bytes))
            (run / "qc_report.json").write_text(json.dumps({**json.loads(qc_bytes), "passed": False}),
                                                encoding="utf-8")
            refused("run whose video did not pass QC", [run, job], "QC-passed",
                    lambda: (run / "qc_report.json").write_bytes(qc_bytes))
            clip = library / "pixabay" / "101_1920x1080.mp4"
            clip_bytes = clip.read_bytes()
            clip.write_bytes(clip_bytes[:-1] + bytes([clip_bytes[-1] ^ 1]))
            refused("job whose only clip fails its SHA-256 check (no shot can use stock)", [run, only1],
                    "no shot can use a stock clip")
            clip.write_bytes(clip_bytes)
            check("after the refusals the run, other run and M2 data are exactly as before",
                  tool.digest_files(run, tool.SOURCE_GLOBS) == sources and sha(run / "final_video.mp4") == image_only
                  and m2_state() == m2 and tree(other) == other_tree)

            # ---------------- P10 failure: previous video kept ----------------
            real = va.run_ffmpeg

            def fail_final(ffm, args, timeout=va.FFMPEG_TIMEOUT_SECONDS):
                if any(str(a).endswith(".partial.mp4") and "final" in str(a) for a in args):
                    return subprocess.CompletedProcess(args, 1, "", "Error: simulated final encode failure")
                return real(ffm, args, timeout)
            with mock.patch.object(va, "run_ffmpeg", fail_final):
                code, o, e = run_tool(run, job)
            backups = sorted((run / "backups").glob("before-stock-render-*"))
            check("P10 failure: exit 1, says the previous video was not replaced",
                  code == 1 and "RENDER FAILED" in e and "not replaced" in e, (code, o[-300:], e[-400:]))
            check("P10 failure: final_video.mp4 is still the image-only video; a verified backup exists; "
                  "no visual_assets.json", sha(run / "final_video.mp4") == image_only and len(backups) == 1
                  and sha(backups[0] / "final_video.mp4") == image_only
                  and not (run / "visual_assets.json").exists())

            # ---------------- valid run/job ----------------
            code, o, e = run_tool(run, job)
            backups = sorted((run / "backups").glob("before-stock-render-*"))
            check("valid run/job: exit 0, QC passed, 2 stock + 2 image shots",
                  code == 0 and "QC passed" in o and "rendered: 2 stock, 2 image" in o, (code, o[-600:], e[-400:]))
            meta = json.loads((backups[-1] / "backup.json").read_text(encoding="utf-8"))
            check("the image-only final_video.mp4 is kept in a new backup folder (SHA-256 recorded and verified)",
                  len(backups) == 2 and sha(backups[1] / "final_video.mp4") == image_only
                  and meta["files"]["final_video.mp4"] == image_only and meta["was_stock_render"] is False
                  and (backups[1] / "clips").is_dir() and (backups[1] / "qc_report.json").is_file())
            check("final_video.mp4 is now the stock render; visual_assets.json written",
                  sha(run / "final_video.mp4") != image_only and (run / "visual_assets.json").is_file())
            doc = json.loads((run / "visual_assets.json").read_text(encoding="utf-8"))
            stock = {s["shot_id"]: s["stock"] for s in doc["shots"] if s["stock"]}
            check("visual_assets.json credits clips 101 and 401 with contributor and Pixabay page",
                  {k: v["pixabay_id"] for k, v in stock.items()} == {"SHOT_001": 101, "SHOT_004": 401}
                  and all(v.get("contributor") and v.get("page_url") for v in stock.values()), stock)
            check("run images, audio and manifests unchanged", tool.digest_files(run, tool.SOURCE_GLOBS) == sources)
            check("M2 jobs and library unchanged; the other run untouched",
                  m2_state() == m2 and tree(other) == other_tree)
            check("output names the backup and visual_assets.json, prints no absolute paths",
                  "backups/before-stock-render-" in o and "visual_assets.json" in o and str(root) not in o + e)
            stock_render = sha(run / "final_video.mp4")
            code, o, _ = run_tool(run, job)
            backups = sorted((run / "backups").glob("before-stock-render-*"))
            check("rendering again keeps the previous stock video in a third backup (marked as a stock render)",
                  code == 0 and len(backups) == 3 and sha(backups[2] / "final_video.mp4") == stock_render
                  and json.loads((backups[2] / "backup.json").read_text(encoding="utf-8"))["was_stock_render"]
                  is True and len(list(run.glob("visual_assets-*.json"))) == 1)
            names = {p.name for p in backups}
            check("backup folder names are unique", len(names) == 3)

        check("no image/TTS generation and no network call happened",
              no_net.call_count == 0 and all(m.call_count == 0 for m in paid.values()))

    # ---------------- main.py configuration ----------------
    source = (ROOT / "main.py").read_text(encoding="utf-8")
    tree_ = ast.parse(source)
    assigns = {n.targets[0].id: n for n in tree_.body if isinstance(n, ast.Assign) and isinstance(n.targets[0], ast.Name)}
    check("main.py default: STOCK_VIDEO_SELECTION = None",
          isinstance(assigns["STOCK_VIDEO_SELECTION"].value, ast.Constant) and assigns["STOCK_VIDEO_SELECTION"].value.value is None)
    check("main.py P10 call is image-only (no stock_selection argument)",
          "stock_selection" not in source.split("assemble_video(storyboard")[1].split(")")[0])
    guard = next(i for i, n in enumerate(tree_.body) if isinstance(n, ast.If) and "STOCK_VIDEO_SELECTION" in ast.unparse(n.test))
    first_run = next(i for i, n in enumerate(tree_.body) if "run_folder(" in ast.unparse(n))
    check("main.py checks the setting before the run folder is made (and before every pipeline call)",
          guard < first_run, (guard, first_run))
    with tempfile.TemporaryDirectory() as tmp:
        copy = Path(tmp) / "main_stock_set.py"
        copy.write_text(source.replace("STOCK_VIDEO_SELECTION = None", 'STOCK_VIDEO_SELECTION = "output/stock-selection-x"', 1),
                        encoding="utf-8")
        env = {**os.environ, "PYTHONPATH": str(ROOT), "PYTHONIOENCODING": "utf-8",   # network blocked:
               "HTTPS_PROXY": "http://127.0.0.1:9", "HTTP_PROXY": "http://127.0.0.1:9", "NO_PROXY": ""}
        result = subprocess.run([sys.executable, str(copy)], cwd=tmp, env=env, capture_output=True, text=True,
                                encoding="utf-8", timeout=120, stdin=subprocess.DEVNULL)
        check("main.py with a stock selection set: stops at once with the explanation, before any pipeline",
              result.returncode != 0 and "render_stock_video.py" in result.stderr and "no API calls made" in result.stderr
              and "Pipeline" not in result.stdout and not (Path(tmp) / "output").exists(),
              (result.returncode, result.stdout[-300:], result.stderr[-300:]))
    resume = (ROOT / "tools" / "resume_run.py").read_text(encoding="utf-8")
    check("tools/resume_run.py stays image-only (no stock option)", "stock" not in resume.lower())
    return results


def build_run(run: Path, board, ffmpeg: str) -> dict:
    """A completed image-only run: fake P7/P8 (frozen test helpers), decodable images, P9, real P10."""
    make_run(run, board, IDS, DURATIONS)
    real_images(run, ffmpeg)
    (run / "06_storyboard.json").write_text(json.dumps(board.model_dump(mode="json"), ensure_ascii=False, indent=2),
                                            encoding="utf-8")
    (run / "01_video_requirements.json").write_text(REQUIREMENTS.model_dump_json(indent=2), encoding="utf-8")
    (run / "05_visual_style_guide.json").write_text(GUIDE.model_dump_json(indent=2), encoding="utf-8")
    synchronize(board, GUIDE, REQUIREMENTS, run, IDS)
    return va.assemble_video(board, GUIDE, REQUIREMENTS, run)


def main():
    results = checks()
    for name, ok, detail in results:
        print(f"  [{'PASS' if ok else 'FAIL'}] {name}" + ("" if ok or detail in ("", None) else f"\n         {detail}"))
    passed = sum(ok for _, ok, _ in results)
    print(f"{passed}/{len(results)} checks passed")
    sys.exit(0 if passed == len(results) else 1)


if __name__ == "__main__":
    main()
