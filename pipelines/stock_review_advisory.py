"""M4-B: read-only advisory checks for stock-clip candidates (shown during human review).

Before a reviewer approves a Pixabay candidate for a shot, this module answers two
questions from data that already exists, and shows each shot's checklist beside them:

  1. Duration  — is the clip long enough for the shot as Pipeline 10 will render it?
                 (measured P9 narration window + transition overlap, M3-B arithmetic)
  2. must_avoid — do the clip's tags hint at anything the storyboard says to avoid?

It is ADVISORY ONLY. It never approves, rejects, ranks, filters, searches, downloads or
writes anything: no Pixabay call, no network, no Gemini, no file writes. The returned
document lives in memory; format_advice() turns it into text for the console.

Inputs (all read-only):
  run folder   06_storyboard.json + sync_manifest.json (P9, measured durations)
  M2 job       candidates.json (+ approvals.json if present; never created)
  library      assets/stock_videos/library.json (exact probed length when a clip is
               already downloaded)

Tags are not visual proof. A clean must_avoid result only means the TAGS show no
conflict; every candidate still needs a visual check of its preview (review.html).

    doc = advise(run_dir, job_dir)
    print(format_advice(doc))
"""

import json
from pathlib import Path

from pipelines import stock_video_integration as si
from pipelines import stock_video_library as lib
from pipelines import stock_video_review as rv
from pipelines import stock_video_selector as sel
from pipelines.shot_synchronization import SYNC_MANIFEST, storyboard_hash, sync_manifest_problems
from pipelines.video_assembly import FPS, TRANSITION_SECONDS
from schemas.storyboard_schema import Storyboard

SCHEMA, VERSION = "stock_review_advisory", 1
ADVISOR_VERSION = "m4b-1"
LEVELS = ("ok", "warning", "problem")
CHECKLIST_FIELDS = ("must_show", "must_avoid", "key_concept", "visual_description")

# Pixabay reports whole seconds; a reported length within this margin of the requirement
# may really be shorter (the downloader accepts +/- 1 s, M3-B holds at most 1 s).
BORDERLINE_SECONDS = 1.0

# Related-term groups for must_avoid: if any word of a must_avoid phrase is in a group,
# tags from the same group are flagged (e.g. "plants" -> reeds, moss, forest). Words are
# stemmed with M2's own stemmer so "leaves", "reeds", "trees" match.
RELATED_GROUPS = {
    "vegetation": "plant plants vegetation foliage tree trees grass leaf leaves moss reed reeds flower flowers "
                  "forest jungle weed weeds algae fern bush shrub garden branch",
    "animals": "animal animals fish fishes bird birds insect insects wildlife dog cat cow duck frog",
    "people": "people person persons man men woman women human humans crowd child children boy girl face "
              "faces hand hands tourist tourists",
    "text": "text word words letter letters logo logos title caption sign signage watermark writing "
            "typography label",
    "buildings": "building buildings house houses city skyscraper architecture urban street town",
    "vehicles": "car cars vehicle vehicles traffic truck bus",
}
_GROUPS = {name: {sel.stem(w) for w in words.split()} for name, words in RELATED_GROUPS.items()}


class AdvisoryError(ValueError):
    """The advisory cannot be produced for this run/job; `problems` lists every reason."""

    def __init__(self, problems: list[str]):
        self.problems = list(problems)
        super().__init__("stock advisory refused:\n  - " + "\n  - ".join(self.problems))


def _worst(levels) -> str:
    levels = list(levels)
    return max(levels, key=LEVELS.index) if levels else "ok"


def _read_json(path: Path, label: str) -> dict:
    try:
        doc = json.loads(Path(path).read_text(encoding="utf-8"))
    except FileNotFoundError:
        raise AdvisoryError([f"{label} is missing"]) from None
    except (OSError, ValueError) as exc:
        raise AdvisoryError([f"{label} cannot be read: {type(exc).__name__}"]) from None
    if not isinstance(doc, dict):
        raise AdvisoryError([f"{label} is not a JSON object"])
    return doc


# ---------------- Inputs (same bindings as M3-B, before any download) ----------------

def load_inputs(run_dir, job_dir, *, project_root=None, library_dir=None) -> dict:
    """Run storyboard + measured sync + M2 job, checked to belong together. Raises AdvisoryError."""
    root = rv._root(project_root)
    try:
        run = si.run_path(run_dir, root)
    except si.IntegrationError as exc:
        raise AdvisoryError(exc.problems) from None
    raw = _read_json(run / si.STORYBOARD_FILE, si.STORYBOARD_FILE)
    try:
        board_hash = storyboard_hash(Storyboard.model_validate(raw))
    except ValueError:
        raise AdvisoryError([f"{si.STORYBOARD_FILE} in the run folder is not a valid storyboard"]) from None
    sync = _read_json(run / SYNC_MANIFEST, f"{SYNC_MANIFEST} (run Pipeline 9 first; measured durations are required)")

    problems = []
    if sync.get("storyboard_hash") != board_hash:
        problems.append(f"{SYNC_MANIFEST} was made for a different storyboard (storyboard_hash mismatch)")
    problems += [f"{SYNC_MANIFEST}: {p}" for p in sync_manifest_problems(sync)]
    board_ids = [s.get("shot_id") for s in raw.get("shots") or [] if isinstance(s, dict)]
    sync_ids = [s.get("shot_id") for s in sync.get("shots") or [] if isinstance(s, dict)]
    if sync_ids != board_ids:
        problems.append(f"{SYNC_MANIFEST} shots are not the storyboard's shots in storyboard order")

    try:
        job = rv.job_path(job_dir, root)
        candidates = rv.load_candidates(job)
        approvals = rv.load_approvals(job, candidates)          # create=False: never writes
    except rv.ReviewError as exc:
        raise AdvisoryError(problems + [f"stock selection job: {exc}"]) from None

    expected = rv._rel(run / si.STORYBOARD_FILE, root)
    if candidates.get("storyboard") != expected:
        problems.append(f"candidates.json was made for storyboard {candidates.get('storyboard')!r}, "
                        f"not this run's {expected!r}")
    board = {s.get("shot_id"): s for s in raw.get("shots") or [] if isinstance(s, dict)}
    for shot in candidates["shots"]:
        sid = shot.get("shot_id") if isinstance(shot, dict) else None
        if not isinstance(sid, str):
            continue
        if sid not in board:
            problems.append(f"{sid} is in the selection job but not in this run's storyboard")
        elif shot.get("shot") is not None and shot["shot"] != sel._shot_snapshot(board[sid]):
            problems.append(f"{sid} changed in the storyboard after the stock selection was made")
    if problems:
        raise AdvisoryError(problems)

    library = rv.library_path(library_dir, root)
    library_doc, library_note = None, None
    try:
        library_doc = lib.load_library(library)          # read-only; a missing file -> empty library
    except lib.LibraryError as exc:
        library_note = f"stock library cannot be read ({type(exc).__name__}); Pixabay-reported durations used"
    return {"root": root, "run": run, "storyboard": raw, "sync": sync, "job": job, "candidates": candidates,
            "approvals": approvals, "library": library, "library_doc": library_doc, "library_note": library_note}


# ---------------- Duration check ----------------

def _library_entry(library_doc, video: dict) -> dict | None:
    r = video.get("selected") if isinstance(video.get("selected"), dict) else {}
    try:
        key = lib.library_key(int(video["id"]), int(r["width"]), int(r["height"]))
    except (KeyError, TypeError, ValueError):
        return None
    entry = (library_doc or {}).get("videos", {}).get(key)
    return entry if isinstance(entry, dict) and entry.get("status") == "ok" else None


def duration_advice(video: dict, required_seconds: float, library_doc=None) -> dict:
    """How this clip would cover the shot: trim / hold_last_frame / too_short (-> AI image)."""
    entry = _library_entry(library_doc, video)
    probed = (entry or {}).get("probe", {}).get("duration_seconds") if entry else None
    if sel._num(probed) is not None:
        seconds, source = float(probed), "library_probe"
    elif sel._num(video.get("duration_seconds")) is not None:
        seconds, source = float(video["duration_seconds"]), "pixabay_reported"
    else:
        return {"level": "warning", "clip_seconds": None, "source": None, "required_seconds": required_seconds,
                "policy": None, "margin_seconds": None, "hold_seconds": 0.0,
                "message": "clip length unknown; cannot check against the shot"}
    policy, hold = si.duration_policy(seconds, required_seconds)
    margin = round(seconds - required_seconds, 3)
    out = {"clip_seconds": seconds, "source": source, "required_seconds": required_seconds,
           "policy": policy or "too_short", "margin_seconds": margin, "hold_seconds": hold if policy else 0.0}
    exact = source == "library_probe"
    where = "probed length in library" if exact else "Pixabay-reported whole seconds"
    if policy == "trim":
        if not exact and margin < BORDERLINE_SECONDS:
            out.update(level="warning", message=f"borderline: {seconds:g} s ({where}) vs {required_seconds:.3f} s "
                       f"needed, margin {margin:.2f} s; the real length may differ by up to 1 s")
        else:
            out.update(level="ok", message=f"{seconds:g} s ({where}) covers {required_seconds:.3f} s needed; "
                       f"trimmed, {margin:.2f} s spare")
    elif policy == "hold_last_frame":
        note = "" if exact else "; the real length may differ by up to 1 s and could fall back to the AI image"
        out.update(level="warning", message=f"{seconds:g} s ({where}) is {hold:.3f} s short of {required_seconds:.3f} s;"
                   f" the last frame would be held {hold:.3f} s (max {si.MAX_HOLD_SECONDS:g} s){note}")
    else:
        out.update(level="problem", message=f"too short: {seconds:g} s ({where}) vs {required_seconds:.3f} s needed "
                   f"({hold:.3f} s short, more than the {si.MAX_HOLD_SECONDS:g} s hold); "
                   "this shot would fall back to its AI image")
    return out


# ---------------- must_avoid check ----------------

def avoid_advice(video: dict, shot: dict, risk_tags=None) -> dict:
    """Tag hints against must_avoid. 'problem' = every word of a phrase is in the tags (M2's
    own avoid_matches); 'warning' = some words, related terms, or M2 risk tags."""
    phrases = shot.get("must_avoid") if isinstance(shot, dict) else None
    if isinstance(phrases, str):
        phrases = [phrases]
    phrases = [p for p in phrases or [] if isinstance(p, str)]
    raw_tags = [t for t in (video.get("tags") if isinstance(video.get("tags"), list) else []) if isinstance(t, str)]
    tag_by_stem = {}
    for t in raw_tags:
        for s in sel._stems(t):
            tag_by_stem.setdefault(s, set()).add(t)
    exact = set(sel.avoid_matches(video, shot))
    findings = []
    for phrase in phrases:
        words = sel._stems(phrase)
        if phrase in exact:
            findings.append({"must_avoid": phrase, "kind": "exact", "level": "problem",
                             "tags": sorted({t for w in words for t in tag_by_stem.get(w, ())})})
            continue
        direct = sorted({t for w in words for t in tag_by_stem.get(w, ())})
        if direct:
            findings.append({"must_avoid": phrase, "kind": "partial", "level": "warning", "tags": direct})
        related = set()
        for name, group in _GROUPS.items():
            if words & group:
                related |= {t for s in group - words for t in tag_by_stem.get(s, ())}
        related -= set(direct)
        if related:
            findings.append({"must_avoid": phrase, "kind": "related", "level": "warning", "tags": sorted(related)})
    risk = sorted(t for t in (risk_tags or []) if isinstance(t, str))
    if risk:
        findings.append({"must_avoid": None, "kind": "risk_tags", "level": "warning", "tags": risk})
    return {"level": _worst(f["level"] for f in findings), "findings": findings,
            "note": "tags are not visual proof: check the preview against must_show / must_avoid"}


# ---------------- Whole job ----------------

def _checklist(shot_snapshot: dict, board_shot: dict) -> dict:
    src = shot_snapshot if isinstance(shot_snapshot, dict) else board_shot
    return {k: src.get(k) for k in CHECKLIST_FIELDS}


def advise(run_dir, job_dir, *, project_root=None, library_dir=None,
           fps: int = FPS, transition_seconds: float = TRANSITION_SECONDS) -> dict:
    """Advisory document for every shot of an M2 job, bound to this run. Writes nothing."""
    inp = load_inputs(run_dir, job_dir, project_root=project_root, library_dir=library_dir)
    root, sync, candidates = inp["root"], inp["sync"], inp["candidates"]
    frames = si.required_frames(sync, fps, transition_seconds)
    sync_by_id = {s["shot_id"]: (i, s) for i, s in enumerate(sync["shots"])}
    board = {s.get("shot_id"): s for s in inp["storyboard"].get("shots") or [] if isinstance(s, dict)}
    decisions = rv.decision_map(inp["approvals"])
    n_shots = len(sync["shots"])

    shots = []
    for job_shot in candidates["shots"]:
        sid = job_shot.get("shot_id") if isinstance(job_shot, dict) else None
        if not isinstance(sid, str) or sid not in sync_by_id:
            continue
        i, s = sync_by_id[sid]
        fades = i < n_shots - 1 and bool(si.XFADE.get(s.get("transition")))
        required = round(frames[sid] / fps, 3)
        snapshot = job_shot.get("shot") or {}
        estimate = sel._num(snapshot.get("estimated_duration_seconds"))
        timing = {"measured_seconds": s.get("duration_seconds"), "transition": s.get("transition"),
                  "last_shot": i == n_shots - 1,
                  "overlap_seconds": round(transition_seconds, 3) if fades else 0.0,
                  "required_frames": frames[sid], "required_seconds": required,
                  "estimated_seconds": estimate,
                  "m2_minimum_seconds": round(estimate + sel.DURATION_MARGIN_SECONDS, 3) if estimate is not None else None}
        cands = []
        for c in job_shot.get("candidates") or []:
            if not isinstance(c, dict) or not isinstance(c.get("video"), dict):
                continue
            v = c["video"]
            r = v.get("selected") if isinstance(v.get("selected"), dict) else {}
            dur = duration_advice(v, required, inp["library_doc"])
            avoid = avoid_advice(v, snapshot or board.get(sid, {}), c.get("risk_tags"))
            cands.append({
                "rank": c.get("rank"), "id": c.get("id"), "score": c.get("score"),
                "decision": decisions.get((sid, c.get("id"))),
                "tags": list(v.get("tags") or []),
                "contributor": (v.get("contributor") or {}).get("name"),
                "page_url": rv._url(v.get("page_url")),
                "thumbnail_url": rv._url(r.get("thumbnail_url") or v.get("thumbnail_url")),
                "rendition": {"label": r.get("label"), "width": r.get("width"), "height": r.get("height"),
                              "size_bytes": r.get("size_bytes")},
                "in_library": dur["source"] == "library_probe",
                "duration": dur, "must_avoid": avoid,
                "level": _worst([dur["level"], avoid["level"]]),
            })
        shots.append({"shot_id": sid, "status": job_shot.get("status"), "reason": job_shot.get("reason"),
                      "query": job_shot.get("query"), "checklist": _checklist(snapshot, board.get(sid, {})),
                      "timing": timing, "candidates": cands, "m2_rejected": len(job_shot.get("rejected") or []),
                      "level": _worst(c["level"] for c in cands)})

    review = inp["job"] / rv.REVIEW
    notes = [n for n in [inp["library_note"]] if n]
    return {"schema": SCHEMA, "version": VERSION, "advisor_version": ADVISOR_VERSION, "advisory_only": True,
            "run": rv._rel(inp["run"], root), "job": rv._rel(inp["job"], root),
            "storyboard": candidates.get("storyboard"),
            "review_html": rv._rel(review, root) if review.is_file() else None,
            "library": rv._rel(inp["library"], root), "notes": notes,
            "summary": {"shots": len(shots), "candidates": sum(len(s["candidates"]) for s in shots),
                        **{lvl: sum(1 for s in shots for c in s["candidates"] if c["level"] == lvl) for lvl in LEVELS},
                        "approved": sum(1 for s in shots for c in s["candidates"] if c["decision"] == "approved")},
            "shots": shots}


# ---------------- Console text ----------------

_MARK = {"ok": "OK     ", "warning": "WARNING", "problem": "PROBLEM"}


def _items(value) -> list[str]:
    if isinstance(value, str):
        return [value]
    return [str(x) for x in value] if isinstance(value, (list, tuple)) else []


def format_advice(doc: dict) -> str:
    """Plain-text advisory for the console (no API keys or query strings: URLs are M2-sanitised)."""
    out = [f"Stock candidate advisory (read-only, {doc['advisor_version']})",
           f"  run: {doc['run']}", f"  job: {doc['job']}"]
    if doc.get("review_html"):
        out.append(f"  previews: {doc['review_html']}")
    out += [f"  note: {n}" for n in doc.get("notes", [])]
    for s in doc["shots"]:
        t, ck = s["timing"], s["checklist"]
        out += ["", f"== {s['shot_id']}  [{s['status']}]  query: {s['query']!r}"]
        out.append(f"   key concept: {ck.get('key_concept')}")
        out.append(f"   visual: {ck.get('visual_description')}")
        out.append("   MUST SHOW:")
        out += [f"     [ ] {x}" for x in _items(ck.get("must_show"))] or ["     (none)"]
        out.append("   MUST AVOID:")
        out += [f"     [ ] {x}" for x in _items(ck.get("must_avoid"))] or ["     (none)"]
        overlap = (f" + {t['overlap_seconds']:g} s {t['transition']} overlap" if t["overlap_seconds"]
                   else (" (last shot, no overlap)" if t["last_shot"] else f" ({t['transition']}, no overlap)"))
        est = f"; storyboard estimate {t['estimated_seconds']:g} s" if t["estimated_seconds"] is not None else ""
        out.append(f"   needs {t['required_seconds']:.3f} s = measured {t['measured_seconds']:g} s{overlap}"
                   f" ({t['required_frames']} frames){est}")
        if not s["candidates"]:
            out.append(f"   no candidates ({s['reason'] or s['status']}); this shot keeps its AI image")
            continue
        for c in s["candidates"]:
            r = c["rendition"]
            decision = f"  [{c['decision'].upper()}]" if c["decision"] else ""
            out.append(f"   #{c['rank']} Pixabay {c['id']}  score {c['score']}  {_MARK[c['level']].strip()}{decision}")
            out.append(f"      {r['width']}x{r['height']} {r['label']}"
                       + (f", {r['size_bytes'] / 1e6:.1f} MB" if isinstance(r.get("size_bytes"), int) else "")
                       + (", already in library" if c["in_library"] else "")
                       + (f", by {c['contributor']}" if c["contributor"] else ""))
            out.append(f"      tags: {', '.join(c['tags'])}")
            if c["page_url"]:
                out.append(f"      page: {c['page_url']}")
            out.append(f"      {_MARK[c['duration']['level']]} duration: {c['duration']['message']}")
            findings = c["must_avoid"]["findings"]
            if not findings:
                out.append(f"      {_MARK['ok']} must_avoid: no tag conflict (tags only; check the preview)")
            for f in findings:
                what = "M2 risk tags" if f["kind"] == "risk_tags" else f"{f['kind']} match for {f['must_avoid']!r}"
                out.append(f"      {_MARK[f['level']]} must_avoid: {what}: {', '.join(f['tags'])}")
    sm = doc["summary"]
    out += ["", f"Summary: {sm['shots']} shot(s), {sm['candidates']} candidate(s): {sm['ok']} ok, "
                f"{sm['warning']} warning, {sm['problem']} problem; {sm['approved']} approved.",
            "Advisory only: nothing was approved, rejected, downloaded or written. "
            "Tags are not visual proof; check each preview against MUST SHOW / MUST AVOID."]
    return "\n".join(out)


def main(argv=None) -> int:
    import argparse
    p = argparse.ArgumentParser(description="Read-only advisory for an M2 stock selection job (M4-B).")
    p.add_argument("run", help="run folder, e.g. output/run-...")
    p.add_argument("job", help="selection job folder, e.g. output/stock-selection-...")
    a = p.parse_args(argv)
    try:
        print(format_advice(advise(a.run, a.job)))
    except AdvisoryError as exc:
        print(exc)
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
