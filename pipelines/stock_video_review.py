"""M2 stage S6: manual review of stock-video candidates, approvals and the
approved-only download step. Used by tools/stock_videos.py.

Job folder (made by S3, never inside a run folder):
    output/stock-selection-<time>/
        candidates.json     S3 ranking data (never modified here)
        approvals.json      decisions (schema stock_video_approvals v1)
        review.html         generated page (static, no JavaScript, no external files)
        selection.json      result of the download step (schema stock_video_selection v1)
        selection-<time>.json  earlier selection.json files, kept when re-running

Rules: nothing is approved automatically; at most one approved candidate per
shot; only approved candidates are passed to S5 fetch_clip (which reuses valid
library clips and downloads the rest through S4); rejected or unreviewed
candidates are never downloaded; approvals are validated against
candidates.json (job id, shot, candidate id and the candidates.json hash) before
use. All paths must stay inside the project; files record relative paths.
"""

import hashlib
import html
import json
import os
from datetime import datetime, timezone
from pathlib import Path

from pipelines import stock_video_downloader as dl
from pipelines import stock_video_library as lib
from pipelines import stock_video_selector as sel

PROJECT_ROOT = Path(__file__).resolve().parents[1]
CANDIDATES, APPROVALS, REVIEW, SELECTION = "candidates.json", "approvals.json", "review.html", "selection.json"
APPROVALS_SCHEMA, SELECTION_SCHEMA, VERSION = "stock_video_approvals", "stock_video_selection", 1
DECISIONS = ("approved", "rejected")
MAX_JOB_BYTES = 500_000_000              # approved D5 per-job download limit (configurable)


class ReviewError(ValueError):
    """A problem the user can fix; the message says what to do."""


def _now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def _root(project_root=None) -> Path:
    return Path(project_root or PROJECT_ROOT).resolve()


def _rel(path: Path, root: Path) -> str:
    return Path(path).resolve().relative_to(root).as_posix()


def _inside(path, root: Path) -> Path:
    p = Path(path)
    p = (root / p if not p.is_absolute() else p).resolve()
    try:
        p.relative_to(root)
    except ValueError:
        raise ReviewError(f"path is outside the project folder: {path}") from None
    return p


def _write_json(path: Path, data: dict):
    tmp = path.with_name(path.name + ".tmp")
    tmp.write_text(json.dumps(data, ensure_ascii=False, indent=2), encoding="utf-8")
    os.replace(tmp, path)


def _sha_file(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


# ---------------- Paths and inputs ----------------

def storyboard_path(path, project_root=None) -> Path:
    root = _root(project_root)
    p = _inside(path, root)
    if p.suffix.lower() != ".json" or not p.is_file():
        raise ReviewError(f"storyboard must be an existing .json file inside the project: {path}")
    return p


def load_shots(path, shot_ids, project_root=None) -> tuple[list, str]:
    """The explicitly requested shots from a storyboard, in storyboard order, and its relative path."""
    root = _root(project_root)
    p = storyboard_path(path, root)
    try:
        data = json.loads(p.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        raise ReviewError(f"storyboard is not valid JSON: {_rel(p, root)}") from None
    shots = data.get("shots") if isinstance(data, dict) else None
    if not isinstance(shots, list):
        raise ReviewError("storyboard has no 'shots' list")
    if not shot_ids:
        raise ReviewError("choose the shots explicitly, e.g. --shots SHOT_001,SHOT_004")
    wanted = [s.strip() for s in shot_ids if s.strip()]
    if len(set(wanted)) != len(wanted):
        raise ReviewError("a shot ID is listed twice")
    available = [s.get("shot_id") for s in shots if isinstance(s, dict)]
    unknown = [s for s in wanted if s not in available]
    if unknown:
        raise ReviewError(f"unknown shot IDs {unknown}; storyboard has {available}")
    return [s for s in shots if isinstance(s, dict) and s.get("shot_id") in wanted], _rel(p, root)


def job_path(path, project_root=None) -> Path:
    """A selection-job folder: inside <project>/output, named stock-selection-*, with candidates.json."""
    root = _root(project_root)
    p = _inside(path, root)
    try:
        p.relative_to(root / "output")
    except ValueError:
        raise ReviewError(f"job folder must be inside output/: {path}") from None
    if not p.name.startswith(sel.JOB_PREFIX) or any(part.startswith("run-") for part in p.parts):
        raise ReviewError(f"not a stock selection job folder (expected output/{sel.JOB_PREFIX}...): {path}")
    if not (p / CANDIDATES).is_file():
        raise ReviewError(f"no {CANDIDATES} in {path}; run the select command first")
    return p


def library_path(path, project_root=None) -> Path:
    root = _root(project_root)
    return _inside(path or (root / "assets" / "stock_videos"), root)


# ---------------- candidates.json ----------------

def load_candidates(job: Path) -> dict:
    try:
        doc = json.loads((job / CANDIDATES).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        raise ReviewError(f"{CANDIDATES} cannot be read; re-run select to make a new job") from None
    if not isinstance(doc, dict) or doc.get("schema") != sel.CANDIDATES_SCHEMA or doc.get("version") != sel.CANDIDATES_VERSION \
            or not isinstance(doc.get("shots"), list) or doc.get("job_id") != job.name:
        raise ReviewError(f"{CANDIDATES} is not a valid version-{sel.CANDIDATES_VERSION} candidates file for this job")
    return doc


def candidate_index(candidates: dict) -> dict:
    """{shot_id: {pixabay_id: candidate}} for ranked shots."""
    out = {}
    for shot in candidates["shots"]:
        sid = shot.get("shot_id") if isinstance(shot, dict) else None
        if isinstance(sid, str):
            out[sid] = {c["id"]: c for c in shot.get("candidates") or [] if isinstance(c, dict) and "id" in c}
    return out


# ---------------- approvals.json ----------------

def new_approvals(job: Path, candidates: dict) -> dict:
    return {"schema": APPROVALS_SCHEMA, "version": VERSION, "job_id": candidates["job_id"],
            "candidates_sha256": _sha_file(job / CANDIDATES), "updated_at": _now(), "decisions": []}


def validate_approvals(doc, job: Path, candidates: dict) -> None:
    """Refuse anything that does not exactly match this job's candidates."""
    if not isinstance(doc, dict) or doc.get("schema") != APPROVALS_SCHEMA or doc.get("version") != VERSION:
        raise ReviewError(f"{APPROVALS} is not a version-{VERSION} approvals file. Fix it or run: review JOB --reset all")
    if doc.get("job_id") != candidates["job_id"]:
        raise ReviewError(f"{APPROVALS} belongs to job {doc.get('job_id')!r}, not {candidates['job_id']!r}")
    if doc.get("candidates_sha256") != _sha_file(job / CANDIDATES):
        raise ReviewError(f"{CANDIDATES} changed after these decisions were made; the approvals are outdated. "
                          "Run: review JOB --reset all, then review again")
    decisions = doc.get("decisions")
    if not isinstance(decisions, list):
        raise ReviewError(f"{APPROVALS} has no decisions list")
    index, seen, approved_shots = candidate_index(candidates), set(), set()
    for d in decisions:
        if not isinstance(d, dict) or set(d) != {"shot_id", "candidate_id", "decision", "decided_at"}:
            raise ReviewError(f"malformed decision in {APPROVALS}: {d!r}")
        sid, cid = d["shot_id"], d["candidate_id"]
        if sid not in index:
            raise ReviewError(f"decision for unknown shot {sid!r}")
        if isinstance(cid, bool) or cid not in index[sid]:
            raise ReviewError(f"candidate {cid!r} is not one of the candidates for {sid}")
        if d["decision"] not in DECISIONS or not isinstance(d["decided_at"], str):
            raise ReviewError(f"invalid decision {d['decision']!r} for {sid}/{cid}")
        if (sid, cid) in seen:
            raise ReviewError(f"two decisions for {sid}/{cid}")
        seen.add((sid, cid))
        if d["decision"] == "approved":
            if sid in approved_shots:
                raise ReviewError(f"more than one approved candidate for {sid} (V1 allows one)")
            approved_shots.add(sid)


def load_approvals(job: Path, candidates: dict, *, create: bool = False) -> dict:
    path = job / APPROVALS
    if not path.exists():
        return new_approvals(job, candidates) if create else None
    try:
        doc = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        raise ReviewError(f"{APPROVALS} cannot be read. Fix it or run: review JOB --reset all") from None
    validate_approvals(doc, job, candidates)
    return doc


def _parse_ref(ref: str) -> tuple[str, int]:
    shot, sep, cid = str(ref).partition(":")
    if not sep or not shot or not cid.isdigit():
        raise ReviewError(f"use SHOT_ID:PIXABAY_ID, e.g. SHOT_001:283533 (got {ref!r})")
    return shot, int(cid)


def decide(job, ref: str, decision: str, *, project_root=None) -> dict:
    """Record one approval or rejection after full validation. Returns the approvals document."""
    job = job_path(job, project_root)
    candidates = load_candidates(job)
    doc = load_approvals(job, candidates, create=True)
    sid, cid = _parse_ref(ref)
    index = candidate_index(candidates)
    if sid not in index:
        raise ReviewError(f"shot {sid} is not in this job")
    if cid not in index[sid]:
        shown = sorted(index[sid]) or "none (no suitable clip)"
        raise ReviewError(f"{cid} is not a candidate for {sid}; candidates are {shown}")
    if decision not in DECISIONS:
        raise ReviewError(f"decision must be one of {DECISIONS}")
    others = [d for d in doc["decisions"] if not (d["shot_id"] == sid and d["candidate_id"] == cid)]
    if decision == "approved":
        already = [d for d in others if d["shot_id"] == sid and d["decision"] == "approved"]
        if already:
            raise ReviewError(f"{sid} already has approved candidate {already[0]['candidate_id']}; reject it or "
                              f"run --reset {sid} first (one approval per shot)")
    doc["decisions"] = others + [{"shot_id": sid, "candidate_id": cid, "decision": decision, "decided_at": _now()}]
    doc["updated_at"] = _now()
    validate_approvals(doc, job, candidates)
    _write_json(job / APPROVALS, doc)
    return doc


def reset(job, target: str, *, project_root=None) -> dict:
    """Explicit reset: 'all' (also re-binds to the current candidates.json) or one shot ID."""
    job = job_path(job, project_root)
    candidates = load_candidates(job)
    if target == "all":
        doc = new_approvals(job, candidates)
    else:
        if target not in candidate_index(candidates):
            raise ReviewError(f"shot {target} is not in this job")
        doc = load_approvals(job, candidates, create=True)
        doc["decisions"] = [d for d in doc["decisions"] if d["shot_id"] != target]
        doc["updated_at"] = _now()
    _write_json(job / APPROVALS, doc)
    return doc


def decision_map(approvals) -> dict:
    return {(d["shot_id"], d["candidate_id"]): d["decision"] for d in (approvals or {}).get("decisions", [])}


# ---------------- review.html ----------------

def _url(u) -> str | None:
    """Only https pixabay.com links/images, without query strings."""
    try:
        dl.check_url(u)
    except dl.DownloadError:
        return None
    return dl.safe_url(u)


def _e(x) -> str:
    return html.escape("" if x is None else str(x), quote=True)


STYLE = """body{font-family:Segoe UI,Arial,sans-serif;margin:24px;color:#222;max-width:1200px}
h1{font-size:22px}.shot{border:1px solid #ccc;border-radius:8px;padding:14px;margin:18px 0}
.req{color:#444;font-size:14px;margin:2px 0}.cands{display:flex;gap:14px;flex-wrap:wrap;margin-top:10px}
.cand{border:1px solid #ddd;border-radius:6px;padding:10px;width:360px;font-size:13px}
.cand img{width:100%;border-radius:4px;background:#eee}.approved{border:3px solid #1a7f37}
.rejected{opacity:.55;border:2px dashed #b42318}.badge{display:inline-block;padding:2px 8px;border-radius:10px;
font-weight:600;font-size:12px}.b-approved{background:#d1f3dc;color:#1a7f37}.b-rejected{background:#fde2e1;color:#b42318}
.b-pending{background:#eee;color:#555}.bar{background:#eee;height:8px;border-radius:4px;margin:1px 0 4px}
.fill{background:#3b6fd8;height:8px;border-radius:4px}.neg{background:#b42318}table{border-collapse:collapse;width:100%}
td{padding:1px 4px;vertical-align:top}code{background:#f3f3f3;padding:2px 4px;border-radius:3px;font-size:12px;
display:block;margin:3px 0;word-break:break-all}.none{background:#fff4e5;padding:10px;border-radius:6px}
.status{font-size:13px;color:#555}"""

PARTS = (("relevance", sel.RELEVANCE_POINTS), ("resolution", sel.RESOLUTION_POINTS), ("aspect", sel.ASPECT_POINTS),
         ("duration", sel.DURATION_POINTS), ("popularity", sel.POPULARITY_POINTS), ("risk", -sel.RISK_PENALTY))


def _candidate_html(job_name: str, sid: str, c: dict, decision: str | None) -> str:
    v = c.get("video") or {}
    s = v.get("selected") or {}
    bd = c.get("breakdown") or {}
    thumb, page = _url(v.get("thumbnail_url")), _url(v.get("page_url"))
    contributor = v.get("contributor") or {}
    profile = _url(contributor.get("profile_url"))
    w, h = s.get("width"), s.get("height")
    aspect = f"{w / h:.2f}:1" if isinstance(w, int) and isinstance(h, int) and h else "?"
    rows = []
    for name, top in PARTS:
        val = bd.get(name, 0) or 0
        pct = max(0, min(100, abs(val) / top * 100)) if top else 0
        rows.append(f"<tr><td>{_e(name)}</td><td>{_e(val)} / {_e(top if name != 'risk' else -top)}</td>"
                    f"<td style='width:45%'><div class='bar'><div class='fill{' neg' if val < 0 else ''}' "
                    f"style='width:{pct:.0f}%'></div></div></td></tr>")
    matched = "; ".join(f"{_e(k)}: {_e(', '.join(map(str, ws)))}" for k, ws in (c.get("matched") or {}).items() if ws)
    status = {"approved": ("b-approved", "APPROVED"), "rejected": ("b-rejected", "REJECTED")}.get(
        decision, ("b-pending", "not reviewed"))
    ref = f"{sid}:{c.get('id')}"
    return f"""<div class='cand {_e(decision or '')}'>
<div><b>#{_e(c.get('rank'))}</b> &nbsp; Pixabay <b>{_e(c.get('id'))}</b> &nbsp; <span class='badge {status[0]}'>{status[1]}</span></div>
{f"<img src='{_e(thumb)}' alt='thumbnail {_e(c.get('id'))}' loading='lazy'>" if thumb else "<div class='none'>no thumbnail</div>"}
<div><b>Score {_e(c.get('score'))}</b> / 95</div><table>{''.join(rows)}</table>
<div>Matched words: {matched or '<i>none</i>'}</div>
<div>Risk tags: {_e(', '.join(c.get('risk_tags') or [])) or '<i>none</i>'}</div>
<div>Tags: {_e(', '.join(map(str, v.get('tags') or [])))}</div>
<div>Duration {_e(v.get('duration_seconds'))} s &middot; {_e(w)}&times;{_e(h)} ({_e(aspect)}) &middot; {_e(s.get('label'))}</div>
<div>Contributor: {f"<a href='{_e(profile)}' target='_blank' rel='noopener noreferrer'>{_e(contributor.get('name'))}</a>" if profile else _e(contributor.get('name'))}</div>
<div>{f"<a href='{_e(page)}' target='_blank' rel='noopener noreferrer'>Open on Pixabay</a>" if page else 'no Pixabay page link'}</div>
<div class='status'>Approve: <code>python tools\\stock_videos.py review {_e(job_name)} --approve {_e(ref)}</code>
Reject: <code>python tools\\stock_videos.py review {_e(job_name)} --reject {_e(ref)}</code></div>
</div>"""


def render_review(job: Path, candidates: dict, approvals) -> str:
    decided = decision_map(approvals)
    blocks = []
    for shot in candidates["shots"]:
        sid = shot.get("shot_id") or "(invalid shot)"
        req = shot.get("shot") or {}
        must = req.get("must_show")
        must = ", ".join(map(str, must)) if isinstance(must, list) else must
        if shot.get("candidates"):
            body = "<div class='cands'>" + "".join(_candidate_html(job.name, sid, c, decided.get((sid, c.get("id"))))
                                                   for c in shot["candidates"][:sel.TOP_CANDIDATES]) + "</div>"
        else:
            label = "NO SUITABLE CLIP" if shot.get("status") == "no_suitable_clip" else _e(shot.get("status")).upper()
            body = (f"<div class='none'><b>{label}</b> &mdash; {_e(shot.get('reason'))}. "
                    "This shot keeps its generated image.</div>")
        blocks.append(f"""<div class='shot'><h2>{_e(sid)}</h2>
<p class='req'><b>Visual description:</b> {_e(req.get('visual_description'))}</p>
<p class='req'><b>Key concept:</b> {_e(req.get('key_concept'))}</p>
<p class='req'><b>Must show:</b> {_e(must)}</p>
<p class='req'><b>Search:</b> &ldquo;{_e(shot.get('query'))}&rdquo; ({_e(shot.get('query_source'))}) &middot;
<b>Status:</b> {_e(shot.get('status'))} &middot; {_e(len(shot.get('rejected') or []))} clips rejected by the filters</p>
{body}</div>""")
    n_app = sum(1 for d in decided.values() if d == "approved")
    return f"""<!DOCTYPE html><html lang='en'><head><meta charset='utf-8'>
<meta http-equiv='Content-Security-Policy' content="default-src 'none'; img-src https://cdn.pixabay.com https://pixabay.com; style-src 'unsafe-inline'">
<meta name='referrer' content='no-referrer'><title>Stock video review: {_e(candidates['job_id'])}</title>
<style>{STYLE}</style></head><body>
<h1>Stock video review &mdash; {_e(candidates['job_id'])}</h1>
<p>Storyboard: {_e(candidates.get('storyboard'))} &middot; created {_e(candidates.get('created_at'))} &middot;
{_e(n_app)} approved. <b>Nothing is approved automatically</b>: only clips you approve are downloaded.
Scores are out of 95 (relevance 50, resolution 20, aspect 10, duration 10, popularity 5, risk &minus;15).
After deciding, run <code>python tools\\stock_videos.py review {_e(job.name)}</code> to refresh this page and
<code>python tools\\stock_videos.py download {_e(job.name)}</code> to fetch the approved clips.</p>
{''.join(blocks)}</body></html>"""


def write_review(job, *, project_root=None) -> Path:
    job = job_path(job, project_root)
    candidates = load_candidates(job)
    approvals = load_approvals(job, candidates)
    page = job / REVIEW
    tmp = page.with_name(page.name + ".tmp")
    tmp.write_text(render_review(job, candidates, approvals), encoding="utf-8")
    os.replace(tmp, page)
    return page


# ---------------- Download approved ----------------

def download_approved(job, *, library_dir=None, project_root=None, max_clip_bytes: int = dl.MAX_CLIP_BYTES,
                      max_job_bytes: int = MAX_JOB_BYTES, fetch=None) -> dict:
    """Fetch ONLY approved candidates through S5 and write selection.json. One failed
    shot does not stop the others; a library-level error (lock, corrupt manifest) stops."""
    root = _root(project_root)
    job = job_path(job, root)
    library = library_path(library_dir, root)
    for name, value in (("max_clip_bytes", max_clip_bytes), ("max_job_bytes", max_job_bytes)):
        if isinstance(value, bool) or not isinstance(value, int) or value <= 0:
            raise ReviewError(f"{name} must be a positive number of bytes")
    candidates = load_candidates(job)
    approvals = load_approvals(job, candidates)
    if approvals is None:
        raise ReviewError("no approvals yet: nothing will be downloaded. Approve clips with "
                          "review JOB --approve SHOT_ID:PIXABAY_ID")
    decided = decision_map(approvals)
    index = candidate_index(candidates)
    fetch = fetch or lib.fetch_clip
    shots_out, used_bytes, stop = [], 0, None
    for shot in candidates["shots"]:
        sid = shot.get("shot_id")
        if not isinstance(sid, str):
            continue
        approved = [cid for (s, cid), d in decided.items() if s == sid and d == "approved"]
        rec = {"shot_id": sid, "status": None, "pixabay_id": None, "library_key": None, "local_path": None,
               "sha256": None, "duration_seconds": None, "width": None, "height": None, "fetch": None,
               "error": None}
        shots_out.append(rec)
        if not approved:
            rejected = any(s == sid and d == "rejected" for (s, _), d in decided.items())
            rec["status"] = shot.get("status") if not index.get(sid) else ("rejected" if rejected else "not_approved")
            continue
        cand = index[sid][approved[0]]                     # validated: belongs to this shot
        rec["pixabay_id"] = cand["id"]
        if stop:
            rec.update(status="not_attempted", error={"type": "Stopped", "message": stop})
            continue
        try:
            plan = dl.plan_download(cand)
        except dl.DownloadError as exc:
            rec.update(status="failed", error={"type": type(exc).__name__, "message": str(exc)})
            continue
        key = lib.library_key(plan["pixabay_id"], plan["width"], plan["height"])
        rec["library_key"] = key
        in_library = False
        try:
            entry = lib.get_entry(lib.load_library(library), key) if (library / lib.MANIFEST).exists() else None
            in_library = bool(entry and lib.verify_entry(library, entry)[0])
        except lib.LibraryError:
            in_library = False                             # fetch_clip will report the problem
        planned = plan["size_bytes"] or max_clip_bytes
        if not in_library and used_bytes + planned > max_job_bytes:
            rec.update(status="skipped_job_limit", error={"type": "JobSizeLimit", "message":
                       f"would exceed the per-job download limit of {max_job_bytes:,} bytes"})
            continue
        duration = (shot.get("shot") or {}).get("estimated_duration_seconds")
        try:
            got = fetch(cand, library, approved=True, shot_duration_seconds=duration, max_clip_bytes=max_clip_bytes)
        except lib.LibraryError as exc:
            stop = f"library problem: {exc}"
            rec.update(status="failed", error={"type": type(exc).__name__, "message": str(exc)})
            continue
        except dl.DownloadError as exc:
            rec.update(status="failed", error={"type": type(exc).__name__, "message": str(exc)})
            continue
        e = got["entry"]
        if got["status"] in ("downloaded", "adopted"):
            used_bytes += e["file_size_bytes"] or 0
        rec.update(status="selected", fetch=got["status"], sha256=e["sha256"], duration_seconds=e["duration_seconds"],
                   width=e["width"], height=e["height"],
                   local_path=_rel(library / e["local_path"], root))
    counts = {}
    for r in shots_out:
        counts[r["status"]] = counts.get(r["status"], 0) + 1
    doc = {"schema": SELECTION_SCHEMA, "version": VERSION, "job_id": candidates["job_id"],
           "storyboard": candidates.get("storyboard"), "created_at": _now(),
           "library_dir": _rel(library, root), "approvals_updated_at": approvals.get("updated_at"),
           "downloaded_bytes": used_bytes, "status": "stopped_on_error" if stop else
           ("complete" if not counts.get("failed") else "completed_with_failures"),
           "summary": counts, "shots": shots_out}
    target = job / SELECTION
    if target.exists():                                    # keep the earlier result
        stamp = datetime.now(timezone.utc).strftime("%Y%m%d-%H%M%S")
        n, aside = 2, job / f"selection-{stamp}.json"
        while aside.exists():
            aside, n = job / f"selection-{stamp}-{n}.json", n + 1
        os.replace(target, aside)
    _write_json(target, doc)
    return doc
