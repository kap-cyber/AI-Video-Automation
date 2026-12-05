"""M3-B: per-shot visual asset plan (stock clip or generated image) for Pipeline 10.

Read-only towards everything that exists: the run folder (storyboard, sync manifest,
images), the M2 selection job (candidates.json, approvals.json, selection.json) and
the shared library (library.json + clips). It never searches, approves, downloads,
moves or edits anything; the only file it writes is output/<run>/visual_assets.json,
and only when write_visual_assets() is called.

    plan = build_visual_plan(run_dir, storyboard, sync, selection_job, ffmpeg=...)
    record_render(plan, "SHOT_003", "stock_video")                  # later, by P10 (M3-C)
    write_visual_assets(run_dir, plan)

Rules per shot (first match wins; design D1-D9, docs/m3_stock_video_integration_design.md):
  1 no selection job                                  -> generated_image (no_stock_selection)
  2 shot not selected in the job                      -> generated_image (stock_status_<status>)
  3 selected clip != the clip approved for THIS shot  -> IntegrationError (never substituted)
  4 library entry missing / not ok / file missing / size or SHA-256 mismatch
                                                      -> generated_image + fallback
  5 below 1280x720 / not decodable / short by > 1 s   -> generated_image + fallback
  6 otherwise                                         -> stock_video (trim, or hold last frame <= 1 s)
The fallback is always the same shot's own P7 image. Job-level problems (bad or stale
M2 files, job made from another storyboard or run, unreadable library) raise
IntegrationError listing every problem; nothing is planned.
"""

import json
import os
import re
import subprocess
from datetime import datetime, timezone
from pathlib import Path

from pipelines import stock_video_downloader as dl
from pipelines import stock_video_library as lib
from pipelines import stock_video_review as rv
from pipelines import stock_video_selector as sel
from pipelines.image_generation import image_info
from pipelines.shot_synchronization import storyboard_hash
from pipelines.video_assembly import FPS, HEIGHT, TRANSITION_SECONDS, WIDTH, XFADE, boundary_frames
from schemas.storyboard_schema import Storyboard

SCHEMA, VERSION = "visual_assets", 1
VISUAL_ASSETS = "visual_assets.json"
STORYBOARD_FILE = "06_storyboard.json"
VISUALS = ("stock_video", "generated_image")
MAX_HOLD_SECONDS = 1.0                      # D2: hold the last frame for at most this shortfall
MIN_WIDTH, MIN_HEIGHT = WIDTH, HEIGHT       # D8: no upscaling of stock below 1280x720
DECODE_TEST_SECONDS = 1
DECODE_TIMEOUT_SECONDS = 60
PLAN_FALLBACKS = ("library_entry_missing", "status_not_ok", "file_missing", "size_mismatch",
                  "sha256_mismatch", "below_720p", "unsupported_codec", "too_short")
RENDER_FALLBACKS = ("render_failed",)       # D5: FFmpeg failed on the stock clip in P10


class IntegrationError(ValueError):
    """The stock selection cannot be used for this run; `problems` lists every reason."""

    def __init__(self, problems: list[str]):
        self.problems = list(problems)
        super().__init__("stock video integration stopped:\n  - " + "\n  - ".join(self.problems))


def _now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def _read_json(path: Path, label: str) -> dict:
    try:
        doc = json.loads(Path(path).read_text(encoding="utf-8"))
    except FileNotFoundError:
        raise IntegrationError([f"{label} is missing"]) from None
    except (OSError, ValueError) as exc:
        raise IntegrationError([f"{label} cannot be read: {type(exc).__name__}"]) from None
    if not isinstance(doc, dict):
        raise IntegrationError([f"{label} is not a JSON object"])
    return doc


# ---------------- Paths ----------------

def run_path(run_dir, project_root=None) -> Path:
    """A run folder inside <project>/output that has 06_storyboard.json (never a selection job)."""
    root = rv._root(project_root)
    try:
        p = rv._inside(run_dir, root)
        p.relative_to(root / "output")
    except (rv.ReviewError, ValueError):
        raise IntegrationError([f"run folder must be inside the project's output/ folder: {run_dir}"]) from None
    if p.name.startswith(sel.JOB_PREFIX) or not (p / STORYBOARD_FILE).is_file():
        raise IntegrationError([f"not a run folder with {STORYBOARD_FILE}: {run_dir}"])
    return p


# ---------------- Timing (same arithmetic as Pipeline 10) ----------------

def required_frames(sync: dict, fps: int = FPS, transition_seconds: float = TRANSITION_SECONDS) -> dict:
    """{shot_id: frames the shot's clip must cover}, exactly as P10 renders it: the shot's
    frame window plus the transition overlap when it crossfades/fades into the next shot."""
    bounds = boundary_frames(sync, fps)
    t_frames = round(transition_seconds * fps)
    shots, out = sync["shots"], {}
    for i, s in enumerate(shots):
        fades = i < len(shots) - 1 and bool(XFADE.get(s.get("transition")))
        out[s["shot_id"]] = bounds[i + 1] - bounds[i] + (t_frames if fades else 0)
    return out


def duration_policy(source_seconds: float, required_seconds: float) -> tuple[str | None, float]:
    """('trim' | 'hold_last_frame' | None, hold_seconds). None = too short (fallback)."""
    shortfall = round(required_seconds - source_seconds, 6)
    if shortfall <= 0:
        return "trim", 0.0
    if shortfall <= MAX_HOLD_SECONDS:
        return "hold_last_frame", round(shortfall, 3)
    return None, round(shortfall, 3)


# ---------------- Decode check (local FFmpeg, read-only) ----------------

def ffmpeg_decode_check(ffmpeg: str):
    """Callable(path, codec) -> problem | None: codec decodable by this FFmpeg and the
    first second decodes without errors. Writes nothing."""
    def check(path: Path, codec) -> str | None:
        try:
            if codec not in dl.decodable_video_codecs(ffmpeg):
                return f"codec {codec!r} cannot be decoded by the installed FFmpeg"
            result = subprocess.run([ffmpeg, "-hide_banner", "-v", "error", "-t", str(DECODE_TEST_SECONDS),
                                     "-i", str(path), "-map", "0:v:0", "-f", "null", "-"],
                                    capture_output=True, text=True, encoding="utf-8", errors="replace",
                                    timeout=DECODE_TIMEOUT_SECONDS)
        except (OSError, subprocess.SubprocessError) as exc:
            return f"test decode could not run: {type(exc).__name__}"
        if result.returncode != 0 or result.stderr.strip():
            return "test decode failed: " + (result.stderr.strip().splitlines() or ["exit %d" % result.returncode])[-1][:200]
        return None
    return check


# ---------------- M2 job (read-only, validated with M2's own checks) ----------------

def load_job(job, run: Path, storyboard_raw: dict, root: Path) -> dict:
    """candidates, approvals, selection of one M2 job, bound to this run's storyboard."""
    problems = []
    try:
        job = rv.job_path(job, root)
        candidates = rv.load_candidates(job)
        approvals = rv.load_approvals(job, candidates)        # create=False: never writes
    except rv.ReviewError as exc:
        raise IntegrationError([f"stock selection job: {exc}"]) from None
    selection = _read_json(job / rv.SELECTION, f"{job.name}/{rv.SELECTION} (run `stock_videos.py download` first)")
    expected_story = rv._rel(run / STORYBOARD_FILE, root)
    if selection.get("schema") != rv.SELECTION_SCHEMA or selection.get("version") != rv.VERSION \
            or not isinstance(selection.get("shots"), list):
        raise IntegrationError([f"{rv.SELECTION} is not a version-{rv.VERSION} selection file"])
    if selection.get("job_id") != job.name:
        problems.append(f"{rv.SELECTION} belongs to job {selection.get('job_id')!r}, not {job.name!r}")
    for label, value in (("candidates.json", candidates.get("storyboard")), (rv.SELECTION, selection.get("storyboard"))):
        if value != expected_story:
            problems.append(f"{label} was made for storyboard {value!r}, not this run's {expected_story!r}")
    if approvals is None:
        problems.append("the job has no approvals.json")
    elif selection.get("approvals_updated_at") != approvals.get("updated_at"):
        problems.append("approvals changed after selection.json was written: run `stock_videos.py download` again")
    # Shot content binding: IDs are positional (SHOT_001...), so every job shot must still
    # describe the same storyboard shot (S3 snapshot == current storyboard fields).
    board = {s.get("shot_id"): s for s in storyboard_raw.get("shots") or [] if isinstance(s, dict)}
    for shot in candidates["shots"]:
        sid = shot.get("shot_id") if isinstance(shot, dict) else None
        if not isinstance(sid, str):
            continue
        if sid not in board:
            problems.append(f"{sid} is in the selection job but not in this run's storyboard")
        elif shot.get("shot") is not None and shot["shot"] != sel._shot_snapshot(board[sid]):
            problems.append(f"{sid} changed in the storyboard after the stock selection was made")
    ids = [s.get("shot_id") for s in selection["shots"] if isinstance(s, dict)]
    if len(ids) != len(selection["shots"]) or len(ids) != len(set(ids)):
        problems.append(f"{rv.SELECTION} has malformed or duplicate shot records")
    unknown = [i for i in ids if i not in rv.candidate_index(candidates)]
    if unknown:
        problems.append(f"{rv.SELECTION} lists shots that are not in candidates.json: {unknown}")
    if problems:
        raise IntegrationError(problems)
    library = rv.library_path(selection.get("library_dir"), root)
    return {"dir": job, "candidates": candidates, "approvals": approvals, "selection": selection,
            "library": library,
            "hashes": {name: rv._sha_file(job / name) for name in (rv.CANDIDATES, rv.APPROVALS, rv.SELECTION)}}


# ---------------- Per-shot stock check ----------------

def _fallback(code: str, message: str, pixabay_id) -> dict:
    return {"code": code, "message": message, "pixabay_id": pixabay_id}


def check_stock(rec: dict, job: dict, library_doc: dict, root: Path, required_seconds: float, decode) -> dict:
    """{'stock': {...}} or {'fallback': {...}} for one selected shot; IntegrationError if the
    selection does not match the approval for this very shot."""
    sid, pid = rec["shot_id"], rec.get("pixabay_id")
    approved = [c for (s, c), d in rv.decision_map(job["approvals"]).items() if s == sid and d == "approved"]
    if isinstance(pid, bool) or approved != [pid]:
        raise IntegrationError([f"{sid}: selection.json names clip {pid!r} but the clip approved for {sid} is "
                                f"{approved or 'none'}; a clip is never substituted"])
    cand = rv.candidate_index(job["candidates"])[sid][pid]
    try:
        key = lib.library_key(**{k: v for k, v in dl.plan_download(cand).items()
                                 if k in ("pixabay_id", "width", "height")})
    except dl.DownloadError as exc:
        raise IntegrationError([f"{sid}: approved candidate {pid} is not usable: {exc}"]) from None
    if rec.get("library_key") != key:
        raise IntegrationError([f"{sid}: selection.json library key {rec.get('library_key')!r} does not belong "
                                f"to approved clip {pid} ({key})"])
    library = job["library"]
    entry = lib.get_entry(library_doc, key)
    if entry is None:
        return {"fallback": _fallback("library_entry_missing", f"no library record {key}", pid)}
    if entry.get("pixabay_id") != pid or entry.get("key") != key:
        raise IntegrationError([f"{sid}: library record {key} describes another clip"])
    if entry.get("status") != "ok":
        return {"fallback": _fallback("status_not_ok", f"library status is {entry.get('status')}", pid)}
    path = lib._abs(library, entry["local_path"])
    if rec.get("local_path") != rv._rel(path, root):
        raise IntegrationError([f"{sid}: selection.json path {rec.get('local_path')!r} is not the library file "
                                f"for {key}"])
    if not path.is_file():
        return {"fallback": _fallback("file_missing", f"{rec['local_path']} does not exist", pid)}
    if path.stat().st_size != entry.get("file_size_bytes"):
        return {"fallback": _fallback("size_mismatch", "file size differs from the library record", pid)}
    digest = lib.sha256_of(path)
    if digest != entry.get("sha256") or digest != rec.get("sha256"):
        return {"fallback": _fallback("sha256_mismatch", "SHA-256 differs from the library/selection record", pid)}
    probe = entry.get("probe") or {}
    width, height = probe.get("width") or entry.get("width"), probe.get("height") or entry.get("height")
    if not (isinstance(width, int) and isinstance(height, int)) or width < MIN_WIDTH or height < MIN_HEIGHT:
        return {"fallback": _fallback("below_720p", f"{width}x{height} is below {MIN_WIDTH}x{MIN_HEIGHT}", pid)}
    problem = decode(path, entry.get("codec")) if decode else None
    if problem:
        return {"fallback": _fallback("unsupported_codec", problem, pid)}
    source = probe.get("duration_seconds") or entry.get("duration_seconds")
    policy, hold = duration_policy(float(source), required_seconds)
    if policy is None:
        return {"fallback": _fallback("too_short", f"clip is {source} s, shot needs {required_seconds} s "
                                      f"(short by {hold} s > {MAX_HOLD_SECONDS} s)", pid)}
    contributor = entry.get("contributor") or {}
    return {"stock": {
        "pixabay_id": pid, "library_key": key, "local_path": rv._rel(path, root), "sha256": digest,
        "width": width, "height": height, "fps": probe.get("fps"), "codec": entry.get("codec"),
        "has_audio": bool(probe.get("has_audio")), "audio": "discarded",
        "source_seconds": float(source), "start_seconds": 0.0,                      # D6
        "duration_policy": policy, "hold_seconds": hold,
        "page_url": dl.safe_url(entry["page_url"]) if entry.get("page_url") else None,
        "contributor": contributor.get("name"), "license": entry.get("license")}}  # D7


# ---------------- The visual plan ----------------

def build_visual_plan(run_dir, storyboard: Storyboard, sync: dict, selection_job=None, *, project_root=None,
                      ffmpeg: str | None = None, decode=None, fps: int = FPS,
                      transition_seconds: float = TRANSITION_SECONDS) -> dict:
    """The visual_assets document (planned choices; render results still 'pending').
    `decode(path, codec) -> problem|None` overrides the FFmpeg test decode (tests)."""
    root = rv._root(project_root)
    run = run_path(run_dir, root)
    raw = _read_json(run / STORYBOARD_FILE, STORYBOARD_FILE)
    problems = []
    try:
        file_hash = storyboard_hash(Storyboard.model_validate(raw))
    except ValueError:
        raise IntegrationError([f"{STORYBOARD_FILE} in the run folder is not a valid storyboard"]) from None
    if file_hash != storyboard_hash(storyboard):
        problems.append(f"the storyboard given is not the run's {STORYBOARD_FILE}")
    if sync.get("storyboard_hash") != file_hash:
        problems.append("sync_manifest.json was made for a different storyboard (storyboard_hash mismatch)")
    board_ids = [s.shot_id for s in storyboard.shots]
    sync_ids = [s.get("shot_id") for s in sync.get("shots") or []]
    if not sync_ids or [i for i in board_ids if i in sync_ids] != sync_ids or len(set(sync_ids)) != len(sync_ids):
        problems.append("sync_manifest.json shots are not the storyboard's shots in storyboard order")
    if problems:
        raise IntegrationError(problems)

    job, library_doc, warnings = None, None, []
    if selection_job is not None:
        job = load_job(selection_job, run, raw, root)
        try:
            library_doc = lib.load_library(job["library"])
        except lib.LibraryError as exc:
            raise IntegrationError([f"stock library cannot be used: {exc}"]) from None
        if decode is None:
            if ffmpeg:
                decode = ffmpeg_decode_check(ffmpeg)
            else:
                warnings.append("FFmpeg not given: stock clips were not test-decoded")
        missing = sorted({r["shot_id"] for r in job["selection"]["shots"]} - set(sync_ids))
        if missing:
            warnings.append(f"selection shots not in this sync manifest (ignored): {missing}")

    frames = required_frames(sync, fps, transition_seconds)
    records = {r["shot_id"]: r for r in job["selection"]["shots"]} if job else {}
    shots, errors = [], []
    for s in sync["shots"]:
        sid = s["shot_id"]
        image = run / s["image_path"]
        image_ok = image.is_file() and image_info(image.read_bytes()) is not None
        need = round(frames[sid] / fps, 6)
        out = {"shot_id": sid, "image_path": s["image_path"], "image_valid": image_ok,
               "required_frames": frames[sid], "required_seconds": need,
               "planned": {"visual": "generated_image", "reason": "no_stock_selection", "fallback": None},
               "stock": None,
               "rendered": {"status": "pending", "visual": None, "fallback": None, "at": None}}
        rec = records.get(sid)
        if job and rec is None:
            out["planned"]["reason"] = "not_in_stock_selection"
        elif rec is not None and rec.get("status") != "selected":
            out["planned"]["reason"] = f"stock_status_{rec.get('status')}"
        elif rec is not None:
            try:
                result = check_stock(rec, job, library_doc, root, need, decode)
            except IntegrationError as exc:
                errors += exc.problems
                shots.append(out)
                continue
            if "stock" in result:
                out["planned"] = {"visual": "stock_video", "reason": "approved_stock_clip", "fallback": None}
                out["stock"] = result["stock"]
                if result["stock"]["duration_policy"] == "hold_last_frame":
                    warnings.append(f"{sid}: stock clip {result['stock']['pixabay_id']} is "
                                    f"{result['stock']['hold_seconds']} s short; its last frame is held")
            else:
                fb = result["fallback"]
                out["planned"] = {"visual": "generated_image", "reason": f"fallback: {fb['code']}", "fallback": fb}
                warnings.append(f"{sid}: approved stock clip {fb['pixabay_id']} not usable ({fb['message']}); "
                                "the shot's generated image is used")
        if not image_ok:   # P9 normally stops first; a stock shot needs it as its render-time fallback
            errors.append(f"{sid}: generated image {s['image_path']} is missing or invalid"
                          + (" and no stock clip can replace it" if out["planned"]["visual"] != "stock_video"
                             else " (needed as the fallback for its stock clip)"))
        shots.append(out)
    if errors:
        raise IntegrationError(errors)

    doc = {"schema": SCHEMA, "version": VERSION, "created_at": _now(), "updated_at": _now(),
           "run": rv._rel(run, root), "storyboard": rv._rel(run / STORYBOARD_FILE, root),
           "storyboard_hash": file_hash, "fps": fps, "width": WIDTH, "height": HEIGHT,
           "transition_seconds": transition_seconds,
           "stock_selection": None if job is None else {
               "job_id": job["dir"].name, "job": rv._rel(job["dir"], root),
               "library_dir": rv._rel(job["library"], root),
               **{f"{name.split('.')[0]}_sha256": h for name, h in job["hashes"].items()}},
           "render_status": "not_rendered", "warnings": warnings, "summary": {}, "shots": shots}
    _summarise(doc)
    validate_visual_assets(doc)
    return doc


def _summarise(doc: dict):
    planned = {"stock_video": 0, "generated_image": 0, "fallback_to_image": 0}
    rendered = {"stock_video": 0, "generated_image": 0, "fallback_to_image": 0, "pending": 0}
    for s in doc["shots"]:
        planned[s["planned"]["visual"]] += 1
        planned["fallback_to_image"] += bool(s["planned"]["fallback"])
        r = s["rendered"]
        if r["status"] == "pending":
            rendered["pending"] += 1
        else:
            rendered[r["visual"]] += 1
            rendered["fallback_to_image"] += bool(r["fallback"]) or (
                r["visual"] == "generated_image" and bool(s["planned"]["fallback"]))
    doc["summary"] = {"planned": planned, "rendered": rendered}
    doc["render_status"] = "not_rendered" if rendered["pending"] == len(doc["shots"]) else \
        ("rendered" if rendered["pending"] == 0 else "partly_rendered")


# ---------------- Render outcome (filled in by P10 in M3-C) ----------------

def record_render(doc: dict, shot_id: str, visual: str, *, fallback_code: str | None = None,
                  message: str | None = None) -> dict:
    """Record what P10 actually rendered for one shot. A shot planned as an image can never be
    recorded as stock; a stock shot rendered from its image needs a render fallback code."""
    shot = next((s for s in doc["shots"] if s["shot_id"] == shot_id), None)
    if shot is None:
        raise ValueError(f"{shot_id} is not in the visual plan")
    if visual not in VISUALS:
        raise ValueError(f"visual must be one of {VISUALS}")
    planned = shot["planned"]["visual"]
    if visual == "stock_video" and planned != "stock_video":
        raise ValueError(f"{shot_id} was planned as {planned}; it cannot be rendered from stock")
    fallback = None
    if planned == "stock_video" and visual == "generated_image":
        if fallback_code not in RENDER_FALLBACKS:
            raise ValueError(f"{shot_id}: a stock shot rendered from its image needs a fallback code {RENDER_FALLBACKS}")
        fallback = _fallback(fallback_code, (message or "")[:300], shot["stock"]["pixabay_id"])
        doc["warnings"].append(f"{shot_id}: stock clip failed to render ({fallback['message']}); "
                               "the shot's generated image was used")
    elif fallback_code is not None:
        raise ValueError(f"{shot_id}: fallback code given but no fallback happened")
    shot["rendered"] = {"status": "rendered", "visual": visual, "fallback": fallback, "at": _now()}
    doc["updated_at"] = _now()
    _summarise(doc)
    return doc


# ---------------- Validation and writing ----------------

_ABS = re.compile(r"^([A-Za-z]:|/|\\)")


def _bad_path(p) -> bool:
    return not isinstance(p, str) or not p or bool(_ABS.match(p)) or ".." in Path(p).parts or "\\" in p


def validate_visual_assets(doc) -> None:
    """Raise ValueError listing every structural problem (used before every write)."""
    problems = []
    if not isinstance(doc, dict) or doc.get("schema") != SCHEMA or doc.get("version") != VERSION:
        raise ValueError(f"not a version-{VERSION} {SCHEMA} document")
    shots = doc.get("shots")
    if not isinstance(shots, list) or not shots:
        raise ValueError("visual plan has no shots")
    ids = [s.get("shot_id") for s in shots]
    if len(set(ids)) != len(ids):
        problems.append("duplicate shot IDs")
    for field in ("run", "storyboard"):
        if _bad_path(doc.get(field)):
            problems.append(f"{field} must be a project-relative path")
    for s in shots:
        sid, planned, stock = s.get("shot_id"), s.get("planned") or {}, s.get("stock")
        if planned.get("visual") not in VISUALS:
            problems.append(f"{sid}: unknown planned visual {planned.get('visual')!r}")
        if (planned.get("visual") == "stock_video") != (stock is not None):
            problems.append(f"{sid}: stock details must be present exactly when the plan is stock_video")
        if _bad_path(s.get("image_path")):
            problems.append(f"{sid}: image_path must be run-relative")
        if stock is not None:
            if _bad_path(stock.get("local_path")):
                problems.append(f"{sid}: stock local_path must be project-relative")
            if stock.get("page_url") and "?" in stock["page_url"]:
                problems.append(f"{sid}: page_url must not contain a query string")
            if stock.get("duration_policy") not in ("trim", "hold_last_frame"):
                problems.append(f"{sid}: unknown duration policy")
        fb = planned.get("fallback")
        if fb is not None and (fb.get("code") not in PLAN_FALLBACKS or planned.get("visual") != "generated_image"):
            problems.append(f"{sid}: invalid planned fallback")
        r = s.get("rendered") or {}
        if r.get("status") not in ("pending", "rendered"):
            problems.append(f"{sid}: invalid render status")
        elif r.get("status") == "rendered":
            if r.get("visual") not in VISUALS or (r["visual"] == "stock_video" and planned.get("visual") != "stock_video"):
                problems.append(f"{sid}: rendered visual does not follow the plan")
            if (r.get("fallback") is not None) != (planned.get("visual") == "stock_video"
                                                    and r.get("visual") == "generated_image"):
                problems.append(f"{sid}: render fallback must be recorded exactly when a stock shot used its image")
    if problems:
        raise ValueError("invalid visual_assets document: " + "; ".join(problems))


def write_visual_assets(run_dir, doc: dict, *, project_root=None) -> Path:
    """Validate, then write output/<run>/visual_assets.json atomically. An existing file is
    kept as visual_assets-<UTC time>.json (never overwritten)."""
    root = rv._root(project_root)
    run = run_path(run_dir, root)
    validate_visual_assets(doc)
    if doc.get("run") != rv._rel(run, root):
        raise ValueError(f"this visual plan belongs to {doc.get('run')!r}, not {rv._rel(run, root)!r}")
    target = run / VISUAL_ASSETS
    if target.exists():
        stamp = datetime.now(timezone.utc).strftime("%Y%m%d-%H%M%S")
        aside, n = run / f"visual_assets-{stamp}.json", 2
        while aside.exists():
            aside, n = run / f"visual_assets-{stamp}-{n}.json", n + 1
        os.replace(target, aside)
    tmp = run / (VISUAL_ASSETS + ".tmp")
    tmp.write_text(json.dumps(doc, ensure_ascii=False, indent=2), encoding="utf-8")
    os.replace(tmp, target)
    return target
