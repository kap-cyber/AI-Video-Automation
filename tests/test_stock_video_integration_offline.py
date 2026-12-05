"""Offline tests for M3-B: pipelines/stock_video_integration.py (visual asset plan).

Everything runs in a temporary "project": a real P7/P8/P9 run made with the frozen
fake generators, a real M2 job made with the frozen M2 functions (fake search, fake
HTTP serving MP4s generated locally with FFmpeg) and a real S5 library. Any real
network call fails the test. Run from the project root:
    python -m tests.test_stock_video_integration_offline
"""

import copy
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
from pipelines import stock_video_integration as si
from pipelines import stock_video_library as lib
from pipelines import stock_video_review as rv
from pipelines import stock_video_selector as sel
from pipelines import video_assembly as va
from pipelines.shot_synchronization import synchronize
from schemas.storyboard_schema import Storyboard
from tests.test_image_generation_offline import GUIDE, REQUIREMENTS, STORYBOARD
from tests.test_shot_synchronization_offline import IDS, make_run
from tests.test_stock_video_review_offline import RouteGet
from tests.test_stock_video_selection_job_offline import FakeSearch, hit

NOW = datetime(2026, 12, 4, 9, 0, 0, tzinfo=timezone.utc)
# Measured narration per shot. SHOT_003 needs 13.6 s (a 13 s clip -> hold 0.6 s);
# SHOT_004 is last and needs 21.5 s (a 20 s clip -> 1.5 s short -> image).
DURATIONS = [10.79, 11.62, 13.6, 21.5]
QUERIES = {"SHOT_001": "digital network display", "SHOT_002": "geometric shapes scanning",
           "SHOT_003": "geometric data capsules", "SHOT_004": "polygonal engine dials"}
TAGS = {"SHOT_001": "digital, display, network, schematic, lines",
        "SHOT_002": "geometric, shapes, scanning, beam, patterned",
        "SHOT_003": "geometric, data, capsules, track, stacks",
        "SHOT_004": "polygonal, engine, dials, concentric, feedback"}
# clip id -> (shot, width, height, seconds, pattern). 1920x1080 hits select the 1280x720 rendition.
CLIPS = {101: ("SHOT_001", 1920, 1080, 20, "testsrc"), 102: ("SHOT_001", 1920, 1080, 20, "testsrc2"),
         201: ("SHOT_002", 960, 540, 20, "smptebars"),
         301: ("SHOT_003", 1920, 1080, 13, "rgbtestsrc"),
         401: ("SHOT_004", 1920, 1080, 20, "smptehdbars")}


def make_clip(path: Path, ffmpeg: str, w: int, h: int, seconds: int, pattern: str) -> bytes:
    subprocess.run([ffmpeg, "-v", "error", "-y", "-f", "lavfi", "-i", f"{pattern}=size={w}x{h}:rate=5:duration={seconds}",
                    "-f", "lavfi", "-i", f"sine=frequency=440:duration={seconds}", "-shortest",
                    "-c:v", "libx264", "-pix_fmt", "yuv420p", "-c:a", "aac", str(path)],
                   check=True, capture_output=True)
    return path.read_bytes()


def digest(folder: Path) -> dict:
    return {p.relative_to(folder).as_posix(): hashlib.sha256(p.read_bytes()).hexdigest()
            for p in sorted(folder.rglob("*")) if p.is_file()}


def checks():
    results = []

    def check(name, ok, detail=""):
        results.append((name, bool(ok), detail))

    def raises(fn, expect=""):
        try:
            fn()
        except si.IntegrationError as exc:
            return expect in str(exc), str(exc)
        except Exception as exc:  # noqa: BLE001 - wrong exception type is a failure
            return False, f"{type(exc).__name__}: {exc}"
        return False, "no error"

    ffmpeg, _ = dl.find_tools()
    no_net = mock.Mock(side_effect=AssertionError("real network call attempted"))
    with tempfile.TemporaryDirectory() as tmp, mock.patch.object(requests.Session, "request", no_net):
        root = Path(tmp).resolve() / "project"
        out = root / "output"
        run = out / "run-20261204-090000"
        run.mkdir(parents=True)
        make_run(run, durations=DURATIONS)
        (run / si.STORYBOARD_FILE).write_text(json.dumps(STORYBOARD.model_dump(mode="json"), ensure_ascii=False,
                                                         indent=2), encoding="utf-8")
        sync = synchronize(STORYBOARD, GUIDE, REQUIREMENTS, run, IDS)
        raw = json.loads((run / si.STORYBOARD_FILE).read_text(encoding="utf-8"))
        story_rel = f"output/{run.name}/{si.STORYBOARD_FILE}"
        media = Path(tmp) / "media"
        media.mkdir()
        routes = {}
        hits = {q: [] for q in QUERIES.values()}
        for cid, (sid, w, h, secs, pattern) in CLIPS.items():
            hits[QUERIES[sid]].append(hit(cid, TAGS[sid], w=w, h=h, duration=secs))
            rw, rh = (1280, 720) if (w, h) == (1920, 1080) else (w, h)
            label = "medium" if (w, h) == (1920, 1080) else "large"
            routes[f"https://cdn.pixabay.com/video/{cid}_{label}.mp4"] = make_clip(
                media / f"{cid}.mp4", ffmpeg, rw, rh, secs, pattern)

        def new_job(approve, reject=(), download=True, storyboard_rel=story_rel, shots=None):
            doc = sel.select_for_shots(shots or [s for s in raw["shots"] if s["shot_id"] in IDS],
                                       overrides=QUERIES, storyboard_path=storyboard_rel, output_root=out,
                                       search=FakeSearch(hits=hits), now=NOW)
            job = Path(doc["job_dir"])
            for ref in reject:
                rv.decide(job, ref, "rejected", project_root=root)
            for ref in approve:
                rv.decide(job, ref, "approved", project_root=root)
            if download:
                with mock.patch.object(dl.requests, "get", RouteGet(routes)):
                    rv.download_approved(job, project_root=root)
            return job, doc

        job, sdoc = new_job(["SHOT_001:101", "SHOT_002:201", "SHOT_003:301", "SHOT_004:401"])
        ranked = {s["shot_id"]: [c["id"] for c in s["candidates"]] for s in sdoc["shots"]}
        check("fixture: M2 job ranked every fixture clip for its shot",
              ranked == {"SHOT_001": [101, 102], "SHOT_002": [201], "SHOT_003": [301], "SHOT_004": [401]}, ranked)
        selection = json.loads((job / rv.SELECTION).read_text(encoding="utf-8"))
        check("fixture: all four approved clips downloaded and validated by S4/S5",
              [s["status"] for s in selection["shots"]] == ["selected"] * 4, selection["shots"])
        library = root / "assets" / "stock_videos"

        def build(job_=job, board=STORYBOARD, sync_=sync, **kw):
            return si.build_visual_plan(run, board, sync_, job_, project_root=root, **kw)

        # ---------------- the plan ----------------
        before = {"run": digest(run), "job": digest(job), "library": digest(library)}
        plan = build(ffmpeg=ffmpeg)
        after = {"run": digest(run), "job": digest(job), "library": digest(library)}
        by = {s["shot_id"]: s for s in plan["shots"]}
        check("read-only: run folder, M2 job and library byte-identical after planning", before == after)
        check("plan covers the sync shots in storyboard order", [s["shot_id"] for s in plan["shots"]] == IDS)
        check("SHOT_001 -> its approved clip 101 (stock_video, trim)",
              by["SHOT_001"]["planned"] == {"visual": "stock_video", "reason": "approved_stock_clip", "fallback": None}
              and by["SHOT_001"]["stock"]["pixabay_id"] == 101 and by["SHOT_001"]["stock"]["duration_policy"] == "trim",
              by["SHOT_001"])
        check("SHOT_002 960x540 clip -> fallback below_720p to its own generated image",
              by["SHOT_002"]["planned"]["visual"] == "generated_image"
              and by["SHOT_002"]["planned"]["fallback"]["code"] == "below_720p"
              and by["SHOT_002"]["planned"]["fallback"]["pixabay_id"] == 201 and by["SHOT_002"]["stock"] is None,
              by["SHOT_002"]["planned"])
        check("SHOT_003 13 s clip for 13.6 s -> stock with last frame held 0.6 s",
              by["SHOT_003"]["stock"]["duration_policy"] == "hold_last_frame"
              and by["SHOT_003"]["stock"]["hold_seconds"] == 0.6, by["SHOT_003"]["stock"])
        check("SHOT_004 20 s clip for 21.5 s (1.5 s short) -> fallback too_short",
              by["SHOT_004"]["planned"]["fallback"]["code"] == "too_short", by["SHOT_004"]["planned"])
        p10 = va.plan_assembly(sync, run)
        check("required frames = the frames P10 renders for each shot (incl. crossfade overlap)",
              [s["required_frames"] for s in plan["shots"]] == [s["render_frames"] for s in p10["shots"]],
              ([s["required_frames"] for s in plan["shots"]], [s["render_frames"] for s in p10["shots"]]))
        check("SHOT_002 crossfades: +15 frames over its 11.62 s window",
              by["SHOT_002"]["required_frames"] == round(11.62 * 30) + 15 or
              by["SHOT_002"]["required_frames"] == p10["shots"][1]["frames"] + 15)
        s1 = by["SHOT_001"]["stock"]
        entry = json.loads((library / "library.json").read_text(encoding="utf-8"))["videos"]["pixabay:101:1280x720"]
        check("stock record: library key, project-relative path, verified SHA-256, size, fps, codec, audio discarded",
              s1["library_key"] == "pixabay:101:1280x720" and s1["local_path"] == "assets/stock_videos/pixabay/101_1280x720.mp4"
              and s1["sha256"] == entry["sha256"] == hashlib.sha256(routes["https://cdn.pixabay.com/video/101_medium.mp4"]).hexdigest()
              and (s1["width"], s1["height"]) == (1280, 720) and s1["codec"] == "h264" and s1["has_audio"]
              and s1["audio"] == "discarded" and s1["start_seconds"] == 0.0, s1)
        check("credits recorded (D7): contributor, page URL without query, licence",
              s1["contributor"] == "maker" and s1["page_url"] == "https://pixabay.com/videos/x-101/"
              and s1["license"] == "Pixabay Content License", s1)
        check("summary: planned 2 stock / 2 image (2 fallbacks); render pending",
              plan["summary"]["planned"] == {"stock_video": 2, "generated_image": 2, "fallback_to_image": 2}
              and plan["summary"]["rendered"]["pending"] == 4 and plan["render_status"] == "not_rendered",
              plan["summary"])
        check("job binding recorded: job ID and SHA-256 of candidates, approvals, selection",
              plan["stock_selection"]["job_id"] == job.name
              and plan["stock_selection"]["selection_sha256"] == hashlib.sha256((job / rv.SELECTION).read_bytes()).hexdigest()
              and set(plan["stock_selection"]) == {"job_id", "job", "library_dir", "candidates_sha256",
                                                   "approvals_sha256", "selection_sha256"}, plan["stock_selection"])
        check("warnings name the held and fallback shots",
              any("SHOT_003" in w and "held" in w for w in plan["warnings"])
              and any("SHOT_004" in w for w in plan["warnings"]), plan["warnings"])
        plan2 = build(ffmpeg=ffmpeg)
        strip = lambda d: json.dumps({k: v for k, v in d.items() if k not in ("created_at", "updated_at")}, sort_keys=True)
        check("deterministic: same inputs -> same plan (timestamps aside)", strip(plan) == strip(plan2))

        nojob = build(None)
        check("no selection job -> every shot uses its generated image (no_stock_selection)",
              all(s["planned"] == {"visual": "generated_image", "reason": "no_stock_selection", "fallback": None}
                  for s in nojob["shots"]) and nojob["stock_selection"] is None)
        calls = []
        build(decode=lambda p, c: calls.append(Path(p).name))
        check("decode check runs only for clips that passed the library checks",
              sorted(calls) == ["101_1280x720.mp4", "301_1280x720.mp4", "401_1280x720.mp4"], calls)
        nodec = build()
        check("without FFmpeg the plan says clips were not test-decoded",
              any("not test-decoded" in w for w in nodec["warnings"]))

        # ---------------- per-shot asset failures -> same shot's image ----------------
        clip101 = library / "pixabay" / "101_1280x720.mp4"
        good = clip101.read_bytes()

        def with_file(data, fn):
            clip101.write_bytes(data)
            try:
                return fn()
            finally:
                clip101.write_bytes(good)

        def code_of(p, sid="SHOT_001"):
            s = next(x for x in p["shots"] if x["shot_id"] == sid)
            return (s["planned"]["visual"], (s["planned"]["fallback"] or {}).get("code"), s["stock"])

        check("SHA-256 mismatch (same size, one byte changed) -> image, sha256_mismatch",
              with_file(good[:-1] + bytes([good[-1] ^ 1]), lambda: code_of(build())) ==
              ("generated_image", "sha256_mismatch", None))
        check("size mismatch -> image, size_mismatch", with_file(good + b"x", lambda: code_of(build()))
              == ("generated_image", "size_mismatch", None))
        clip101.rename(clip101.with_suffix(".away"))
        try:
            missing = code_of(build())
        finally:
            clip101.with_suffix(".away").rename(clip101)
        check("missing local MP4 -> image, file_missing", missing == ("generated_image", "file_missing", None))
        real_load = lib.load_library

        def edited(change):
            def load(folder):
                d = copy.deepcopy(real_load(folder))
                change(d["videos"])
                return d
            return load
        with mock.patch.object(lib, "load_library", edited(lambda v: v.pop("pixabay:101:1280x720"))):
            check("library record missing -> image, library_entry_missing",
                  code_of(build()) == ("generated_image", "library_entry_missing", None))
        with mock.patch.object(lib, "load_library", edited(lambda v: v["pixabay:101:1280x720"].update(status="invalid"))):
            check("library status not ok -> image, status_not_ok",
                  code_of(build()) == ("generated_image", "status_not_ok", None))
        with mock.patch.object(lib, "load_library", edited(lambda v: v["pixabay:101:1280x720"].update(pixabay_id=301))):
            ok, msg = raises(build, "describes another clip")
            check("library record describing another clip -> stop (never used)", ok, msg)
        check("undecodable / unsupported codec -> image, unsupported_codec",
              code_of(build(decode=lambda p, c: "codec 'xyz' cannot be decoded" if "101_" in str(p) else None))
              == ("generated_image", "unsupported_codec", None))
        decode = si.ffmpeg_decode_check(ffmpeg)
        junk = Path(tmp) / "junk.mp4"
        junk.write_bytes(b"\x00" * 4096)
        check("real FFmpeg decode check: valid clip passes, junk file and unknown codec fail",
              decode(clip101, "h264") is None and decode(junk, "h264") and decode(clip101, "nonexistent_codec"))
        manifest_bytes = (library / "library.json").read_bytes()
        (library / "library.json").write_bytes(b"{broken")
        try:
            ok, msg = raises(build, "stock library cannot be used")
        finally:
            (library / "library.json").write_bytes(manifest_bytes)
        check("corrupt library.json -> stop (library never repaired by M3)", ok, msg)
        lib_doc_ok = digest(library) == before["library"]
        check("library restored for the remaining checks", lib_doc_ok)

        # ---------------- never another shot's clip; selection must match approvals ----------------
        sel_bytes = (job / rv.SELECTION).read_bytes()

        def with_selection(change, expect):
            d = json.loads(sel_bytes)
            change(d)
            (job / rv.SELECTION).write_text(json.dumps(d), encoding="utf-8")
            try:
                return raises(build, expect)
            finally:
                (job / rv.SELECTION).write_bytes(sel_bytes)

        def shot_rec(d, sid):
            return next(s for s in d["shots"] if s["shot_id"] == sid)

        swap = lambda d: shot_rec(d, "SHOT_001").update(pixabay_id=301)
        check("selection naming another shot's clip (301 for SHOT_001) -> stop, never substituted",
              *with_selection(swap, "never substituted"))
        wrong_key = lambda d: shot_rec(d, "SHOT_001").update(library_key="pixabay:301:1280x720")
        check("selection library key of another clip -> stop", *with_selection(wrong_key, "does not belong"))
        wrong_path = lambda d: shot_rec(d, "SHOT_001").update(local_path="assets/stock_videos/pixabay/301_1280x720.mp4")
        check("selection path to another shot's file -> stop", *with_selection(wrong_path, "is not the library file"))
        unapproved = lambda d: shot_rec(d, "SHOT_001").update(pixabay_id=102,
                                                              library_key="pixabay:102:1280x720")
        check("selection naming an unapproved candidate of the same shot -> stop",
              *with_selection(unapproved, "never substituted"))
        check("selection with another job ID -> stop",
              *with_selection(lambda d: d.update(job_id="stock-selection-other"), "belongs to job"))
        check("selection with wrong schema -> stop", *with_selection(lambda d: d.update(schema="x"), "not a version-1"))
        check("selection listing a shot unknown to the job -> stop",
              *with_selection(lambda d: d["shots"].append({**shot_rec(d, "SHOT_001"), "shot_id": "SHOT_009"}),
                              "not in candidates.json"))
        check("selection with duplicate shot records -> stop",
              *with_selection(lambda d: d["shots"].append(dict(shot_rec(d, "SHOT_001"))), "duplicate"))
        check("selection for another storyboard -> stop",
              *with_selection(lambda d: d.update(storyboard="output/run-x/06_storyboard.json"), "made for storyboard"))
        (job / rv.SELECTION).write_text(json.dumps({**json.loads(sel_bytes), "shots": [
            {**s, "status": "failed"} if s["shot_id"] == "SHOT_001" else s for s in json.loads(sel_bytes)["shots"]]}),
            encoding="utf-8")
        try:
            p_failed = build()
        finally:
            (job / rv.SELECTION).write_bytes(sel_bytes)
        check("M2 status 'failed' for a shot -> its image (stock_status_failed), other shots unaffected",
              p_failed["shots"][0]["planned"]["reason"] == "stock_status_failed"
              and p_failed["shots"][2]["planned"]["visual"] == "stock_video", p_failed["shots"][0]["planned"])

        # ---------------- job-level problems ----------------
        ap_bytes = (job / rv.APPROVALS).read_bytes()
        d = json.loads(ap_bytes)
        d["decisions"][0]["candidate_id"] = 99999
        (job / rv.APPROVALS).write_text(json.dumps(d), encoding="utf-8")
        check("tampered approvals.json -> stop with the M2 validator's message", *raises(build, "not one of the candidates"))
        (job / rv.APPROVALS).write_bytes(ap_bytes)
        cand_bytes = (job / rv.CANDIDATES).read_bytes()
        (job / rv.CANDIDATES).write_bytes(cand_bytes + b" ")
        check("candidates.json changed after approval -> stop (outdated)", *raises(build, "outdated"))
        (job / rv.CANDIDATES).write_bytes(cand_bytes)
        rv.decide(job, "SHOT_001:102", "rejected", project_root=root)
        check("approvals changed after selection.json -> stop until download is re-run",
              *raises(build, "approvals changed after selection.json"))
        (job / rv.APPROVALS).write_bytes(ap_bytes)
        check("job files restored", digest(job) == before["job"])

        nodl, _ = new_job(["SHOT_001:101"], download=False)
        check("job without selection.json -> stop ('download first')", *raises(lambda: build(nodl), "download"))
        noap, _ = new_job([], download=False)
        check("job never reviewed -> stop", *raises(lambda: build(noap), "selection.json"))
        check("job folder outside output/ or not a selection job -> stop",
              *raises(lambda: build(run), "not a stock selection job folder"))
        other = out / "run-20261204-091500"
        other.mkdir()
        (other / si.STORYBOARD_FILE).write_text((run / si.STORYBOARD_FILE).read_text(encoding="utf-8"), encoding="utf-8")
        foreign, _ = new_job(["SHOT_001:101"], storyboard_rel=f"output/{other.name}/{si.STORYBOARD_FILE}")
        check("job made from ANOTHER run's storyboard (identical content) -> stop",
              *raises(lambda: build(foreign), "not this run's"))

        changed = copy.deepcopy(raw)
        changed["shots"][0]["visual_description"] = "A different picture entirely."
        board2 = Storyboard.model_validate(changed)
        story_bytes = (run / si.STORYBOARD_FILE).read_bytes()
        (run / si.STORYBOARD_FILE).write_text(json.dumps(changed), encoding="utf-8")
        sync2 = {**sync, "storyboard_hash": si.storyboard_hash(board2)}
        check("storyboard shot changed after selection (positional IDs) -> stop",
              *raises(lambda: build(board=board2, sync_=sync2), "changed in the storyboard"))
        (run / si.STORYBOARD_FILE).write_bytes(story_bytes)
        check("storyboard argument is not the run's 06_storyboard.json -> stop",
              *raises(lambda: build(board=board2), "not the run's"))
        check("sync manifest for another storyboard -> stop",
              *raises(lambda: build(sync_={**sync, "storyboard_hash": "0" * 16}), "storyboard_hash mismatch"))
        check("sync shots out of storyboard order -> stop",
              *raises(lambda: build(sync_={**sync, "shots": sync["shots"][::-1]}), "storyboard order"))
        check("run folder outside output/ -> stop",
              *raises(lambda: si.build_visual_plan(Path(tmp), STORYBOARD, sync, None, project_root=root), "output/"))
        check("selection job folder used as a run folder -> stop",
              *raises(lambda: si.build_visual_plan(job, STORYBOARD, sync, None, project_root=root), "not a run folder"))

        # ---------------- missing both assets ----------------
        img4 = next((run / "images").glob("SHOT_004.*"))
        img1 = next((run / "images").glob("SHOT_001.*"))
        keep = img4.read_bytes()
        img4.write_bytes(b"not an image")
        check("stock unusable AND generated image invalid -> clear error (missing both)",
              *raises(build, "no stock clip can replace it"))
        img4.write_bytes(keep)
        keep = img1.read_bytes()
        img1.unlink()
        check("stock shot whose fallback image is missing -> clear error",
              *raises(build, "needed as the fallback"))
        img1.write_bytes(keep)

        # ---------------- render outcome + visual_assets.json ----------------
        doc = build(ffmpeg=ffmpeg)

        def refuses(fn):
            try:
                fn()
            except ValueError:
                return True
            return False
        check("render record: an image-planned shot can never be recorded as stock",
              refuses(lambda: si.record_render(doc, "SHOT_002", "stock_video")))
        check("render record: stock shot rendered from its image needs the render_failed code",
              refuses(lambda: si.record_render(doc, "SHOT_003", "generated_image")))
        check("render record: unknown shot / fallback code without a fallback refused",
              refuses(lambda: si.record_render(doc, "SHOT_099", "generated_image"))
              and refuses(lambda: si.record_render(doc, "SHOT_002", "generated_image", fallback_code="render_failed")))
        si.record_render(doc, "SHOT_001", "stock_video")
        check("partly recorded -> render_status partly_rendered", doc["render_status"] == "partly_rendered")
        si.record_render(doc, "SHOT_002", "generated_image")
        si.record_render(doc, "SHOT_003", "generated_image", fallback_code="render_failed", message="FFmpeg exit 1")
        si.record_render(doc, "SHOT_004", "generated_image")
        r = {s["shot_id"]: s["rendered"] for s in doc["shots"]}
        check("render outcome recorded per shot (planned choice kept, actual result + fallback reason added)",
              r["SHOT_001"]["visual"] == "stock_video" and r["SHOT_003"]["fallback"]["code"] == "render_failed"
              and r["SHOT_003"]["fallback"]["pixabay_id"] == 301
              and doc["shots"][2]["planned"]["visual"] == "stock_video" and r["SHOT_004"]["fallback"] is None, r)
        check("summary after rendering: 1 stock, 3 image (3 fallbacks); render_status rendered",
              doc["summary"]["rendered"] == {"stock_video": 1, "generated_image": 3, "fallback_to_image": 3,
                                             "pending": 0} and doc["render_status"] == "rendered", doc["summary"])
        path = si.write_visual_assets(run, doc, project_root=root)
        written = json.loads(path.read_text(encoding="utf-8"))
        check("visual_assets.json written in the run folder, valid v1, equal to the plan",
              path == run / "visual_assets.json" and written == doc and written["schema"] == "visual_assets")
        si.write_visual_assets(run, doc, project_root=root)
        check("a second write keeps the previous file as visual_assets-<time>.json",
              len(list(run.glob("visual_assets-*.json"))) == 1)
        text = path.read_text(encoding="utf-8")
        check("all paths relative (no drive letters / temp folder); no URL query strings",
              str(root) not in text and str(root).replace("\\", "/") not in text and "?" not in text
              and ":\\\\" not in text)
        bad_abs = copy.deepcopy(doc)
        bad_abs["shots"][0]["stock"]["local_path"] = str(clip101)
        bad_q = copy.deepcopy(doc)
        bad_q["shots"][0]["stock"]["page_url"] = "https://pixabay.com/videos/x-101/?token=abc"
        bad_mix = copy.deepcopy(doc)
        bad_mix["shots"][1]["rendered"]["visual"] = "stock_video"
        check("writer refuses absolute paths, URL queries and stock rendered for an image-planned shot",
              all(refuses(lambda b=b: si.write_visual_assets(run, b, project_root=root)) for b in (bad_abs, bad_q, bad_mix)))
        check("writer refuses a plan for another run",
              refuses(lambda: si.write_visual_assets(other.parent / run.name, {**doc, "run": "output/run-x"},
                                                     project_root=root)))

        # ---------------- pure helpers ----------------
        check("duration policy boundaries: equal/longer trim, short <= 1.0 s hold, > 1.0 s fallback",
              si.duration_policy(10, 10) == ("trim", 0.0) and si.duration_policy(12, 10) == ("trim", 0.0)
              and si.duration_policy(9, 10) == ("hold_last_frame", 1.0)
              and si.duration_policy(8.999, 10) == (None, 1.001))
        frames = si.required_frames(sync)
        check("required_frames: cut shots = window, fading shots = window + 15, last shot never fades",
              frames["SHOT_001"] == p10["shots"][0]["frames"]
              and frames["SHOT_002"] == p10["shots"][1]["frames"] + 15
              and frames["SHOT_004"] == p10["shots"][3]["frames"])
        check("no real network call was attempted", no_net.call_count == 0)
        check("frozen modules unchanged in behaviour: M2 job files untouched by M3",
              digest(job) == before["job"])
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
