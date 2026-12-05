"""M4-C: automatic stock-video selection for main.py (STOCK_MODE = "auto").

No manual approval, no interactive gate (design D9). Per run:

  after P6   S1 classify (M4-A, local) -> stock_plan.json
             S2 one M2 search per selected `stock` shot (<= 3, M1 24 h cache). ANY search
                error stops the whole run (D7): no retry, outputs kept.
  after P9   S3 walk M2's candidates in M2's rank order; choose the first that passes every
                hard check (H1-H5), the visual-rejection registry (V1) and the automatic
                suitability rules (S1 must_show coverage, S2 risk points <= 1) (D10-D12).
             S4 M2 decide + download_approved for the chosen clips only. A clip that fails
                to download/validate keeps its AI image (U1); no retry.
  P10        M3-C renders once with the job (unchanged); report finalised from visual_assets.

Every candidate decision goes to output/<run>/stock_auto_report.json. Rank is never
treated as proof of visual fit and nothing here changes M2's ranking or scores.
M1, M2, M3, M4-A and M4-B are used through their public functions and are unchanged.
Never prints or stores an API key or a download URL with a query string.
"""

import hashlib
import json
import math
import os
import sys
import unicodedata
from datetime import datetime, timezone
from pathlib import Path

from pipelines import stock_review_advisory as adv
from pipelines import stock_shot_classifier as cls
from pipelines import stock_video_downloader as dl
from pipelines import stock_video_integration as si
from pipelines import stock_video_library as lib
from pipelines import stock_video_review as rv
from pipelines import stock_video_search as m1
from pipelines import stock_video_selector as sel

RULE_VERSION = "m4c-1"
MODES = ("off", "auto")
REPORT = "stock_auto_report.json"
REPORT_SCHEMA, REPORT_VERSION = "stock_auto_report", 1
NOTICE = "automatic selection - clips were not visually reviewed by a person"
LICENSE = lib.LICENSE

REGISTRY_DIR = Path("assets") / "stock_review"
REGISTRY_FILE = "visual_rejections.json"
REGISTRY_SCHEMA, REGISTRY_VERSION = "stock_visual_rejections", 1
REGISTRY_SOURCES = ("manual", "seed")
REQUIREMENT_FIELDS = ("must_show", "must_avoid", "key_concept", "visual_description")
NEAR_MATCH_SIMILARITY = 0.75      # U7: >= this word overlap counts as the same requirement

MIN_WIDTH, MIN_HEIGHT = 1280, 720
MAX_RISK_POINTS = 1               # S2 (U8: tune at M4-F)
SENSITIVE_GROUPS = ("people", "text")
_SENSITIVE = set().union(*({sel.stem(w) for w in adv.RELATED_GROUPS[g].split()} for g in SENSITIVE_GROUPS))

OUTCOMES = ("selected", "eligible_lower_rank", "rejected_hard", "rejected_visual",
            "ineligible_coverage", "ineligible_risk", "skipped_no_advisory")
# Per-candidate validation status in the report: every M2 candidate is either validated (all
# checks ran) or not_validated (skipped: its advisory data was missing, invalid or unavailable,
# so it can never be selected). Nothing returned by M2 is left out of the report.
VALIDATION_STATUSES = ("validated", "not_validated")
ADVISORY_STATUSES = ("ok", "missing", "invalid", "unavailable")
_FINDING_KINDS = ("exact", "partial", "related", "risk_tags")
_DURATION_KEYS = ("level", "message", "policy", "required_seconds", "clip_seconds", "source", "hold_seconds")


class StockSearchError(RuntimeError):
    """D7: the Pixabay search failed; the whole run must stop. Message is redacted."""


class StockRunStopped(SystemExit):
    """Raised by the main.py hook after a D7 stop has been recorded (exit code 1)."""


class RegistryError(ValueError):
    """The visual-rejection registry cannot be used (never ignored silently)."""


def _redact(text) -> str:
    """M1 redaction: 'key=...' URL parameters and, if known, the literal key value."""
    return m1.redact(str(text), (os.getenv(m1.ENV_VAR) or "").strip() or None)


def _write_json_atomic(path: Path, doc: dict) -> bool:
    """Write only when the content differs. True if written."""
    data = json.dumps(doc, ensure_ascii=False, indent=2) + "\n"
    if path.is_file() and path.read_text(encoding="utf-8") == data:
        return False
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(path.name + ".tmp")
    tmp.write_text(data, encoding="utf-8")
    os.replace(tmp, path)
    return True


# =====================================================================
# Requirement fingerprint (D12, U7 normalisation)
# =====================================================================

def requirement_terms(shot: dict) -> dict:
    """{field: sorted stemmed meaningful words}. Case, punctuation, articles/stop words,
    plural/tense endings (M2 stemmer), word order and item order do not matter."""
    out = {}
    for field in REQUIREMENT_FIELDS:
        value = shot.get(field) if isinstance(shot, dict) else None
        texts = value if isinstance(value, (list, tuple)) else [value]
        out[field] = sorted({sel.stem(w) for t in texts if isinstance(t, str)
                             for w in sel.meaningful_words(unicodedata.normalize("NFKC", t).lower())})
    return out


def requirement_fingerprint(terms: dict) -> str:
    return hashlib.sha256(json.dumps(terms, sort_keys=True).encode("utf-8")).hexdigest()


def requirement_similarity(a: dict, b: dict) -> float:
    """Jaccard overlap of all requirement words (0..1)."""
    wa = {w for f in REQUIREMENT_FIELDS for w in a.get(f, [])}
    wb = {w for f in REQUIREMENT_FIELDS for w in b.get(f, [])}
    return len(wa & wb) / len(wa | wb) if wa | wb else 0.0


def same_requirement(terms: dict, fingerprint: str, entry: dict) -> tuple[bool, str]:
    if entry["fingerprint"] == fingerprint:
        return True, "same normalised requirement"
    sim = requirement_similarity(terms, entry["requirement_terms"])
    if sim >= NEAR_MATCH_SIMILARITY:
        return True, f"near-identical requirement ({sim:.0%} word overlap)"
    return False, f"different requirement ({sim:.0%} word overlap)"


# =====================================================================
# Visual-rejection registry
# =====================================================================

def registry_path(project_root=None) -> Path:
    return rv._root(project_root) / REGISTRY_DIR / REGISTRY_FILE


def new_registry() -> dict:
    return {"schema": REGISTRY_SCHEMA, "version": REGISTRY_VERSION, "entries": []}


def registry_problems(doc) -> list[str]:
    if not isinstance(doc, dict) or doc.get("schema") != REGISTRY_SCHEMA or doc.get("version") != REGISTRY_VERSION:
        return [f"not a version-{REGISTRY_VERSION} {REGISTRY_SCHEMA} file"]
    entries = doc.get("entries")
    if not isinstance(entries, list):
        return ["entries must be a list"]
    keys = {"pixabay_id", "fingerprint", "requirement_terms", "run", "storyboard", "shot_id", "reason",
            "rejected_at", "source"}
    problems, seen = [], set()
    for i, e in enumerate(entries):
        if not isinstance(e, dict) or set(e) != keys:
            problems.append(f"entry {i}: must have exactly {sorted(keys)}")
            continue
        if isinstance(e["pixabay_id"], bool) or not isinstance(e["pixabay_id"], int) or e["pixabay_id"] <= 0:
            problems.append(f"entry {i}: invalid pixabay_id")
        terms = e["requirement_terms"]
        if not isinstance(terms, dict) or set(terms) != set(REQUIREMENT_FIELDS) \
                or not all(isinstance(v, list) and all(isinstance(w, str) for w in v) for v in terms.values()):
            problems.append(f"entry {i}: invalid requirement_terms")
        elif requirement_fingerprint(terms) != e["fingerprint"]:
            problems.append(f"entry {i}: fingerprint does not match requirement_terms")
        if e["source"] not in REGISTRY_SOURCES:
            problems.append(f"entry {i}: source must be one of {REGISTRY_SOURCES}")
        if not all(isinstance(e[k], str) and e[k] for k in ("run", "storyboard", "shot_id", "reason", "rejected_at")):
            problems.append(f"entry {i}: run, storyboard, shot_id, reason and rejected_at must be text")
        key = (e.get("pixabay_id"), e.get("fingerprint"))
        if key in seen:
            problems.append(f"entry {i}: duplicate of an earlier entry")
        seen.add(key)
    return problems


def load_registry(project_root=None) -> dict:
    """Missing file -> empty registry. Unreadable/invalid -> RegistryError (never ignored)."""
    path = registry_path(project_root)
    if not path.exists():
        return new_registry()
    try:
        doc = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError) as exc:
        raise RegistryError(f"{REGISTRY_FILE} cannot be read ({type(exc).__name__})") from None
    problems = registry_problems(doc)
    if problems:
        raise RegistryError(f"{REGISTRY_FILE} is invalid: " + "; ".join(problems))
    return doc


def add_rejection(*, pixabay_id: int, shot: dict, run: str, storyboard: str, shot_id: str, reason: str,
                  source: str = "manual", project_root=None, now: datetime | None = None) -> tuple[dict, bool]:
    """Add one visual rejection (atomic). Returns (entry, added); an identical entry is never duplicated."""
    if isinstance(pixabay_id, bool) or not isinstance(pixabay_id, int) or pixabay_id <= 0:
        raise RegistryError("pixabay_id must be a positive integer")
    if source not in REGISTRY_SOURCES:
        raise RegistryError(f"source must be one of {REGISTRY_SOURCES}")
    if not isinstance(reason, str) or not reason.strip():
        raise RegistryError("a reason is required")
    doc = load_registry(project_root)
    terms = requirement_terms(shot)
    fp = requirement_fingerprint(terms)
    for e in doc["entries"]:
        if e["pixabay_id"] == pixabay_id and e["fingerprint"] == fp:
            return e, False
    entry = {"pixabay_id": pixabay_id, "fingerprint": fp, "requirement_terms": terms, "run": run,
             "storyboard": storyboard, "shot_id": shot_id, "reason": reason.strip(),
             "rejected_at": (now or datetime.now(timezone.utc)).astimezone(timezone.utc).isoformat(timespec="seconds"),
             "source": source}
    doc["entries"].append(entry)
    problems = registry_problems(doc)
    if problems:
        raise RegistryError("; ".join(problems))
    _write_json_atomic(registry_path(project_root), doc)
    return entry, True


def registry_hits(registry: dict, pixabay_id, terms: dict, fingerprint: str) -> list[dict]:
    hits = []
    for e in registry["entries"]:
        if e["pixabay_id"] != pixabay_id:
            continue
        same, why = same_requirement(terms, fingerprint, e)
        hits.append({"same_requirement": same, "why": why, "run": e["run"], "shot_id": e["shot_id"],
                     "reason": e["reason"], "source": e["source"]})
    return hits


# =====================================================================
# Preflight (before the run folder and before any paid call)
# =====================================================================

def _writable(folder: Path) -> bool:
    p = folder
    while not p.exists() and p.parent != p:
        p = p.parent
    return p.is_dir() and os.access(p, os.W_OK)


def preflight(project_root=None, *, ffmpeg_finder=None) -> list[str]:
    """Problems that would make an auto run fail late ([] = ok). Never includes the key."""
    root = rv._root(project_root)
    problems = []
    try:
        m1.get_api_key()
    except m1.MissingApiKeyError:
        problems.append(f"{m1.ENV_VAR} is not set: add it to the project .env file")
    library = rv.library_path(None, root)
    if not _writable(library):
        problems.append(f"the stock library folder is not writable: {rv._rel(library, root) if library.is_relative_to(root) else library}")
    try:
        status = lib.lock_status(library)
        if status.get("locked"):
            problems.append(f"the stock library is locked ({status.get('state')}: {status.get('reason')}); "
                            "wait for the other job or release an abandoned lock with tools/stock_videos.py")
    except lib.LibraryError as exc:
        problems.append(f"the stock library lock cannot be checked: {type(exc).__name__}")
    try:
        load_registry(root)
    except RegistryError as exc:
        problems.append(str(exc))
    if ffmpeg_finder is None:
        from pipelines.video_assembly import find_ffmpeg as ffmpeg_finder
    _, problem = ffmpeg_finder()
    if problem:
        problems.append(problem)
    return problems


# =====================================================================
# S1 + S2: classify and search (after P6)
# =====================================================================

def classify_and_search(run_dir, storyboard, requirements, *, project_root=None, search=None,
                        now: datetime | None = None) -> dict:
    """stock_plan.json + one M2 job for the selected `stock` shots. Raises StockSearchError (D7)."""
    root = rv._root(project_root)
    run = si.run_path(run_dir, root)
    plan = cls.build_stock_plan(storyboard, requirements, run_dir=run, project_root=root)
    cls.write_stock_plan(run, plan, project_root=root)
    chosen = plan["summary"]["selected"]
    state = {"run": rv._rel(run, root), "plan": plan, "job": None, "search": None}
    if not chosen:
        state["search"] = {"status": "not_needed",
                           "reason": ("visual style is not photographic" if not plan["visual_style"]["photographic"]
                                      else "no shot was labelled `stock`")}
        return state
    raw = json.loads((run / si.STORYBOARD_FILE).read_text(encoding="utf-8"))
    shots = [s for s in raw["shots"] if s.get("shot_id") in chosen]
    try:
        doc = sel.select_for_shots(shots, storyboard_path=rv._rel(run / si.STORYBOARD_FILE, root),
                                   max_searches=len(shots), output_root=root / "output", search=search, now=now)
    except m1.StockVideoSearchError as exc:
        raise StockSearchError(f"{type(exc).__name__}: {_redact(exc)}") from None
    except sel.SelectionJobError as exc:
        raise StockSearchError(f"stock search job could not start: {_redact(exc)}") from None
    except Exception as exc:  # noqa: BLE001 - D7: any unexpected search failure stops the run
        raise StockSearchError(f"unexpected {type(exc).__name__} during the stock search: {_redact(exc)}") from None
    job = Path(doc["job_dir"])
    state["job"] = rv._rel(job, root)
    state["search"] = {"status": doc["status"], "budget": doc["search_budget"], "error": doc["error"],
                       "summary": doc["summary"]}
    failed = [s["shot_id"] for s in doc["shots"] if s["status"] in ("search_error", "not_searched_after_error")]
    if doc["status"] == "stopped_on_error" or failed:
        err = doc.get("error") or {}
        raise StockSearchError(f"{err.get('type', 'search error')} for {err.get('shot_id', failed)}: "
                               f"{_redact(err.get('message', 'the stock search stopped'))}")
    return state


# =====================================================================
# S3: automatic evaluation and choice (after P9; local, writes nothing)
# =====================================================================

def _coverage(snapshot: dict, candidate: dict) -> dict:
    items = [i for i in (snapshot.get("must_show") or []) if isinstance(i, str)]
    matched = set((candidate.get("matched") or {}).get("must_show") or [])
    covered = [i for i in items if sel._stems(i) & matched]
    need = math.ceil(len(items) / 2)
    return {"items": len(items), "covered": len(covered), "needed": need, "covered_items": covered,
            "passed": len(covered) >= need}


def risk_signals(findings: list, hits: list) -> list[dict]:
    """Graded risk points (D11) from M4-B must_avoid findings and registry history."""
    signals = []
    for f in findings:
        phrase_words = sel._stems(f["must_avoid"]) if f.get("must_avoid") else set()
        sensitive = bool(phrase_words & _SENSITIVE)
        if f["kind"] == "partial":
            pts = 2 if sensitive else 1
            why = "partial must_avoid match" + (" (people/text)" if sensitive else "")
        elif f["kind"] == "related":
            pts = 2 if sensitive or len(set(f["tags"])) >= 2 else 1
            why = ("related-term match (people/text)" if sensitive else
                   "related-term match, several tags" if pts == 2 else "related-term match, one tag")
        elif f["kind"] == "risk_tags":
            pts, why = 2, "M2 risk tags (people, faces, logos, brands)"
        else:                                   # exact: handled as hard check H5
            continue
        signals.append({"signal": f["kind"], "must_avoid": f.get("must_avoid"), "tags": f["tags"],
                        "points": pts, "why": why})
    for h in hits:
        if not h["same_requirement"]:
            signals.append({"signal": "rejected_elsewhere", "must_avoid": None, "tags": [], "points": 1,
                            "why": f"visually rejected for another requirement ({h['run']} {h['shot_id']}: {h['reason']})"})
    return signals


def evaluate_candidate(c: dict, advice: dict, snapshot: dict, terms: dict, fingerprint: str, registry: dict,
                       used_bytes: int) -> dict:
    """Every check for one M2 candidate. Writes nothing; never changes rank or score."""
    video = c.get("video") or {}
    checks = {"H1": {"passed": True, "detail": f"passed M2 hard filters and relevance (score {c.get('score')})"}}
    dur = advice["duration"]
    checks["H2"] = {"passed": dur["policy"] in ("trim", "hold_last_frame"), "detail": dur["message"]}
    size = None
    try:
        plan = dl.plan_download(c)
        dl.check_url(plan["url"])
        size = plan["size_bytes"]
        ok = plan["width"] >= MIN_WIDTH and plan["height"] >= MIN_HEIGHT and plan["width"] > plan["height"]
        checks["H3"] = {"passed": ok, "detail": f"{plan['width']}x{plan['height']} MP4" +
                        ("" if ok else f" is below {MIN_WIDTH}x{MIN_HEIGHT} landscape")}
    except dl.DownloadError as exc:
        checks["H3"] = {"passed": False, "detail": _redact(exc)}
    if advice["in_library"]:
        checks["H4"] = {"passed": True, "detail": "already in the library (no download)"}
    elif size is not None and size > dl.MAX_CLIP_BYTES:
        checks["H4"] = {"passed": False, "detail": f"{size:,} bytes exceeds the {dl.MAX_CLIP_BYTES:,}-byte clip limit"}
    elif used_bytes + (size or dl.MAX_CLIP_BYTES) > rv.MAX_JOB_BYTES:
        checks["H4"] = {"passed": False, "detail": f"would exceed the {rv.MAX_JOB_BYTES:,}-byte job limit"}
    else:
        checks["H4"] = {"passed": True, "detail": "within clip and job size limits" +
                        ("" if size else " (size unknown; M2 enforces the limit while downloading)")}
    findings = advice["must_avoid"]["findings"]
    exact = [f["must_avoid"] for f in findings if f["kind"] == "exact"]
    checks["H5"] = {"passed": not exact, "detail": f"exact must_avoid match: {exact}" if exact else "no exact must_avoid match"}
    hits = registry_hits(registry, c.get("id"), terms, fingerprint)
    same = [h for h in hits if h["same_requirement"]]
    checks["V1"] = {"passed": not same, "detail": (f"visually rejected for this requirement ({same[0]['why']}; "
                                                   f"{same[0]['run']} {same[0]['shot_id']}: {same[0]['reason']})")
                    if same else "not visually rejected for this requirement"}
    cov = _coverage(snapshot, c)
    checks["S1"] = {"passed": cov["passed"], "detail": f"must_show coverage {cov['covered']}/{cov['items']} "
                                                       f"(needs {cov['needed']})"}
    signals = risk_signals(findings, hits)
    points = sum(s["points"] for s in signals)
    checks["S2"] = {"passed": points <= MAX_RISK_POINTS, "detail": f"{points} risk point(s), max {MAX_RISK_POINTS}"}

    failed = [k for k, v in checks.items() if not v["passed"]]
    if any(k.startswith("H") for k in failed):
        outcome = "rejected_hard"
    elif "V1" in failed:
        outcome = "rejected_visual"
    elif "S1" in failed:
        outcome = "ineligible_coverage"
    elif "S2" in failed:
        outcome = "ineligible_risk"
    else:
        outcome = None
    reason = "; ".join(f"{k}: {checks[k]['detail']}" for k in failed) if failed else "passed all checks"
    contributor = video.get("contributor") or {}
    return {"rank": c.get("rank"), "id": c.get("id"), "score": c.get("score"), "breakdown": c.get("breakdown"),
            "tags": list(video.get("tags") or []), "checks": checks,
            "risk": {"signals": signals, "points": points, "max_points": MAX_RISK_POINTS},
            "coverage": cov, "registry_hits": hits,
            "advisory": {"duration_level": dur["level"], "duration": dur["message"],
                         "must_avoid": [{k: f[k] for k in ("kind", "must_avoid", "tags", "level")} for f in findings]},
            "duration": {"needed_seconds": dur["required_seconds"], "clip_seconds": dur["clip_seconds"],
                         "source": dur["source"], "policy": dur["policy"], "hold_seconds": dur["hold_seconds"]},
            "in_library": advice["in_library"], "size_bytes": size, "eligible": outcome is None,
            "outcome": outcome, "reason": reason,
            "credit": {"contributor": contributor.get("name"), "page_url": rv._url(video.get("page_url")),
                       "license": LICENSE}}


def advisory_problems(ac) -> list[str]:
    """Why one M4-B advisory candidate entry cannot be used for the automatic checks ([] = usable).
    Checks only the fields evaluate_candidate reads."""
    if not isinstance(ac, dict):
        return [f"advisory entry is {type(ac).__name__}, not an object"]
    problems = []
    dur = ac.get("duration")
    if not isinstance(dur, dict):
        problems.append("duration advice missing")
    else:
        missing = [k for k in _DURATION_KEYS if k not in dur]
        if missing:
            problems.append(f"duration advice lacks {missing}")
        elif dur["policy"] is not None and not isinstance(dur["policy"], str):
            problems.append("duration policy is not text")
    avoid = ac.get("must_avoid")
    findings = avoid.get("findings") if isinstance(avoid, dict) else None
    if not isinstance(findings, list):
        problems.append("must_avoid advice missing")
    else:
        for i, f in enumerate(findings):
            if (not isinstance(f, dict) or f.get("kind") not in _FINDING_KINDS or not isinstance(f.get("tags"), list)
                    or "must_avoid" not in f or "level" not in f):
                problems.append(f"must_avoid finding {i} is malformed")
    if not isinstance(ac.get("in_library"), bool):
        problems.append("in_library flag missing")
    return problems


def _skipped(c, status: str, reason: str) -> dict:
    """Report entry for an M2 candidate that was not validated (it can never be selected)."""
    c = c if isinstance(c, dict) else {}
    return {"rank": c.get("rank"), "id": c.get("id"), "score": c.get("score"),
            "validation": "not_validated", "advisory_status": status, "checks": None,
            "eligible": False, "outcome": "skipped_no_advisory",
            "reason": f"not validated, never selectable: {reason}"}


def plan_selection(run_dir, job_dir, *, registry=None, project_root=None, library_dir=None) -> list[dict]:
    """Per-shot evaluation of every candidate and the automatic choice. Writes nothing.
    Every M2 candidate appears in the result: validated with an outcome, or skipped_no_advisory
    with the reason when its M4-B advisory data is missing, invalid or unavailable."""
    root = rv._root(project_root)
    candidates = rv.load_candidates(rv.job_path(job_dir, root))      # broken M2 job: raises (AI images)
    registry = registry if registry is not None else load_registry(root)
    try:
        advice = adv.advise(run_dir, job_dir, project_root=root, library_dir=library_dir)
        advice_error = None
    except Exception as exc:  # noqa: BLE001 - advisory unavailable: record every candidate as skipped
        advice = {"shots": []}
        problems = exc.problems if isinstance(exc, adv.AdvisoryError) else [str(exc)]
        advice_error = _redact(f"{type(exc).__name__}: {'; '.join(map(str, problems))}")
    by_shot = {s.get("shot_id"): s for s in advice.get("shots") or [] if isinstance(s, dict)}
    used, out = 0, []
    for js in candidates["shots"]:
        sid = js.get("shot_id")
        a = by_shot.get(sid)
        snapshot = js.get("shot") or {}
        terms = requirement_terms(snapshot)
        fp = requirement_fingerprint(terms)
        if a is None:
            shot_status = "unavailable" if advice_error else "missing"
            shot_reason = (f"advisory unavailable ({advice_error})" if advice_error
                           else "no advisory data for this shot (not in the run's sync_manifest.json?)")
        elif not isinstance(a.get("candidates"), list):
            shot_status, shot_reason = "invalid", "advisory candidate list missing for this shot"
        else:
            shot_status, shot_reason = "ok", None
        adv_c, dup = {}, set()
        if shot_status == "ok":
            for ac in a["candidates"]:
                if isinstance(ac, dict) and ac.get("id") is not None:
                    if ac["id"] in adv_c:
                        dup.add(ac["id"])
                    adv_c[ac["id"]] = ac
        m2_cands = js.get("candidates") or []
        seen_ids = [c.get("id") for c in m2_cands if isinstance(c, dict)]
        evaluated, chosen = [], None
        for c in m2_cands:
            cid = c.get("id") if isinstance(c, dict) else None
            if shot_status != "ok":
                ev = _skipped(c, shot_status, shot_reason)
            elif not isinstance(c, dict) or cid is None:
                ev = _skipped(c, "invalid", "M2 candidate has no Pixabay ID")
            elif seen_ids.count(cid) > 1 or cid in dup:
                ev = _skipped(c, "invalid", f"Pixabay ID {cid} appears more than once; advisory data is ambiguous")
            elif cid not in adv_c:
                ev = _skipped(c, "missing", "no advisory data for this candidate")
            elif problems := advisory_problems(adv_c[cid]):
                ev = _skipped(c, "invalid", "advisory data invalid: " + "; ".join(problems))
            else:
                try:
                    ev = evaluate_candidate(c, adv_c[cid], snapshot, terms, fp, registry, used)
                except (KeyError, TypeError, ValueError, AttributeError) as exc:
                    ev = _skipped(c, "invalid", f"checks could not run: {type(exc).__name__}: {_redact(exc)}")
                else:
                    ev = {**ev, "validation": "validated", "advisory_status": "ok"}
            if ev["eligible"]:
                if chosen is None:
                    ev["outcome"] = "selected"
                    chosen = ev
                    if not ev["in_library"]:
                        used += ev["size_bytes"] or dl.MAX_CLIP_BYTES
                else:
                    ev["outcome"] = "eligible_lower_rank"
                    ev["reason"] = f"passed all checks, but rank {chosen['rank']} was chosen first"
            evaluated.append(ev)
        validated = [e for e in evaluated if e["validation"] == "validated"]
        if chosen:
            before = evaluated[:evaluated.index(chosen)]
            skipped = [f"rank {e['rank']} ({e['id']}) {e['outcome']}" for e in before]
            why = (f"rank {chosen['rank']} passed H1-H5, V1, S1, S2 "
                   f"({chosen['risk']['points']} risk point(s))" + (f" after {'; '.join(skipped)}" if skipped else ""))
            fallback = None
        elif not evaluated:
            why, fallback = None, f"no_suitable_clip: {js.get('reason') or js.get('status')}"
        elif not validated:
            why, fallback = None, "advisory_unavailable: no candidate could be validated"
        else:
            why, fallback = None, "no_candidate_met_auto_criteria"
        m2_rejected = [{"id": r.get("id") if isinstance(r, dict) else None,
                        "validation": "not_validated", "outcome": "rejected_by_m2",
                        "reasons": r.get("reasons") if isinstance(r, dict) else None}
                       for r in js.get("rejected") or []]
        out.append({"shot_id": sid, "m2_status": js.get("status"), "m2_reason": js.get("reason"),
                    "query": js.get("query"), "requirement_fingerprint": fp,
                    "advisory": {"status": shot_status, "reason": shot_reason},
                    "timing": a.get("timing") if a else None,
                    "checklist": a.get("checklist") if a else None,
                    "candidates": evaluated,
                    "m2_rejected": m2_rejected,
                    "candidate_counts": {"m2_candidates": len(m2_cands), "validated": len(validated),
                                         "skipped_no_advisory": len(evaluated) - len(validated),
                                         "m2_rejected": len(m2_rejected)},
                    "selected": chosen["id"] if chosen else None, "selection_reason": why,
                    "fallback": fallback})
    return out


# =====================================================================
# S4: record the choice with M2 and download (U1)
# =====================================================================

def apply_selection(selection: list, job_dir, *, project_root=None, library_dir=None, fetch=None) -> dict | None:
    """M2 decide (approved) for the chosen clips, then M2 download_approved. None if nothing chosen."""
    root = rv._root(project_root)
    job = rv.job_path(job_dir, root)
    chosen = [(s["shot_id"], s["selected"]) for s in selection if s["selected"] is not None]
    if not chosen:
        return None
    for sid, cid in chosen:
        rv.decide(job, f"{sid}:{cid}", "approved", project_root=root)
    return rv.download_approved(job, library_dir=library_dir, project_root=root, fetch=fetch)


# =====================================================================
# Report
# =====================================================================

def build_report(state: dict) -> dict:
    plan = state["plan"]
    shots_cls = [{k: s[k] for k in ("shot_id", "label", "score", "eligible", "selected", "reasons")}
                 for s in plan["shots"]]
    selection = state.get("selection") or []
    sel_doc = state.get("selection_doc") or {}
    dl_by = {r["shot_id"]: r for r in sel_doc.get("shots", [])}
    final = state.get("final_visuals") or {}
    shots = []
    for s in selection:
        r = dl_by.get(s["shot_id"])
        download = None
        if s["selected"] is not None:
            download = {"status": r["status"], "fetch": r.get("fetch"), "library_key": r.get("library_key"),
                        "error": ({"type": r["error"]["type"], "message": _redact(r["error"]["message"])}
                                  if r and r.get("error") else None)} if r else {"status": "not_run"}
        fallback = s["fallback"]
        if fallback is None and download and download["status"] != "selected":
            fallback = f"download_{download['status']}"
        f = final.get(s["shot_id"])
        if f and f.get("fallback"):
            fallback = fallback or f"{f['fallback']['code']}: {_redact(f['fallback']['message'])}"
        if f and fallback is None and s["selected"] is not None and f["visual"] == "generated_image":
            fallback = f.get("planned_reason") or "stock clip not used at render"
        chosen = next((c for c in s["candidates"] if c["outcome"] == "selected"), None)
        shots.append({**s, "download": download, "fallback": fallback,
                      "final_visual": f["visual"] if f else None,
                      "credit": chosen["credit"] if chosen and (f or {}).get("visual", "stock_video") == "stock_video"
                      and not fallback else None})
    stock = [s for s in shots if s["final_visual"] == "stock_video"]
    return {
        "schema": REPORT_SCHEMA, "version": REPORT_VERSION, "rule_version": RULE_VERSION, "mode": "auto",
        "notice": NOTICE, "run": state["run"], "stage": state.get("stage"),
        "classification": {"classifier_version": plan["classifier_version"], "visual_style": plan["visual_style"],
                           "limits": plan["limits"], "summary": plan["summary"], "shots": shots_cls},
        "job": state.get("job"), "search": state.get("search"),
        "rules": {"hard": ["H1 M2 filters + relevance", "H2 measured duration", "H3 rendition >= 1280x720 MP4",
                           "H4 size limits", "H5 no exact must_avoid match"],
                  "visual": "V1 not visually rejected for the same (normalised or near-identical) requirement",
                  "suitability": [f"S1 must_show coverage >= half", f"S2 risk points <= {MAX_RISK_POINTS}"],
                  "not_validated": "skipped_no_advisory: M4-B advisory data missing, invalid or unavailable; "
                                   "the candidate is never selected",
                  "near_match_similarity": NEAR_MATCH_SIMILARITY},
        "selection_error": state.get("selection_error"),
        "shots": shots,
        "download": ({"status": sel_doc.get("status"), "downloaded_bytes": sel_doc.get("downloaded_bytes"),
                      "summary": sel_doc.get("summary")} if sel_doc else None),
        "summary": {"searched_shots": len(selection), "selected": sum(s["selected"] is not None for s in selection),
                    "candidates": sum(len(s["candidates"]) for s in selection),
                    "validated": sum(c.get("validation") == "validated" for s in selection for c in s["candidates"]),
                    "skipped_no_advisory": sum(c.get("validation") == "not_validated"
                                               for s in selection for c in s["candidates"]),
                    "rejected_by_m2": sum(len(s["m2_rejected"]) for s in selection),
                    "rendered_stock": len(stock) if final else None,
                    "stock_shots": [s["shot_id"] for s in stock] if final else None},
    }


def write_report(run_dir, state: dict, *, project_root=None) -> Path:
    root = rv._root(project_root)
    path = si.run_path(run_dir, root) / REPORT
    _write_json_atomic(path, build_report(state))
    return path


def finalise(run_dir, state: dict, *, project_root=None) -> Path:
    """After P10: final visual and fallback per shot from visual_assets.json (if written)."""
    root = rv._root(project_root)
    run = si.run_path(run_dir, root)
    va_path = run / si.VISUAL_ASSETS
    finals = {}
    if va_path.is_file() and state.get("stock_job_used"):
        doc = json.loads(va_path.read_text(encoding="utf-8"))
        for s in doc.get("shots", []):
            rendered, planned = s.get("rendered") or {}, s.get("planned") or {}
            finals[s["shot_id"]] = {"visual": rendered.get("visual") or planned.get("visual"),
                                    "fallback": rendered.get("fallback") or planned.get("fallback"),
                                    "planned_reason": planned.get("reason")}
    else:
        for s in state.get("selection") or []:
            finals[s["shot_id"]] = {"visual": "generated_image", "fallback": None, "planned_reason": None}
    state["final_visuals"] = finals
    state["stage"] = "rendered"
    return write_report(run, state, project_root=root)


# =====================================================================
# main.py glue (auto mode only)
# =====================================================================

def _stock_info(run_info: dict) -> dict:
    return run_info.setdefault("stock", {"mode": "auto", "rule_version": RULE_VERSION, "stages": {},
                                         "job": None, "report": REPORT, "summary": None})


def main_search(out_dir, storyboard, requirements, run_info: dict, save, *, project_root=None, search=None) -> dict:
    """Hook after P6. A search error records the D7 stop and raises StockRunStopped (exit 1)."""
    info = _stock_info(run_info)
    info["stages"]["S1-S2 classify + search"] = "running"
    save()
    print("\n🎞️  Stock (auto): classifying shots and searching Pixabay (no downloads yet)")
    try:
        state = classify_and_search(out_dir, storyboard, requirements, project_root=project_root, search=search)
    except StockSearchError as exc:
        info["stages"]["S1-S2 classify + search"] = "failed"
        run_info.update(status="failed", failed_pipeline="S2 Stock Search (M4)", error=f"StockSearchError: {exc}")
        save()
        print(f"\n❌ Stock search FAILED — the whole run stops (D7, no retry)\n   {exc}\n"
              f"   Completed outputs are kept in {out_dir}")
        raise StockRunStopped(1) from None
    state["stage"] = "searched"
    info.update(job=state["job"])
    info["stages"]["S1-S2 classify + search"] = "completed"
    info["summary"] = {"selected_for_search": state["plan"]["summary"]["selected"], "search": state["search"]["status"]}
    write_report(out_dir, state, project_root=project_root)
    save()
    chosen = state["plan"]["summary"]["selected"]
    print(f"   stock_plan.json: {len(chosen)} shot(s) searched {chosen}" if chosen else
          f"   No stock search: {state['search']['reason']} (all shots use AI images)")
    if state["job"]:
        b = state["search"]["budget"]
        print(f"   Job: {state['job']} | API requests {b['api_requests']}, cache hits {b['cache_hits']}")
    return state


def main_select(out_dir, state: dict, run_info: dict, save, *, project_root=None, library_dir=None,
                fetch=None) -> Path | None:
    """Hook after P9. Returns the job folder for P10, or None (image-only). Never stops the run:
    a selection/download problem means AI images (U1), recorded in the report."""
    root = rv._root(project_root)
    info = _stock_info(run_info)
    if not state.get("job"):
        state["stage"] = "selected"
        write_report(out_dir, state, project_root=root)
        return None
    info["stages"]["S3-S4 select + download"] = "running"
    save()
    print("\n🎞️  Stock (auto): checking candidates and downloading chosen clips")
    job = None
    try:
        state["selection"] = plan_selection(out_dir, root / state["job"], project_root=root, library_dir=library_dir)
        for s in state["selection"]:
            print(f"   {s['shot_id']}: " + (f"Pixabay {s['selected']} — {s['selection_reason']}" if s["selected"]
                                          else f"AI image — {s['fallback']}"))
        doc = apply_selection(state["selection"], root / state["job"], project_root=root,
                              library_dir=library_dir, fetch=fetch)
        state["selection_doc"] = doc
        if doc is not None:
            for r in doc["shots"]:
                if r["pixabay_id"] is not None and r["status"] != "selected":
                    print(f"   ⚠️  {r['shot_id']}: clip {r['pixabay_id']} {r['status']} — the shot uses its AI image (U1)")
            if any(r["status"] == "selected" for r in doc["shots"]):
                job = root / state["job"]
        info["stages"]["S3-S4 select + download"] = "completed"
    except Exception as exc:  # noqa: BLE001 - U1 spirit: never lose the video over stock problems
        state["selection_error"] = f"{type(exc).__name__}: {_redact(exc)}"
        info["stages"]["S3-S4 select + download"] = "failed (AI images used)"
        print(f"   ⚠️  Stock selection could not be completed ({state['selection_error']}); "
              "every shot uses its AI image")
        job = None
    state["stage"] = "downloaded"
    state["stock_job_used"] = job is not None
    info["summary"] = {**(info["summary"] or {}), "stock_job_used": job is not None,
                       "selected": [s["shot_id"] for s in state.get("selection") or [] if s["selected"]]}
    write_report(out_dir, state, project_root=root)
    save()
    return job


def main_finalise(out_dir, state: dict, run_info: dict, save, *, project_root=None) -> None:
    """After P10. A report problem is a warning only; it never invalidates the rendered video."""
    info = _stock_info(run_info)
    try:
        path = finalise(out_dir, state, project_root=project_root)
        report = json.loads(path.read_text(encoding="utf-8"))
    except Exception as exc:  # noqa: BLE001
        info["report_error"] = f"{type(exc).__name__}: {_redact(exc)}"
        save()
        print(f"   ⚠️  Stock report could not be finalised: {info['report_error']}")
        return
    info["summary"] = {**(info["summary"] or {}), "rendered_stock": report["summary"]["stock_shots"]}
    save()
    print(f"   Stock report: {path}  ({NOTICE})")


# =====================================================================
# Command line: record a visual rejection after watching a video
# =====================================================================

def reject_command(run_dir, shot_id: str, reason: str, *, pixabay_id=None, project_root=None) -> tuple[dict, bool]:
    root = rv._root(project_root)
    run = si.run_path(run_dir, root)
    raw = json.loads((run / si.STORYBOARD_FILE).read_text(encoding="utf-8"))
    shot = next((s for s in raw.get("shots", []) if s.get("shot_id") == shot_id), None)
    if shot is None:
        raise RegistryError(f"{shot_id} is not in {rv._rel(run / si.STORYBOARD_FILE, root)}")
    if pixabay_id is None:
        va = run / si.VISUAL_ASSETS
        rec = None
        if va.is_file():
            rec = next((s for s in json.loads(va.read_text(encoding="utf-8")).get("shots", [])
                        if s.get("shot_id") == shot_id), None)
        stock = (rec or {}).get("stock") or {}
        pixabay_id = stock.get("pixabay_id")
        if not isinstance(pixabay_id, int):
            raise RegistryError(f"{shot_id} has no stock clip in {si.VISUAL_ASSETS}; give --pixabay-id")
    return add_rejection(pixabay_id=pixabay_id, shot=sel._shot_snapshot(shot), run=rv._rel(run, root),
                         storyboard=rv._rel(run / si.STORYBOARD_FILE, root), shot_id=shot_id, reason=reason,
                         project_root=root)


def main(argv=None) -> int:
    import argparse
    p = argparse.ArgumentParser(description="M4-C automatic stock selection tools (no API calls).")
    sub = p.add_subparsers(dest="cmd", required=True)
    r = sub.add_parser("reject", help="record that a clip is visually unsuitable for a shot's requirement")
    r.add_argument("run")
    r.add_argument("shot_id")
    r.add_argument("--reason", required=True)
    r.add_argument("--pixabay-id", type=int)
    a = p.parse_args(argv)
    try:
        entry, added = reject_command(a.run, a.shot_id, a.reason, pixabay_id=a.pixabay_id)
    except (RegistryError, si.IntegrationError, rv.ReviewError, OSError, ValueError) as exc:
        print(f"Not recorded: {exc}")
        return 1
    print(("Recorded" if added else "Already recorded") +
          f": Pixabay {entry['pixabay_id']} rejected for {entry['shot_id']} of {entry['run']} "
          f"(fingerprint {entry['fingerprint'][:12]}…)")
    return 0


if __name__ == "__main__":
    sys.exit(main())
