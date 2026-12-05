"""M4-D: continue an interrupted run from its saved state (STOCK_MODE "auto" or image-only).

`inspect_run` reads and checks everything on disk (no API calls, writes nothing) and
`plan_steps` says what is complete and what still has to run. `execute` then runs ONLY
the unfinished stages, reusing the existing building blocks unchanged:

  P7  generate_images  - only missing/broken images (existing skip logic), recorded provider
  P8  generate_audio   - only missing/broken clips (existing skip logic), recorded voice/model
  P9  synchronize      - local; rewrites sync_manifest.json only if its content changed
  S1/S2 (auto)  M4-C main_search   - only when no valid job is bound to the run (M1 cache first)
  S3/S4 (auto)  M4-C main_select   - only when selection.json is missing; saved approvals win
  P10 assemble_video   - local; only when no QC-passed video matches the current state
  publish              - copy to videos/<topic>/ unless an identical copy is already there

Never repeated: P1-P6 (no text model is created or called), finished images/WAVs,
a valid search job, recorded approvals and downloads (D2: a failed download stays an AI
image), a QC-passed render. Safe stops (exit 2, nothing written) for: missing or corrupt
saved state, mismatched storyboard hashes, orphaned images/WAVs (D5: never quarantined,
deleted, overwritten or regenerated), changed provider settings, a run that may still be
running (D4: needs confirm_stopped), and a recorded clip choice the rules would now change
(D3: never swapped silently). Completed outputs are hashed before and checked after.

tools/resume_run.py stays image-only (it must not be used for STOCK_MODE "auto" runs).
"""
import json
import os
import shutil
import socket
import time
import traceback
from datetime import datetime, timezone
from pathlib import Path

from pipelines import audio_generation as ag
from pipelines import image_generation as ig
from pipelines import shot_synchronization as syn
from pipelines import stock_auto_selection as auto
from pipelines import stock_shot_classifier as cls
from pipelines import stock_video_downloader as dl
from pipelines import stock_video_integration as si
from pipelines import stock_video_library as lib
from pipelines import stock_video_review as rv
from pipelines import stock_video_search as m1
from pipelines import stock_video_selector as sel
from pipelines.video_assembly import assemble_video
from schemas.research_report_schema import ResearchReport
from schemas.research_schema import ResearchPlan
from schemas.script_schema import VideoScript
from schemas.storyboard_schema import Storyboard
from schemas.video_requirements_schema import VideoRequirements
from schemas.visual_style_guide_schema import VisualStyleGuide

CONTINUER_VERSION = "m4d-1"
LOCK = ".continuation.lock"
ENVIRONMENT_EFFECTS = True          # D6: main.py default; an existing effects_plan.json is used unchanged
PIPELINES = ["1 Video Requirements", "2 Research Planning", "3 Research Report",
             "4 Script Generation", "5 Visual Style Guide", "6 Storyboard Generation",
             "7 Image Generation", "8 Audio Generation", "9 Shot Synchronization",
             "10 Video Assembly & QC"]
SAVED_OUTPUTS = (("01_video_requirements.json", VideoRequirements), ("02_research_plan.json", ResearchPlan),
                 ("03_research_report.json", ResearchReport), ("04_video_script.json", VideoScript),
                 ("05_visual_style_guide.json", VisualStyleGuide), ("06_storyboard.json", Storyboard))
CONFIG_KEYS = ("generate_images", "image_provider", "image_model", "generate_audio", "tts_provider",
               "tts_model", "tts_voice", "assemble_video")
STEP_ORDER = ("S1-S2", "P7", "P8", "P9", "S3-S4", "P10", "publish", "report")
REPORT_DONE_STAGES = ("downloaded", "rendered")
WINDOWS_RESERVED_NAMES = {"con", "prn", "aux", "nul", *(f"com{i}" for i in range(1, 10)),
                          *(f"lpt{i}" for i in range(1, 10))}


class ContinuationRefused(Exception):
    """The run cannot be continued safely; `problems` lists every reason. Nothing was written."""

    def __init__(self, problems):
        self.problems = list(problems)
        super().__init__("continuation refused:\n  - " + "\n  - ".join(self.problems))


# ---------------- small helpers ----------------

def _now() -> str:
    return datetime.now().isoformat(timespec="seconds")


def _sha(path: Path) -> str:
    return lib.sha256_of(path)


def _read_json(path: Path, label: str, problems: list, *, required: bool = True):
    if not path.is_file():
        if required:
            problems.append(f"{label} is missing")
        return None
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError) as exc:
        problems.append(f"{label} cannot be read ({type(exc).__name__}): stopping, nothing was changed")
        return None


def _redact(text) -> str:
    return auto._redact(text)


# ---------------- inspection (local, writes nothing) ----------------

def _orphans(run: Path, folder: str, manifest_shots: dict, ids: set) -> list[str]:
    """Files in images/ or audio/ that no manifest entry points to (D5: safe stop)."""
    out = []
    d = run / folder
    if not d.is_dir():
        return out
    for f in sorted(p for p in d.iterdir() if p.is_file()):
        stem = f.name.split(".")[0]
        if stem not in ids and not stem.startswith("SHOT_"):
            continue                                    # unrelated file (e.g. Thumbs.db): ignored
        rel = f"{folder}/{f.name}"
        entry = manifest_shots.get(stem) if isinstance(manifest_shots, dict) else None
        if stem not in ids:
            out.append(f"{rel}: file for a shot that is not in the storyboard")
        elif not isinstance(entry, dict) or entry.get("file") != rel:
            out.append(f"{rel}: no manifest record points to this file (orphan)")
    return out


def _cached(query: str) -> bool:
    """True when M1 would answer this search from its 24 h cache (no API request)."""
    try:
        params = m1.search_params(query, video_type="film", per_page=sel.SEARCH_PER_PAGE)
        path = Path(m1.DEFAULT_CACHE_DIR) / f"{m1.cache_key(params)}.json"
        return m1._cache_read(path, m1.CACHE_TTL_SECONDS, time.time()) is not None
    except Exception:  # noqa: BLE001 - an estimate only
        return False


def _decisions(approvals) -> dict:
    out = {}
    for d in (approvals or {}).get("decisions") or []:
        out.setdefault(d["shot_id"], {"approved": [], "rejected": []})[d["decision"]].append(d["candidate_id"])
    return out


def selection_conflicts(selection: list, approvals, *, downloads_done: bool) -> list[str]:
    """D3: the automatic choice recomputed now must match every recorded decision."""
    dec = _decisions(approvals)
    problems = []
    for s in selection:
        sid, now = s["shot_id"], s["selected"]
        d = dec.get(sid, {"approved": [], "rejected": []})
        if d["approved"]:
            if now != d["approved"][0]:
                problems.append(f"{sid}: clip {d['approved'][0]} was chosen and recorded, but the rules now give "
                                f"{now if now is not None else 'no clip'} (registry, library or timing changed); "
                                "the recorded choice is never swapped silently")
        elif now is not None and now in d["rejected"]:
            problems.append(f"{sid}: clip {now} would be chosen but has a recorded rejection")
        elif now is not None and downloads_done:
            problems.append(f"{sid}: clip {now} would now be chosen, but downloads were already completed "
                            "without it")
    return problems


def _download_estimate(job: Path, candidates: dict, picks: dict, library: Path) -> dict:
    idx = rv.candidate_index(candidates)
    out = {"reuse": [], "fetch": []}
    doc = None
    try:
        doc = lib.load_library(library) if (library / lib.MANIFEST).exists() else None
    except lib.LibraryError:
        doc = None
    for sid, cid in picks.items():
        try:
            plan = dl.plan_download(idx[sid][cid])
            key = lib.library_key(plan["pixabay_id"], plan["width"], plan["height"])
            entry = lib.get_entry(doc, key) if doc else None
            ok = bool(entry and lib.verify_entry(library, entry)[0])
        except Exception:  # noqa: BLE001 - an estimate only
            ok = False
        out["reuse" if ok else "fetch"].append(f"{sid}:{cid}")
    return out


def inspect_run(run_dir, *, project_root=None, confirm_stopped: bool = False) -> dict:
    """Everything known about a run's saved state. Raises ContinuationRefused (writes nothing)."""
    root = rv._root(project_root)
    try:
        run = si.run_path(run_dir, root)
    except si.IntegrationError as exc:
        raise ContinuationRefused(exc.problems) from None
    problems, warnings = [], []
    info = _read_json(run / "run_info.json", "run_info.json", problems)
    if info is not None and not (isinstance(info, dict) and isinstance(info.get("pipelines"), dict)
                                 and isinstance(info.get("completed_pipelines"), list)
                                 and isinstance(info.get("configuration"), dict)):
        problems.append("run_info.json is not a main.py run record (pipelines/configuration missing)")
        info = None
    if problems:
        raise ContinuationRefused(problems)
    config = info["configuration"]
    missing = [k for k in CONFIG_KEYS if k not in config]
    if missing:
        raise ContinuationRefused([f"run_info.json configuration lacks {missing}"])
    mode = config.get("stock_mode", "off")
    if mode not in auto.MODES:
        raise ContinuationRefused([f"unknown stock_mode {mode!r} in run_info.json"])
    if config["generate_images"] and ig.PROVIDERS.get(config["image_provider"], {}).get("model") != config["image_model"]:
        problems.append(f"image provider/model changed since the run ({config['image_provider']} / "
                        f"{config['image_model']}); not continuing with different settings")
    if config["generate_audio"] and ag.PROVIDERS.get(config["tts_provider"], {}).get("model") != config["tts_model"]:
        problems.append(f"TTS provider/model changed since the run ({config['tts_provider']} / "
                        f"{config['tts_model']}); not continuing with different settings")
    if info.get("status") == "running" and info.get("end_time") is None and not confirm_stopped:
        problems.append("run_info.json says the run is still running (no end time). If its process is "
                        "certainly stopped, continue with --confirm-stopped (D4)")

    # P1-P6: saved outputs only (never regenerated)
    models = {}
    for name, schema in SAVED_OUTPUTS:
        data = _read_json(run / name, name, problems)
        if data is None:
            continue
        try:
            models[name] = schema.model_validate(data)
        except Exception as exc:  # noqa: BLE001 - pydantic ValidationError
            problems.append(f"{name} is not valid ({type(exc).__name__}); Pipelines 1-6 cannot be continued "
                            "without new text-model calls: start a new run")
    if problems:
        raise ContinuationRefused(problems)
    board: Storyboard = models["06_storyboard.json"]
    req: VideoRequirements = models["01_video_requirements.json"]
    guide: VisualStyleGuide = models["05_visual_style_guide.json"]
    raw_board = json.loads((run / "06_storyboard.json").read_text(encoding="utf-8"))
    board_hash = syn.storyboard_hash(board)
    ids = {s.shot_id for s in board.shots}
    st = {"root": root, "run": run, "rel": rv._rel(run, root), "info": info, "config": config, "mode": mode,
          "requirements": req, "guide": guide, "storyboard": board, "raw_storyboard": raw_board,
          "board_hash": board_hash, "steps": {}, "warnings": warnings, "estimates": {}}
    steps = st["steps"]

    # P7 images
    if config["generate_images"]:
        n = len(problems)
        man = _read_json(run / "manifest.json", "manifest.json", problems, required=False)
        orphans = _orphans(run, "images", (man or {}).get("shots", {}), ids)
        problems += [f"image {o} (D5: stopping; the file is not touched)" for o in orphans]
        if len(problems) == n:
            plan = ig.plan_images(board, guide, req, run, provider=config["image_provider"])
            if plan["conflicts"]:
                problems.append(f"images made for different prompts: {plan['conflicts']}")
            done = plan["n_generate"] == 0 and not ig.validate_run(run, board, req.orientation)
            steps["P7"] = {"status": "done" if done else "todo", "generate": plan["generate"],
                           "skip": len(plan["skip"]), "cost_usd": plan["estimated_cost_usd"]}
    else:
        steps["P7"] = {"status": "skipped", "reason": "GENERATE_IMAGES was off for this run"}

    # P8 narration
    if config["generate_audio"]:
        n = len(problems)
        man = _read_json(run / ag.MANIFEST_NAME, ag.MANIFEST_NAME, problems, required=False)
        orphans = _orphans(run, "audio", (man or {}).get("shots", {}), ids)
        problems += [f"audio {o} (D5: stopping; the file is not touched)" for o in orphans]
        if len(problems) == n:
            plan = ag.plan_audio(board, run, provider=config["tts_provider"], voice=config["tts_voice"])
            if plan["conflicts"]:
                problems.append(f"audio made for different narration/voice: {plan['conflicts']}")
            done = plan["n_generate"] == 0 and not ag.validate_audio_run(run, board)
            steps["P8"] = {"status": "done" if done else "todo", "generate": plan["generate"],
                           "skip": len(plan["skip"]), "cost_usd": plan["estimated_cost_usd"]}
    else:
        steps["P8"] = {"status": "skipped", "reason": "GENERATE_AUDIO was off for this run"}

    # P9 synchronization
    sync = _read_json(run / syn.SYNC_MANIFEST, syn.SYNC_MANIFEST, problems, required=False)
    sync_ok = (isinstance(sync, dict) and not syn.sync_manifest_problems(sync)
               and sync.get("storyboard_hash") == board_hash)
    if sync is not None and isinstance(sync, dict) and sync.get("storyboard_hash") not in (None, board_hash):
        problems.append("sync_manifest.json was made for a different storyboard (storyboard_hash mismatch)")
    earlier_todo = any(steps.get(k, {}).get("status") == "todo" for k in ("P7", "P8"))
    if not (config["generate_images"] and config["generate_audio"]):
        steps["P9"] = {"status": "skipped", "reason": "images and/or audio not generated"}
    else:
        steps["P9"] = {"status": "done" if sync_ok and not earlier_todo else "todo"}
    if problems:
        raise ContinuationRefused(problems)

    # Stock (auto only)
    if mode == "auto":
        _inspect_stock(st, problems, sync_ready=steps["P9"]["status"] == "done")
    if problems:
        raise ContinuationRefused(problems)

    # P10 render, publish copy, report finalisation
    _inspect_render(st, problems)
    if problems:
        raise ContinuationRefused(problems)
    todo = [k for k in STEP_ORDER if steps.get(k, {}).get("status") == "todo"]
    st["todo"] = todo
    if info.get("status") == "completed" and todo:
        raise ContinuationRefused([f"run_info.json says the run is completed, but {todo} would run again: "
                                   "outputs are missing or changed; stopping"])
    return st


def _inspect_stock(st: dict, problems: list, *, sync_ready: bool) -> None:
    run, root, info, steps = st["run"], st["root"], st["info"], st["steps"]
    plan = _read_json(run / cls.STOCK_PLAN, cls.STOCK_PLAN, problems, required=False)
    if plan is not None:
        bad = cls.validate_stock_plan(plan)
        if bad:
            problems.append(f"{cls.STOCK_PLAN} is invalid: {bad[:3]}")
            return
        if plan.get("storyboard_hash") != st["board_hash"]:
            problems.append(f"{cls.STOCK_PLAN} was made for a different storyboard (storyboard_hash mismatch)")
            return
    report = _read_json(run / auto.REPORT, auto.REPORT, problems, required=False)
    if report is not None and not (isinstance(report, dict) and report.get("schema") == auto.REPORT_SCHEMA):
        problems.append(f"{auto.REPORT} is not a {auto.REPORT_SCHEMA} document")
        return
    jobs = {j for j in ((info.get("stock") or {}).get("job"), (report or {}).get("job")) if j}
    if len(jobs) > 1:
        problems.append(f"run_info.json and {auto.REPORT} name different stock jobs: {sorted(jobs)}")
        return
    job_rel = next(iter(jobs), None)
    stock = {"plan": plan, "report": report, "job": job_rel, "candidates": None, "approvals": None,
             "selection_doc": None, "selection": None}
    st["stock"] = stock
    selected = (plan or {}).get("summary", {}).get("selected")
    searched = report is not None and report.get("stage") in ("searched", "selected", *REPORT_DONE_STAGES)

    if job_rel:
        try:
            job = rv.job_path(root / job_rel, root)
            cand = rv.load_candidates(job)
        except (rv.ReviewError, OSError, ValueError) as exc:
            problems.append(f"stock job {job_rel} cannot be used: {_redact(exc)}")
            return
        if plan is None:
            problems.append(f"stock job {job_rel} is recorded but {cls.STOCK_PLAN} is missing")
            return
        shots = {s.get("shot_id"): s for s in st["raw_storyboard"].get("shots", [])}
        job_ids = [s.get("shot_id") for s in cand["shots"]]
        if cand.get("status") != "complete":
            problems.append(f"stock job {job_rel} did not finish its search (status {cand.get('status')})")
        if cand.get("storyboard") != rv._rel(run / si.STORYBOARD_FILE, root):
            problems.append(f"stock job {job_rel} belongs to another storyboard ({cand.get('storyboard')})")
        if job_ids != selected:
            problems.append(f"stock job {job_rel} shots {job_ids} differ from {cls.STOCK_PLAN} {selected}")
        for s in cand["shots"]:
            if s.get("shot") != sel._shot_snapshot(shots.get(s.get("shot_id")) or {}):
                problems.append(f"stock job {job_rel}: {s.get('shot_id')} was searched for a different shot text")
        if problems:
            return
        try:
            approvals = rv.load_approvals(job, cand)
        except rv.ReviewError as exc:
            problems.append(f"stock job {job_rel}: {exc}")
            return
        selection_doc = _read_json(job / rv.SELECTION, f"{job_rel}/{rv.SELECTION}", problems, required=False)
        if problems:
            return
        if selection_doc is not None and (approvals is None or
                                          selection_doc.get("approvals_updated_at") != approvals.get("updated_at")):
            problems.append(f"stock job {job_rel}: {rv.SELECTION} does not match {rv.APPROVALS} "
                            "(decisions changed after the download)")
            return
        stock.update(job_dir=job, candidates=cand, approvals=approvals, selection_doc=selection_doc)
        if not (report or {}).get("search"):                 # report not yet written: rebuild from the job
            stock["search"] = {"status": cand["status"], "budget": cand.get("search_budget"),
                               "error": cand.get("error"), "summary": cand.get("summary")}

    # S1-S2: a valid recorded job is always reused (never searched again)
    if plan is not None and (job_rel or (searched and not selected)):
        steps["S1-S2"] = {"status": "done", "job": job_rel}
    else:
        if plan is None:
            plan_now = cls.build_stock_plan(st["storyboard"], st["requirements"], run_dir=run, project_root=root)
            selected = plan_now["summary"]["selected"]
        shots = {s.get("shot_id"): s for s in st["raw_storyboard"].get("shots", [])}
        queries = [sel.build_query(shots[sid]) for sid in selected or []]
        cached = sum(1 for q in queries if q and _cached(q))
        steps["S1-S2"] = {"status": "todo", "searches": len(queries), "cached": cached,
                          "api_requests": len(queries) - cached}

    # S3-S4
    if steps["S1-S2"]["status"] == "todo":
        steps["S3-S4"] = {"status": "todo", "reason": "after the search"}
        return
    if not job_rel:
        steps["S3-S4"] = {"status": "done" if report and report.get("stage") != "searched" else "todo",
                          "reason": "no stock job (no shot searched): AI images"}
        return
    downloads_done = stock["selection_doc"] is not None
    from_report = (downloads_done and report is not None and report.get("stage") in REPORT_DONE_STAGES
                   and isinstance(report.get("shots"), list))
    if from_report:
        stock["selection"] = _selection_from_report(report)
        steps["S3-S4"] = {"status": "done", "downloads": stock["selection_doc"].get("status")}
        return
    if not sync_ready:
        steps["S3-S4"] = {"status": "todo", "reason": "after Pipeline 9"}
        return
    selection = auto.plan_selection(run, stock["job_dir"], project_root=root)
    conflicts = selection_conflicts(selection, stock["approvals"], downloads_done=downloads_done)
    if conflicts:
        problems.extend(f"D3: {c}" for c in conflicts)
        return
    stock["selection"] = selection
    picks = {s["shot_id"]: s["selected"] for s in selection if s["selected"] is not None}
    if downloads_done:
        steps["S3-S4"] = {"status": "report", "reason": "downloads finished; only the report is updated"}
    else:
        est = _download_estimate(stock["job_dir"], stock["candidates"], picks, rv.library_path(None, root))
        steps["S3-S4"] = {"status": "todo", "picks": picks, "reuse": est["reuse"], "fetch": est["fetch"]}


def _selection_from_report(report: dict) -> list:
    out = []
    for s in report["shots"]:
        shot = {k: v for k, v in s.items() if k not in ("download", "final_visual", "credit")}
        if shot.get("selected") is not None:
            shot["fallback"] = None
        out.append(shot)
    return out


def _stock_job_used(stock: dict | None):
    if not stock or not stock.get("selection_doc"):
        return None
    return stock["job_dir"] if any(r.get("status") == "selected" for r in stock["selection_doc"]["shots"]) else None


def _inspect_render(st: dict, problems: list) -> None:
    run, info, config, steps = st["run"], st["info"], st["config"], st["steps"]
    earlier = [k for k in ("S1-S2", "P7", "P8", "P9", "S3-S4") if steps.get(k, {}).get("status") in ("todo", "report")]
    final, qc_path = run / "final_video.mp4", run / "qc_report.json"
    qc = _read_json(qc_path, "qc_report.json", problems, required=False)
    if problems:
        return
    if not config["assemble_video"]:
        steps["P10"] = {"status": "skipped", "reason": "ASSEMBLE_VIDEO was off for this run"}
    elif steps["P9"]["status"] == "skipped":
        steps["P10"] = {"status": "skipped", "reason": "no sync_manifest.json"}
    else:
        job = st.get("stock", {}).get("job") if st.get("stock") else None
        used = _stock_job_used(st.get("stock"))
        stock_ok = ((qc or {}).get("stock_video", {}).get("selection_job") == job if used
                    else "stock_video" not in (qc or {}))
        rendered = (isinstance(qc, dict) and qc.get("passed") is True and qc.get("storyboard_hash") == st["board_hash"]
                    and final.is_file() and qc_path.stat().st_mtime >= final.stat().st_mtime and stock_ok)
        steps["P10"] = {"status": "done" if rendered and not earlier else "todo",
                        "keep_aside": final.is_file() and not (rendered and not earlier)}
    # publish copy (only after a QC-passed render)
    if steps["P10"]["status"] == "skipped":
        steps["publish"] = {"status": "skipped"}
    elif steps["P10"]["status"] == "todo":
        steps["publish"] = {"status": "todo", "reason": "after Pipeline 10"}
    else:
        dest = info.get("final_video_destination")
        same = dest and Path(dest).is_file() and _sha(Path(dest)) == _sha(final)
        found = None if same else existing_copy(final, st["root"])
        steps["publish"] = ({"status": "done"} if same else
                            {"status": "todo", "existing": found.as_posix() if found else None})
    if st["mode"] == "auto" and st.get("stock"):
        stage = (st["stock"]["report"] or {}).get("stage")
        p10 = steps["P10"]["status"]
        if p10 == "skipped":                       # as in main.py: no P10, the S3/S4 report is the last one
            steps["report"] = {"status": "skipped", "reason": "no Pipeline 10 render"}
        else:
            steps["report"] = {"status": "done" if stage == "rendered" and p10 == "done" else "todo"}


def existing_copy(final: Path, root: Path) -> Path | None:
    """A videos/*/final_video.mp4 byte-identical to this run's final video (no second copy)."""
    videos = root / "videos"
    if not videos.is_dir() or not final.is_file():
        return None
    size, digest = final.stat().st_size, None
    for p in sorted(videos.glob("*/final_video.mp4")):
        if p.stat().st_size == size:
            digest = digest or _sha(final)
            if _sha(p) == digest:
                return p
    return None


# ---------------- plan ----------------

def plan_steps(st: dict) -> list[dict]:
    out = []
    labels = {"S1-S2": "S1/S2 stock classification + Pixabay search", "P7": "Pipeline 7 images",
              "P8": "Pipeline 8 narration", "P9": "Pipeline 9 synchronization",
              "S3-S4": "S3/S4 automatic clip choice + download", "P10": "Pipeline 10 render + QC",
              "publish": "copy to videos/", "report": "stock_auto_report.json final stage"}
    for k in STEP_ORDER:
        s = st["steps"].get(k)
        if s is None:
            continue
        line = {"step": k, "label": labels[k], "action": "run" if s["status"] in ("todo", "report") else "skip",
                "status": s["status"]}
        if k in ("P7", "P8") and s["status"] == "todo":
            line["detail"] = (f"{len(s['generate'])} to generate {s['generate']}, {s['skip']} reused, "
                              f"estimated ${s['cost_usd']:.4f}")
        elif k == "S1-S2" and s["status"] == "todo":
            line["detail"] = (f"{s['searches']} search(es): {s['cached']} from the 24 h cache, "
                              f"{s['api_requests']} Pixabay API request(s)")
        elif k == "S3-S4" and s["status"] == "todo" and "picks" in s:
            line["detail"] = (f"clips {s['picks'] or 'none'}; reuse {s['reuse'] or 'none'}; "
                              f"download {s['fetch'] or 'none'}")
        elif k == "P10" and s["status"] == "todo" and s.get("keep_aside"):
            line["detail"] = "the existing final_video.mp4 (not QC-accepted for this state) is kept aside first"
        elif k == "publish" and s.get("existing"):
            line["detail"] = f"identical copy already at {s['existing']}: recorded, not copied again"
        elif s.get("reason"):
            line["detail"] = s["reason"]
        out.append(line)
    return out


def format_plan(st: dict) -> str:
    lines = [f"Continuation plan for {st['rel']} (stock mode {st['mode']}, run status "
             f"{st['info'].get('status')}):"]
    for p in plan_steps(st):
        mark = "RUN " if p["action"] == "run" else "skip"
        lines.append(f"  [{mark}] {p['label']}: {p['status']}" + (f" - {p['detail']}" if p.get("detail") else ""))
    lines.append("  Never repeated: Pipelines 1-6 (no text-model call), finished images/WAVs, a valid search "
                 "job, recorded approvals and downloads, a QC-passed render.")
    if not st["todo"]:
        lines.append("  Nothing to do: the run is already complete.")
    return "\n".join(lines)


# ---------------- protection ----------------

def protected_files(st: dict) -> dict:
    """{relative path: sha256} of completed outputs that a continuation must not change."""
    run, steps = st["run"], st["steps"]
    paths = [run / name for name, _ in SAVED_OUTPUTS]
    for key, folder, manifest in (("P7", "images", "manifest.json"), ("P8", "audio", ag.MANIFEST_NAME)):
        if key not in steps or steps[key]["status"] == "skipped":
            continue
        man = json.loads((run / manifest).read_text(encoding="utf-8")) if (run / manifest).is_file() else {"shots": {}}
        todo = set(steps[key].get("generate", []))
        for sid, e in man.get("shots", {}).items():
            if sid not in todo and isinstance(e, dict) and e.get("status") == "ok" and e.get("file"):
                paths.append(run / e["file"])
    if steps.get("P9", {}).get("status") == "done":
        paths.append(run / syn.SYNC_MANIFEST)
    stock = st.get("stock")
    if stock:
        if (run / cls.STOCK_PLAN).is_file() and steps["S1-S2"]["status"] == "done":
            paths.append(run / cls.STOCK_PLAN)
        if stock.get("job_dir"):
            paths.append(stock["job_dir"] / sel.CANDIDATES_FILE)
            if stock.get("selection_doc") is not None:
                paths += [stock["job_dir"] / rv.APPROVALS, stock["job_dir"] / rv.SELECTION]
    if steps.get("P10", {}).get("status") == "done":
        paths += [run / "final_video.mp4", run / "qc_report.json"]
        paths += sorted((run / "clips").glob("*.mp4")) if (run / "clips").is_dir() else []
        if (run / si.VISUAL_ASSETS).is_file():
            paths.append(run / si.VISUAL_ASSETS)
    root = st["root"]
    return {rv._rel(p, root): _sha(p) for p in paths if p.is_file()}


def changed_files(before: dict, root: Path) -> list[str]:
    out = []
    for rel, digest in before.items():
        p = root / rel
        if not p.is_file():
            out.append(f"{rel} (missing)")
        elif _sha(p) != digest:
            out.append(f"{rel} (changed)")
    return out


# ---------------- run lock (one continuation at a time) ----------------

def acquire_lock(run: Path) -> str:
    path = run / LOCK
    token = f"{os.getpid()}-{time.time_ns()}"
    meta = {"token": token, "pid": os.getpid(), "host": socket.gethostname(), "created_epoch": time.time(),
            "created": _now(), "tool": "tools/continue_stock_run.py"}
    for _ in range(2):
        try:
            fd = os.open(path, os.O_CREAT | os.O_EXCL | os.O_WRONLY)
        except FileExistsError:
            try:
                owner = json.loads(path.read_text(encoding="utf-8"))
            except (OSError, ValueError):
                owner = {}
            state = (lib.process_state(owner.get("pid"), owner.get("created_epoch"))
                     if owner.get("host") == socket.gethostname() else lib.UNKNOWN)
            if state != lib.DEAD:
                raise ContinuationRefused([f"another continuation holds {LOCK} (pid {owner.get('pid')}, "
                                           f"{state}); it is never taken over while it may be running"]) from None
            path.unlink(missing_ok=True)                 # owner process has ended: take over
            continue
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            json.dump(meta, f)
        return token
    raise ContinuationRefused([f"could not take {LOCK}"])


def release_lock(run: Path, token: str) -> None:
    path = run / LOCK
    try:
        if json.loads(path.read_text(encoding="utf-8")).get("token") == token:
            path.unlink()
    except (OSError, ValueError):
        pass


# ---------------- publish copy (same rules as main.py) ----------------

def video_folder_name(topic: str, fallback: str, max_length: int = 60) -> str:
    import re
    import unicodedata

    def slug(text: str) -> str:
        ascii_text = unicodedata.normalize("NFKD", text or "").encode("ascii", "ignore").decode()
        return re.sub(r"[^a-z0-9]+", "-", ascii_text.lower()).strip("-")

    name = slug(topic) or slug(fallback) or "video"
    if len(name) > max_length:
        name = name[:max_length].rsplit("-", 1)[0] if "-" in name[:max_length] else name[:max_length]
    name = name.strip("-")
    return f"{name}-video" if name in WINDOWS_RESERVED_NAMES else name


def publish_copy(run: Path, root: Path, topic: str, info: dict) -> None:
    source = run / "final_video.mp4"
    found = existing_copy(source, root)
    if found:
        info["final_video_destination"] = found.as_posix()
        print(f"   🎬 Identical final video already at {found} (not copied again)")
        return
    videos = root / "videos"
    target = tmp = None
    try:
        base = video_folder_name(topic, run.name)
        folder = next(videos / (base if n == 1 else f"{base}-{n}") for n in range(1, 1000)
                      if not (videos / (base if n == 1 else f"{base}-{n}") / "final_video.mp4").exists())
        folder.mkdir(parents=True, exist_ok=True)
        target, tmp = folder / "final_video.mp4", folder / "final_video.mp4.partial"
        shutil.copy2(source, tmp)
        if target.exists():
            raise FileExistsError(f"{target} already exists")
        os.rename(tmp, target)
        info["final_video_destination"] = target.as_posix()
        print(f"   🎬 Final video saved to: {target}")
    except (OSError, StopIteration) as error:
        if tmp is not None:
            tmp.unlink(missing_ok=True)
        info["final_video_destination"] = None
        info["video_copy_error"] = f"{type(error).__name__}: {error}"
        print(f"   ⚠️  Could not copy the final video: {error}. The QC-approved original is intact: {source}")


# ---------------- execution ----------------

def execute(run_dir, *, project_root=None, confirm_stopped: bool = False, image_generator=None,
            tts_generator=None, search=None, fetch=None, expected_todo=None) -> dict:
    """Lock the run, re-inspect, then run only the unfinished stages. Returns
    {"exit": 0 completed / 1 failed or stopped / 2 refused, "status", "todo", "error", "changed"}."""
    root = rv._root(project_root)
    try:
        run = si.run_path(run_dir, root)
        token = acquire_lock(run)
    except (si.IntegrationError, ContinuationRefused) as exc:
        return {"exit": 2, "status": "refused", "problems": getattr(exc, "problems", [str(exc)])}
    try:
        try:
            st = inspect_run(run, project_root=root, confirm_stopped=confirm_stopped)
        except ContinuationRefused as exc:
            return {"exit": 2, "status": "refused", "problems": exc.problems}
        if expected_todo is not None and st["todo"] != list(expected_todo):
            return {"exit": 2, "status": "refused",
                    "problems": [f"the run changed after the plan was shown ({expected_todo} -> {st['todo']})"]}
        if not st["todo"]:
            print("Nothing to do: the run is already complete (nothing was written).")
            return {"exit": 0, "status": "already_complete", "todo": []}
        return _run_steps(st, confirm_stopped=confirm_stopped, image_generator=image_generator,
                          tts_generator=tts_generator, search=search, fetch=fetch)
    finally:
        release_lock(run, token)


def _run_steps(st: dict, *, confirm_stopped, image_generator, tts_generator, search, fetch) -> dict:
    run, root, info, config, steps = st["run"], st["root"], st["info"], st["config"], st["steps"]
    board, guide, req = st["storyboard"], st["guide"], st["requirements"]
    info_path = run / "run_info.json"

    def save():
        tmp = run / "run_info.json.tmp"
        tmp.write_text(json.dumps(info, indent=2, ensure_ascii=False), encoding="utf-8")
        os.replace(tmp, info_path)

    def start(index: int, provider: str):
        info["pipelines"][PIPELINES[index - 1]] = {"status": "running", "provider": provider, "started": _now()}
        save()
        print(f"\n🚀 Continuing Pipeline {index} — {PIPELINES[index - 1].split(' ', 1)[1]}  |  {provider}")

    def finish(index: int, status: str = "completed", output=None, note=None):
        entry = info["pipelines"].setdefault(PIPELINES[index - 1], {})
        entry.update(status=status, finished=_now())
        if output:
            entry["output"] = output
        if note:
            entry["note"] = note
        if status == "completed" and PIPELINES[index - 1] not in info["completed_pipelines"]:
            info["completed_pipelines"].append(PIPELINES[index - 1])
        save()

    before = protected_files(st)
    record = {"started": _now(), "tool": "tools/continue_stock_run.py", "version": CONTINUER_VERSION,
              "previous_status": info.get("status"), "previous_error": info.get("error"),
              "previous_failed_pipeline": info.get("failed_pipeline"), "confirm_stopped": confirm_stopped,
              "plan": [{k: p[k] for k in ("step", "action", "status")} for p in plan_steps(st)],
              "protected_files": len(before)}
    info.setdefault("continuations", []).append(record)
    info.update(status="running", failed_pipeline=None, error=None, end_time=None)
    save()

    stock, stock_state, stock_job = st.get("stock"), None, None
    current = None
    try:
        if stock is not None:
            stock_state = {"run": st["rel"], "plan": stock["plan"], "job": stock["job"],
                           "search": (stock["report"] or {}).get("search") or stock.get("search"),
                           "stage": (stock["report"] or {}).get("stage"),
                           "selection_error": (stock["report"] or {}).get("selection_error")}
            if steps["S1-S2"]["status"] == "todo":
                current = "S2 Stock Search (M4)"
                stock_state = auto.main_search(run, board, req, info, save, project_root=root, search=search)

        if steps["P7"]["status"] == "todo":
            current = PIPELINES[6]
            start(7, f"{config['image_provider']} / {config['image_model']}")
            gen = image_generator or ig.image_generator(config["image_provider"], req.orientation)
            ig.generate_images(board, guide, req, run, gen, provider=config["image_provider"])
            problems = ig.validate_run(run, board, req.orientation)
            if problems:
                raise RuntimeError(f"image check failed: {problems}")
            finish(7, output="images/ + manifest.json")
        if steps["P8"]["status"] == "todo":
            current = PIPELINES[7]
            start(8, f"{config['tts_provider']} / {config['tts_model']} / voice {config['tts_voice']}")
            tts = tts_generator or ag.tts_generator(config["tts_provider"], config["tts_voice"])
            ag.generate_audio(board, run, tts, provider=config["tts_provider"], voice=config["tts_voice"])
            problems = ag.validate_audio_run(run, board)
            if problems:
                raise RuntimeError(f"audio check failed: {problems}")
            finish(8, output="audio/ + audio_manifest.json")
        if steps["P9"]["status"] == "todo":
            current = PIPELINES[8]
            start(9, "local Python (no API calls)")
            syn.synchronize(board, guide, req, run)
            finish(9, output="sync_manifest.json")

        if stock is not None and (run / syn.SYNC_MANIFEST).is_file():
            stock_job = _stock_select(st, stock, stock_state, info, save, fetch)

        if steps["P10"]["status"] == "todo":
            current = PIPELINES[9]
            start(10, "local FFmpeg (no API calls)")
            final = run / "final_video.mp4"
            if final.is_file():                                   # D7: keep the unaccepted video
                stamp = datetime.now(timezone.utc).strftime("%Y%m%d-%H%M%S")
                aside = run / f"final_video-before-continue-{stamp}.mp4"
                shutil.copy2(final, aside)
                record["kept_aside"] = aside.name
                print(f"   Existing final_video.mp4 kept as {aside.name}")
            if stock_job is None:
                qc = assemble_video(board, guide, req, run, environment_effects=ENVIRONMENT_EFFECTS)
            else:
                qc = assemble_video(board, guide, req, run, environment_effects=ENVIRONMENT_EFFECTS,
                                    stock_selection=stock_job)
            info["final_video"] = (run / "final_video.mp4").as_posix()
            print(f"   QC: {'PASSED' if qc['passed'] else 'FAILED'} "
                  f"({sum(c['passed'] for c in qc['checks'])}/{len(qc['checks'])} checks)")
        if stock_state is not None and steps.get("report", {}).get("status") == "todo":
            current = "stock report"
            stock_state["stock_job_used"] = stock_job is not None
            auto.main_finalise(run, stock_state, info, save, project_root=root)
        if steps["publish"]["status"] == "todo":
            current = PIPELINES[9]
            publish_copy(run, root, req.topic, info)
        if steps["P10"]["status"] == "skipped":
            finish(10, "skipped", note=steps["P10"]["reason"])
        else:
            info["final_video"] = (run / "final_video.mp4").as_posix()
            finish(10, output="final_video.mp4 + qc_report.json")
        info["status"] = "completed"
    except BaseException as error:  # noqa: BLE001 - includes D7 stop and Ctrl-C: record and stop
        if isinstance(error, auto.StockRunStopped):
            current = "S2 Stock Search (M4)"                # main_search already recorded the D7 stop
        else:
            if current in PIPELINES:
                info["pipelines"][current]["status"] = "failed"
            info.update(status="failed", failed_pipeline=current,
                        error=_redact(f"{type(error).__name__}: {str(error)[:2000]}"))
            print("".join(traceback.format_exception(error))[-4000:])
        print(f"\n❌ Continuation stopped at {current}. Completed outputs are kept in {run}")
    finally:
        changed = changed_files(before, root)
        if changed:
            info["status"] = "failed"
            info["error"] = f"protected outputs changed during the continuation: {changed}"
        info["end_time"] = _now()
        record.update(finished=info["end_time"], status=info["status"], protected_unchanged=not changed,
                      changed=changed)
        save()
        print(f"Protected outputs unchanged ({len(before)} files, SHA-256): {not changed}")
        print(f"Run status: {info['status']}  |  details: {info_path}")
    return {"exit": 0 if info["status"] == "completed" else 1, "status": info["status"], "todo": st["todo"],
            "error": info.get("error"), "changed": changed, "failed_at": info.get("failed_pipeline")}


def _stock_select(st: dict, stock: dict, state: dict, info: dict, save, fetch):
    """S3/S4: reuse finished decisions and downloads; otherwise M4-C main_select after the D3 check."""
    run, root, steps = st["run"], st["root"], st["steps"]
    if state.get("job") and stock.get("job_dir") is None:          # job created by this continuation
        stock["job_dir"] = root / state["job"]
    status = steps["S3-S4"]["status"]
    if status == "done" and not state.get("job"):                  # no stock job: nothing to choose
        return None
    if status == "done" and stock.get("selection") is not None:
        state.update(selection=stock["selection"], selection_doc=stock["selection_doc"], stage="downloaded")
        job = _stock_job_used(stock)
        state["stock_job_used"] = job is not None
        return job
    if status == "report":                                           # downloads finished; report only
        state.update(selection=stock["selection"], selection_doc=stock["selection_doc"], stage="downloaded")
        job = _stock_job_used(stock)
        state["stock_job_used"] = job is not None
        auto.write_report(run, state, project_root=root)
        return job
    if not state.get("job"):
        return auto.main_select(run, state, info, save, project_root=root)
    return _select_and_download(run, root, state, info, save, fetch)


def _select_and_download(run: Path, root: Path, state: dict, info: dict, save, fetch):
    """Same steps and fallbacks as M4-C main_select, except that a choice already recorded in
    approvals.json is reused as it is (no second decide, so approvals.json is not rewritten)
    and the D3 check runs first: a recorded choice is never changed."""
    job_dir = root / state["job"]
    selection = auto.plan_selection(run, job_dir, project_root=root)
    approvals = rv.load_approvals(job_dir, rv.load_candidates(job_dir))
    conflicts = selection_conflicts(selection, approvals, downloads_done=False)
    if conflicts:
        raise ContinuationRefused([f"D3: {c}" for c in conflicts])
    info_stock = auto._stock_info(info)
    info_stock["stages"]["S3-S4 select + download"] = "running"
    save()
    print("\n🎞️  Stock (auto, continued): checking candidates and downloading chosen clips")
    job = None
    state["selection"] = selection
    try:
        for s in selection:
            print(f"   {s['shot_id']}: " + (f"Pixabay {s['selected']} — {s['selection_reason']}" if s["selected"]
                                          else f"AI image — {s['fallback']}"))
        decided = _decisions(approvals)
        picks = [(s["shot_id"], s["selected"]) for s in selection if s["selected"] is not None]
        for sid, cid in picks:
            if cid not in decided.get(sid, {}).get("approved", []):
                rv.decide(job_dir, f"{sid}:{cid}", "approved", project_root=root)
        doc = rv.download_approved(job_dir, project_root=root, fetch=fetch) if picks else None
        state["selection_doc"] = doc
        if doc is not None:
            for r in doc["shots"]:
                if r["pixabay_id"] is not None and r["status"] != "selected":
                    print(f"   ⚠️  {r['shot_id']}: clip {r['pixabay_id']} {r['status']} — the shot uses its AI image (U1)")
            if any(r["status"] == "selected" for r in doc["shots"]):
                job = job_dir
        info_stock["stages"]["S3-S4 select + download"] = "completed"
    except Exception as exc:  # noqa: BLE001 - as in M4-C: never lose the video over stock problems
        state["selection_error"] = f"{type(exc).__name__}: {_redact(exc)}"
        info_stock["stages"]["S3-S4 select + download"] = "failed (AI images used)"
        print(f"   ⚠️  Stock selection could not be completed ({state['selection_error']}); every shot uses its AI image")
        job = None
    state["stage"] = "downloaded"
    state["stock_job_used"] = job is not None
    info_stock["summary"] = {**(info_stock.get("summary") or {}), "stock_job_used": job is not None,
                             "selected": [s["shot_id"] for s in selection if s["selected"]]}
    auto.write_report(run, state, project_root=root)
    save()
    return job


def continue_run(run_dir, *, project_root=None, dry_run: bool = False, confirm_stopped: bool = False,
                 image_generator=None, tts_generator=None, search=None, fetch=None) -> dict:
    """Inspect, print the plan, then (unless dry_run) execute. See module docstring."""
    try:
        st = inspect_run(run_dir, project_root=project_root, confirm_stopped=confirm_stopped)
    except ContinuationRefused as exc:
        print(str(exc))
        return {"exit": 2, "status": "refused", "problems": exc.problems}
    print(format_plan(st))
    if dry_run:
        return {"exit": 0, "status": "dry_run", "todo": st["todo"], "plan": plan_steps(st)}
    res = execute(run_dir, project_root=project_root, confirm_stopped=confirm_stopped,
                  image_generator=image_generator, tts_generator=tts_generator, search=search, fetch=fetch,
                  expected_todo=st["todo"])
    if res["status"] == "refused":
        print("continuation refused:\n  - " + "\n  - ".join(res["problems"]))
    return res
