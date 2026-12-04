"""Offline tests for M2 stage S3: select_for_shots() and candidates.json.

M1's search_videos() is replaced by a controlled fake (built with M1's own
parse_response, so results have the real M1 structure). One test uses the REAL
M1 search_videos with a faked HTTP layer and a temp cache to prove the 24 h
cache is reused. Any real network call fails the test. All output goes to temp
folders. Run from the project root:
    python -m tests.test_stock_video_selection_job_offline
"""

import functools
import json
import sys
import tempfile
from datetime import datetime, timezone
from pathlib import Path
from unittest import mock

import requests

from pipelines import stock_video_search as m1
from pipelines import stock_video_selector as sel

NOW = datetime(2026, 12, 3, 10, 30, 0, tzinfo=timezone.utc)
KEY = "TESTKEY-selection-0123456789abcdef"

QUAKE = {"shot_id": "SHOT_001", "estimated_duration_seconds": 3.7,
         "visual_description": "Natural open terrain trembles with fresh fissures splitting the dry soil.",
         "key_concept": "Ground vibration and surface upheaval during an earthquake",
         "must_show": ["fissured cracked ground surface", "dislodged tumbling stones"],
         "must_avoid": ["text labels", "buildings collapsing"]}
SUN = {"shot_id": "SHOT_004", "estimated_duration_seconds": 9.7,
       "visual_description": "Bright sunlight sparkles on a warm tropical sea.",
       "key_concept": "Solar heat evaporating ocean water", "must_show": ["sun glint on water"],
       "must_avoid": ["ice", "rain"]}
STORM = {"shot_id": "SHOT_008", "estimated_duration_seconds": 5.0,
         "visual_description": "Towering storm clouds gather over the ocean.",
         "key_concept": "Convection builds storms", "must_show": ["cluster of thunderheads"], "must_avoid": []}


def hit(id_, tags, w=1920, h=1080, duration=20, type_="film", downloads=5000):
    renditions = {"large": (w, h)}
    if w > h and w >= 1280 and (w, h) != (1280, 720):
        renditions["medium"] = (1280, 720)
    return {"id": id_, "pageURL": f"https://pixabay.com/videos/x-{id_}/", "type": type_, "tags": tags,
            "duration": duration, "views": 1, "downloads": downloads, "likes": 0, "comments": 0,
            "user": "maker", "user_id": 7, "userImageURL": "https://cdn.pixabay.com/u.jpg",
            "videos": {k: {"url": f"https://cdn.pixabay.com/video/{id_}_{k}.mp4", "width": a, "height": b,
                           "size": 4_000_000, "thumbnail": f"https://cdn.pixabay.com/video/{id_}_{k}.jpg"}
                       for k, (a, b) in renditions.items()}}


HITS = {
    "fissured cracked ground surface": [hit(11, "earthquake, crack, ground, soil"),
                                        hit(12, "ground, crack, dry, earth"),
                                        hit(13, "earthquake, ground, crack, stones, fissure"),
                                        hit(14, "ground, soil", duration=3),                    # too short
                                        hit(15, "beach, sunset"),                               # irrelevant
                                        hit(16, "crack, ground", w=1080, h=1920),               # portrait
                                        hit(17, "earthquake, crack, ground, soil, people")],    # risk
    "sun glint water": [hit(21, "sun, glint, water, ocean"), hit(22, "water, sea, sunlight"),
                        hit(23, "sun, water", type_="animation")],
    "thunderstorm clouds": [hit(31, "office, laptop, desk"), hit(32, "city, traffic")],
}


class FakeSearch:
    """Stands in for M1 search_videos: records calls, returns M1-shaped results."""

    def __init__(self, hits=HITS, errors=None):
        self.hits, self.errors, self.calls = hits, errors or {}, []

    def __call__(self, query, **kw):
        self.calls.append({"query": query, **kw})
        if query in self.errors:
            raise self.errors[query]
        videos, skipped = m1.parse_response({"hits": self.hits.get(query, [])})
        return {"source": "pixabay", "query": query, "filters": kw, "total": 99, "total_hits": 99,
                "from_cache": False, "fetched_at": "2026-12-03T10:29:00+00:00", "videos": videos,
                "skipped": skipped}


def checks():
    results = []

    def check(name, ok, detail=""):
        results.append((name, bool(ok), detail))

    def raises(fn, cls):
        try:
            fn()
        except cls as e:
            return e
        except Exception as e:
            return AssertionError(f"{type(e).__name__}: {e}")
        return None

    no_net = mock.Mock(side_effect=AssertionError("real network call attempted"))
    with tempfile.TemporaryDirectory() as tmp, mock.patch.object(requests, "get", no_net), \
            mock.patch.object(requests.Session, "request", no_net):
        root = Path(tmp) / "output"

        def job(shots, fake=None, **kw):
            fake = fake or FakeSearch()
            return sel.select_for_shots(shots, search=fake, output_root=root, now=NOW, **kw), fake

        # ---------------- Multiple shots, queries, ranking ----------------
        doc, fake = job([QUAKE, SUN, STORM], storyboard_path="output/run-x/06_storyboard.json")
        by = {e["shot_id"]: e for e in doc["shots"]}
        check("3 shots -> exactly 3 searches, one per shot, in shot order",
              [c["query"] for c in fake.calls] == ["fissured cracked ground surface", "sun glint water",
                                                   "thunderstorm clouds"], fake.calls)
        check("search called with film type and 20 results per page (one request each)",
              all(c["video_type"] == "film" and c["per_page"] == 20 for c in fake.calls), fake.calls)
        check("query, source and word count recorded from S1 query_details",
              (by["SHOT_001"]["query"], by["SHOT_001"]["query_source"], by["SHOT_001"]["query_words"])
              == ("fissured cracked ground surface", "must_show", 4)
              and by["SHOT_008"]["query"] == "thunderstorm clouds")
        q = by["SHOT_001"]
        check("relevant shot ranked: top 3 only, ranks 1-3, best first",
              q["status"] == "ranked" and [c["rank"] for c in q["candidates"]] == [1, 2, 3]
              and [c["score"] for c in q["candidates"]] == sorted([c["score"] for c in q["candidates"]], reverse=True),
              q["candidates"])
        expected = sel.rank_candidates(FakeSearch()("fissured cracked ground surface")["videos"], QUAKE)
        check("ranking identical to S2 rank_candidates on the same results (S2 unchanged)",
              [c["id"] for c in q["candidates"]] == [c["id"] for c in expected["candidates"]]
              and q["rejected"] == expected["rejected"])
        c0 = q["candidates"][0]
        check("candidate keeps score breakdown and matched words",
              set(c0["breakdown"]) == {"relevance", "resolution", "aspect", "duration", "popularity", "risk"}
              and c0["matched"].get("must_show"), c0)
        v = c0["video"]
        check("candidate keeps full M1 metadata for review (page, contributor, tags, renditions, selected, thumbnail)",
              v["page_url"].startswith("https://pixabay.com/videos/") and v["contributor"]["profile_url"]
              and v["tags"] and v["renditions"] and v["selected"]["format"] == "mp4" and v["thumbnail_url"])
        reasons = {r["id"]: r["reasons"] for r in q["rejected"]}
        check("rejected clips kept with reasons (too short, irrelevant)",
              any(x.startswith("too short") for x in reasons.get(14, []))
              and any(x.startswith("relevance") for x in reasons.get(15, [])), reasons)
        check("clips removed by M1 itself (portrait) are kept under search.skipped_by_search",
              any(s["id"] == 16 for s in q["search"]["skipped_by_search"]), q["search"])
        check("search summary recorded (from_cache, fetched_at, total_hits, returned)",
              q["search"]["from_cache"] is False and q["search"]["total_hits"] == 99
              and q["search"]["returned"] == 6 and q["search"]["reused_from_shot"] is None, q["search"])
        check("shot requirements snapshot stored for review",
              q["shot"]["must_show"] == QUAKE["must_show"] and q["shot"]["estimated_duration_seconds"] == 3.7)

        # ---------------- No suitable clip ----------------
        s = by["SHOT_008"]
        check("irrelevant results -> no_suitable_clip, nothing forced, reasons kept",
              s["status"] == "no_suitable_clip" and s["candidates"] == [] and len(s["rejected"]) == 2
              and s["reason"], s)
        doc2, _ = job([SUN], FakeSearch(hits={}))
        check("empty search result -> no_suitable_clip 'no candidates'",
              doc2["shots"][0]["status"] == "no_suitable_clip" and doc2["shots"][0]["reason"] == "no candidates")
        check("animation result rejected for a film job (S2 filter applied)",
              any(r["id"] == 23 for r in by["SHOT_004"]["rejected"]))

        # ---------------- candidates.json ----------------
        path = Path(doc["job_dir"]) / "candidates.json"
        on_disk = json.loads(path.read_text(encoding="utf-8"))
        check("candidates.json written in a NEW job folder output/stock-selection-<UTC time>",
              path.exists() and Path(doc["job_dir"]).name == "stock-selection-20261203-103000"
              and Path(doc["job_dir"]).parent == root, doc["job_dir"])
        check("file content equals the returned document (minus job_dir)",
              on_disk == {k: v for k, v in doc.items() if k != "job_dir"})
        check("versioned structure: schema, version, job_id, created_at, status, storyboard, settings, budget",
              on_disk["schema"] == "stock_video_candidates" and on_disk["version"] == 1
              and on_disk["job_id"] == "stock-selection-20261203-103000"
              and on_disk["created_at"] == "2026-12-03T10:30:00+00:00" and on_disk["status"] == "complete"
              and on_disk["storyboard"] == "output/run-x/06_storyboard.json"
              and on_disk["settings"]["top_n"] == 3 and on_disk["settings"]["min_relevance"] == 15.0
              and on_disk["error"] is None)
        check("summary counts statuses",
              on_disk["summary"]["shots"] == 3 and on_disk["summary"]["ranked"] == 2
              and on_disk["summary"]["no_suitable_clip"] == 1, on_disk["summary"])
        check("only candidates.json is written (no library.json, no downloads)",
              sorted(p.name for p in Path(doc["job_dir"]).iterdir()) == ["candidates.json"])
        doc_b, _ = job([QUAKE])
        names = sorted(x.name for x in root.iterdir())
        check("later jobs in the same second get new numbered folders (-2, -3), never overwriting",
              names == ["stock-selection-20261203-103000", "stock-selection-20261203-103000-2",
                        "stock-selection-20261203-103000-3"]
              and Path(doc_b["job_dir"]).name == "stock-selection-20261203-103000-3"
              and json.loads(path.read_text(encoding="utf-8")) == on_disk, names)
        err = raises(lambda: job([QUAKE], job_dir=Path(tmp) / "output" / "run-20261202-122533" / "stock"),
                     sel.SelectionJobError)
        check("refuses to write inside a run folder", isinstance(err, sel.SelectionJobError), err)
        err = raises(lambda: job([QUAKE], job_dir=Path(doc["job_dir"])), sel.SelectionJobError)
        check("refuses an existing non-empty job folder", isinstance(err, sel.SelectionJobError), err)

        # ---------------- Overrides ----------------
        doc3, fake3 = job([QUAKE, SUN], overrides={"SHOT_004": "  Ocean   Sunrise ", "SHOT_999": "x"})
        e = doc3["shots"][1]
        check("override used for its shot, recorded as source 'override'",
              e["query"] == "Ocean Sunrise" and e["query_source"] == "override"
              and fake3.calls[1]["query"] == "Ocean Sunrise", e)
        check("other shots keep automatic queries", doc3["shots"][0]["query_source"] == "must_show")
        check("override for a shot not in the job -> warning", doc3["warnings"] == ["override for unknown shot SHOT_999"])
        before = len(list(root.iterdir()))
        fake4 = FakeSearch()
        err = raises(lambda: sel.select_for_shots([QUAKE], overrides={"SHOT_001": 5}, search=fake4,
                                                  output_root=root, now=NOW), sel.SelectionJobError)
        check("non-string override -> SelectionJobError before any search or folder",
              isinstance(err, sel.SelectionJobError) and fake4.calls == [] and len(list(root.iterdir())) == before, err)

        # ---------------- Empty and malformed shots ----------------
        weird = [None, "SHOT_X", {"no_id": 1}, {"shot_id": 5}, {"shot_id": "  "},
                 {"shot_id": "SHOT_050", "must_show": [], "key_concept": "", "visual_description": "the view"},
                 QUAKE, dict(QUAKE)]
        doc5, fake5 = job(weird)
        st = [e["status"] for e in doc5["shots"]]
        check("malformed shots -> invalid_shot; no usable words -> no_query; repeated id -> duplicate_shot",
              st == ["invalid_shot"] * 5 + ["no_query", "ranked", "duplicate_shot"], st)
        check("only the one valid, new shot was searched", len(fake5.calls) == 1)
        for label, bad in (("empty list", []), ("None", None), ("dict", QUAKE), ("string", "SHOT_001")):
            fake6 = FakeSearch()
            err = raises(lambda: sel.select_for_shots(bad, search=fake6, output_root=root, now=NOW),
                         sel.SelectionJobError)
            check(f"shots given as {label} -> SelectionJobError, no search", isinstance(err, sel.SelectionJobError)
                  and fake6.calls == [], err)
        err = raises(lambda: job([QUAKE], per_page=200), m1.InvalidSearchError)
        check("invalid search settings rejected before any search", isinstance(err, m1.InvalidSearchError), err)

        # ---------------- Search errors: stop the job ----------------
        boom = m1.PixabayRateLimitError(f"rate limit (url ...?key={KEY}&q=x)", retry_after_seconds=30)
        fake7 = FakeSearch(errors={"sun glint water": boom})
        doc7, _ = job([QUAKE, SUN, STORM, {"shot_id": "SHOT_009"}], fake7)
        st = [e["status"] for e in doc7["shots"]]
        check("search error stops the job: no further searches",
              len(fake7.calls) == 2 and st == ["ranked", "search_error", "not_searched_after_error",
                                               "not_searched_after_error"], st)
        check("results before the error are kept and the file is still written",
              doc7["shots"][0]["candidates"] and (Path(doc7["job_dir"]) / "candidates.json").exists())
        check("job status stopped_on_error with error type and shot",
              doc7["status"] == "stopped_on_error" and doc7["error"]["type"] == "PixabayRateLimitError"
              and doc7["error"]["shot_id"] == "SHOT_004", doc7["error"])
        text7 = (Path(doc7["job_dir"]) / "candidates.json").read_text(encoding="utf-8")
        check("API key redacted in the recorded error (file and result)",
              KEY not in text7 and "key=***REDACTED***" in doc7["error"]["message"], doc7["error"])
        fake8 = FakeSearch(errors={"fissured cracked ground surface": m1.MissingApiKeyError("PIXABAY_API_KEY is not set")})
        doc8, _ = job([QUAKE, SUN], fake8)
        check("missing API key on the first search -> stop, nothing else searched",
              len(fake8.calls) == 1 and doc8["status"] == "stopped_on_error"
              and [e["status"] for e in doc8["shots"]] == ["search_error", "not_searched_after_error"])

        # ---------------- Budget and one search per shot ----------------
        many = [{"shot_id": f"SHOT_{i:03d}", "must_show": [f"volcano crater number{chr(97 + i)}"],
                 "estimated_duration_seconds": 3} for i in range(25)]
        doc9, fake9 = job(many)
        st = [e["status"] for e in doc9["shots"]]
        check("default budget: 25 shots -> exactly 20 searches, 5 skipped_budget",
              len(fake9.calls) == 20 and st.count("skipped_budget") == 5 and st[-5:] == ["skipped_budget"] * 5
              and doc9["search_budget"]["searches_used"] == 20, doc9["search_budget"])
        doc10, fake10 = job(many[:5], max_searches=3)
        check("lower budget respected (3 searches, 2 skipped)", len(fake10.calls) == 3
              and [e["status"] for e in doc10["shots"]].count("skipped_budget") == 2)
        for bad in (0, 21, 100, True, 2.5):
            err = raises(lambda: job([QUAKE], max_searches=bad), sel.SelectionJobError)
            check(f"max_searches={bad!r} refused (allowed 1-20)", isinstance(err, sel.SelectionJobError), err)
        twin = {**SUN, "shot_id": "SHOT_005"}
        doc11, fake11 = job([SUN, twin])
        e2 = doc11["shots"][1]
        check("two shots with the same query share ONE search (reused, not repeated)",
              len(fake11.calls) == 1 and e2["status"] == "ranked" and e2["search"]["reused_from_shot"] == "SHOT_004"
              and doc11["search_budget"]["shared_searches"] == 1, e2["search"])
        doc12, fake12 = job([QUAKE], fake=FakeSearch(hits={"fissured cracked ground surface": [hit(15, "beach")]}))
        check("poor results do NOT trigger extra searches (one call, no_suitable_clip)",
              len(fake12.calls) == 1 and doc12["shots"][0]["status"] == "no_suitable_clip")
        check("no search call when a shot has no query or is invalid",
              all(c["query"] for c in fake5.calls) and len(fake5.calls) == 1)

        # ---------------- Determinism ----------------
        root2 = Path(tmp) / "output2"
        d1 = sel.select_for_shots([QUAKE, SUN, STORM], search=FakeSearch(), output_root=root2, now=NOW)
        d2 = sel.select_for_shots([QUAKE, SUN, STORM], search=FakeSearch(), output_root=Path(tmp) / "output3", now=NOW)
        strip = lambda d: {k: v for k, v in d.items() if k != "job_dir"}
        check("deterministic: same shots + same search results -> identical document", strip(d1) == strip(d2))
        check("no real network call in the mocked tests", no_net.call_count == 0)

        # ---------------- Real M1 search_videos + its 24 h cache (HTTP faked) ----------------
        class Resp:
            status_code, reason, headers = 200, "OK", {"X-RateLimit-Remaining": "99", "X-RateLimit-Reset": "60"}

            def __init__(self):
                self.text = json.dumps({"total": 3, "totalHits": 3, "hits": HITS["sun glint water"]})

            def json(self):
                return json.loads(self.text)
        http = mock.Mock(return_value=Resp())
        cache = Path(tmp) / "m1cache"
        real = functools.partial(m1.search_videos, cache_dir=cache, limiter=m1.RateLimiter())
        with mock.patch.object(m1.requests, "get", http), mock.patch("dotenv.load_dotenv"), \
                mock.patch.dict("os.environ", {m1.ENV_VAR: KEY}):
            first = sel.select_for_shots([SUN], search=real, output_root=Path(tmp) / "o4", now=NOW)
            second = sel.select_for_shots([SUN], search=real, output_root=Path(tmp) / "o5", now=NOW)
        check("real M1 search: first job makes 1 HTTP request (api_requests 1)",
              http.call_count >= 1 and first["search_budget"]["api_requests"] == 1
              and first["shots"][0]["status"] == "ranked", first["search_budget"])
        check("real M1 search: second job answered from M1's 24 h cache (no new HTTP request)",
              http.call_count == 1 and second["search_budget"]["cache_hits"] == 1
              and second["search_budget"]["api_requests"] == 0 and second["shots"][0]["search"]["from_cache"])
        check("cached searches still count toward the job budget (strict)",
              second["search_budget"]["searches_used"] == 1)
        texts = [(Path(d["job_dir"]) / "candidates.json").read_text(encoding="utf-8") for d in (first, second)]
        check("API key never written to candidates.json or the M1 cache",
              all(KEY not in t for t in texts) and all(KEY not in f.read_text(encoding="utf-8")
                                                       for f in cache.glob("*.json")))
        check("the HTTP request went to M1's endpoint only", http.call_args[0][0] == m1.API_URL)
    check("no real network call at any point", no_net.call_count == 0)
    src = Path(sel.__file__).read_text(encoding="utf-8")
    check("selector has no download/library code (S4+): no library.json, no download functions",
          "library.json" not in src and not any(hasattr(sel, n) for n in ("download_clip", "download_selection")))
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
