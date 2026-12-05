"""Offline tests for M4-D: continuing interrupted runs (pipelines/stock_run_continuation.py,
tools/continue_stock_run.py).

Every case builds a temporary project from the baseline rainbow run's saved P1-P6 outputs,
recreates an interruption with the real pipeline functions (fake image generator, fake TTS,
fake Pixabay search, fake CDN serving synthetic FFmpeg clips), then continues it. Sockets and
requests are blocked: no Gemini, Pixabay or download request can leave the machine. Two cases
render for real with FFmpeg (auto hybrid, image-only); the others use a fake Pipeline 10.

Run from the project root (several minutes: two real renders):
    python -m tests.test_continue_stock_run_offline
"""
import hashlib
import json
import os
import shutil
import socket
import subprocess
import sys
import tempfile
import time
from pathlib import Path
from unittest import mock

import requests

from pipelines import audio_generation as ag
from pipelines import image_generation as ig
from pipelines import shot_synchronization as syn
from pipelines import stock_auto_selection as auto
from pipelines import stock_run_continuation as cr
from pipelines import stock_video_downloader as dl
from pipelines import stock_video_library as lib
from pipelines import stock_video_review as rv
from pipelines import stock_video_search as m1
from pipelines import stock_video_selector as sel
from pipelines.video_assembly import AssemblyError
from schemas.storyboard_schema import Storyboard
from schemas.video_requirements_schema import VideoRequirements
from schemas.visual_style_guide_schema import VisualStyleGuide
from tests.test_audio_generation_offline import tone_wav
from tests.test_stock_auto_selection_offline import FULL, RAIN, SPRAY
from tests.test_stock_video_integration_offline import make_clip
from tests.test_stock_video_review_offline import RouteGet
from tests.test_stock_video_selection_job_offline import FakeSearch, hit

ROOT = Path(__file__).resolve().parents[1]
OUTPUT = ROOT / "output"
BASELINE = OUTPUT / "run-20261204-172815"
RUN_NAME = "run-20261205-100000"
SIX = ("01_video_requirements.json", "02_research_plan.json", "03_research_report.json",
       "04_video_script.json", "05_visual_style_guide.json", "06_storyboard.json")
KEY = "TEST-PIXABAY-KEY-m4d-7a6b"
TOOL = ROOT / "tools" / "continue_stock_run.py"


def sha(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


def tree(folder: Path) -> dict:
    return ({p.relative_to(folder).as_posix(): sha(p) for p in sorted(folder.rglob("*")) if p.is_file()}
            if folder.exists() else {})


# ---------------- fixtures ----------------

def make_project(tmp: Path, name: str, mode: str = "auto") -> dict:
    root = tmp / name
    run = root / "output" / RUN_NAME
    run.mkdir(parents=True)
    for f in SIX:
        shutil.copyfile(BASELINE / f, run / f)
    config = {"text_llm_provider": "gemini", "text_model": "gemini (replayed)", "generate_images": True,
              "image_provider": "gemini", "image_model": ig.PROVIDERS["gemini"]["model"], "generate_audio": True,
              "tts_provider": "gemini", "tts_model": ag.PROVIDERS["gemini"]["model"], "tts_voice": ag.DEFAULT_VOICE,
              "assemble_video": True}
    if mode == "auto":
        config["stock_mode"] = "auto"
    pipes = ["1 Video Requirements", "2 Research Planning", "3 Research Report", "4 Script Generation",
             "5 Visual Style Guide", "6 Storyboard Generation"]
    info = {"run_name": RUN_NAME, "run_folder": run.as_posix(), "user_prompt": "How rainbows form",
            "start_time": "2026-12-05T10:00:00", "end_time": "2026-12-05T10:05:00", "status": "running",
            "configuration": config,
            "pipelines": {n: {"status": "completed" if n in pipes else "not started"} for n in cr.PIPELINES},
            "completed_pipelines": pipes, "failed_pipeline": None, "error": None,
            "final_video": None, "final_video_destination": None}
    (run / "run_info.json").write_text(json.dumps(info, indent=2), encoding="utf-8")
    p = {"root": root.resolve(), "run": run.resolve(),
         "board": Storyboard.model_validate_json((run / "06_storyboard.json").read_text(encoding="utf-8")),
         "guide": VisualStyleGuide.model_validate_json((run / "05_visual_style_guide.json").read_text(encoding="utf-8")),
         "req": VideoRequirements.model_validate_json((run / "01_video_requirements.json").read_text(encoding="utf-8")),
         "raw": json.loads((run / "06_storyboard.json").read_text(encoding="utf-8"))}
    return p


def info_of(p) -> dict:
    return json.loads((p["run"] / "run_info.json").read_text(encoding="utf-8"))


def edit_info(p, **changes) -> None:
    info = info_of(p)
    info.update(changes)
    (p["run"] / "run_info.json").write_text(json.dumps(info, indent=2), encoding="utf-8")


DURATIONS = {s["shot_id"]: s["audio_duration_seconds"]
             for s in json.loads((BASELINE / "sync_manifest.json").read_text(encoding="utf-8"))["shots"]}


class FakeImages:
    """Paid image generator stand-in: returns the baseline JPEG of the prompt's shot."""

    def __init__(self, p, fail_after=None):
        self.map = {ig.build_image_prompt(s.image_prompt, p["guide"], p["req"].orientation, "gemini", s): s.shot_id
                    for s in p["board"].shots}
        self.calls, self.fail_after = [], fail_after

    def __call__(self, prompt):
        if self.fail_after is not None and len(self.calls) >= self.fail_after:
            raise RuntimeError("simulated provider stop")
        sid = self.map[prompt]
        self.calls.append(sid)
        return (BASELINE / "images" / f"{sid}.jpg").read_bytes()


class FakeVoice:
    """Paid TTS stand-in: a tone of the baseline length for the narration's shot."""

    def __init__(self, p, fail_after=None):
        self.map = {s.narration_segment: s.shot_id for s in p["board"].shots}
        self.calls, self.fail_after = [], fail_after

    def __call__(self, narration):
        if self.fail_after is not None and len(self.calls) >= self.fail_after:
            raise RuntimeError("simulated provider stop")
        sid = self.map[narration]
        self.calls.append(sid)
        return tone_wav(DURATIONS[sid])


class FakeP10:
    """Pipeline 10 stand-in (real FFmpeg renders are used in two cases only)."""

    def __init__(self, root: Path, fail: int = 0):
        self.root, self.fail, self.calls = root, fail, []

    def __call__(self, board, guide, req, run, environment_effects=False, stock_selection=None):
        self.calls.append({"stock": stock_selection, "effects": environment_effects})
        if self.fail:
            self.fail -= 1
            raise AssemblyError(["synthetic Pipeline 10 failure"])
        (run / "final_video.mp4").write_bytes(f"video {len(self.calls)} {stock_selection}".encode())
        time.sleep(0.02)
        qc = {"passed": True, "storyboard_hash": syn.storyboard_hash(board),
              "checks": [{"check": "synthetic", "passed": True, "detail": ""}]}
        if stock_selection is not None:
            qc["stock_video"] = {"selection_job": rv._rel(Path(stock_selection).resolve(), self.root)}
        (run / "qc_report.json").write_text(json.dumps(qc), encoding="utf-8")
        return qc


def queries(p) -> dict:
    shots = {s["shot_id"]: s for s in p["raw"]["shots"]}
    return {sid: sel.build_query(shots[sid]) for sid in ("SHOT_001", "SHOT_005", "SHOT_008")}


def search_for(p, errors=None) -> FakeSearch:
    q = queries(p)
    return FakeSearch(hits={q["SHOT_001"]: [hit(101, RAIN)], q["SHOT_005"]: [hit(502, SPRAY)],
                            q["SHOT_008"]: [hit(802, FULL)]}, errors=errors)


# ----- the original run, stage by stage (real pipeline functions, fake providers) -----

def orig_search(p, search):
    info = info_of(p)

    def save():
        (p["run"] / "run_info.json").write_text(json.dumps(info, indent=2), encoding="utf-8")
    try:
        return auto.main_search(p["run"], p["board"], p["req"], info, save, project_root=p["root"], search=search)
    finally:
        info["end_time"] = "2026-12-05T10:06:00"
        save()


def orig_images(p, fail_after=None):
    try:
        ig.generate_images(p["board"], p["guide"], p["req"], p["run"], FakeImages(p, fail_after), provider="gemini")
    except RuntimeError:
        pass


def orig_audio(p, fail_after=None):
    try:
        ag.generate_audio(p["board"], p["run"], FakeVoice(p, fail_after), provider="gemini", voice=ag.DEFAULT_VOICE)
    except RuntimeError:
        pass


def orig_sync(p):
    syn.synchronize(p["board"], p["guide"], p["req"], p["run"])


def orig_select(p, state):
    info = info_of(p)

    def save():
        (p["run"] / "run_info.json").write_text(json.dumps(info, indent=2), encoding="utf-8")
    job = auto.main_select(p["run"], state, info, save, project_root=p["root"])
    save()
    return job


def cont(p, *, images=None, voice=None, search=None, p10=None, real_p10=False, **kw):
    images = images or FakeImages(p)
    voice = voice or FakeVoice(p)
    search = search or search_for(p)
    p10 = p10 or FakeP10(p["root"])
    # real P10 (M3-C) resolves the project from rv.PROJECT_ROOT, as main.py runs from the project root
    patches = ([mock.patch.object(rv, "PROJECT_ROOT", p["root"])] if real_p10
               else [mock.patch.object(cr, "assemble_video", p10)])
    for x in patches:
        x.start()
    try:
        res = cr.continue_run(p["run"], project_root=p["root"], image_generator=images, tts_generator=voice,
                              search=search, **kw)
    finally:
        for x in patches:
            x.stop()
    return res, {"images": images.calls, "tts": voice.calls, "search": [c["query"] for c in search.calls],
                 "p10": p10.calls}


def report_of(p) -> dict:
    return json.loads((p["run"] / auto.REPORT).read_text(encoding="utf-8"))


def job_of(p) -> Path:
    return p["root"] / info_of(p)["stock"]["job"]


def checks():
    results = []

    def check(name, ok, detail=""):
        results.append((name, bool(ok), detail))

    real = {"runs": [d for d in sorted(OUTPUT.iterdir()) if d.is_dir()],
            "library": [ROOT / "assets" / "stock_videos"], "registry": [ROOT / "assets" / "stock_review"],
            "cache": [ROOT / "cache" / "stock_video_search"], "videos": [ROOT / "videos"]}
    before_real = {k: [tree(f) for f in v] for k, v in real.items()}
    ffmpeg, _ = dl.find_tools()
    no_net = mock.Mock(side_effect=AssertionError("network access attempted"))
    llm_inits = []

    class NoLLM:
        def __init__(self, *a, **k):
            llm_inits.append(1)
            raise AssertionError("text model created")

    import langchain_google_genai
    import pipelines.storyboard_generation as p6        # already loaded by P10 (split_sentences)
    chain_calls = []
    with mock.patch.object(p6, "create_storyboard_chain", lambda *a, **k: chain_calls.append(1)), \
            tempfile.TemporaryDirectory() as tmpname, \
            mock.patch.object(requests.Session, "request", no_net), \
            mock.patch.object(socket.socket, "connect", no_net), \
            mock.patch.object(langchain_google_genai, "ChatGoogleGenerativeAI", NoLLM), \
            mock.patch.object(ig, "image_generator", mock.Mock(side_effect=AssertionError("real image generator"))), \
            mock.patch.object(ag, "tts_generator", mock.Mock(side_effect=AssertionError("real TTS generator"))), \
            mock.patch.object(m1, "search_videos", mock.Mock(side_effect=AssertionError("real Pixabay search"))), \
            mock.patch.dict(os.environ, {m1.ENV_VAR: KEY}):
        tmp = Path(tmpname)
        media = tmp / "media"
        media.mkdir()
        routes = {f"https://cdn.pixabay.com/video/{cid}_medium.mp4":
                  make_clip(media / f"{cid}.mp4", ffmpeg, 1280, 720, 20, "testsrc") for cid in (101, 502)}
        # 802 has no route: its download fails (U1 -> AI image)
        cache = tmp / "cache"
        stack = [mock.patch.object(m1, "DEFAULT_CACHE_DIR", cache)]
        for x in stack:
            x.start()

        # ===== 1. after P6, before the search (auto); end to end with fake P10 =====
        pA = make_project(tmp, "A")
        q = queries(pA)
        hit_key = m1.cache_key(m1.search_params(q["SHOT_001"], video_type="film", per_page=sel.SEARCH_PER_PAGE))
        cache.mkdir()
        (cache / f"{hit_key}.json").write_text(json.dumps({"fetched_at_epoch": time.time(), "response": {"hits": []}}),
                                               encoding="utf-8")
        st = cr.inspect_run(pA["run"], project_root=pA["root"])
        check("A: inspection after P6 -> search, P7, P8, P9, S3/S4, P10, copy, report to run",
              st["todo"] == ["S1-S2", "P7", "P8", "P9", "S3-S4", "P10", "publish", "report"], st["todo"])
        check("A: plan shows 3 searches, 1 from the 24 h cache, 2 API requests; 8 images, 8 clips",
              st["steps"]["S1-S2"]["searches"] == 3 and st["steps"]["S1-S2"]["cached"] == 1
              and len(st["steps"]["P7"]["generate"]) == 8 and len(st["steps"]["P8"]["generate"]) == 8,
              st["steps"]["S1-S2"])
        shutil.rmtree(cache)
        before = tree(pA["root"])
        res = cont(pA, dry_run=True)[0]
        check("A: --dry-run writes nothing", res["status"] == "dry_run" and tree(pA["root"]) == before)
        get = RouteGet(routes)
        with mock.patch.object(dl.requests, "get", get):
            res, calls = cont(pA)
        rep = report_of(pA)
        check("A: continuation completes (exit 0)", res["exit"] == 0 and info_of(pA)["status"] == "completed", res)
        check("A: one search per stock shot, 8 images, 8 narration clips (nothing before P7 repeated)",
              len(calls["search"]) == 3 and len(calls["images"]) == 8 and len(calls["tts"]) == 8, calls)
        check("A: chosen clips fetched once each (101, 502; 802 fails -> AI image, U1)",
              sorted(u.rsplit("/", 1)[1] for u in get.calls) == ["101_medium.mp4", "502_medium.mp4", "802_medium.mp4"],
              get.calls)
        check("A: P10 used the stock job; report finalised (stage rendered)",
              calls["p10"][0]["stock"] == job_of(pA) and rep["stage"] == "rendered", calls["p10"])
        check("A: run_info records the continuation and P1-P10", info_of(pA)["continuations"][-1]["status"] == "completed"
              and len(info_of(pA)["completed_pipelines"]) == 10 and info_of(pA)["continuations"][-1]["protected_unchanged"])
        check("A: final video copied to videos/ once", len(list((pA["root"] / "videos").glob("*/final_video.mp4"))) == 1)

        # ===== duplicate continuation of a completed run: no-op, nothing written =====
        before = tree(pA["root"])
        res, calls = cont(pA)
        check("duplicate continuation: 'already complete', exit 0, no call of any kind, nothing written",
              res["status"] == "already_complete" and res["exit"] == 0 and not any(calls.values())
              and tree(pA["root"]) == before, (res, calls))

        # ===== 2. during the search (D7 stop) + an orphaned empty job folder =====
        pB = make_project(tmp, "B")
        try:
            orig_search(pB, search_for(pB, errors={queries(pB)["SHOT_005"]: m1.PixabayRateLimitError("429")}))
            stopped = False
        except auto.StockRunStopped:
            stopped = True
        (pB["root"] / "output" / "stock-selection-20261205-095900").mkdir()
        check("B: original run stopped at S2 (D7)", stopped and info_of(pB)["failed_pipeline"] == "S2 Stock Search (M4)")
        with mock.patch.object(dl.requests, "get", RouteGet(routes)):
            res, calls = cont(pB)
        jobs = sorted(d.name for d in (pB["root"] / "output").iterdir() if d.name.startswith(sel.JOB_PREFIX))
        check("B: search repeated once per shot after the D7 stop, run completes",
              res["exit"] == 0 and len(calls["search"]) == 3 and len(calls["images"]) == 8, (res, calls))
        check("B: orphaned empty job folder left untouched; the D7 job is not reused",
              (pB["root"] / "output" / "stock-selection-20261205-095900").is_dir()
              and not any((pB["root"] / "output" / "stock-selection-20261205-095900").iterdir())
              and info_of(pB)["stock"]["job"].split("/")[-1] in jobs, jobs)

        # ===== 3. after the search, before P7: job reused, no Pixabay call =====
        pC = make_project(tmp, "C")
        orig_search(pC, search_for(pC))
        job_before = tree(job_of(pC))
        with mock.patch.object(dl.requests, "get", RouteGet(routes)):
            res, calls = cont(pC)
        check("C: valid search job reused: zero Pixabay searches; P7-P10 run",
              res["exit"] == 0 and calls["search"] == [] and len(calls["images"]) == 8, calls["search"])
        check("C: candidates.json unchanged (same job)", tree(job_of(pC))["candidates.json"] == job_before["candidates.json"])

        # ===== 4. during P7: only the missing images are generated =====
        pD = make_project(tmp, "D")
        orig_search(pD, search_for(pD))
        orig_images(pD, fail_after=3)
        first = {f.name: sha(f) for f in (pD["run"] / "images").iterdir()}
        st = cr.inspect_run(pD["run"], project_root=pD["root"])
        check("D: partial image set: 3 kept, 5 to generate", len(first) == 3 and len(st["steps"]["P7"]["generate"]) == 5,
              st["steps"]["P7"])
        with mock.patch.object(dl.requests, "get", RouteGet(routes)):
            res, calls = cont(pD)
        check("D: exactly 5 image calls, for the missing shots only; no search",
              res["exit"] == 0 and len(calls["images"]) == 5 and not set(calls["images"]) & {"SHOT_001", "SHOT_002", "SHOT_003"}
              and calls["search"] == [], calls["images"])
        check("D: the 3 existing images are byte-identical afterwards",
              all(sha(pD["run"] / "images" / n) == h for n, h in first.items()))

        # ===== 5. during P8: only the missing clips are generated =====
        pE = make_project(tmp, "E")
        orig_search(pE, search_for(pE))
        orig_images(pE)
        orig_audio(pE, fail_after=4)
        wavs = {f.name: sha(f) for f in (pE["run"] / "audio").glob("*.wav")}
        with mock.patch.object(dl.requests, "get", RouteGet(routes)):
            res, calls = cont(pE)
        check("E: P8 resumes with 4 TTS calls; no image call, no search",
              res["exit"] == 0 and len(calls["tts"]) == 4 and calls["images"] == [] and calls["search"] == [], calls)
        check("E: the 4 existing WAVs are byte-identical afterwards",
              len(wavs) == 4 and all(sha(pE["run"] / "audio" / n) == h for n, h in wavs.items()))

        # ===== 6. after P9: selection + downloads + P10 only =====
        pF = make_project(tmp, "F")
        orig_search(pF, search_for(pF))
        orig_images(pF)
        orig_audio(pF)
        orig_sync(pF)
        get = RouteGet(routes)
        with mock.patch.object(dl.requests, "get", get):
            res, calls = cont(pF)
        ap = json.loads((job_of(pF) / rv.APPROVALS).read_text(encoding="utf-8"))
        check("F: after P9 only S3/S4 + P10 run (no image, TTS or search call)",
              res["exit"] == 0 and not calls["images"] and not calls["tts"] and not calls["search"], calls)
        check("F: automatic choice recorded (101, 502, 802) and downloads attempted once",
              sorted((d["shot_id"], d["candidate_id"]) for d in ap["decisions"])
              == [("SHOT_001", 101), ("SHOT_005", 502), ("SHOT_008", 802)] and len(get.calls) == 3)

        # ===== 7. during downloading (+ a leftover .part), then a REAL hybrid render =====
        pG = make_project(tmp, "G")
        stG = orig_search(pG, search_for(pG))
        orig_images(pG)
        orig_audio(pG)
        orig_sync(pG)
        selection = auto.plan_selection(pG["run"], pG["root"] / stG["job"], project_root=pG["root"])
        n = {"calls": 0}

        def interrupted_fetch(cand, library_dir=None, **kw):
            n["calls"] += 1
            if n["calls"] > 1:
                raise KeyboardInterrupt("simulated Ctrl-C during the second download")
            return lib.fetch_clip(cand, library_dir, **kw)
        with mock.patch.object(dl.requests, "get", RouteGet(routes)):
            try:
                auto.apply_selection(selection, pG["root"] / stG["job"], project_root=pG["root"], fetch=interrupted_fetch)
            except KeyboardInterrupt:
                pass
        part = pG["root"] / "assets" / "stock_videos" / dl.SOURCE_DIR / "pixabay-502-1280x720.mp4.part"
        part.write_bytes(b"partial download")
        approvals_before = sha(pG["root"] / stG["job"] / rv.APPROVALS)
        lib101 = tree(pG["root"] / "assets" / "stock_videos" / dl.SOURCE_DIR)
        check("G: interrupted download left no selection.json, one clip in the library, a .part file",
              not (pG["root"] / stG["job"] / rv.SELECTION).exists() and part.is_file()
              and sum(1 for k in lib101 if k.endswith(".mp4")) == 1, lib101)
        get = RouteGet(routes)
        with mock.patch.object(dl.requests, "get", get):
            res, calls = cont(pG, real_p10=True)
        qc = json.loads((pG["run"] / "qc_report.json").read_text(encoding="utf-8"))
        va = json.loads((pG["run"] / "visual_assets.json").read_text(encoding="utf-8"))
        rendered = {s["shot_id"]: s["rendered"]["visual"] for s in va["shots"]}
        check("G: approvals reused unchanged (no new decision)", sha(pG["root"] / stG["job"] / rv.APPROVALS) == approvals_before)
        check("G: verified clip 101 reused without HTTP; 502 fetched once; 802 tried once (U1)",
              sorted(u.rsplit("/", 1)[1] for u in get.calls) == ["502_medium.mp4", "802_medium.mp4"], get.calls)
        check("G: abandoned .part removed by the M2 library (never a finished clip)", not part.exists())
        check("G: real hybrid render: QC passed, SHOT_001 + SHOT_005 stock, SHOT_008 AI image",
              res["exit"] == 0 and qc["passed"] and rendered["SHOT_001"] == "stock_video"
              and rendered["SHOT_005"] == "stock_video" and rendered["SHOT_008"] == "generated_image", (res, rendered))
        check("G: report rendered with credits for the two stock shots",
              report_of(pG)["stage"] == "rendered" and report_of(pG)["summary"]["stock_shots"] == ["SHOT_001", "SHOT_005"])

        # ===== 8. after P10, before the copy + report: nothing rendered again, no second copy =====
        edit_info(pG, status="running", final_video_destination=None)
        rep = report_of(pG)
        rep["stage"] = "downloaded"
        (pG["run"] / auto.REPORT).write_text(json.dumps(rep, indent=2), encoding="utf-8")
        video_hash = sha(pG["run"] / "final_video.mp4")
        copies = sorted((pG["root"] / "videos").glob("*/final_video.mp4"))
        res, calls = cont(pG)
        check("after P10: no render, no download, no search; report finalised again",
              res["exit"] == 0 and calls["p10"] == [] and not calls["search"] and report_of(pG)["stage"] == "rendered",
              (res, calls))
        check("after P10: final video unchanged; existing identical copy recorded, not copied again",
              sha(pG["run"] / "final_video.mp4") == video_hash
              and sorted((pG["root"] / "videos").glob("*/final_video.mp4")) == copies
              and info_of(pG)["final_video_destination"] == copies[0].as_posix())

        # ===== 9. after downloads, before P10 (D2: failed download not retried) =====
        pH = make_project(tmp, "H")
        stH = orig_search(pH, search_for(pH))
        orig_images(pH)
        orig_audio(pH)
        orig_sync(pH)
        with mock.patch.object(dl.requests, "get", RouteGet(routes)):
            orig_select(pH, stH)
        prot = {n: sha(job_of(pH) / n) for n in (rv.APPROVALS, rv.SELECTION, sel.CANDIDATES_FILE)}
        get = RouteGet(routes)
        with mock.patch.object(dl.requests, "get", get):
            res, calls = cont(pH)
        check("H: after downloads only P10 runs: zero HTTP (802 not retried, D2), zero search",
              res["exit"] == 0 and get.calls == [] and not calls["search"] and len(calls["p10"]) == 1, get.calls)
        check("H: approvals, selection and candidates unchanged",
              all(sha(job_of(pH) / n) == h for n, h in prot.items()))

        # ===== 10. during P10: failure, then a safe retry; earlier video kept aside (D7) =====
        pI = make_project(tmp, "I")
        stI = orig_search(pI, search_for(pI))
        orig_images(pI)
        orig_audio(pI)
        orig_sync(pI)
        with mock.patch.object(dl.requests, "get", RouteGet(routes)):
            orig_select(pI, stI)
        (pI["run"] / "final_video.mp4").write_bytes(b"older video that never passed QC")
        failing = FakeP10(pI["root"], fail=1)
        res, calls = cont(pI, p10=failing)
        check("I: P10 failure -> exit 1, run failed at Pipeline 10, inputs kept",
              res["exit"] == 1 and info_of(pI)["failed_pipeline"] == "10 Video Assembly & QC"
              and (pI["run"] / "images").is_dir(), res)
        aside = sorted(pI["run"].glob("final_video-before-continue-*.mp4"))
        check("I: the unaccepted final_video.mp4 was kept aside first (D7)",
              aside and aside[0].read_bytes() == b"older video that never passed QC")
        res, calls = cont(pI, p10=failing)
        check("I: retry continues from P10 only and completes", res["exit"] == 0 and len(calls["p10"]) == 2
              and not calls["images"] and not calls["tts"] and not calls["search"], (res, calls))

        # ===== 11. all downloads fail -> image-only render (AI images) =====
        pJ = make_project(tmp, "J")
        orig_search(pJ, search_for(pJ))
        orig_images(pJ)
        orig_audio(pJ)
        orig_sync(pJ)
        with mock.patch.object(dl.requests, "get", RouteGet({})):
            res, calls = cont(pJ)
        check("J: every download failed -> P10 image-only (no stock job), run completed",
              res["exit"] == 0 and calls["p10"][0]["stock"] is None and report_of(pJ)["stage"] == "rendered", calls["p10"])

        # ===== 12. image-only (off) run interrupted in P8 -> REAL render =====
        pK = make_project(tmp, "K", mode="off")
        orig_images(pK)
        orig_audio(pK, fail_after=5)
        res, calls = cont(pK, real_p10=True)
        qc = json.loads((pK["run"] / "qc_report.json").read_text(encoding="utf-8"))
        check("K: image-only continuation: 3 TTS calls, no search, real QC passed, no stock files",
              res["exit"] == 0 and len(calls["tts"]) == 3 and not calls["search"] and qc["passed"]
              and "stock_video" not in qc and not (pK["run"] / "stock_plan.json").exists()
              and not (pK["run"] / auto.REPORT).exists(), (res, calls))

        # ===== safe stops: nothing written, no call =====
        def refused(p, label, want, **kw):
            before = tree(p["root"])
            res, calls = cont(p, **kw)
            check(f"stop: {label} -> exit 2, nothing written, no call",
                  res["exit"] == 2 and any(want in x for x in res["problems"]) and tree(p["root"]) == before
                  and not any(calls.values()), res.get("problems"))

        pL = make_project(tmp, "L")
        orig_search(pL, search_for(pL))
        orig_images(pL, fail_after=2)
        shutil.copyfile(BASELINE / "images" / "SHOT_005.jpg", pL["run"] / "images" / "SHOT_005.jpg")
        refused(pL, "orphaned image (no manifest record, D5)", "orphan")
        check("stop: the orphaned image is not touched", sha(pL["run"] / "images" / "SHOT_005.jpg")
              == sha(BASELINE / "images" / "SHOT_005.jpg"))
        pM = make_project(tmp, "M", mode="off")
        orig_images(pM)
        orig_audio(pM, fail_after=2)
        (pM["run"] / "audio" / "SHOT_006.wav").write_bytes(tone_wav(2.0))
        refused(pM, "orphaned WAV (D5)", "orphan")
        (pM["run"] / "audio" / "SHOT_006.wav").write_bytes(b"RIFF truncated")
        refused(pM, "truncated WAV without a record (D5: never overwritten)", "orphan")

        pN = make_project(tmp, "N")
        stN = orig_search(pN, search_for(pN))
        orig_images(pN)
        orig_audio(pN)
        orig_sync(pN)
        corrupt = [("manifest.json", "manifest.json cannot be read"), ("audio_manifest.json", "audio_manifest.json cannot"),
                   ("stock_plan.json", "stock_plan.json cannot"), ("stock_auto_report.json", "stock_auto_report.json cannot"),
                   ("sync_manifest.json", "sync_manifest.json cannot"), ("run_info.json", "run_info.json cannot")]
        for name, want in corrupt:
            keep = (pN["run"] / name).read_bytes()
            (pN["run"] / name).write_text("{corrupt", encoding="utf-8")
            refused(pN, f"corrupt {name}", want)
            (pN["run"] / name).write_bytes(keep)
        for name in (sel.CANDIDATES_FILE,):
            path = pN["root"] / stN["job"] / name
            keep = path.read_bytes()
            path.write_text("{corrupt", encoding="utf-8")
            refused(pN, f"corrupt job {name}", "cannot be used")
            path.write_bytes(keep)
        keep = (pN["run"] / "06_storyboard.json").read_bytes()
        (pN["run"] / "06_storyboard.json").unlink()
        refused(pN, "missing 06_storyboard.json (P1-P6 never rerun)", "not a run folder")
        (pN["run"] / "06_storyboard.json").write_bytes(keep)
        (pN["run"] / "04_video_script.json").rename(pN["run"] / "04_video_script.bak")
        refused(pN, "missing 04_video_script.json", "04_video_script.json is missing")
        (pN["run"] / "04_video_script.bak").rename(pN["run"] / "04_video_script.json")
        sp = json.loads((pN["run"] / "stock_plan.json").read_text(encoding="utf-8"))
        keep = (pN["run"] / "stock_plan.json").read_bytes()
        sp["storyboard_hash"] = "0" * 16
        (pN["run"] / "stock_plan.json").write_text(json.dumps(sp, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
        refused(pN, "stock_plan.json storyboard hash mismatch", "different storyboard")
        (pN["run"] / "stock_plan.json").write_bytes(keep)
        sm = json.loads((pN["run"] / "sync_manifest.json").read_text(encoding="utf-8"))
        keep = (pN["run"] / "sync_manifest.json").read_bytes()
        sm["storyboard_hash"] = "f" * 16
        (pN["run"] / "sync_manifest.json").write_text(json.dumps(sm), encoding="utf-8")
        refused(pN, "sync_manifest.json storyboard hash mismatch", "different storyboard")
        (pN["run"] / "sync_manifest.json").write_bytes(keep)
        raw = json.loads(keep_board := (pN["run"] / "06_storyboard.json").read_text(encoding="utf-8"))
        raw["shots"][1]["image_prompt"] += " (edited after the images)"
        (pN["run"] / "06_storyboard.json").write_text(json.dumps(raw, ensure_ascii=False, indent=2), encoding="utf-8")
        refused(pN, "storyboard changed after the run (mismatched hashes / prompts)", "different")
        (pN["run"] / "06_storyboard.json").write_text(keep_board, encoding="utf-8")
        ri = info_of(pN)
        edit_info(pN, configuration={**ri["configuration"], "image_model": "some-other-model"})
        refused(pN, "image model changed since the run", "changed since the run")
        edit_info(pN, configuration=ri["configuration"])
        edit_info(pN, end_time=None)
        refused(pN, "hard-killed run without --confirm-stopped (D4)", "--confirm-stopped")
        st = cr.inspect_run(pN["run"], project_root=pN["root"], confirm_stopped=True)
        check("D4: with confirm_stopped the same run is accepted", st["todo"][0] == "S3-S4", st["todo"])
        edit_info(pN, end_time="2026-12-05T10:06:00")
        (pN["run"] / cr.LOCK).write_text(json.dumps({"pid": os.getpid(), "host": socket.gethostname(),
                                                    "created_epoch": time.time()}), encoding="utf-8")
        before = tree(pN["root"])
        res = cr.execute(pN["run"], project_root=pN["root"])
        check("parallel continuation: a live lock refuses (exit 2), lock kept, nothing else written",
              res["exit"] == 2 and "never taken over" in res["problems"][0] and tree(pN["root"]) == before, res)
        (pN["run"] / cr.LOCK).unlink()

        # D3: a recorded choice that the rules would now change is never swapped
        rv.decide(pN["root"] / stN["job"], "SHOT_001:101", "approved", project_root=pN["root"])
        shot1 = next(s for s in pN["raw"]["shots"] if s["shot_id"] == "SHOT_001")
        auto.add_rejection(pixabay_id=101, shot=sel._shot_snapshot(shot1), run=f"output/{RUN_NAME}",
                           storyboard=f"output/{RUN_NAME}/06_storyboard.json", shot_id="SHOT_001",
                           reason="seen by eye after the interruption", project_root=pN["root"])
        refused(pN, "D3: approved clip now visually rejected -> never swapped", "never swapped silently")

        # completed run whose outputs went missing: refused, never regenerated
        (pA["run"] / "final_video.mp4").rename(pA["run"] / "final_video.hidden")
        refused(pA, "completed run with a missing output", "says the run is completed")
        (pA["run"] / "final_video.hidden").rename(pA["run"] / "final_video.mp4")

        # ===== CLI (tools/continue_stock_run.py) =====
        sys.path.insert(0, str(ROOT / "tools"))
        import continue_stock_run as tool
        with mock.patch.object(rv, "PROJECT_ROOT", pA["root"]):
            code_done = tool.main([str(pA["run"]), "--dry-run"])
            code_bad = tool.main([str(pL["run"])])
        check("CLI: --dry-run on a complete run exits 0; an orphan stops with exit 2",
              code_done == 0 and code_bad == 2, (code_done, code_bad))
        for x in stack:
            x.stop()

    # ===== global guarantees =====
    after_real = {k: [tree(f) for f in v] for k, v in real.items()}
    for k in real:
        check(f"real {k} unchanged (SHA-256 of every file)", before_real[k] == after_real[k])
    check("no network access, no text model created, no real image/TTS/search client",
          no_net.call_count == 0 and not llm_inits, no_net.call_args_list)
    check("Pipelines 1-5 modules never imported; Pipeline 6 only for P10's split_sentences helper, its chain never built",
          not any(m in sys.modules for m in ("pipelines.video_requirements", "pipelines.research_planning",
                                             "pipelines.research_report", "pipelines.script_generation",
                                             "pipelines.visual_style_guide")) and not chain_calls)
    src = (ROOT / "pipelines" / "stock_run_continuation.py").read_text(encoding="utf-8") + TOOL.read_text(encoding="utf-8")
    check("continuation code never quarantines or deletes folders (D5)",
          "quarantine" not in src.replace("never quarantined", "") and "rmtree" not in src and "os.remove" not in src)
    resume = (ROOT / "tools" / "resume_run.py").read_text(encoding="utf-8")
    check("tools/resume_run.py still image-only (no stock code)", "stock" not in resume.lower())
    diff = subprocess.run(["git", "diff", "--stat", "HEAD", "--", "main.py", "tools/resume_run.py",
                           "tools/render_stock_video.py", "pipelines/stock_video_search.py",
                           "pipelines/stock_video_selector.py", "pipelines/stock_video_review.py",
                           "pipelines/stock_video_downloader.py", "pipelines/stock_video_library.py",
                           "pipelines/stock_video_integration.py", "pipelines/video_assembly.py",
                           "pipelines/stock_shot_classifier.py", "pipelines/stock_review_advisory.py",
                           "pipelines/stock_auto_selection.py", "pipelines/image_generation.py",
                           "pipelines/audio_generation.py", "pipelines/shot_synchronization.py",
                           "assets/stock_review/visual_rejections.json"],
                          cwd=ROOT, capture_output=True, text=True).stdout.strip()
    check("main.py, resume_run.py, M1-M4-C and P7-P10 code unchanged (git diff)", diff == "", diff)
    return results


def main():
    results = checks()
    for name, ok, detail in results:
        print(f"  [{'PASS' if ok else 'FAIL'}] {name}" + ("" if ok or detail in ("", None) else f"\n         {str(detail)[:600]}"))
    passed = sum(ok for _, ok, _ in results)
    print(f"{passed}/{len(results)} checks passed")
    sys.exit(0 if passed == len(results) else 1)


if __name__ == "__main__":
    main()
