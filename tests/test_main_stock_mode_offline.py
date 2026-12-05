"""Offline end-to-end tests for M4-C in main.py (STOCK_MODE "off" | "auto").

Each case runs a real main.py (copied into a temporary project) in a subprocess with:
replayed P1-P6 outputs from the baseline rainbow run, a replayed baseline JPEGs as the
Gemini image result and fake TTS tones (P7/P8), real local FFmpeg for P10, a fake Pixabay search and fake CDN
downloads serving synthetic FFmpeg clips. Sockets are blocked; no API is called.

  1. Image-only byte identity: the pre-M4-C main.py (tests/fixtures/main_pre_m4c.py.txt)
     and the new main.py with STOCK_MODE = "off" produce identical outputs (final video,
     QC report, manifests, images, audio...); only timestamps / run names may differ.
  2. Auto hybrid run: SHOT_001 stock, SHOT_005 stock after a registry rejection,
     SHOT_008 download failure -> AI image (U1); QC passed; report + credits.
  3. D7: a Pixabay quota error stops the run after P6 with outputs kept, key never shown.
  4. Startup: unknown STOCK_MODE and a failed auto preflight exit before any folder.
Run from the project root (takes several minutes: four FFmpeg renders):
    python -m tests.test_main_stock_mode_offline
"""

import hashlib
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
from pathlib import Path

from pipelines import stock_auto_selection as a
from pipelines import stock_video_downloader as dl
from pipelines import stock_video_selector as sel
from tests.test_stock_auto_selection_offline import FULL, RAIN, SPRAY
from tests.test_stock_video_integration_offline import make_clip
from tests.test_stock_video_selection_job_offline import hit

ROOT = Path(__file__).resolve().parents[1]
BASELINE = ROOT / "output" / "run-20261204-172815"
OLD_MAIN = ROOT / "tests" / "fixtures" / "main_pre_m4c.py.txt"
KEY = "TEST-PIXABAY-KEY-5c4b3a"
TOPIC = "How rainbows form (offline replay)"

RUNNER = r'''
import builtins, json, os, runpy, socket, sys
from pathlib import Path
cfg = json.loads(Path(sys.argv[1]).read_text(encoding="utf-8"))
sys.path.insert(0, cfg["root"])
os.chdir(cfg["project"])
result = {"exit": 0, "message": None, "search_calls": [], "get_calls": [], "net": 0}

def no_net(*a, **k):
    result["net"] += 1
    raise AssertionError("network access attempted")

socket.socket.connect = no_net
import requests
requests.Session.request = no_net
import langchain_google_genai

class FakeLLM:
    def __init__(self, *a, **k):
        pass

langchain_google_genai.ChatGoogleGenerativeAI = FakeLLM
from schemas.video_requirements_schema import VideoRequirements
from schemas.research_schema import ResearchPlan
from schemas.research_report_schema import ResearchReport
from schemas.script_schema import VideoScript
from schemas.visual_style_guide_schema import VisualStyleGuide
from schemas.storyboard_schema import Storyboard
import pipelines.video_requirements as p1, pipelines.research_planning as p2, pipelines.research_report as p3
import pipelines.script_generation as p4, pipelines.visual_style_guide as p5, pipelines.storyboard_generation as p6
import pipelines.image_generation as ig, pipelines.audio_generation as ag
from tests.test_shot_synchronization_offline import FakeTTS

class Chain:
    def __init__(self, model):
        self.model = model
    def invoke(self, _):
        return self.model

def replay(cls, name):
    data = json.loads((Path(cfg["baseline"]) / name).read_text(encoding="utf-8"))
    return lambda *a, **k: Chain(cls.model_validate(data))

p1.create_video_requirements_chain = replay(VideoRequirements, "01_video_requirements.json")
p2.create_research_planning_chain = replay(ResearchPlan, "02_research_plan.json")
p3.create_research_report_chain = replay(ResearchReport, "03_research_report.json")
p4.create_script_generation_chain = replay(VideoScript, "04_video_script.json")
p5.create_visual_style_guide_chain = replay(VisualStyleGuide, "05_visual_style_guide.json")
p6.create_storyboard_chain = replay(Storyboard, "06_storyboard.json")
class ReplayImages:
    """Returns the baseline run's real JPEGs in shot order (the synthetic test PNG makes
    FFmpeg's effect filters extremely slow, so real images are replayed instead)."""
    def __init__(self):
        self.files = sorted((Path(cfg["baseline"]) / "images").glob("SHOT_*.jpg"))
        self.calls = 0
    def __call__(self, prompt):
        self.calls += 1
        return self.files[self.calls - 1].read_bytes()

ig.image_generator = lambda *a, **k: ReplayImages()
ag.tts_generator = lambda *a, **k: FakeTTS(cfg["durations"])
builtins.input = lambda *a, **k: cfg["topic"]
from pipelines import stock_video_search as m1, stock_video_review as rv, stock_video_downloader as dl
m1.PROJECT_ROOT = Path(cfg["project"]).resolve()
rv.PROJECT_ROOT = Path(cfg["project"]).resolve()
if cfg.get("hits") is not None:
    from tests.test_stock_video_selection_job_offline import FakeSearch
    from tests.test_stock_video_review_offline import RouteGet
    errors = {q: m1.PixabayRateLimitError(msg) for q, msg in cfg.get("errors", {}).items()}
    fake = FakeSearch(hits=cfg["hits"], errors=errors)
    m1.search_videos = fake
    get = RouteGet({u: Path(f).read_bytes() for u, f in cfg["routes"].items()})
    dl.requests.get = get
try:
    runpy.run_path("main.py", run_name="__main__")
except SystemExit as exc:
    result["exit"] = exc.code if isinstance(exc.code, int) else (0 if exc.code is None else 1)
    result["message"] = None if isinstance(exc.code, int) or exc.code is None else str(exc.code)
finally:
    if cfg.get("hits") is not None:
        result["search_calls"] = [c["query"] for c in fake.calls]
        result["get_calls"] = list(get.calls)
    result["m4_loaded"] = "pipelines.stock_auto_selection" in sys.modules
    Path(cfg["result"]).write_text(json.dumps(result), encoding="utf-8")
'''


def tree(folder: Path) -> dict:
    return {p.relative_to(folder).as_posix(): p for p in sorted(folder.rglob("*")) if p.is_file()} if folder.exists() else {}


def run_main(tmp: Path, name: str, source: str, *, env_key=KEY, hits=None, routes=None, errors=None,
             registry_entries=()) -> tuple[Path, dict, subprocess.CompletedProcess]:
    project = tmp / name
    project.mkdir(parents=True)
    (project / "main.py").write_text(source, encoding="utf-8")
    for e in registry_entries:
        a.add_rejection(project_root=project, **e)
    sync = json.loads((BASELINE / "sync_manifest.json").read_text(encoding="utf-8"))
    cfg = {"root": str(ROOT), "project": str(project), "baseline": str(BASELINE), "topic": TOPIC,
           "durations": [s["audio_duration_seconds"] for s in sync["shots"]], "result": str(tmp / f"{name}.json"),
           "hits": hits, "routes": routes or {}, "errors": errors or {}}
    (tmp / f"{name}.cfg.json").write_text(json.dumps(cfg), encoding="utf-8")
    (tmp / "runner.py").write_text(RUNNER, encoding="utf-8")
    env = dict(os.environ, PYTHONIOENCODING="utf-8", GOOGLE_API_KEY="offline-dummy", PIXABAY_API_KEY=env_key)
    proc = subprocess.run([sys.executable, str(tmp / "runner.py"), str(tmp / f"{name}.cfg.json")], cwd=project,
                          env=env, capture_output=True, text=True, encoding="utf-8", errors="replace", timeout=900,
                          stdin=subprocess.DEVNULL)
    res = json.loads((tmp / f"{name}.json").read_text(encoding="utf-8")) if (tmp / f"{name}.json").is_file() else {}
    return project, res, proc


def run_dir(project: Path) -> Path | None:
    runs = sorted((project / "output").glob("run-*"))
    return runs[0] if runs else None


TS = re.compile(r"\d{4}-\d{2}-\d{2}[T ]\d{2}:\d{2}:\d{2}(\.\d+)?([+-]\d{2}:\d{2}|Z)?")


def normalise(text: str, run_name: str, project: Path) -> str:
    text = text.replace(run_name, "RUN").replace(str(project), "PROJECT").replace(project.as_posix(), "PROJECT")
    text = text.replace(str(project).replace("\\", "\\\\"), "PROJECT")
    # the two temporary project folders (.../tmpXXXX/old vs .../tmpXXXX/new), in any spelling
    text = re.sub(r"tmp[A-Za-z0-9_]+[\\/]+(old|new)(?=[\\/])", "PROJECT", text)
    return TS.sub("TS", text)


def checks():
    results = []

    def check(name, ok, detail=""):
        results.append((name, bool(ok), detail))

    real_before = {p: hashlib.sha256(p.read_bytes()).hexdigest() for p in sorted(BASELINE.rglob("*")) if p.is_file()}
    real_registry = (ROOT / "assets" / "stock_review" / "visual_rejections.json").read_bytes()
    new_source = (ROOT / "main.py").read_text(encoding="utf-8")
    check("main.py default is STOCK_MODE = \"off\"", 'STOCK_MODE = "off"  # "off" | "auto"' in new_source)

    with tempfile.TemporaryDirectory() as td:
        tmp = Path(td)

        # ================= 1. image-only byte identity =================
        old_p, old_r, old_proc = run_main(tmp, "old", OLD_MAIN.read_text(encoding="utf-8"))
        new_p, new_r, new_proc = run_main(tmp, "new", new_source)
        old_run, new_run = run_dir(old_p), run_dir(new_p)
        check("pre-M4-C main.py completed (exit 0)", old_r.get("exit") == 0 and old_run, old_proc.stderr[-800:])
        check("new main.py (off) completed (exit 0)", new_r.get("exit") == 0 and new_run, new_proc.stderr[-800:])
        if old_run and new_run:
            to, tn = tree(old_run), tree(new_run)
            check("off: same set of run files as before M4-C", sorted(to) == sorted(tn), sorted(set(to) ^ set(tn)))
            exact, normalised, differ = [], [], []
            for rel in sorted(set(to) & set(tn)):
                bo, bn = to[rel].read_bytes(), tn[rel].read_bytes()
                if bo == bn:
                    exact.append(rel)
                elif normalise(bo.decode("utf-8", "replace"), old_run.name, old_p) == \
                        normalise(bn.decode("utf-8", "replace"), new_run.name, new_p):
                    normalised.append(rel)
                else:
                    lo = normalise(bo.decode("utf-8", "replace"), old_run.name, old_p).splitlines()
                    ln = normalise(bn.decode("utf-8", "replace"), new_run.name, new_p).splitlines()
                    import difflib
                    lines = [x for x in difflib.unified_diff(lo, ln, lineterm="", n=0) if x[:1] in "+-" and x[:3] not in ("+++", "---")]
                    differ.append(rel)
                    print(f"   DIFF {rel}:")
                    for x in lines[:20]:
                        print("      " + x[:200])
            check("off: final_video.mp4 byte-identical", "final_video.mp4" in exact)
            check("off: images, audio, clips, subtitles, sync, effects plan, QC report byte-identical",
                  all(r in exact for r in ("qc_report.json", "sync_manifest.json", "effects_plan.json", "subtitles.json"))
                  and all(r in exact for r in to if r.startswith(("images/", "audio/", "clips/"))),
                  [r for r in to if r not in exact])
            check("off: every other file identical after removing timestamps and run names", differ == [], differ)
            print(f"   identity: {len(exact)} files byte-identical; only timestamps/run names differ in {normalised}")
            ri = json.loads((tn["run_info.json"]).read_text(encoding="utf-8"))
            check("off: run_info has no stock entries", "stock" not in ri and "stock_mode" not in ri["configuration"])
            check("off: no stock_plan.json, report or visual_assets.json",
                  not any(r in tn for r in ("stock_plan.json", a.REPORT, "visual_assets.json")))
            check("off: no stock job folder, library or registry created",
                  [p.name for p in (new_p / "output").iterdir()] == [new_run.name] and not (new_p / "assets").exists())
            check("off: M4 module never imported", new_r.get("m4_loaded") is False)
            vo = sorted((old_p / "videos").rglob("final_video.mp4"))
            vn = sorted((new_p / "videos").rglob("final_video.mp4"))
            check("off: published videos/<topic>/final_video.mp4 identical",
                  len(vo) == len(vn) == 1 and vo[0].read_bytes() == vn[0].read_bytes()
                  and vo[0].relative_to(old_p) == vn[0].relative_to(new_p))

        # ================= 2. auto hybrid run =================
        auto_source = new_source.replace('STOCK_MODE = "off"  # "off" | "auto"', 'STOCK_MODE = "auto"  # "off" | "auto"', 1)
        board = json.loads((BASELINE / "06_storyboard.json").read_text(encoding="utf-8"))
        shots = {s["shot_id"]: s for s in board["shots"]}
        q = {sid: sel.build_query(shots[sid]) for sid in ("SHOT_001", "SHOT_005", "SHOT_008")}
        hits = {q["SHOT_001"]: [hit(101, RAIN, downloads=90000), hit(102, RAIN + ", desert", downloads=100)],
                q["SHOT_005"]: [hit(501, SPRAY, downloads=90000), hit(502, SPRAY, downloads=100)],
                q["SHOT_008"]: [hit(802, FULL)]}
        ffmpeg, _ = dl.find_tools()
        media = tmp / "media"
        media.mkdir()
        routes = {f"https://cdn.pixabay.com/video/{cid}_medium.mp4": str(media / f"{cid}.mp4")
                  for cid in (101, 102, 501, 502)}
        for cid, pattern in ((101, "testsrc"), (102, "testsrc"), (501, "smptebars"), (502, "rgbtestsrc")):
            make_clip(media / f"{cid}.mp4", ffmpeg, 1280, 720, 20, pattern)
        rejection = {"pixabay_id": 501, "shot": sel._shot_snapshot(shots["SHOT_005"]), "run": "output/earlier-run",
                     "storyboard": "output/earlier-run/06_storyboard.json", "shot_id": "SHOT_005",
                     "reason": "watched: hose spray without a rainbow", "source": "manual"}
        ap, ar, aproc = run_main(tmp, "auto", auto_source, hits=hits, routes=routes, registry_entries=[rejection])
        arun = run_dir(ap)
        check("auto: run completed (exit 0)", ar.get("exit") == 0 and arun, aproc.stderr[-1500:])
        if arun:
            ri = json.loads((arun / "run_info.json").read_text(encoding="utf-8"))
            qc = json.loads((arun / "qc_report.json").read_text(encoding="utf-8"))
            va = json.loads((arun / "visual_assets.json").read_text(encoding="utf-8"))
            rep = json.loads((arun / a.REPORT).read_text(encoding="utf-8"))
            vis = {s["shot_id"]: (s["rendered"]["visual"], (s.get("stock") or {}).get("pixabay_id"), s["planned"]["reason"])
                   for s in va["shots"]}
            check("auto: run_info completed, stock stages recorded",
                  ri["status"] == "completed" and ri["configuration"]["stock_mode"] == "auto"
                  and ri["stock"]["stages"] == {"S1-S2 classify + search": "completed", "S3-S4 select + download": "completed"})
            check("auto: one search per selected shot, no retry", ar["search_calls"] == [q["SHOT_001"], q["SHOT_005"], q["SHOT_008"]])
            check("auto: QC passed", qc["passed"], [c for c in qc["checks"] if not c["passed"]])
            check("auto: SHOT_001 rendered from stock 101; SHOT_005 from 502 (501 visually rejected); "
                  "SHOT_008 AI image after the failed download (U1)",
                  vis["SHOT_001"][:2] == ("stock_video", 101) and vis["SHOT_005"][:2] == ("stock_video", 502)
                  and vis["SHOT_008"][0] == "generated_image" and vis["SHOT_008"][2] == "stock_status_failed", vis)
            check("auto: other shots are AI images", all(v[0] == "generated_image" for k, v in vis.items()
                                                         if k not in ("SHOT_001", "SHOT_005")))
            check("auto: only chosen clips fetched (101, 502, 802 attempted once)",
                  sorted(u.rsplit("/", 1)[1] for u in ar["get_calls"]) == ["101_medium.mp4", "502_medium.mp4", "802_medium.mp4"],
                  ar["get_calls"])
            check("auto: report finalised (stage rendered, stock shots SHOT_001/005, SHOT_008 fallback)",
                  rep["stage"] == "rendered" and rep["summary"]["stock_shots"] == ["SHOT_001", "SHOT_005"]
                  and next(s for s in rep["shots"] if s["shot_id"] == "SHOT_008")["fallback"] == "download_failed")
            r5 = next(s for s in rep["shots"] if s["shot_id"] == "SHOT_005")
            check("auto: report records the registry rejection and the reason for choosing 502",
                  r5["candidates"][0]["outcome"] == "rejected_visual" and "rejected_visual" in r5["selection_reason"])
            check("auto: credits for the stock clips (report and visual_assets)",
                  all(s["credit"] and s["credit"]["license"] for s in rep["shots"] if s["final_visual"] == "stock_video")
                  and all(s["stock"].get("contributor") for s in va["shots"] if s["rendered"]["visual"] == "stock_video"))
            check("auto: final video published to videos/<topic>/", ri["final_video_destination"]
                  and (ap / "videos").exists() and list((ap / "videos").rglob("final_video.mp4")))
            check("auto: stock_plan.json written", (arun / "stock_plan.json").is_file())
            leaked = [p.as_posix() for p in ap.rglob("*") if p.is_file() and p.suffix in (".json", ".txt", ".html")
                      and KEY in p.read_text(encoding="utf-8", errors="replace")]
            check("auto: API key not in any project file or the console", not leaked and KEY not in aproc.stdout + aproc.stderr, leaked)
            check("auto: no network access", ar["net"] == 0)

        # ================= 3. D7: search error stops the run =================
        dp, dr, dproc = run_main(tmp, "d7", auto_source, hits={}, errors={
            q["SHOT_001"]: f"429 Too Many Requests: https://pixabay.com/api/videos/?key={KEY}&q=rainbow"})
        drun = run_dir(dp)
        if drun:
            ri = json.loads((drun / "run_info.json").read_text(encoding="utf-8"))
            console = (drun / "run_console.txt").read_text(encoding="utf-8")
            check("D7: exit code 1, status failed at 'S2 Stock Search (M4)'",
                  dr.get("exit") == 1 and ri["status"] == "failed" and ri["failed_pipeline"] == "S2 Stock Search (M4)", ri.get("error"))
            check("D7: P1-P6 outputs kept; P7 never started (no images, no audio)",
                  all((drun / f"0{i}_{n}.json").is_file() for i, n in ((1, "video_requirements"), (6, "storyboard")))
                  and not (drun / "images").exists() and not (drun / "audio").exists()
                  and ri["pipelines"]["7 Image Generation"]["status"] == "not started")
            check("D7: exactly one search call, no retry", dr["search_calls"] == [q["SHOT_001"]])
            check("D7: clear message in the console; key never printed or stored",
                  "Stock search FAILED" in console and "D7" in console and KEY not in console
                  and KEY not in json.dumps(ri) and KEY not in dproc.stdout + dproc.stderr)
            check("D7: end_time saved (run_info finalised)", ri["end_time"])
        else:
            check("D7: run folder created", False, dproc.stderr[-800:])

        # ================= 4. startup checks =================
        bp, br, _ = run_main(tmp, "badmode", new_source.replace('STOCK_MODE = "off"', 'STOCK_MODE = "review"', 1))
        check("unknown STOCK_MODE exits before any folder", br.get("exit") == 1 and "STOCK_MODE must be" in (br.get("message") or "")
              and not (bp / "output").exists(), br)
        pp, pr, _ = run_main(tmp, "nokey", auto_source, env_key="", hits={})
        check("auto preflight without PIXABAY_API_KEY exits before any folder or API call",
              pr.get("exit") == 1 and "PIXABAY_API_KEY is not set" in (pr.get("message") or "")
              and not (pp / "output").exists() and pr["search_calls"] == [], pr)

    check("baseline run unchanged", real_before == {p: hashlib.sha256(p.read_bytes()).hexdigest()
                                                    for p in sorted(BASELINE.rglob("*")) if p.is_file()})
    check("real visual-rejection registry unchanged",
          (ROOT / "assets" / "stock_review" / "visual_rejections.json").read_bytes() == real_registry)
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
