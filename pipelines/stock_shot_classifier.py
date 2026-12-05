"""M4-A: deterministic, local stock-footage suitability of storyboard shots.

No API calls, no LLM, no network: plain keyword rules over the saved storyboard and
video requirements. The same inputs always give the same `stock_plan.json` bytes.

Rules (docs/m4_stock_integration_design.md, D3/D5):
  1. Video rule: stock clips are only considered when the video's visual style
     (01_video_requirements.visual_style) is photographic: at least one photographic
     word (realistic, documentary, photography, ...) and no non-photographic word
     (3D, animation, illustration, cartoon, diagram, ...). Otherwise every shot is "ai".
  2. Shot signals, from visual_description, must_show, key_concept and image_prompt
     (must_avoid is never used: it lists what must NOT appear):
       - any AI-required term (cross-section, diagram, molecule, ...) -> "ai";
       - stock score = number of distinct stock terms (sky, rain, river, city, ...)
         minus penalties (precise details stock tags cannot confirm; a multi-sentence
         Phase 1 focus sequence that a stock clip would lose);
       - score >= 2 -> "stock", 1 -> "either", <= 0 -> "ai".
  3. Eligible = label "stock" in a photographic video. Selected for a Pixabay search
     (M4-C) = the eligible shots with the highest score, at most
     min(3, floor(40% of shots)); ties keep storyboard order.
Every label carries its reasons and the matched terms.
"""

import json
import math
import os
import re
from datetime import datetime, timezone
from pathlib import Path

SCHEMA, VERSION = "stock_plan", 1
CLASSIFIER_VERSION = "m4a-1"
STOCK_PLAN = "stock_plan.json"
LABELS = ("stock", "either", "ai")
MAX_STOCK_SHOTS = 3
MAX_STOCK_SHARE = 0.4
STOCK_MIN_SCORE = 2          # score >= this -> "stock"; exactly 1 -> "either"
SIGNAL_FIELDS = ("visual_description", "must_show", "key_concept", "image_prompt")

# Video-level style words (matched on whole words / phrases, case-insensitive).
PHOTO_STYLE_TERMS = (
    "realistic", "realism", "photorealistic", "photoreal", "photo", "photograph", "photography",
    "photographic", "documentary", "live action", "live-action", "footage", "real world",
    "real-world", "natural", "naturalistic",
)
NON_PHOTO_STYLE_TERMS = (
    "3d", "2d", "cgi", "render", "rendered", "rendering", "animation", "animated", "illustration",
    "illustrated", "illustrative", "cartoon", "flat", "vector", "diagram", "diagrammatic",
    "infographic", "sketch", "drawing", "drawn", "painting", "painted", "watercolor", "watercolour",
    "anime", "stylized", "stylised", "clay", "claymation", "pixel", "comic", "cutaway",
    "cutaways", "cross section", "schematic", "isometric", "low poly", "technical",
)

# Shot-level signals. A shot showing any of these needs a generated image.
AI_TERMS = (
    # views that do not exist as real footage
    "cross section", "cutaway", "cut away", "cross sectional", "exploded view", "exploded",
    "diagram", "schematic", "infographic", "labelled", "labeled", "label", "arrow",
    "annotation", "chart", "graph", "inside view", "interior view", "internal view",
    "internal", "transparent", "x ray", "x-ray", "simulation", "visualization", "visualisation",
    "conceptual", "abstract", "hypothetical", "split screen", "side by side", "overlay",
    "underground", "subterranean", "beneath the surface",
    # scales or subjects no stock clip can show
    # microscope views (not the adjective: "microscopic droplets in mist" is filmable)
    "microscopic view", "microscopic level", "microscopic scale", "under a microscope", "microscope view",
    "magnified view", "under magnification", "nanoscale",
    "molecule", "molecular", "atom", "atomic", "electron", "photon", "neuron", "dna",
    "magnetic field", "field lines", "wavefront", "wave crests", "spacetime",
    "black hole", "event horizon", "accretion disk", "singularity", "wormhole",
    "tectonic plate", "mantle", "magma chamber", "fault plane",
    # invisible physical processes (a camera films the weather, not the physics)
    "pressure", "barometric", "coriolis", "centrifugal", "feedback loop", "latent heat",
    # ("condensation" alone is not here: breath, mist, steam and dew are filmable;
    #  microscopic or explained condensation is caught by the terms above)
    "invisible", "unseen", "energy", "updraft", "downdraft", "rising air",
    "warm air", "humid air", "airflow", "air current", "earth's rotation", "earths rotation",
    "rotation of the earth",
    # views from space (generated for a consistent look)
    "satellite view", "orbital", "planetary perspective", "from space", "outer space", "deep space",
)
# A shot showing these is the kind of real-world scene stock libraries hold.
STOCK_TERMS = (
    "sky", "cloud", "storm", "thunderstorm", "lightning", "rain", "raindrop", "drizzle",
    "rainbow", "sunlight", "sunbeam", "sunset", "sunrise", "sun", "mist", "fog", "snow",
    "wind", "ocean", "sea", "wave", "beach", "coast", "shore", "river", "stream", "lake",
    "waterfall", "water", "spray", "splash", "forest", "tree", "trees", "jungle", "meadow",
    "field", "countryside", "landscape", "hill", "mountain", "valley", "desert", "volcano",
    "lava", "glacier", "ice", "city", "skyline", "street", "traffic", "road", "highway",
    "crowd", "people", "aerial", "drone", "horizon", "garden", "farm", "village", "building",
    "night sky", "stars", "moon", "flood", "hurricane", "tornado", "smoke", "fire",
    # visible water vapour
    "breath", "steam", "vapor", "vapour", "frost", "dew",
)
# Precise details that tags cannot confirm: each found gives -1 (counted once).
DETAIL_PENALTY_TERMS = (
    "angle", "angles", "color order", "colour order", "order of colors", "order of colours",
    "exact", "exactly", "precise", "precisely", "measured",
    "degrees", "percent", "numbered", "sequence of",
)


def _norm(text: str) -> str:
    """Lowercase; hyphens/underscores/slashes to spaces; collapse whitespace."""
    text = re.sub(r"[-_/]+", " ", str(text or "").lower())
    return re.sub(r"\s+", " ", text).strip()


def _pattern(terms) -> re.Pattern:
    words = sorted({_norm(t) for t in terms}, key=len, reverse=True)
    return re.compile(r"\b(" + "|".join(re.escape(w) for w in words) + r")(?:s|es)?\b")


_PHOTO = _pattern(PHOTO_STYLE_TERMS)
_NON_PHOTO = _pattern(NON_PHOTO_STYLE_TERMS)
_AI = _pattern(AI_TERMS)
_STOCK = _pattern(STOCK_TERMS)
_DETAIL = _pattern(DETAIL_PENALTY_TERMS)


def _found(pattern: re.Pattern, text: str) -> list[str]:
    return sorted({m.group(1) for m in pattern.finditer(_norm(text))})


def _as_dict(obj) -> dict:
    if hasattr(obj, "model_dump"):
        return obj.model_dump(mode="json")
    if isinstance(obj, dict):
        return obj
    raise TypeError(f"expected a pydantic model or dict, got {type(obj).__name__}")


def style_check(visual_style: str) -> dict:
    """Is the video's visual style photographic (stock clips allowed at all)?"""
    photo, non_photo = _found(_PHOTO, visual_style), _found(_NON_PHOTO, visual_style)
    photographic = bool(photo) and not non_photo
    if photographic:
        reason = f"photographic style ({', '.join(photo)})"
    elif non_photo:
        reason = f"non-photographic style ({', '.join(non_photo)}): stock footage would not match"
    else:
        reason = "style is not described as photographic: stock footage not considered"
    return {"text": visual_style or "", "photographic": photographic, "photo_terms": photo,
            "non_photo_terms": non_photo, "reason": reason}


def _shot_text(shot: dict) -> str:
    parts = []
    for field in SIGNAL_FIELDS:
        value = shot.get(field)
        parts.extend(value if isinstance(value, list) else [value or ""])
    return " . ".join(str(p) for p in parts)


def classify_shot(shot, *, photographic: bool = True) -> dict:
    """Label one storyboard shot: "stock", "either" or "ai", with reasons."""
    shot = _as_dict(shot)
    text = _shot_text(shot)
    ai_terms, stock_terms, details = _found(_AI, text), _found(_STOCK, text), _found(_DETAIL, text)
    penalties, reasons = [], []
    if details:
        penalties.append({"code": "precise_detail", "points": 1, "terms": details})
    if len(shot.get("beats") or []) > 1:
        penalties.append({"code": "multi_sentence_focus", "points": 1,
                          "terms": [f"{len(shot['beats'])} beats"]})
    score = len(stock_terms) - sum(p["points"] for p in penalties)
    if ai_terms:
        label = "ai"
        reasons.append(f"needs a generated image: {', '.join(ai_terms)}")
    elif score >= STOCK_MIN_SCORE:
        label = "stock"
        reasons.append(f"real-world scene: {', '.join(stock_terms)}")
    elif score == 1:
        label = "either"
        reasons.append(f"weak stock signal: {', '.join(stock_terms) or 'none'}")
    else:
        label = "ai"
        reasons.append(f"no clear real-world scene (stock terms: {', '.join(stock_terms) or 'none'})")
    for p in penalties:
        reasons.append(f"-{p['points']} {p['code']}: {', '.join(p['terms'])}")
    eligible = photographic and label == "stock"
    if label == "stock" and not photographic:
        reasons.append("not eligible: the video style is not photographic")
    return {"shot_id": shot.get("shot_id"), "label": label, "score": score, "eligible": eligible,
            "selected": False, "stock_terms": stock_terms, "ai_terms": ai_terms, "penalties": penalties,
            "reasons": reasons, "estimated_duration_seconds": shot.get("estimated_duration_seconds")}


def stock_cap(n_shots: int) -> int:
    """D3: at most 3 stock shots or 40% of shots, whichever is lower."""
    return max(0, min(MAX_STOCK_SHOTS, math.floor(n_shots * MAX_STOCK_SHARE + 1e-9)))


def _rel(path: Path, root: Path | None) -> str:
    path = Path(path).resolve()
    if root is not None:
        try:
            return path.relative_to(Path(root).resolve()).as_posix()
        except ValueError:
            pass
    return path.name


def build_stock_plan(storyboard, requirements, *, run_dir=None, project_root=None) -> dict:
    """The stock_plan v1 document for a storyboard (pure; writes nothing)."""
    from pipelines.shot_synchronization import storyboard_hash   # local, read-only helper
    from schemas.storyboard_schema import Storyboard

    board = storyboard if isinstance(storyboard, Storyboard) else Storyboard.model_validate(storyboard)
    req = _as_dict(requirements)
    style = style_check(req.get("visual_style", ""))
    shots = []
    for index, shot in enumerate(board.shots):
        entry = classify_shot(shot, photographic=style["photographic"])
        entry["index"] = index
        shots.append(entry)
    cap = stock_cap(len(shots))
    ranked = sorted((s for s in shots if s["eligible"]), key=lambda s: (-s["score"], s["index"]))
    chosen = {s["shot_id"] for s in ranked[:cap]}
    for s in shots:
        if s["shot_id"] in chosen:
            s["selected"] = True
            s["reasons"].append("selected for one stock search (M4-C)")
        elif s["eligible"]:
            s["reasons"].append(f"not selected: stock limit of {cap} shot(s) reached (D3)")
    counts = {label: sum(s["label"] == label for s in shots) for label in LABELS}
    root = Path(project_root).resolve() if project_root else None
    return {
        "schema": SCHEMA, "version": VERSION, "classifier_version": CLASSIFIER_VERSION,
        "run": _rel(run_dir, root) if run_dir else None,
        "storyboard_hash": storyboard_hash(board),
        "visual_style": style,
        "limits": {"max_stock_shots": MAX_STOCK_SHOTS, "max_share": MAX_STOCK_SHARE, "cap": cap},
        "shots": [{k: s[k] for k in ("index", "shot_id", "label", "score", "eligible", "selected",
                                     "stock_terms", "ai_terms", "penalties", "reasons",
                                     "estimated_duration_seconds")} for s in shots],
        "summary": {**counts, "eligible": sum(s["eligible"] for s in shots),
                    "selected": [s["shot_id"] for s in shots if s["selected"]]},
    }


def validate_stock_plan(doc) -> list[str]:
    """Structural and consistency problems ([] = valid)."""
    if not isinstance(doc, dict) or doc.get("schema") != SCHEMA or doc.get("version") != VERSION:
        return [f"not a version-{VERSION} {SCHEMA} document"]
    problems = []
    shots = doc.get("shots")
    if not isinstance(shots, list):
        return ["shots must be a list"]
    ids = [s.get("shot_id") for s in shots]
    if len(set(ids)) != len(ids) or any(not isinstance(i, str) for i in ids):
        problems.append("shot IDs must be unique strings")
    if [s.get("index") for s in shots] != list(range(len(shots))):
        problems.append("shot indexes must be 0..n-1 in storyboard order")
    photographic = (doc.get("visual_style") or {}).get("photographic") is True
    cap = (doc.get("limits") or {}).get("cap")
    if cap != stock_cap(len(shots)):
        problems.append("limits.cap does not follow the D3 limit")
    for s in shots:
        sid = s.get("shot_id")
        if s.get("label") not in LABELS:
            problems.append(f"{sid}: unknown label {s.get('label')!r}")
        if s.get("eligible") != (photographic and s.get("label") == "stock"):
            problems.append(f"{sid}: eligible must mean a stock shot in a photographic video")
        if s.get("selected") and not s.get("eligible"):
            problems.append(f"{sid}: only eligible shots can be selected")
        if s.get("label") == "ai" and s.get("selected"):
            problems.append(f"{sid}: an ai shot cannot be selected")
        if not s.get("reasons"):
            problems.append(f"{sid}: reasons are required")
    selected = [s.get("shot_id") for s in shots if s.get("selected")]
    if isinstance(cap, int) and len(selected) > cap:
        problems.append(f"{len(selected)} shots selected, above the limit of {cap}")
    if (doc.get("summary") or {}).get("selected") != selected:
        problems.append("summary.selected does not match the shots")
    return problems


def write_stock_plan(run_dir, doc, *, project_root=None) -> Path:
    """Write output/<run>/stock_plan.json atomically. Identical content: nothing written.
    A different earlier plan is kept as stock_plan-<UTC>.json (never overwritten)."""
    from pipelines import stock_video_integration as si   # run folder rules (inside output/)
    from pipelines import stock_video_review as rv

    root = rv._root(project_root)
    run = si.run_path(Path(run_dir).resolve(), root)
    problems = validate_stock_plan(doc)
    if problems:
        raise ValueError(f"invalid stock plan: {problems}")
    if doc.get("run") not in (None, _rel(run, root)):
        raise ValueError(f"this stock plan belongs to {doc.get('run')!r}, not {_rel(run, root)!r}")
    data = (json.dumps(doc, ensure_ascii=False, indent=2) + "\n").encode("utf-8")
    target = run / STOCK_PLAN
    if target.is_file():
        if target.read_bytes() == data:
            return target
        stamp = datetime.now(timezone.utc).strftime("%Y%m%d-%H%M%S")
        keep, n = run / f"stock_plan-{stamp}.json", 2
        while keep.exists():
            keep, n = run / f"stock_plan-{stamp}-{n}.json", n + 1
        os.replace(target, keep)
    tmp = run / f".{STOCK_PLAN}.tmp"
    tmp.write_bytes(data)
    os.replace(tmp, target)
    return target
