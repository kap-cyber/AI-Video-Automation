"""Offline tests for M2 stage S2: hard filters, scoring and ranking in
pipelines/stock_video_selector.py.

Candidates are built with M1's own parse_video() so they have the real M1
structure. No network (requests is patched to fail), no files, no AI.
Run from the project root:
    python -m tests.test_stock_video_ranking_offline
"""

import copy
import math
import sys
from unittest import mock

import requests

from pipelines import stock_video_selector as sel
from pipelines.stock_video_search import parse_video

SHOT = {
    "shot_id": "SHOT_001",
    "visual_description": "Natural open terrain trembles with fresh fissures splitting the dry soil.",
    "key_concept": "Ground vibration and surface upheaval during an earthquake",
    "must_show": ["fissured cracked ground surface", "dislodged tumbling stones and soil particles"],
    "must_avoid": ["subterranean cross-section", "text labels", "buildings collapsing"],
    "estimated_duration_seconds": 3.7,
}


def video(id_, tags="earthquake, crack, ground, soil", w=1920, h=1080, duration=20, type_="film",
          downloads=5000, ext="mp4", renditions=None):
    """An M1 video dict made by M1's parse_video from a Pixabay-shaped hit."""
    if renditions is None:
        renditions = {"large": (w, h)}
        if w >= 1280 and h >= 720 and (w, h) != (1280, 720) and w > h:
            renditions["medium"] = (1280, 720)
    hit = {"id": id_, "pageURL": f"https://pixabay.com/videos/x-{id_}/", "type": type_, "tags": tags,
           "duration": duration, "views": 1, "downloads": downloads, "likes": 0, "comments": 0,
           "user": "u", "user_id": 1, "userImageURL": "",
           "videos": {label: {"url": f"https://cdn.pixabay.com/video/{id_}_{label}.{ext}", "width": rw,
                              "height": rh, "size": 1_000_000, "thumbnail": "https://cdn.pixabay.com/t.jpg"}
                      for label, (rw, rh) in renditions.items()}}
    return parse_video(hit)


def checks():
    results = []

    def check(name, ok, detail=""):
        results.append((name, bool(ok), detail))

    def reasons(v, shot=SHOT, **kw):
        return sel.hard_filter_reasons(v, shot, **kw)

    def bd(v, shot=SHOT):
        return sel.score_candidate(v, shot)["breakdown"]

    no_net = mock.Mock(side_effect=AssertionError("network call attempted"))
    with mock.patch.object(requests, "get", no_net), mock.patch.object(requests.Session, "request", no_net):
        good = video(1)
        check("baseline: a relevant 1080p landscape film clip passes every hard filter", reasons(good) == [],
              reasons(good))

        # ---------------- Hard filters ----------------
        r = reasons(video(2, w=1080, h=1920, renditions={"large": (1080, 1920), "medium": (720, 1280)}))
        check("filter: portrait clip rejected (not landscape)", any(x.startswith("not landscape") for x in r), r)
        r = reasons(video(3, renditions={"large": (1080, 1080)}))
        check("filter: square clip rejected (not landscape)", any(x.startswith("not landscape") for x in r), r)
        r = reasons(video(4, renditions={}))
        check("filter: no usable rendition rejected", "no usable rendition (missing width/height)" in r, r)
        r = reasons(video(5, ext="webm"))
        check("filter: selected rendition that is not MP4 rejected", "selected rendition is not an https MP4" in r, r)
        r = reasons(video(6, duration=4))
        check("filter: clip shorter than shot (3.7 s) + 1.0 s margin rejected",
              any(x.startswith("too short (4 s < 4.7 s") for x in r), r)
        check("filter: clip exactly shot + margin (4.7 s) passes", reasons(video(7, duration=4.7)) == [])
        check("filter: margin is configurable", reasons(video(6, duration=4), duration_margin=0.0) == [])
        r = reasons(video(8, duration=None))
        check("filter: unknown clip duration rejected", "unknown clip duration" in r, r)
        r = reasons(video(9, tags="earthquake, buildings, collapsing, ground"))
        check("filter: must_avoid phrase whose words are all in the tags rejected",
              "matches must_avoid: buildings collapsing" in r, r)
        r = reasons(video(10, tags="texts, label, ground, crack"))
        check("filter: must_avoid matching uses word stems ('texts','label' ~ 'text labels')",
              "matches must_avoid: text labels" in r, r)
        check("filter: a single shared word ('buildings') is not enough to reject",
              reasons(video(11, tags="earthquake, buildings, crack")) == [])
        r = reasons(video(12, type_="animation"))
        check("filter: animation rejected when video type is film (default)",
              "video type is 'animation', not film" in r, r)
        check("filter: animation allowed when video_type='all'", reasons(video(12, type_="animation"), video_type="all") == [])
        v = video(13); v.pop("type")
        check("filter: missing type field is not treated as animation", reasons(v) == [])
        out = [reasons(x) for x in (None, "video", 42, [], {}, {"id": None})]
        check("filter: malformed candidates (None, str, int, list, {}, id None) rejected safely",
              all(o == ["malformed candidate"] for o in out), out)
        r = reasons({"id": 77})
        check("filter: candidate with an id but no metadata is rejected, not crashed",
              "no usable rendition (missing width/height)" in r and "unknown clip duration" in r, r)
        r = reasons(video(14, w=1080, h=1920, renditions={"large": (1080, 1920)}, duration=1, type_="animation",
                          tags="text, labels"))
        check("filter: all applicable reasons are reported together", len(r) == 4, r)

        # ---------------- Relevance (50) and weighting ----------------
        full = video(20, tags="fissured cracked ground, ground vibration earthquake, natural terrain soil")
        check("relevance: 3+ matches in every field -> full 50", bd(full)["relevance"] == 50.0, bd(full))
        check("relevance: no matching tags -> 0", bd(video(21, tags="beach, sunset, palm"))["relevance"] == 0.0)
        must_only = bd(video(22, tags="dislodged, particles, tumbling"))["relevance"]
        key_only = bd(video(23, tags="vibration, upheaval, earthquake"))["relevance"]
        vis_only = bd(video(24, tags="natural, fresh, dry"))["relevance"]
        check("weighting: must_show 3 : key_concept 2 : visual_description 1 (25 / 16.67 / 8.33)",
              (must_only, key_only, vis_only) == (25.0, 16.67, 8.33), (must_only, key_only, vis_only))
        one = bd(video(25, tags="dislodged"))["relevance"]
        check("relevance: 1 of 3 needed must_show matches = one third of that field's share", one == 8.33, one)
        m = sel.score_candidate(video(26, tags="cracks, stones"), SHOT)["matched"]
        check("relevance: plural/past forms match (cracks~cracked, stones~stone; matched words shown as stems)",
              m["must_show"] == ["crack", "ston"], m)
        thunder = {"must_show": ["cluster of thunderheads"], "estimated_duration_seconds": 3}
        check("relevance: same technical-term swap as S1 ('thunderheads' ~ tag 'thunderstorm, clouds')",
              bd(video(27, tags="thunderstorm, clouds"), thunder)["relevance"] == 50.0)
        check("relevance: missing fields are left out of the weighting, not counted as 0",
              bd(video(28, tags="lava, flow"), {"must_show": ["lava flow"]})["relevance"] == 50.0)

        # ---------------- Resolution (20) ----------------
        res = [bd(video(30 + i, renditions={"large": wh}))["resolution"]
               for i, wh in enumerate([(1280, 720), (3840, 2160), (960, 540), (640, 360)])]
        check("resolution: >=1280x720 -> 20 (720p and 4K), 960x540 -> 3.38, 640x360 -> 1.5",
              res == [20.0, 20.0, 3.38, 1.5], res)
        check("resolution: 1300x700 is below target (height 700 < 720)",
              bd(video(34, renditions={"large": (1300, 700)}))["resolution"] < 6)

        # ---------------- Aspect (10) ----------------
        asp = [bd(video(40 + i, renditions={"large": wh}))["aspect"]
               for i, wh in enumerate([(1920, 1080), (1998, 1080), (1440, 720), (2560, 1080), (960, 720)])]
        check("aspect: 16:9 -> 10, 1.85 -> 6, 2.0 -> 3, 2.37 -> 0, 4:3 -> 0", asp == [10.0, 6.0, 3.0, 0.0, 0.0], asp)

        # ---------------- Duration fit (10) ----------------
        dur = [bd(video(50 + i, duration=d))["duration"] for i, d in enumerate([5, 14.8, 29.6, 74])]
        check("duration: 1-4x shot length -> 10; 8x -> 5; 20x -> 2", dur == [10.0, 10.0, 5.0, 2.0], dur)
        check("duration: unknown shot length -> neutral 5",
              bd(video(54), {**SHOT, "estimated_duration_seconds": None})["duration"] == 5.0)

        # ---------------- Popularity (5) ----------------
        pop = [bd(video(60 + i, downloads=d))["popularity"] for i, d in enumerate([0, 1000, 100_000, 5_000_000])]
        check("popularity: 0 -> 0, 1k -> 3.0, 100k -> 5, capped at 5", pop == [0.0, 3.0, 5.0, 5.0], pop)
        check("popularity is small: max 5 of 95 positive points", sel.POPULARITY_POINTS == 5.0)

        # ---------------- Risk (-15) ----------------
        s = sel.score_candidate(video(70, tags="earthquake, crack, woman, ground"), SHOT)
        check("risk: recognisable-person tag -> -15 and the tag is listed",
              s["breakdown"]["risk"] == -15.0 and s["risk_tags"] == ["woman"], s)
        for tag in ("people", "Men", "children", "logo", "brands", "portrait"):
            check(f"risk: '{tag}' tag is penalised", bd(video(71, tags=f"ground, {tag}"))["risk"] == -15.0)
        check("risk: penalty applied once even with several risky tags",
              bd(video(72, tags="people, logo, man"))["risk"] == -15.0)
        check("risk: 'manhole' / 'facet' do not count as 'man' / 'face'",
              bd(video(73, tags="manhole, facet, ground"))["risk"] == 0.0)
        ranked = sel.rank_candidates([video(74, tags="earthquake, crack, ground, soil, people")], SHOT)
        check("risk: risky clip is penalised, not rejected (still ranked when relevant)",
              ranked["status"] == "ranked" and ranked["candidates"][0]["breakdown"]["risk"] == -15.0, ranked)

        s = sel.score_candidate(good, SHOT)
        check("total = sum of the breakdown, every part present",
              set(s["breakdown"]) == {"relevance", "resolution", "aspect", "duration", "popularity", "risk"}
              and abs(s["total"] - sum(s["breakdown"].values())) < 0.011, s)

        # ---------------- Minimum relevance ----------------
        weak = video(80, tags="ground, beach")
        w = bd(weak)["relevance"]
        out = sel.rank_candidates([weak], SHOT)
        check(f"threshold: relevance {w} (< 15) is rejected with its reason",
              w < 15 and out["status"] == "no_suitable_clip"
              and out["rejected"][0]["reasons"][0].startswith(f"relevance {w:g} below 15"), out)
        check("threshold: configurable (same clip accepted with min_relevance=10)",
              sel.rank_candidates([weak], SHOT, min_relevance=10)["status"] == "ranked")
        shiny = video(81, tags="ground, sunset", w=3840, h=2160, downloads=9_000_000)
        out = sel.rank_candidates([shiny], SHOT)
        check("threshold: a 4K, very popular but irrelevant clip is never forced in",
              out["status"] == "no_suitable_clip" and out["candidates"] == [], out)
        check("threshold default is 15/50", sel.MIN_RELEVANCE == 15.0)

        # ---------------- Ranking, top 3 and ties ----------------
        pool = [video(90, tags="ground, soil"),                                        # weaker relevance
                video(91, tags="earthquake, crack, ground, soil"),
                video(92, tags="earthquake, crack, ground, soil", renditions={"large": (960, 540)}),
                video(93, tags="fissured, cracked, ground, earthquake, vibration, soil"),
                video(94, tags="earthquake, crack, ground, soil, woman"),
                video(95, tags="ocean, waves"),                                         # irrelevant
                video(96, w=1080, h=1920, renditions={"large": (1080, 1920)})]          # portrait
        out = sel.rank_candidates(pool, SHOT)
        ids = [c["id"] for c in out["candidates"]]
        totals = [c["score"] for c in out["candidates"]]
        check("ranking: sorted by total score, best first", totals == sorted(totals, reverse=True), totals)
        check("ranking: top 3 only, ranks 1-3", len(ids) == 3 and [c["rank"] for c in out["candidates"]] == [1, 2, 3])
        check("ranking: best clip first (most relevant 1080p)", ids[0] == 93, out["candidates"])
        check("ranking: every rejected clip is reported with reasons",
              {r["id"] for r in out["rejected"]} >= {95, 96} and out["considered"] == 7
              and out["eligible"] + len(out["rejected"]) == 7, out["rejected"])
        check("ranking: each candidate keeps breakdown, matched words, risk tags and the M1 video",
              all({"breakdown", "matched", "risk_tags", "video", "score"} <= set(c) for c in out["candidates"])
              and out["candidates"][0]["video"]["id"] == 93)
        check("ranking: top_n=1 returns one", len(sel.rank_candidates(pool, SHOT, top_n=1)["candidates"]) == 1)
        try:
            sel.rank_candidates(pool, SHOT, top_n=0)
            bad = False
        except ValueError:
            bad = True
        check("ranking: top_n < 1 raises ValueError", bad)
        twins = [video(100, tags="earthquake, crack, ground"), video(101, tags="earthquake, crack, ground")]
        a = [c["id"] for c in sel.rank_candidates(twins, SHOT)["candidates"]]
        b = [c["id"] for c in sel.rank_candidates(twins[::-1], SHOT)["candidates"]]
        check("ties: equal scores keep Pixabay's order (stable)", a == [100, 101] and b == [101, 100], (a, b))
        fake = {110: {"relevance": 30, "resolution": 20}, 111: {"relevance": 40, "resolution": 10},
                112: {"relevance": 40, "resolution": 20}}

        def fake_score(v, shot):
            b = {"relevance": 0, "resolution": 0, "aspect": 0, "duration": 0, "popularity": 0, "risk": 0,
                 **fake[v["id"]]}
            b["aspect"] = 60 - b["relevance"] - b["resolution"]                 # same total for all three
            return {"total": 60.0, "breakdown": b, "matched": {}, "risk_tags": []}
        with mock.patch.object(sel, "score_candidate", fake_score):
            ids = [c["id"] for c in sel.rank_candidates([video(110), video(111), video(112)], SHOT)["candidates"]]
        check("ties: equal totals -> higher relevance, then higher resolution", ids == [112, 111, 110], ids)
        out = sel.rank_candidates([video(120), video(120, tags="beach")], SHOT)
        check("ranking: duplicate video ids are dropped (first kept)",
              [c["id"] for c in out["candidates"]] == [120]
              and out["rejected"] == [{"id": 120, "reasons": ["duplicate of an earlier result"]}], out)

        # ---------------- Empty, missing and malformed data ----------------
        for label, vids in (("empty list", []), ("None", None), ("dict", {"id": 1}), ("string", "abc")):
            out = sel.rank_candidates(vids, SHOT)
            check(f"no candidates ({label}) -> no_suitable_clip 'no candidates'",
                  out["status"] == "no_suitable_clip" and out["reason"] == "no candidates" and out["candidates"] == [])
        out = sel.rank_candidates([None, "x", video(130, tags="ocean")], SHOT)
        check("all rejected -> no_suitable_clip with a reason, nothing forced",
              out["status"] == "no_suitable_clip" and out["reason"].startswith("no candidate passed")
              and len(out["rejected"]) == 3, out)
        odd = [video(131), video(132), video(133)]
        odd[0]["tags"] = None
        odd[1]["tags"] = ["ground", 5, None, "earthquake crack soil"]
        odd[2]["stats"] = {"downloads": "many"}
        scores = [sel.score_candidate(v, SHOT) for v in odd]
        check("malformed tags (None, mixed types) and stats (non-number) are handled",
              scores[0]["breakdown"]["relevance"] == 0 and scores[1]["breakdown"]["relevance"] > 0
              and scores[2]["breakdown"]["popularity"] == 0.0, scores)
        for label, value in (("None", None), ("NaN", math.nan), ("negative", -3), ("bool", True), ("text", "3.7")):
            s2 = {**SHOT, "estimated_duration_seconds": value}
            ok = reasons(video(134, duration=1.5), s2) == [] and bd(video(134), s2)["duration"] == 5.0
            check(f"malformed shot duration ({label}) -> treated as unknown (needs only the margin)", ok)
        v = video(135); v["duration_seconds"] = True
        check("clip duration given as a bool is treated as unknown", "unknown clip duration" in reasons(v))
        out = [sel.rank_candidates([video(136)], s) for s in (None, "shot", {}, {"must_show": None})]
        check("malformed or empty shot -> no relevance -> no_suitable_clip, no exception",
              all(o["status"] == "no_suitable_clip" for o in out), [o["rejected"] for o in out])
        s3 = {**SHOT, "must_avoid": "text labels"}
        check("must_avoid given as a single string still works",
              "matches must_avoid: text labels" in reasons(video(137, tags="text, labels, ground"), s3))
        s4 = {**SHOT, "must_avoid": [None, 5, {"x": 1}, ""]}
        check("malformed must_avoid items are ignored", reasons(video(138), s4) == [])

        # ---------------- Determinism and purity ----------------
        before_pool, before_shot = copy.deepcopy(pool), copy.deepcopy(SHOT)
        runs = [sel.rank_candidates(pool, SHOT) for _ in range(20)]
        check("deterministic: 20 runs give identical results", all(r == runs[0] for r in runs))
        check("inputs are not modified", pool == before_pool and SHOT == before_shot)
        distinct = [c["id"] for c in sel.rank_candidates(pool[::-1], SHOT)["candidates"]]
        check("input order does not change the ranking when scores differ",
              distinct == [c["id"] for c in runs[0]["candidates"]], distinct)
        check("no network call was attempted", no_net.call_count == 0)
    src = open(sel.__file__, encoding="utf-8").read()
    check("S4 and later functions are not implemented yet (downloads)",
          not any(hasattr(sel, n) for n in ("download_clip", "download_selection", "validate_file")))
    check("selector module has no direct network/AI imports (M1 is the only search path)",
          not any(m in src for m in ("import requests", "genai", "urllib")))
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
