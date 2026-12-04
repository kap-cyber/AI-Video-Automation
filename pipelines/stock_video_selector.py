"""M2 stock video selection: S1 search queries, S2 filtering/scoring/ranking,
S3 selection jobs (select_for_shots -> candidates.json).

S1 and S2 are pure and deterministic: no network, no AI/LLM calls, no file
access, no randomness. S2 works on M1 video dicts (as built by parse_video in
the M1 search module). S3 is the only part with side effects: it searches
through M1's public search_videos() (cache reused, never more than the search
budget) and writes one candidates.json in a NEW selection-job folder.
Downloading is not here.

S1 — build_query(shot):

Query source priority:
    1. a user-provided override (used as written, only tidied and length-limited)
    2. shot["must_show"][0]
    3. shot["key_concept"]
    4. shot["visual_description"]
From each source a short phrase is built that keeps the subject AND its context:
  * the text is split into clauses at punctuation, and each clause into word
    groups at filler words ("sun glint | on | water");
  * filler (grammar, camera/picture, number words) is dropped, but the groups
    after prepositions such as "on", "along", "in", "under" are kept as context;
  * a collective word before "of" is dropped ("cluster of X" -> "X");
  * a few technical words are replaced by common stock-footage terms
    (SEARCH_TERMS, e.g. "thunderheads" -> "thunderstorm clouds");
  * MAX_WORDS words are shared between the groups, taking each group's LAST
    words first (English puts the main noun last), then kept in original order:
    "interlocking jagged rock teeth along a fault line" -> "rock teeth fault line".
Only the first clause is used unless it has fewer than MIN_WORDS words. The
first source giving at least MIN_WORDS words wins; if none does, the first
source with any meaningful word is used. At most MAX_QUERY_CHARS characters.
"""

import json
import math
import os
import re
from datetime import datetime, timezone
from pathlib import Path

MIN_WORDS = 2
MAX_WORDS = 4
MAX_QUERY_CHARS = 100          # Pixabay's limit for q (same as M1)
SOURCES = ("must_show", "key_concept", "visual_description")

# Grammar words plus words that describe the picture rather than its subject.
FILLER_WORDS = frozenset("""
a an the of with without and or but nor in on at to from by for as into onto over under
above below between across along through around about against among within upon off out
during while after before near beneath beside behind toward towards inside outside via per like
until since where when how why
its it their his her our your my this that these those there here which who whom whose what
is are was were be been being has have had do does did can could will would shall should may might
very really quite just also only some any each every various several many multiple more most
such other another same both either neither all no not than then so too
showing shows shown show depicting depicts depicted displaying displays featuring features
illustrating illustrates illustration image images picture photo photograph frame
scene scenes shot shots view views viewed footage clip video visual visuals
close closeup up wide angle level eye camera static pan zoom cinematic dramatic
background foreground center centre left right top bottom side
one two three four five six seven eight nine ten first second third
""".split())

# "cluster of thunderheads" -> "thunderheads": the collective word adds nothing to a search.
COLLECTIVE_WORDS = frozenset("""
cluster clusters group groups bunch pile piles row rows series set sets collection mass masses
swarm flock herd stack stacks handful couple pair number
""".split())

# Technical words -> the terms stock libraries actually tag. Small, fixed, deterministic.
SEARCH_TERMS = {
    "thunderheads": "thunderstorm clouds",
    "thunderhead": "thunderstorm cloud",
    "cumulonimbus": "storm clouds",
}
_TERM_PATTERN = re.compile(r"\b(" + "|".join(sorted(SEARCH_TERMS, key=len, reverse=True)) + r")\b")

WORD = re.compile(r"[a-z0-9]+")
# A word (hyphen/apostrophe joined parts stay together), or any other single non-space character.
TOKEN = re.compile(r"[a-z0-9]+(?:['\u2019-][a-z0-9]+)*|[^a-z0-9\s]")


class InvalidQueryError(ValueError):
    """A user-provided override query is not a string."""


def _source_text(shot: dict, source: str) -> str:
    value = shot.get(source)
    if source == "must_show":
        if isinstance(value, str):          # tolerate a single string instead of a list
            return value
        if isinstance(value, (list, tuple)) and value:
            first = value[0]
            return first if isinstance(first, str) else ""
        return ""
    return value if isinstance(value, str) else ""


def _meaningful(word: str) -> bool:
    return len(word) >= 2 and word not in FILLER_WORDS and not word.isdigit()


def clauses(text: str) -> list[list[list[str]]]:
    """Clauses (split at punctuation) of word groups (split at filler words).
    Hyphenated words keep their meaningful parts ("ground-level" -> "ground");
    non-English characters act like punctuation."""
    if not isinstance(text, str):
        return []
    text = _TERM_PATTERN.sub(lambda m: SEARCH_TERMS[m.group(1)], text.lower())
    tokens = TOKEN.findall(text)
    result, clause, group = [], [], []

    def close_group():
        nonlocal group
        if group:
            clause.append(group)
            group = []

    def close_clause():
        nonlocal clause
        close_group()
        if clause:
            result.append(clause)
            clause = []

    for token in tokens:
        if not WORD.match(token):                     # punctuation / other characters
            close_clause()
            continue
        parts = [p for p in re.split(r"['\u2019-]", token) if _meaningful(p)]
        if not parts:                                 # filler word
            if token == "of" and group and group[-1] in COLLECTIVE_WORDS:
                group.pop()
            close_group()
            continue
        group.extend(parts)
    close_clause()
    return result


def phrases(text: str) -> list[list[str]]:
    """All word groups in order (clause boundaries ignored)."""
    return [group for clause in clauses(text) for group in clause]


def meaningful_words(text: str) -> list[str]:
    """All meaningful words in order, repeats removed."""
    words = []
    for group in phrases(text):
        words += [w for w in group if w not in words]
    return words


def _share_words(groups: list[list[str]]) -> list[str]:
    """Pick up to MAX_WORDS words: each group's last word, then each group's
    second-last, and so on; repeats skipped; returned in original order."""
    picked = {}                                   # (group index, position) -> word
    depth = 1
    while len(picked) < MAX_WORDS and any(len(g) >= depth for g in groups):
        for gi, group in enumerate(groups):
            if len(picked) >= MAX_WORDS:
                break
            if len(group) >= depth and group[-depth] not in picked.values():
                picked[(gi, len(group) - depth)] = group[-depth]
        depth += 1
    return [picked[k] for k in sorted(picked)]


def core_words(text: str) -> list[str]:
    """Subject plus context from the first clause (later clauses are added only
    while there are fewer than MIN_WORDS words)."""
    groups = []
    for clause in clauses(text):
        groups += clause
        if len(meaningful_words(" ".join(" ".join(g) for g in groups))) >= MIN_WORDS:
            break
    return _share_words(groups)


def _limit(words: list[str]) -> str:
    """Join at most MAX_WORDS words, dropping words from the end to fit MAX_QUERY_CHARS."""
    words = list(words[:MAX_WORDS])
    while len(words) > 1 and len(" ".join(words)) > MAX_QUERY_CHARS:
        words.pop()
    return " ".join(words)[:MAX_QUERY_CHARS]


def _tidy_override(text: str) -> str:
    """User query as written: spacing collapsed, cut at a word boundary to MAX_QUERY_CHARS."""
    q = " ".join(text.split())
    if len(q) <= MAX_QUERY_CHARS:
        return q
    cut = q[:MAX_QUERY_CHARS + 1].rsplit(" ", 1)[0]
    return (cut if cut and len(cut) <= MAX_QUERY_CHARS else q[:MAX_QUERY_CHARS]).strip()


def query_details(shot, override=None) -> dict:
    """{"query": str | None, "source": str | None, "words": int}.

    query is None (source None) when nothing usable exists; the caller should
    then treat the shot as having no stock-video search.
    """
    if override is not None:
        if not isinstance(override, str):
            raise InvalidQueryError("the override query must be a string")
        q = _tidy_override(override)
        if q:
            return {"query": q, "source": "override", "words": len(q.split())}
    if not isinstance(shot, dict):
        return {"query": None, "source": None, "words": 0}
    fallback = None
    for source in SOURCES:
        words = core_words(_source_text(shot, source))
        if len(words) >= MIN_WORDS:
            q = _limit(words)
            return {"query": q, "source": source, "words": len(q.split())}
        if words and fallback is None:
            fallback = (source, words)
    if fallback:
        q = _limit(fallback[1])
        return {"query": q, "source": fallback[0], "words": len(q.split())}
    return {"query": None, "source": None, "words": 0}


def build_query(shot, override=None) -> str | None:
    """Short deterministic Pixabay query for a storyboard shot, or None if none can be built."""
    return query_details(shot, override)["query"]


# =====================================================================
# S2 — hard filters, scoring and ranking
# =====================================================================

DURATION_MARGIN_SECONDS = 1.0     # a clip must be at least shot duration + this
MIN_RELEVANCE = 15.0              # out of RELEVANCE_POINTS
TOP_CANDIDATES = 3
TARGET_WIDTH, TARGET_HEIGHT = 1280, 720

RELEVANCE_POINTS, RESOLUTION_POINTS, ASPECT_POINTS = 50.0, 20.0, 10.0
DURATION_POINTS, POPULARITY_POINTS, RISK_PENALTY = 10.0, 5.0, -15.0
FIELD_WEIGHTS = {"must_show": 3, "key_concept": 2, "visual_description": 1}
FULL_CREDIT_MATCHES = 3           # matching this many of a field's words gives that field full credit
BELOW_TARGET_MAX_POINTS = 6.0     # resolution points for a clip below 1280x720 (scaled by pixels)
POPULAR_DOWNLOADS = 100_000       # downloads that earn full popularity points (log scale)

# Tags that suggest recognisable people, logos or brands: penalised, not rejected.
RISK_WORDS = frozenset("""
people person persons man men woman women girl girls boy boys child children kid kids baby
face faces portrait crowd family selfie model tourist tourists
logo logos brand brands trademark advertising advertisement
""".split())


def stem(word: str) -> str:
    """Tiny deterministic stemmer so "cracked"~"crack", "waves"~"wave", "skies"~"sky"."""
    if len(word) > 4 and word.endswith("ies"):
        return word[:-3] + "y"
    for suffix in ("ing", "ed", "es", "s", "y"):
        if word.endswith(suffix) and len(word) - len(suffix) >= 3 and not word.endswith("ss"):
            word = word[:-len(suffix)]
            break
    if len(word) >= 4 and word.endswith("e"):
        word = word[:-1]
    return word


def _stems(texts) -> set[str]:
    """Stemmed meaningful words of one string or a list of strings (non-strings ignored)."""
    if isinstance(texts, str):
        texts = [texts]
    if not isinstance(texts, (list, tuple)):
        return set()
    return {stem(w) for t in texts if isinstance(t, str) for w in meaningful_words(t)}


def _num(value) -> float | None:
    """A finite non-negative number, else None (bools are not numbers here)."""
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    return float(value) if math.isfinite(value) and value >= 0 else None


def _rendition(video: dict) -> dict | None:
    r = video.get("selected")
    if not isinstance(r, dict):
        return None
    w, h = r.get("width"), r.get("height")
    if isinstance(w, bool) or isinstance(h, bool) or not (isinstance(w, int) and isinstance(h, int)) \
            or w <= 0 or h <= 0:
        return None
    return r


def shot_duration(shot) -> float | None:
    return _num(shot.get("estimated_duration_seconds")) if isinstance(shot, dict) else None


def _tag_stems(video: dict) -> set[str]:
    return _stems(video.get("tags") if isinstance(video.get("tags"), list) else [])


def avoid_matches(video: dict, shot) -> list[str]:
    """must_avoid phrases whose meaningful words ALL appear in the video's tags."""
    avoid = shot.get("must_avoid") if isinstance(shot, dict) else None
    if isinstance(avoid, str):
        avoid = [avoid]
    if not isinstance(avoid, (list, tuple)):
        return []
    tags = _tag_stems(video)
    hits = []
    for phrase in avoid:
        words = _stems(phrase)
        if words and words <= tags:
            hits.append(phrase)
    return hits


def hard_filter_reasons(video, shot, *, video_type: str = "film",
                        duration_margin: float = DURATION_MARGIN_SECONDS) -> list[str]:
    """Why a candidate can never be used for this shot ([] = it passes)."""
    if not isinstance(video, dict) or video.get("id") is None:
        return ["malformed candidate"]
    reasons = []
    if video_type == "film" and isinstance(video.get("type"), str) and video["type"] != "film":
        reasons.append(f"video type is '{video['type']}', not film")
    r = _rendition(video)
    if r is None:
        reasons.append("no usable rendition (missing width/height)")
    else:
        if str(r.get("format", "")).lower() != "mp4" or not str(r.get("url", "")).startswith("https://"):
            reasons.append("selected rendition is not an https MP4")
        if r["width"] <= r["height"]:
            reasons.append(f"not landscape ({r['width']}x{r['height']})")
    clip = _num(video.get("duration_seconds"))
    needed = (shot_duration(shot) or 0.0) + duration_margin
    if clip is None:
        reasons.append("unknown clip duration")
    elif clip < needed:
        reasons.append(f"too short ({clip:g} s < {needed:g} s needed)")
    hits = avoid_matches(video, shot)
    if hits:
        reasons.append("matches must_avoid: " + ", ".join(hits))
    return reasons


def _relevance(video: dict, shot) -> tuple[float, dict]:
    tags = _tag_stems(video)
    total_weight, earned, matched = 0, 0.0, {}
    for field, weight in FIELD_WEIGHTS.items():
        words = _stems(shot.get(field)) if isinstance(shot, dict) else set()
        if not words:
            continue
        hit = sorted(words & tags)
        total_weight += weight
        earned += weight * min(1.0, len(hit) / min(len(words), FULL_CREDIT_MATCHES))
        matched[field] = hit
    points = RELEVANCE_POINTS * earned / total_weight if total_weight else 0.0
    return points, matched


def _resolution(r: dict | None) -> float:
    if r is None:
        return 0.0
    if r["width"] >= TARGET_WIDTH and r["height"] >= TARGET_HEIGHT:
        return RESOLUTION_POINTS
    return BELOW_TARGET_MAX_POINTS * min(1.0, r["width"] * r["height"] / (TARGET_WIDTH * TARGET_HEIGHT))


def _aspect(r: dict | None) -> float:
    if r is None:
        return 0.0
    diff = abs(r["width"] / r["height"] - 16 / 9)
    if diff <= 0.01:
        return ASPECT_POINTS
    if diff <= 0.1:
        return ASPECT_POINTS * 0.6
    if diff <= 0.25:
        return ASPECT_POINTS * 0.3
    return 0.0


def _duration_fit(clip: float | None, shot_seconds: float | None) -> float:
    if clip is None:
        return 0.0
    if not shot_seconds:
        return DURATION_POINTS / 2                      # unknown shot length: neutral
    ratio = clip / shot_seconds
    if ratio < 1:
        return 0.0
    return DURATION_POINTS if ratio <= 4 else DURATION_POINTS * 4 / ratio


def _popularity(video: dict) -> float:
    stats = video.get("stats") if isinstance(video.get("stats"), dict) else {}
    downloads = _num(stats.get("downloads")) or 0.0
    return POPULARITY_POINTS * min(1.0, math.log10(1 + downloads) / math.log10(1 + POPULAR_DOWNLOADS))


def risk_tags(video: dict) -> list[str]:
    tags = video.get("tags") if isinstance(video.get("tags"), list) else []
    risky = {stem(w) for w in RISK_WORDS}
    return [t for t in tags if isinstance(t, str) and _stems(t) & risky]


def score_candidate(video, shot) -> dict:
    """{"total", "breakdown": {relevance, resolution, aspect, duration, popularity, risk},
    "matched": {field: [words]}, "risk_tags": [...]} — every number explainable."""
    if not isinstance(video, dict):
        video = {}
    r = _rendition(video)
    relevance, matched = _relevance(video, shot)
    risky = risk_tags(video)
    breakdown = {
        "relevance": relevance,
        "resolution": _resolution(r),
        "aspect": _aspect(r),
        "duration": _duration_fit(_num(video.get("duration_seconds")), shot_duration(shot)),
        "popularity": _popularity(video),
        "risk": RISK_PENALTY if risky else 0.0,
    }
    breakdown = {k: round(v, 2) for k, v in breakdown.items()}
    return {"total": round(sum(breakdown.values()), 2), "breakdown": breakdown,
            "matched": matched, "risk_tags": risky}


def rank_candidates(videos, shot, *, video_type: str = "film", top_n: int = TOP_CANDIDATES,
                    min_relevance: float = MIN_RELEVANCE,
                    duration_margin: float = DURATION_MARGIN_SECONDS) -> dict:
    """Filter, score and rank M1 videos for one shot.

    Returns {"status": "ranked" | "no_suitable_clip", "reason", "candidates": [top_n
    best, each {"rank", "id", "score", "breakdown", "matched", "risk_tags", "video"}],
    "rejected": [{"id", "reasons"}], "considered", "eligible"}.
    Order: total score, then relevance, then resolution points, then Pixabay's order.
    A clip below min_relevance is never returned, however high its other points.
    """
    if not isinstance(top_n, int) or isinstance(top_n, bool) or top_n < 1:
        raise ValueError("top_n must be a positive integer")
    videos = videos if isinstance(videos, list) else []
    scored, rejected, seen = [], [], set()
    for index, video in enumerate(videos):
        vid = video.get("id") if isinstance(video, dict) else None
        if vid is not None and vid in seen:
            rejected.append({"id": vid, "reasons": ["duplicate of an earlier result"]})
            continue
        reasons = hard_filter_reasons(video, shot, video_type=video_type, duration_margin=duration_margin)
        if not reasons:
            s = score_candidate(video, shot)
            if s["breakdown"]["relevance"] < min_relevance:
                reasons = [f"relevance {s['breakdown']['relevance']:g} below {min_relevance:g}"]
            else:
                scored.append((index, vid, s, video))
        if reasons:
            rejected.append({"id": vid, "reasons": reasons})
        if vid is not None:
            seen.add(vid)
    scored.sort(key=lambda x: (-x[2]["total"], -x[2]["breakdown"]["relevance"],
                               -x[2]["breakdown"]["resolution"], x[0]))
    top = [{"rank": i + 1, "id": vid, "score": s["total"], "breakdown": s["breakdown"],
            "matched": s["matched"], "risk_tags": s["risk_tags"], "video": video}
           for i, (_, vid, s, video) in enumerate(scored[:top_n])]
    if top:
        status, reason = "ranked", None
    elif not videos:
        status, reason = "no_suitable_clip", "no candidates"
    else:
        status, reason = "no_suitable_clip", "no candidate passed the filters and relevance threshold"
    return {"status": status, "reason": reason, "candidates": top, "rejected": rejected,
            "considered": len(videos), "eligible": len(scored)}


# =====================================================================
# S3 — selection job: search each requested shot once, rank, write candidates.json
# =====================================================================

from pipelines import stock_video_search as m1   # M1 public API only (search_videos, errors, redact)

CANDIDATES_SCHEMA, CANDIDATES_VERSION = "stock_video_candidates", 1
CANDIDATES_FILE = "candidates.json"
MAX_SEARCHES_PER_JOB = 20         # approved D5 limit; a job may use a lower budget, never a higher one
SEARCH_PER_PAGE = 20              # results per search (Pixabay allows 3-50); one request either way
OUTPUT_ROOT = Path(__file__).resolve().parents[1] / "output"
JOB_PREFIX = "stock-selection-"
SHOT_SNAPSHOT_FIELDS = ("must_show", "must_avoid", "key_concept", "visual_description",
                        "estimated_duration_seconds")
SHOT_STATUSES = ("ranked", "no_suitable_clip", "no_query", "invalid_shot", "duplicate_shot",
                 "skipped_budget", "search_error", "not_searched_after_error")


class SelectionJobError(ValueError):
    """Bad job input (detected before any search is made)."""


def _iso(dt: datetime) -> str:
    return dt.astimezone(timezone.utc).isoformat(timespec="seconds")


def _new_job_dir(output_root: Path, now: datetime) -> Path:
    base = f"{JOB_PREFIX}{now.astimezone(timezone.utc).strftime('%Y%m%d-%H%M%S')}"
    path, n = output_root / base, 2
    while path.exists():
        path, n = output_root / f"{base}-{n}", n + 1
    return path


def _check_job_dir(job_dir: Path):
    if any(part.startswith("run-") for part in job_dir.resolve().parts):
        raise SelectionJobError("a selection job must not be written inside a run folder")
    if job_dir.exists() and any(job_dir.iterdir()):
        raise SelectionJobError(f"job folder already exists and is not empty: {job_dir.name}")


def _shot_snapshot(shot: dict) -> dict:
    return {k: shot.get(k) for k in SHOT_SNAPSHOT_FIELDS}


def _search_summary(result: dict, reused_from: str | None) -> dict:
    return {"from_cache": bool(result.get("from_cache")) if reused_from is None else True,
            "reused_from_shot": reused_from,
            "fetched_at": result.get("fetched_at"), "total_hits": result.get("total_hits"),
            "returned": len(result.get("videos") or []),
            "skipped_by_search": list(result.get("skipped") or [])}


def _write_json(path: Path, data: dict):
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(".tmp")
    tmp.write_text(json.dumps(data, ensure_ascii=False, indent=2), encoding="utf-8")
    os.replace(tmp, path)


def select_for_shots(shots, *, overrides: dict | None = None, storyboard_path=None,
                     max_searches: int = MAX_SEARCHES_PER_JOB, per_page: int = SEARCH_PER_PAGE,
                     video_type: str = "film", top_n: int = TOP_CANDIDATES,
                     min_relevance: float = MIN_RELEVANCE,
                     duration_margin: float = DURATION_MARGIN_SECONDS,
                     output_root=None, job_dir=None, search=None, now: datetime | None = None) -> dict:
    """Search and rank stock clips for an explicit list of storyboard shots.

    * one search per shot at most; shots with the same query share one search;
    * at most max_searches (<= 20) calls to M1 search_videos per job, counted
      whether or not M1 answers from its 24 h cache; shots beyond it are skipped;
    * no search for invalid/duplicate shots or shots without a usable query;
    * the first M1 search error stops the job (no further searches); results so
      far are kept and the error is recorded (redacted);
    * writes <job folder>/candidates.json and returns the same document.
    overrides: {shot_id: query} user searches (S1 rules). search: replaces M1
    search_videos (tests). Nothing is downloaded.
    """
    # ---- validate the whole job before any search ----
    if not isinstance(shots, (list, tuple)) or not shots:
        raise SelectionJobError("shots must be a non-empty list of storyboard shots")
    if isinstance(max_searches, bool) or not isinstance(max_searches, int) \
            or not 1 <= max_searches <= MAX_SEARCHES_PER_JOB:
        raise SelectionJobError(f"max_searches must be 1-{MAX_SEARCHES_PER_JOB}")
    if isinstance(top_n, bool) or not isinstance(top_n, int) or top_n < 1:
        raise SelectionJobError("top_n must be a positive integer")
    overrides = {} if overrides is None else overrides
    if not isinstance(overrides, dict) or not all(isinstance(k, str) and isinstance(v, str)
                                                   for k, v in overrides.items()):
        raise SelectionJobError("overrides must map shot_id strings to query strings")
    m1.search_params("validation", video_type=video_type, per_page=per_page)  # InvalidSearchError early
    now = now or datetime.now(timezone.utc)
    root = Path(output_root) if output_root else OUTPUT_ROOT
    job_path = Path(job_dir) if job_dir else _new_job_dir(root, now)
    _check_job_dir(job_path)
    search = search or m1.search_videos

    budget = {"max_searches": max_searches, "searches_used": 0, "api_requests": 0, "cache_hits": 0,
              "shared_searches": 0}
    error, results_by_query, seen_ids, entries = None, {}, set(), []
    known_ids = {s.get("shot_id") for s in shots if isinstance(s, dict)}
    warnings = [f"override for unknown shot {k}" for k in sorted(overrides) if k not in known_ids]

    for index, shot in enumerate(shots):
        shot_id = shot.get("shot_id") if isinstance(shot, dict) else None
        entry = {"index": index, "shot_id": shot_id if isinstance(shot_id, str) else None,
                 "status": None, "reason": None, "query": None, "query_source": None, "query_words": 0,
                 "shot": None, "search": None, "candidates": [], "rejected": []}
        entries.append(entry)
        if not isinstance(shot, dict) or not isinstance(shot_id, str) or not shot_id.strip():
            entry.update(status="invalid_shot", reason="shot is not a dict with a shot_id string")
            continue
        entry["shot"] = _shot_snapshot(shot)
        if shot_id in seen_ids:
            entry.update(status="duplicate_shot", reason="shot_id already in this job (searched once)")
            continue
        seen_ids.add(shot_id)
        details = query_details(shot, overrides.get(shot_id))
        entry.update(query=details["query"], query_source=details["source"], query_words=details["words"])
        if error is not None:
            entry.update(status="not_searched_after_error", reason="job stopped after a search error")
            continue
        if not details["query"]:
            entry.update(status="no_query", reason="no usable words in override, must_show, "
                                                   "key_concept or visual_description")
            continue
        key = " ".join(details["query"].split()).lower()
        reused_from = None
        if key in results_by_query:
            result, reused_from = results_by_query[key]
            budget["shared_searches"] += 1
        elif budget["searches_used"] >= max_searches:
            entry.update(status="skipped_budget", reason=f"search budget of {max_searches} used up")
            continue
        else:
            budget["searches_used"] += 1
            try:
                result = search(details["query"], video_type=video_type, per_page=per_page)
            except m1.StockVideoSearchError as exc:
                message = m1.redact(str(exc))
                error = {"shot_id": shot_id, "type": type(exc).__name__, "message": message}
                entry.update(status="search_error", reason=message)
                continue
            if not isinstance(result, dict):
                result = {"videos": [], "skipped": [{"id": None, "reason": "search returned no result"}]}
            budget["cache_hits" if result.get("from_cache") else "api_requests"] += 1
            results_by_query[key] = (result, shot_id)
        entry["search"] = _search_summary(result, reused_from)
        ranking = rank_candidates(result.get("videos") or [], shot, video_type=video_type, top_n=top_n,
                                  min_relevance=min_relevance, duration_margin=duration_margin)
        entry.update(status=ranking["status"], reason=ranking["reason"],
                     candidates=ranking["candidates"], rejected=ranking["rejected"])

    summary = {status: 0 for status in SHOT_STATUSES}
    for entry in entries:
        summary[entry["status"]] += 1
    document = {
        "schema": CANDIDATES_SCHEMA, "version": CANDIDATES_VERSION,
        "job_id": job_path.name, "created_at": _iso(now),
        "status": "stopped_on_error" if error else "complete",
        "storyboard": str(storyboard_path) if storyboard_path else None,
        "settings": {"video_type": video_type, "per_page": per_page, "top_n": top_n,
                     "min_relevance": min_relevance, "duration_margin_seconds": duration_margin,
                     "landscape_only": True, "source": "pixabay"},
        "search_budget": budget,
        "error": error,
        "warnings": warnings,
        "summary": {"shots": len(entries), **summary},
        "shots": entries,
    }
    _write_json(job_path / CANDIDATES_FILE, document)
    return {**document, "job_dir": str(job_path)}
